# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared edit-check engine for judging single tool edits or edit sequences across apps."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

from plugin.tests.testing_utils import TestingFactory

SnapT = TypeVar("SnapT")
AllowT = TypeVar("AllowT")

CheckName = Literal["landed", "neighbours", "save", "undo", "refused"]


@dataclass(frozen=True)
class Failure:
    """One failed check reported by :func:`check_edits`."""

    check: CheckName
    action: str
    details: str


@dataclass(frozen=True)
class Call(Generic[SnapT, AllowT]):
    """Concrete tool invocation prepared for the document's current state."""

    args: dict[str, Any]
    allowed: AllowT
    landed: Callable[[SnapT, SnapT], bool]
    expect_refused: bool = False


@dataclass(frozen=True)
class Action(Generic[SnapT, AllowT]):
    """Named edit generator that inspects a snapshot and returns a :class:`Call` or ``None``."""

    name: str
    tool: str
    area: str
    make: Callable[[SnapT, random.Random], Call[SnapT, AllowT] | None]


def _never_clears_undo(_result: dict[str, Any]) -> bool:
    return False


@dataclass(frozen=True)
class App(Generic[SnapT, AllowT]):
    """Per-application hooks for snapshotting, allowance diffing, and save/reopen checks."""

    doc_type: str
    snapshot: Callable[[Any], SnapT]
    differences: Callable[[SnapT, SnapT, AllowT | None], list[str]]
    save_snapshots: Callable[[Any, Any], dict[str, SnapT]]
    save_differences: Callable[[list[SnapT], SnapT, SnapT], list[str]]
    undo_cleared: Callable[[dict[str, Any]], bool] = _never_clears_undo
    prepare_view: Callable[[Any, Any, SnapT], SnapT] | None = None


def undo_titles(um: Any) -> tuple[str, ...]:
    """Return the undo stack titles from *um*, newest first."""
    return tuple(um.getAllUndoActionTitles() or ())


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
) -> list[Failure]:
    """Run *actions* in order on *doc* and return every :class:`Failure` without raising.

    In a multi-edit chain, post-chain ``save`` and final ``undo`` rollback failures are
    attributed to the last non-error edit's action name, whichever earlier step caused them.
    Pass ``initial_snapshot`` only when it matches *doc*'s current state, because the final
    ``undo`` check compares the undone document against it. When ``skipped`` is passed,
    action names whose ``make()`` returns ``None`` are appended to it. Pass ``check_save=False``
    only when a harness (such as planted non-save fault tests) explicitly opts out of
    export/reload checks.
    """
    rng = random.Random(seed)
    failures: list[Failure] = []

    current = app.snapshot(doc) if initial_snapshot is None else initial_snapshot
    history: list[SnapT] = [current]
    saved_base = initial_saved

    um = doc.getUndoManager()
    undo_base = current
    titles_before = undo_titles(um)
    undo_actions: list[str] = []
    undo_broken = False
    last_edit_action = ""

    for action in actions:
        before = current
        view = app.prepare_view(ctx, doc, before) if app.prepare_view is not None else before
        try:
            call = action.make(view, rng)
        except Exception as exc:
            failures.append(Failure("landed", action.name, f"action.make raised {type(exc).__name__}: {exc}"))
            continue
        if call is None:
            if skipped is not None:
                skipped.append(action.name)
            continue

        if check_save and saved_base is None:
            saved_base = app.save_snapshots(ctx, doc)

        result = TestingFactory.execute_tool(doc, ctx, action.tool, call.args, doc_type=app.doc_type)

        after = app.snapshot(doc)
        titles_after = undo_titles(um)

        if result.get("status") == "error":
            problems: list[str] = []
            code = result.get("code")
            msg = result.get("message") or result.get("error")
            if not isinstance(code, str) or not code or code == "TOOL_EXECUTION_ERROR":
                problems.append(f"unexpected error code {code!r}: {msg}")
            diffs = app.differences(before, after, None)
            if diffs:
                problems.extend(diffs[:20])
            if titles_after != titles_before:
                problems.append(f"refused call altered undo stack: {titles_before!r} -> {titles_after!r}")
                undo_broken = True
            if problems:
                failures.append(Failure("refused", action.name, "\n".join(problems)))
            if not call.expect_refused:
                failures.append(
                    Failure("landed", action.name, f"unexpected refusal (code={code!r}): {msg}")
                )
            current = after
            titles_before = titles_after
            continue

        if result.get("status") != "ok":
            failures.append(Failure("landed", action.name, f"tool returned status {result.get('status')!r}: {result}"))
        else:
            try:
                did_land = bool(call.landed(before, after))
            except Exception as exc:
                failures.append(Failure("landed", action.name, f"landed predicate raised {type(exc).__name__}: {exc}"))
            else:
                if not did_land:
                    failures.append(Failure("landed", action.name, f"edit did not land for args={call.args!r}"))

        neighbour_diffs = app.differences(before, after, call.allowed)
        if neighbour_diffs:
            failures.append(Failure("neighbours", action.name, "\n".join(neighbour_diffs[:20])))

        history.append(after)
        last_edit_action = action.name

        if app.undo_cleared(result):
            undo_base = after
            undo_actions = []
            undo_broken = False
        else:
            added_steps = len(titles_after) - len(titles_before)
            if added_steps != 1 or titles_after[1:] != titles_before:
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

        current = after
        titles_before = titles_after

    if len(history) > 1:
        if check_save:
            assert saved_base is not None
            final_saved = app.save_snapshots(ctx, doc)
            save_problems: list[str] = []
            for fmt, init_snap in saved_base.items():
                for diff in app.save_differences(history, init_snap, final_saved[fmt]):
                    save_problems.append(f"[{fmt}] {diff}")
            if save_problems:
                failures.append(Failure("save", last_edit_action, "\n".join(save_problems[:20])))

        if not undo_broken and undo_actions:
            undo_err: str | None = None
            for step_idx in range(len(undo_actions)):
                if not um.isUndoPossible():
                    undo_err = f"undo stopped early after {step_idx} of {len(undo_actions)} step(s)"
                    break
                um.undo()
            if undo_err is not None:
                failures.append(Failure("undo", last_edit_action, undo_err))
            else:
                undone = app.snapshot(doc)
                undo_diffs = app.differences(undo_base, undone, None)
                if undo_diffs:
                    failures.append(Failure("undo", last_edit_action, "\n".join(undo_diffs[:20])))

    return failures


def classify_known_failures(
    ran_actions: Sequence[str],
    failures: Sequence[Failure],
    known: Mapping[tuple[str, CheckName], str],
) -> list[str]:
    """Compare observed *failures* for *ran_actions* against *known*, flagging unexpected passes and failures."""
    problems: list[str] = []
    seen_keys: set[tuple[str, CheckName]] = set()
    for failure in failures:
        key = (failure.action, failure.check)
        seen_keys.add(key)
        if key not in known:
            problems.append(f"{failure.action} [{failure.check}]: {failure.details}")

    ran_set = set(ran_actions)
    for key, why in known.items():
        action_name, check_name = key
        if action_name in ran_set and key not in seen_keys:
            problems.append(f"{action_name} [{check_name}]: XPASS (remove known failure: {why})")
    return problems
