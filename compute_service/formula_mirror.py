# WriterAgent - Python Compute Service Geometric Session Manager
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometric session manager: per-session cell mirrors and sequential row-major pass runners for geometric recalc.

Each active workbook session owns a mirrored cell table, a bounded result ring,
and one dedicated runner thread that executes cells in row-major order directly
on ``FormulaProcessPool``.

Lock order is strictly ``GeometricSessionManager._lock`` -> ``_Session.cond`` and is never
reversed. Neither lock is held across ``pool.execute``, ``pool.reset_session``,
or thread ``join``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import hashlib
import json
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Any, Protocol

from compute_service import error_codes as ec
from compute_service.config import ComputeSettings, clamp_timeout_ms
from compute_service.json_forward import (
    CellPos,
    CellResult,
    CellsResultsReply,
    CellsResultsRequest,
    CellsSyncReply,
    CellsSyncRequest,
    CellStatus,
    DeleteCell,
    MoveCell,
    SetCell,
    SyncStatus,
    dumps_response,
    scan_worker_result_json,
)
from plugin.framework.child_runtime import Deadline
from plugin.framework.worker_pool import BackgroundHandle, run_in_background

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger("compute_service.mirror")

# Read dynamically at the start of each pass so tests and operators can toggle
# post-init namespace restoration in one place.
reset_namespace_per_pass: bool = True

# Codes where no worker ran the cell (or the service is stopping): the post-lease unrun set plus
# the pre-lease busy and shutdown codes, and INTERNAL_ERROR, which _call_execute returns when the
# pool call itself raised (no worker reply). Later cells would miss the names that cell defines,
# so the pass stops there.
_UNRUN_CODES = ec.UNRUN_RESULT_CODES | frozenset({ec.WORKER_POOL_BUSY, ec.SERVICE_SHUTDOWN, ec.INTERNAL_ERROR})

# Result bytes one /v1/session/results reply carries. coolwsd drops a response over 16 MiB
# (security.python_compute.max_payload_bytes), and a client that cannot take a reply asks for the
# same results forever. Half of that cap leaves room for the JSON around each result, which
# _result_entry_bytes does not count.
_MAX_REPLY_BYTES = 8 * 1024 * 1024

# Largest result one cell may publish, its base64 images included. coolwsd's limit is 16 MiB,
# and the reply around the result needs a little room. A larger result is published as an error,
# or it would go out alone in a reply coolwsd refuses and hold up every result after it.
_MAX_ONE_RESULT_BYTES = 15 * 1024 * 1024


class FormulaPoolLike(Protocol):
    """Minimal pool surface needed by :class:`GeometricSessionManager`."""

    def execute(
        self,
        code: str,
        *,
        data_json: bytes | None = None,
        session_id: str | None = None,
        init_script: str | None = None,
        req_id: str | None = None,
        deadline: Deadline,
        reset_to_init: bool = False,
        calc_settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one cell; a worker reply for a sticky session carries ``namespace_gen``, an int that changes whenever the session's namespace was recreated."""
        ...

    def reset_session(self, session_id: str, *, deadline: Deadline) -> dict[str, Any]: ...


class MirrorTooLargeError(Exception):
    """Raised when a sync would exceed ``max_mirror_cells`` or ``max_mirror_bytes``."""


class MirrorShutdownError(Exception):
    """Raised when a mirror operation arrives after ``GeometricSessionManager.shutdown``."""


@dataclass(frozen=True)
class SessionStatus:
    """Read-only snapshot of one live session's runner and poll state."""

    runner_alive: bool
    active_polls: int


@dataclass
class MirrorCell:
    """Stored state for one mirrored ``=PY()`` cell."""

    code: str | None = None
    data_json: bytes | None = None
    timeout_ms: int | None = None
    waits_on: tuple[CellPos, ...] = ()
    seen: int = 0
    # Hash of the last published result; only change detection needs it, so result bytes are not kept.
    result_digest: bytes | None = None


@dataclass
class _Pass:
    """State for one row-major evaluation pass over a session mirror."""

    pass_id: int
    order: tuple[CellPos, ...]
    done: set[CellPos]
    changed: dict[CellPos, int]
    next_index: int = 0
    running_cell: CellPos | None = None
    cancelled: bool = False
    needs_reset: bool = False
    kernel_restarted: bool = False
    # Namespace generation reported by the first cell that executed in this pass.
    namespace_gen: int | None = None


@dataclass
class _Session:
    """Per-workbook mirror, pass state, bounded result ring, and runner handle."""

    session_id: str
    cells: dict[CellPos, MirrorCell]
    init_script: str | None
    next_seq: int
    next_pass_id: int
    last_pass_id: int | None
    current: _Pass | None
    last_pass: _Pass | None
    pending_reset: bool
    results: deque[tuple[CellResult, bytes, int]]
    results_bytes: int
    trimmed_before_seq: int
    cond: threading.Condition
    last_poll: float
    active_polls: int
    stopped: bool
    runner: BackgroundHandle | None
    standalone_reset: bool = False
    reset_running: bool = False


def _normalize_init_script(raw: str | None) -> str | None:
    return (raw or "").strip() or None


def _cell_bytes(cell: MirrorCell) -> int:
    # Count lone surrogates here so sync succeeds; the worker reports them as a per-cell error, like /v1/execute.
    code_len = len(cell.code.encode("utf-8", "surrogatepass")) if cell.code is not None else 0
    data_len = len(cell.data_json) if cell.data_json is not None else 0
    return code_len + data_len


def _result_entry_bytes(entry: CellResult, raw: bytes) -> int:
    total = len(raw)
    err = entry.get("error")
    if err:
        # Count the error as the reply sends it. dumps_response escapes non-ASCII characters,
        # which can make the sent text several times its UTF-8 length.
        total += len(dumps_response(err))
    images = entry.get("images")
    if images:
        for img in images:
            data_b64 = img.get("data_b64")
            if isinstance(data_b64, str):
                total += len(data_b64)
    return total


def _missing_cells(cells: dict[CellPos, MirrorCell]) -> list[list[int]]:
    return [[pos[0], pos[1], pos[2]] for pos in sorted(cells) if cells[pos].code is None]


def _session_pass_id(session: _Session) -> int | None:
    return session.current.pass_id if session.current is not None else session.last_pass_id


def _pass_cancelled(session: _Session, pass_obj: _Pass) -> bool:
    return session.stopped or pass_obj.cancelled or session.current is not pass_obj


def _kept_place(pos: CellPos, move_map: dict[CellPos, CellPos], move_dsts: set[CellPos], staged: dict[CellPos, MirrorCell]) -> CellPos | None:
    """Where the cell that had a result at *pos* is after a sync, or None when it was deleted.

    A staged cell with no result_digest is new, so what is recorded at its position belongs to a deleted cell.
    """
    new_pos = move_map.get(pos, pos)
    cell = staged.get(new_pos)
    if (pos in move_map or pos not in move_dsts) and cell is not None and cell.result_digest is not None:
        return new_pos
    return None


def _rekey_pass(pass_obj: _Pass, move_map: dict[CellPos, CellPos], staged: dict[CellPos, MirrorCell]) -> None:
    if move_map:
        pass_obj.order = tuple(move_map.get(pos, pos) for pos in pass_obj.order)
        pass_obj.done = {move_map.get(pos, pos) for pos in pass_obj.done}
        if pass_obj.running_cell is not None:
            pass_obj.running_cell = move_map.get(pass_obj.running_cell, pass_obj.running_cell)
    move_dsts = set(move_map.values())
    # A deleted cell's marker must not pass to the cell that takes its place: readers would wait
    # cell_wait_sec for a result no reply will carry.
    changed: dict[CellPos, int] = {}
    for pos, seq in pass_obj.changed.items():
        new_pos = _kept_place(pos, move_map, move_dsts, staged)
        if new_pos is not None:
            changed[new_pos] = seq
    pass_obj.changed = changed


def _is_forward_read_settle(pos: CellPos, old: MirrorCell, new: MirrorCell, ref_pass: _Pass | None) -> bool:
    """True when a data-only update on an already-run cell only reflects a later cell's change."""
    if ref_pass is None or pos not in ref_pass.done:
        return False
    if old.code is None or new.code != old.code or new.waits_on != old.waits_on or new.data_json == old.data_json:
        return False
    for dep in new.waits_on:
        if dep > pos:
            changed_seq = ref_pass.changed.get(dep)
            if changed_seq is not None and old.seen < changed_seq <= new.seen:
                return True
    return False


def _format_infra_error(payload: dict[str, Any], *, default: str) -> str:
    code = payload.get("code")
    err_text = str(payload.get("error") or payload.get("message") or default)
    if isinstance(code, str) and code and code not in err_text:
        return f"{code}: {err_text}"
    return err_text


def _extract_worker_result(envelope: dict[str, Any]) -> tuple[CellStatus, bytes, str | None, list[dict[str, Any]] | None, str | None]:
    """Decode worker envelope into ``(status, raw_result_bytes, error_text, images, error_code)`` without parsing ``result``."""
    raw_out = envelope.get("result_json")
    env_code = envelope.get("code")
    top_code = env_code if isinstance(env_code, str) else None
    if isinstance(raw_out, (bytes, bytearray)):
        if not raw_out:
            return ("error", b"", f"{ec.EMPTY_RESPONSE}: Worker returned an empty result.", None, ec.EMPTY_RESPONSE)
        try:
            fields = scan_worker_result_json(bytes(raw_out))
            status_val = json.loads(fields["status"].decode("utf-8")) if "status" in fields else None
            err_val = json.loads(fields["error"].decode("utf-8")) if "error" in fields else None
            images_val = json.loads(fields["images"].decode("utf-8")) if "images" in fields else None
            code_val = json.loads(fields["code"].decode("utf-8")) if "code" in fields else None
        except (ValueError, UnicodeDecodeError):
            return ("error", b"", f"{ec.WORKER_IPC_ERROR}: Malformed worker result JSON.", None, ec.WORKER_IPC_ERROR)

        err_code = code_val if isinstance(code_val, str) else top_code
        if top_code == ec.EXECUTION_TIMEOUT:
            return ("timeout", b"", str(err_val) if err_val else "Execution timed out.", None, ec.EXECUTION_TIMEOUT)
        if status_val == "ok":
            images = images_val if isinstance(images_val, list) and images_val else None
            return ("ok", fields.get("result", b"null"), None, images, None)
        return ("error", b"", str(err_val) if err_val else "Execution failed.", None, err_code)

    err_text = _format_infra_error(envelope, default="Execution failed.")
    status: CellStatus = "timeout" if top_code == ec.EXECUTION_TIMEOUT else "error"
    return (status, b"", err_text, None, top_code)


def _stage_mirror(
    base_cells: dict[CellPos, MirrorCell],
    req: CellsSyncRequest,
    *,
    max_cells: int,
    max_bytes: int,
) -> tuple[bool, dict[CellPos, MirrorCell], bool, dict[CellPos, CellPos], bool, dict[CellPos, MirrorCell]]:
    """Stage ``req.cells`` and ``req.ops`` onto a copy without mutating *base_cells*."""
    pos_changed = False
    if not req.partial:
        staged: dict[CellPos, MirrorCell] = {pos: MirrorCell() for pos in req.cells} if req.cells is not None else {}
    else:
        staged = {pos: replace(cell) for pos, cell in base_cells.items()}
        if req.cells is not None:
            wanted = set(req.cells)
            pos_changed = wanted != set(staged)
            staged = {pos: staged.get(pos, MirrorCell()) for pos in req.cells}

    move_map: dict[CellPos, CellPos] = {op.src: op.dst for op in req.ops if isinstance(op, MoveCell)}
    moves_applied = False
    order_changed = False
    pre_set_state: dict[CellPos, MirrorCell] = {}

    for op in req.ops:
        if isinstance(op, MoveCell):
            if moves_applied:
                continue
            moves_applied = True
            for src, dst in move_map.items():
                if src not in staged or (dst in staged and dst not in move_map):
                    return (False, staged, pos_changed, move_map, order_changed, pre_set_state)
            mapped = [move_map.get(pos, pos) for pos in sorted(staged)]
            order_changed = any(mapped[idx] >= mapped[idx + 1] for idx in range(len(mapped) - 1))
            moved = {src: staged.pop(src) for src in move_map}
            for src, dst in move_map.items():
                staged[dst] = moved[src]
            for cell in staged.values():
                if cell.waits_on:
                    cell.waits_on = tuple(sorted({move_map.get(dep, dep) for dep in cell.waits_on}))
            if pre_set_state:
                remapped: dict[CellPos, MirrorCell] = {}
                for pos, old_cell in pre_set_state.items():
                    if old_cell.waits_on:
                        old_cell.waits_on = tuple(sorted({move_map.get(dep, dep) for dep in old_cell.waits_on}))
                    remapped[move_map.get(pos, pos)] = old_cell
                pre_set_state = remapped
        elif isinstance(op, DeleteCell):
            if op.cell not in staged:
                return (False, staged, pos_changed, move_map, order_changed, pre_set_state)
            del staged[op.cell]
            pre_set_state.pop(op.cell, None)
            pos_changed = True
        elif isinstance(op, SetCell):
            existing = staged.get(op.cell)
            if existing is None:
                pos_changed = True
                staged[op.cell] = MirrorCell(code=op.code, data_json=op.data_json, timeout_ms=op.timeout_ms, waits_on=op.waits_on, seen=op.seen)
            else:
                if op.cell not in pre_set_state:
                    pre_set_state[op.cell] = replace(existing)
                existing.code = op.code
                existing.data_json = op.data_json
                existing.timeout_ms = op.timeout_ms
                existing.waits_on = op.waits_on
                existing.seen = op.seen

    if len(staged) > max_cells:
        raise MirrorTooLargeError(f"Session mirror exceeds max_mirror_cells ({max_cells}).")
    if sum(_cell_bytes(cell) for cell in staged.values()) > max_bytes:
        raise MirrorTooLargeError(f"Session mirror exceeds max_mirror_bytes ({max_bytes} bytes).")

    return (True, staged, pos_changed, move_map, order_changed, pre_set_state)


def _sync_reply(req_id: str | int | None, status: SyncStatus, *, pass_id: int | None, started: bool, missing: list[list[int]]) -> CellsSyncReply:
    reply: CellsSyncReply = {"status": status, "pass_id": pass_id, "started": started, "missing": missing}
    if req_id is not None:
        reply["id"] = req_id
    return reply


def _results_reply(req_id: str | int | None, status: SyncStatus, *, pass_id: int | None, running: bool, results: list[CellResult]) -> CellsResultsReply:
    reply: CellsResultsReply = {"status": status, "pass_id": pass_id, "running": running, "results": results}
    if req_id is not None:
        reply["id"] = req_id
    return reply


class GeometricSessionManager:
    """Owns the in-memory geometric sessions, each with its mirrored cells and sequential pass runner."""

    def __init__(
        self,
        get_pool: Callable[[], FormulaPoolLike],
        settings: ComputeSettings,
        *,
        max_results: int | None = None,
        max_result_bytes: int | None = None,
    ) -> None:
        self._get_pool: Callable[[], FormulaPoolLike] = get_pool
        self._settings: ComputeSettings = settings
        self._max_results: int = max(20_000, settings.max_mirror_cells * 2) if max_results is None else max(1, max_results)
        self._max_result_bytes: int = settings.max_mirror_bytes if max_result_bytes is None else max(1, max_result_bytes)
        self._lock: threading.Lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        # Evicted sessions whose runner thread may still be finishing an in-flight pool call.
        self._draining: dict[str, list[_Session]] = {}
        self._shutdown: bool = False
        self._reaper_stop: threading.Event = threading.Event()
        self._reaper_interval: float = max(0.02, min(settings.mirror_idle_sec / 6.0, 60.0))
        self._reaper: BackgroundHandle = run_in_background(self._reaper_loop, name="GeometricSessionManager-idle-reaper", dedicated=True)

    def session_status(self, session_id: str) -> SessionStatus | None:
        """Return runner/poll status for a live session, or ``None`` if absent."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            with session.cond:
                runner_alive = session.runner is not None and session.runner.is_alive()
                return SessionStatus(runner_alive=runner_alive, active_polls=session.active_polls)

    def _is_expired_unlocked(self, session: _Session, now: float) -> bool:
        return session.active_polls == 0 and (now - session.last_poll) >= self._settings.mirror_idle_sec

    def _evict_session_locked(self, session_id: str, session: _Session) -> None:
        """Remove *session_id* and signal its runner to exit. Caller holds ``_lock`` then ``session.cond``."""
        self._sessions.pop(session_id, None)
        if session.runner is not None and session.runner.is_alive():
            self._draining.setdefault(session_id, []).append(session)
        session.stopped = True
        if session.current is not None:
            session.current.cancelled = True
        session.cond.notify_all()

    def _lookup_live_session(self, session_id: str, *, start_poll: bool = False) -> _Session | None:
        now = time.monotonic()
        with self._lock:
            if self._shutdown:
                raise MirrorShutdownError("Compute service is shutting down.")
            session = self._sessions.get(session_id)
            if session is None:
                return None
            with session.cond:
                if self._is_expired_unlocked(session, now):
                    self._evict_session_locked(session_id, session)
                    return None
                if start_poll:
                    session.active_polls += 1
                session.last_poll = now
                return session

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(self._reaper_interval):
            if self._shutdown:
                return
            try:
                self._evict_idle_sessions()
            except Exception as exc:
                log.exception("GeometricSessionManager idle reaper tick failed: %s", exc)

    def _evict_idle_sessions(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._shutdown:
                return
            for sid, session in list(self._sessions.items()):
                with session.cond:
                    if self._is_expired_unlocked(session, now):
                        self._evict_session_locked(sid, session)

    def _ensure_runner_unlocked(self, session: _Session) -> None:
        if not session.stopped and (session.runner is None or not session.runner.is_alive()):
            session.runner = run_in_background(self._run_session, session, name=f"GeometricSessionManager-{session.session_id}", dedicated=True)

    def _start_pass_unlocked(self, session: _Session, staged: dict[CellPos, MirrorCell]) -> bool:
        """Cancel any active pass and start a new one (or schedule standalone reset on an empty mirror)."""
        old = session.current
        if old is not None:
            old.cancelled = True
        if staged:
            pass_id = session.next_pass_id
            session.next_pass_id += 1
            session.last_pass_id = pass_id
            # Keep the cancelled pass's markers so a dependent that has not yet seen a change still waits for its data.
            inherited_changed = dict(old.changed) if old is not None else {}
            session.current = _Pass(pass_id=pass_id, order=tuple(sorted(staged)), done=set(), changed=inherited_changed, needs_reset=session.pending_reset)
            session.standalone_reset = False
            return True
        session.current = None
        if session.pending_reset:
            session.standalone_reset = True
        return False

    def sync(self, session_id: str, req: CellsSyncRequest, *, deadline: Deadline) -> CellsSyncReply:
        """Apply one cell-sync request without blocking on worker execution or session reset."""
        # sync never blocks on worker execution or session reset, so the admission deadline is unused.
        del deadline
        while True:
            session = self._lookup_live_session(session_id)
            if session is None:
                if req.partial:
                    return _sync_reply(req.req_id, "unknown_session", pass_id=None, started=False, missing=[])
                ok, staged, _added, _moves, _ord_chg, _pre = _stage_mirror({}, req, max_cells=self._settings.max_mirror_cells, max_bytes=self._settings.max_mirror_bytes)
                if not ok:
                    return _sync_reply(req.req_id, "out_of_order", pass_id=None, started=False, missing=[])
                new_session = _Session(
                    session_id=session_id,
                    cells=staged,
                    init_script=_normalize_init_script(req.init_script),
                    next_seq=1,
                    next_pass_id=1,
                    last_pass_id=None,
                    current=None,
                    last_pass=None,
                    pending_reset=req.reset,
                    results=deque(),
                    results_bytes=0,
                    trimmed_before_seq=0,
                    cond=threading.Condition(threading.Lock()),
                    last_poll=time.monotonic(),
                    active_polls=0,
                    stopped=False,
                    runner=None,
                )
                with self._lock:
                    if self._shutdown:
                        raise MirrorShutdownError("Compute service is shutting down.")
                    if session_id in self._sessions:
                        continue
                    with new_session.cond:
                        started = self._start_pass_unlocked(new_session, staged)
                        if new_session.current is not None or new_session.standalone_reset:
                            self._ensure_runner_unlocked(new_session)
                            new_session.cond.notify_all()
                        self._sessions[session_id] = new_session
                        return _sync_reply(req.req_id, "ok", pass_id=_session_pass_id(new_session), started=started, missing=_missing_cells(staged))

            with session.cond:
                if session.stopped:
                    if self._shutdown:
                        raise MirrorShutdownError("Compute service is shutting down.")
                    continue
                session.last_poll = time.monotonic()
                ok, staged, pos_changed, move_map, order_changed, pre_set_state = _stage_mirror(
                    session.cells, req, max_cells=self._settings.max_mirror_cells, max_bytes=self._settings.max_mirror_bytes
                )
                if not ok:
                    return _sync_reply(req.req_id, "out_of_order", pass_id=_session_pass_id(session), started=False, missing=_missing_cells(session.cells))

                new_init = _normalize_init_script(req.init_script)
                init_changed = new_init != session.init_script
                if req.reset or init_changed:
                    session.pending_reset = True

                if session.current is not None:
                    _rekey_pass(session.current, move_map, staged)
                if session.last_pass is not None:
                    _rekey_pass(session.last_pass, move_map, staged)
                if move_map or pos_changed:
                    # Waiting results move with their cells. A deleted cell's result is dropped, or a reply
                    # would give it to the cell that takes its place. trimmed_before_seq stays as it is,
                    # because the client loses nothing it could still use.
                    move_dsts = set(move_map.values())
                    rekeyed: deque[tuple[CellResult, bytes, int]] = deque()
                    for entry, raw, nbytes in session.results:
                        pos = (entry["cell"][0], entry["cell"][1], entry["cell"][2])
                        new_pos = _kept_place(pos, move_map, move_dsts, staged)
                        if new_pos is None:
                            session.results_bytes -= nbytes
                        elif new_pos != pos:
                            # Entries are copied because a poll reply may still be serializing the old dicts.
                            moved_entry = entry.copy()
                            moved_entry["cell"] = list(new_pos)
                            rekeyed.append((moved_entry, raw, nbytes))
                        else:
                            rekeyed.append((entry, raw, nbytes))
                    session.results = rekeyed

                must_start = req.run or req.reset or init_changed or not req.partial or pos_changed or order_changed
                if not must_start:
                    ref_pass = session.current or session.last_pass
                    for pos, old_cell in pre_set_state.items():
                        new_cell = staged[pos]
                        if new_cell.code == old_cell.code and new_cell.data_json == old_cell.data_json and new_cell.waits_on == old_cell.waits_on:
                            continue
                        if _is_forward_read_settle(pos, old_cell, new_cell, ref_pass):
                            continue
                        if session.current is None or pos in session.current.done or pos == session.current.running_cell:
                            must_start = True
                            break

                session.cells = staged
                session.init_script = new_init
                if not req.partial:
                    session.results.clear()
                    session.results_bytes = 0
                    session.trimmed_before_seq = 0
                    session.last_pass = None

                started = self._start_pass_unlocked(session, staged) if must_start else False
                if session.current is not None or session.standalone_reset:
                    self._ensure_runner_unlocked(session)
                session.cond.notify_all()
                return _sync_reply(req.req_id, "ok", pass_id=_session_pass_id(session), started=started, missing=_missing_cells(session.cells))

    def results(self, session_id: str, req: CellsResultsRequest, *, deadline: Deadline) -> tuple[CellsResultsReply, list[bytes]]:
        """Long-poll for results with ``seq > req.after`` up to ``results_poll_sec`` or *deadline*."""
        session = self._lookup_live_session(session_id, start_poll=True)
        if session is None:
            return (_results_reply(req.req_id, "unknown_session", pass_id=None, running=False, results=[]), [])

        try:
            wait_end = time.monotonic() + min(self._settings.results_poll_sec, max(0.0, deadline.left()))
            with session.cond:
                while True:
                    # Pending or in-flight resets on an empty mirror count as running.
                    running = (session.current is not None or session.standalone_reset or session.reset_running) and not session.stopped
                    if req.after < session.trimmed_before_seq or req.after >= session.next_seq:
                        return (_results_reply(req.req_id, "out_of_order", pass_id=_session_pass_id(session), running=running, results=[]), [])
                    # Drop entries the client has already acknowledged so polled results do not accumulate in RAM.
                    # Assumes one poller per session_id; a second would get out_of_order and force a refill.
                    while session.results and session.results[0][0]["seq"] <= req.after:
                        dropped, _raw, dropped_bytes = session.results.popleft()
                        session.results_bytes -= dropped_bytes
                        session.trimmed_before_seq = max(session.trimmed_before_seq, dropped["seq"])
                    if session.results:
                        entries: list[CellResult] = []
                        raws: list[bytes] = []
                        reply_bytes = 0
                        for entry, raw, nbytes in session.results:
                            # The first result always goes out, or one between this limit and
                            # _MAX_ONE_RESULT_BYTES would never be sent.
                            if entries and reply_bytes + nbytes > _MAX_REPLY_BYTES:
                                # More results wait. Reporting running keeps a client that stops polling
                                # at running false coming back for them after the pass has ended.
                                running = True
                                break
                            entries.append(entry)
                            raws.append(raw)
                            reply_bytes += nbytes
                        return (_results_reply(req.req_id, "ok", pass_id=_session_pass_id(session), running=running, results=entries), raws)
                    if session.stopped:
                        return (_results_reply(req.req_id, "ok", pass_id=_session_pass_id(session), running=False, results=[]), [])
                    rem = wait_end - time.monotonic()
                    if rem <= 0:
                        return (_results_reply(req.req_id, "ok", pass_id=_session_pass_id(session), running=running, results=[]), [])
                    session.cond.wait(rem)
        finally:
            with session.cond:
                session.active_polls -= 1
                session.last_poll = time.monotonic()

    def shutdown(self, *, wait: bool = True, timeout: float | None = 5.0) -> None:
        """Stop the idle reaper, wake all waiting polls, cancel passes, and optionally join runners."""
        with self._lock:
            self._shutdown = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for draining in self._draining.values():
                sessions.extend(draining)
            self._draining.clear()
        self._reaper_stop.set()

        handles: list[BackgroundHandle] = []
        for session in sessions:
            with session.cond:
                session.stopped = True
                if session.current is not None:
                    session.current.cancelled = True
                if session.runner is not None:
                    handles.append(session.runner)
                session.cond.notify_all()

        if wait:
            end = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
            for handle in (self._reaper, *handles):
                handle.join(timeout=None if end is None else max(0.0, end - time.monotonic()))

    def _call_reset_session(self, session_id: str) -> dict[str, Any]:
        try:
            return self._get_pool().reset_session(session_id, deadline=Deadline(float(self._settings.max_timeout_sec)))
        except Exception as exc:
            log.exception("Mirror reset_session failed for %s", session_id)
            return {"status": "error", "code": ec.INTERNAL_ERROR, "error": str(exc)}

    def _call_execute(self, *, code: str, data_json: bytes | None, session_id: str, init_script: str | None, deadline: Deadline, reset_to_init: bool) -> dict[str, Any]:
        try:
            return self._get_pool().execute(code, data_json=data_json, session_id=session_id, init_script=init_script, deadline=deadline, reset_to_init=reset_to_init)
        except Exception as exc:
            log.exception("Mirror pool.execute failed for %s", session_id)
            return {"status": "error", "code": ec.INTERNAL_ERROR, "error": str(exc)}

    @staticmethod
    def _needs_dep_wait(pos: CellPos, cell: MirrorCell, pass_obj: _Pass) -> bool:
        for dep in cell.waits_on:
            if dep >= pos:
                break
            changed_seq = pass_obj.changed.get(dep)
            if changed_seq is not None and cell.seen < changed_seq:
                return True
        return False

    def _wait_cell_unlocked(
        self,
        session: _Session,
        pass_obj: _Pass,
        ready: Callable[[CellPos, MirrorCell], bool],
    ) -> tuple[CellPos, MirrorCell] | None:
        """Wait up to ``cell_wait_sec`` under ``session.cond`` until *ready* holds or pass cancels."""
        wait_end = time.monotonic() + self._settings.cell_wait_sec
        while True:
            if _pass_cancelled(session, pass_obj):
                return None
            pos = pass_obj.order[pass_obj.next_index]
            cell = session.cells[pos]
            if ready(pos, cell):
                return pos, cell
            rem = wait_end - time.monotonic()
            if rem <= 0:
                return pos, cell
            session.cond.wait(rem)

    def _publish_unlocked(
        self,
        session: _Session,
        pass_obj: _Pass,
        pos: CellPos,
        cell_status: CellStatus,
        raw_result_bytes: bytes,
        error_text: str | None,
        images: list[dict[str, Any]] | None,
    ) -> None:
        """Append one result entry and update ``MirrorCell`` + ``pass_obj.changed``. Caller holds ``session.cond``."""
        seq = session.next_seq
        session.next_seq += 1
        entry: CellResult = {"seq": seq, "pass_id": pass_obj.pass_id, "cell": [pos[0], pos[1], pos[2]], "status": cell_status}
        if error_text is not None:
            entry["error"] = error_text
        if images:
            entry["images"] = images

        stored_raw = raw_result_bytes if cell_status == "ok" else b""
        nbytes = _result_entry_bytes(entry, stored_raw)
        if nbytes > _MAX_ONE_RESULT_BYTES:
            # Replaced before the digest, so change detection and the stored size describe the error
            # the client sees. The size is rounded up so it always reads as more than the limit.
            size_mb = math.ceil(nbytes / (1024 * 1024))
            limit_mb = _MAX_ONE_RESULT_BYTES // (1024 * 1024)
            error_text = f"The result is too large to show ({size_mb} MB, limit {limit_mb} MB). Return fewer rows or a smaller picture."
            cell_status, stored_raw, images = "error", b"", None
            entry = {"seq": seq, "pass_id": pass_obj.pass_id, "cell": entry["cell"], "status": cell_status, "error": error_text}
            nbytes = _result_entry_bytes(entry, stored_raw)

        cell = session.cells.get(pos)
        if cell is not None:
            # Stream raw result bytes directly into blake2b with a length prefix to avoid copying multi-MB payloads under session.cond.
            h = hashlib.blake2b(digest_size=16)
            h.update(len(stored_raw).to_bytes(8, "big"))
            h.update(stored_raw)
            h.update(repr((cell_status, error_text, images)).encode("utf-8"))
            digest = h.digest()
            changed = digest != cell.result_digest
            cell.result_digest = digest
            if changed and cell_status != "skipped":
                pass_obj.changed[pos] = seq

        session.results.append((entry, stored_raw, nbytes))
        session.results_bytes += nbytes
        while len(session.results) > self._max_results or (len(session.results) > 1 and session.results_bytes > self._max_result_bytes):
            dropped, _raw, dropped_bytes = session.results.popleft()
            session.results_bytes -= dropped_bytes
            session.trimmed_before_seq = max(session.trimmed_before_seq, dropped["seq"])

    def _end_pass_with_error_unlocked(self, session: _Session, pass_obj: _Pass, error_text: str) -> None:
        """Publish *error_text* for every cell the pass has not answered, then end it. Caller holds ``session.cond``.

        The add-in shows each cell as busy until its result for the pass arrives, so a pass that
        cannot go on still answers for every remaining cell.
        """
        pass_obj.running_cell = None
        for pos in pass_obj.order[pass_obj.next_index :]:
            self._publish_unlocked(session, pass_obj, pos, "error", b"", error_text, None)
            pass_obj.done.add(pos)
        pass_obj.next_index = len(pass_obj.order)
        # Kept like a finished pass, so a later forward-read update is recognised as settling.
        session.last_pass = pass_obj
        session.current = None
        session.cond.notify_all()

    def _wait_for_draining(self, session: _Session) -> bool:
        """Wait until every evicted runner for *session.session_id* has exited.

        The old and new runners share one pool session (the workbook kernel also used by
        ``/v1/execute`` and ``/v1/session/reset``), so a late call from the old runner must
        finish before the new runner's first reset or execute. Returns False if *session*
        stopped or the mirror shut down while waiting. Caller must not hold ``_lock`` or
        ``session.cond``.
        """
        while True:
            with self._lock:
                if self._shutdown:
                    return False
                with session.cond:
                    if session.stopped:
                        return False
                other_runner: BackgroundHandle | None = None
                for old in self._draining.get(session.session_id, ()):
                    if old is session:
                        continue
                    if old.runner is not None and old.runner.is_alive():
                        other_runner = old.runner
                        break
                if other_runner is None:
                    return True
            other_runner.join(timeout=0.05)

    def _run_session(self, session: _Session) -> None:
        try:
            while True:
                with session.cond:
                    while not session.stopped and session.current is None and not session.standalone_reset:
                        session.cond.wait()
                    if session.stopped:
                        return
                    if session.current is None and session.standalone_reset:
                        session.standalone_reset = False
                        session.pending_reset = False
                        session.reset_running = True
                        run_standalone = True
                        pass_obj = None
                    else:
                        run_standalone = False
                        pass_obj = session.current

                # Serialize with any evicted runner for the same workbook id and re-check stopped
                # before touching the pool for either a standalone reset or a pass.
                if not self._wait_for_draining(session):
                    with session.cond:
                        if run_standalone:
                            session.reset_running = False
                        session.cond.notify_all()
                    return

                if run_standalone:
                    reset_ok = self._call_reset_session(session.session_id).get("status") == "ok"
                    with session.cond:
                        session.reset_running = False
                        if not reset_ok:
                            session.pending_reset = True
                            if session.current is not None:
                                session.current.needs_reset = True
                        session.cond.notify_all()
                    continue
                assert pass_obj is not None
                try:
                    self._run_pass(session, pass_obj)
                except Exception as exc:
                    log.exception("Unhandled error in mirror runner for %s", session.session_id)
                    with session.cond:
                        if not _pass_cancelled(session, pass_obj):
                            self._end_pass_with_error_unlocked(session, pass_obj, f"{ec.INTERNAL_ERROR}: {exc}")
        finally:
            with self._lock:
                draining = self._draining.get(session.session_id)
                if draining is not None:
                    if session in draining:
                        draining.remove(session)
                    if not draining:
                        self._draining.pop(session.session_id, None)

    def _run_pass(self, session: _Session, pass_obj: _Pass) -> None:
        did_reset = False
        with session.cond:
            if _pass_cancelled(session, pass_obj):
                return
            do_reset = pass_obj.needs_reset
            if do_reset:
                pass_obj.needs_reset = False
                session.pending_reset = False

        if do_reset:
            res = self._call_reset_session(session.session_id)
            reset_ok = res.get("status") == "ok"
            with session.cond:
                if not reset_ok:
                    session.pending_reset = True
                    if session.current is not None and session.current is not pass_obj:
                        session.current.needs_reset = True
                if _pass_cancelled(session, pass_obj):
                    return
                if not reset_ok:
                    self._end_pass_with_error_unlocked(session, pass_obj, _format_infra_error(res, default="Session reset failed."))
                    return
            did_reset = True

        need_reset_to_init = reset_namespace_per_pass and not did_reset

        while True:
            with session.cond:
                if _pass_cancelled(session, pass_obj):
                    return
                if pass_obj.next_index >= len(pass_obj.order):
                    session.last_pass = pass_obj
                    session.current = None
                    session.cond.notify_all()
                    return

                pos = pass_obj.order[pass_obj.next_index]
                cell = session.cells[pos]
                if cell.code is None:
                    waited = self._wait_cell_unlocked(session, pass_obj, lambda _p, c: c.code is not None)
                    if waited is None:
                        return
                    pos, cell = waited
                    if cell.code is None:
                        self._publish_unlocked(session, pass_obj, pos, "skipped", b"", None, None)
                        pass_obj.done.add(pos)
                        pass_obj.next_index += 1
                        session.cond.notify_all()
                        continue

                if self._needs_dep_wait(pos, cell, pass_obj):
                    waited = self._wait_cell_unlocked(session, pass_obj, lambda p, c: not self._needs_dep_wait(p, c, pass_obj))
                    if waited is None:
                        return
                    pos, cell = waited

                pass_obj.running_cell = pos
                code = cell.code
                assert code is not None
                data_json = cell.data_json
                timeout_ms = cell.timeout_ms
                init_script = session.init_script
                use_reset_to_init = need_reset_to_init

            cell_timeout = clamp_timeout_ms(timeout_ms, default=self._settings.default_timeout_sec, maximum=self._settings.max_timeout_sec)
            # A mirror cell waits for its worker only while half its timeout
            # remains. A miss is WORKER_POOL_BUSY or QUEUE_TIMEOUT and ends the pass.
            envelope = self._call_execute(
                code=code,
                data_json=data_json,
                session_id=session.session_id,
                init_script=init_script,
                deadline=Deadline(float(cell_timeout)),
                reset_to_init=use_reset_to_init,
            )
            # RESULT_TOO_LARGE has no result_json, but the worker sent it after running the cell
            # (worker_stdio.run_worker_stdio_loop), so its namespace is live like any other reply's.
            has_worker_reply = envelope.get("result_json") is not None or envelope.get("code") == ec.RESULT_TOO_LARGE
            unrun = not has_worker_reply and envelope.get("code") in _UNRUN_CODES
            # Only a worker reply proves the worker applied reset_to_init (formula_worker._handle_request
            # applies it before any validation). A host error with no reply leaves it armed for the next cell.
            if has_worker_reply:
                need_reset_to_init = False

            cell_status, raw_result_bytes, error_text, images, err_code = _extract_worker_result(envelope)
            # A host error with no worker reply means the worker died or was killed, so this cell
            # left no live namespace for later cells to lose.
            cell_ran = has_worker_reply and bool(code) and err_code != ec.MISSING_CODE
            namespace_gen = envelope.get("namespace_gen")

            with session.cond:
                cur_pos = pass_obj.running_cell
                if _pass_cancelled(session, pass_obj):
                    pass_obj.running_cell = None
                    return
                if unrun:
                    # The next pass starts again from the first cell, with reset_to_init armed.
                    self._end_pass_with_error_unlocked(session, pass_obj, _format_infra_error(envelope, default="Execution failed."))
                    return
                pass_obj.running_cell = None
                gen_changed = has_worker_reply and pass_obj.namespace_gen is not None and namespace_gen not in (None, pass_obj.namespace_gen)
                if gen_changed and not pass_obj.kernel_restarted:
                    # A later cell ran in a different namespace generation than an earlier cell of this pass (a lost
                    # worker, an explicit reset, or an interleaved /v1/execute after one). Re-run the pass once from
                    # cell 0 and re-arm reset_to_init so the rerun does not see names the resetting cell left.
                    pass_obj.kernel_restarted = True
                    pass_obj.namespace_gen = None
                    pass_obj.next_index = 0
                    pass_obj.done.clear()
                    need_reset_to_init = reset_namespace_per_pass
                    continue
                assert cur_pos is not None
                self._publish_unlocked(session, pass_obj, cur_pos, cell_status, raw_result_bytes, error_text, images)
                if cell_ran and pass_obj.namespace_gen is None:
                    pass_obj.namespace_gen = namespace_gen
                pass_obj.done.add(cur_pos)
                pass_obj.next_index += 1
                session.cond.notify_all()
