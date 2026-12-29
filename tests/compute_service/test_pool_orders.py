# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Concurrency fuzz tests driving ``FormulaProcessPool`` directly from client threads.

Each run creates 1 to 3 workers (``worker_max_tasks=3``, or 1 in ``recycling``) and
3 or 4 client threads issuing 4 calls each (6 in ``recycling``) spaced 0 to 400 ms
apart. Calls are either ``execute`` (isolated or sticky on ``"a"`` / ``"b"``, with
``"a"`` twice as often) or ``reset_session`` on ``"a"`` / ``"b"``. A quarter of the
calls use a 1 s budget with 620 ms left, which gives an execute 120 ms of queue
wait before the half-budget cutoff and a reset the full 620 ms; the rest use
30 seconds.

Run kinds:
- ``healthy``: no faults, no idle cleanup.
- ``recycling``: no faults, ``worker_max_tasks=1``, 6 calls/client, 3/4 isolated.
- ``faults``: 5 to 10 percent faults across crash, timeout, spawn failure, and broken pipe.
- ``idle``: ``idle_worker_ttl_sec=0.3`` with 5 percent faults.
- ``shutdown``: calls ``pool.shutdown()`` at a random moment within the first 200 ms.
- ``line_trace``: enables ``Scheduler`` ``line_files`` on the three service modules.

Checks:
- Check 1: Shared sessions keep all names since the last loss and never see foreign names;
  isolated calls see nothing. An ``ok`` ``reset_session`` strictly between two calls on
  a session must leave the later call's table empty.
- Check 2: Any loss reports ``session_reset: true``, unless an ``ok`` ``reset_session``
  overlapped the interval between the previous and current call or idle cleanup is on
  and the session sat idle for at least ``idle_worker_ttl_sec``.
- Check 3: With no faults and no idle cleanup, only ``reset_session`` loses names, and
  no execute reply reports ``session_reset: true`` (checked after the history loop so
  missing-reset losses fail Check 3 first).
- Check 4: Outside ``shutdown()``, calls answering ``WORKER_POOL_BUSY``, ``QUEUE_TIMEOUT``,
  ``WORKER_SPAWN_FAILED``, or ``WORKER_PIPE_BROKEN`` never appear in the worker history,
  and no call appears twice (including ``died`` records for crashed/timed-out cells,
  which Checks 1–3 skip).
- Check 5: With no faults (and no mid-run shutdown), 30 s ``execute`` and ``reset_session``
  calls always answer ok.
- Check 6: Once clients finish and idle-eviction leases drain (up to 5 virtual seconds,
  checked under the same ``_cond`` hold as the asserts), no session gates, leases, or
  recycling marks remain and every live worker is idle. After ``shutdown()`` all threads
  end (mid-run shutdown may leave a recycling mark).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Literal

import pytest

from compute_service import error_codes as ec
from compute_service import formula_mirror, formula_pool, worker_base
from compute_service.config import ComputeSettings
from compute_service.formula_pool import FormulaProcessPool
from compute_service.worker_base import BaseProcessPool
from plugin.framework import child_runtime
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    FakeCallRecord,
    FakeWorker,
    simulated_service,
)
from tests.harness.order_runs import (
    OrderFailure,
    OrderRun,
    planted,
    run_orders,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser

RunMode = Literal["healthy", "recycling", "faults", "idle", "shutdown", "line_trace"]

_DEFAULT_ORDERS = 200
_SPAWN_DELAY_SEC = 0.020
_KILL_DELAY_SEC = 0.005
_IDLE_TTL_SEC = 0.3
_IDLE_DRAIN_SEC = 5.0
_SHORT_DEADLINE_SEC = 0.62
_LONG_DEADLINE_SEC = 30.0
_GAP_MAX_MS = 400
_SHUTDOWN_MAX_MS = 200
_FAULT_CODES = (
    ec.WORKER_CRASHED,
    ec.EXECUTION_TIMEOUT,
    ec.WORKER_SPAWN_FAILED,
    ec.WORKER_PIPE_BROKEN,
)
_UNRUN_CODES = frozenset(
    {
        ec.WORKER_POOL_BUSY,
        ec.QUEUE_TIMEOUT,
        ec.WORKER_SPAWN_FAILED,
        ec.WORKER_PIPE_BROKEN,
    }
)
_NORMAL_CALLS: tuple[tuple[str, str | None], ...] = (
    ("execute", None),
    ("execute", "a"),
    ("execute", "a"),
    ("execute", "b"),
    ("execute", None),
    ("execute", "a"),
    ("execute", "a"),
    ("execute", "b"),
    ("reset_session", "a"),
    ("reset_session", "b"),
)
_RECYCLING_SHARED_CALLS: tuple[tuple[str, str | None], ...] = (
    ("execute", "a"),
    ("execute", "a"),
    ("execute", "b"),
    ("reset_session", "a"),
    ("reset_session", "b"),
)
LINE_FILES: tuple[str, ...] = tuple(
    path
    for path in (formula_pool.__file__, worker_base.__file__, formula_mirror.__file__)
    if path is not None
)


@dataclass(frozen=True)
class _ExecuteCall:
    name: str
    session: str | None
    budget_sec: float
    reply: dict[str, Any]

    @property
    def code(self) -> str | None:
        raw = self.reply.get("code")
        return raw if isinstance(raw, str) else None


@dataclass(frozen=True)
class _ResetCall:
    session: str
    start: float
    end: float
    budget_sec: float
    status: str | None
    code: str | None


def _reply_session_reset(reply: dict[str, Any]) -> bool:
    env_flag = bool(reply.get("session_reset"))
    raw = reply.get("result_json")
    if isinstance(raw, (bytes, bytearray)):
        parsed = json.loads(raw.decode("utf-8"))
        body_flag = bool(parsed.get("session_reset"))
        assert env_flag == body_flag, (
            f"Envelope session_reset={env_flag} disagrees with body session_reset={body_flag}"
        )
    return env_flag


def _pick_call(sched: Scheduler, mode: RunMode) -> tuple[str, str | None]:
    if mode == "recycling":
        if sched.choose(4, "isolated") != 0:
            return ("execute", None)
        return _RECYCLING_SHARED_CALLS[sched.choose(len(_RECYCLING_SHARED_CALLS), "call_kind")]
    return _NORMAL_CALLS[sched.choose(len(_NORMAL_CALLS), "call_kind")]


def _check_history_and_replies(
    history: list[FakeCallRecord],
    execute_calls: list[_ExecuteCall],
    reset_calls: list[_ResetCall],
    *,
    faults_on: bool,
    idle_ttl: float,
    shutdown_during_run: bool,
) -> None:
    exec_by_name = {call.name: call for call in execute_calls}

    # Check 4: no call runs twice, and unrun error codes never appear in history.
    names_seen: set[str] = set()
    for rec in history:
        assert rec.name not in names_seen, f"Call {rec.name} appeared more than once in history"
        names_seen.add(rec.name)

    if not shutdown_during_run:
        for call in execute_calls:
            if call.code in _UNRUN_CODES:
                assert call.name not in names_seen, (
                    f"Call {call.name} answered {call.code} but appears in execution history"
                )

    # Check 5: without faults or mid-run shutdown, every 30 s call answers ok.
    if not faults_on and not shutdown_during_run:
        for call in execute_calls:
            if call.budget_sec >= _LONG_DEADLINE_SEC:
                assert call.reply.get("status") == "ok", (
                    f"30s call {call.name} answered {call.code}: {call.reply!r}"
                )
        for reset in reset_calls:
            if reset.budget_sec >= _LONG_DEADLINE_SEC:
                assert reset.status == "ok", (
                    f"30s reset_session({reset.session!r}) answered {reset.code}"
                )

    # Checks 1, 2, 3: namespace preservation, reset reporting, and justified losses.
    defined_on: dict[str, set[str]] = {}
    live_on: dict[str, set[str]] = {}
    prev_end: dict[str, float] = {}

    for rec in history:
        if rec.died:
            continue
        if rec.session is None:
            assert not rec.seen, f"Isolated call {rec.name} saw names {sorted(rec.seen)}"
            continue

        sid = rec.session
        all_defined = defined_on.setdefault(sid, set())
        expected = live_on.setdefault(sid, set())

        foreign = rec.seen - all_defined
        assert not foreign, f"Call {rec.name} on session {sid!r} saw foreign names {sorted(foreign)}"

        if sid in prev_end and any(
            r.session == sid and r.status == "ok" and r.start >= prev_end[sid] and r.end <= rec.start
            for r in reset_calls
        ):
            assert not rec.seen, (
                f"Session {sid!r} still had names {sorted(rec.seen)} in {rec.name} after ok reset_session"
            )

        missing = expected - rec.seen
        if missing:
            # A partial loss means two workers held conflicting copies of the same session.
            assert not rec.seen, (
                f"Session {sid!r} partial loss before {rec.name}: saw {sorted(rec.seen)}, missing {sorted(missing)}"
            )
            prev_t = prev_end[sid]
            had_reset = any(
                r.session == sid and r.status == "ok" and r.end >= prev_t and r.start <= rec.start
                for r in reset_calls
            )
            idle_expired = idle_ttl > 0.0 and (rec.start - prev_t) >= idle_ttl

            call = exec_by_name[rec.name]
            reported = _reply_session_reset(call.reply)
            assert reported == rec.session_reset, (
                f"Call {rec.name} reply session_reset={reported} disagrees with worker {rec.session_reset}"
            )
            if not reported and not had_reset and not idle_expired:
                raise AssertionError(
                    f"Session {sid!r} lost names {sorted(missing)} before {rec.name} "
                    f"without session_reset: true (prev_end={prev_t:.3f}, start={rec.start:.3f})"
                )
            if not faults_on and idle_ttl == 0.0 and not had_reset:
                raise AssertionError(
                    f"Session {sid!r} lost names {sorted(missing)} before {rec.name} without reset_session"
                )
            expected = set(rec.seen)
            live_on[sid] = expected

        expected.add(rec.name)
        all_defined.add(rec.name)
        prev_end[sid] = rec.end

    # Checked after the loop so missing-reset losses report Check 3 first.
    if not faults_on and idle_ttl == 0.0:
        for call in execute_calls:
            assert not _reply_session_reset(call.reply), (
                f"{call.name} reports session_reset with nothing lost"
            )


def run_pool_order(
    run: OrderRun,
    *,
    mode: RunMode,
    fault_pct: int | None = None,
    workers_override: int | None = None,
    clients_override: int | None = None,
    calls_override: int | None = None,
    line_files: tuple[str, ...] = (),
    line_share: float = 0.0,
    line_seed: int = 0,
) -> None:
    sched_kwargs: dict[str, Any] = {"max_steps": 50_000, "max_virtual_sec": 120.0}
    if mode == "line_trace":
        sched_kwargs["line_files"] = LINE_FILES
        sched_kwargs["line_share"] = 0.25
        sched_kwargs["line_seed"] = run.seed
    else:
        sched_kwargs["line_files"] = line_files
        sched_kwargs["line_share"] = line_share
        sched_kwargs["line_seed"] = line_seed

    with Scheduler(random_chooser(run.seed), **sched_kwargs) as sched:
        run.scheduler = sched
        drawn_workers = 1 + sched.choose(3, "workers")
        n_workers = drawn_workers if workers_override is None else workers_override
        max_tasks = 1 if mode == "recycling" else 3
        drawn_clients = 3 + sched.choose(2, "clients")
        n_clients = drawn_clients if clients_override is None else clients_override
        default_calls = 6 if mode == "recycling" else 4
        calls_per_client = default_calls if calls_override is None else calls_override
        idle_ttl = _IDLE_TTL_SEC if mode == "idle" else 0.0
        shutdown_during_run = mode == "shutdown"

        if fault_pct is not None:
            active_fault_pct = fault_pct
        elif mode == "faults":
            active_fault_pct = 5 + sched.choose(6, "fault_pct")
        elif mode == "idle":
            active_fault_pct = 5
        else:
            active_fault_pct = 0
        faults_on = active_fault_pct > 0

        run.record(
            f"config: mode={mode} workers={n_workers} max_tasks={max_tasks} "
            f"clients={n_clients} calls={calls_per_client} fault_pct={active_fault_pct} "
            f"idle_ttl={idle_ttl}"
        )

        history: list[FakeCallRecord] = []
        execute_calls: list[_ExecuteCall] = []
        reset_calls: list[_ResetCall] = []

        def pick_fault(_worker: FakeWorker, _payload: dict[str, Any]) -> str | None:
            if not faults_on:
                return None
            if sched.choose(100, "fault_roll") < active_fault_pct:
                return _FAULT_CODES[sched.choose(len(_FAULT_CODES), "fault_code")]
            return None

        def make_worker(wid: int) -> FakeWorker:
            return FakeWorker(
                sched,
                wid,
                fault_picker=pick_fault,
                spawn_delay_sec=_SPAWN_DELAY_SEC,
                kill_delay_sec=_KILL_DELAY_SEC,
                history=history,
            )

        with simulated_service(sched, make_worker) as created_workers:
            settings_obj = ComputeSettings(
                workers=n_workers,
                worker_max_tasks=max_tasks,
                idle_worker_ttl_sec=idle_ttl,
            )
            pool = FormulaProcessPool(settings=settings_obj)

            def make_deadline(is_short: bool) -> tuple[float, Deadline]:
                if is_short:
                    # A 1.0 s budget with 0.62 s left still has 0.12 s of queue wait
                    # after the half cutoff, so the cell can reach the gate, the lease, and a worker.
                    return _SHORT_DEADLINE_SEC, Deadline.from_absolute(
                        1.0, child_runtime.time.monotonic() + _SHORT_DEADLINE_SEC
                    )
                return _LONG_DEADLINE_SEC, Deadline(_LONG_DEADLINE_SEC)

            def run_client(client_idx: int) -> None:
                for call_idx in range(calls_per_client):
                    if call_idx > 0:
                        gap_ms = sched.choose(_GAP_MAX_MS + 1, "gap_ms")
                        if gap_ms > 0:
                            sched.sleep(gap_ms / 1000.0)
                    action, sid = _pick_call(sched, mode)
                    is_short = sched.choose(4, "short_deadline") == 0
                    budget_sec, deadline = make_deadline(is_short)
                    if action == "reset_session":
                        assert sid is not None
                        t0 = sched.now
                        reply = pool.reset_session(sid, deadline=deadline)
                        t1 = sched.now
                        raw_code = reply.get("code")
                        reset_code = raw_code if isinstance(raw_code, str) else None
                        reset_calls.append(_ResetCall(sid, t0, t1, budget_sec, reply.get("status"), reset_code))
                        run.record(
                            f"t={t1:.3f} c{client_idx}.{call_idx} reset({sid}, {budget_sec:.3f}s) "
                            f"-> {reply.get('status')} code={reply.get('code')}"
                        )
                    else:
                        name = f"c{client_idx}_{call_idx}"
                        reply = pool.execute(
                            f"{name} = {call_idx}",
                            session_id=sid,
                            req_id=name,
                            deadline=deadline,
                        )
                        execute_calls.append(_ExecuteCall(name, sid, budget_sec, reply))
                        run.record(
                            f"t={sched.now:.3f} c{client_idx}.{call_idx} exec({name}, sid={sid}, "
                            f"{budget_sec:.3f}s) -> {reply.get('status')} code={reply.get('code')} "
                            f"reset={bool(reply.get('session_reset'))}"
                        )

            def shutdown_later() -> None:
                delay_ms = sched.choose(_SHUTDOWN_MAX_MS + 1, "shutdown_ms")
                if delay_ms > 0:
                    sched.sleep(delay_ms / 1000.0)
                run.record(f"t={sched.now:.3f} shutdown()")
                pool.shutdown()

            def driver() -> None:
                client_handles = [
                    sched.spawn(lambda ci=idx: run_client(ci), f"client-{idx}")
                    for idx in range(n_clients)
                ]
                shutdown_handle = sched.spawn(shutdown_later, "shutdown-driver") if shutdown_during_run else None
                for handle in client_handles:
                    handle.join()
                if shutdown_handle is not None:
                    shutdown_handle.join()

                if not shutdown_during_run:
                    # Check 6 (before shutdown): drain idle-reaper leases and assert under one hold.
                    drain_end = sched.now + _IDLE_DRAIN_SEC
                    with pool._cond:
                        while idle_ttl > 0.0 and pool._leased and sched.now < drain_end:
                            pool._cond.wait(0.02)
                        assert not pool._session_locks, f"Session gates left: {pool._session_locks!r}"
                        assert not pool._leased, f"Leases left: {pool._leased!r}"
                        assert not pool._recycling, f"Recycling marks left: {pool._recycling!r}"
                        not_idle = [w.worker_id for w in pool.workers if w.is_alive() and w not in pool._idle]
                        assert not not_idle, f"Live workers not idle: {not_idle!r}"
                    pool.shutdown()

            sched.spawn(driver, "driver")
            sched.run()

            # Check 6 (after shutdown): all threads exited and pool state is cleared.
            assert not pool._session_locks, f"Session gates left after shutdown: {pool._session_locks!r}"
            assert not pool._leased, f"Leases left after shutdown: {pool._leased!r}"
            if not shutdown_during_run:
                assert not pool._recycling, f"Recycling marks left after shutdown: {pool._recycling!r}"
            assert not pool._sessions, f"Sessions left after shutdown: {pool._sessions!r}"
            assert all(not w.is_alive() for w in created_workers), "Workers still alive after shutdown"

        _check_history_and_replies(
            history,
            execute_calls,
            reset_calls,
            faults_on=faults_on,
            idle_ttl=idle_ttl,
            shutdown_during_run=shutdown_during_run,
        )


def test_pool_orders_healthy() -> None:
    run_orders(lambda run: run_pool_order(run, mode="healthy"), _DEFAULT_ORDERS)


def test_pool_orders_recycling() -> None:
    run_orders(lambda run: run_pool_order(run, mode="recycling"), _DEFAULT_ORDERS)


def test_pool_orders_faults() -> None:
    run_orders(lambda run: run_pool_order(run, mode="faults"), _DEFAULT_ORDERS)


def test_pool_orders_idle_cleanup() -> None:
    run_orders(lambda run: run_pool_order(run, mode="idle"), _DEFAULT_ORDERS)


def test_pool_orders_shutdown() -> None:
    run_orders(lambda run: run_pool_order(run, mode="shutdown"), _DEFAULT_ORDERS)


def test_pool_orders_line_trace() -> None:
    run_orders(lambda run: run_pool_order(run, mode="line_trace"), _DEFAULT_ORDERS)


def test_planted_session_gate_broken() -> None:
    # Fresh Lock per caller keeps finally's lock.release() valid while letting every caller in.
    with planted(FormulaProcessPool, "_session_gate", "lock = entry.lock", "lock = threading.Lock()"):
        with pytest.raises(OrderFailure, match=r"lost names|partial loss"):
            run_orders(
                lambda run: run_pool_order(run, mode="healthy"),
                100,
                respect_env=False,
            )


def test_planted_expect_namespace_false() -> None:
    with planted(
        FormulaProcessPool,
        "execute",
        "expect_namespace=(admission is not None and admission.had_binding),",
        "expect_namespace=False,",
    ):
        with pytest.raises(OrderFailure, match="session_reset"):
            run_orders(
                lambda run: run_pool_order(run, mode="faults", fault_pct=5),
                200,
                respect_env=False,
            )


def test_planted_finalize_drops_stale_session() -> None:
    with planted(
        FormulaProcessPool,
        "_finalize_session",
        "if sess.stale_since is None:\n                            sess.stale_since = now",
        "self._sessions.pop(session_id, None)",
    ):
        with pytest.raises(OrderFailure, match="session_reset"):
            run_orders(
                lambda run: run_pool_order(run, mode="faults", fault_pct=5),
                300,
                respect_env=False,
            )


def test_planted_recycle_ignores_sessions() -> None:
    with planted(
        FormulaProcessPool,
        "should_recycle_worker",
        "not self._worker_has_sessions(worker) and ",
        "",
    ):
        with pytest.raises(OrderFailure, match="without reset_session"):
            run_orders(
                lambda run: run_pool_order(run, mode="healthy"),
                30,
                respect_env=False,
            )


def test_planted_release_missing_notify_all() -> None:
    with planted(
        BaseProcessPool,
        "release_worker",
        "                self._cond.notify_all()",
        "                pass",
    ):
        with pytest.raises(OrderFailure, match=r"WORKER_POOL_BUSY|QUEUE_TIMEOUT"):
            run_orders(
                lambda run: run_pool_order(run, mode="healthy"),
                50,
                respect_env=False,
            )


def test_planted_recycle_drops_lease_before_kill() -> None:
    # Waiters wake while the worker is still alive, skip its slot, and are not woken again after the kill.
    with planted(
        BaseProcessPool,
        "release_worker",
        '        if self._reap(worker, "recycle"):\n'
        "            worker.pending_exit = False\n"
        "            self._clear_recycling_mark(worker)\n"
        "        self._drop_lease(worker)",
        "        self._drop_lease(worker)\n"
        '        if self._reap(worker, "recycle"):\n'
        "            worker.pending_exit = False\n"
        "            self._clear_recycling_mark(worker)",
    ):
        with pytest.raises(OrderFailure, match=r"WORKER_POOL_BUSY|QUEUE_TIMEOUT"):
            run_orders(
                lambda run: run_pool_order(run, mode="recycling"),
                50,
                respect_env=False,
            )


def test_planted_new_session_refused_while_recycling() -> None:
    with planted(
        FormulaProcessPool,
        "_pick_new_shared_worker",
        "if not self.workers:",
        "if self._recycling:",
    ):
        with pytest.raises(OrderFailure, match="answered SERVICE_SHUTDOWN"):
            run_orders(
                lambda run: run_pool_order(run, mode="recycling"),
                200,
                respect_env=False,
            )


def test_planted_reset_of_unknown_session_errors() -> None:
    with planted(
        FormulaProcessPool,
        "reset_session",
        'if s is None:\n                return {"status": "ok"}',
        'if s is None:\n                return error_dict(ec.INVALID_REQUEST, "unknown session")',
    ):
        with pytest.raises(OrderFailure, match="answered INVALID_REQUEST"):
            run_orders(
                lambda run: run_pool_order(run, mode="healthy"),
                20,
                respect_env=False,
            )
