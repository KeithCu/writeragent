# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runner and app registry for :mod:`tests.edit_checks` (including ``--faults``)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Generic

from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import CALC_APP, reset_basic_calc, sample_calc_snapshot
from tests.edit_checks.calc_actions import ALL_CALC_ACTIONS, CALC_KNOWN_FAILURES, CALC_SETUP_BEFORE
from tests.edit_checks.core import Action, AllowT, App, CheckName, Failure, SnapT, apply_setup, check_edits, classify_known_failures
from tests.edit_checks.generic_faults import (
    GENERIC_FAULTS,
    GENERIC_FAULTS_BY_NAME,
    FaultOutcome,
    GenericFault,
    can_attempt_fault,
    run_generic_fault,
    score_fault_status,
)
from tests.edit_checks.writer import (
    REFUSED_CALL,
    WRITER_APP,
    prepare_writer_document,
    sample_writer_snapshot,
    writer_fixture_key,
)
from tests.edit_checks.writer_catalog import ACTIONS as WRITER_ALL_ACTIONS, KNOWN_FAILURES as WRITER_KNOWN_FAILURES

DEFAULT_SEED = 7


@dataclass(frozen=True)
class AppSuite(Generic[SnapT, AllowT]):
    """Registered application adapter, actions, fixture preparer, and sample snapshot."""

    doc_type: str
    app: App[SnapT, AllowT]
    actions: tuple[Action[SnapT, AllowT], ...]
    make_preparer: Callable[[Any, Any], Callable[[], None]]
    sample_snapshot: Callable[[], SnapT]
    known_failures: Mapping[tuple[str, CheckName], str] = field(default_factory=dict)
    setup_before: Mapping[str, Sequence[tuple[str, dict[str, Any]]]] = field(default_factory=dict)


def _make_calc_preparer(ctx: Any, doc: Any) -> Callable[[], None]:
    return lambda: reset_basic_calc(ctx, doc)


def registered_suites() -> tuple[AppSuite[Any, Any], ...]:
    """Return every application suite currently wired into :mod:`tests.edit_checks`."""
    return (
        AppSuite(
            doc_type="writer",
            app=WRITER_APP,
            actions=(*WRITER_ALL_ACTIONS, REFUSED_CALL),
            make_preparer=lambda _ctx, doc: lambda: prepare_writer_document(doc),
            sample_snapshot=sample_writer_snapshot,
            known_failures=WRITER_KNOWN_FAILURES,
        ),
        AppSuite(
            doc_type="calc",
            app=CALC_APP,
            actions=ALL_CALC_ACTIONS,
            make_preparer=_make_calc_preparer,
            sample_snapshot=sample_calc_snapshot,
            known_failures=CALC_KNOWN_FAILURES,
            setup_before=CALC_SETUP_BEFORE,
        ),
    )


def _default_doc_opener(ctx: Any, doc_type: str) -> AbstractContextManager[Any]:
    # Calc sheet/filter undo returns early without a view (ScUndoInsertTab::Undo in
    # sc/source/ui/undo/undotab.cxx and ScUndoQuery::Undo in sc/source/ui/undo/undodat.cxx).
    # writer_snapshot reads every built-in style (including Preformatted Text), which brings a
    # fixed-pitch Liberation Mono face into the document; keep that out of the shared Writer pool.
    return TestingFactory.native_doc(
        ctx,
        doc_type=doc_type,
        hidden=(doc_type != "calc"),
        reuse=False if doc_type == "writer" else None,
    )


def _smoke_doc_opener(ctx: Any, doc_type: str) -> AbstractContextManager[Any]:
    # Writer stays off the shared pool for the same reason as _default_doc_opener.
    # Calc uses the default hidden pool: the smoke actions undo without needing a view.
    return TestingFactory.native_doc(
        ctx,
        doc_type=doc_type,
        reuse=False if doc_type == "writer" else None,
    )


def _prepare_for_action(suite: AppSuite[Any, Any], ctx: Any, doc: Any, action_name: str) -> Callable[[], None]:
    """Return a preparer that builds the fixture *action_name* needs."""
    if suite.app is WRITER_APP:

        def _prepare() -> None:
            prepare_writer_document(doc, action_name)

        return _prepare
    return suite.make_preparer(ctx, doc)


def _needs_doc_rebuild(
    doc: Any,
    app: App[Any, Any],
    base_open: Any,
    failures: Sequence[Failure],
    end_snapshot: Sequence[Any] = (),
) -> bool:
    """True when *doc* no longer matches *base_open* or an undo/refusal check failed.

    *end_snapshot* holds the snapshot of *doc* as it is now, when the caller already has it.
    """
    if any(f.check in ("undo", "refused") for f in failures):
        return True
    now = end_snapshot[0] if end_snapshot else app.snapshot(doc)
    return bool(app.differences(base_open, now, None))


def run_clean_action(
    ctx: Any,
    doc: Any,
    app: App[Any, Any],
    action: Action[Any, Any],
    *,
    seed: int,
    initial_saved: dict[str, Any] | None,
    base_open: Any,
    prepare: Callable[[], None],
    needs_rebuild: bool,
    check_save: bool = True,
    setup_calls: Sequence[tuple[str, dict[str, Any]]] = (),
) -> tuple[list[Failure], bool]:
    """Prepare *doc*, run *action* cleanly through :func:`check_edits`, and report whether *doc* needs rebuilding."""
    if needs_rebuild:
        prepare()
    else:
        doc.getUndoManager().clear()
    if setup_calls:
        apply_setup(ctx, doc, app.doc_type, action.name, setup_calls)
        effective_saved = None
    else:
        effective_saved = initial_saved
    end_snapshot: list[Any] = []
    failures = check_edits(
        ctx,
        doc,
        app,
        [action],
        seed=seed,
        # Setup calls change *doc*, and a rebuild need not restore everything (Calc keeps column
        # widths and row heights). Otherwise *doc* still matches *base_open*.
        initial_snapshot=None if setup_calls or needs_rebuild else base_open,
        initial_saved=effective_saved,
        check_save=check_save,
        end_snapshot=end_snapshot,
    )
    return failures, bool(setup_calls) or _needs_doc_rebuild(doc, app, base_open, failures, end_snapshot)


def run_fault_step(
    ctx: Any,
    doc: Any,
    app: App[Any, Any],
    action: Action[Any, Any],
    fault: GenericFault,
    *,
    seed: int,
    initial_saved: dict[str, Any] | None,
    base_open: Any,
    prepare: Callable[[], None],
    needs_rebuild: bool,
    baseline_failed: frozenset[CheckName] = frozenset(),
    setup_calls: Sequence[tuple[str, dict[str, Any]]] = (),
) -> tuple[FaultOutcome, bool]:
    """Prepare *doc*, run *action* with *fault* injected, and report whether *doc* needs rebuilding afterwards."""
    if needs_rebuild:
        prepare()
    else:
        doc.getUndoManager().clear()
    if setup_calls:
        apply_setup(ctx, doc, app.doc_type, action.name, setup_calls)
        effective_saved = None
    else:
        effective_saved = initial_saved
    end_snapshot: list[Any] = []
    outcome = run_generic_fault(
        ctx,
        doc,
        app,
        action,
        fault,
        seed=seed,
        initial_saved=effective_saved,
        baseline_failed=baseline_failed,
        # Setup calls change *doc*, and a rebuild need not restore everything (Calc keeps column
        # widths and row heights). Otherwise *doc* still matches *base_open*.
        initial_snapshot=None if setup_calls or needs_rebuild else base_open,
        end_snapshot=end_snapshot,
    )
    return outcome, bool(setup_calls) or _needs_doc_rebuild(
        doc, app, base_open, outcome.failures, end_snapshot
    )


def run_fault_matrix(
    ctx: Any,
    suites: Sequence[AppSuite[Any, Any]],
    *,
    faults: Sequence[GenericFault] = GENERIC_FAULTS,
    action_names: set[str] | None = None,
    seed: int = DEFAULT_SEED,
    doc_opener: Callable[[Any, str], AbstractContextManager[Any]] = _default_doc_opener,
) -> list[FaultOutcome]:
    """Run every selected action clean once, then against every fault in *faults*."""
    outcomes: list[FaultOutcome] = []
    need_save = any("save" in f.caught_by for f in faults)
    for suite in suites:
        selected = [a for a in suite.actions if action_names is None or a.name in action_names]
        if not selected:
            continue
        if suite.doc_type == "writer":
            for action in selected:
                setup_calls = suite.setup_before.get(action.name, ())
                # A new document per action keeps Writer style edits from leaking into the next one.
                with doc_opener(ctx, suite.doc_type) as doc:
                    prepare = _prepare_for_action(suite, ctx, doc, action.name)
                    prepare()
                    base_open = suite.app.snapshot(doc)
                    base_saved = suite.app.save_snapshots(ctx, doc) if need_save else None
                    clean_failures, _needs_rebuild = run_clean_action(
                        ctx,
                        doc,
                        suite.app,
                        action,
                        seed=seed,
                        initial_saved=base_saved,
                        base_open=base_open,
                        prepare=prepare,
                        needs_rebuild=False,
                        check_save=need_save,
                        setup_calls=setup_calls,
                    )
                    baseline_failed = frozenset(f.check for f in clean_failures)

                    for fault in faults:
                        with doc_opener(ctx, suite.doc_type) as fault_doc:
                            fault_prepare = _prepare_for_action(suite, ctx, fault_doc, action.name)
                            fault_prepare()
                            # check_edits requires initial_snapshot to match this document, which is
                            # not the clean-run document opened above.
                            fault_base = suite.app.snapshot(fault_doc)
                            outcome, _fault_rebuild = run_fault_step(
                                ctx,
                                fault_doc,
                                suite.app,
                                action,
                                fault,
                                seed=seed,
                                initial_saved=base_saved,
                                base_open=fault_base,
                                prepare=fault_prepare,
                                needs_rebuild=False,
                                baseline_failed=baseline_failed,
                                setup_calls=setup_calls,
                            )
                            outcomes.append(outcome)
            continue

        with doc_opener(ctx, suite.doc_type) as doc:
            prepare = suite.make_preparer(ctx, doc)
            prepare()
            base_open = suite.app.snapshot(doc)
            base_saved = suite.app.save_snapshots(ctx, doc) if need_save else None
            needs_rebuild = False

            for action in selected:
                setup_calls = suite.setup_before.get(action.name, ())
                clean_failures, needs_rebuild = run_clean_action(
                    ctx,
                    doc,
                    suite.app,
                    action,
                    seed=seed,
                    initial_saved=base_saved,
                    base_open=base_open,
                    prepare=prepare,
                    needs_rebuild=needs_rebuild,
                    check_save=need_save,
                    setup_calls=setup_calls,
                )
                baseline_failed = frozenset(f.check for f in clean_failures)

                for fault in faults:
                    outcome, needs_rebuild = run_fault_step(
                        ctx,
                        doc,
                        suite.app,
                        action,
                        fault,
                        seed=seed,
                        initial_saved=base_saved,
                        base_open=base_open,
                        prepare=prepare,
                        needs_rebuild=needs_rebuild,
                        baseline_failed=baseline_failed,
                        setup_calls=setup_calls,
                    )
                    outcomes.append(outcome)
    return outcomes


def run_generic_faults_smoke(
    ctx: Any,
    suites: Sequence[AppSuite[Any, Any]] | None = None,
    *,
    faults: Sequence[GenericFault] = GENERIC_FAULTS,
    seed: int = DEFAULT_SEED,
    doc_opener: Callable[[Any, str], AbstractContextManager[Any]] = _smoke_doc_opener,
) -> list[str]:
    """Run one applicable action per generic fault on each registered app.

    The clean run waits until a fault is applicable, and the unedited save baseline is taken
    only when a save fault needs it. Every fault kind is still required on every app.
    """
    problems: list[str] = []
    for suite in suites if suites is not None else registered_suites():
        with doc_opener(ctx, suite.doc_type) as doc:
            prepare = suite.make_preparer(ctx, doc)
            prepare()
            base_open = suite.app.snapshot(doc)
            base_view = suite.app.prepare_view(ctx, doc, base_open) if suite.app.prepare_view is not None else base_open
            base_saved: dict[str, Any] | None = None
            needs_rebuild = False
            baseline_failed_by_action: dict[str, frozenset[CheckName]] = {}
            baseline_checked_save: set[str] = set()

            for fault in faults:
                fault_needs_save = "save" in fault.caught_by
                ran_applicable = False
                # Prefer an action whose clean baseline is already known, but stop at the first
                # applicable catch: wrong_place's can_attempt walk is expensive on Writer.
                ordered = sorted(
                    suite.actions,
                    key=lambda action: 0 if action.name in baseline_failed_by_action else 1,
                )
                for action in ordered:
                    if not can_attempt_fault(action, base_view, fault, seed):
                        continue
                    if fault_needs_save and base_saved is None:
                        if needs_rebuild:
                            prepare()
                            needs_rebuild = False
                            # The open and save baselines must describe the same document.
                            base_open = suite.app.snapshot(doc)
                        base_saved = suite.app.save_snapshots(ctx, doc)

                    cached = baseline_failed_by_action.get(action.name)
                    outcome, needs_rebuild = run_fault_step(
                        ctx,
                        doc,
                        suite.app,
                        action,
                        fault,
                        seed=seed,
                        initial_saved=base_saved,
                        base_open=base_open,
                        prepare=prepare,
                        needs_rebuild=needs_rebuild,
                        baseline_failed=cached if cached is not None else frozenset(),
                    )
                    if outcome.status == "inapplicable":
                        continue

                    need_clean = cached is None or (
                        fault_needs_save and action.name not in baseline_checked_save
                    )
                    if need_clean:
                        clean_failures, needs_rebuild = run_clean_action(
                            ctx,
                            doc,
                            suite.app,
                            action,
                            seed=seed,
                            initial_saved=base_saved,
                            base_open=base_open,
                            prepare=prepare,
                            needs_rebuild=needs_rebuild,
                            check_save=fault_needs_save,
                        )
                        cached = (cached or frozenset()) | frozenset(f.check for f in clean_failures)
                        baseline_failed_by_action[action.name] = cached
                        if fault_needs_save:
                            baseline_checked_save.add(action.name)
                        status, reason = score_fault_status(outcome.got, fault, cached)
                    else:
                        status, reason = outcome.status, outcome.reason
                    if status == "inapplicable":
                        continue
                    ran_applicable = True
                    if status != "caught":
                        problems.append(f"{suite.doc_type} / {action.name} / {fault.name}: {reason}")
                    break
                if not ran_applicable:
                    problems.append(f"{suite.doc_type} / {fault.name}: no applicable action found")
    return problems


def run_clean_checks(
    ctx: Any,
    suites: Sequence[AppSuite[Any, Any]],
    *,
    action_names: set[str] | None = None,
    seed: int = DEFAULT_SEED,
    doc_opener: Callable[[Any, str], AbstractContextManager[Any]] = _default_doc_opener,
) -> dict[str, list[str]]:
    """Run every selected action cleanly and return unexpected failure/XPASS messages per app."""
    problems_by_app: dict[str, list[str]] = {}
    for suite in suites:
        selected = [a for a in suite.actions if action_names is None or a.name in action_names]
        if not selected:
            continue
        all_failures: list[Failure] = []
        ran_names: list[str] = []
        if suite.doc_type == "writer":
            # Style edits leak across Writer documents, so each action still gets a fresh one.
            # Save one unedited baseline per fixture, matching run.py.
            saved_by_fixture: dict[str, dict[str, Any]] = {}
            for action in selected:
                ran_names.append(action.name)
                with doc_opener(ctx, suite.doc_type) as doc:
                    prepare = _prepare_for_action(suite, ctx, doc, action.name)
                    prepare()
                    base_open = suite.app.snapshot(doc)
                    key = writer_fixture_key(action.name)
                    if key not in saved_by_fixture:
                        saved_by_fixture[key] = suite.app.save_snapshots(ctx, doc)
                    act_failures, _needs_rebuild = run_clean_action(
                        ctx,
                        doc,
                        suite.app,
                        action,
                        seed=seed,
                        initial_saved=saved_by_fixture[key],
                        base_open=base_open,
                        prepare=prepare,
                        needs_rebuild=False,
                        setup_calls=suite.setup_before.get(action.name, ()),
                    )
                    all_failures.extend(act_failures)
            problems_by_app[suite.doc_type] = classify_known_failures(ran_names, all_failures, suite.known_failures)
            continue

        with doc_opener(ctx, suite.doc_type) as doc:
            prepare = suite.make_preparer(ctx, doc)
            prepare()
            base_open = suite.app.snapshot(doc)
            base_saved = suite.app.save_snapshots(ctx, doc)
            needs_rebuild = False
            for action in selected:
                ran_names.append(action.name)
                act_failures, needs_rebuild = run_clean_action(
                    ctx,
                    doc,
                    suite.app,
                    action,
                    seed=seed,
                    initial_saved=base_saved,
                    base_open=base_open,
                    prepare=prepare,
                    needs_rebuild=needs_rebuild,
                    setup_calls=suite.setup_before.get(action.name, ()),
                )
                all_failures.extend(act_failures)
            problems_by_app[suite.doc_type] = classify_known_failures(ran_names, all_failures, suite.known_failures)
    return problems_by_app


def _share_str(caught: int, applicable: int) -> str:
    if applicable == 0:
        return "n/a"
    return f"{(100.0 * caught / applicable):.1f}%"


def format_fault_report(outcomes: Sequence[FaultOutcome]) -> str:
    """Format share caught per app and per fault, inapplicable reasons, and one line per miss."""
    if not outcomes:
        return "No fault outcomes recorded."

    apps_order: list[str] = []
    for outcome in outcomes:
        if outcome.app not in apps_order:
            apps_order.append(outcome.app)

    fault_order = [f.name for f in GENERIC_FAULTS if any(o.fault == f.name for o in outcomes)]
    labels = {f.name: f.label for f in GENERIC_FAULTS}

    lines: list[str] = []
    for app_name in apps_order:
        app_outcomes = [o for o in outcomes if o.app == app_name]
        lines.append(f"Fault summary ({app_name}):")
        header = f"{'Fault':<19}  {'Caught':>6}  {'Applicable':>10}  {'Inapplicable':>12}  {'Share':>6}"
        lines.append(header)
        lines.append(f"{'-' * 19}  {'-' * 6}  {'-' * 10}  {'-' * 12}  {'-' * 6}")

        tot_caught = 0
        tot_applicable = 0
        tot_inapplicable = 0
        for fault_name in fault_order:
            rows = [o for o in app_outcomes if o.fault == fault_name]
            caught = sum(1 for o in rows if o.status == "caught")
            inapp = sum(1 for o in rows if o.status == "inapplicable")
            applicable = len(rows) - inapp
            tot_caught += caught
            tot_applicable += applicable
            tot_inapplicable += inapp
            lines.append(
                f"{labels[fault_name]:<19}  {caught:>6}  {applicable:>10}  {inapp:>12}  {_share_str(caught, applicable):>6}"
            )
        lines.append(
            f"{'Total':<19}  {tot_caught:>6}  {tot_applicable:>10}  {tot_inapplicable:>12}  {_share_str(tot_caught, tot_applicable):>6}"
        )
        lines.append("")

    inapplicable = [o for o in outcomes if o.status == "inapplicable"]
    if inapplicable:
        lines.append("Inapplicable:")
        for o in inapplicable:
            lines.append(f"  {o.app} / {o.action} / {o.fault}: {o.reason}")
        lines.append("")

    misses = [o for o in outcomes if o.status == "missed"]
    if misses:
        lines.append("Misses:")
        for o in misses:
            lines.append(f"  MISS {o.app} / {o.action} / {o.fault}: {o.reason}")
    else:
        lines.append("Misses: none")

    return "\n".join(lines)


def _split_csv_flags(values: Sequence[str] | None) -> set[str] | None:
    if not values:
        return None
    out: set[str] = set()
    for item in values:
        for part in item.split(","):
            stripped = part.strip()
            if stripped:
                out.add(stripped)
    return out or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tests.edit_checks.runner",
        description="Run edit-check actions or the planted generic fault matrix inside a UNO session.",
    )
    parser.add_argument(
        "--faults",
        action="store_true",
        help="Run every selected action with every planted generic fault and print the caught-share table.",
    )
    parser.add_argument(
        "--app",
        action="append",
        help="Filter by app doc_type (repeatable or comma-separated, e.g. writer).",
    )
    parser.add_argument(
        "--action",
        action="append",
        help="Filter by action name (repeatable or comma-separated).",
    )
    parser.add_argument(
        "--fault",
        action="append",
        help="Filter by generic fault name (repeatable or comma-separated; implies --faults).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"RNG seed passed to actions (default: {DEFAULT_SEED}).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    ctx: Any,
    suites: Sequence[AppSuite[Any, Any]] | None = None,
    doc_opener: Callable[[Any, str], AbstractContextManager[Any]] = _default_doc_opener,
) -> int:
    """Entry point for running edit checks or ``--faults`` inside a LibreOffice UNO session."""
    args = build_parser().parse_args(argv)
    all_suites = tuple(registered_suites() if suites is None else suites)

    app_filter = _split_csv_flags(args.app)
    if app_filter is not None:
        known_apps = {s.doc_type for s in all_suites}
        unknown_apps = sorted(app_filter - known_apps)
        if unknown_apps:
            print(f"error: unknown --app {unknown_apps!r} (available: {sorted(known_apps)})", file=sys.stderr)
            return 2
        selected_suites = [s for s in all_suites if s.doc_type in app_filter]
    else:
        selected_suites = list(all_suites)

    action_filter = _split_csv_flags(args.action)
    if action_filter is not None:
        available_actions = {a.name for s in selected_suites for a in s.actions}
        unknown_actions = sorted(action_filter - available_actions)
        if unknown_actions:
            print(f"error: unknown --action {unknown_actions!r}", file=sys.stderr)
            return 2

    fault_filter = _split_csv_flags(args.fault)
    if fault_filter is not None:
        unknown_faults = sorted(fault_filter - set(GENERIC_FAULTS_BY_NAME))
        if unknown_faults:
            print(
                f"error: unknown --fault {unknown_faults!r} (available: {sorted(GENERIC_FAULTS_BY_NAME)})",
                file=sys.stderr,
            )
            return 2
        selected_faults = [f for f in GENERIC_FAULTS if f.name in fault_filter]
        run_faults = True
    else:
        selected_faults = list(GENERIC_FAULTS)
        run_faults = bool(args.faults)

    if run_faults:
        outcomes = run_fault_matrix(
            ctx,
            selected_suites,
            faults=selected_faults,
            action_names=action_filter,
            seed=args.seed,
            doc_opener=doc_opener,
        )
        print(format_fault_report(outcomes))
        return 1 if any(o.status == "missed" for o in outcomes) else 0

    problems_by_app = run_clean_checks(
        ctx,
        selected_suites,
        action_names=action_filter,
        seed=args.seed,
        doc_opener=doc_opener,
    )
    any_problem = False
    for app_name, problems in problems_by_app.items():
        if problems:
            any_problem = True
            print(f"{app_name}: {len(problems)} failure(s)")
            for item in problems:
                print(f"  {item}")
        else:
            print(f"{app_name}: ok")
    return 1 if any_problem else 0
