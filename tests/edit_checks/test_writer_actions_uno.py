# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""CI native UNO test: run CI Writer edit actions once on basic_document under all checks."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Failure, check_edits, classify_known_failures
from tests.edit_checks.writer import WRITER_APP, basic_document
from tests.edit_checks.writer_catalog import CI_ACTIONS, CI_FRESH_DOC, CI_SAVE_SKIP, KNOWN_FAILURES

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


# First-job actions share one document, keep the save check, and rebuild between actions.
# Merge and split share that document with the save check off. Style create/clone/update/import
# each open a fresh document so user styles cannot leak, also with the save check off.
# The suite timeout is 480s so every CI action still finishes when the machine is busy.
@native_test(timeout=480)
def test_writer_actions_on_basic_document_uno(ctx: Any) -> None:
    """Every CI Writer action runs once on its fixture and passes all checks (modulo KNOWN_FAILURES)."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    shared = [action for action in CI_ACTIONS if action.name not in CI_FRESH_DOC]
    fresh = [action for action in CI_ACTIONS if action.name in CI_FRESH_DOC]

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

    assert not skipped_actions, f"actions returned None on basic_document: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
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
