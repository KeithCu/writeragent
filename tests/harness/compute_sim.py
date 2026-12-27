# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Deterministic simulation harness for compute-service concurrency fuzzing.

Provides:
- :func:`simulated_service`: patches ``formula_mirror``, ``formula_pool``,
  ``worker_base``, and ``child_runtime`` onto a :class:`Scheduler` and swaps
  ``BaseProcessWorker`` for a fake worker factory.
- :class:`FakeWorker`: in-memory stand-in for ``BaseProcessWorker`` with per-child
  session namespaces, scheduler-driven latency and fault injection, and
  single-thread / kill-safety assertions.
- :func:`planted`: context manager that mutates one method's source in place for
  planted-fault verification tests.
- :func:`run_orders`: runs a seeded fuzz scenario across many orders and formats
  a rich failure report with a one-line replay command.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import inspect
import os
import sys
import textwrap
from typing import Any

from compute_service import error_codes as ec
from compute_service import formula_mirror, formula_pool, worker_base
from compute_service.json_forward import dumps_response
from plugin.framework import child_runtime
from plugin.framework.child_runtime import error_dict
from tests.harness.thread_scheduler import Scheduler, patched

COMPUTE_SEED_ENV = "WRITERAGENT_COMPUTE_SEED"
COMPUTE_ORDERS_ENV = "WRITERAGENT_COMPUTE_ORDERS"
_TRACE_TAIL = 40


class OrderFailure(AssertionError):
    """Failure raised by :func:`run_orders` with seed, log, trace, and replay info."""


@dataclass
class OrderRun:
    """Mutable per-seed state shared between :func:`run_orders` and a scenario."""

    seed: int
    events: list[str] = field(default_factory=list)
    scheduler: Scheduler | None = None

    def record(self, entry: str) -> None:
        self.events.append(entry)


class _FakeManaged:
    __slots__ = ("_alive",)

    def __init__(self) -> None:
        self._alive = True

    def is_alive(self) -> bool:
        return self._alive


@dataclass
class _FakeNamespace:
    init_script: str | None
    names: dict[str, str] = field(default_factory=dict)


class _FakeChild:
    """Stand-in for ``plugin.framework.warm_child.Child`` with per-session tables."""

    __slots__ = ("managed", "sessions")

    def __init__(self) -> None:
        self.managed = _FakeManaged()
        self.sessions: dict[str, _FakeNamespace] = {}


def _normalize_init(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped or None


def cell_var_name(code: str) -> str:
    """Return the variable name a fake cell defines (LHS of ``=``, else *code*)."""
    if "=" in code:
        return code.split("=", 1)[0].strip()
    return code.strip()


def eval_fake_cell(
    code: str,
    data_json: bytes | None,
    init_script: str | None,
    names: dict[str, str],
) -> str:
    """Hash *code*, *data_json*, *init_script*, and *names*, then add this cell's name."""
    h = hashlib.blake2b(digest_size=8)
    h.update((init_script or "").encode("utf-8"))
    h.update(b"\x00")
    h.update(code.encode("utf-8"))
    h.update(b"\x00")
    h.update(data_json if data_json is not None else b"")
    h.update(b"\x00")
    for key, val in sorted(names.items()):
        h.update(key.encode("utf-8"))
        h.update(b"=")
        h.update(val.encode("utf-8"))
        h.update(b"\x00")
    digest = h.hexdigest()
    names[cell_var_name(code)] = digest
    return digest


@dataclass(frozen=True)
class FakeCallRecord:
    """One cell execution that ran (or may have run before a fault) on a :class:`FakeWorker`.

    ``died`` is True only for ``WORKER_CRASHED`` and ``EXECUTION_TIMEOUT``, where
    the child may have started executing user code before failing.
    """

    worker_id: int
    start: float
    end: float
    session: str | None
    name: str
    seen: frozenset[str]
    session_reset: bool
    died: bool = False


_SUPPORTED_FAULTS = frozenset(
    {
        ec.WORKER_CRASHED,
        ec.EXECUTION_TIMEOUT,
        ec.WORKER_SPAWN_FAILED,
        ec.WORKER_PIPE_BROKEN,
    }
)


FaultPicker = Callable[["FakeWorker", dict[str, Any]], str | None]


class FakeWorker:
    """In-memory worker matching the surface ``FormulaProcessPool`` uses on ``BaseProcessWorker``."""

    def __init__(
        self,
        scheduler: Scheduler,
        worker_id: int,
        *,
        fault_picker: FaultPicker | None = None,
        worker_name: str = "Formula worker",
        spawn_delay_sec: float = 0.0,
        kill_delay_sec: float = 0.0,
        history: list[FakeCallRecord] | None = None,
    ) -> None:
        self._scheduler = scheduler
        self.worker_id = worker_id
        self.worker_name = worker_name
        self._fault_picker = fault_picker
        self._spawn_delay_sec = float(spawn_delay_sec)
        # Models process reap latency so a lease dropped before kill() leaves is_alive() True across a yield.
        self._kill_delay_sec = float(kill_delay_sec)
        self._history = history
        self.child: _FakeChild | None = _FakeChild()
        self.tasks_executed: int = 0
        self.pending_exit: bool = False
        self._shutting_down: bool = False
        self._in_execute: bool = False
        self._violations: list[AssertionError] = []

    def is_alive(self) -> bool:
        return self.child is not None and self.child.managed.is_alive()

    def request_shutdown(self) -> None:
        self._shutting_down = True

    def _drop_child(self) -> None:
        if self.child is not None:
            self.child.managed._alive = False
            self.child = None
        self.tasks_executed = 0

    def kill(self) -> None:
        if self._in_execute and not self._shutting_down:
            err = AssertionError(f"FakeWorker #{self.worker_id} killed while another thread is inside execute()")
            self._violations.append(err)
            raise err
        if self._kill_delay_sec > 0.0 and self.child is not None:
            self._scheduler.sleep(self._kill_delay_sec)
        self._drop_child()

    def check_invariants(self) -> None:
        """Re-raise any recorded violation (guards against pool ``_reap`` swallowing ``kill`` errors)."""
        if self._violations:
            raise self._violations[0]

    def execute(self, payload: dict[str, Any], timeout_sec: float, req_id: Any = None) -> dict[str, Any]:
        del timeout_sec
        if self._in_execute:
            err = AssertionError(f"Concurrent execute() on FakeWorker #{self.worker_id}")
            self._violations.append(err)
            raise err
        self._in_execute = True
        try:
            start = self._scheduler.now
            if self._shutting_down:
                return error_dict(ec.SERVICE_SHUTDOWN, f"FakeWorker #{self.worker_id} is shutting down.", req_id=req_id)

            if self.child is None or not self.child.managed.is_alive():
                if self._spawn_delay_sec > 0.0:
                    self._scheduler.sleep(self._spawn_delay_sec)
                    if self._shutting_down:
                        return error_dict(ec.SERVICE_SHUTDOWN, f"FakeWorker #{self.worker_id} is shutting down.", req_id=req_id)
                self.child = _FakeChild()
                self.tasks_executed = 0
                self.pending_exit = False

            delay_ms = 10 + self._scheduler.choose(51, "worker_ms")
            self._scheduler.sleep(delay_ms / 1000.0)

            if self._shutting_down:
                return error_dict(ec.SERVICE_SHUTDOWN, f"FakeWorker #{self.worker_id} is shutting down.", req_id=req_id)

            child = self.child
            if child is None or not child.managed.is_alive():
                err = AssertionError(f"FakeWorker #{self.worker_id} lost its child mid-execute without shutdown")
                self._violations.append(err)
                raise err

            action = payload.get("action")
            if action == "reset_session":
                sid = payload.get("session_id")
                if isinstance(sid, str) and sid:
                    child.sessions.pop(sid, None)
                self.tasks_executed += 1
                reply: dict[str, Any] = {"status": "ok"}
                if req_id is not None:
                    reply["id"] = req_id
                return reply

            code = str(payload.get("code") or "")
            sid_raw = payload.get("session_id")
            use_sid = sid_raw if isinstance(sid_raw, str) and sid_raw else None

            if self._fault_picker is not None:
                fault_code = self._fault_picker(self, payload)
                if fault_code is not None:
                    if fault_code not in _SUPPORTED_FAULTS:
                        raise ValueError(f"Unsupported fake fault code: {fault_code!r}")
                    if fault_code in (ec.WORKER_CRASHED, ec.EXECUTION_TIMEOUT) and self._history is not None:
                        self._history.append(
                            FakeCallRecord(
                                worker_id=self.worker_id,
                                start=start,
                                end=self._scheduler.now,
                                session=use_sid,
                                name=cell_var_name(code),
                                seen=frozenset(),
                                session_reset=False,
                                died=True,
                            )
                        )
                    # Harsher than production on WORKER_SPAWN_FAILED: can drop a live child after run time.
                    self._drop_child()
                    return error_dict(fault_code, f"Simulated {fault_code} on worker #{self.worker_id}", req_id=req_id)

            raw_data = payload.get("data_json")
            data_bytes = bytes(raw_data) if isinstance(raw_data, (bytes, bytearray)) else None
            init_script = _normalize_init(payload.get("init_script"))
            reset_to_init = bool(payload.get("reset_to_init"))
            expect_namespace = bool(payload.get("expect_namespace"))

            if use_sid is None:
                names: dict[str, str] = {}
                created = False
            else:
                ns = child.sessions.get(use_sid)
                if ns is not None and ns.init_script != init_script:
                    del child.sessions[use_sid]
                    ns = None
                if ns is None:
                    ns = _FakeNamespace(init_script=init_script, names={})
                    child.sessions[use_sid] = ns
                    created = True
                else:
                    created = False
                    if reset_to_init:
                        ns.names.clear()
                names = ns.names

            seen = frozenset(names)
            result_val = eval_fake_cell(code, data_bytes, init_script, names)
            self.tasks_executed += 1

            session_reset = expect_namespace and created
            if self._history is not None:
                self._history.append(
                    FakeCallRecord(
                        worker_id=self.worker_id,
                        start=start,
                        end=self._scheduler.now,
                        session=use_sid,
                        name=cell_var_name(code),
                        seen=seen,
                        session_reset=session_reset,
                    )
                )
            body: dict[str, Any] = {"status": "ok", "result": result_val, "stdout": ""}
            if req_id is not None:
                body["id"] = req_id
            if session_reset:
                body["session_reset"] = True
            return {
                "id": req_id,
                "status": "ok",
                "result_json": dumps_response(body),
                "namespace_created": created,
                "session_reset": session_reset,
            }
        finally:
            self._in_execute = False


@contextmanager
def simulated_service(
    scheduler: Scheduler,
    worker_factory: Callable[[int], Any] | None = None,
) -> Generator[list[Any], None, None]:
    """Patch compute-service modules onto *scheduler* and swap ``BaseProcessWorker``.

    Yields the list of fake workers constructed while the context is active, and
    checks each worker's recorded invariants on normal exit.
    """
    factory = (lambda wid: FakeWorker(scheduler, wid)) if worker_factory is None else worker_factory
    created: list[Any] = []

    def _make_worker(
        worker_id: int,
        script_path: str = "",
        worker_name: str = "Worker",
        *,
        max_payload_bytes: int = 0,
        unpacker: Any = None,
        start: bool = True,
    ) -> Any:
        del script_path, worker_name, max_payload_bytes, unpacker, start
        w = factory(worker_id)
        created.append(w)
        return w

    orig_worker_cls = worker_base.BaseProcessWorker
    with patched(scheduler, (formula_mirror, formula_pool, worker_base, child_runtime)):
        worker_base.BaseProcessWorker = _make_worker  # type: ignore[assignment]
        try:
            yield created
        finally:
            worker_base.BaseProcessWorker = orig_worker_cls
    for worker in created:
        if isinstance(worker, FakeWorker):
            worker.check_invariants()


@contextmanager
def planted(owner: Any, method: str, old: str, new: str) -> Generator[None, None, None]:
    """Temporarily replace *old* with *new* in ``owner.method`` for a planted-fault test.

    Verifies *old* appears exactly once so upstream refactors fail loudly with a
    message naming the fault rather than silently running an unpatched method.
    Compiles the replacement at module level, so methods using zero-argument
    ``super()`` or ``__class__`` are not supported.
    """
    raw_orig = owner.__dict__[method]
    func = raw_orig.__func__ if isinstance(raw_orig, (staticmethod, classmethod)) else raw_orig
    src = textwrap.dedent(inspect.getsource(func))
    count = src.count(old)
    owner_name = getattr(owner, "__name__", repr(owner))
    if count != 1:
        raise AssertionError(
            f"Planted fault on {owner_name}.{method} ({old!r} -> {new!r}) expects {old!r} exactly once, found {count} times"
        )
    patched_src = "from __future__ import annotations\n" + src.replace(old, new, 1)
    mod = sys.modules[func.__module__]
    local_ns: dict[str, Any] = {}
    code_obj = compile(patched_src, f"<planted:{owner_name}.{method}>", "exec")
    exec(code_obj, mod.__dict__, local_ns)
    replacement: Any = local_ns[func.__name__]
    if isinstance(raw_orig, staticmethod) and not isinstance(replacement, staticmethod):
        replacement = staticmethod(replacement)
    elif isinstance(raw_orig, classmethod) and not isinstance(replacement, classmethod):
        replacement = classmethod(replacement)
    setattr(owner, method, replacement)
    try:
        yield
    finally:
        setattr(owner, method, raw_orig)


def resolve_seeds(seeds: Iterable[int] | int, *, respect_env: bool = True) -> list[int]:
    """Resolve the seed sequence, applying ``WRITERAGENT_COMPUTE_SEED`` and ``WRITERAGENT_COMPUTE_ORDERS``."""
    if respect_env:
        seed_env = os.environ.get(COMPUTE_SEED_ENV, "").strip()
        if seed_env:
            return [int(seed_env)]
        orders_env = os.environ.get(COMPUTE_ORDERS_ENV, "").strip()
        if orders_env:
            return list(range(int(orders_env)))
    if isinstance(seeds, int):
        return list(range(seeds))
    return list(seeds)


def _replay_command(seed: int, replay: str | None) -> str:
    if replay is not None:
        return f"{COMPUTE_SEED_ENV}={seed} {replay}"
    current = os.environ.get("PYTEST_CURRENT_TEST", "").strip()
    target = current.split(" ", 1)[0] if current else "tests/compute_service/test_pass_orders.py"
    return f"{COMPUTE_SEED_ENV}={seed} .venv/bin/python -m pytest {target}"


def run_orders(
    scenario: Callable[[OrderRun], object],
    seeds: Iterable[int] | int,
    *,
    respect_env: bool = True,
    replay: str | None = None,
) -> None:
    """Run *scenario* for each seed, stopping at the first failure with full diagnostics."""
    for seed in resolve_seeds(seeds, respect_env=respect_env):
        run = OrderRun(seed=seed)
        try:
            scenario(run)
        except Exception as exc:
            events_text = "\n".join(f"  {line}" for line in run.events) if run.events else "  (none)"
            trace_rows = run.scheduler.trace[-_TRACE_TAIL:] if run.scheduler is not None else []
            trace_text = (
                "\n".join(f"  t={t:.4f}s {name} @ {where}" for t, name, where in trace_rows)
                if trace_rows
                else "  (none)"
            )
            msg = (
                f"Order failed on seed={seed}\n"
                f"Failed check: {type(exc).__name__}: {exc}\n"
                f"Requests and replies ({len(run.events)}):\n{events_text}\n"
                f"Last {len(trace_rows)} trace steps:\n{trace_text}\n"
                f"Replay: {_replay_command(seed, replay)}"
            )
            raise OrderFailure(msg) from exc
