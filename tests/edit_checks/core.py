# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared edit-check engine for judging single tool edits or edit sequences across apps."""

from __future__ import annotations

import random
import re
import traceback
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from typing import Any, Generic, Literal, TypeVar
from unittest.mock import patch

from plugin.tests.testing_utils import TestingFactory

SnapT = TypeVar("SnapT")
AllowT = TypeVar("AllowT")

# A Failure says "save" for every format at once; a known failure names the format that fails,
# so that a known .pptx loss cannot hide a new .odp one.
CheckName = Literal[
    "landed",
    "neighbours",
    "save",
    "save.odt",
    "save.docx",
    "save.ods",
    "save.xlsx",
    "save.odp",
    "save.pptx",
    "save.odg",
    "undo",
    "refused",
]
_SAVED_FORMAT_RE = re.compile(r"^\[(\.\w+)\] ")

# Shared text samples (short, normal, multi-line, non-ASCII, and long) drawn from the seed by edit actions.
SAMPLE_TEXTS: tuple[str, ...] = (
    "ok",
    "Quarterly summary note with details",
    "Line one\nLine two\nLine three",
    "Café résumé — 日本語 €120",
    "Long note " + ("alpha beta gamma " * 18).strip(),
)


@dataclass(frozen=True)
class Failure:
    """One failed check reported by :func:`check_edits`."""

    check: CheckName
    action: str
    details: str
    chain: bool = False


@dataclass(frozen=True)
class Call(Generic[SnapT, AllowT]):
    """Concrete tool invocation prepared for the document's current state.

    When *allowed* masks out an entire snapshot record (such as a named range,
    pivot table, comment, or slide transition), *landed* must check that
    record's remaining fields because ``neighbours`` ignores the masked entry.
    *history_steps* marks a ``document_undo`` (negative) or ``document_redo``
    (positive) call, which must give back the state that many edits away.
    *partial* goes with *expect_refused* for a tool that refuses but keeps its
    earlier work: the call is then judged like an edit.
    *ok_refusal_codes* lists codes that a random target may hit: the call is
    then counted as skipped, and the document must still be unchanged.
    """

    args: dict[str, Any]
    allowed: AllowT
    landed: Callable[[SnapT, SnapT], bool]
    expect_refused: bool = False
    expect_code: str = ""
    expect_undo: bool = True
    skip_save_formats: frozenset[str] = frozenset()
    history_steps: int = 0
    partial: bool = False
    ok_refusal_codes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Action(Generic[SnapT, AllowT]):
    """Named edit generator that inspects a snapshot and returns a :class:`Call` or ``None``."""

    name: str
    tool: str
    area: str
    make: Callable[[SnapT, random.Random], Call[SnapT, AllowT] | None]


def _can_always_undo(doc: Any) -> bool:
    return True


def _never_clears_undo(_result: dict[str, Any]) -> bool:
    return False


@dataclass(frozen=True)
class App(Generic[SnapT, AllowT]):
    """Per-application hooks for snapshotting, allowance diffing, and save/reopen checks."""

    doc_type: str
    snapshot: Callable[[Any], SnapT]
    differences: Callable[[SnapT, SnapT, AllowT | None], list[str]]
    save_snapshots: Callable[[Any, Any], dict[str, SnapT]]
    save_differences: Callable[..., list[str]]
    undo_cleared: Callable[[dict[str, Any]], bool] = _never_clears_undo
    undo_allowed: AllowT | None = None
    prepare_view: Callable[[Any, Any, SnapT], SnapT] | None = None
    # False for a document on which LibreOffice's own Undo is broken; the final rollback is then not checked.
    can_undo: Callable[[Any], bool] = _can_always_undo
    # Compare the document after each undone edit with the state before that edit, not only at the end.
    undo_each_step: bool = False
    # Extra live-document check run before each post-edit and post-undo snapshot (Calc stale formula results).
    live_check: Callable[[Any], list[str]] | None = None


@dataclass(frozen=True)
class AppTarget(Generic[SnapT, AllowT]):
    """Per-app registration for :mod:`tests.edit_checks.run`: actions, adapter, known failures, and doc opener."""

    name: str
    app: App[SnapT, AllowT]
    actions: Sequence[Action[SnapT, AllowT]]
    known_failures: Mapping[tuple[str, CheckName], str]
    open_doc: Callable[[Any], AbstractContextManager[tuple[Any, Callable[[], None]]]]
    known_failures_for_version: Callable[[tuple[int, ...]], Mapping[tuple[str, CheckName], str]] | None = None
    setup_before: Mapping[str, Sequence[tuple[str, dict[str, Any]]]] = field(default_factory=dict)

    def known_for_version(self, lo_ver: tuple[int, ...] = ()) -> Mapping[tuple[str, CheckName], str]:
        """Return known failures for *lo_ver* when available, falling back to version-independent entries."""
        if lo_ver and self.known_failures_for_version is not None:
            return self.known_failures_for_version(lo_ver)
        return self.known_failures


@dataclass(frozen=True)
class PlantedFault(Generic[SnapT, AllowT]):
    """One planted post-edit fault paired with its base action and the check(s) that must catch it."""

    name: str
    caught_by: frozenset[CheckName]
    action: Action[SnapT, AllowT]
    apply: Callable[[Any], None]
    on_save_only: bool = False
    restore: Callable[[Any], None] | None = None
    in_undo: bool = False
    expected_paths: tuple[str, ...] = ()


def run_with_fault(
    ctx: Any,
    doc: Any,
    app: App[SnapT, AllowT],
    fault: PlantedFault[SnapT, AllowT],
    *,
    seed: int,
    initial_saved: dict[str, SnapT] | None = None,
) -> list[Failure]:
    """Run ``fault.action`` through :func:`check_edits` with *fault* injected immediately after the edit."""
    real_exec = TestingFactory.execute_tool
    armed = False
    check_save = "save" in fault.caught_by

    if fault.on_save_only:
        orig_save = app.save_snapshots

        def faulty_save_snapshots(save_ctx: Any, save_doc: Any) -> dict[str, SnapT]:
            if not armed:
                return orig_save(save_ctx, save_doc)
            # Corrupt on the main thread strictly across storeToURL; re-entering UNO from a C++
            # OnCopyTo listener deadlocks BinaryURP against the SolarMutex held by storeToURL.
            fault.apply(save_doc)
            try:
                return orig_save(save_ctx, save_doc)
            finally:
                if fault.restore is not None:
                    fault.restore(save_doc)

        active_app = replace(app, save_snapshots=faulty_save_snapshots)

        def arm_after_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal armed
            res = real_exec(target_doc, *args, **kwargs)
            armed = True
            return res

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=arm_after_exec):
            return check_edits(
                ctx, doc, active_app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
            )

    def faulty_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if fault.in_undo:
            # Damage inside the tool's undo step so undo restores it and only neighbours/landed can catch it.
            um = target_doc.getUndoManager()
            um.enterUndoContext("planted fault")
            try:
                res = real_exec(target_doc, *args, **kwargs)
                fault.apply(target_doc)
            finally:
                um.leaveUndoContext()
            return res
        res = real_exec(target_doc, *args, **kwargs)
        fault.apply(target_doc)
        return res

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=faulty_exec):
        return check_edits(
            ctx, doc, app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
        )


def undo_titles(um: Any) -> tuple[str, ...]:
    """Return the undo stack titles from *um*, newest first."""
    return tuple(um.getAllUndoActionTitles() or ())


def apply_setup(
    ctx: Any,
    doc: Any,
    doc_type: str,
    action_name: str,
    setup_calls: Sequence[tuple[str, dict[str, Any]]],
) -> None:
    """Run precondition tool calls for *action_name* and clear the undo stack."""
    for tool_name, tool_args in setup_calls:
        res = TestingFactory.execute_tool(doc, ctx, tool_name, tool_args, doc_type=doc_type)
        assert res.get("status") == "ok", f"setup {tool_name} for {action_name} failed: {res}"
    doc.getUndoManager().clear()


def edit_rng(seed: int, action_name: str, earlier: int = 0) -> random.Random:
    """Return the generator for one edit, where *earlier* counts previous uses of *action_name* in the chain.

    Each edit has its own generator, so removing one edit from a chain leaves the other draws as they are.
    """
    return random.Random(f"{seed}:{action_name}:{earlier}")


def _code_problem(call: Call[Any, Any], result: dict[str, Any]) -> str | None:
    """What is wrong with the error code of a refused *result*, or None."""
    code = result.get("code")
    msg = result.get("message") or result.get("error")
    if not isinstance(code, str) or not code or code == "TOOL_EXECUTION_ERROR":
        return f"unexpected error code {code!r}: {msg}"
    if call.expect_code and code != call.expect_code:
        return f"expected error code {call.expect_code!r}, got {code!r}: {msg}"
    return None


def _landed_failure(action_name: str, call: Call[SnapT, Any], before: SnapT, after: SnapT) -> Failure | None:
    """The failure of the edit's own ``landed`` check, or None when it holds."""
    try:
        did_land = bool(call.landed(before, after))
    except Exception as exc:
        tb = traceback.format_exc().rstrip()
        return Failure("landed", action_name, f"landed predicate raised {type(exc).__name__}: {exc}\n{tb}")
    return None if did_land else Failure("landed", action_name, f"edit did not land for args={call.args!r}")


def _record_live_check(
    app: App[Any, Any],
    doc: Any,
    failures: list[Failure],
    action: str,
    check: CheckName,
    *,
    chain: bool = False,
) -> None:
    """Append *app.live_check* problems, if the app asked for that extra check."""
    if app.live_check is None:
        return
    problems = app.live_check(doc)
    if problems:
        failures.append(Failure(check, action, "\n".join(problems[:20]), chain=chain))


def check_edits(
    ctx: Any,
    doc: Any,
    app: App[SnapT, AllowT],
    actions: Sequence[Action[SnapT, AllowT]],
    seed: int = 0,
    *,
    initial_snapshot: SnapT | None = None,
    initial_saved: dict[str, SnapT] | None = None,
    check_save: bool = True,
    skipped: list[str] | None = None,
    end_snapshot: list[SnapT] | None = None,
) -> list[Failure]:
    """Run *actions* in order on *doc* and return every :class:`Failure` without raising.

    In a multi-edit chain, post-chain ``save`` failures, ``undo stopped early``, and the
    end-only ``undo`` path are attributed to the last non-error edit's action name, whichever
    earlier step caused them. When ``undo_each_step`` is set, a per-step Undo mismatch or
    live-check problem is named after the edit that was undone.
    Pass ``initial_snapshot`` only when it matches *doc*'s current state, because the final
    ``undo`` check compares the undone document against it. When ``skipped`` is passed,
    action names whose ``make()`` returns ``None`` are appended to it. Pass ``check_save=False``
    when a harness opts out of export/reload checks (for example non-save planted faults, or
    actions a suite chooses not to save-check).

    A call expected to be refused takes no saved base: the document must not change, so there is
    nothing to compare a saved copy with. If it succeeds anyway before a base was taken, the chain
    has no save comparison. When ``end_snapshot`` is passed, the snapshot of *doc* as it is left is
    appended after the final Undo. With no successful edit it is the last known snapshot, which can
    be ``initial_snapshot``.
    """
    uses: Counter[str] = Counter()
    failures: list[Failure] = []

    current = app.snapshot(doc) if initial_snapshot is None else initial_snapshot
    history: list[SnapT] = [current]
    saved_base = initial_saved

    um = doc.getUndoManager()
    undo_base = current
    titles_before = undo_titles(um)
    undo_actions: list[str] = []
    undo_broken = False
    # Document states by undo depth, and the states Redo can bring back (the next one last).
    undo_states: list[SnapT] = [current]
    redo_states: list[SnapT] = []
    redo_actions: list[str] = []
    # An edit changed the document without recording a step, so Undo cannot bring the states back.
    untracked_change = False
    last_edit_action = ""
    skip_formats: set[str] = set()
    # Asked of the unedited document: an edit can delete what breaks Undo while Undo stays broken.
    can_undo = app.can_undo(doc)

    for action in actions:
        rng = edit_rng(seed, action.name, uses[action.name])
        uses[action.name] += 1
        before = current
        view = app.prepare_view(ctx, doc, before) if app.prepare_view is not None else before
        try:
            call = action.make(view, rng)
        except Exception as exc:
            tb = traceback.format_exc().rstrip()
            failures.append(Failure("landed", action.name, f"action.make raised {type(exc).__name__}: {exc}\n{tb}"))
            continue
        if call is None:
            if skipped is not None:
                skipped.append(action.name)
            continue

        # A base taken after a successful edit would not match history[0].
        if check_save and saved_base is None and not call.expect_refused and len(history) == 1:
            saved_base = app.save_snapshots(ctx, doc)
            # Saving (e.g. a Writer doc with header watermark/pictures) can push LibreOffice's
            # own undo step ("Sort shapes"); refresh titles_before so it is not blamed on the edit.
            titles_before = undo_titles(um)

        result = TestingFactory.execute_tool(doc, ctx, action.tool, call.args, doc_type=app.doc_type)

        _record_live_check(app, doc, failures, action.name, "neighbours")
        after = app.snapshot(doc)
        titles_after = undo_titles(um)

        partial_refusal = result.get("status") == "error" and call.partial
        if result.get("status") == "error" and not partial_refusal:
            code_problem = _code_problem(call, result)
            problems = [code_problem] if code_problem else []
            diffs = app.differences(before, after, None)
            if diffs:
                problems.extend(diffs[:20])
            if titles_after != titles_before:
                problems.append(f"refused call altered undo stack: {titles_before!r} -> {titles_after!r}")
                undo_broken = True
            if problems:
                failures.append(Failure("refused", action.name, "\n".join(problems)))
            accepted_code = not call.expect_refused and result.get("code") in call.ok_refusal_codes
            if accepted_code:
                if not problems and skipped is not None:
                    skipped.append(action.name)
            elif not call.expect_refused:
                msg = result.get("message") or result.get("error")
                failures.append(
                    Failure("landed", action.name, f"unexpected refusal (code={result.get('code')!r}): {msg}")
                )
            current = after
            titles_before = titles_after
            continue

        if call.history_steps:
            undoing = call.history_steps < 0
            steps = abs(call.history_steps)
            source, target = (undo_states, redo_states) if undoing else (redo_states, undo_states)
            if undo_broken or untracked_change:
                # An earlier edit is to blame for any difference; only check that this one landed.
                # The recorded states no longer match the stack, so the closing Undo check is off too.
                undo_broken = True
            # The first undo state is the document before any edit, which no Undo leaves.
            elif steps > len(source) - (1 if undoing else 0):
                failures.append(Failure("undo", action.name, f"{steps} step(s) asked, fewer were recorded"))
                undo_broken = True
            else:
                for _step in range(steps):
                    target.append(source.pop())
                    if undoing:
                        redo_actions.append(undo_actions.pop())
                    else:
                        undo_actions.append(redo_actions.pop())
                state_diffs = app.differences(undo_states[-1], after, app.undo_allowed)
                if state_diffs:
                    failures.append(Failure("undo", action.name, "\n".join(state_diffs[:20])))
                    undo_broken = True
            if result.get("status") != "ok":
                failures.append(Failure("landed", action.name, f"tool returned status {result.get('status')!r}: {result}"))
            elif landed_failure := _landed_failure(action.name, call, before, after):
                failures.append(landed_failure)
            history.append(after)
            last_edit_action = action.name
            current = after
            titles_before = titles_after
            continue

        if partial_refusal:
            code_problem = _code_problem(call, result)
            if code_problem or not call.expect_refused:
                failures.append(Failure("refused", action.name, code_problem or f"unexpected refusal: {result}"))
        if result.get("status") != "ok" and not partial_refusal:
            failures.append(Failure("landed", action.name, f"tool returned status {result.get('status')!r}: {result}"))
        elif landed_failure := _landed_failure(action.name, call, before, after):
            failures.append(landed_failure)

        neighbour_diffs = app.differences(before, after, call.allowed)
        if neighbour_diffs:
            failures.append(Failure("neighbours", action.name, "\n".join(neighbour_diffs[:20])))

        history.append(after)
        last_edit_action = action.name
        # Skip a format when any executed edit skips it: the unedited copy in that format already contains the edit's result.
        skip_formats |= call.skip_save_formats

        if app.undo_cleared(result):
            undo_base = after
            undo_states, redo_states = [after], []
            undo_actions = []
            redo_actions = []
            undo_broken = False
            untracked_change = False
        elif not call.expect_undo:
            untracked_change = untracked_change or bool(app.differences(before, after, app.undo_allowed))
            if titles_after != titles_before:
                failures.append(
                    Failure(
                        "undo",
                        action.name,
                        f"non-undoable call altered undo stack ({titles_before!r} -> {titles_after!r})",
                    )
                )
                undo_broken = True
        else:
            added_steps = len(titles_after) - len(titles_before)
            if (
                added_steps == 0
                and titles_after == titles_before
                and (before == after or not app.differences(before, after, None))
            ):
                # An edit that leaves equal snapshots (e.g. writing the same Calc values twice) may leave no undo step.
                pass
            elif added_steps != 1 or titles_after[1:] != titles_before:
                if not titles_after:
                    detail = "undo list is empty after edit"
                elif len(titles_after) < len(titles_before) or titles_after[max(added_steps, 0) :] != titles_before:
                    detail = f"undo list was cleared or rewritten ({titles_before!r} -> {titles_after!r})"
                else:
                    detail = f"expected 1 undo step, got {added_steps} ({titles_before!r} -> {titles_after!r})"
                failures.append(Failure("undo", action.name, detail))
                undo_broken = True
            else:
                undo_actions.append(action.name)
                undo_states.append(after)
                redo_states = []
                redo_actions = []

        current = after
        titles_before = titles_after

    if len(history) > 1:
        save_added_steps = 0
        # No base means a call that should have been refused succeeded first, which "landed" reports.
        if check_save and saved_base is not None:
            titles_before_save = undo_titles(um)
            final_saved = app.save_snapshots(ctx, doc)
            titles_after_save = undo_titles(um)
            extra = len(titles_after_save) - len(titles_before_save)
            if extra > 0 and titles_after_save[extra:] == titles_before_save:
                save_added_steps = extra
            save_problems: list[str] = []
            for fmt, init_snap in saved_base.items():
                if fmt in skip_formats:
                    continue
                for diff in app.save_differences(history, init_snap, final_saved[fmt], fmt)[:20]:
                    save_problems.append(f"[{fmt}] {diff}")
            if save_problems:
                failures.append(Failure("save", last_edit_action, "\n".join(save_problems), chain=True))

        if not can_undo:
            if end_snapshot is not None:
                end_snapshot.append(current)
        elif not undo_broken and not untracked_change and undo_actions:
            undo_err: str | None = None
            total_steps = save_added_steps + len(undo_actions)
            undone: SnapT | None = None
            for step_idx in range(total_steps):
                if not um.isUndoPossible():
                    done_edit_steps = max(0, step_idx - save_added_steps)
                    undo_err = f"undo stopped early after {done_edit_steps} of {len(undo_actions)} step(s)"
                    break
                um.undo()
                if app.undo_each_step and step_idx >= save_added_steps:
                    edit_undos = step_idx - save_added_steps
                    remaining = len(undo_actions) - 1 - edit_undos
                    undone_action = undo_actions[remaining]
                    _record_live_check(app, doc, failures, undone_action, "undo")
                    undone = app.snapshot(doc)
                    step_diffs = app.differences(undo_states[remaining], undone, app.undo_allowed)
                    if step_diffs:
                        step_no = remaining + 1
                        failures.append(
                            Failure(
                                "undo",
                                undone_action,
                                f"undoing step {step_no} of {len(undo_actions)}\n" + "\n".join(step_diffs[:20]),
                            )
                        )
                        break
            if undo_err is not None:
                failures.append(Failure("undo", last_edit_action, undo_err, chain=True))
            elif not app.undo_each_step:
                _record_live_check(app, doc, failures, last_edit_action, "undo", chain=True)
                undone = app.snapshot(doc)
                undo_diffs = app.differences(undo_base, undone, app.undo_allowed)
                if undo_diffs:
                    failures.append(Failure("undo", last_edit_action, "\n".join(undo_diffs[:20]), chain=True))
            if end_snapshot is not None and undo_err is None and undone is not None:
                end_snapshot.append(undone)
    elif end_snapshot is not None:
        end_snapshot.append(current)

    return failures


def split_by_format(check: str, details: str) -> dict[str, str]:
    """Return ``{check name for a known failure: its lines}``: one entry per format for a ``save`` failure.

    :func:`check_edits` starts each ``save`` difference with its format, as in ``[.docx] body[0].text: ...``.
    """
    if check != "save":
        return {check: details}
    by_check: dict[str, list[str]] = {}
    name = check
    for line in details.splitlines():
        found = _SAVED_FORMAT_RE.match(line)
        if found is not None:
            name = f"{check}{found.group(1)}"
        by_check.setdefault(name, []).append(line)
    return {key: "\n".join(lines) for key, lines in by_check.items()} or {check: details}


def classify_known_failures(
    ran_actions: Sequence[str],
    failures: Sequence[Failure],
    known: Mapping[tuple[str, CheckName], str],
) -> list[str]:
    """Compare observed *failures* for *ran_actions* against *known*, flagging unexpected passes and failures."""
    problems: list[str] = []
    seen_keys: set[tuple[str, str]] = set()
    for failure in failures:
        for check, details in split_by_format(failure.check, failure.details).items():
            seen_keys.add((failure.action, check))
            if (failure.action, check) not in known:
                problems.append(f"{failure.action} [{check}]: {details}")

    ran_set = set(ran_actions)
    for key, why in known.items():
        action_name, check_name = key
        if action_name in ran_set and key not in seen_keys:
            problems.append(f"{action_name} [{check_name}]: XPASS (remove known failure: {why})")
    return problems
