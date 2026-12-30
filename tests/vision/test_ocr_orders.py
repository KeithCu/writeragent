# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""OCR order tests through the real run_vision, PythonWorkerManager, and pretend Docling."""

from __future__ import annotations

from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
import os
import random
import signal
import sys
import tempfile
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

from plugin.framework.config import save
from plugin.framework.constants import WORKER_POOL_DEFAULT
from plugin.framework.errors import ToolExecutionError
from plugin.framework.send_cancellation import SendCancellation
from plugin.scripting import client as scripting_client
from plugin.scripting.venv_worker import (
    PythonWorkerManager,
    run_code_in_user_venv,
    shutdown_venv_workers_for_tests,
)
from plugin.tests.testing_utils import pid_is_alive
from tests.harness.fake_docling import fake_docling_plan as fake_docling
from tests.harness.fake_speech.voicebox import read_log
from tests.harness.order_runs import kill_live_pids, planted, record_started_pids
from tests.harness.speech_orders import (
    finish_run,
    isolate_config,
    require_expected_failure,
    restore_env,
    run_jobs,
    snippet,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX signals and OCR worker orders")

_MODULE = "tests.vision.test_ocr_orders"
# Seed 0: mixed faults and Stop on hang. Seed 1: scheduled constructor fault.
# Seed 23: outside SIGKILL during a slow picture. Seed 3: convert failure and
# multi-caller mix. Seed 45: outside SIGTERM during a slow picture. Seed 5:
# MemoryError and hang. Seed 6: RecursionError and worker faults. Seed 7:
# outside SIGSTOP freeze.
_SEEDS = (0, 1, 23, 3, 45, 5, 6, 7)
_OCR_TIMEOUT_SEC = 3
_JOIN_DEADLINE_SEC = 45.0
_CHILD_TIMEOUT_SEC = 90.0

_OPS: tuple[tuple[str, int], ...] = (
    ("work", 8),
    ("slow", 5),
    ("empty", 2),
    ("raise_convert", 2),
    ("memory_error", 1),
    ("recursion_error", 1),
    ("system_exit", 1),
    ("keyboard_interrupt", 1),
    ("os_exit", 1),
    ("sigsegv", 1),
    ("sigkill", 1),
    ("hang", 2),
    ("noisy", 2),
    ("thread_print", 2),
    ("big_text", 1),
)
_OP_NAMES = tuple(name for name, _ in _OPS)
_OP_WEIGHTS = tuple(weight for _, weight in _OPS)
_OK_TEXT_OPS = frozenset({"work", "slow", "noisy", "thread_print", "big_text"})
_EXPECTED_OK_OPS = _OK_TEXT_OPS | {"empty"}


@contextmanager
def _ocr_run(label: str, timeout_sec: int = _OCR_TIMEOUT_SEC) -> Generator[str, None, None]:
    """Own temp run dir, fake venv, timeout patch, worker shutdown, PID check, and finish_run."""
    run = tempfile.mkdtemp(prefix=f"wa-ocr-{label}-")
    venv_dir = os.path.join(run, "venv")
    fake_docling.make_fake_venv(venv_dir, sys.executable)
    isolate_config(run)
    old_env = {
        key: os.environ.get(key)
        for key in (fake_docling.RUN_ENV, "TMPDIR", "WRITERAGENT_KEYSTORE")
    }
    os.environ[fake_docling.RUN_ENV] = run
    os.environ["TMPDIR"] = run
    tempfile.tempdir = run
    save({"scripting.python_venv_path": venv_dir})

    started: list[int] = []
    error: BaseException | None = None
    try:
        with record_started_pids() as started, patch.object(
            scripting_client, "_resolve_vision_timeout_sec", return_value=timeout_sec
        ):
            yield run
        shutdown_venv_workers_for_tests()
        _assert_no_live_pids(run, started)
    except BaseException as exc:
        error = exc
    finally:
        try:
            shutdown_venv_workers_for_tests()
        finally:
            logged = {int(row["pid"]) for row in read_log(run) if row.get("pid")}
            kill_live_pids((set(started) | logged) - {os.getpid()})
            restore_env(old_env)
    finish_run(run, error)


def _assert_no_live_pids(run: str, started: list[int]) -> None:
    logged = {int(row["pid"]) for row in read_log(run) if row.get("pid")}
    pids = (set(started) | logged) - {os.getpid()}
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        live = sorted(pid for pid in pids if pid_is_alive(pid))
        if not live:
            return
        time.sleep(0.05)
    live = sorted(pid for pid in pids if pid_is_alive(pid))
    if live:
        raise AssertionError(f"processes left running: {live}")


def _assert_no_duplicates(run: str) -> None:
    counts = Counter(
        str(row.get("name") or "")
        for row in read_log(run)
        if row.get("event") == "convert"
    )
    dupes = {name: count for name, count in counts.items() if count > 1}
    if dupes:
        raise AssertionError(f"picture ran more than once: {dupes}")


def _wait_for_convert(
    run: str,
    name: str,
    timeout: float = 30.0,
    worker: threading.Thread | None = None,
) -> int | None:
    deadline = time.monotonic() + timeout
    while True:
        for row in read_log(run):
            if row.get("event") == "convert" and row.get("name") == name:
                return int(row.get("pid") or 0) or None
        if worker is not None and not worker.is_alive():
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.02)


def _run_plain_final(name: str) -> None:
    raw = fake_docling.encode_plan({"op": "work", "name": name})
    try:
        res = scripting_client.run_vision(None, {"helper": "extract_text"}, raw)
    except ToolExecutionError as exc:
        raise AssertionError(f"final plain picture {name} failed: {exc}") from exc
    if res.get("status") != "ok":
        raise AssertionError(f"final plain picture {name} failed: {res!r}")
    if name not in str(res.get("full_text") or "") or name not in str(res.get("html") or ""):
        raise AssertionError(f"final plain picture {name} lost its text: {res!r}")


def _error_message(res: dict[str, Any] | None, err: BaseException | None) -> str | None:
    """Return error text if the call failed, or None if it returned a non-error dict."""
    if err is not None:
        if not isinstance(err, ToolExecutionError):
            raise AssertionError(f"unexpected {type(err).__name__}: {err}")
        msg = str(err).strip()
        if not msg:
            raise AssertionError("ToolExecutionError had empty message")
        return msg
    if res is None:
        raise AssertionError("call returned neither result nor error")
    status = res.get("status")
    if status == "error":
        msg = str(res.get("message") or "").strip()
        if not msg:
            raise AssertionError(f"error dict had empty message: {res!r}")
        return msg
    if status != "ok":
        raise AssertionError(f"unexpected status: {res!r}")
    return None


def _check_outcomes(
    outcomes: list[tuple[dict[str, Any], dict[str, Any] | None, BaseException | None, bool]],
    *,
    allow_ctor_fault: bool,
    allow_external_victim: bool,
) -> None:
    ctor_budget = 1 if allow_ctor_fault else 0
    victim_budget = 1 if allow_external_victim else 0
    for plan, res, err, was_cancelled in outcomes:
        name = str(plan["name"])
        op = str(plan["op"])
        err_msg = _error_message(res, err)
        if err_msg is not None:
            if op not in _EXPECTED_OK_OPS or was_cancelled:
                continue
            if "DocumentConverter init failed" in err_msg and ctor_budget > 0:
                ctor_budget -= 1
                continue
            if victim_budget > 0:
                victim_budget -= 1
                continue
            raise AssertionError(f"{name} ({op}) unexpectedly failed: {err_msg!r}")

        assert res is not None
        full_text = str(res.get("full_text") or "")
        html = str(res.get("html") or "")
        if op == "empty":
            if full_text:
                raise AssertionError(f"{name} (empty) returned unexpected text: {full_text!r}")
            continue
        if op not in _OK_TEXT_OPS:
            raise AssertionError(f"{name} ({op}) unexpectedly succeeded: {res!r}")
        if name not in full_text or name not in html:
            raise AssertionError(f"{name} ({op}) returned wrong text: full_text={full_text[:120]!r}")
        if op == "big_text" and len(full_text) < fake_docling.BIG_TEXT_BYTES:
            raise AssertionError(f"{name} (big_text) truncated to {len(full_text)} bytes")


def _spawn_external_killer(
    run: str,
    rng: random.Random,
    stop_ev: threading.Event,
) -> threading.Thread:
    choice = rng.choice(("kill", "term", "stop"))

    def _killer() -> None:
        deadline = time.monotonic() + 8.0
        target_pid: int | None = None
        while not stop_ev.is_set() and time.monotonic() < deadline:
            rows = read_log(run)
            for row in reversed(rows):
                if row.get("event") == "convert":
                    target_pid = int(row.get("pid") or 0) or None
                    break
            if target_pid is not None:
                break
            time.sleep(0.03)
        if target_pid is None or stop_ev.is_set() or target_pid == os.getpid():
            return
        time.sleep(rng.uniform(0.02, 0.25))
        if stop_ev.is_set():
            return
        sig = {
            "kill": signal.SIGKILL,
            "term": signal.SIGTERM,
            "stop": signal.SIGSTOP,
        }[choice]
        try:
            os.kill(target_pid, sig)
        except ProcessLookupError:
            return
        if choice == "stop" and rng.random() < 0.5:
            stop_ev.wait(0.3)
            try:
                os.kill(target_pid, signal.SIGCONT)
            except ProcessLookupError:
                return

    thread = threading.Thread(target=_killer, daemon=True)
    thread.start()
    return thread


def run_order(seed: int) -> None:
    """Run one seeded multi-caller OCR order against pretend Docling."""
    rng = random.Random(seed)
    schedule_ctor_fault = rng.random() < 0.2
    n_callers = rng.randint(1, 3)
    caller_plans: list[list[tuple[dict[str, Any], float | None]]] = []
    for ci in range(n_callers):
        n_pics = rng.randint(2, 5)
        items: list[tuple[dict[str, Any], float | None]] = []
        for pi in range(n_pics):
            op = rng.choices(_OP_NAMES, weights=_OP_WEIGHTS, k=1)[0]
            plan: dict[str, Any] = {"op": op, "name": f"s{seed}-c{ci}-p{pi}"}
            if op == "slow":
                plan["delay"] = round(rng.uniform(0.2, 1.0), 3)
            stop_after: float | None = None
            if op == "hang" or rng.random() < 0.25:
                stop_after = round(rng.uniform(0.0, 1.5), 3)
            items.append((plan, stop_after))
        caller_plans.append(items)

    external_fault = rng.random() < 0.25
    py_session = f"ocr-py-{seed}"
    py_expected = seed * 100 + 42

    with _ocr_run(f"seed-{seed}") as run:
        if schedule_ctor_fault:
            with open(os.path.join(run, fake_docling.RAISE_CTOR_FILE), "w", encoding="utf-8") as handle:
                handle.write("1")

        set_res = run_code_in_user_venv(
            f"ocr_keep = {py_expected}\nresult = ocr_keep",
            session_id=py_session,
            worker_pool=WORKER_POOL_DEFAULT,
            timeout_sec=15,
        )
        if set_res.get("status") != "ok" or set_res.get("result") != py_expected:
            raise AssertionError(f"=PY() setup failed: {set_res!r}")

        outcomes: list[tuple[dict[str, Any], dict[str, Any] | None, BaseException | None, bool]] = []
        outcomes_lock = threading.Lock()
        stoppers: list[threading.Thread] = []
        threads: list[threading.Thread] = []
        stop_killer = threading.Event()
        killer: threading.Thread | None = None

        def _caller(items: list[tuple[dict[str, Any], float | None]]) -> None:
            for plan, stop_after in items:
                cancel = SendCancellation()
                done = threading.Event()
                if stop_after is not None:

                    def _stopper(ev: threading.Event = done, sc: SendCancellation = cancel, d: float = stop_after) -> None:
                        if not ev.wait(d):
                            sc.cancel()

                    st = threading.Thread(target=_stopper, daemon=True)
                    with outcomes_lock:
                        stoppers.append(st)
                    st.start()
                res: dict[str, Any] | None = None
                err: BaseException | None = None
                try:
                    res = scripting_client.run_vision(
                        None,
                        {"helper": "extract_text"},
                        fake_docling.encode_plan(plan),
                        cancel=cancel,
                    )
                except BaseException as exc:
                    err = exc
                finally:
                    done.set()
                with outcomes_lock:
                    outcomes.append((plan, res, err, cancel.is_cancelled()))

        try:
            if external_fault:
                killer = _spawn_external_killer(run, rng, stop_killer)

            for items in caller_plans:
                t = threading.Thread(target=_caller, args=(items,), daemon=True)
                threads.append(t)
                t.start()

            join_deadline = time.monotonic() + _JOIN_DEADLINE_SEC
            for t in threads:
                t.join(timeout=max(0.0, join_deadline - time.monotonic()))
                if t.is_alive():
                    raise AssertionError(f"seed {seed} caller thread did not finish within {_JOIN_DEADLINE_SEC:.0f}s")
        finally:
            stop_killer.set()
            if killer is not None:
                killer.join(timeout=2.0)
            for st in stoppers:
                st.join(timeout=2.0)

        expected_count = sum(len(items) for items in caller_plans)
        if len(outcomes) != expected_count:
            raise AssertionError(f"expected {expected_count} outcomes, got {len(outcomes)}")

        _check_outcomes(
            outcomes,
            allow_ctor_fault=schedule_ctor_fault,
            allow_external_victim=external_fault,
        )
        _assert_no_duplicates(run)

        _run_plain_final(f"final-s{seed}")

        get_res = run_code_in_user_venv(
            "result = ocr_keep",
            session_id=py_session,
            worker_pool=WORKER_POOL_DEFAULT,
            timeout_sec=15,
        )
        if get_res.get("status") != "ok" or get_res.get("result") != py_expected:
            raise AssertionError(f"=PY() variable lost after OCR: {get_res!r}")


def run_stop_ends_hang() -> None:
    """Fixed check: Stop ends a hanging picture before the worker timeout and keeps =PY() state."""
    with _ocr_run("stop-hang", timeout_sec=8) as run:
        set_res = run_code_in_user_venv(
            "ocr_keep = 999\nresult = ocr_keep",
            session_id="ocr-stop-py",
            worker_pool=WORKER_POOL_DEFAULT,
            timeout_sec=15,
        )
        if set_res.get("status") != "ok" or set_res.get("result") != 999:
            raise AssertionError(f"=PY() setup failed: {set_res!r}")

        cancel = SendCancellation()
        name = "stop-hang-pic"
        result_box: dict[str, Any] = {}

        def _run_hang() -> None:
            try:
                result_box["res"] = scripting_client.run_vision(
                    None,
                    {"helper": "extract_text"},
                    fake_docling.encode_plan({"op": "hang", "name": name}),
                    cancel=cancel,
                )
            except BaseException as exc:
                result_box["err"] = exc

        worker = threading.Thread(target=_run_hang, daemon=True)
        worker.start()
        converted = _wait_for_convert(run, name, worker=worker) is not None
        # The host read gives up only after 10 s (8 s timeout plus 2 s grace), so a
        # call that ends within this join was ended by Stop.
        cancel.cancel()
        worker.join(timeout=5.0)
        if not converted:
            detail = f": {result_box!r}" if result_box else ""
            raise AssertionError(f"hanging picture never reached convert{detail}")
        if worker.is_alive():
            raise AssertionError("hanging OCR call did not end after Stop")
        err = result_box.get("err")
        if not isinstance(err, ToolExecutionError) or err.code != "CANCELLED":
            raise AssertionError(f"expected CANCELLED after Stop, got {result_box!r}")

        _assert_no_duplicates(run)
        _run_plain_final("after-stop-plain")

        get_res = run_code_in_user_venv(
            "result = ocr_keep",
            session_id="ocr-stop-py",
            worker_pool=WORKER_POOL_DEFAULT,
            timeout_sec=15,
        )
        if get_res.get("status") != "ok" or get_res.get("result") != 999:
            raise AssertionError(f"=PY() variable lost after Stop: {get_res!r}")


def run_hang_timeout() -> None:
    """Fixed check: a hanging picture without Stop times out once and the next call works."""
    with _ocr_run("hang-timeout") as run:
        with pytest.raises(ToolExecutionError) as exc_info:
            scripting_client.run_vision(
                None,
                {"helper": "extract_text"},
                fake_docling.encode_plan({"op": "hang", "name": "hang-timeout-pic"}),
            )
        if "timed out" not in str(exc_info.value):
            raise AssertionError(f"expected timeout error, got: {exc_info.value}")
        _assert_no_duplicates(run)
        _run_plain_final("after-hang-plain")


def run_ctor_fault_recovers() -> None:
    """Fixed check: a DocumentConverter.__init__ failure returns an error and the next call succeeds."""
    with _ocr_run("ctor-fault") as run:
        with open(os.path.join(run, fake_docling.RAISE_CTOR_FILE), "w", encoding="utf-8") as handle:
            handle.write("1")
        res = scripting_client.run_vision(
            None,
            {"helper": "extract_text"},
            fake_docling.encode_plan({"op": "work", "name": "ctor-boom"}),
        )
        if res.get("status") != "error" or "DocumentConverter init failed" not in str(res.get("message") or ""):
            raise AssertionError(f"unexpected ctor error: {res!r}")
        _run_plain_final("after-ctor-fault")


def run_sigkill_once() -> None:
    """Fixed check: a killed picture fails once without replay and the next plain call works."""
    with _ocr_run("sigkill-once") as run:
        with pytest.raises(ToolExecutionError) as exc_info:
            scripting_client.run_vision(
                None,
                {"helper": "extract_text"},
                fake_docling.encode_plan({"op": "sigkill", "name": "sigkill-pic"}),
            )
        if not str(exc_info.value).strip():
            raise AssertionError("sigkill failed with empty message")
        _assert_no_duplicates(run)
        _run_plain_final("after-sigkill-plain")


def run_base_and_memory_exceptions() -> None:
    """Fixed check: system_exit, keyboard_interrupt, and memory_error each fail once and recover."""
    with _ocr_run("base-exc") as run:
        for op in ("system_exit", "keyboard_interrupt", "memory_error"):
            res: dict[str, Any] | None = None
            err: BaseException | None = None
            try:
                res = scripting_client.run_vision(
                    None,
                    {"helper": "extract_text"},
                    fake_docling.encode_plan({"op": op, "name": f"exc-{op}"}),
                )
            except BaseException as exc:
                err = exc
            if _error_message(res, err) is None:
                raise AssertionError(f"{op} unexpectedly succeeded: {res!r}")
        _assert_no_duplicates(run)
        _run_plain_final("after-exc-plain")


def test_ocr_orders() -> None:
    jobs = [(f"seed {seed}", snippet(_MODULE, "run_order", seed)) for seed in _SEEDS]
    run_jobs(jobs, timeout=_CHILD_TIMEOUT_SEC)


def test_fixed_cases() -> None:
    run_jobs(
        [
            ("hang_timeout", snippet(_MODULE, "run_hang_timeout")),
            ("stop_ends_hang", snippet(_MODULE, "run_stop_ends_hang")),
            ("ctor_fault_recovers", snippet(_MODULE, "run_ctor_fault_recovers")),
            ("sigkill_once", snippet(_MODULE, "run_sigkill_once")),
            ("base_and_memory_exceptions", snippet(_MODULE, "run_base_and_memory_exceptions")),
        ],
        timeout=_CHILD_TIMEOUT_SEC,
    )


def run_planted_fail_no_replay_keeps_process() -> None:
    with planted(PythonWorkerManager, "_fail_no_replay", "self._terminate_worker()", "pass"):
        require_expected_failure(
            run_stop_ends_hang,
            "final plain picture after-stop-plain failed",
            wrong="keeping the process after _fail_no_replay failed the wrong check",
            missing="keeping the process after _fail_no_replay was not noticed",
        )


def run_planted_fail_no_replay_resends() -> None:
    with planted(
        PythonWorkerManager,
        "_fail_no_replay",
        "return self._err(code, message, **(details or {}))",
        "return RetryWithNewLease(self._err(code, message, **(details or {})))",
    ):
        require_expected_failure(
            run_sigkill_once,
            "picture ran more than once",
            wrong="resending from _fail_no_replay failed the wrong check",
            missing="resending from _fail_no_replay was not noticed",
        )


def run_planted_stop_ignored() -> None:
    with planted(PythonWorkerManager, "_read_frame_bytes", "cancel=cancel,", "cancel=None,"):
        require_expected_failure(
            run_stop_ends_hang,
            "hanging OCR call did not end after Stop",
            wrong="ignoring Stop failed the wrong check",
            missing="ignoring Stop was not noticed",
        )


def test_planted_mistakes() -> None:
    run_jobs(
        [
            ("planted keeps process", snippet(_MODULE, "run_planted_fail_no_replay_keeps_process")),
            ("planted resends", snippet(_MODULE, "run_planted_fail_no_replay_resends")),
            ("planted stop ignored", snippet(_MODULE, "run_planted_stop_ignored")),
        ],
        timeout=_CHILD_TIMEOUT_SEC,
    )
