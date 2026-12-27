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
- :class:`SheetClient`: workbook client driving ``/v1/session/sync`` and
  ``/v1/session/results`` through a :class:`SheetTransport`, shared by
  pass-order, event-pair, and real-service mix suites.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import os
import sys
import textwrap
from typing import TYPE_CHECKING, Any, Protocol, cast

from compute_service import error_codes as ec
from compute_service import formula_mirror, formula_pool, worker_base
from compute_service.formula_mirror import MirrorShutdownError
from compute_service.json_forward import (
    CellOp,
    CellPos,
    CellsResultsReply,
    CellsResultsRequest,
    CellsSyncReply,
    CellsSyncRequest,
    DeleteCell,
    MoveCell,
    SetCell,
    dumps_response,
    parse_cells_sync,
)
from plugin.framework import child_runtime
from plugin.framework.child_runtime import Deadline, error_dict
from tests.harness.thread_scheduler import Scheduler, patched

if TYPE_CHECKING:
    from compute_service.formula_mirror import GeometricSessionManager

COMPUTE_SEED_ENV = "WRITERAGENT_COMPUTE_SEED"
COMPUTE_ORDERS_ENV = "WRITERAGENT_COMPUTE_ORDERS"
DIRECT_VAR_PREFIX = "_direct_"
SOFT_EXECUTION_TIMEOUT = "SOFT_EXECUTION_TIMEOUT"
RETIRE_AFTER_RUN = "RETIRE_AFTER_RUN"
_TRACE_TAIL = 40
_QUIET_LIMIT_SEC = 4.0
# Loose backstop while own-cell faults are active so an endless poll loop reports
# a quiet-limit failure before the scheduler's virtual-time cap trips.
_FAULT_QUIET_LIMIT_SEC = 15.0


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
        if key.startswith(DIRECT_VAR_PREFIX):
            continue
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
        SOFT_EXECUTION_TIMEOUT,
        RETIRE_AFTER_RUN,
    }
)


FaultPicker = Callable[["FakeWorker", dict[str, Any]], str | None]
CellEval = Callable[[str, bytes | None, str | None, dict[str, str]], str]
DataEncoder = Callable[[tuple[CellPos, ...], dict[CellPos, tuple[str, Any]]], bytes | None]


class FakeWorker:
    """In-memory worker matching the surface ``FormulaProcessPool`` uses on ``BaseProcessWorker``."""

    def __init__(
        self,
        scheduler: Scheduler,
        worker_id: int,
        *,
        fault_picker: FaultPicker | None = None,
        eval_cell: CellEval = eval_fake_cell,
        worker_name: str = "Formula worker",
        spawn_delay_sec: float = 0.0,
        kill_delay_sec: float = 0.0,
        history: list[FakeCallRecord] | None = None,
    ) -> None:
        self._scheduler = scheduler
        self.worker_id = worker_id
        self.worker_name = worker_name
        self._fault_picker = fault_picker
        self._eval_cell = eval_cell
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

    @property
    def is_busy(self) -> bool:
        return self._in_execute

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

            fault_code: str | None = None
            if self._fault_picker is not None:
                fault_code = self._fault_picker(self, payload)
                if fault_code is not None and fault_code not in _SUPPORTED_FAULTS:
                    raise ValueError(f"Unsupported fake fault code: {fault_code!r}")
                if fault_code is not None and fault_code not in (SOFT_EXECUTION_TIMEOUT, RETIRE_AFTER_RUN):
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

            session_reset = expect_namespace and created
            if fault_code == SOFT_EXECUTION_TIMEOUT:
                # Matches formula_worker._handle_request: worker stays alive and sends EXECUTION_TIMEOUT with result_json.
                self.tasks_executed += 1
                if self._history is not None:
                    self._history.append(
                        FakeCallRecord(
                            worker_id=self.worker_id,
                            start=start,
                            end=self._scheduler.now,
                            session=use_sid,
                            name=cell_var_name(code),
                            seen=frozenset(names),
                            session_reset=session_reset,
                            died=True,
                        )
                    )
                err_body: dict[str, Any] = {
                    "status": "error",
                    "code": ec.EXECUTION_TIMEOUT,
                    "error": f"Simulated soft {ec.EXECUTION_TIMEOUT} on worker #{self.worker_id}",
                    "stdout": "",
                }
                if req_id is not None:
                    err_body["id"] = req_id
                if session_reset:
                    err_body["session_reset"] = True
                return {
                    "id": req_id,
                    "status": "error",
                    "code": ec.EXECUTION_TIMEOUT,
                    "result_json": dumps_response(err_body),
                    "namespace_created": created,
                    "session_reset": session_reset,
                }

            seen = frozenset(names)
            result_val = self._eval_cell(code, data_bytes, init_script, names)
            self.tasks_executed += 1
            if fault_code == RETIRE_AFTER_RUN:
                # Matches BaseProcessWorker.execute marking pending_exit when a child replies with exiting=True.
                self.pending_exit = True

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


def format_order_diagnostics(run: OrderRun) -> str:
    """Format the request/reply log and trailing scheduler trace for a failure message."""
    events_text = "\n".join(f"  {line}" for line in run.events) if run.events else "  (none)"
    trace_rows = run.scheduler.trace[-_TRACE_TAIL:] if run.scheduler is not None else []
    trace_text = (
        "\n".join(f"  t={t:.4f}s {name} @ {where}" for t, name, where in trace_rows)
        if trace_rows
        else "  (none)"
    )
    return (
        f"Requests and replies ({len(run.events)}):\n{events_text}\n"
        f"Last {len(trace_rows)} trace steps:\n{trace_text}"
    )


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
            msg = (
                f"Order failed on seed={seed}\n"
                f"Failed check: {type(exc).__name__}: {exc}\n"
                f"{format_order_diagnostics(run)}\n"
                f"Replay: {_replay_command(seed, replay)}"
            )
            raise OrderFailure(msg) from exc


@dataclass
class ClientCell:
    """Client-side record of one ``=PY()`` cell's code, upstream dependencies, and optional data."""

    code: str
    deps: tuple[CellPos, ...]
    extra_data: int | None = None


class SheetTransport(Protocol):
    """Transport hook for :class:`SheetClient` (direct manager calls or HTTP)."""

    def sync(self, req: CellsSyncRequest) -> CellsSyncReply | None: ...

    def results(self, req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None: ...


class DirectSheetTransport:
    """In-process transport calling ``GeometricSessionManager`` directly."""

    def __init__(self, manager: GeometricSessionManager, session_id: str, *, deadline_sec: float = 5.0) -> None:
        self._manager = manager
        self._session_id = session_id
        self._deadline_sec = deadline_sec

    def sync(self, req: CellsSyncRequest) -> CellsSyncReply | None:
        return self._manager.sync(self._session_id, req, deadline=Deadline(self._deadline_sec))

    def results(self, req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
        del drop_reply
        reply, raw_list = self._manager.results(self._session_id, req, deadline=Deadline(self._deadline_sec))
        decoded: list[Any] = []
        for entry, raw_bytes in zip(reply["results"], raw_list):
            item = dict(entry)
            if item["status"] == "ok":
                item["result"] = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else None
            decoded.append(item)
        out = dict(reply)
        out["results"] = decoded
        return cast("CellsResultsReply", out)


def encode_dep_data(deps: tuple[CellPos, ...], values: dict[CellPos, tuple[str, Any]]) -> bytes | None:
    """Encode upstream cell values as a JSON list for fake-worker runs."""
    if not deps:
        return None
    items = [values[dep][1] if dep in values and values[dep][0] == "ok" else None for dep in deps]
    return dumps_response(items)


def _encode_cell_data(
    cell: ClientCell,
    values: dict[CellPos, tuple[str, Any]],
    encode_data: DataEncoder,
) -> bytes | None:
    if cell.extra_data is None:
        return encode_data(cell.deps, values)
    dep_vals = [values[dep][1] if dep in values and values[dep][0] == "ok" else None for dep in cell.deps]
    return dumps_response([cell.extra_data, *dep_vals])


def plain_run(
    cells: dict[CellPos, ClientCell],
    init_script: str | None,
    *,
    eval_cell: CellEval = eval_fake_cell,
    encode_data: DataEncoder = encode_dep_data,
) -> dict[CellPos, str]:
    """Evaluate *cells* sequentially from row 0 with an empty namespace table."""
    names: dict[str, str] = {}
    out: dict[CellPos, str] = {}
    values: dict[CellPos, tuple[str, Any]] = {}
    for pos in sorted(cells):
        cell = cells[pos]
        data_json = _encode_cell_data(cell, values, encode_data)
        digest = eval_cell(cell.code, data_json, init_script, names)
        out[pos] = digest
        values[pos] = ("ok", digest)
    return out


class SheetClient:
    """Workbook client driving ``/v1/session/sync`` and ``/v1/session/results`` through a :class:`SheetTransport`.

    Enforces Calc's three client rules:
    - Rule 1: Syncs go out one at a time under ``self.lock``; polling releases the lock across the call.
    - Rule 2: Any ``move`` or full resend bumps ``poll_epoch`` so in-flight polls are discarded and retried.
    - Rule 3: Before a full resend—and after ``unknown_session`` or ``out_of_order``—clear cached values
      and reset ``after`` to 0.
    """

    def __init__(
        self,
        choose: Callable[[int, str], int],
        now: Callable[[], float],
        transport: SheetTransport,
        lock: Any,
        *,
        record: Callable[[str], None] = lambda _msg: None,
        faults_active: bool = False,
        make_code: Callable[[str, int], str] = lambda var, ver: f"{var} = {ver}",
        encode_data: DataEncoder = encode_dep_data,
        eval_cell: CellEval = eval_fake_cell,
        quiet_limit_sec: float = _QUIET_LIMIT_SEC,
        fault_quiet_limit_sec: float = _FAULT_QUIET_LIMIT_SEC,
        max_cells: int | None = None,
        allow_transport_retry: bool = False,
        fast_quiet: bool = False,
        poll_lock: Any | None = None,
    ) -> None:
        self._choose = choose
        self._now = now
        self._transport = transport
        self.lock = lock
        # Serializes polls when multiple threads can call poll_once (matching formula_mirror's
        # single-poller assumption) while leaving self.lock free during results().
        self._poll_lock = poll_lock if poll_lock is not None else nullcontext()
        self._record = record
        self.faults_active = faults_active
        self._make_code = make_code
        self._encode_data = encode_data
        self._eval_cell = eval_cell
        self._quiet_limit_sec = quiet_limit_sec
        self._fault_quiet_limit_sec = fault_quiet_limit_sec
        self._max_cells = max_cells
        self._allow_transport_retry = allow_transport_retry
        self._fast_quiet = fast_quiet

        self.cells: dict[CellPos, ClientCell] = {}
        self.values: dict[CellPos, tuple[str, Any]] = {}
        self.init_script: str | None = None
        self.after: int = 0
        self.highest_seq: int = 0
        self.poll_epoch: int = 0
        self.sync_version: int = 0
        self.editor_done: bool = False
        self.last_edit_time: float = 0.0
        self.shutdown_started: bool = False

        self._needs_full_resend: bool = False
        self._target_pass_id: int | None = None
        self._pass_answered: set[CellPos] = set()
        self._pass_pending: bool = False

        self._next_var = 0
        self._next_ver = 1
        self._next_init = 1
        self._next_req = 1

    def _req_id(self, prefix: str) -> str:
        rid = f"{prefix}-{self._next_req}"
        self._next_req += 1
        return rid

    def _new_code(self, var_name: str | None = None) -> str:
        if var_name is None:
            var_name = f"v{self._next_var}"
            self._next_var += 1
        ver = self._next_ver
        self._next_ver += 1
        return self._make_code(var_name, ver)

    def _pick_deps(self, pos: CellPos) -> tuple[CellPos, ...]:
        above = [p for p in sorted(self.cells) if p < pos]
        if not above:
            return ()
        picked: list[CellPos] = []
        for cand in above:
            if self._choose(3, "add_dep") != 0:
                picked.append(cand)
        return tuple(picked)

    def _make_set_op(self, pos: CellPos) -> SetCell:
        cell = self.cells[pos]
        return SetCell(
            cell=pos,
            code=cell.code,
            data_json=_encode_cell_data(cell, self.values, self._encode_data),
            timeout_ms=None,
            waits_on=cell.deps,
            seen=self.after,
        )

    def _note_sync_pass(self, reply: CellsSyncReply) -> None:
        if reply["started"] and reply["pass_id"] is not None:
            self._target_pass_id = reply["pass_id"]
            self._pass_answered.clear()
            self._pass_pending = True
        elif reply["pass_id"] is not None and self._target_pass_id is None:
            self._target_pass_id = reply["pass_id"]

    def _send_sync_locked(
        self,
        *,
        partial: bool,
        cells: tuple[CellPos, ...] | None,
        ops: tuple[CellOp, ...],
        run: bool = False,
        reset: bool = False,
        bumps_poll_epoch: bool = False,
        label: str,
        update_edit_time: bool = False,
    ) -> bool:
        if self._allow_transport_retry and self._needs_full_resend and partial:
            if not self._full_resend_locked(reason="retry", update_edit_time=update_edit_time):
                return False
            if not run and not reset:
                return True
        if bumps_poll_epoch:
            self.poll_epoch += 1
        self.sync_version += 1
        req = CellsSyncRequest(
            req_id=self._req_id("s"),
            partial=partial,
            cells=cells,
            ops=ops,
            init_script=self.init_script,
            run=run,
            reset=reset,
        )
        try:
            reply = self._transport.sync(req)
        except MirrorShutdownError:
            if not self.shutdown_started:
                raise
            self._record(f"t={self._now():.3f} sync({label}) -> shutdown")
            return False
        if reply is None:
            if not self._allow_transport_retry:
                raise AssertionError(f"Sync ({label}) failed with no reply")
            self._needs_full_resend = True
            self._pass_pending = False
            self._record(f"t={self._now():.3f} sync({label}, partial={partial}, run={run}, reset={reset}) -> transport_error")
            return False
        self._record(f"t={self._now():.3f} sync({label}, partial={partial}, run={run}, reset={reset}) -> {reply['status']} pass={reply['pass_id']} started={reply['started']}")
        # No step produces out_of_order; highest_seq is kept for it because a full resend on a live
        # session keeps next_seq (formula_mirror.py:547-551), while a new session restarts at 1 (formula_mirror.py:470-471).
        if reply["status"] in ("unknown_session", "out_of_order"):
            if reply["status"] == "unknown_session":
                self.highest_seq = 0
            return self._full_resend_locked(reason=reply["status"], update_edit_time=update_edit_time)
        self._note_sync_pass(reply)
        if update_edit_time:
            self.last_edit_time = self._now()
        return True

    def _full_resend_locked(self, *, reason: str, reset: bool = False, update_edit_time: bool = False) -> bool:
        # Rule 2 & 3: forget all values, reset after=0, and invalidate in-flight polls.
        self.values.clear()
        self.after = 0
        self.poll_epoch += 1
        self.sync_version += 1
        self._target_pass_id = None
        self._pass_answered.clear()
        positions = tuple(sorted(self.cells))
        ops = tuple(self._make_set_op(pos) for pos in positions)
        req = CellsSyncRequest(
            req_id=self._req_id("full"),
            partial=False,
            cells=positions,
            ops=ops,
            init_script=self.init_script,
            run=False,
            reset=reset,
        )
        try:
            reply = self._transport.sync(req)
        except MirrorShutdownError:
            if not self.shutdown_started:
                raise
            self._record(f"t={self._now():.3f} full_resend({reason}) -> shutdown")
            return False
        if reply is None:
            if not self._allow_transport_retry:
                raise AssertionError(f"Full resend ({reason}) failed with no reply")
            self._needs_full_resend = True
            self._pass_pending = False
            self._record(f"t={self._now():.3f} full_resend({reason}, n={len(positions)}) -> transport_error")
            return False
        self._record(f"t={self._now():.3f} full_resend({reason}, n={len(positions)}) -> {reply['status']} pass={reply['pass_id']}")
        if reply["status"] != "ok":
            if not self._allow_transport_retry:
                raise AssertionError(f"Full resend failed with {reply!r}")
            self._needs_full_resend = True
            self._pass_pending = False
            return False
        # Only a new session assigns pass_id 1 (formula_mirror.py:470-471) and restarts seq at 1;
        # a full resend on a live session keeps next_seq (formula_mirror.py:547-551).
        if reply["pass_id"] == 1:
            self.highest_seq = 0
        self._needs_full_resend = False
        self._note_sync_pass(reply)
        if update_edit_time:
            self.last_edit_time = self._now()
        return True

    def _rekey_move_locked(self, move_map: dict[CellPos, CellPos]) -> None:
        new_cells: dict[CellPos, ClientCell] = {}
        for pos, cell in self.cells.items():
            dst = move_map.get(pos, pos)
            new_deps = tuple(sorted(move_map.get(d, d) for d in cell.deps))
            new_cells[dst] = ClientCell(code=cell.code, deps=new_deps, extra_data=cell.extra_data)
        self.cells = new_cells
        self.values = {move_map.get(pos, pos): val for pos, val in self.values.items()}
        self._pass_answered = {move_map.get(pos, pos) for pos in self._pass_answered}

    def apply_recorded_sync(self, body: dict[str, Any]) -> bool:
        """Apply one recorded ``/v1/session/sync`` JSON body through this client's normal rules."""
        raw_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
        parsed = parse_cells_sync(raw_bytes, "application/json")
        with self.lock:
            raw_init = parsed.init_script
            self.init_script = raw_init.strip() if isinstance(raw_init, str) and raw_init.strip() else None
            if not parsed.partial:
                self.cells = {
                    op.cell: ClientCell(code=op.code, deps=op.waits_on)
                    for op in parsed.ops
                    if isinstance(op, SetCell)
                }
                return self._full_resend_locked(reason="replay", reset=parsed.reset)

            move_map = {op.src: op.dst for op in parsed.ops if isinstance(op, MoveCell)}
            if move_map:
                self._rekey_move_locked(move_map)
            ops_out: list[CellOp] = []
            for op in parsed.ops:
                if isinstance(op, MoveCell):
                    ops_out.append(op)
                elif isinstance(op, DeleteCell):
                    self.cells.pop(op.cell, None)
                    self.values.pop(op.cell, None)
                    self._pass_answered.discard(op.cell)
                    ops_out.append(op)
                elif isinstance(op, SetCell):
                    self.cells[op.cell] = ClientCell(code=op.code, deps=op.waits_on)
                    ops_out.append(self._make_set_op(op.cell))
            return self._send_sync_locked(
                partial=True,
                cells=None,
                ops=tuple(ops_out),
                run=parsed.run,
                reset=parsed.reset,
                bumps_poll_epoch=bool(move_map),
                label="replay",
            )

    def start_initial_snapshot(self) -> None:
        with self.lock:
            for row in range(3):
                pos = (0, row, 0)
                deps = self._pick_deps(pos)
                self.cells[pos] = ClientCell(code=self._new_code(), deps=deps)
            self._full_resend_locked(reason="init", update_edit_time=True)

    def start_chain_snapshot(self, count: int = 3) -> None:
        """Create *count* cells in column 0 where each cell waits on the one above it."""
        with self.lock:
            for row in range(count):
                pos = (0, row, 0)
                deps = ((0, row - 1, 0),) if row > 0 else ()
                self.cells[pos] = ClientCell(code=self._new_code(), deps=deps)
            self._full_resend_locked(reason="init_chain", update_edit_time=True)

    def _edit_code_locked(self) -> None:
        positions = sorted(self.cells)
        pos = positions[self._choose(len(positions), "edit_pos")]
        old = self.cells[pos]
        self.cells[pos] = ClientCell(code=self._new_code(cell_var_name(old.code)), deps=old.deps, extra_data=old.extra_data)
        self._send_sync_locked(partial=True, cells=None, ops=(self._make_set_op(pos),), label=f"edit {pos}", update_edit_time=True)

    def _edit_data_locked(self) -> None:
        positions = sorted(self.cells)
        pos = positions[self._choose(len(positions), "edit_data_pos")]
        old = self.cells[pos]
        self.cells[pos] = ClientCell(code=old.code, deps=old.deps, extra_data=(old.extra_data or 0) + 1)
        self._send_sync_locked(partial=True, cells=None, ops=(self._make_set_op(pos),), label=f"data {pos}", update_edit_time=True)

    def _add_cell_locked(self) -> None:
        used_rows = {pos[1] for pos in self.cells}
        max_row = max(used_rows) if used_rows else 0
        free_rows = [r for r in range(max_row + 3) if r not in used_rows]
        row = free_rows[self._choose(len(free_rows), "add_row")]
        pos = (0, row, 0)
        deps = self._pick_deps(pos)
        self.cells[pos] = ClientCell(code=self._new_code(), deps=deps)
        self._send_sync_locked(partial=True, cells=None, ops=(self._make_set_op(pos),), label=f"add {pos}", update_edit_time=True)

    def _delete_cell_locked(self) -> None:
        if len(self.cells) <= 1:
            # Keep at least one cell so Check 1 stays non-vacuous.
            self._edit_code_locked()
            return
        positions = sorted(self.cells)
        pos = positions[self._choose(len(positions), "del_pos")]
        del self.cells[pos]
        self.values.pop(pos, None)
        self._pass_answered.discard(pos)
        ops: list[CellOp] = [DeleteCell(cell=pos)]
        for other_pos in sorted(self.cells):
            other = self.cells[other_pos]
            if pos in other.deps:
                new_deps = tuple(d for d in other.deps if d != pos)
                self.cells[other_pos] = ClientCell(code=other.code, deps=new_deps, extra_data=other.extra_data)
                ops.append(self._make_set_op(other_pos))
        self._send_sync_locked(partial=True, cells=None, ops=tuple(ops), label=f"del {pos}", update_edit_time=True)

    def _move_down_locked(self) -> None:
        positions = sorted(self.cells)
        max_row = max(pos[1] for pos in positions)
        insert_at = self._choose(max_row + 1, "insert_row")
        move_map: dict[CellPos, CellPos] = {
            pos: (pos[0], pos[1] + 1, pos[2]) for pos in positions if pos[1] >= insert_at
        }
        if not move_map:
            return
        self._rekey_move_locked(move_map)
        ops_move: tuple[CellOp, ...] = tuple(MoveCell(src=src, dst=dst) for src, dst in sorted(move_map.items()))
        self._send_sync_locked(
            partial=True,
            cells=None,
            ops=ops_move,
            bumps_poll_epoch=True,
            label=f"insert_row@{insert_at}",
            update_edit_time=True,
        )

    def _run_all_locked(self) -> None:
        self._send_sync_locked(partial=True, cells=None, ops=(), run=True, label="run", update_edit_time=True)

    def _reset_all_locked(self) -> None:
        self._send_sync_locked(partial=True, cells=None, ops=(), reset=True, label="reset", update_edit_time=True)

    def _change_init_script_locked(self) -> None:
        if self.init_script is not None and self._choose(3, "clear_init") == 0:
            self.init_script = None
        else:
            self.init_script = f"INIT = {self._next_init}"
            self._next_init += 1
        self._send_sync_locked(partial=True, cells=None, ops=(), label=f"init={self.init_script!r}", update_edit_time=True)

    def edit_code(self) -> None:
        with self.lock:
            self._edit_code_locked()

    def edit_data(self) -> None:
        with self.lock:
            self._edit_data_locked()

    def add_cell(self) -> None:
        with self.lock:
            self._add_cell_locked()

    def delete_cell(self) -> None:
        with self.lock:
            self._delete_cell_locked()

    def move_down(self) -> None:
        with self.lock:
            self._move_down_locked()

    def run_all(self) -> None:
        with self.lock:
            self._run_all_locked()

    def reset_all(self) -> None:
        with self.lock:
            self._reset_all_locked()

    def change_init_script(self) -> None:
        with self.lock:
            self._change_init_script_locked()

    def full_resend(self, *, reason: str = "full_resend") -> None:
        with self.lock:
            self._full_resend_locked(reason=reason, update_edit_time=True)

    def sync_noop_locked(self, *, label: str = "noop") -> None:
        """Send an empty partial sync while holding ``self.lock`` (triggers refill on ``unknown_session``)."""
        self._send_sync_locked(partial=True, cells=None, ops=(), label=label, update_edit_time=True)

    def do_edit_step(self, *, allow_poll: bool) -> None:
        # Weighted mix favoring edits, moves, deletes, run/reset/init, and (when single-threaded) polls.
        choices = [
            "edit_code",
            "edit_code",
            "edit_code",
            "add_cell",
            "delete_cell",
            "insert_row",
            "run",
            "reset",
            "init_script",
        ]
        if allow_poll:
            choices.extend(["poll", "poll", "lost_poll"])
        action = choices[self._choose(len(choices), "step_kind")]

        if action in ("poll", "lost_poll"):
            if self._fast_quiet and not self._pass_pending:
                action = "edit_code"
            elif action == "poll":
                self.poll_once(drop_reply=False)
                return
            else:
                self.poll_once(drop_reply=True)
                self.poll_once(drop_reply=False)
                return

        with self.lock:
            if action == "add_cell" and self._max_cells is not None and len(self.cells) >= self._max_cells:
                action = "edit_code"
            if action == "edit_code":
                self._edit_code_locked()
            elif action == "add_cell":
                self._add_cell_locked()
            elif action == "delete_cell":
                self._delete_cell_locked()
            elif action == "insert_row":
                self._move_down_locked()
            elif action == "run":
                self._run_all_locked()
            elif action == "reset":
                self._reset_all_locked()
            elif action == "init_script":
                self._change_init_script_locked()

    def poll_once(self, *, drop_reply: bool = False) -> bool:
        """Poll once without holding ``self.lock``, then apply the reply under ``self.lock``.

        Returns True when edits have finished, no sync landed during this poll,
        the reply was applied cleanly, the pass is quiet, and no dependent resends occurred
        (or when ``shutdown_started`` stopped the manager).
        """
        with self._poll_lock:
            return self._poll_once_serialized(drop_reply=drop_reply)

    def _poll_once_serialized(self, *, drop_reply: bool) -> bool:
        with self.lock:
            after = self.after
            sent_epoch = self.poll_epoch
            sent_sync_version = self.sync_version

        req = CellsResultsRequest(req_id=self._req_id("r"), after=after)
        try:
            reply = self._transport.results(req, drop_reply=drop_reply)
        except MirrorShutdownError:
            if not self.shutdown_started:
                raise
            self._record(f"t={self._now():.3f} poll(after={after}) -> shutdown")
            return True

        with self.lock:
            if self.shutdown_started:
                return True
            if reply is None:
                if not self._allow_transport_retry:
                    raise AssertionError("Poll failed with no reply")
                self._record(f"t={self._now():.3f} poll(after={after}) -> transport_error")
                if self.editor_done:
                    self._check_quiet_deadline_locked(running=True)
                return False
            if sent_epoch != self.poll_epoch:
                # Rule 2: a move or full resend went out while this poll was in flight.
                self._record(f"t={self._now():.3f} poll(after={after}) -> discarded (stale epoch)")
                return False
            if drop_reply:
                self._record(f"t={self._now():.3f} poll(after={after}) -> lost reply (n={len(reply['results'])})")
                return False

            status = reply["status"]
            items = reply["results"]
            self._record(f"t={self._now():.3f} poll(after={after}) -> {status} running={reply['running']} n={len(items)}")

            if status in ("unknown_session", "out_of_order"):
                if status == "unknown_session":
                    self.highest_seq = 0
                self._full_resend_locked(reason=f"poll:{status}")
                return False

            changed_positions: set[CellPos] = set()
            for entry in items:
                seq = entry["seq"]
                assert seq > self.highest_seq, f"seq did not strictly increase: got {seq} after {self.highest_seq}"
                self.highest_seq = seq
                self.after = seq

                pos: CellPos = (entry["cell"][0], entry["cell"][1], entry["cell"][2])
                cell_status = entry["status"]
                if cell_status == "ok":
                    new_val: tuple[str, Any] = ("ok", entry.get("result"))
                else:
                    new_val = (cell_status, entry.get("error"))
                if self._target_pass_id is not None and entry["pass_id"] >= self._target_pass_id:
                    self._pass_answered.add(pos)
                if pos in self.cells and self.values.get(pos) != new_val:
                    self.values[pos] = new_val
                    changed_positions.add(pos)

            resent = False
            if changed_positions:
                dep_ops: list[CellOp] = []
                for pos in sorted(self.cells):
                    if any(dep in changed_positions for dep in self.cells[pos].deps):
                        dep_ops.append(self._make_set_op(pos))
                if dep_ops:
                    resent = True
                    self._send_sync_locked(partial=True, cells=None, ops=tuple(dep_ops), label=f"resend_deps({len(dep_ops)})")

            if self._fast_quiet:
                all_answered = self._target_pass_id is not None and set(self.cells).issubset(self._pass_answered)
                pass_done = (
                    not resent
                    and sent_sync_version == self.sync_version
                    and (all_answered or (not reply["running"] and self._target_pass_id is None))
                )
                if pass_done:
                    self._pass_pending = False
                    if self.editor_done:
                        return True
            elif self.editor_done and not items and not resent and not reply["running"] and sent_sync_version == self.sync_version:
                self._pass_pending = False
                return True

            if self.editor_done:
                self._check_quiet_deadline_locked(running=reply["running"])
            return False

    def _check_quiet_deadline_locked(self, *, running: bool) -> None:
        limit = self._fault_quiet_limit_sec if self.faults_active else self._quiet_limit_sec
        elapsed = self._now() - self.last_edit_time
        if elapsed > limit:
            raise AssertionError(
                f"Sheet not quiet within {limit:.1f}s after last edit (elapsed={elapsed:.3f}s, running={running}, after={self.after})"
            )

    def wait_until_quiet(self) -> None:
        """Poll until the sheet reports quiet (or shutdown stopped the manager)."""
        with self.lock:
            self.editor_done = True
            self.last_edit_time = max(self.last_edit_time, self._now())
        while not self.poll_once(drop_reply=False):
            pass

    def send_recovery_run(self) -> bool:
        with self.lock:
            self.faults_active = False
            self.editor_done = True
            ok = self._send_sync_locked(partial=True, cells=None, ops=(), run=True, label="recovery_run")
            self.last_edit_time = self._now()
            return ok

    def resume_editing(self) -> None:
        with self.lock:
            self.editor_done = False

    def check_every_cell_answered(self, *, allowed_statuses: frozenset[str] | None = None) -> None:
        missing = [pos for pos in sorted(self.cells) if pos not in self.values]
        assert not missing, f"Cells missing an answer: {missing}"
        if allowed_statuses is not None:
            for pos in sorted(self.cells):
                status, detail = self.values[pos]
                assert status in allowed_statuses, (
                    f"Cell {pos} ended with unexpected status={status!r}, detail={detail!r}"
                )

    def check_matches_plain_run(self) -> None:
        self.check_every_cell_answered()
        expected = plain_run(self.cells, self.init_script, eval_cell=self._eval_cell, encode_data=self._encode_data)
        for pos in sorted(self.cells):
            status, got = self.values[pos]
            assert status == "ok", f"Cell {pos} ended with status={status!r}, detail={got!r}"
            assert got == expected[pos], f"Cell {pos} value mismatch: got {got!r}, expected {expected[pos]!r}"


def assert_clean_shutdown(
    pool: formula_pool.FormulaProcessPool,
    manager: GeometricSessionManager,
    created_workers: list[Any],
) -> None:
    """Check 3: verify no leases, gates, sessions, or live workers remain after shutdown."""
    assert not pool._leased, f"Leased workers left after shutdown: {pool._leased!r}"
    assert not pool._session_locks, f"Session gates left after shutdown: {pool._session_locks!r}"
    assert not pool._recycling, f"Recycling marks left after shutdown: {pool._recycling!r}"
    assert not pool._sessions, f"Pool sessions left after shutdown: {pool._sessions!r}"
    assert not manager._sessions, f"Manager sessions left after shutdown: {manager._sessions!r}"
    assert not manager._draining, f"Draining sessions left after shutdown: {manager._draining!r}"
    assert all(not w.is_alive() for w in created_workers), "Workers still alive after shutdown"
