# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""CI native UNO test: run CI Writer edit actions once on basic_document under all checks."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Failure, check_edits, classify_known_failures
from tests.edit_checks.writer import WRITER_APP, basic_document, prepare_writer_document
from tests.edit_checks.writer_catalog import (
    CI_ACTIONS,
    CI_FRESH_DOC,
    CI_SAVE_SKIP,
    FIXTURE_KEYS,
    KNOWN_FAILURES,
    PART_CI_ACTIONS,
)

_SEED = 7


def _run_ci_action(
    ctx: Any,
    doc: Any,
    action: Any,
    *,
    initial_snapshot: Any,
    initial_saved: Any,
    check_save: bool,
) -> tuple[list[Failure], list[str]]:
    skipped: list[str] = []
    failures = check_edits(
        ctx,
        doc,
        WRITER_APP,
        [action],
        seed=_SEED,
        skipped=skipped,
        initial_snapshot=initial_snapshot,
        initial_saved=initial_saved,
        check_save=check_save,
    )
    return failures, skipped


def _classify_ci_run(ran_names: list[str], skipped_actions: list[str], all_failures: list[Failure]) -> None:
    assert not skipped_actions, f"actions returned None on basic_document: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
    assert not problems, "writer action edit-check failures:\n" + "\n\n".join(problems)


# Shared CI actions use one document, rebuilt between actions, with one open snapshot and
# one saved baseline. About half of the first-job actions keep the save check.
@native_test(timeout=300)
def test_writer_actions_on_basic_document_uno(ctx: Any) -> None:
    """Every shared CI Writer action runs once on its fixture and passes all checks (modulo KNOWN_FAILURES)."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    shared = [action for action in CI_ACTIONS if action.name not in CI_FRESH_DOC]

    # writer_snapshot reads every built-in style (building Preformatted Text), so stay off the shared Writer pool.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        # writer_snapshot reads every style and materializes it; take that snapshot once and reuse it.
        base_open = WRITER_APP.snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)
        for idx, action in enumerate(shared):
            if idx > 0:
                basic_document(doc)
            act_failures, step_skipped = _run_ci_action(
                ctx,
                doc,
                action,
                initial_snapshot=base_open,
                initial_saved=base_saved,
                check_save=action.name not in CI_SAVE_SKIP,
            )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    _classify_ci_run(ran_names, skipped_actions, all_failures)


# Style create/clone/update/import each open a fresh document so user styles cannot leak.
@native_test(timeout=300)
def test_writer_fresh_doc_style_actions_uno(ctx: Any) -> None:
    """The four CI_FRESH_DOC style actions each run on a fresh basic_document with the save check off."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    fresh = [action for action in CI_ACTIONS if action.name in CI_FRESH_DOC]
    for action in fresh:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            basic_document(doc)
            act_failures, step_skipped = _run_ci_action(
                ctx,
                doc,
                action,
                initial_snapshot=None,
                initial_saved=None,
                check_save=False,
            )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    _classify_ci_run(ran_names, skipped_actions, all_failures)


# One page, note, section or comment action per tool, without the save check; the other
# actions and every save check are left to the runner.
@native_test(timeout=300)
def test_writer_part_actions_uno(ctx: Any) -> None:
    """One action for each page, note, section and comment tool passes the checks or stands in KNOWN_FAILURES."""
    known = {key: why for key, why in KNOWN_FAILURES.items() if key[1] != "save"}
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as shared:
        basic_document(shared)
        base_open = WRITER_APP.snapshot(shared)
        for action in PART_CI_ACTIONS:
            # Rebuilding a document leaves page style and note settings as the last edit set
            # them, so the edits that change those get a document of their own.
            own_doc = action.tool.startswith("page_") or action.tool == "footnote_update_settings"
            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) if own_doc else nullcontext(shared) as doc:
                prepare_writer_document(doc, action.name)
                act_failures, step_skipped = _run_ci_action(
                    ctx,
                    doc,
                    action,
                    initial_snapshot=None if own_doc or action.name in FIXTURE_KEYS else base_open,
                    initial_saved=None,
                    check_save=False,
                )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    assert not skipped_actions, f"actions returned None on their fixture: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, known)
    assert not problems, "writer action edit-check failures:\n" + "\n\n".join(problems)


@native_test(timeout=60)
def test_basic_document_keeps_heading_bold_and_emphasis_italic_uno(ctx: Any) -> None:
    """basic_document leaves Heading 1 bold and Emphasis italic, matching a fresh Writer document."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        heading = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
        emphasis = doc.getStyleFamilies().getByName("CharacterStyles").getByName("Emphasis")
        assert heading.getPropertyValue("CharWeight") >= 150.0
        assert emphasis.getPropertyValue("CharPosture").value == "ITALIC"
