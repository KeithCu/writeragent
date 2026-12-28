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
from tests.harness.order_runs import OrderFailure, OrderRun, run_orders
from tests.testing_utils import pid_is_alive

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

_DEFAULT_ORDERS = 5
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
    if kind == "reset":
        return None
    return name


def _wait_for_name(path: Path, seen: int, timeout: float, stop: threading.Event) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        n = len(_names_written(path))
        if n > seen:
            return n
        time.sleep(0.01)
    return len(_names_written(path))


def _record_pid(mgr: PythonWorkerManager, seen: set[int]) -> None:
    pid = _child_pid(mgr)
    if pid is not None:
        seen.add(pid)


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
    current: dict[str, Any] = {"mgr": PythonWorkerManager.get(exe_a, env), "exe": exe_a}
    lock = threading.Lock()
    pids: set[int] = set()
    errors: list[BaseException] = []
    outcomes: list[tuple[str, str, dict[str, Any]]] = []
    outcomes_lock = threading.Lock()

    n_callers = rng.randint(1, 4)
    scripts_per = [rng.randint(3, 7) for _ in range(n_callers)]
    caller_seeds = [rng.randrange(1 << 30) for _ in range(n_callers)]
    change_path = rng.random() < 0.25
    n_signals = rng.randint(4, 12)
    run.record(f"callers={n_callers} scripts={scripts_per} signals={n_signals} path_change={change_path}")

    stop_killer = threading.Event()
    killer_rng = random.Random(rng.randrange(1 << 30))

    def killer() -> None:
        seen_names = 0
        try:
            for i in range(n_signals):
                if stop_killer.is_set():
                    return
                if killer_rng.random() < 0.8:
                    seen_names = _wait_for_name(runs_path, seen_names, _NAME_WAIT_SEC, stop_killer)
                    if stop_killer.is_set():
                        return
                    time.sleep(killer_rng.uniform(0.0, 0.3))
                with lock:
                    mgr = current["mgr"]
                    pid = _child_pid(mgr)
                    if pid is not None:
                        pids.add(pid)
                if pid is None:
                    continue
                sig = _pick_signal(killer_rng)
                run.record(f"signal {i} pid={pid} sig={sig}")
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
        except BaseException as exc:
            errors.append(exc)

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
                if stop is not None:
                    def _stop_later(scope: SendCancellation = stop, written: str = name) -> None:
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline:
                            if written in _names_written(runs_path):
                                break
                            time.sleep(0.01)
                        time.sleep(local.uniform(0.0, 0.05))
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
                else:
                    req = ExecRequest(
                        code=_script_code(kind, name, str(runs_path)),
                        timeout_sec=timeout_sec,
                        session_id=session_id if kind == "session" else None,
                        allow_heartbeat=kind == "heartbeat",
                        python_tool_domain=None,
                        sandbox_policy=_SANDBOX,
                        cancel=stop,
                    )
                result = mgr.execute(req, lease_wait_sec=30.0)
                _record_pid(mgr, pids)
                with outcomes_lock:
                    outcomes.append((name, kind, result))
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
    try:
        killer_thread.start()
        for thread in callers:
            thread.start()
        if change_path:
            time.sleep(rng.uniform(0.05, 0.4))
            with lock:
                current["mgr"] = PythonWorkerManager.get(exe_b, env)
                current["exe"] = exe_b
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

        for name, kind, result in outcomes:
            if kind == "reset":
                continue
            if result.get("status") == "ok":
                assert counts[name] == 1, f"{name} ok but ran {counts[name]} times"
                assert result.get("result") == _expected_ok(kind, name), (
                    f"{name} ok with another script's answer: {result.get('result')!r}"
                )

        with lock:
            mgr = current["mgr"]
        recovery = mgr.execute(
            ExecRequest(
                code=_script_code("quick", "recovery", str(runs_path)),
                timeout_sec=_RECOVERY_TIMEOUT_SEC,
                sandbox_policy=_SANDBOX,
            ),
            lease_wait_sec=30.0,
        )
        _record_pid(mgr, pids)
        assert recovery.get("status") == "ok", f"script after last signal failed: {recovery}"
        assert recovery.get("result") == "recovery"
        assert Counter(_names_written(runs_path))["recovery"] == 1
    finally:
        stop_killer.set()
        killer_thread.join(timeout=2.0)
        for thread in callers:
            thread.join(timeout=2.0)
        shutdown_venv_workers_for_tests()
        live = [pid for pid in pids if pid_is_alive(pid)]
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


def test_killed_child_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(venv_worker_module, "HOST_IPC_READ_GRACE_SEC", 0.4)
    monkeypatch.setattr(venv_worker_module, "WARM_WORKER_TIMEOUT_SEC", 6)
    monkeypatch.setattr(host_rpc, "execute_tool", lambda *args, **kwargs: "tool-ok")
    _run_orders(tmp_path, _DEFAULT_ORDERS, respect_env=True)


def test_planted_may_have_run_always_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(venv_worker_module, "HOST_IPC_READ_GRACE_SEC", 0.4)
    monkeypatch.setattr(venv_worker_module, "WARM_WORKER_TIMEOUT_SEC", 6)
    monkeypatch.setattr(host_rpc, "execute_tool", lambda *args, **kwargs: "tool-ok")
    with _plant_may_have_run_false():
        with pytest.raises(OrderFailure, match="ran twice"):
            _run_orders(tmp_path, (0, 1, 2), respect_env=False)
