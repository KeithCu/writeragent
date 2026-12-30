# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Event table and exclusion rules for compute-service event-pair and chain fuzzing.

Every row in :data:`EVENTS` names one compute-service event, the action that performs
it against :class:`tests.harness.compute_sim.SheetClient` and the simulated pool and
manager, its chain sampling weight, whether it empties the main workbook's worker
session, and which public surface items it covers.

:data:`EXCLUDED` lists ordered event pairs that do not run because of documented
service limits (or suspected bugs flagged for investigation), each with its reason.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from compute_service import error_codes as ec
from compute_service.config import ComputeSettings
from compute_service.formula_mirror import GeometricSessionManager, MirrorShutdownError
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import CellsResultsReply, CellsResultsRequest, DeleteCell, MoveCell, SetCell
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    DIRECT_VAR_PREFIX,
    RETIRE_AFTER_RUN,
    SOFT_EXECUTION_TIMEOUT,
    FakeWorker,
    SheetClient,
)
from tests.harness.order_runs import OrderRun
from tests.harness.thread_scheduler import Scheduler

MAIN_SESSION = "wb-main"
OTHER_SESSION = "wb-other"

# Fields and methods that are intentionally not represented by an event row.
# test_event_table_covers_service_surface fails if any new field, CellOp, or
# public method appears outside EVENTS and these explicit sets.
NON_EVENT_SYNC_FIELDS: frozenset[str] = frozenset({"req_id"})
NON_EVENT_POOL_METHODS: frozenset[str] = frozenset(
    {
        "check_dependencies",
        "is_enabled",
        "lease_any",
        "lease_specific",
        "leased",
        "release_worker",
        "should_recycle_worker",
    }
)
NON_EVENT_MANAGER_METHODS: frozenset[str] = frozenset({"session_status"})


@dataclass
class EventEnv:
    """Shared state passed to every event action in one simulated run."""

    sched: Scheduler
    pool: FormulaProcessPool
    manager: GeometricSessionManager
    client: SheetClient
    run: OrderRun
    settings: ComputeSettings
    main_faults: deque[tuple[int, str]] = field(default_factory=deque)
    targeted_faults: dict[str, str] = field(default_factory=dict)
    main_timeout_fired: bool = False
    # True while idle_worker_evict holds client.lock longer than cell_wait_sec so the client cannot answer a waiting pass.
    client_paused: bool = False
    _next_ext: int = 1

    def next_ext_id(self, prefix: str) -> tuple[int, str]:
        idx = self._next_ext
        self._next_ext += 1
        return idx, f"{prefix}-{idx}"

    def fault_picker(self, _worker: FakeWorker, payload: dict[str, Any]) -> str | None:
        req_id = payload.get("id")
        if isinstance(req_id, str) and req_id in self.targeted_faults:
            return self.targeted_faults.pop(req_id)
        sid = payload.get("session_id")
        code = str(payload.get("code") or "")
        if sid == MAIN_SESSION and self.main_faults and not code.startswith(DIRECT_VAR_PREFIX):
            self.main_timeout_fired = True
            _token, fault_code = self.main_faults.popleft()
            return fault_code
        return None

    def probe_results_locked(self, *, req_id: str) -> CellsResultsReply | None:
        """Send a zero-wait ``manager.results`` probe while holding ``self.client.lock``.

        Bypasses ``SheetClient._poll_lock`` safely: ``GeometricSessionManager.results`` only refuses a
        second poller when ``after < trimmed_before_seq`` or ``after >= next_seq``.
        Because the caller holds ``self.client.lock``—the only lock under which ``self.client.after``
        moves in ``_poll_once_serialized`` and ``_full_resend_locked``—sending ``self.client.after``
        with ``Deadline(0.0)`` repeats the in-flight poll's cursor (or ``0`` right after a full resend
        that reset ``trimmed_before_seq`` in ``GeometricSessionManager.sync``) and never trims
        unapplied rows. Returns ``None`` if the manager shut down after ``shutdown_started``.
        """
        try:
            reply, _raw = self.manager.results(
                MAIN_SESSION,
                CellsResultsRequest(req_id=req_id, after=self.client.after),
                deadline=Deadline(0.0),
            )
        except MirrorShutdownError:
            if not self.client.shutdown_started:
                raise
            return None
        return reply

    def is_pass_running(self) -> bool:
        """Check via zero-wait ``manager.results`` whether a pass is active on the main workbook."""
        with self.client.lock:
            reply = self.probe_results_locked(req_id=self.next_ext_id("probe")[1])
            return True if reply is None else bool(reply["running"])


@dataclass(frozen=True)
class EventSpec:
    """One row of the compute-service event table."""

    name: str
    action: Callable[[EventEnv], None]
    weight: int
    empties_session: bool = False
    covers_sync_fields: tuple[str, ...] = ()
    covers_cell_ops: tuple[type, ...] = ()
    covers_pool_methods: tuple[str, ...] = ()
    covers_manager_methods: tuple[str, ...] = ()


def _ev_edit_code(env: EventEnv) -> None:
    env.client.edit_code()


def _ev_edit_data(env: EventEnv) -> None:
    env.client.edit_data()


def _ev_add_cell(env: EventEnv) -> None:
    env.client.add_cell()


def _ev_delete_cell(env: EventEnv) -> None:
    env.client.delete_cell()


def _ev_move(env: EventEnv) -> None:
    env.client.move_down()


def _ev_delete_line(env: EventEnv) -> None:
    env.client.delete_line()


def _ev_swap(env: EventEnv) -> None:
    env.client.swap()


def _ev_batch(env: EventEnv) -> None:
    env.client.batch()


def _ev_late_code(env: EventEnv) -> None:
    env.client.late_code()


def _ev_run(env: EventEnv) -> None:
    env.client.run_all()


def _ev_reset(env: EventEnv) -> None:
    env.client.reset_all()


def _ev_init_script(env: EventEnv) -> None:
    env.client.change_init_script()


def _ev_full_resend(env: EventEnv) -> None:
    env.client.full_resend()


def _ev_poll(env: EventEnv) -> None:
    env.client.poll_once(drop_reply=False)


def _ev_lost_poll(env: EventEnv) -> None:
    env.client.poll_once(drop_reply=True)


def _ev_expire_and_return(env: EventEnv) -> None:
    # Hold client.lock while away so active_polls drains to 0 and mirror_idle_sec elapses.
    wait_sec = env.settings.mirror_idle_sec + env.settings.results_poll_sec + 0.1
    with env.client.lock:
        if env.client.shutdown_started:
            return
        env.run.record(f"t={env.sched.now:.3f} expire_and_return(sleep={wait_sec:.2f}s)")
        env.sched.sleep(wait_sec)
        if env.client.shutdown_started:
            return
        env.client.sync_noop_locked(label="return_after_expire")


def _ev_other_wb(env: EventEnv) -> None:
    idx, rid = env.next_ext_id("other")
    res = env.pool.execute(f"other_{idx} = {idx}", session_id=OTHER_SESSION, req_id=rid, deadline=Deadline(5.0))
    env.run.record(f"t={env.sched.now:.3f} other_wb({idx}) -> {res.get('status')} code={res.get('code')}")


def _ev_one_shot(env: EventEnv) -> None:
    idx, rid = env.next_ext_id("oneshot")
    res = env.pool.execute(f"oneshot_{idx} = {idx}", session_id=None, req_id=rid, deadline=Deadline(5.0))
    env.run.record(f"t={env.sched.now:.3f} one_shot({idx}) -> {res.get('status')} code={res.get('code')}")


def _ev_reset_session(env: EventEnv) -> None:
    res = env.pool.reset_session(MAIN_SESSION, deadline=Deadline(5.0))
    env.run.record(f"t={env.sched.now:.3f} pool.reset_session -> {res.get('status')} code={res.get('code')}")


def _ev_pool_execute(env: EventEnv) -> None:
    idx, rid = env.next_ext_id("direct")
    with env.client.lock:
        init_script = env.client.init_script
    res = env.pool.execute(
        f"{DIRECT_VAR_PREFIX}{idx} = {idx}",
        session_id=MAIN_SESSION,
        init_script=init_script,
        req_id=rid,
        deadline=Deadline(5.0),
    )
    env.run.record(f"t={env.sched.now:.3f} pool.execute(main, {idx}) -> {res.get('status')} code={res.get('code')}")


def _ev_other_crash(env: EventEnv) -> None:
    idx, rid = env.next_ext_id("crash")
    env.targeted_faults[rid] = ec.WORKER_CRASHED
    res = env.pool.execute(f"crash_{idx} = {idx}", session_id=OTHER_SESSION, req_id=rid, deadline=Deadline(5.0))
    env.run.record(f"t={env.sched.now:.3f} other_crash({idx}) -> {res.get('status')} code={res.get('code')}")


def _trigger_main_timeout(env: EventEnv, fault_code: str, label: str) -> None:
    token, _rid = env.next_ext_id("fault")
    env.main_faults.append((token, fault_code))
    env.run.record(f"t={env.sched.now:.3f} {label}(armed)")

    def armed() -> bool:
        return any(tok == token for tok, _code in env.main_faults) and not env.client.shutdown_started

    # Wait for an already-running pass to take the fault or finish before starting a new run;
    # calling run_all() unconditionally would cancel the in-flight pass and only ever fault cell 0.
    # The wait is a real poll, not a sleep: in a chain this thread is the only poller, and a pass
    # waiting for a dependent's resend (GeometricSessionManager._wait_cell_unlocked) only moves on
    # when a poll applies its results and resends the dependents. Send any code held in _late before
    # each check so a pass waiting on a late cell finishes instead of stalling until the quiet limit.
    while armed():
        env.client.send_late()
        if not env.is_pass_running():
            break
        env.client.poll_once()
    if armed():
        env.client.run_all()


def _ev_timeout_kill(env: EventEnv) -> None:
    _trigger_main_timeout(env, ec.EXECUTION_TIMEOUT, "timeout_kill")


def _ev_timeout_no_kill(env: EventEnv) -> None:
    _trigger_main_timeout(env, SOFT_EXECUTION_TIMEOUT, "timeout_no_kill")


def _ev_worker_recycle(env: EventEnv) -> None:
    idx, rid = env.next_ext_id("recycle")
    env.targeted_faults[rid] = RETIRE_AFTER_RUN
    res = env.pool.execute(f"recycle_{idx} = {idx}", session_id=None, req_id=rid, deadline=Deadline(5.0))
    env.run.record(f"t={env.sched.now:.3f} worker_recycle({idx}) -> {res.get('status')} code={res.get('code')}")


def _ev_idle_worker_evict(env: EventEnv) -> None:
    # Keep the mirror session alive with zero-wait polls while letting the worker sit idle
    # past idle_worker_ttl_sec so the pool's idle reaper evicts it.
    step_sec = min(0.18, env.settings.mirror_idle_sec * 0.4)
    # The idle reaper only looks every ttl / 6 (BaseProcessPool.__init__), so wait one interval past the TTL.
    ttl = env.settings.idle_worker_ttl_sec
    total_sec = ttl + ttl / 6.0 + 0.22
    steps = max(2, int(total_sec / step_sec) + 1)
    with env.client.lock:
        if env.client.shutdown_started:
            return
        env.client_paused = True
        try:
            env.run.record(f"t={env.sched.now:.3f} idle_worker_evict(steps={steps}, step={step_sec:.2f}s)")
            for _idx in range(steps):
                env.sched.sleep(step_sec)
                if env.client.shutdown_started:
                    return
                if env.probe_results_locked(req_id=env.next_ext_id("keepalive")[1]) is None:
                    return
            env.client.last_edit_time = env.sched.now
        finally:
            env.client_paused = False


def _ev_shutdown(env: EventEnv) -> None:
    env.client.shutdown_started = True
    env.run.record(f"t={env.sched.now:.3f} shutdown()")
    env.manager.shutdown(wait=True, timeout=5.0)
    env.pool.shutdown()


# Weights: the 11 common events (edit_code, edit_data, poll, add_cell, delete_cell, move, run,
# delete_line, swap, batch, late_code) sum to 126 and the 14 rare chain events sum to 14, giving
# 126/140 = 9/10 common events.
# shutdown has weight 0 in random chains because it terminates the service permanently.
COMMON_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "edit_code",
        "edit_data",
        "poll",
        "add_cell",
        "delete_cell",
        "move",
        "run",
        "delete_line",
        "swap",
        "batch",
        "late_code",
    }
)

EVENTS: tuple[EventSpec, ...] = (
    # Cells
    EventSpec("edit_code", _ev_edit_code, weight=30, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("edit_data", _ev_edit_data, weight=24, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("add_cell", _ev_add_cell, weight=9, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("delete_cell", _ev_delete_cell, weight=9, covers_sync_fields=("ops",), covers_cell_ops=(DeleteCell,), covers_manager_methods=("sync",)),
    EventSpec("move", _ev_move, weight=9, covers_sync_fields=("ops",), covers_cell_ops=(MoveCell,), covers_manager_methods=("sync",)),
    EventSpec("delete_line", _ev_delete_line, weight=3, covers_sync_fields=("ops",), covers_cell_ops=(DeleteCell, MoveCell), covers_manager_methods=("sync",)),
    EventSpec("swap", _ev_swap, weight=3, covers_sync_fields=("ops",), covers_cell_ops=(MoveCell,), covers_manager_methods=("sync",)),
    EventSpec("batch", _ev_batch, weight=3, covers_sync_fields=("ops", "run", "reset"), covers_cell_ops=(DeleteCell, MoveCell, SetCell), covers_manager_methods=("sync",)),
    EventSpec("late_code", _ev_late_code, weight=3, covers_sync_fields=("partial", "cells", "ops"), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("run", _ev_run, weight=9, covers_sync_fields=("run",), covers_manager_methods=("sync",)),
    EventSpec("reset", _ev_reset, weight=1, covers_sync_fields=("reset",), covers_manager_methods=("sync",)),
    EventSpec("init_script", _ev_init_script, weight=1, covers_sync_fields=("init_script",), covers_manager_methods=("sync",)),
    EventSpec("full_resend", _ev_full_resend, weight=1, covers_sync_fields=("partial", "cells", "ops"), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    # Client
    EventSpec("poll", _ev_poll, weight=24, covers_manager_methods=("results",)),
    EventSpec("lost_poll", _ev_lost_poll, weight=1, covers_manager_methods=("results",)),
    EventSpec("expire_and_return", _ev_expire_and_return, weight=1),
    # Other callers
    EventSpec("other_wb", _ev_other_wb, weight=1, covers_pool_methods=("execute",)),
    EventSpec("one_shot", _ev_one_shot, weight=1, covers_pool_methods=("execute",)),
    EventSpec("reset_session", _ev_reset_session, weight=1, empties_session=True, covers_pool_methods=("reset_session",)),
    EventSpec("pool_execute", _ev_pool_execute, weight=1, covers_pool_methods=("execute",)),
    # Service
    EventSpec("other_crash", _ev_other_crash, weight=1, empties_session=True),
    EventSpec("timeout_kill", _ev_timeout_kill, weight=1, empties_session=True),
    EventSpec("timeout_no_kill", _ev_timeout_no_kill, weight=1),
    # Both kill the worker while it holds the main session (worker_recycle sets pending_exit so
    # release_worker reaps the slot even with active sessions, compute_service/worker_base.py:379-380;
    # the idle reaper evicts a worker with sessions too), so both count as a worker kill in EXCLUDED.
    EventSpec("worker_recycle", _ev_worker_recycle, weight=1, empties_session=True),
    EventSpec("idle_worker_evict", _ev_idle_worker_evict, weight=1, empties_session=True),
    EventSpec("shutdown", _ev_shutdown, weight=0, covers_pool_methods=("shutdown",), covers_manager_methods=("shutdown",)),
)

EVENTS_BY_NAME: dict[str, EventSpec] = {ev.name: ev for ev in EVENTS}


def _build_excluded() -> dict[tuple[str, str], str]:
    empties = [ev.name for ev in EVENTS if ev.empties_session]
    out: dict[tuple[str, str], str] = {}
    for a in empties:
        for b in empties:
            if a != b:
                out[(a, b)] = "two different session-emptying events: a pass restarts at most once"
    return out


EXCLUDED: dict[tuple[str, str], str] = _build_excluded()


def exclusion_reason(event_a: str, event_b: str) -> str | None:
    """Return the reason ``(event_a, event_b)`` is excluded, or ``None`` if it runs."""
    return EXCLUDED.get((event_a, event_b))
