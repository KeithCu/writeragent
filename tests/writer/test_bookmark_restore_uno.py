# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for bookmark_restore."""

from __future__ import annotations

from typing import Any

import uno  # noqa: F401
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer import bookmark_restore, record_changes as record_changes_mod
from plugin.writer.apply_document_content import ApplyDocumentContent
from tests.writer.doc_builders import (
    add_range_bookmark,
    body_paragraphs,
    clear_bookmarks,
    reset_body,
    review_mode,
)


@native_test
@with_native_doc("writer", reuse=False)
def test_cell_bookmark_spanning_paragraphs_snapshotted_uno(ctx: Any, doc: Any) -> None:
    """A bookmark spanning multiple paragraphs inside a table cell is captured by bookmarks_in_range."""
    from plugin.writer.bookmark_restore import bookmarks_in_range

    body = doc.getText()
    body.setString("Intro")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    body.insertTextContent(body.getEnd(), table, False)

    cell_text = table.getCellByName("A1").getText()
    cell_text.setString("X")
    cell_text.insertControlCharacter(cell_text.getEnd(), PARAGRAPH_BREAK, False)
    cell_text.insertString(cell_text.getEnd(), "Y", False)

    cell_cur = cell_text.createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.gotoEnd(True)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("CellSpan")
    cell_text.insertTextContent(cell_cur, bm, True)

    cursor = body.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    assert "CellSpan" in [b.name for b in bookmarks_in_range(cursor)]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_range_bookmarks_reads_redlines_once_per_scan_uno(ctx: Any, doc: Any) -> None:
    """Scanning several later-paragraph bookmarks reads the document's redlines once."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Intro.", "Old A", "Old B", "Tail.")
    clear_bookmarks(doc)
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Old A\nOld B", content="<p>New A</p><p>New B</p><p>New C</p>"
        )
        assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    pa = next(p for p in paras if p.getString() == "New A")
    pb = next(p for p in paras if p.getString() == "New B")
    pc = next(p for p in paras if p.getString() == "New C")
    add_range_bookmark(doc, text, pb.getStart(), pb.getEnd(), "_RefB")
    add_range_bookmark(doc, text, pc.getStart(), pc.getEnd(), "_RefC")
    rng = text.createTextCursorByRange(pa.getStart())
    rng.gotoRange(pc.getEnd(), True)

    orig_held = record_changes_mod.held_redlines
    calls = 0

    def _counting_held(*args: Any, **kwargs: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        return orig_held(*args, **kwargs)

    record_changes_mod.held_redlines = _counting_held
    try:
        found = bookmark_restore.recorded_range_bookmarks(doc, rng)
    finally:
        record_changes_mod.held_redlines = orig_held

    by_name = {bm.name: bm for bm in found}
    assert set(by_name) == {"_RefB", "_RefC"}, by_name
    assert by_name["_RefB"].in_agent_insertion is True
    assert by_name["_RefC"].in_agent_insertion is True
    assert calls == 1, calls
