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
- :class:`SheetClient`: workbook client driving ``/v1/session/sync`` and
  ``/v1/session/results`` through a :class:`SheetTransport`, shared by
  pass-order, event-pair, and real-service mix suites.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
import hashlib
import json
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

DIRECT_VAR_PREFIX = "_direct_"
SOFT_EXECUTION_TIMEOUT = "SOFT_EXECUTION_TIMEOUT"
RETIRE_AFTER_RUN = "RETIRE_AFTER_RUN"
_QUIET_LIMIT_SEC = 4.0
# Loose backstop while own-cell faults are active so an endless poll loop reports
# a quiet-limit failure before the scheduler's virtual-time cap trips.
_FAULT_QUIET_LIMIT_SEC = 15.0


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


# Maps each fake-cell digest produced by eval_fake_cell to the variable name that made it, so
# SheetClient can check that accepted results belong to the cell at that position. Cleared on
# entry to simulated_service so long fuzz workers do not grow it unboundedly.
MADE_BY: dict[str, str] = {}


def eval_fake_cell(
    code: str,
    data_json: bytes | None,
    init_script: str | None,
    names: dict[str, str],
) -> str:
    """Hash *code*, *data_json*, *init_script*, and *names* (omitting *names* for ``q``-prefixed data-only cells), then add this cell's name."""
    var_name = cell_var_name(code)
    h = hashlib.blake2b(digest_size=8)
    h.update((init_script or "").encode("utf-8"))
    h.update(b"\x00")
    h.update(code.encode("utf-8"))
    h.update(b"\x00")
    h.update(data_json if data_json is not None else b"")
    h.update(b"\x00")
    if not var_name.startswith("q"):
        for key, val in sorted(names.items()):
            if key.startswith(DIRECT_VAR_PREFIX):
                continue
            h.update(key.encode("utf-8"))
            h.update(b"=")
            h.update(val.encode("utf-8"))
            h.update(b"\x00")
    digest = h.hexdigest()
    names[var_name] = digest
    MADE_BY[digest] = var_name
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
    *,
    allow_wait_timeout: Callable[[], bool] | None = None,
) -> Generator[list[Any], None, None]:
    """Patch compute-service modules onto *scheduler* and swap ``BaseProcessWorker``.

    Yields the list of fake workers constructed while the context is active, clears
    :data:`MADE_BY` on entry, checks each worker's recorded invariants on normal exit,
    and fails if ``GeometricSessionManager._wait_cell_unlocked`` hits ``cell_wait_sec``
    for a cell that already has code unless *allow_wait_timeout* returns True.
    """
    MADE_BY.clear()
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
    orig_wait_cell = formula_mirror.GeometricSessionManager._wait_cell_unlocked
    wait_violations: list[AssertionError] = []

    def _checked_wait_cell(
        self: GeometricSessionManager,
        session: Any,
        pass_obj: Any,
        ready: Callable[[CellPos, Any], bool],
    ) -> tuple[CellPos, Any] | None:
        waited = orig_wait_cell(self, session, pass_obj, ready)
        if waited is not None:
            pos, cell = waited
            if cell.code is not None and not ready(pos, cell) and not (allow_wait_timeout is not None and allow_wait_timeout()):
                # Record rather than raise here because GeometricSessionManager._run_session catches Exception.
                wait_violations.append(
                    AssertionError(
                        f"_wait_cell_unlocked hit cell_wait_sec limit on {pos} (code present, ready still False)"
                    )
                )
        return waited

    with patched(scheduler, (formula_mirror, formula_pool, worker_base, child_runtime)):
        worker_base.BaseProcessWorker = _make_worker  # type: ignore[assignment]
        formula_mirror.GeometricSessionManager._wait_cell_unlocked = _checked_wait_cell  # type: ignore[method-assign]
        try:
            yield created
        finally:
            formula_mirror.GeometricSessionManager._wait_cell_unlocked = orig_wait_cell  # type: ignore[method-assign]
            worker_base.BaseProcessWorker = orig_worker_cls
    for worker in created:
        if isinstance(worker, FakeWorker):
            worker.check_invariants()
    if wait_violations:
        raise wait_violations[0]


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
        self._late: set[CellPos] = set()
        self._last_edit: CellPos | None = None
        self._dep_odds: int = (4, 2, 1)[choose(3, "dep_odds")]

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
            prefix = "q" if self._choose(2, "data_only") == 0 else "v"
            var_name = f"{prefix}{self._next_var}"
            self._next_var += 1
        ver = self._next_ver
        self._next_ver += 1
        return self._make_code(var_name, ver)

    def _free_pos(self) -> CellPos:
        sheet = int(self._choose(4, "sheet") == 0)
        col = int(self._choose(4, "col") == 0)
        used = {p[1] for p in self.cells if p[0] == sheet and p[2] == col}
        nxt = (max(used) + 1) if used else 0
        if self._choose(3, "free_row") != 0:
            return (sheet, nxt, col)
        free = [r for r in range(nxt + 2) if r not in used]
        return (sheet, free[self._choose(len(free), "free_row_pick")], col)

    def _pick_deps(self, pos: CellPos) -> tuple[CellPos, ...]:
        above = [p for p in sorted(self.cells) if p < pos]
        if not above:
            return ()
        return tuple(cand for cand in above if self._choose(6, "add_dep") < self._dep_odds)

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
        # A batch with run or reset after a transport error can produce out_of_order after the
        # retry full resend. out_of_order comes from a live session, which keeps its sequence
        # numbers, so only unknown_session resets highest_seq.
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
        ops = tuple(self._make_set_op(pos) for pos in positions if pos not in self._late)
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
        # Only a new session assigns pass_id 1 and restarts seq at 1; a full resend on a live
        # session keeps next_seq (GeometricSessionManager.sync).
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
        self._late = {move_map.get(pos, pos) for pos in self._late}
        self._last_edit = None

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
                self._late.clear()
                self._last_edit = None
                if parsed.cells is not None:
                    for pos in parsed.cells:
                        if pos not in self.cells:
                            self.cells[pos] = ClientCell(code="", deps=())
                            self._late.add(pos)
                return self._full_resend_locked(reason="replay", reset=parsed.reset)

            if parsed.cells is not None:
                wanted = set(parsed.cells)
                for pos in list(self.cells):
                    if pos not in wanted:
                        del self.cells[pos]
                        self.values.pop(pos, None)
                        self._pass_answered.discard(pos)
                        self._late.discard(pos)
                        if self._last_edit == pos:
                            self._last_edit = None
                for pos in parsed.cells:
                    if pos not in self.cells:
                        self.cells[pos] = ClientCell(code="", deps=())
                        self._late.add(pos)

            move_map = {op.src: op.dst for op in parsed.ops if isinstance(op, MoveCell)}
            # Match formula_mirror._stage_mirror: process ops in order, applying all moves at the first MoveCell.
            moves_applied = False
            ops_out: list[CellOp] = []
            for op in parsed.ops:
                if isinstance(op, MoveCell):
                    if not moves_applied and move_map:
                        moves_applied = True
                        self._rekey_move_locked(move_map)
                    ops_out.append(op)
                elif isinstance(op, DeleteCell):
                    self.cells.pop(op.cell, None)
                    self.values.pop(op.cell, None)
                    self._pass_answered.discard(op.cell)
                    self._late.discard(op.cell)
                    if self._last_edit == op.cell:
                        self._last_edit = None
                    ops_out.append(op)
                elif isinstance(op, SetCell):
                    self.cells[op.cell] = ClientCell(code=op.code, deps=op.waits_on)
                    self._late.discard(op.cell)
                    ops_out.append(self._make_set_op(op.cell))
            return self._send_sync_locked(
                partial=True,
                cells=parsed.cells,
                ops=tuple(ops_out),
                run=parsed.run,
                reset=parsed.reset,
                bumps_poll_epoch=bool(move_map),
                label="replay",
            )

    def start_initial_snapshot(self) -> None:
        with self.lock:
            n = 3 + self._choose(6, "init_cells")
            for _idx in range(n):
                pos = self._free_pos()
                self.cells[pos] = ClientCell(code=self._new_code(), deps=self._pick_deps(pos))
            self._full_resend_locked(reason="init", update_edit_time=True)

    def start_chain_snapshot(self, count: int = 3) -> None:
        """Create *count* cells in column 0 where each cell waits on the one above it.

        Uses ``v``-prefixed names so deterministic event-pair sweeps still depend on the worker namespace.
        """
        with self.lock:
            for row in range(count):
                pos = (0, row, 0)
                deps = ((0, row - 1, 0),) if row > 0 else ()
                var_name = f"v{self._next_var}"
                self._next_var += 1
                self.cells[pos] = ClientCell(code=self._new_code(var_name), deps=deps)
            self._full_resend_locked(reason="init_chain", update_edit_time=True)

    def _edit_code_locked(self) -> None:
        positions = sorted(self.cells)
        pos = positions[self._choose(len(positions), "edit_pos")]
        old = self.cells[pos]
        self.cells[pos] = ClientCell(code=self._new_code(cell_var_name(old.code)), deps=old.deps, extra_data=old.extra_data)
        self._late.discard(pos)
        self._last_edit = pos
        self._send_sync_locked(partial=True, cells=None, ops=(self._make_set_op(pos),), label=f"edit {pos}", update_edit_time=True)

    def _edit_data_locked(self) -> None:
        positions = sorted(self.cells)
        pos = positions[self._choose(len(positions), "edit_data_pos")]
        old = self.cells[pos]
        self.cells[pos] = ClientCell(code=old.code, deps=old.deps, extra_data=(old.extra_data or 0) + 1)
        self._late.discard(pos)
        self._last_edit = pos
        self._send_sync_locked(partial=True, cells=None, ops=(self._make_set_op(pos),), label=f"data {pos}", update_edit_time=True)

    def _add_cell_locked(self) -> None:
        pos = self._free_pos()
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
        self._late.discard(pos)
        if self._last_edit == pos:
            self._last_edit = None
        ops: list[CellOp] = [DeleteCell(cell=pos)]
        for other_pos in sorted(self.cells):
            other = self.cells[other_pos]
            if pos in other.deps:
                new_deps = tuple(d for d in other.deps if d != pos)
                self.cells[other_pos] = ClientCell(code=other.code, deps=new_deps, extra_data=other.extra_data)
                if other_pos not in self._late:
                    ops.append(self._make_set_op(other_pos))
        self._send_sync_locked(partial=True, cells=None, ops=tuple(ops), label=f"del {pos}", update_edit_time=True)

    def _send_ops_locked(
        self,
        *,
        delete: set[CellPos],
        move_map: dict[CellPos, CellPos],
        edit: set[CellPos],
        label: str,
        run: bool = False,
        reset: bool = False,
    ) -> None:
        """One sync: deletes, then all moves at once, then the cells that changed. *edit* names cells by their old place."""
        if len(self.cells) - len(delete) < 1:
            return
        ops: list[CellOp] = [DeleteCell(cell=pos) for pos in sorted(delete)]
        for pos in delete:
            del self.cells[pos]
            self.values.pop(pos, None)
            self._pass_answered.discard(pos)
            self._late.discard(pos)
            if self._last_edit == pos:
                self._last_edit = None
        move_map = {src: dst for src, dst in move_map.items() if src in self.cells and src != dst}
        touched = {move_map.get(pos, pos) for pos in edit if pos in self.cells}
        for pos, cell in self.cells.items():
            if any(dep in delete for dep in cell.deps):
                cell.deps = tuple(dep for dep in cell.deps if dep not in delete)
                touched.add(move_map.get(pos, pos))
        for pos in edit & set(self.cells):
            self.cells[pos].code = self._new_code(cell_var_name(self.cells[pos].code))
        if move_map:
            ops += [MoveCell(src=src, dst=dst) for src, dst in sorted(move_map.items())]
            # The data of a cell lists what it reads from top to bottom, so a swap can change it.
            for pos, cell in self.cells.items():
                moved = [move_map.get(dep, dep) for dep in cell.deps]
                if moved != sorted(moved):
                    touched.add(move_map.get(pos, pos))
            self._rekey_move_locked(move_map)
            for pos, cell in self.cells.items():
                # The clients only read upward, so a cell that landed above one it read lets go of it.
                if any(dep >= pos for dep in cell.deps):
                    cell.deps = tuple(dep for dep in cell.deps if dep < pos)
                    touched.add(pos)
        ops += [self._make_set_op(pos) for pos in sorted(touched) if pos not in self._late]
        if ops or run or reset:
            self._send_sync_locked(
                partial=True,
                cells=None,
                ops=tuple(ops),
                run=run,
                reset=reset,
                bumps_poll_epoch=bool(move_map),
                label=label,
                update_edit_time=True,
            )

    def _move_down_locked(self) -> None:
        self.insert_or_delete_locked(insert=True)

    def insert_or_delete_locked(self, *, insert: bool) -> None:
        """Insert or delete a whole row or column of one sheet. A delete right after an edit takes the edited cell's line."""
        positions = sorted(self.cells)
        at = positions[self._choose(len(positions), "line_at")]
        if not insert and self._last_edit is not None:
            at, self._last_edit = self._last_edit, None
        axis = 1 + (self._choose(4, "axis") == 3)
        gone = set() if insert else {p for p in positions if p[0] == at[0] and p[axis] == at[axis]}
        step = 1 if insert else -1
        moves = {
            p: (p[0], p[1] + step, p[2]) if axis == 1 else (p[0], p[1], p[2] + step)
            for p in positions
            if p[0] == at[0] and p not in gone and p[axis] >= at[axis]
        }
        self._send_ops_locked(delete=gone, move_map=moves, edit=set(), label=f"{'insert' if insert else 'delete'} {'row' if axis == 1 else 'col'} at {at}")

    def _some(self, odds: int) -> set[CellPos]:
        return {pos for pos in sorted(self.cells) if self._choose(odds, "some") == 0}

    def swap_locked(self) -> None:
        """Swap two cells, or two sheets."""
        positions = sorted(self.cells)
        if self._choose(4, "swap_sheets") == 3:
            moves = {p: (1 - p[0], p[1], p[2]) for p in positions}
        elif len(positions) < 2:
            moves = {}
        else:
            first = self._choose(len(positions), "swap")
            second = (first + 1 + self._choose(len(positions) - 1, "swap_other")) % len(positions)
            x, y = positions[first], positions[second]
            moves = {x: y, y: x}
        self._send_ops_locked(delete=set(), move_map=moves, edit=set(), label=f"swap {sorted(moves.items())[:2]}")

    def batch_locked(self) -> None:
        """What a paste or an Undo sends: deletes, a shift and edits in one request."""
        positions = sorted(self.cells)
        delete = self._some(4)
        if len(delete) == len(positions):
            delete.discard(positions[-1])
        moves = {p: (p[0], p[1] + 1, p[2]) for p in positions if p[0] == 0 and p[1] >= 1} if self._choose(2, "batch_move") == 0 else {}
        self._send_ops_locked(
            delete=delete,
            move_map=moves,
            edit=self._some(3),
            run=self._choose(5, "batch_run") == 0,
            reset=self._choose(9, "batch_reset") == 0,
            label=f"batch del={sorted(delete)}",
        )

    def announce_late_locked(self) -> None:
        """Name a new cell in the cell list without its code. Its code follows in a later request."""
        pos = self._free_pos()
        self.cells[pos] = ClientCell(code=self._new_code(), deps=self._pick_deps(pos))
        self._late.add(pos)
        self._send_sync_locked(partial=True, cells=tuple(sorted(self.cells)), ops=(), label=f"announce {pos}", update_edit_time=True)

    def send_late_locked(self) -> bool:
        late, self._late = sorted(self._late), set()
        if not late:
            return True
        ok = self._send_sync_locked(partial=True, cells=None, ops=tuple(self._make_set_op(pos) for pos in late), label=f"late code {late}", update_edit_time=True)
        if not ok:
            self._late.update(late)
        return ok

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

    def delete_line(self) -> None:
        with self.lock:
            self.insert_or_delete_locked(insert=False)

    def swap(self) -> None:
        with self.lock:
            self.swap_locked()

    def batch(self) -> None:
        with self.lock:
            self.batch_locked()

    def _late_step_locked(self) -> None:
        if self._late and self._choose(2, "late_send") == 0:
            self.send_late_locked()
        elif self._max_cells is None or len(self.cells) < self._max_cells:
            self.announce_late_locked()
        elif self._late:
            self.send_late_locked()
        else:
            self._edit_code_locked()

    def late_code(self) -> None:
        with self.lock:
            self._late_step_locked()

    def send_late(self) -> bool:
        with self.lock:
            return self.send_late_locked()

    def drop_late(self) -> None:
        """Remove cells still awaiting code so a truncated replay can run plain_run."""
        with self.lock:
            for pos in self._late:
                self.cells.pop(pos, None)
                self.values.pop(pos, None)
                self._pass_answered.discard(pos)
                if self._last_edit == pos:
                    self._last_edit = None
            self._late.clear()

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
        # Weighted mix favoring edits, moves, deletes, swaps, batches, late code, run/reset/init, and (when single-threaded) polls.
        choices = [
            "edit_code",
            "edit_code",
            "edit_code",
            "add_cell",
            "delete_cell",
            "insert_row",
            "insert_row",
            "delete_line",
            "delete_line",
            "swap",
            "batch",
            "late",
            "refill",
            "run",
            "reset",
            "init_script",
        ]
        if allow_poll:
            choices.extend(["poll", "poll", "lost_poll"])
        with self.lock:
            has_last_edit = self._last_edit is not None
        if has_last_edit and self._choose(2, "after_edit") == 0:
            action = "delete_line"
        else:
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
            elif action == "delete_line":
                self.insert_or_delete_locked(insert=False)
            elif action == "swap":
                self.swap_locked()
            elif action == "batch":
                self.batch_locked()
            elif action == "late":
                self._late_step_locked()
            elif action == "refill":
                self._full_resend_locked(reason="refill", update_edit_time=True)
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
                    val = entry.get("result")
                    # A plain delete or add does not bump poll_epoch, so a reply built before a
                    # delete-and-refill at the same place can still arrive with the old cell's value.
                    if sent_sync_version == self.sync_version and pos in self.cells and isinstance(val, str) and val in MADE_BY:
                        expected_name = cell_var_name(self.cells[pos].code)
                        assert MADE_BY[val] == expected_name, (
                            f"Cell {pos} ({expected_name}) received value made by {MADE_BY[val]!r}"
                        )
                    new_val: tuple[str, Any] = ("ok", val)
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
                    if pos not in self._late and any(dep in changed_positions for dep in self.cells[pos].deps):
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
