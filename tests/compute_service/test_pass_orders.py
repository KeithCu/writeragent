# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Concurrency fuzz tests for ``GeometricSessionManager`` on ``FormulaProcessPool``.

Client rules (enforced by :class:`tests.harness.compute_sim.SheetClient` to match Calc):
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

Limit modes:
- ``small_buffer``: the result buffer holds 1 to 4 results, so the client misses
  some, gets ``out_of_order`` and recovers by sending the whole sheet again.
- ``refused``: one step in three is a sync the service must refuse. The client
  ignores it, so leaked cells or a leaked init script fail the checks above.
  A leaked ``run`` or ``reset`` does not change the values and goes unnoticed.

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
from compute_service.formula_mirror import GeometricSessionManager, MirrorTooLargeError
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import CellOp, CellPos, CellsSyncRequest, DeleteCell, MoveCell, SetCell
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    DirectSheetTransport,
    FakeWorker,
    SheetClient,
    assert_clean_shutdown,
    cell_var_name,
    simulated_service,
)
from tests.harness.order_runs import (
    OrderFailure,
    OrderRun,
    planted,
    run_orders,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser
from tests.harness.vhs_budget import vhs_max_examples

RunMode = Literal["healthy", "other_wb", "other_crash", "external_reset", "own_faults", "small_buffer", "refused"]

_MAIN_SESSION = "wb-main"
_OTHER_SESSION = "wb-other"
_STEP_DELAYS_SEC = (0.0, 0.010, 0.030, 0.200)
_DEFAULT_ORDERS = 130
_LIMIT_ORDERS = 100
_REFUSED_MAX_CELLS = 12
_REFUSED_MAX_BYTES = 2000
# SheetClient only uses sheets 0 and 1, so no cell of its own ever sits here.
_SPARE_PLACES: tuple[CellPos, ...] = tuple((2, row, 0) for row in range(_REFUSED_MAX_CELLS + 1))
_REFUSED_KINDS = ("delete_missing", "move_missing", "too_many_bytes", "too_many_cells", "too_many_places", "delete_move_delete_missing")

PASS_MODE_CONFIGS: dict[str, dict[str, Any]] = {
    "healthy": {"mode": "healthy"},
    "other_wb": {"mode": "other_wb"},
    # One worker: on two, the pool gives the other workbook its own worker (_pick_new_shared_worker),
    # so its crash never costs the main workbook its namespace and no pass restarts.
    "other_crash": {"mode": "other_crash", "workers": 1},
    "external_reset": {"mode": "external_reset"},
    "own_faults": {"mode": "own_faults"},
    "idle_eviction": {"mode": "healthy", "separate_poller": False, "mirror_idle_sec": 0.15},
    # scripts/fuzz_orders.py forwards only a fixed set of keys, so these limits follow from "mode".
    "small_buffer": {"mode": "small_buffer"},
    "refused": {"mode": "refused"},
}
PASS_MODES: tuple[dict[str, Any], ...] = tuple(PASS_MODE_CONFIGS.values())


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


def _send_refused(sched: Scheduler, run: OrderRun, manager: GeometricSessionManager, client: SheetClient, step: int) -> None:
    """Send one sync that must be refused, past the client so its own picture of the sheet stays as it is."""
    with client.lock:
        positions = sorted(client.cells)
        kind = _REFUSED_KINDS[sched.choose(len(_REFUSED_KINDS), "refused_kind")]
        missing = _SPARE_PLACES[0]
        target = positions[sched.choose(len(positions), "refused_pos")]
        cell = client.cells[target]

        def change(data: bytes = b'["refused"]') -> SetCell:
            return SetCell(cell=target, code=f"{cell_var_name(cell.code)} = 'refused'", data_json=data, timeout_ms=None, waits_on=cell.deps, seen=client.after)

        partial = True
        cells: tuple[CellPos, ...] | None = None
        ops: tuple[CellOp, ...]
        if kind == "delete_missing":
            ops = (change(), DeleteCell(cell=missing))
        elif kind == "move_missing":
            ops = (change(), MoveCell(src=missing, dst=_SPARE_PLACES[1]))
        elif kind == "delete_move_delete_missing":
            # The first delete and the move onto the freed place are valid, so both are applied to the
            # staged copy before the last op is refused. With a single cell the move is refused instead.
            ops = (DeleteCell(cell=positions[0]), MoveCell(src=positions[-1], dst=positions[0]), DeleteCell(cell=missing))
        elif kind == "too_many_bytes":
            ops = (change(b'"' + b"x" * 2998 + b'"'),)
        elif kind == "too_many_cells":
            partial = False
            cells = (*positions, *_SPARE_PLACES)[: _REFUSED_MAX_CELLS + 1]
            ops = tuple(SetCell(cell=pos, code=f"v_refused{idx} = 1", data_json=None, timeout_ms=None, waits_on=(), seen=0) for idx, pos in enumerate(cells))
        else:
            cells = (*positions, *_SPARE_PLACES)
            ops = (change(),)

        req = CellsSyncRequest(
            req_id=f"refused-{step}",
            partial=partial,
            cells=cells,
            ops=ops,
            init_script=f"REFUSED = {step}",
            run=True,
            reset=sched.choose(2, "refused_reset") == 0,
        )
        try:
            answer = manager.sync(_MAIN_SESSION, req, deadline=Deadline(5.0))["status"]
        except MirrorTooLargeError:
            answer = "MirrorTooLargeError"
        run.record(f"t={sched.now:.3f} refused({kind}, reset={req.reset}) -> {answer}")
        expected = "MirrorTooLargeError" if kind.startswith("too_many") else "out_of_order"
        assert answer == expected, f"Sync {kind} should be refused with {expected}, got {answer}"


def run_pass_order(
    choose: Callable[[int, str], int],
    run: OrderRun,
    *,
    mode: RunMode | None = None,
    workers: int | None = None,
    separate_poller: bool | None = None,
    mirror_idle_sec: float | None = None,
    steps_override: int | None = None,
    line_files: tuple[str, ...] = (),
    line_share: float = 0.0,
    line_seed: int = 0,
) -> list[tuple[float, str, str]]:
    """Run one complete simulated sheet session and check all invariants."""
    with Scheduler(
        choose,
        max_steps=10_000,
        max_virtual_sec=60.0,
        line_files=line_files,
        line_share=line_share,
        line_seed=line_seed,
    ) as sched:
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
        max_results = None
        if picked_mode == "small_buffer":
            max_results = 1 + sched.choose(4, "max_results")
            run.record(f"config: max_results={max_results}")

        with simulated_service(sched, lambda wid: FakeWorker(sched, wid, fault_picker=fault_switch.pick)) as created_workers:
            settings_kwargs: dict[str, Any] = {"workers": picked_workers, "results_poll_sec": 0.05, "idle_worker_ttl_sec": 0}
            if mirror_idle_sec is not None:
                settings_kwargs["mirror_idle_sec"] = mirror_idle_sec
            if picked_mode == "refused":
                settings_kwargs.update(max_mirror_cells=_REFUSED_MAX_CELLS, max_mirror_bytes=_REFUSED_MAX_BYTES)
            settings_obj = ComputeSettings(**settings_kwargs)
            pool = FormulaProcessPool(settings=settings_obj)
            manager = GeometricSessionManager(lambda: pool, settings_obj, max_results=max_results)
            client_lock = sched.threading_facade().Lock()
            transport = DirectSheetTransport(manager, _MAIN_SESSION)
            client = SheetClient(
                sched.choose,
                lambda: sched.now,
                transport,
                client_lock,
                record=run.record,
                faults_active=(picked_mode == "own_faults"),
                # Only the refused syncs may go over the mirror's cell limit.
                max_cells=_REFUSED_MAX_CELLS if picked_mode == "refused" else None,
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

                drawn_steps = 6 + sched.choose(7, "n_steps")
                n_steps = drawn_steps if steps_override is None else steps_override
                for idx in range(n_steps):
                    delay = _STEP_DELAYS_SEC[sched.choose(len(_STEP_DELAYS_SEC), "step_delay")]
                    if delay > 0.0:
                        sched.sleep(delay)
                    if picked_mode == "refused" and sched.choose(3, "refuse_now") == 0:
                        _send_refused(sched, run, manager, client, idx)
                    else:
                        client.do_edit_step(allow_poll=not use_poller)

                client.send_late()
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

            assert_clean_shutdown(pool, manager, created_workers)

        return list(sched.trace)


def test_pass_orders_healthy() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["healthy"]), _DEFAULT_ORDERS)


def test_pass_orders_other_workbook() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["other_wb"]), _DEFAULT_ORDERS)


def test_pass_orders_other_workbook_crash() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["other_crash"]), _DEFAULT_ORDERS)


def test_pass_orders_external_reset() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["external_reset"]), _DEFAULT_ORDERS)


def test_pass_orders_own_faults() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["own_faults"]), _DEFAULT_ORDERS)


def test_pass_orders_idle_eviction() -> None:
    run_orders(
        lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["idle_eviction"]),
        30,
    )


def test_pass_orders_small_buffer() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["small_buffer"]), _LIMIT_ORDERS)


def test_small_buffer_loses_results() -> None:
    """``small_buffer`` must drop results, or it only repeats the ``healthy`` mode."""
    runs: list[OrderRun] = []

    def scenario(run: OrderRun) -> None:
        runs.append(run)
        run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["small_buffer"])

    # Not every order loses a result, so a single seed from WRITERAGENT_COMPUTE_SEED is not enough.
    run_orders(scenario, 30, respect_env=False)
    assert any("full_resend(poll:out_of_order" in event for run in runs for event in run.events)


def test_pass_orders_refused() -> None:
    run_orders(lambda run: run_pass_order(random_chooser(run.seed), run, **PASS_MODE_CONFIGS["refused"]), _LIMIT_ORDERS)


def test_same_seed_gives_identical_trace() -> None:
    cases: tuple[tuple[int, RunMode], ...] = ((0, "healthy"), (7, "own_faults"), (42, "other_crash"))
    for seed, mode in cases:
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_pass_order(random_chooser(seed), r1, mode=mode)
        t2 = run_pass_order(random_chooser(seed), r2, mode=mode)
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
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="healthy", separate_poller=True),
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
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="healthy"),
                50,
                respect_env=False,
            )


def test_planted_missing_order_changed() -> None:
    with planted(
        GeometricSessionManager,
        "sync",
        " or order_changed",
        "",
    ):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="healthy"),
                200,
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
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="healthy"),
                400,
                respect_env=False,
            )


def test_planted_no_restart_on_lost_namespace() -> None:
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "if gen_changed and not pass_obj.kernel_restarted:",
        "if False:",
    ):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="other_crash", workers=1),
                50,
                respect_env=False,
            )


def test_planted_refused_sync_keeps_staged_cells() -> None:
    with planted(
        GeometricSessionManager,
        "sync",
        'if not ok:\n                return _sync_reply(req.req_id, "out_of_order", pass_id=_session_pass_id(session)',
        'if not ok:\n                session.cells = staged\n                return _sync_reply(req.req_id, "out_of_order", pass_id=_session_pass_id(session)',
    ):
        # A leaked move puts another cell's value in place, and a leaked edit shows as a wrong value.
        # A leaked delete can also leave a cell unanswered.
        with pytest.raises(OrderFailure, match="received value made by|value mismatch|not quiet within|missing an answer|ended with status"):
            run_orders(
                lambda run: run_pass_order(random_chooser(run.seed), run, mode="refused"),
                50,
                respect_env=False,
            )


@pytest.mark.timeout(600)
@given(st.data())
@settings(max_examples=vhs_max_examples(30, 2000), deadline=None, database=None)
def test_pass_orders_hypothesis(data: st.DataObject) -> None:
    run = OrderRun(seed=-1)
    try:
        run_pass_order(lambda n, kind: data.draw(st.integers(0, n - 1), label=kind), run)
    except Exception:
        note("Requests and replies:\n" + "\n".join(run.events))
        raise
