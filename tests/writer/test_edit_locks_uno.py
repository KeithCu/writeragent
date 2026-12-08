# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for edit_locks."""

from __future__ import annotations

from typing import Any

from com.sun.star.awt import Size
from com.sun.star.awt.FontWeight import BOLD
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER

from plugin.app import get_tools
from plugin.doc.text_helpers import iter_elements, redline_bounds
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import pinned_writer_tool_context, with_native_doc
from plugin.writer import review_authors
from plugin.writer.edit_locks import raise_if_pending_changes_untracked
from tests.writer.doc_builders import accept_all_changes, body_paragraphs, seed_styled_body


@native_test
@with_native_doc("writer", reuse=False)
def test_raise_if_pending_changes_untracked_scope_uno(ctx: Any, doc: Any) -> None:
    """Header inserts and body Format redlines pass; body table-cell inserts refuse when untracked."""
    prior = review_authors.begin(ctx)
    try:
        review_authors.set_office_author(ctx, "Alice")
        text = doc.getText()
        text.setString("Body text.")

        # Header insertion (recorded) and body Format change (recorded): neither should block.
        page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
        page_style.setPropertyValue("HeaderIsOn", True)
        header_text = page_style.getPropertyValue("HeaderText")

        doc.setPropertyValue("RecordChanges", True)
        h_cur = header_text.createTextCursor()
        header_text.insertString(h_cur, "Header ins", False)
        b_cur = text.createTextCursor()
        b_cur.gotoStart(False)
        b_cur.goRight(4, True)
        b_cur.setPropertyValue("CharWeight", BOLD)

        seen_redlines = {
            (str(rl.getPropertyValue("RedlineType")), redline_bounds(rl)[0].getImplementationName())
            for rl in iter_elements(doc.getRedlines().createEnumeration())
        }
        assert ("Insert", "SwXHeadFootText") in seen_redlines, seen_redlines
        assert ("Format", "SwXBodyText") in seen_redlines, seen_redlines

        doc.setPropertyValue("RecordChanges", False)
        raise_if_pending_changes_untracked(doc)

        # Region scope: header insertion refuses on header_text, passes on a clean footer.
        page_style.setPropertyValue("FooterIsOn", True)
        footer_text = page_style.getPropertyValue("FooterText")
        raise_if_pending_changes_untracked(doc, footer_text, rewrite="x", advice="")
        try:
            raise_if_pending_changes_untracked(doc, header_text, rewrite="x", advice="")
        except ToolExecutionError as exc:
            assert exc.code == "PENDING_TRACKED_CHANGES"
        else:
            raise AssertionError("Expected PENDING_TRACKED_CHANGES for header_text")

        # Body table-cell insertion by Bob: recording on passes, recording off refuses.
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 1)
        end_cur = text.createTextCursor()
        end_cur.gotoEnd(False)
        text.insertTextContent(end_cur, table, False)

        review_authors.set_office_author(ctx, "Bob")
        doc.setPropertyValue("RecordChanges", True)
        cell = table.getCellByName("A1")
        cell.insertString(cell.createTextCursor(), "Cell ins", False)

        raise_if_pending_changes_untracked(doc)

        doc.setPropertyValue("RecordChanges", False)
        try:
            raise_if_pending_changes_untracked(doc)
        except ToolExecutionError as exc:
            assert exc.code == "PENDING_TRACKED_CHANGES"
        else:
            raise AssertionError("Expected PENDING_TRACKED_CHANGES")
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prior)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_refuses_uncarried_inline_and_at_char_frames_uno(ctx: Any, doc: Any) -> None:
    """Recorded selection, HTML search, anchor, and full_document writes refuse uncarried inline/at-char frames."""
    seed_styled_body(
        doc,
        [
            ("Standard", "Intro paragraph."),
            ("Standard", "HOST frames paragraph here."),
            ("Standard", "Tail paragraph."),
        ],
    )
    text = doc.getText()
    paras = body_paragraphs(text)
    for offset, anchor_type, name, body in (
        (4, AS_CHARACTER, "InlineBox", "Inline frame"),
        (12, AT_CHARACTER, "CharBox", "Char frame"),
    ):
        cur = text.createTextCursorByRange(paras[1].getStart())
        cur.goRight(offset, False)
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", anchor_type)
        frame.setSize(Size(2000, 800))
        text.insertTextContent(cur, frame, False)
        frame.setName(name)
        frame.getText().setString(body)

    full_read = get_tools().execute("get_content", pinned_writer_tool_context(doc, ctx), scope="full")
    assert full_read.get("status") == "ok", full_read

    doc.setPropertyValue("RecordChanges", True)
    try:
        # 1. Selection replace without carried frame wrappers refuses OBJECT_IN_REPLACE_RANGE.
        sel_cur = text.createTextCursorByRange(paras[1].getStart())
        sel_cur.gotoRange(paras[1].getEnd(), True)
        doc.getCurrentController().select(sel_cur)
        sel_res = get_tools().execute(
            "apply_content",
            pinned_writer_tool_context(doc, ctx),
            target="selection",
            content="<p>Replaced</p>",
        )
        assert sel_res.get("code") == "OBJECT_IN_REPLACE_RANGE", sel_res

        # 2. HTML search replace without carried frame wrappers refuses OBJECT_IN_REPLACE_RANGE.
        search_res = get_tools().execute(
            "apply_content",
            pinned_writer_tool_context(doc, ctx),
            target="search",
            old_content="HOST frames paragraph here.",
            content="<p>Replaced</p>",
        )
        assert search_res.get("code") == "OBJECT_IN_REPLACE_RANGE", search_res

        # 3. Anchor replace without carried frame wrappers refuses OBJECT_IN_ANCHOR_RANGE.
        anchor_res = get_tools().execute(
            "apply_content",
            pinned_writer_tool_context(doc, ctx),
            target="search",
            start_anchor="Intro paragraph.",
            end_anchor="Tail paragraph.",
            content="<p>Replaced</p>",
        )
        assert anchor_res.get("code") == "OBJECT_IN_ANCHOR_RANGE", anchor_res

        # 4. full_document without carried frame wrappers refuses OBJECT_IN_REPLACE_RANGE.
        full_refused = get_tools().execute(
            "apply_content",
            pinned_writer_tool_context(doc, ctx),
            target="full_document",
            content="<p>Replaced</p>",
        )
        assert full_refused.get("code") == "OBJECT_IN_REPLACE_RANGE", full_refused
        assert sorted(doc.getTextFrames().getElementNames()) == ["CharBox", "InlineBox"]

        # 5. full_document WITH carried frame wrappers succeeds and keeps both frames on Accept All.
        full_ok = get_tools().execute(
            "apply_content",
            pinned_writer_tool_context(doc, ctx),
            target="full_document",
            content=full_read["content"],
        )
        assert full_ok.get("status") == "ok", full_ok
        accept_all_changes(doc, ctx)
        frame_texts = sorted(
            doc.getTextFrames().getByName(n).getText().getString()
            for n in doc.getTextFrames().getElementNames()
        )
        assert frame_texts == ["Char frame", "Inline frame"], frame_texts
    finally:
        doc.setPropertyValue("RecordChanges", False)
