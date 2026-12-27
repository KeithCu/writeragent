# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Concurrency fuzz tests for ``GeometricSessionManager`` on ``FormulaProcessPool``.

Client rules (enforced by :class:`SheetClient` to match Calc):
- Rule 1: Syncs go out one at a time; with a separate poll thread, hold one scheduler
  lock while sending a sync or handling a reply.
- Rule 2: When a ``move`` or a full resend goes out, discard the reply to any poll
  sent before it (tracked via ``poll_epoch``) and poll again with the same ``after``.
- Rule 3: Before a full resend—and after ``unknown_session`` or ``out_of_order``—
  forget all cached values and reset ``after`` to 0.

Checks:
- Check 1: Once edits stop and polling is quiet, every cell matches a sequential
  plain run from top to bottom starting from an empty namespace table.
- Check 2: Every cell has an answer, and applied ``seq`` values strictly increase.
- Check 3: After ``shutdown()`` of the manager and pool, no leases, session gates,
  recycling marks, sessions, or live workers remain, and all threads have ended.
- Check 4: Without faults, the sheet becomes quiet within 4 virtual seconds after
  the last edit (catching missing wake-ups hidden behind the 5 s cell wait).

Deliberate scenario limits (valid service behaviour left out on purpose):
- ``waits_on`` only names cells above (``dep < pos``): when a later cell changes,
  the service settles an earlier cell's data without starting a new pass on purpose.
- Crashed cells keep their error until the next pass: ``own_faults`` runs Check 2
  first, then disables faults, sends ``run=True``, and runs Check 1 on that pass.
- At most one external reset or one external crash per run, never both: the service
  restarts a pass once on a lost namespace, not twice.
- No direct ``/v1/execute`` on the main workbook session while a pass is running.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from hypothesis import given, note, settings, strategies as st
import pytest

from compute_service import error_codes as ec
from compute_service.config import ComputeSettings
from compute_service.formula_mirror import GeometricSessionManager
from compute_service.formula_pool import FormulaProcessPool
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    DirectSheetTransport,
    FakeWorker,
    OrderFailure,
    OrderRun,
    SheetClient,
    planted,
    run_orders,
    simulated_service,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser
from tests.harness.vhs_budget import vhs_max_examples

RunMode = Literal["healthy", "other_wb", "other_crash", "external_reset", "own_faults"]

_MAIN_SESSION = "wb-main"
_OTHER_SESSION = "wb-other"
_STEP_DELAYS_SEC = (0.0, 0.010, 0.030, 0.200)
_QUIET_LIMIT_SEC = 4.0
# The plan sets no limit while faults are on; 15 s is a loose backstop that reports an
# endless poll loop with Check 4's message before the scheduler's 60 s virtual limit does.
_FAULT_QUIET_LIMIT_SEC = 15.0
_DEFAULT_ORDERS = 200


@dataclass
class _FaultSwitch:
    """Mutable fault controller shared by workers in one simulated run."""

    scheduler: Scheduler
    mode: RunMode
    own_faults_on: bool = False
    other_crashes_left: int = 0
    editor_done: Callable[[], bool] = lambda: False

    def pick(self, _worker: FakeWorker, payload: dict[str, Any]) -> str | None:
        sid = payload.get("session_id")
        if self.mode == "other_crash" and sid == _OTHER_SESSION and self.other_crashes_left > 0:
            # Mostly wait until edits end: a later edit starts a new pass and hides a lost namespace.
            # 1 in 32 per call still lands the crash during edits in about one run in five.
            if self.editor_done() or self.scheduler.choose(32, "other_crash_now") == 0:
                self.other_crashes_left -= 1
                return ec.WORKER_CRASHED if self.scheduler.choose(2, "fault_kind") == 0 else ec.EXECUTION_TIMEOUT
        if self.mode == "own_faults" and self.own_faults_on and sid == _MAIN_SESSION:
            if self.scheduler.choose(4, "own_fault_now") == 0:
                return ec.WORKER_CRASHED if self.scheduler.choose(2, "fault_kind") == 0 else ec.EXECUTION_TIMEOUT
        return None


def _run_pass_order_scenario(
    choose: Callable[[int, str], int],
    run: OrderRun,
    *,
    mode: RunMode | None = None,
    workers: int | None = None,
    separate_poller: bool | None = None,
    mirror_idle_sec: float | None = None,
) -> list[tuple[float, str, str]]:
    """Run one complete simulated sheet session and check all invariants."""
    with Scheduler(choose, max_steps=10_000, max_virtual_sec=60.0) as sched:
        run.scheduler = sched
        picked_mode: RunMode = mode if mode is not None else ("healthy", "other_wb", "other_crash", "external_reset", "own_faults")[sched.choose(5, "mode")]
        picked_workers = workers if workers is not None else (1 + sched.choose(2, "workers"))
        use_poller = separate_poller if separate_poller is not None else (sched.choose(2, "separate_poller") == 1)

        fault_switch = _FaultSwitch(
            scheduler=sched,
            mode=picked_mode,
            own_faults_on=(picked_mode == "own_faults"),
            other_crashes_left=(1 if picked_mode == "other_crash" else 0),
        )
        run.record(f"config: mode={picked_mode} workers={picked_workers} separate_poller={use_poller}")

        with simulated_service(sched, lambda wid: FakeWorker(sched, wid, fault_picker=fault_switch.pick)) as created_workers:
            settings_kwargs: dict[str, Any] = {"workers": picked_workers, "results_poll_sec": 0.05, "idle_worker_ttl_sec": 0}
            if mirror_idle_sec is not None:
                settings_kwargs["mirror_idle_sec"] = mirror_idle_sec
            settings_obj = ComputeSettings(**settings_kwargs)
            pool = FormulaProcessPool(settings=settings_obj)
            manager = GeometricSessionManager(lambda: pool, settings_obj)
            client_lock = sched.threading_facade().Lock()
            transport = DirectSheetTransport(manager, _MAIN_SESSION)
            client = SheetClient(
                sched.choose,
                lambda: sched.now,
                transport,
                client_lock,
                record=run.record,
                faults_active=(picked_mode == "own_faults"),
                quiet_limit_sec=_QUIET_LIMIT_SEC,
                fault_quiet_limit_sec=_FAULT_QUIET_LIMIT_SEC,
            )
            fault_switch.editor_done = lambda: client.editor_done

            def poller_loop() -> None:
                while True:
                    drop = (not client.editor_done) and (sched.choose(8, "poller_lost_reply") == 0)
                    if client.poll_once(drop_reply=drop):
                        return

            def other_workbook_worker() -> None:
                idx = 0
                while True:
                    delay_ms = 10 + sched.choose(51, "other_delay_ms")
                    sched.sleep(delay_ms / 1000.0)
                    res = pool.execute(f"other_{idx} = {idx}", session_id=_OTHER_SESSION, deadline=Deadline(5.0))
                    run.record(f"t={sched.now:.3f} other_wb.execute({idx}) -> {res.get('status')} code={res.get('code')}")
                    idx += 1
                    with client.lock:
                        done = client.editor_done
                    if done and (picked_mode != "other_crash" or fault_switch.other_crashes_left == 0 or idx >= 20):
                        return

            def external_reset_worker() -> None:
                delay_ms = sched.choose(401, "reset_delay_ms")
                sched.sleep(delay_ms / 1000.0)
                res = pool.reset_session(_MAIN_SESSION, deadline=Deadline(5.0))
                run.record(f"t={sched.now:.3f} external pool.reset_session -> {res.get('status')} code={res.get('code')}")

            def driver() -> None:
                client.start_initial_snapshot()
                poller_handle = sched.spawn(poller_loop, "client-poller") if use_poller else None
                helper_handle = None
                if picked_mode in ("other_wb", "other_crash"):
                    helper_handle = sched.spawn(other_workbook_worker, "other-workbook")
                elif picked_mode == "external_reset":
                    helper_handle = sched.spawn(external_reset_worker, "external-reset")

                n_steps = 6 + sched.choose(7, "n_steps")
                for _idx in range(n_steps):
                    delay = _STEP_DELAYS_SEC[sched.choose(len(_STEP_DELAYS_SEC), "step_delay")]
                    if delay > 0.0:
                        sched.sleep(delay)
                    client.do_edit_step(allow_poll=not use_poller)

                with client.lock:
                    client.editor_done = True
                    client.last_edit_time = sched.now

                if poller_handle is not None:
                    poller_handle.join()
                else:
                    while not client.poll_once(drop_reply=False):
                        pass

                if helper_handle is not None:
                    helper_handle.join()

                if picked_mode == "own_faults":
                    # Check 2 while faults were on, then disable faults, send run: true, and verify check 1 & 4.
                    client.check_every_cell_answered()
                    fault_switch.own_faults_on = False
                    client.send_recovery_run()
                    if use_poller:
                        recovery_poller = sched.spawn(poller_loop, "client-poller-recovery")
                        recovery_poller.join()
                    else:
                        while not client.poll_once(drop_reply=False):
                            pass
                    client.check_matches_plain_run()
                else:
                    client.check_matches_plain_run()

                manager.shutdown(wait=True, timeout=5.0)
                pool.shutdown()

            sched.spawn(driver, "client-driver")
            sched.run()

            # Check 3: nothing left over after manager and pool shutdown.
            assert not pool._leased, f"Leased workers left after shutdown: {pool._leased!r}"
            assert not pool._session_locks, f"Session gates left after shutdown: {pool._session_locks!r}"
            assert not pool._recycling, f"Recycling marks left after shutdown: {pool._recycling!r}"
            assert not pool._sessions, f"Pool sessions left after shutdown: {pool._sessions!r}"
            assert not manager._sessions, f"Manager sessions left after shutdown: {manager._sessions!r}"
            assert not manager._draining, f"Draining sessions left after shutdown: {manager._draining!r}"
            assert all(not w.is_alive() for w in created_workers), "Workers still alive after shutdown"

        return list(sched.trace)


def test_pass_orders_healthy() -> None:
    run_orders(lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="healthy"), _DEFAULT_ORDERS)


def test_pass_orders_other_workbook() -> None:
    run_orders(lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="other_wb"), _DEFAULT_ORDERS)


def test_pass_orders_other_workbook_crash() -> None:
    # One worker: on two, the pool gives the other workbook its own worker (_pick_new_shared_worker),
    # so its crash never costs the main workbook its namespace and no pass restarts.
    run_orders(lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="other_crash", workers=1), _DEFAULT_ORDERS)


def test_pass_orders_external_reset() -> None:
    run_orders(lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="external_reset"), _DEFAULT_ORDERS)


def test_pass_orders_own_faults() -> None:
    run_orders(lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="own_faults"), _DEFAULT_ORDERS)


def test_pass_orders_idle_eviction() -> None:
    run_orders(
        lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="healthy", separate_poller=False, mirror_idle_sec=0.15),
        30,
    )


def test_same_seed_gives_identical_trace() -> None:
    cases: tuple[tuple[int, RunMode], ...] = ((0, "healthy"), (7, "own_faults"), (42, "other_crash"))
    for seed, mode in cases:
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = _run_pass_order_scenario(random_chooser(seed), r1, mode=mode)
        t2 = _run_pass_order_scenario(random_chooser(seed), r2, mode=mode)
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events


def test_planted_missing_sync_notify_all() -> None:
    with planted(
        GeometricSessionManager,
        "sync",
        "        session.cond.notify_all()",
        "        pass",
    ):
        with pytest.raises(OrderFailure, match="not quiet within"):
            run_orders(
                lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="healthy", separate_poller=True),
                200,
                respect_env=False,
            )


def test_planted_need_reset_to_init_false() -> None:
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "need_reset_to_init = reset_namespace_per_pass and not did_reset",
        "need_reset_to_init = False",
    ):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(
                lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="healthy"),
                50,
                respect_env=False,
            )


def test_planted_missing_running_cell_restart_check() -> None:
    with planted(
        GeometricSessionManager,
        "sync",
        " or pos == session.current.running_cell",
        "",
    ):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(
                lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="healthy"),
                400,
                respect_env=False,
            )


def test_planted_no_restart_on_lost_namespace() -> None:
    with planted(
        GeometricSessionManager,
        "_run_pass",
        'if envelope.get("namespace_created") and pass_obj.ran_cell and not pass_obj.kernel_restarted:',
        "if False:",
    ):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(
                lambda run: _run_pass_order_scenario(random_chooser(run.seed), run, mode="other_crash", workers=1),
                50,
                respect_env=False,
            )


@pytest.mark.timeout(600)
@given(st.data())
@settings(max_examples=vhs_max_examples(30, 2000), deadline=None, database=None)
def test_pass_orders_hypothesis(data: st.DataObject) -> None:
    run = OrderRun(seed=-1)
    try:
        _run_pass_order_scenario(lambda n, kind: data.draw(st.integers(0, n - 1), label=kind), run)
    except Exception:
        note("Requests and replies:\n" + "\n".join(run.events))
        raise
