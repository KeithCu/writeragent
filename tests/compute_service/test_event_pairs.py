# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Event-pair step-sweep and weighted-chain fuzz tests for the compute service.

Every pair ``(A, B)`` starts from a quiet 3-cell dependency chain on one worker
(``worker_max_tasks=4``, ``idle_worker_ttl_sec=6.0``, ``mirror_idle_sec=0.5``,
``results_poll_sec=0.05``), starts ``A`` on the client thread, and lands ``B``
on its own thread (placed first in the scheduler list) after ``k`` scheduler
steps.

Environment controls:
- ``WRITERAGENT_COMPUTE_PAIR=A,B,k`` (or ``A,B,k,seed``): replay one exact run.
- ``WRITERAGENT_COMPUTE_PAIRS=all``: sweep every non-excluded pair across all
  steps of ``A`` and emit a full report naming every pair.
"""

from __future__ import annotations

from collections.abc import Callable
import dataclasses
import hashlib
import inspect
import os
import typing
from typing import Any

import pytest

from compute_service.config import ComputeSettings
from compute_service.formula_mirror import GeometricSessionManager
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import CellOp, CellsSyncRequest
from tests.compute_service.test_pool_orders import LINE_FILES
from tests.harness.compute_events import (
    COMMON_EVENT_NAMES,
    EVENTS,
    EVENTS_BY_NAME,
    EXCLUDED,
    MAIN_SESSION,
    NON_EVENT_MANAGER_METHODS,
    NON_EVENT_POOL_METHODS,
    NON_EVENT_SYNC_FIELDS,
    EventEnv,
    EventSpec,
    exclusion_reason,
)
from tests.harness.compute_sim import (
    DirectSheetTransport,
    FakeWorker,
    SheetClient,
    assert_clean_shutdown,
    simulated_service,
)
from tests.harness.order_runs import (
    OrderRun,
    format_order_diagnostics,
    planted,
    run_orders,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser

COMPUTE_PAIR_ENV = "WRITERAGENT_COMPUTE_PAIR"
COMPUTE_PAIRS_ENV = "WRITERAGENT_COMPUTE_PAIRS"
_PAST_END_STEP = 10**6
_CHAIN_PAUSE_MAX_MS = 200
_FULL_CI_PAIRS: tuple[tuple[str, str], ...] = (
    ("run", "reset_session"),
    ("run", "other_crash"),
)
_PAIR_SETTINGS = ComputeSettings(
    workers=1,
    worker_max_tasks=4,
    # Keep above cell_wait_sec (5.0) like the real defaults (3600 vs 5) so a waiting pass
    # never loses its worker silently without an event.
    idle_worker_ttl_sec=6.0,
    mirror_idle_sec=0.5,
    results_poll_sec=0.05,
)

_CHAIN_EVENTS: tuple[EventSpec, ...] = tuple(ev for ev in EVENTS if ev.weight > 0)
_CHAIN_TOTAL_WEIGHT: int = sum(ev.weight for ev in _CHAIN_EVENTS)


class PairFailure(AssertionError):
    """Failure raised by :func:`run_event_pair` with pair, step, log, trace, and replay info."""

    def __init__(self, message: str, *, order_run: OrderRun | None = None) -> None:
        super().__init__(message)
        self.order_run = order_run


@dataclasses.dataclass(frozen=True)
class PairStepOutcome:
    """Result of running ``(event_a, event_b)`` at one landing step *k*."""

    a_steps: int
    b_after_a: bool


@dataclasses.dataclass(frozen=True)
class PairReportRow:
    """One row of the full pair-sweep report."""

    event_a: str
    event_b: str
    steps_tried: int = 0
    failed_step: int | None = None
    excluded_reason: str | None = None


def _pair_replay_cmd(event_a: str, event_b: str, step: int, seed: int | None) -> str:
    spec = f"{event_a},{event_b},{step}" if seed is None else f"{event_a},{event_b},{step},{seed}"
    return f"{COMPUTE_PAIR_ENV}={spec} .venv/bin/python -m pytest tests/compute_service/test_event_pairs.py::test_event_pairs"


def _format_pair_failure(
    event_a: str,
    event_b: str,
    step: int,
    seed: int | None,
    run: OrderRun,
    exc: Exception,
) -> str:
    seed_note = "deterministic (choose=0)" if seed is None else f"seed={seed}"
    return (
        f"Event pair ({event_a}, {event_b}) failed at step={step} ({seed_note})\n"
        f"Failed check: {type(exc).__name__}: {exc}\n"
        f"{format_order_diagnostics(run)}\n"
        f"Replay: {_pair_replay_cmd(event_a, event_b, step, seed)}"
    )


def _check_and_recover(env: EventEnv) -> None:
    """Verify Check 2, run a clean recovery pass if a main timeout fired, then verify Check 1."""
    client = env.client
    if env.main_timeout_fired and any(val[0] == "timeout" for val in client.values.values()):
        client.check_every_cell_answered(allowed_statuses=frozenset({"ok", "timeout"}))
        env.main_faults.clear()
        client.send_recovery_run()
        client.wait_until_quiet()
    client.check_matches_plain_run()


def _make_run_objects(
    sched: Scheduler,
    run: OrderRun,
    env_box: list[EventEnv],
) -> EventEnv:
    pool = FormulaProcessPool(settings=_PAIR_SETTINGS)
    manager = GeometricSessionManager(lambda: pool, _PAIR_SETTINGS)
    client_lock = sched.threading_facade().Lock()
    transport = DirectSheetTransport(manager, MAIN_SESSION)
    client = SheetClient(
        sched.choose,
        lambda: sched.now,
        transport,
        client_lock,
        record=run.record,
        poll_lock=sched.threading_facade().Lock(),
    )
    env = EventEnv(
        sched=sched,
        pool=pool,
        manager=manager,
        client=client,
        run=run,
        settings=_PAIR_SETTINGS,
    )
    env_box.append(env)
    return env


def _worker_factory(sched: Scheduler, env_box: list[EventEnv]) -> Any:
    def _pick(worker: FakeWorker, payload: dict[str, Any]) -> str | None:
        return env_box[0].fault_picker(worker, payload)

    return lambda wid: FakeWorker(sched, wid, fault_picker=_pick)


def run_event_pair(
    event_a: str,
    event_b: str,
    step: int,
    *,
    seed: int | None = None,
) -> PairStepOutcome:
    """Run event *event_a* with *event_b* landing after *step* scheduler steps of *event_a*."""
    spec_a = EVENTS_BY_NAME[event_a]
    spec_b = EVENTS_BY_NAME[event_b]
    choose = (lambda _n, _kind: 0) if seed is None else random_chooser(seed)
    run = OrderRun(seed=-1 if seed is None else seed)

    a_started = False
    a_done = False
    a_start_step = 0
    a_steps = 0
    b_after_a = False
    env_box: list[EventEnv] = []
    b_handle_box: list[Any] = []

    try:
        with Scheduler(choose, max_steps=15_000, max_virtual_sec=60.0) as sched:
            run.scheduler = sched
            with simulated_service(
                sched,
                _worker_factory(sched, env_box),
                allow_wait_timeout=lambda: bool(env_box) and env_box[0].client_paused,
            ) as created_workers:
                def event_b_thread() -> None:
                    nonlocal b_after_a
                    sched.block(
                        lambda: a_started and (len(sched.trace) - a_start_step >= step or a_done),
                        None,
                        f"wait-step({step})",
                    )
                    b_after_a = a_done and (len(sched.trace) - a_start_step < step)
                    env = env_box[0]
                    step_label = f"step={step} (after A)" if b_after_a else f"step={step}"
                    run.record(f"t={sched.now:.3f} B:{event_b} at {step_label}")
                    spec_b.action(env)

                def driver() -> None:
                    nonlocal a_started, a_done, a_start_step, a_steps
                    env = _make_run_objects(sched, run, env_box)
                    client = env.client

                    # Step 1: initial 3-cell dependency chain, wait until quiet.
                    client.start_chain_snapshot(3)
                    client.wait_until_quiet()

                    def wait_quiet() -> None:
                        with client.lock:
                            client.editor_done = True
                            client.last_edit_time = max(client.last_edit_time, sched.now)
                        while True:
                            client.send_late()
                            if client.poll_once(drop_reply=False):
                                return

                    # Step 2: start A on client thread, then poll until quiet.
                    a_start_step = len(sched.trace)
                    a_started = True
                    sched.block(None, None, "a-start")
                    run.record(f"t={sched.now:.3f} A:{event_a}")
                    spec_a.action(env)
                    if not client.shutdown_started:
                        wait_quiet()
                    a_steps = len(sched.trace) - a_start_step
                    a_done = True

                    # Step 3/4: wait for B to finish, then wait until quiet again and check.
                    b_handle_box[0].join()
                    if not client.shutdown_started:
                        wait_quiet()
                        _check_and_recover(env)
                        env.manager.shutdown(wait=True, timeout=5.0)
                        env.pool.shutdown()

                # Put B first in the scheduler's thread list so choose=0 runs B immediately at step k.
                b_handle_box.append(sched.spawn(event_b_thread, f"event-b:{event_b}"))
                sched.spawn(driver, f"client-a:{event_a}")
                sched.run()

                assert_clean_shutdown(env_box[0].pool, env_box[0].manager, created_workers)
    except Exception as exc:
        raise PairFailure(_format_pair_failure(event_a, event_b, step, seed, run, exc), order_run=run) from exc

    return PairStepOutcome(a_steps=a_steps, b_after_a=b_after_a)


def sweep_event_pair(
    event_a: str,
    event_b: str,
    *,
    stop_on_failure: bool = True,
    stop_check: Callable[[], bool] | None = None,
    on_failure: Callable[[int, PairFailure], None] | None = None,
) -> PairReportRow:
    """Sweep ``k = 0, 1, ...`` until *event_a* is over."""
    reason = exclusion_reason(event_a, event_b)
    if reason is not None:
        return PairReportRow(event_a=event_a, event_b=event_b, excluded_reason=reason)

    step = 0
    steps_tried = 0
    first_failed_step: int | None = None
    max_steps: int | None = None
    while True:
        if stop_check is not None and stop_check():
            return PairReportRow(event_a=event_a, event_b=event_b, steps_tried=steps_tried, failed_step=first_failed_step)
        if max_steps is not None and step > max_steps:
            return PairReportRow(event_a=event_a, event_b=event_b, steps_tried=steps_tried, failed_step=first_failed_step)
        steps_tried += 1
        try:
            outcome = run_event_pair(event_a, event_b, step)
        except PairFailure as exc:
            if on_failure is not None:
                on_failure(step, exc)
            if first_failed_step is None:
                first_failed_step = step
            if stop_on_failure:
                raise
            if max_steps is None:
                try:
                    max_steps = run_event_pair(event_a, "poll", _PAST_END_STEP).a_steps
                except PairFailure:
                    # Event A itself is broken, so further steps cannot establish a bound.
                    return PairReportRow(event_a=event_a, event_b=event_b, steps_tried=steps_tried, failed_step=first_failed_step)
            step += 1
            continue
        step += 1
        if outcome.b_after_a:
            return PairReportRow(event_a=event_a, event_b=event_b, steps_tried=steps_tried, failed_step=first_failed_step)


def format_pair_report(rows: list[PairReportRow]) -> str:
    """Format a table listing every ordered pair in ``EVENTS x EVENTS``."""
    by_pair = {(r.event_a, r.event_b): r for r in rows}
    expected = {(a.name, b.name) for a in EVENTS for b in EVENTS}
    missing = sorted(expected - set(by_pair))
    if missing:
        raise AssertionError(f"Pair report is missing {len(missing)} pair(s): {missing[:5]}")

    lines = [f"{'Event A':<20} {'Event B':<20} Status"]
    lines.append("-" * 72)
    for a in EVENTS:
        for b in EVENTS:
            row = by_pair[(a.name, b.name)]
            if row.excluded_reason is not None:
                status = f"excluded: {row.excluded_reason}"
            elif row.failed_step is not None:
                status = f"failed at step {row.failed_step} ({row.steps_tried} tried)"
            else:
                status = f"ok ({row.steps_tried} steps)"
            lines.append(f"{a.name:<20} {b.name:<20} {status}")
    return "\n".join(lines)


def _deterministic_step_for_pair(event_a: str, event_b: str, a_steps: int) -> int:
    digest = hashlib.blake2b(f"{event_a},{event_b}".encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") % (a_steps + 1)


def _parse_pair_env(raw: str) -> tuple[str, str, int, int | None]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) not in (3, 4):
        raise ValueError(f"{COMPUTE_PAIR_ENV} must be 'A,B,k' or 'A,B,k,seed', got {raw!r}")
    event_a, event_b = parts[0], parts[1]
    if event_a not in EVENTS_BY_NAME:
        raise ValueError(f"Unknown event A in {COMPUTE_PAIR_ENV}: {event_a!r}")
    if event_b not in EVENTS_BY_NAME:
        raise ValueError(f"Unknown event B in {COMPUTE_PAIR_ENV}: {event_b!r}")
    step = int(parts[2])
    seed = int(parts[3]) if len(parts) == 4 else None
    return event_a, event_b, step, seed


def _pick_chain_event(sched: Scheduler) -> EventSpec:
    roll = sched.choose(_CHAIN_TOTAL_WEIGHT, "chain_event")
    acc = 0
    for ev in _CHAIN_EVENTS:
        acc += ev.weight
        if roll < acc:
            return ev
    return _CHAIN_EVENTS[-1]


def run_event_chain(
    run: OrderRun,
    length: int,
    *,
    line_files: tuple[str, ...] = (),
    line_share: float = 0.0,
    line_seed: int = 0,
) -> None:
    """Run a weighted random chain of *length* events with 0–200 ms pauses."""
    env_box: list[EventEnv] = []
    with Scheduler(
        random_chooser(run.seed),
        max_steps=40_000,
        max_virtual_sec=120.0,
        line_files=line_files,
        line_share=line_share,
        line_seed=line_seed,
    ) as sched:
        run.scheduler = sched
        with simulated_service(
            sched,
            _worker_factory(sched, env_box),
            allow_wait_timeout=lambda: bool(env_box) and env_box[0].client_paused,
        ) as created_workers:
            def driver() -> None:
                env = _make_run_objects(sched, run, env_box)
                client = env.client

                client.start_chain_snapshot(3)
                client.wait_until_quiet()

                active_since_quiet: set[str] = set()
                for idx in range(length):
                    ev = _pick_chain_event(sched)
                    # A pass restarts at most once, so repeating a session-emptying event also needs a quiet sheet.
                    if (ev.empties_session and ev.name in active_since_quiet) or any(
                        exclusion_reason(prev, ev.name) is not None for prev in active_since_quiet
                    ):
                        client.send_late()
                        client.wait_until_quiet()
                        active_since_quiet.clear()
                    pause_ms = sched.choose(_CHAIN_PAUSE_MAX_MS + 1, "chain_pause_ms")
                    if pause_ms > 0:
                        sched.sleep(pause_ms / 1000.0)
                    run.record(f"t={sched.now:.3f} chain[{idx}]: {ev.name}")
                    ev.action(env)
                    active_since_quiet.add(ev.name)

                client.send_late()
                client.wait_until_quiet()
                _check_and_recover(env)
                env.manager.shutdown(wait=True, timeout=5.0)
                env.pool.shutdown()

            sched.spawn(driver, "chain-driver")
            sched.run()

            assert_clean_shutdown(env_box[0].pool, env_box[0].manager, created_workers)


def test_event_table_covers_service_surface() -> None:
    # Unique names and valid excluded entries.
    names = [ev.name for ev in EVENTS]
    assert len(names) == len(set(names)), f"Duplicate event names: {names}"
    for a, b in EXCLUDED:
        assert a in EVENTS_BY_NAME, f"Excluded pair names unknown event {a!r}"
        assert b in EVENTS_BY_NAME, f"Excluded pair names unknown event {b!r}"
        assert EXCLUDED[(a, b)].strip(), f"Excluded pair ({a}, {b}) needs a reason"

    # Chain weights: 9 of 10 from the 11 common events.
    common_weight = sum(ev.weight for ev in EVENTS if ev.name in COMMON_EVENT_NAMES)
    total_weight = sum(ev.weight for ev in EVENTS)
    assert common_weight * 10 == total_weight * 9, (
        f"Common events weight {common_weight}/{total_weight} must be 9/10"
    )

    # CellsSyncRequest fields.
    actual_sync_fields = {f.name for f in dataclasses.fields(CellsSyncRequest)}
    covered_sync_fields = {f for ev in EVENTS for f in ev.covers_sync_fields}
    assert actual_sync_fields == covered_sync_fields | NON_EVENT_SYNC_FIELDS, (
        f"CellsSyncRequest field mismatch: missing={sorted(actual_sync_fields - covered_sync_fields - NON_EVENT_SYNC_FIELDS)}, "
        f"extra={sorted((covered_sync_fields | NON_EVENT_SYNC_FIELDS) - actual_sync_fields)}"
    )

    # CellOp classes in compute_service/json_forward.py.
    actual_ops = set(typing.get_args(CellOp))
    covered_ops = {op for ev in EVENTS for op in ev.covers_cell_ops}
    assert actual_ops == covered_ops, (
        f"CellOp mismatch: missing={sorted(c.__name__ for c in actual_ops - covered_ops)}, "
        f"extra={sorted(c.__name__ for c in covered_ops - actual_ops)}"
    )

    # Public methods on FormulaProcessPool.
    actual_pool_methods = {
        name
        for name, _fn in inspect.getmembers(FormulaProcessPool, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    covered_pool_methods = {m for ev in EVENTS for m in ev.covers_pool_methods}
    assert actual_pool_methods == covered_pool_methods | NON_EVENT_POOL_METHODS, (
        f"FormulaProcessPool method mismatch: missing={sorted(actual_pool_methods - covered_pool_methods - NON_EVENT_POOL_METHODS)}, "
        f"extra={sorted((covered_pool_methods | NON_EVENT_POOL_METHODS) - actual_pool_methods)}"
    )

    # Public methods on GeometricSessionManager.
    actual_manager_methods = {
        name
        for name, _fn in inspect.getmembers(GeometricSessionManager, predicate=inspect.isfunction)
        if not name.startswith("_")
    }
    covered_manager_methods = {m for ev in EVENTS for m in ev.covers_manager_methods}
    assert actual_manager_methods == covered_manager_methods | NON_EVENT_MANAGER_METHODS, (
        f"GeometricSessionManager method mismatch: missing={sorted(actual_manager_methods - covered_manager_methods - NON_EVENT_MANAGER_METHODS)}, "
        f"extra={sorted((covered_manager_methods | NON_EVENT_MANAGER_METHODS) - actual_manager_methods)}"
    )


def test_pair_report_lists_every_pair() -> None:
    rows: list[PairReportRow] = []
    for a in EVENTS:
        for b in EVENTS:
            reason = exclusion_reason(a.name, b.name)
            if reason is not None:
                rows.append(PairReportRow(a.name, b.name, excluded_reason=reason))
            elif (a.name, b.name) == ("run", "reset_session"):
                rows.append(PairReportRow(a.name, b.name, steps_tried=18, failed_step=17))
            else:
                rows.append(PairReportRow(a.name, b.name, steps_tried=1))
    report = format_pair_report(rows)
    assert "failed at step 17" in report
    for a in EVENTS:
        for b in EVENTS:
            assert f"{a.name:<20} {b.name:<20}" in report
    with pytest.raises(AssertionError, match="missing 1 pair"):
        format_pair_report(rows[:-1])


def test_event_pairs() -> None:
    pair_env = os.environ.get(COMPUTE_PAIR_ENV, "").strip()
    if pair_env:
        event_a, event_b, step, seed = _parse_pair_env(pair_env)
        run_event_pair(event_a, event_b, step, seed=seed)
        return

    pairs_mode = os.environ.get(COMPUTE_PAIRS_ENV, "").strip().lower()
    if pairs_mode == "all":
        rows = [
            sweep_event_pair(a.name, b.name, stop_on_failure=False)
            for a in EVENTS
            for b in EVENTS
        ]
        report = format_pair_report(rows)
        failed = [r for r in rows if r.failed_step is not None]
        if failed:
            raise AssertionError(f"{len(failed)} pair(s) failed:\n{report}")
        print("\n" + report)
        return

    # CI mode: every non-excluded pair once at a deterministic step, plus two pairs in full.
    step_counts = {ev.name: run_event_pair(ev.name, "poll", _PAST_END_STEP).a_steps for ev in EVENTS}
    full_set = set(_FULL_CI_PAIRS)
    for a in EVENTS:
        for b in EVENTS:
            if exclusion_reason(a.name, b.name) is not None or (a.name, b.name) in full_set:
                continue
            step = _deterministic_step_for_pair(a.name, b.name, step_counts[a.name])
            run_event_pair(a.name, b.name, step)

    for event_a, event_b in _FULL_CI_PAIRS:
        sweep_event_pair(event_a, event_b, stop_on_failure=True)


def test_event_pair_with_random_chooser() -> None:
    cases: tuple[tuple[str, str, int], ...] = (
        ("run", "reset_session", 10),
        ("run", "other_crash", 10),
        ("edit_code", "move", 5),
        ("edit_data", "expire_and_return", 5),
    )
    for event_a, event_b, step in cases:
        for seed in range(5):
            run_event_pair(event_a, event_b, step, seed=seed)


def test_event_chains_10() -> None:
    run_orders(lambda run: run_event_chain(run, 10), 60)


def test_event_chains_20() -> None:
    run_orders(lambda run: run_event_chain(run, 20), 10)


def test_event_chains_50() -> None:
    run_orders(lambda run: run_event_chain(run, 50), 20)


@pytest.mark.parametrize(
    ("seed", "length", "line_trace"),
    [
        (12518301, 10, True),
        (788018372, 10, False),
        (787999557, 20, False),
        (788033705, 4, False),
    ],
)
def test_event_chain_regression_seeds(seed: int, length: int, line_trace: bool) -> None:
    """Nightly compute-fuzz seeds that raised the two false alarms.

    The first three pin the TTL raise; post-expiry full resend is pinned by
    ``test_full_resend_after_expiry_accepts_restarted_seq``.
    """

    def scenario(run: OrderRun) -> None:
        if line_trace:
            run_event_chain(run, length, line_files=LINE_FILES, line_share=0.25, line_seed=seed)
        else:
            run_event_chain(run, length)

    run_orders(scenario, [seed], respect_env=False)


def test_idle_worker_evict_evicts_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """``idle_worker_evict`` must wait past a reaper tick so the worker is actually evicted."""

    def action(env: EventEnv) -> None:
        child = env.pool.workers[0].child
        EVENTS_BY_NAME["idle_worker_evict"].action(env)
        assert env.pool.workers[0].child is not child, "idle_worker_evict left the worker running"

    ev = EventSpec("evict_check", action, weight=0)
    monkeypatch.setitem(globals(), "_pick_chain_event", lambda _sched: ev)
    run_orders(lambda run: run_event_chain(run, 1), 10, respect_env=False)


def test_full_resend_after_expiry_accepts_restarted_seq(monkeypatch: pytest.MonkeyPatch) -> None:
    """Full resend against a real expired session restarts ``seq`` at 1 and is accepted."""

    def action(env: EventEnv) -> None:
        env.sched.sleep(env.settings.mirror_idle_sec + env.settings.results_poll_sec + 0.1)
        env.client.full_resend()

    ev = EventSpec("expire_full_resend", action, weight=0)
    monkeypatch.setitem(globals(), "_pick_chain_event", lambda _sched: ev)
    run_orders(lambda run: run_event_chain(run, 1), 10, respect_env=False)


@pytest.mark.parametrize("name", ["other_crash", "reset_session", "worker_recycle"])
def test_chain_goes_quiet_before_repeated_session_loss(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pass restarts at most once, so a chain must not land two namespace losses in one pass."""

    def scenario(run: OrderRun) -> None:
        picks = iter(("run", name, name))
        monkeypatch.setitem(globals(), "_pick_chain_event", lambda _sched: EVENTS_BY_NAME[next(picks)])
        run_event_chain(run, 3)

    run_orders(scenario, 10, respect_env=False)


@pytest.mark.parametrize("second", ["timeout_kill", "timeout_no_kill"])
def test_timeout_after_late_code_sends_late_code(second: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A timeout waiting on an in-flight pass sends pending late code instead of stalling."""

    def scenario(run: OrderRun) -> None:
        picks = iter(("late_code", second))
        monkeypatch.setitem(globals(), "_pick_chain_event", lambda _sched: EVENTS_BY_NAME[next(picks)])
        run_event_chain(run, 2)

    run_orders(scenario, 10, respect_env=False)


def test_planted_no_restart_on_lost_namespace_pair() -> None:
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "if gen_changed and not pass_obj.kernel_restarted:",
        "if False:",
    ):
        with pytest.raises(PairFailure, match="value mismatch"):
            sweep_event_pair("run", "other_crash", stop_on_failure=True)
