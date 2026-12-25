# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""CI native UNO test: run every Writer edit action once on basic_document under all checks."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import CheckName, Failure, check_edits, classify_known_failures
from tests.edit_checks.writer import WRITER_APP, basic_document
from tests.edit_checks.writer_actions import ACTIONS

# Known product failures keyed by (action_name, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("add a comment", "undo"): "comment_add inserts a range annotation without an undo group, leaving two undo steps",
}

_SEED = 7


@native_test(timeout=120)
def test_writer_actions_on_basic_document_uno(ctx: Any) -> None:
    """Every Writer action runs once on basic_document and passes all checks (modulo KNOWN_FAILURES)."""
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    skipped_actions: list[str] = []

    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        basic_document(doc)
        base_open = WRITER_APP.snapshot(doc)
        base_saved = WRITER_APP.save_snapshots(ctx, doc)

        for idx, action in enumerate(ACTIONS):
            if idx > 0:
                basic_document(doc)
            step_skipped: list[str] = []
            act_failures = check_edits(
                ctx,
                doc,
                WRITER_APP,
                [action],
                seed=_SEED,
                initial_snapshot=base_open,
                initial_saved=base_saved,
                skipped=step_skipped,
            )
            if step_skipped:
                skipped_actions.extend(step_skipped)
            else:
                ran_names.append(action.name)
            all_failures.extend(act_failures)

    assert not skipped_actions, f"actions returned None on basic_document: {skipped_actions!r}"
    problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
    assert not problems, "writer action edit-check failures:\n" + "\n\n".join(problems)
