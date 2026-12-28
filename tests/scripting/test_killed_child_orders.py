# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random orders of Python worker calls while the child is killed mid-call.

A real ``PythonWorkerManager`` child runs mixed scripts. A killer thread
signals that child, mostly after a script has written its name so the
signal lands during the call rather than during spawn.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import random
import signal
import sys
import threading
import time
from typing import Any

import pytest

from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.subprocess_env import scrub_subprocess_env
from plugin.scripting.venv_worker import (
    ExecRequest,
    PythonWorkerManager,
    _TurnState,
    shutdown_venv_workers_for_tests,
)
import plugin.scripting.host_rpc as host_rpc
import plugin.scripting.venv_worker as venv_worker_module
from tests.harness.order_runs import OrderFailure, OrderRun, record_started_pids, run_orders
from tests.testing_utils import pid_is_alive

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

# Seed 0 sends several signals and catches the planted replay. Seed 44 hits
# EXECUTION_TIMEOUT and a venv path change. The others keep two or more orders
# at four or more delivered signals, including another path change on seed 11.
_DEFAULT_SEEDS = (0, 11, 25, 44, 52)
_PLANTED_SEEDS = (0,)
_SEED_ENV = "WRITERAGENT_KILLED_CHILD_SEED"
_ORDERS_ENV = "WRITERAGENT_KILLED_CHILD_ORDERS"
_KINDS = ("quick", "slow", "timeout", "session", "tool", "big", "heartbeat", "reset")
_SIGNALS = (
    (signal.SIGKILL, 0.70),
    (signal.SIGTERM, 0.15),
    (signal.SIGSEGV, 0.12),
    (signal.SIGSTOP, 0.03),
)
_SANDBOX = {"network": False, "files": True, "os": False, "extra_modules": ""}
_NAME_WAIT_SEC = 8.0
_RECOVERY_TIMEOUT_SEC = 8


def _pick_signal(rng: random.Random) -> int:
    roll = rng.random()
    acc = 0.0
    for sig, weight in _SIGNALS:
        acc += weight
        if roll < acc:
            return sig
    return signal.SIGKILL


def _child_pid(mgr: PythonWorkerManager) -> int | None:
    """Popen pid of the live warm child, if the manager still holds one."""
    warm = mgr._warm
    if warm is None:
        return None
    child = warm.child
    if child is None:
        return None
    popen = child.managed.popen
    if popen is None:
        return None
    return int(popen.pid)


def _names_written(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _append_name(path: Path, name: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(name + "\n")
        fh.flush()


def _script_code(kind: str, name: str, runs_path: str) -> str:
    write = (
        f"with open({runs_path!r}, 'a', encoding='utf-8') as _f:\n"
        f"    _f.write({name!r} + '\\n')\n"
        f"    _f.flush()\n"
    )
    if kind == "slow":
        body = "import time\ntime.sleep(0.2)\n"
    elif kind == "timeout":
        body = "import time\ntime.sleep(2)\n"
    elif kind == "tool":
        body = (
            "from plugin.scripting.host_tool_call import call_host_tool\n"
            "call_host_tool('writeragent_help')\n"
        )
    elif kind == "big":
        body = f"result = {name!r} + ('x' * 120000)\n"
        return write + body
    else:
        body = ""
    return write + body + f"result = {name!r}\n"


def _expected_ok(kind: str, name: str) -> Any:
    if kind == "big":
        return name + ("x" * 120000)
    return name


def _wait_for_name(path: Path, seen: int, timeout: float, stop: threading.Event) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        n = len(_names_written(path))
        if n > seen:
            return
        time.sleep(0.01)


def _wait_for_first_name(path: Path, callers: list[threading.Thread], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _names_written(path):
            return
        if all(not thread.is_alive() for thread in callers):
            return
        time.sleep(0.01)


def run_killed_child_order(run: OrderRun, tmp_path: Path) -> None:
    rng = random.Random(run.seed)
    runs_path = tmp_path / f"runs-{run.seed}.txt"
    runs_path.write_text("", encoding="utf-8")
    env = scrub_subprocess_env(dict(os.environ))
    exe_a = sys.executable
    exe_b = str(tmp_path / f"python-b-{run.seed}")
    if not os.path.lexists(exe_b):
        os.symlink(exe_a, exe_b)

    shutdown_venv_workers_for_tests()
    current: dict[str, Any] = {"mgr": PythonWorkerManager.get(exe_a, env)}
    lock = threading.Lock()
    errors: list[BaseException] = []
    outcomes: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]] = []
    outcomes_lock = threading.Lock()
    stopped_pids: set[int] = set()

    n_callers = rng.randint(1, 4)
    scripts_per = [rng.randint(3, 7) for _ in range(n_callers)]
    caller_seeds = [rng.randrange(1 << 30) for _ in range(n_callers)]
    change_path = rng.random() < 0.25
    n_signals = rng.randint(4, 12)
    run.record(f"callers={n_callers} scripts={scripts_per} signals={n_signals} path_change={change_path}")

    stop_killer = threading.Event()
    killer_rng = random.Random(rng.randrange(1 << 30))

    def killer() -> None:
        sent = 0
        killed: set[int] = set()
        try:
            while sent < n_signals:
                if stop_killer.is_set():
                    break
                if killer_rng.random() < 0.8:
                    seen_names = len(_names_written(runs_path))
                    _wait_for_name(runs_path, seen_names, _NAME_WAIT_SEC, stop_killer)
                    if stop_killer.is_set():
                        break
                    time.sleep(killer_rng.uniform(0.0, 0.3))
                with lock:
                    mgr = current["mgr"]
                    pid = _child_pid(mgr)
                if pid is None or pid in killed:
                    time.sleep(0.02)
                    continue
                sig = _pick_signal(killer_rng)
                # A stopped child may still get another signal; a killed one must not.
                if sig != signal.SIGSTOP:
                    killed.add(pid)
                run.record(f"signal {sent} pid={pid} sig={sig}")
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    continue
                sent += 1
                if sig == signal.SIGSTOP:
                    stopped_pids.add(pid)
        except BaseException as exc:
            errors.append(exc)
        run.record(f"sent {sent} of {n_signals}")

    def caller(caller_idx: int, n_scripts: int) -> None:
        session_id = f"sess-{run.seed}-{caller_idx}"
        local = random.Random(caller_seeds[caller_idx])
        stoppers: list[threading.Thread] = []
        try:
            for script_idx in range(n_scripts):
                kind = local.choice(_KINDS)
                name = f"c{caller_idx}-s{script_idx}-{kind}"
                stop = SendCancellation() if local.random() < 0.25 else None
                stopper: threading.Thread | None = None
                execute_done = threading.Event()
                beats: list[dict[str, Any]] = []
                if stop is not None:
                    # The delay draw must not depend on timing, or later scripts from this caller would change with the load.
                    delay = local.uniform(0.0, 0.05)

                    def _stop_later(
                        scope: SendCancellation = stop,
                        written: str = name,
                        reset: bool = kind == "reset",
                        done: threading.Event = execute_done,
                        delay: float = delay,
                    ) -> None:
                        if reset:
                            time.sleep(delay)
                            scope.cancel()
                            return
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline and not done.is_set():
                            if written in _names_written(runs_path):
                                break
                            time.sleep(0.01)
                        if done.is_set():
                            return
                        time.sleep(delay)
                        if not done.is_set():
                            scope.cancel()

                    stopper = threading.Thread(target=_stop_later, name=f"stop-{name}")
                    stopper.start()
                with lock:
                    mgr = current["mgr"]
                timeout_sec = 1 if kind == "timeout" else 3
                if kind == "reset":
                    req = ExecRequest(
                        action="reset_session",
                        session_id=session_id,
                        timeout_sec=timeout_sec,
                        cancel=stop,
                    )
                    result = mgr.execute(req, lease_wait_sec=30.0, spawn=False)
                elif kind == "heartbeat":
                    listing = tmp_path / f"hb-{run.seed}-{name}"
                    listing.mkdir()

                    def on_heartbeat(payload: dict[str, Any], written: str = name) -> None:
                        beats.append(payload)
                        if payload.get("phase") == "start":
                            _append_name(runs_path, written)

                    req = ExecRequest(
                        action="run_trusted_action",
                        data={
                            "domain": "embeddings_index",
                            "helper": "maintain_folder_index",
                            "params": {"listing_root": str(listing), "model": "x"},
                        },
                        timeout_sec=5,
                        allow_heartbeat=True,
                        on_heartbeat=on_heartbeat,
                        cancel=stop,
                    )
                    result = mgr.execute(req, lease_wait_sec=30.0)
                else:
                    req = ExecRequest(
                        code=_script_code(kind, name, str(runs_path)),
                        timeout_sec=timeout_sec,
                        session_id=session_id if kind == "session" else None,
                        python_tool_domain=None,
                        sandbox_policy=_SANDBOX,
                        cancel=stop,
                    )
                    result = mgr.execute(req, lease_wait_sec=30.0)
                execute_done.set()
                with outcomes_lock:
                    outcomes.append((name, kind, result, beats))
                run.record(f"{name} -> {result.get('status')} {result.get('code', '')}")
                if stopper is not None:
                    stoppers.append(stopper)
                    stopper.join(timeout=3.0)
        except BaseException as exc:
            errors.append(exc)
        finally:
            for stopper in stoppers:
                stopper.join(timeout=1.0)

    killer_thread = threading.Thread(target=killer, name=f"killer-{run.seed}")
    callers = [
        threading.Thread(target=caller, args=(i, scripts_per[i]), name=f"caller-{i}")
        for i in range(n_callers)
    ]
    live: list[int] = []
    with record_started_pids() as started:
        try:
            killer_thread.start()
            for thread in callers:
                thread.start()
            if change_path:
                _wait_for_first_name(runs_path, callers, _NAME_WAIT_SEC)
                with lock:
                    current["mgr"] = PythonWorkerManager.get(exe_b, env)
                run.record("venv path changed")
            for thread in callers:
                thread.join(timeout=25.0)
                assert not thread.is_alive(), f"caller {thread.name} still running"
            stop_killer.set()
            killer_thread.join(timeout=10.0)
            assert not killer_thread.is_alive(), "killer still running"
            if errors:
                raise errors[0]

            counts = Counter(_names_written(runs_path))
            doubled = [name for name, n in counts.items() if n > 1]
            assert not doubled, f"script ran twice: {doubled} counts={dict(counts)}"

            for name, kind, result, beats in outcomes:
                if kind == "reset":
                    continue
                if result.get("status") == "ok":
                    assert counts[name] == 1, f"{name} ok but ran {counts[name]} times"
                    if kind == "heartbeat":
                        assert beats, f"{name} ok with no heartbeat"
                    else:
                        assert result.get("result") == _expected_ok(kind, name), (
                            f"{name} ok with another script's answer: {result.get('result')!r}"
                        )

            with lock:
                mgr = current["mgr"]
            recovery_pid = _child_pid(mgr)
            # A SIGSTOP that lands on the idle child stays in effect after the
            # last script. SIGTERM or SIGSEGV do not resume it, so the recovery
            # script hits VENV_TIMEOUT; that timeout restarts the worker.
            stopped_idle = recovery_pid is not None and recovery_pid in stopped_pids
            recovery = mgr.execute(
                ExecRequest(
                    code=_script_code("quick", "recovery", str(runs_path)),
                    timeout_sec=_RECOVERY_TIMEOUT_SEC,
                    sandbox_policy=_SANDBOX,
                ),
                lease_wait_sec=30.0,
            )
            if recovery.get("status") != "ok":
                assert stopped_idle and recovery.get("code") == "VENV_TIMEOUT", (
                    f"script after last signal failed: {recovery}"
                )
                follow = mgr.execute(
                    ExecRequest(
                        code=_script_code("quick", "recovery-after-stop", str(runs_path)),
                        timeout_sec=_RECOVERY_TIMEOUT_SEC,
                        sandbox_policy=_SANDBOX,
                    ),
                    lease_wait_sec=30.0,
                )
                assert follow.get("status") == "ok", f"script after stopped-child timeout failed: {follow}"
                assert follow.get("result") == "recovery-after-stop"
                assert Counter(_names_written(runs_path))["recovery-after-stop"] == 1
            else:
                assert recovery.get("result") == "recovery"
                assert Counter(_names_written(runs_path))["recovery"] == 1
        finally:
            stop_killer.set()
            killer_thread.join(timeout=2.0)
            for thread in callers:
                thread.join(timeout=2.0)
            shutdown_venv_workers_for_tests()
            live = [pid for pid in set(started) if pid_is_alive(pid)]
            for pid in live:
                try:
                    os.kill(pid, signal.SIGCONT)
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    assert not live, f"child still alive: {live}"


@contextmanager
def _plant_may_have_run_false() -> Generator[None, None, None]:
    """Force the replay guard off so a started script can be sent again."""
    orig = _TurnState.__dict__["may_have_run"]
    _TurnState.may_have_run = property(lambda self: False)  # type: ignore[method-assign, assignment]
    try:
        yield
    finally:
        _TurnState.may_have_run = orig  # type: ignore[method-assign, assignment]


def _run_orders(
    tmp_path: Path,
    orders: int | tuple[int, ...],
    *,
    respect_env: bool,
) -> None:
    run_orders(
        lambda run: run_killed_child_order(run, tmp_path),
        orders,
        respect_env=respect_env,
        seed_env=_SEED_ENV,
        orders_env=_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/scripting/test_killed_child_orders.py::test_killed_child_orders",
    )


def _patch_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(venv_worker_module, "HOST_IPC_READ_GRACE_SEC", 0.4)
    monkeypatch.setattr(venv_worker_module, "WARM_WORKER_TIMEOUT_SEC", 6)
    monkeypatch.setattr(host_rpc, "execute_tool", lambda *args, **kwargs: "tool-ok")


@pytest.mark.nightly
def test_killed_child_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_worker(monkeypatch)
    _run_orders(tmp_path, _DEFAULT_SEEDS, respect_env=True)


@pytest.mark.nightly
def test_planted_may_have_run_always_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_worker(monkeypatch)
    with _plant_may_have_run_false():
        with pytest.raises(OrderFailure, match="ran twice"):
            _run_orders(tmp_path, _PLANTED_SEEDS, respect_env=False)
