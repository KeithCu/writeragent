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
from tests.edit_checks.writer_catalog import CI_ACTIONS, KNOWN_FAILURES

_SEED = 7


# First-job actions share one document, keep the save check, and rebuild between actions.
# Remaining actions stay on the runner. The suite timeout is 300s.
@native_test(timeout=300)
def test_writer_actions_on_basic_document_uno(ctx: Any) -> None:
    """Every CI Writer action runs once on its fixture and passes all checks (modulo KNOWN_FAILURES)."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    # writer_snapshot reads every built-in style (building Preformatted Text), so stay off the shared Writer pool.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        basic_document(doc)
        # writer_snapshot reads every style and materializes it; take that snapshot once and reuse it.
        base_open = WRITER_APP.snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)
        for idx, action in enumerate(CI_ACTIONS):
            if idx > 0:
                basic_document(doc)
            step_skipped: list[str] = []
            act_failures = check_edits(
                ctx,
                doc,
                WRITER_APP,
                [action],
                seed=_SEED,
                skipped=step_skipped,
                initial_snapshot=base_open,
                initial_saved=base_saved,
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
