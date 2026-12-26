# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for edit_locks."""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.awt import Size
from com.sun.star.awt.FontWeight import BOLD
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER

from plugin.app import get_tools
from plugin.doc.text_helpers import iter_elements, redline_bounds
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import pinned_writer_tool_context, with_native_doc
from plugin.writer import review_authors
from plugin.writer.apply_document_content import ApplyDocumentContent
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


def _seed_broken_body(doc: Any, index: int, prop: str) -> None:
    """Four paragraphs, with a direct page break or page style on the one at *index*."""
    seed_styled_body(doc, [("Standard", w) for w in ("Acorn", "Amber", "Zoo", "end")])
    value: Any = uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE") if prop == "BreakType" else "Landscape"
    body_paragraphs(doc.getText())[index].setPropertyValue(prop, value)
    doc.getUndoManager().clear()


def _break_state(doc: Any) -> list[tuple[str, str, str]]:
    return [
        (p.getString(), p.getPropertyValue("BreakType").value, p.getPropertyValue("PageDescName") or "")
        for p in body_paragraphs(doc.getText())
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_that_drops_a_page_break_is_refused_uno(ctx: Any, doc: Any) -> None:
    tctx = pinned_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    cases = (
        (1, "BreakType", "Acorn\nAmber", "Acorn"),
        (1, "PageDescName", "Acorn\nAmber", "Acorn"),
        # Removing the first matched paragraph gives the next one its direct break and page style.
        (2, "BreakType", "Amber\nZoo", "Zoo"),
        (1, "BreakType", "Acorn\nAmber", ""),
    )
    for index, prop, old, new in cases:
        for content in (new, f"<p>{new}</p>") if new else (new,):
            _seed_broken_body(doc, index, prop)
            before = _break_state(doc)
            res = tool.execute(tctx, target="search", old_content=old, content=content)
            assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", (prop, old, content, res)
            assert _break_state(doc) == before, (prop, old, content)
            assert not doc.getUndoManager().isUndoPossible(), (prop, old, content)


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_that_keeps_a_page_break_goes_through_uno(ctx: Any, doc: Any) -> None:
    tctx = pinned_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    for old, new, texts in (
        ("Amber\nZoo", "Zoo", ["Acorn", "Zoo", "end"]),
        ("Amber", "Apricot", ["Acorn", "Apricot", "Zoo", "end"]),
    ):
        for content in (new, f"<p>{new}</p>"):
            _seed_broken_body(doc, 1, "BreakType")
            res = tool.execute(tctx, target="search", old_content=old, content=content)
            assert res.get("status") == "ok", (old, content, res)
            state = _break_state(doc)
            assert [s for s, _brk, _page in state] == texts, (old, content, state)
            assert state[1][1] == "PAGE_BEFORE", (old, content, state)

    # The survivor takes the removed paragraph's break, which is the same as its own.
    _seed_broken_body(doc, 1, "BreakType")
    page_before: Any = uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE")
    body_paragraphs(doc.getText())[2].setPropertyValue("BreakType", page_before)
    res = tool.execute(tctx, target="search", old_content="Amber\nZoo", content="Zoo")
    assert res.get("status") == "ok", res
    assert _break_state(doc)[1][:2] == ("Zoo", "PAGE_BEFORE")

    # A break on the kept paragraph survives when the deleted one is matched with the one before it.
    _seed_broken_body(doc, 2, "BreakType")
    res = tool.execute(tctx, target="search", old_content="Acorn\nAmber", content="Acorn")
    assert res.get("status") == "ok", res
    assert _break_state(doc)[1][:2] == ("Zoo", "PAGE_BEFORE")


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_that_loses_a_break_over_a_style_break_is_refused_uno(ctx: Any, doc: Any) -> None:
    tctx = pinned_writer_tool_context(doc, ctx)
    page_before: Any = uno.Enum("com.sun.star.style.BreakType", "PAGE_BEFORE")
    doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1").setPropertyValue("BreakType", page_before)
    _seed_broken_body(doc, 2, "BreakType")
    # Amber's break comes from its style, which a join does not carry over to Zoo.
    body_paragraphs(doc.getText())[1].setPropertyValue("ParaStyleName", "Heading 1")
    doc.getUndoManager().clear()
    before = _break_state(doc)
    res = ApplyDocumentContent().execute(tctx, target="search", old_content="Amber\nZoo", content="Zoo")
    assert res.get("code") == "OBJECT_IN_REPLACE_RANGE", res
    assert _break_state(doc) == before
    assert not doc.getUndoManager().isUndoPossible()
