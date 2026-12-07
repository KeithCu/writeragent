# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO regression tests for selection deletion in html_insert."""

from __future__ import annotations

from typing import Any

import uno  # noqa: F401

from plugin.app import get_tools
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    native_writer_tool_context,
    pinned_writer_tool_context,
)
from tests.writer.doc_builders import (
    body_texts,
    insert_named_table,
    list_redline_types,
    reject_all_changes,
    seed_styled_body,
)


@native_test
def test_recorded_selection_replace_across_table_rejects(ctx: Any) -> None:
    """Unsaved Reject All after a recorded mid-paragraph cross-table replace must not crash."""
    cases: list[tuple[str | list[str], Any]] = [
        ("Replacement text", native_writer_tool_context),
        (["<p>New one</p>", "<p>New two</p>"], pinned_writer_tool_context),
    ]
    for content, make_tool_ctx in cases:
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed_styled_body(
                doc,
                [
                    ("Standard", "Opening paragraph."),
                    ("Heading 1", "Heading before the table"),
                ],
            )
            table = insert_named_table(doc, "Grid", 1, 2, {"A1": "left", "B1": "right"})
            text = doc.getText()
            text.insertString(text.getEnd(), "Closing paragraph.", False)
            expected_texts = [
                "Opening paragraph.",
                "Heading before the table",
                "Closing paragraph.",
            ]

            sel = text.createTextCursor()
            sel.gotoStart(False)
            sel.goRight(1, False)
            sel.gotoEnd(True)
            sel.goLeft(1, True)
            doc.getCurrentController().select(sel)

            doc.setPropertyValue("RecordChanges", True)
            tool_ctx = make_tool_ctx(doc, ctx)
            res = get_tools().execute("apply_content", tool_ctx, target="selection", content=content)
            assert res.get("status") == "ok", f"apply_content failed: {res}"

            assert "Delete" in list_redline_types(doc), "the replace must record the selection as a Delete redline"
            reject_all_changes(doc, ctx)
            # Stock LO restyles the closing paragraph to Heading 1 (tdf#147507 fallback
            # in SwRedlineExtraData_FormatColl::Reject), so only text and cells are checked.
            assert body_texts(text) == expected_texts
            assert [table.getCellByName(cell).getString() for cell in ("A1", "B1")] == ["left", "right"]
            assert doc.getRedlines().getCount() == 0
