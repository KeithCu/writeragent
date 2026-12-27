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
from compute_service.json_forward import CellsResultsRequest, DeleteCell, MoveCell, SetCell
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    DIRECT_VAR_PREFIX,
    RETIRE_AFTER_RUN,
    SOFT_EXECUTION_TIMEOUT,
    FakeWorker,
    OrderRun,
    SheetClient,
)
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
    main_faults: deque[str] = field(default_factory=deque)
    targeted_faults: dict[str, str] = field(default_factory=dict)
    main_timeout_fired: bool = False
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
            return self.main_faults.popleft()
        return None

    def is_pass_running(self) -> bool:
        """Check via zero-wait ``manager.results`` whether a pass is active on the main workbook."""
        with self.client.lock:
            after = self.client.after
            try:
                reply, _raw = self.manager.results(
                    MAIN_SESSION,
                    CellsResultsRequest(req_id=self.next_ext_id("probe")[1], after=after),
                    deadline=Deadline(0.0),
                )
            except MirrorShutdownError:
                if not self.client.shutdown_started:
                    raise
                return True
            return bool(reply["running"])


@dataclass(frozen=True)
class EventSpec:
    """One row of the compute-service event table."""

    name: str
    group: str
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
    env.main_faults.append(fault_code)
    env.run.record(f"t={env.sched.now:.3f} {label}(armed)")
    if not env.is_pass_running() and not env.client.shutdown_started:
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
    total_sec = env.settings.idle_worker_ttl_sec + 0.22
    steps = max(2, int(total_sec / step_sec) + 1)
    with env.client.lock:
        if env.client.shutdown_started:
            return
        env.run.record(f"t={env.sched.now:.3f} idle_worker_evict(steps={steps}, step={step_sec:.2f}s)")
        for _idx in range(steps):
            env.sched.sleep(step_sec)
            if env.client.shutdown_started:
                return
            try:
                env.manager.results(
                    MAIN_SESSION,
                    CellsResultsRequest(req_id=env.next_ext_id("keepalive")[1], after=env.client.after),
                    deadline=Deadline(0.0),
                )
            except MirrorShutdownError:
                if not env.client.shutdown_started:
                    raise
                return
        env.client.last_edit_time = env.sched.now


def _ev_shutdown(env: EventEnv) -> None:
    env.client.shutdown_started = True
    env.run.record(f"t={env.sched.now:.3f} shutdown()")
    env.manager.shutdown(wait=True, timeout=5.0)
    env.pool.shutdown()


# Weights: the 7 common events (edit_code, edit_data, poll, add_cell, delete_cell, move, run)
# sum to 126 and the 14 rare chain events sum to 14, giving 126/140 = 9/10 common events.
# shutdown has weight 0 in random chains because it terminates the service permanently.
COMMON_EVENT_NAMES: frozenset[str] = frozenset(
    {"edit_code", "edit_data", "poll", "add_cell", "delete_cell", "move", "run"}
)

EVENTS: tuple[EventSpec, ...] = (
    # Cells
    EventSpec("edit_code", "cells", _ev_edit_code, weight=30, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("edit_data", "cells", _ev_edit_data, weight=24, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("add_cell", "cells", _ev_add_cell, weight=12, covers_sync_fields=("ops",), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    EventSpec("delete_cell", "cells", _ev_delete_cell, weight=12, covers_sync_fields=("ops",), covers_cell_ops=(DeleteCell,), covers_manager_methods=("sync",)),
    EventSpec("move", "cells", _ev_move, weight=12, covers_sync_fields=("ops",), covers_cell_ops=(MoveCell,), covers_manager_methods=("sync",)),
    EventSpec("run", "cells", _ev_run, weight=12, covers_sync_fields=("run",), covers_manager_methods=("sync",)),
    EventSpec("reset", "cells", _ev_reset, weight=1, covers_sync_fields=("reset",), covers_manager_methods=("sync",)),
    EventSpec("init_script", "cells", _ev_init_script, weight=1, covers_sync_fields=("init_script",), covers_manager_methods=("sync",)),
    EventSpec("full_resend", "cells", _ev_full_resend, weight=1, covers_sync_fields=("partial", "cells", "ops"), covers_cell_ops=(SetCell,), covers_manager_methods=("sync",)),
    # Client
    EventSpec("poll", "client", _ev_poll, weight=24, covers_manager_methods=("results",)),
    EventSpec("lost_poll", "client", _ev_lost_poll, weight=1, covers_manager_methods=("results",)),
    EventSpec("expire_and_return", "client", _ev_expire_and_return, weight=1),
    # Other callers
    EventSpec("other_wb", "other_callers", _ev_other_wb, weight=1, covers_pool_methods=("execute",)),
    EventSpec("one_shot", "other_callers", _ev_one_shot, weight=1, covers_pool_methods=("execute",)),
    EventSpec("reset_session", "other_callers", _ev_reset_session, weight=1, empties_session=True, covers_pool_methods=("reset_session",)),
    EventSpec("pool_execute", "other_callers", _ev_pool_execute, weight=1, covers_pool_methods=("execute",)),
    # Service
    EventSpec("other_crash", "service", _ev_other_crash, weight=1, empties_session=True),
    EventSpec("timeout_kill", "service", _ev_timeout_kill, weight=1, empties_session=True),
    EventSpec("timeout_no_kill", "service", _ev_timeout_no_kill, weight=1),
    EventSpec("worker_recycle", "service", _ev_worker_recycle, weight=1, empties_session=True, covers_pool_methods=("should_recycle_worker",)),
    EventSpec("idle_worker_evict", "service", _ev_idle_worker_evict, weight=1, empties_session=True),
    EventSpec("shutdown", "service", _ev_shutdown, weight=0, covers_pool_methods=("shutdown",), covers_manager_methods=("shutdown",)),
)

EVENTS_BY_NAME: dict[str, EventSpec] = {ev.name: ev for ev in EVENTS}


def _build_excluded() -> dict[tuple[str, str], str]:
    empties = [ev.name for ev in EVENTS if ev.empties_session]
    out: dict[tuple[str, str], str] = {}
    for ev_name in empties:
        reason = "empties session with pool.execute on the same session: direct call consumes namespace_created"
        out[(ev_name, "pool_execute")] = reason
        out[("pool_execute", ev_name)] = reason
    for a in empties:
        for b in empties:
            if a != b:
                out[(a, b)] = "two different session-emptying events: a pass restarts at most once"
    return out


EXCLUDED: dict[tuple[str, str], str] = _build_excluded()


def exclusion_reason(event_a: str, event_b: str) -> str | None:
    """Return the reason ``(event_a, event_b)`` is excluded, or ``None`` if it runs."""
    return EXCLUDED.get((event_a, event_b))
