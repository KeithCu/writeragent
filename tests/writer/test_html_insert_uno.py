# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for html_insert (caret, selection, beginning/end inserts)."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

import uno
from com.sun.star.awt import Size
from com.sun.star.awt.FontUnderline import SINGLE
from com.sun.star.awt.FontWeight import BOLD, NORMAL
from com.sun.star.style.BreakType import NONE as BREAK_NONE, PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH

from plugin.app import get_tools
from plugin.framework.errors import ToolExecutionError
from plugin.framework.uno_context import enum_has_more, execute_dispatch
from plugin.writer.text_analytics_egress import insert_text_analytics_result_into_doc
from plugin.scripting.units import insert_units_result_into_writer
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    logo_32_path,
    native_writer_tool_context,
    pinned_writer_tool_context,
    with_native_doc,
)
from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.text_helpers import is_text_table, iter_elements, reset_direct_char_formatting
from plugin.writer import html_insert, image_placeholders as ip, xhtml_style_postprocess as xhtml_post
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.html_insert import insert_content_at_position, without_trailing_break
from plugin.writer.specialized.fields import FieldsInsert
from plugin.writer.specialized.indexes import IndexesCreate
from plugin.writer.specialized.textframes import FrameInsert
from plugin.writer.target_resolver import leading_tables
from tests.writer.doc_builders import (
    accept_all_changes,
    apply_own_look,
    assert_kept_look,
    body_paragraphs,
    body_shape,
    body_structure,
    body_texts,
    bookmark_offset,
    find_first,
    insert_named_table,
    list_redline_types,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_styled_body,
    seed_three_paras,
    word_look,
)
from tests.writer.roundtrip import roundtrip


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


def _seed_two_paras_and_place_caret(doc: Any, offset: int) -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    text.insertString(cur, "Alpha beta gamma.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second para.", False)
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    if offset:
        vc.goRight(offset, False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_block_goes_after_paragraph_uno(ctx: Any, doc: Any) -> None:

    content = "<p>New A</p><p>New B</p>"
    _seed_two_paras_and_place_caret(doc, 6)
    report_mid = insert_content_at_position(doc, ctx, content, "selection")
    assert report_mid.snapped_to_paragraph is True
    assert body_texts(doc.getText()) == ["Alpha beta gamma.", "New A", "New B", "Second para."]

    _seed_two_paras_and_place_caret(doc, 17)
    report_end = insert_content_at_position(doc, ctx, content, "selection")
    assert report_end.snapped_to_paragraph is False
    assert body_texts(doc.getText()) == ["Alpha beta gamma.", "New A", "New B", "Second para."]

    _seed_two_paras_and_place_caret(doc, 0)
    report_start = insert_content_at_position(doc, ctx, content, "selection")
    assert report_start.snapped_to_paragraph is False
    assert body_texts(doc.getText()) == ["New A", "New B", "Alpha beta gamma.", "Second para."]


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_block_at_document_end_leaves_no_empty_paragraph_uno(ctx: Any, doc: Any) -> None:

    _seed_two_paras_and_place_caret(doc, 0)
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoEnd(False)
    insert_content_at_position(doc, ctx, "<p>New A</p><p>New B</p>", "selection")
    assert body_texts(doc.getText()) == ["Alpha beta gamma.", "Second para.", "New A", "New B"]


@native_test
@with_native_doc("writer")
def test_selection_caret_inline_stays_in_paragraph_uno(ctx: Any, doc: Any) -> None:

    _seed_two_paras_and_place_caret(doc, 6)
    first_para = doc.getText().createEnumeration().nextElement()
    first_para.setPropertyValue("ParaStyleName", "Heading 1")

    insert_content_at_position(doc, ctx, "new ", "selection")
    assert body_texts(doc.getText()) == ["Alpha new beta gamma.", "Second para."]
    first_para = doc.getText().createEnumeration().nextElement()
    assert first_para.getPropertyValue("ParaStyleName") == "Heading 1"

    _seed_two_paras_and_place_caret(doc, 6)
    insert_content_at_position(doc, ctx, "<b>bold</b> ", "selection")
    assert body_texts(doc.getText()) == ["Alpha bold beta gamma.", "Second para."]
    first_para = doc.getText().createEnumeration().nextElement()
    p_enum = first_para.createEnumeration()
    bold_weights = []
    while enum_has_more(p_enum):
        portion = p_enum.nextElement()
        if portion.getString() == "bold":
            bold_weights.append(portion.getPropertyValue("CharWeight"))
    assert bold_weights == [150]


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_block_in_table_cell_uno(ctx: Any, doc: Any) -> None:

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cur, table, False)
    cell = table.getCellByName("A1")
    cell.setString("Cell words here")

    vc = doc.getCurrentController().getViewCursor()
    cell_cur = cell.createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.goRight(5, False)
    vc.gotoRange(cell_cur, False)

    insert_content_at_position(doc, ctx, "<p>New A</p><p>New B</p>", "selection")
    assert body_texts(cell) == ["Cell words here", "New A", "New B"]
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer")
def test_selection_caret_block_tracked_changes_uno(ctx: Any, doc: Any) -> None:

    _seed_two_paras_and_place_caret(doc, 6)
    doc.setPropertyValue("RecordChanges", True)
    try:
        insert_content_at_position(doc, ctx, "<p>New A</p><p>New B</p>", "selection")
        assert body_texts(doc.getText()) == [
            "Alpha beta gamma.",
            "New A",
            "New B",
            "Second para.",
        ]
        rl_enum = doc.getRedlines().createEnumeration()
        rl_types = []
        while enum_has_more(rl_enum):
            rl = rl_enum.nextElement()
            rl_types.append(str(rl.getPropertyValue("RedlineType")))
        assert set(rl_types) == {"Insert"}, rl_types
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_table_leaves_no_empty_paragraphs_uno(ctx: Any, doc: Any) -> None:

    table_html = "<table><tr><td>A</td><td>B</td></tr></table>"
    expected = ["Paragraph:Alpha beta gamma.", "TextTable", "Paragraph:Second para."]

    # Without Track Changes: mid-paragraph (6) and mid-word (3)
    for offset in (6, 3):
        _seed_two_paras_and_place_caret(doc, offset)
        report = insert_content_at_position(doc, ctx, table_html, "selection")
        assert report.snapped_to_paragraph is True
        assert doc.getTextTables().getCount() == 1
        actual = body_structure(doc.getText())
        assert actual == expected, f"offset={offset}: actual={actual!r} expected={expected!r}"

    # With Track Changes + accept-all: mid-paragraph (6) and mid-word (3)
    for offset in (6, 3):
        _seed_two_paras_and_place_caret(doc, offset)
        doc.setPropertyValue("RecordChanges", True)
        try:
            report = insert_content_at_position(doc, ctx, table_html, "selection")
            assert report.snapped_to_paragraph is True
            accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert doc.getTextTables().getCount() == 1
        actual = body_structure(doc.getText())
        assert actual == expected, f"offset={offset}: actual={actual!r} expected={expected!r}"


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_whole_paragraph_replace_leaves_no_empty_paragraph_uno(ctx: Any, doc: Any) -> None:

    seed_three_paras(doc)
    doc.getCurrentController().select(find_first(doc, "Replace me"))
    insert_content_at_position(doc, ctx, "<p>plain words</p>", "selection")
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "plain words",
        "Keep after",
    ]


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_inline_replace_stays_in_paragraph_uno(ctx: Any, doc: Any) -> None:

    def _setup_case(case: str) -> tuple[str, list[tuple[str, str]], str]:
        seed_three_paras(doc)
        if case == "word":
            doc.getCurrentController().select(find_first(doc, "Replace"))
            return "Swap", [("Standard", "Keep before"), ("Standard", "Swap me"), ("Standard", "Keep after")], "Standard"
        if case == "whole":
            mid = find_first(doc, "Replace me")
            mid.setPropertyValue("ParaStyleName", "Heading 1")
            doc.getCurrentController().select(mid)
            return (
                "plain words",
                [("Standard", "Keep before"), ("Heading 1", "plain words"), ("Standard", "Keep after")],
                "Heading 1",
            )
        # shiftdown: selection ends at the next paragraph's start
        found = find_first(doc, "Replace me")
        sel = doc.getText().createTextCursorByRange(found.getStart())
        sel.gotoNextParagraph(True)
        doc.getCurrentController().select(sel)
        return (
            "plain words",
            [("Standard", "Keep before"), ("Standard", "plain words"), ("Standard", "Keep after")],
            "Standard",
        )

    for case in ("word", "whole", "shiftdown"):
        content, expected, orig_style = _setup_case(case)
        insert_content_at_position(doc, ctx, content, "selection")
        actual = body_shape(doc.getText())
        assert len(actual) == 3, f"case={case} rec=False: {actual!r}"
        assert actual == expected, f"case={case} rec=False: {actual!r}"

        for action_cmd, post_expected in (
            (".uno:AcceptAllTrackedChanges", expected),
            (
                ".uno:RejectAllTrackedChanges",
                [("Standard", "Keep before"), (orig_style, "Replace me"), ("Standard", "Keep after")],
            ),
        ):
            content, unused_expected, unused_style = _setup_case(case)
            doc.setPropertyValue("RecordChanges", True)
            try:
                insert_content_at_position(doc, ctx, content, "selection")
                assert len(body_shape(doc.getText())) == 3, f"case={case} rec=True pre-{action_cmd}"
                execute_dispatch(ctx, doc.getCurrentController(), action_cmd)
            finally:
                doc.setPropertyValue("RecordChanges", False)
            actual = body_shape(doc.getText())
            assert actual == post_expected, f"case={case} rec=True {action_cmd}: {actual!r}"


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_inline_replace_in_table_cell_stays_in_paragraph_uno(ctx: Any, doc: Any) -> None:

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cur, table, False)
    cell = table.getCellByName("A1")
    cell.setString("Cell words here")

    cell_cur = cell.createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.goRight(5, False)
    cell_cur.goRight(5, True)
    doc.getCurrentController().select(cell_cur)

    insert_content_at_position(doc, ctx, "books", "selection")
    assert body_texts(cell) == ["Cell books here"]
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_ending_at_next_paragraph_start_applies_style_uno(ctx: Any, doc: Any) -> None:

    seed_three_paras(doc, third_style="Heading 1")
    found = find_first(doc, "Replace me")
    sel = doc.getText().createTextCursorByRange(found.getStart())
    sel.gotoNextParagraph(True)
    doc.getCurrentController().select(sel)

    report = insert_content_at_position(
        doc, ctx, '<p data-lo-style="Heading2">New heading</p>', "selection"
    )
    assert report.style_skips == []
    assert body_shape(doc.getText()) == [
        ("Standard", "Keep before"),
        ("Heading 2", "New heading"),
        ("Heading 1", "Keep after"),
    ]


@native_test
@with_native_doc("writer")
@roundtrip
def test_without_trailing_break_leaves_range_ending_after_table_uno(ctx: Any, doc: Any) -> None:

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    cur.gotoStart(False)
    text.insertString(cur, "Keep before", False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    cur.gotoEnd(False)
    text.insertString(cur, "Keep after", False)
    assert body_structure(text) == ["Paragraph:Keep before", "TextTable", "Paragraph:Keep after"]

    keep_after = find_first(doc, "Keep after")
    rng = text.createTextCursorByRange(text.getStart())
    rng.gotoRange(keep_after.getStart(), True)
    assert without_trailing_break(rng) is rng

    # Plain "Replace me\n" range trims the trailing break
    seed_three_paras(doc)
    found = find_first(doc, "Replace me")
    plain_rng = text.createTextCursorByRange(found.getStart())
    plain_rng.gotoNextParagraph(True)
    trimmed = without_trailing_break(plain_rng)
    assert trimmed is not plain_rng
    assert trimmed.getString() == "Replace me"


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_insert_at_empty_paragraph_reject_restores_style_uno(ctx: Any, doc: Any) -> None:
    """Recorded insert at an empty paragraph (caret or beginning) restores style and margin on Reject."""

    def _paras_snapshot() -> list[tuple[str, str, int]]:
        out: list[tuple[str, str, int]] = []
        enum = doc.getText().createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            if el.supportsService("com.sun.star.text.Paragraph"):
                out.append((
                    el.getString(),
                    el.getPropertyValue("ParaStyleName"),
                    el.getPropertyValue("ParaLeftMargin"),
                ))
            elif el.supportsService("com.sun.star.text.TextTable"):
                out.append(("<table>", "", 0))
        return out

    def _setup_empty_middle() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Alpha", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Omega", False)
        enum = text.createEnumeration()
        enum.nextElement()  # Alpha
        mid = enum.nextElement()
        cur = text.createTextCursorByRange(mid.getStart())
        cur.setPropertyValue("ParaStyleName", "Heading 2")
        cur.setPropertyValue("ParaLeftMargin", 700)
        doc.getCurrentController().select(cur)
        doc.setPropertyValue("RecordChanges", True)

    try:
        for html in (
            "<p>Body</p>",
            "<h1>H</h1><p>b</p>",
            "<table><tr><td>c</td></tr></table>",
            "<p>a</p><table><tr><td>c</td></tr></table>",
        ):
            _setup_empty_middle()
            insert_content_at_position(doc, ctx, html, "selection")
            reject_all_changes(doc, ctx)
            snap = _paras_snapshot()
            assert len(snap) == 3, (html, snap)
            assert snap[0][0] == "Alpha"
            assert snap[1][0] == ""
            assert snap[1][1] == "Heading 2"
            assert abs(snap[1][2] - 700) <= 2
            assert snap[2][0] == "Omega"
            assert doc.getRedlines().getCount() == 0

        # Accept and single-undo check for <p>Body</p> via ApplyDocumentContent
        _setup_empty_middle()
        doc.getUndoManager().clear()
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="selection", content=["<p>Body</p>"]
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert [s[0] for s in _paras_snapshot()] == ["Alpha", "", "Body", "Omega"]
        doc.getUndoManager().undo()  # undo Accept
        doc.getUndoManager().undo()  # undo insert (single step)
        snap = _paras_snapshot()
        assert [s[0] for s in snap] == ["Alpha", "", "Omega"]
        assert snap[1][1] == "Heading 2"
        assert abs(snap[1][2] - 700) <= 2

        # Blank Quotations document with target='beginning'
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Quotations")
        doc.setPropertyValue("RecordChanges", True)
        insert_content_at_position(doc, ctx, "<p>Body</p>", "beginning")
        reject_all_changes(doc, ctx)
        assert [(s[0], s[1]) for s in _paras_snapshot()] == [("", "Quotations")]
        assert doc.getRedlines().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_insert_at_caret_is_one_undo_step_uno(ctx: Any, doc: Any) -> None:
    """Caret inserts via units, text analytics, and html_insert land in one undo step."""

    def _seed_and_caret(recording: bool) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Alpha", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Heading 2")
        cur.setPropertyValue("ParaTopMargin", 700)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        cur.setPropertyValue("ParaTopMargin", 0)
        text.insertString(cur, "Omega", False)
        # Put view caret on the empty Heading 2 paragraph.
        vc = doc.getCurrentController().getViewCursor()
        vc.gotoStart(False)
        vc.goDown(1, False)
        doc.setPropertyValue("RecordChanges", recording)

    um = doc.getUndoManager()
    try:
        for recording in (False, True):
            for run in (
                lambda: insert_units_result_into_writer(ctx, doc, {"status": "ok", "text": "$1\n2"}),
                lambda: insert_text_analytics_result_into_doc(
                    ctx, doc, {"status": "ok", "result": {"readability": {"flesch_reading_ease": 60}}}
                ),
                lambda: insert_content_at_position(
                    doc, ctx, '<p data-lo-style="Heading1">Styled</p>', "selection"
                ),
            ):
                _seed_and_caret(recording)
                before_titles = tuple(um.getAllUndoActionTitles() or ())
                run()
                after_titles = tuple(um.getAllUndoActionTitles() or ())
                assert len(after_titles) == len(before_titles) + 1, (recording, after_titles, before_titles)
                um.undo()
                paras = body_paragraphs(doc.getText())
                assert [p.getString() for p in paras] == ["Alpha", "", "Omega"]
                assert [p.getPropertyValue("ParaStyleName") for p in paras] == ["Standard", "Heading 2", "Standard"]
                assert paras[1].getPropertyValue("ParaTopMargin") == 700
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_failed_insert_restores_selection_uno(ctx: Any, doc: Any) -> None:
    """A failed inline insert after clearing the selection rolls back the cleared text."""

    text = doc.getText()
    text.setString("Keep this")
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    vc.gotoEnd(True)

    with patch("plugin.writer.html_insert.insert_inline_at_cursor", side_effect=RuntimeError("boom")):
        try:
            insert_content_at_position(doc, ctx, "New", "selection")
        except RuntimeError as exc:
            assert "boom" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    assert doc.getText().getString() == "Keep this"


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_block_insert_at_empty_heading_leaves_no_empty_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Unrecorded block inserts at an empty paragraph leave no stray empty paragraph."""

    doc.setPropertyValue("RecordChanges", False)

    for html, expected_texts, expected_styles, expected_tables in (
        ("<p>Body</p>", ["Alpha", "Body", "Omega"], ["Standard", "Text body", "Standard"], 0),
        ("<h1>H</h1><p>b</p>", ["Alpha", "H", "b", "Omega"], ["Standard", "Heading 1", "Text body", "Standard"], 0),
        ("<p>a</p><table><tr><td>c</td></tr></table>", ["Alpha", "a", "Omega"], ["Standard", "Text body", "Standard"], 1),
    ):
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Alpha", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Heading 2")
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Omega", False)

        vc = doc.getCurrentController().getViewCursor()
        vc.gotoStart(False)
        vc.goDown(1, False)

        insert_content_at_position(doc, ctx, html, "selection")
        paras = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras] == expected_texts, html
        assert [p.getPropertyValue("ParaStyleName") for p in paras] == expected_styles, html
        assert doc.getTextTables().getCount() == expected_tables, html

    # Blank Heading 1 document at position='beginning'
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    insert_content_at_position(doc, ctx, '<p data-lo-style="Textbody">b</p>', "beginning")
    paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras] == ["b"]
    assert [p.getPropertyValue("ParaStyleName") for p in paras] == ["Text body"]


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_failed_insert_on_full_undo_stack_does_not_undo_prior_insert_uno(ctx: Any, doc: Any) -> None:
    """An empty failing group on a full undo stack must not undo the previous insert with the same title."""

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for _idx in range(105):
        text.insertString(cur, "a", False)
    um = doc.getUndoManager()
    full_count = len(um.getAllUndoActionTitles() or ())
    text.insertString(cur, "b", False)
    assert len(um.getAllUndoActionTitles() or ()) == full_count

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoEnd(False)
    insert_content_at_position(doc, ctx, "keep", "selection")
    assert "keep" in doc.getText().getString()

    with patch("plugin.writer.html_insert.insert_inline_at_cursor", side_effect=RuntimeError("refused")):
        try:
            insert_content_at_position(doc, ctx, "drop", "selection")
        except RuntimeError as exc:
            assert "refused" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    assert "keep" in doc.getText().getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_block_insert_on_empty_paragraph_preserves_page_break_and_bookmark_uno(ctx: Any, doc: Any) -> None:
    """Block insert (<p> or <table>) on an empty paragraph preserves page break, page style, and bookmark."""

    try:
        for recording in (False, True):
            for idx, html in enumerate(("<p>Inserted block.</p>", "<table><tr><td>Cell</td></tr></table>")):
                doc.setPropertyValue("RecordChanges", False)
                text = doc.getText()
                text.setString("")
                cur = text.createTextCursor()
                text.insertString(cur, "Before.", False)
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                text.insertString(cur, "After.", False)

                empty_para = body_paragraphs(doc.getText())[1]
                p1_cur = text.createTextCursorByRange(empty_para.getStart())
                p1_cur.setPropertyValue("ParaStyleName", "Heading 1")
                p1_cur.setPropertyValue("BreakType", PAGE_BEFORE)
                p1_cur.setPropertyValue("PageDescName", "Landscape")
                bm_name = f"bm_{recording}_{idx}"
                bm = doc.createInstance("com.sun.star.text.Bookmark")
                bm.setName(bm_name)
                text.insertTextContent(p1_cur, bm, False)

                # Confirm bookmark and properties sit on paragraph 1 before the insert.
                anchor = doc.getBookmarks().getByName(bm_name).getAnchor()
                assert text.compareRegionStarts(anchor.getStart(), empty_para.getStart()) == 0
                assert empty_para.getPropertyValue("ParaStyleName") == "Heading 1"

                sel_cur = text.createTextCursorByRange(empty_para.getStart())
                doc.setPropertyValue("RecordChanges", recording)
                insert_content_at_position(
                    doc, ctx, html, position="selection", selection=sel_cur
                )

                assert doc.getBookmarks().hasByName(bm_name), (recording, html)
                elements = []
                e = text.createEnumeration()
                while enum_has_more(e):
                    elements.append(e.nextElement())

                def _para_has_bookmark(para: Any, name: str) -> bool:
                    pe = para.createEnumeration()
                    while enum_has_more(pe):
                        pt = pe.nextElement()
                        if pt.getPropertyValue("TextPortionType") == "Bookmark" and pt.Bookmark.getName() == name:
                            return True
                    return False

                bm_anchor = doc.getBookmarks().getByName(bm_name).getAnchor()
                if not recording:
                    target = elements[1]
                    assert str(target.getPropertyValue("BreakType").value) == "PAGE_BEFORE", (recording, html)
                    assert str(target.getPropertyValue("PageDescName") or "") == "Landscape", (recording, html)
                    if html.startswith("<p>"):
                        assert target.getPropertyValue("ParaStyleName") == "Text body"
                        assert _para_has_bookmark(target, bm_name)
                    else:
                        # Table insert leaves the bookmarked empty paragraph after the table.
                        assert text.compareRegionStarts(bm_anchor.getStart(), elements[2].getStart()) == 0
                        assert elements[2].getString() == ""
                else:
                    kept_empty = elements[1]
                    assert kept_empty.getPropertyValue("ParaStyleName") == "Heading 1"
                    assert str(kept_empty.getPropertyValue("BreakType").value) == "PAGE_BEFORE"
                    assert str(kept_empty.getPropertyValue("PageDescName") or "") == "Landscape"
                    if html.startswith("<p>"):
                        assert _para_has_bookmark(elements[2], bm_name)
                    else:
                        assert text.compareRegionStarts(bm_anchor.getStart(), elements[3].getStart()) == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_table_insert_on_empty_paragraph_respects_direct_vs_style_page_break_uno(ctx: Any, doc: Any) -> None:
    """Table insert before a direct page break keeps it; before a style page break drops the empty line."""

    text = doc.getText()
    h1_style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    prev_h1_break = h1_style.getPropertyValue("BreakType")
    try:
        # 1. Next paragraph has a direct page break: empty leftover stays so the break is kept.
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Before.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, "After.", False)
        after_para = body_paragraphs(doc.getText())[2]
        text.createTextCursorByRange(after_para.getStart()).setPropertyValue("BreakType", PAGE_BEFORE)

        sel_cur = text.createTextCursorByRange(body_paragraphs(doc.getText())[1].getStart())
        insert_content_at_position(
            doc, ctx, "<table><tr><td>Cell</td></tr></table>", position="selection", selection=sel_cur
        )
        paras = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras] == ["Before.", "", "After."]
        assert doc.getTextTables().getCount() == 1
        assert str(paras[2].getPropertyValue("BreakType").value) == "PAGE_BEFORE"

        # 2. Next paragraph has a style-supplied page break: empty leftover is dropped.
        h1_style.setPropertyValue("BreakType", PAGE_BEFORE)
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Before.", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, "Heading.", False)
        text.createTextCursorByRange(body_paragraphs(doc.getText())[2].getStart()).setPropertyValue("ParaStyleName", "Heading 1")

        sel_cur = text.createTextCursorByRange(body_paragraphs(doc.getText())[1].getStart())
        insert_content_at_position(
            doc, ctx, "<table><tr><td>Cell</td></tr></table>", position="selection", selection=sel_cur
        )
        paras = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras] == ["Before.", "Heading."]
        assert doc.getTextTables().getCount() == 1
        assert paras[1].getPropertyValue("ParaStyleName") == "Heading 1"
        assert str(paras[1].getPropertyValue("BreakType").value) == "PAGE_BEFORE"
    finally:
        h1_style.setPropertyValue("BreakType", prev_h1_break)


@native_test
@with_native_doc("writer")
@roundtrip
def test_block_selection_trims_one_char_boundary_breaks_uno(ctx: Any, doc: Any) -> None:
    """Block selection from end of a 1-char para to start of the next trims boundary breaks."""

    def _select_inner_across_one_char_edges() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "A", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Middle", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "B", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.goRight(1, False)
        end = find_first(doc, "B")
        sel.gotoRange(end.getStart(), True)
        doc.getCurrentController().select(sel)

    _select_inner_across_one_char_edges()
    insert_content_at_position(doc, ctx, "<p>Replaced</p>", "selection")
    assert body_texts(doc.getText()) == ["A", "Replaced", "B"]

    try:
        _select_inner_across_one_char_edges()
        doc.setPropertyValue("RecordChanges", True)
        insert_content_at_position(doc, ctx, "<p>Replaced</p>", "selection")
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["A", "Replaced", "B"]

        _select_inner_across_one_char_edges()
        doc.setPropertyValue("RecordChanges", True)
        insert_content_at_position(doc, ctx, "<p>Replaced</p>", "selection")
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["A", "Middle", "B"]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_block_selection_across_empty_paragraph_preserves_neighbours_uno(ctx: Any, doc: Any) -> None:
    """Block selection from end of First across an empty paragraph to start of Third replaces only the empty paragraph."""

    def _select_across_empty_para() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "First", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Third", False)

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEndOfParagraph(False)
        end = find_first(doc, "Third")
        sel.gotoRange(end.getStart(), True)
        doc.getCurrentController().select(sel)

    _select_across_empty_para()
    insert_content_at_position(doc, ctx, "<p>X</p>", "selection")
    assert body_texts(doc.getText()) == ["First", "X", "Third"]

    try:
        _select_across_empty_para()
        doc.setPropertyValue("RecordChanges", True)
        insert_content_at_position(doc, ctx, "<p>X</p>", "selection")
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["First", "X", "Third"]

        _select_across_empty_para()
        doc.setPropertyValue("RecordChanges", True)
        insert_content_at_position(doc, ctx, "<p>X</p>", "selection")
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["First", "", "Third"]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_insert_content_at_position_refuses_when_undo_locked_uno(ctx: Any, doc: Any) -> None:

    reset_body(doc, ctx, "")
    um = doc.getUndoManager()
    um.clear()
    text = doc.getText()
    text.insertString(text.getEnd(), "USER EDIT", False)
    titles_before = tuple(um.getAllUndoActionTitles() or ())

    um.lock()
    try:
        with unittest.TestCase().assertRaises(ToolExecutionError) as cm:
            insert_content_at_position(doc, ctx, "<p>AGENT</p>", "end")
    finally:
        um.unlock()

    assert cm.exception.code == "UNDO_UNAVAILABLE"
    assert text.getString() == "USER EDIT"
    assert tuple(um.getAllUndoActionTitles() or ()) == titles_before


def _extract_frame_wrapper_uno(content: str, name: str) -> str:

    start = content.index("<!--Next 'div' is a draw:frame. -->")
    while f'id="{name}"' not in content[start:start + 300]:
        start = content.index("<!--Next 'div' is a draw:frame. -->", start + 5)
    match = ip._TEXTBOX_OPEN_RE.search(content, start)
    assert match is not None
    end = xhtml_post.matching_tag_end(content, match.group(1).lower(), match.end(), 2)
    assert end is not None
    return content[match.start():end]


@native_test
@with_native_doc("writer", reuse=False)
def test_insert_html_at_cursor_in_frame_table_cell_no_duplicate_tabs_or_fields_uno(ctx: Any, doc: Any) -> None:
    """Importing into a table cell inside a text frame must not double tabs or fields."""

    reset_body(doc, ctx, "Host.")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    sz = Size()
    sz.Width, sz.Height = 6000, 3000
    frame.setSize(sz)
    doc.getText().insertTextContent(doc.getText().getStart(), frame, False)
    frame.setName("TableBox")

    ft = frame.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    ft.insertTextContent(ft.getStart(), table, False)

    cell = table.getCellByName("A1")
    html_insert.insert_html_at_cursor(doc, ctx, cell.createTextCursor(), "A\tB")
    assert cell.getString().count("\t") == 1

    cell2 = table.getCellByName("B1")
    html_insert.insert_html_at_cursor(
        doc, ctx, cell2.createTextCursor(), '<p>Page <span title="page-number">1</span> end</p>'
    )
    field_portions = []
    para_enum = cell2.createEnumeration()
    while enum_has_more(para_enum):
        para = para_enum.nextElement()
        port_enum = para.createEnumeration()
        while enum_has_more(port_enum):
            portion = port_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") == "TextField":
                field_portions.append(portion)
    assert len(field_portions) == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_shift_down_selection_with_frame_on_next_paragraph_keeps_original_and_copies_uno(ctx: Any, doc: Any) -> None:
    """Shift+Down selection ending at P2's start leaves P2's frame in place and copies it."""

    tctx = native_writer_tool_context(doc, ctx)
    for recording in (False, True):
        doc.setPropertyValue("RecordChanges", False)
        reset_body(doc, ctx, "Alpha one.", "Beta two.", "Gamma three.")
        paras = body_paragraphs(doc.getText())
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
        sz = Size()
        sz.Width, sz.Height = 4000, 1500
        frame.setSize(sz)
        doc.getText().insertTextContent(paras[1].getStart(), frame, False)
        frame.setName("Box2")
        frame.getText().setString("Box two")

        full = GetDocumentContent().execute(tctx, scope="full")["content"]
        wrapper = _extract_frame_wrapper_uno(full, "Box2")

        text = doc.getText()
        sel = text.createTextCursorByRange(paras[0].getStart())
        sel.gotoNextParagraph(True)

        doc.setPropertyValue("RecordChanges", recording)
        try:
            html_insert.insert_content_at_position(doc, ctx, "<p>New one.</p>\n" + wrapper, "selection", selection=sel)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        frames = doc.getTextFrames()
        names = list(frames.getElementNames())
        assert len(names) == 2, (recording, names)
        box2 = frames.getByName("Box2")
        anc_cur = text.createTextCursorByRange(box2.getAnchor().getStart())
        anc_cur.gotoStartOfParagraph(False)
        anc_cur.gotoEndOfParagraph(True)
        assert anc_cur.getString() == "Beta two.", (recording, anc_cur.getString())
        other_name = next(n for n in names if n != "Box2")
        assert frames.getByName(other_name).getText().getString() == "Box two", recording


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_frame_copy_into_existing_paragraph_refused_and_new_paragraph_allowed_uno(ctx: Any, doc: Any) -> None:
    """Copying a frame into an existing paragraph under Track Changes is refused; into a new paragraph succeeds."""

    tctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Intro one.", "HOST paragraph.", "Tail three.")
    paras = body_paragraphs(doc.getText())
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    sz = Size()
    sz.Width, sz.Height = 4000, 1500
    frame.setSize(sz)
    doc.getText().insertTextContent(paras[1].getStart(), frame, False)
    frame.setName("Box1")
    frame.getText().setString("Box text")

    full = GetDocumentContent().execute(tctx, scope="full")["content"]
    wrapper = _extract_frame_wrapper_uno(full, "Box1")

    doc.setPropertyValue("RecordChanges", True)
    try:
        caret = doc.getText().createTextCursorByRange(paras[2].getStart())
        caret.goRight(4, False)
        try:
            html_insert.insert_content_at_position(doc, ctx, wrapper, "selection", selection=caret)
        except ToolExecutionError:
            pass
        else:
            raise AssertionError("expected ToolExecutionError for recorded frame copy into existing paragraph")

        assert list(doc.getTextFrames().getElementNames()) == ["Box1"]
        assert body_texts(doc.getText()) == ["Intro one.", "HOST paragraph.", "Tail three."]
        assert doc.getRedlines().getCount() == 0

        res = ApplyDocumentContent().execute(tctx, target="end", content="<p>Added para.</p>\n" + wrapper)
        assert res.get("status") == "ok", res
        assert doc.getTextFrames().getCount() == 2

        reject_all_changes(doc, ctx)
        assert list(doc.getTextFrames().getElementNames()) == ["Box1"]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_block_selection_from_paragraph_start_rejects_to_original_style_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded block replace of a paragraph-start selection keeps the host style on Accept and Reject."""
    seed = [
        ("Text body", "Keep before"),
        ("Quotations", "Replace me now"),
        ("Text body", "Keep after"),
    ]

    def _run_write() -> None:
        seed_styled_body(doc, seed)
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        cur.goRight(len("Replace me"), True)
        doc.getCurrentController().select(cur)
        doc.setPropertyValue("RecordChanges", True)
        try:
            insert_content_at_position(doc, ctx, "<p>A</p><p>B</p>", "selection")
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert doc.getRedlines().getCount() > 0

    _run_write()
    accept_all_changes(doc, ctx)
    assert body_texts(doc.getText()) == ["Keep before", "A", "B now", "Keep after"], body_texts(doc.getText())
    b_para = body_paragraphs(doc.getText())[2]
    assert b_para.getPropertyValue("ParaStyleName") == "Quotations", b_para.getPropertyValue("ParaStyleName")

    _run_write()
    reject_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == seed, body_shape(doc.getText())


@native_test
@with_native_doc("writer")
@roundtrip
def test_partial_selection_block_insert_keeps_surrounding_text_uno(ctx: Any, doc: Any) -> None:
    """Block insert over a partial-paragraph selection keeps surrounding text."""
    seed_three_paras(doc)
    doc.getCurrentController().select(find_first(doc, "place"))
    insert_content_at_position(doc, ctx, "<p>A</p><p>B</p>", "selection")
    assert body_texts(doc.getText()) == ["Keep before", "ReA", "B me", "Keep after"]


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_caret_block_keeps_lo_style_uno(ctx: Any, doc: Any) -> None:
    """Block HTML with data-lo-* at a caret in a non-empty paragraph keeps its styles without skipping."""
    content = '<p data-lo-style="Heading2" data-lo-para="text-align:center">Inserted</p>'
    seed = [("Heading 1", "Alpha beta gamma."), ("Standard", "Second para.")]
    for label, offset, expected_shape, expected_idx in (
        (
            "mid",
            6,
            [("Heading 1", "Alpha beta gamma."), ("Heading 2", "Inserted"), ("Standard", "Second para.")],
            1,
        ),
        (
            "end",
            17,
            [("Heading 1", "Alpha beta gamma."), ("Heading 2", "Inserted"), ("Standard", "Second para.")],
            1,
        ),
        (
            "start",
            0,
            [("Heading 2", "Inserted"), ("Heading 1", "Alpha beta gamma."), ("Standard", "Second para.")],
            0,
        ),
    ):
        seed_styled_body(doc, seed)
        vc = doc.getCurrentController().getViewCursor()
        vc.gotoStart(False)
        if offset:
            vc.goRight(offset, False)
        report = insert_content_at_position(doc, ctx, content, "selection")
        assert report.style_skips == [], f"{label}: {report.style_skips!r}"
        assert report.snapped_to_paragraph is (label == "mid")
        assert body_shape(doc.getText()) == expected_shape, f"{label}: {body_shape(doc.getText())!r}"
        # 3 == style::ParagraphAdjust::CENTER
        assert body_paragraphs(doc.getText())[expected_idx].getPropertyValue("ParaAdjust") == 3

        # With Track Changes on: styles apply on Accept and Reject restores the original paragraphs.
        for reject in (False, True):
            seed_styled_body(doc, seed)
            vc = doc.getCurrentController().getViewCursor()
            vc.gotoStart(False)
            if offset:
                vc.goRight(offset, False)
            doc.setPropertyValue("RecordChanges", True)
            try:
                rec_report = insert_content_at_position(doc, ctx, content, "selection")
                assert rec_report.style_skips == [], f"{label} rec: {rec_report.style_skips!r}"
                if reject:
                    reject_all_changes(doc, ctx)
                else:
                    accept_all_changes(doc, ctx)
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert body_shape(doc.getText()) == (seed if reject else expected_shape)


def _seed_protected_lead_selection(doc: Any) -> Any:
    """Seed ``A`` in protected section ``LockedLead`` plus ``Beta``, and select from end of ``A`` to doc end."""
    seed_styled_body(doc, [("Standard", "A"), ("Standard", "Beta")])
    text = doc.getText()
    sec_cur = text.createTextCursor()
    sec_cur.gotoStart(False)
    sec_cur.gotoEndOfParagraph(True)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName("LockedLead")
    section.setPropertyValue("IsProtected", True)
    text.insertTextContent(sec_cur, section, True)

    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEndOfParagraph(False)
    sel.gotoEnd(True)
    doc.getCurrentController().select(sel)
    return text


@native_test
@with_native_doc("writer")
def test_selection_leading_break_after_protected_section_block_write_uno(ctx: Any, doc: Any) -> None:
    """A block selection starting at a protected paragraph's trailing break does not trigger its lock."""
    text = _seed_protected_lead_selection(doc)

    tool_ctx = native_writer_tool_context(doc, ctx)
    inline_res = ApplyDocumentContent().execute(tool_ctx, target="selection", content="Gamma")
    assert inline_res["status"] == "error"
    assert inline_res["code"] == "PROTECTED_SECTION"

    block_res = ApplyDocumentContent().execute(tool_ctx, target="selection", content="<p>Gamma</p>")
    assert block_res["status"] == "ok", block_res
    assert body_texts(text) == ["A", "Gamma"]


@native_test
def test_selection_prepared_inline_content_keeps_protected_lead_uno(ctx: Any) -> None:
    """Content that is block before prep but inline after it still trims the protected leading break."""
    cases = (
        ("math-entity", "<b>x</b> &#36;a\nb&#36; y", False),
        ("image-wrapper", '<div id="Pic"><img src=""/></div>Gamma', True),
    )
    for label, content, with_image in cases:
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            text = _seed_protected_lead_selection(doc)
            if with_image:
                pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
                pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(logo_32_path()))
                pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
                pic.setSize(Size(1000, 1000))
                text.insertTextContent(text.getEnd(), pic, False)
                pic.setName("Pic")

            tool_ctx = native_writer_tool_context(doc, ctx)
            res = ApplyDocumentContent().execute(tool_ctx, target="selection", content=content)
            assert res["status"] == "ok", f"{label}: {res}"
            assert doc.getTextSections().getByName("LockedLead").getAnchor().getString() == "A", label
            texts = body_texts(text)
            assert texts[0] == "A", label
            if with_image:
                assert texts == ["A", "Gamma"]
                assert doc.getGraphicObjects().hasByName("Pic")
            else:
                assert texts == ["A", "x  y"], texts


@native_test
@with_native_doc("writer", reuse=False)
def test_beginning_target_inserts_before_leading_table_uno(ctx: Any, doc: Any) -> None:
    """target='beginning' inserts before a leading table across apply_content and insert_at_target tools."""
    text = doc.getText()
    tool_ctx = native_writer_tool_context(doc, ctx)
    um = doc.getUndoManager()

    def _seed_leading_table() -> None:
        for tbl in leading_tables(text):
            text.removeTextContent(tbl)
        text.setString("")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        tbl.getCellByName("A1").setString("Existing")
        text.insertString(text.getEnd(), "After", False)
        assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)
        um.clear()

    # apply_content block HTML and plain text land before the table and undo in one step.
    _seed_leading_table()
    res = ApplyDocumentContent().execute(tool_ctx, content=["<p>New title</p>"], target="beginning")
    assert res["status"] == "ok", res
    assert body_structure(text) == ["Paragraph:New title", "TextTable", "Paragraph:After"], body_structure(text)
    assert len(um.getAllUndoActionTitles()) == 1
    um.undo()
    assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)

    _seed_leading_table()
    res_plain = ApplyDocumentContent().execute(tool_ctx, content="Plain title", target="beginning")
    assert res_plain["status"] == "ok", res_plain
    assert body_structure(text) == ["Paragraph:Plain title", "TextTable", "Paragraph:After"], body_structure(text)

    # index_create, field_insert, and frame_insert also land before the table and undo in one step.
    _seed_leading_table()
    res_idx = IndexesCreate().execute(
        tool_ctx, kind="toc", title="TOC", create_from_outline=True, target="beginning"
    )
    assert res_idx["status"] == "ok", res_idx
    elems = list(iter_elements(text.createEnumeration()))
    assert not is_text_table(elems[0]) and elems[0].getString() == "TOC", body_structure(text)
    assert any(is_text_table(el) for el in elems[1:]), body_structure(text)
    assert len(um.getAllUndoActionTitles()) == 1
    um.undo()
    assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)

    _seed_leading_table()
    res_fld = FieldsInsert().execute(tool_ctx, field="PageNumber", target="beginning")
    assert res_fld["status"] == "ok", res_fld
    assert body_structure(text) == ["Paragraph:1", "TextTable", "Paragraph:After"], body_structure(text)
    assert len(um.getAllUndoActionTitles()) == 1
    um.undo()
    assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)

    _seed_leading_table()
    res_frm = FrameInsert().execute(
        tool_ctx, text="Box", width_mm=80.0, height_mm=30.0, anchor_type=0, target="beginning"
    )
    assert res_frm["status"] == "ok", res_frm
    elems = list(iter_elements(text.createEnumeration()))
    assert body_structure(text) == ["Paragraph:", "TextTable", "Paragraph:After"], body_structure(text)
    frm = doc.getTextFrames().getByIndex(0)
    assert text.compareRegionStarts(frm.getAnchor(), elems[0]) == 0
    assert len(um.getAllUndoActionTitles()) == 1
    um.undo()
    assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)
    assert doc.getTextFrames().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_beginning_before_leading_table_moves_page_style_and_break_uno(ctx: Any, doc: Any) -> None:
    """Inserting before a leading table moves PageDescName, PageNumberOffset, and BreakType onto the new paragraph."""
    text = doc.getText()
    tool_ctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()
    um = doc.getUndoManager()

    def _seed_table_with_props(**props: Any) -> Any:
        for tbl in leading_tables(text):
            text.removeTextContent(tbl)
        text.setString("")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        tbl.getCellByName("A1").setString("Cover")
        text.insertString(text.getEnd(), "After", False)
        for key, val in props.items():
            tbl.setPropertyValue(key, val)
        doc.reformat()
        um.clear()
        return tbl

    # Page style + page number offset (like Word <w:pgNumType w:start="1"/>) stays 1 page and undoes cleanly.
    tbl = _seed_table_with_props(PageDescName="Landscape", PageNumberOffset=5)
    assert controller.PageCount == 1
    res = ApplyDocumentContent().execute(tool_ctx, content=["<p>New title</p>"], target="beginning")
    assert res["status"] == "ok", res
    doc.reformat()
    assert controller.PageCount == 1
    elems = list(iter_elements(text.createEnumeration()))
    assert body_structure(text) == ["Paragraph:New title", "TextTable", "Paragraph:After"], body_structure(text)
    assert elems[0].getPropertyValue("PageDescName") == "Landscape"
    assert elems[0].getPropertyValue("PageNumberOffset") == 5
    assert not (elems[1].getPropertyValue("PageDescName") or "")
    assert len(um.getAllUndoActionTitles()) == 1
    um.undo()
    doc.reformat()
    assert controller.PageCount == 1
    assert body_structure(text) == ["TextTable", "Paragraph:After"], body_structure(text)
    assert tbl.getPropertyValue("PageDescName") == "Landscape"
    assert tbl.getPropertyValue("PageNumberOffset") == 5
    controller.select(tbl.getCellByName("A1").getStart())
    assert controller.getViewCursor().getPropertyValue("PageStyleName") == "Landscape"

    # BreakType=PAGE_BEFORE on the leading table also moves to the new paragraph and undoes cleanly.
    tbl_brk = _seed_table_with_props(BreakType=PAGE_BEFORE)
    assert controller.PageCount == 1
    res_brk = ApplyDocumentContent().execute(tool_ctx, content=["<p>New title</p>"], target="beginning")
    assert res_brk["status"] == "ok", res_brk
    doc.reformat()
    assert controller.PageCount == 1
    elems = list(iter_elements(text.createEnumeration()))
    assert elems[0].getPropertyValue("BreakType") == PAGE_BEFORE
    assert elems[1].getPropertyValue("BreakType") == BREAK_NONE
    um.undo()
    doc.reformat()
    assert controller.PageCount == 1
    assert tbl_brk.getPropertyValue("BreakType") == PAGE_BEFORE


@native_test
@with_native_doc("writer", reuse=False)
def test_beginning_before_leading_table_with_protected_section_after_uno(ctx: Any, doc: Any) -> None:
    """Unrecorded target='beginning' before a leading table is not blocked by a protected section after it."""
    text = doc.getText()
    tool_ctx = native_writer_tool_context(doc, ctx)

    def _seed_table_then_protected_section() -> Any:
        if doc.getTextSections().hasByName("AfterLocked"):
            sec = doc.getTextSections().getByName("AfterLocked")
            sec.setPropertyValue("IsProtected", False)
            sec.dispose()
        for tbl in leading_tables(text):
            text.removeTextContent(tbl)
        text.setString("")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        tbl.getCellByName("A1").setString("Letterhead")
        text.insertString(text.getEnd(), "After", False)
        after_para = list(iter_elements(text.createEnumeration()))[-1]
        sec_cur = text.createTextCursorByRange(after_para.getStart())
        sec_cur.gotoRange(after_para.getEnd(), True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName("AfterLocked")
        text.insertTextContent(sec_cur, sec, True)
        sec.setPropertyValue("IsProtected", True)
        return sec

    sec = _seed_table_then_protected_section()
    try:
        res_apply = ApplyDocumentContent().execute(
            tool_ctx, content=["<p>New title</p>"], target="beginning"
        )
        assert res_apply["status"] == "ok", res_apply
        elems = list(iter_elements(text.createEnumeration()))
        assert body_structure(text) == ["Paragraph:New title", "TextTable", "Paragraph:After"], body_structure(text)
        assert elems[0].getPropertyValue("TextSection") is None
        assert elems[2].getPropertyValue("TextSection").getName() == "AfterLocked"
    finally:
        sec.setPropertyValue("IsProtected", False)

    sec = _seed_table_then_protected_section()
    try:
        res_fld = FieldsInsert().execute(tool_ctx, field="PageNumber", target="beginning")
        assert res_fld["status"] == "ok", res_fld
        elems = list(iter_elements(text.createEnumeration()))
        assert body_structure(text) == ["Paragraph:1", "TextTable", "Paragraph:After"], body_structure(text)
        assert elems[0].getPropertyValue("TextSection") is None
        assert elems[2].getPropertyValue("TextSection").getName() == "AfterLocked"

        # Record/Wait mode still lands after the table, so the protected section still refuses it.
        sec = _seed_table_then_protected_section()
        with review_mode("record"):
            res_rec = ApplyDocumentContent().execute(
                tool_ctx, content=["<p>Blocked</p>"], target="beginning"
            )
            res_rec_fld = FieldsInsert().execute(tool_ctx, field="PageNumber", target="beginning")
        assert res_rec["status"] == "error" and res_rec["code"] == "PROTECTED_SECTION", res_rec
        assert res_rec_fld["status"] == "error" and res_rec_fld["code"] == "PROTECTED_SECTION", res_rec_fld
    finally:
        sec.setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer")
def test_insert_before_bold_leadin_keeps_new_paragraph_plain_uno(ctx: Any, doc: Any) -> None:
    """Blocks inserted before a bold lead-in stay plain while keeping the host's shared font/size."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    font, size = "Liberation Mono", 9.0

    def _runs(para: Any) -> list[tuple[str, float, str, str, float]]:
        return [
            (
                r.getString(),
                float(r.getPropertyValue("CharWeight")),
                str(r.getPropertyValue("CharStyleName") or ""),
                str(r.getPropertyValue("CharFontName") or ""),
                float(r.getPropertyValue("CharHeight")),
            )
            for r in iter_elements(para.createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text"
        ]

    def _seed_direct_bold() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Text body")
        cur.setPropertyToDefault("CharStyleName")
        text.insertString(cur, "Term.", False)
        cur.goLeft(5, True)
        cur.setPropertyValue("CharWeight", BOLD)
        cur.collapseToEnd()
        cur.setPropertyValue("CharWeight", NORMAL)
        text.insertString(cur, " means this", False)
        whole = text.createTextCursor()
        whole.gotoStart(False)
        whole.gotoEnd(True)
        whole.setPropertyValues(("CharFontName", "CharHeight"), (font, size))

    def _seed_strong() -> None:
        doc.setPropertyValue("RecordChanges", False)
        res = ApplyDocumentContent().execute(
            tool_ctx, target="full_document", content="<p><strong>Term.</strong> means this</p>"
        )
        assert res["status"] == "ok", res

    def _assert_plain_new(para: Any, expected: str, *, expect_font: tuple[str, float] | None = None) -> None:
        assert para.getString() == expected
        assert float(para.getPropertyValue("CharWeight")) == NORMAL
        runs = _runs(para)
        assert len(runs) == 1
        assert runs[0][:3] == (expected, NORMAL, "")
        if expect_font is not None:
            assert runs[0][3:] == expect_font

    def _direct_bold_runs() -> list[tuple[str, float, str, str, float]]:
        return [("Term.", BOLD, "", font, size), (" means this", NORMAL, "", font, size)]

    def _strong_runs() -> list[tuple[str, float, str]]:
        return [(s, w, cs) for s, w, cs, _fn, _sz in _runs(body_paragraphs(text)[-1])]

    # 1. Direct bold lead-in with shared direct font/size: multi-paragraph, mixed bold, empty <p></p>, and content control.
    _seed_direct_bold()
    res = ApplyDocumentContent().execute(
        tool_ctx, target="beginning", content="<p>New one</p><p>New two</p>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 3
    _assert_plain_new(paras[0], "New one", expect_font=(font, size))
    _assert_plain_new(paras[1], "New two", expect_font=(font, size))
    assert _runs(paras[2]) == _direct_bold_runs()

    _seed_direct_bold()
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="Term.", position="before", content="<p><b>New</b> one</p>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 2
    assert _runs(paras[0]) == [("New", BOLD, "", font, size), (" one", NORMAL, "", font, size)]
    assert _runs(paras[1]) == _direct_bold_runs()

    _seed_direct_bold()
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="Term.", position="before", content="<p></p>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 1
    assert _runs(paras[0]) == _direct_bold_runs()

    _seed_direct_bold()
    cc = doc.createInstance("com.sun.star.text.ContentControl")
    cc_cur = text.createTextCursor()
    cc_cur.gotoStart(False)
    cc_cur.goRight(5, True)
    text.insertTextContent(cc_cur, cc, True)
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="means this", position="before", content="<p>New one</p>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 2
    _assert_plain_new(paras[0], "New one", expect_font=(font, size))
    assert paras[1].getString() == "Term. means this"
    text.setString("")

    # 2. HTML <strong> lead-in (Strong Emphasis character style): beginning, search before, caret at start.
    _seed_strong()
    res = ApplyDocumentContent().execute(tool_ctx, target="beginning", content="<p>New one</p>")
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 2
    _assert_plain_new(paras[0], "New one")
    assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]

    _seed_strong()
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("lead_range")
    bm_cur = text.createTextCursor()
    bm_cur.gotoStart(False)
    bm_cur.goRight(5, True)
    text.insertTextContent(bm_cur, bm, True)
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="Term.", position="before", content="<p>New one</p>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    _assert_plain_new(paras[0], "New one")
    assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]
    assert doc.getBookmarks().getByName("lead_range").getAnchor().getString() == "Term."
    doc.getBookmarks().getByName("lead_range").dispose()

    _seed_strong()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    doc.getCurrentController().select(cur)
    res = ApplyDocumentContent().execute(tool_ctx, target="selection", content="<p>New one</p>")
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    _assert_plain_new(paras[0], "New one")
    assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]

    # 3. Undo restores the exact original paragraph in one step.
    _seed_direct_bold()
    um = doc.getUndoManager()
    undo_before = len(um.getAllUndoActionTitles())
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="Term.", position="before", content="<p>New one</p>"
    )
    assert res["status"] == "ok", res
    assert len(um.getAllUndoActionTitles()) == undo_before + 1
    um.undo()
    paras = body_paragraphs(text)
    assert len(paras) == 1
    assert _runs(paras[0]) == _direct_bold_runs()

    # 4. Track Changes ON: inserted block is plain, Reject restores original, Accept keeps both.
    _seed_strong()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="Term.", position="before", content="<p>New one</p>"
        )
        assert res["status"] == "ok", res
        paras = body_paragraphs(text)
        _assert_plain_new(paras[0], "New one")
        assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]
        reject_all_changes(doc, ctx)
        paras = body_paragraphs(text)
        assert len(paras) == 1
        assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]
    finally:
        doc.setPropertyValue("RecordChanges", False)

    _seed_strong()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="Term.", position="before", content="<p>New one</p>"
        )
        assert res["status"] == "ok", res
        accept_all_changes(doc, ctx)
        paras = body_paragraphs(text)
        assert len(paras) == 2
        _assert_plain_new(paras[0], "New one")
        assert _strong_runs() == [("Term.", BOLD, "Strong Emphasis"), (" means this", NORMAL, "")]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
def test_end_insert_paragraph_and_table_matches_two_calls_uno(ctx: Any) -> None:
    """Appending [paragraph, table] in one call matches the trailing style of two calls and keeps direct formatting."""
    para = "<p>Uniform words</p>"
    table = "<table><tr><td>Mike</td><td>November</td></tr></table>"

    def tail_state(doc: Any) -> tuple[str, str]:
        last = body_paragraphs(doc.getText())[-1]
        return last.getPropertyValue("ParaStyleName"), last.getPropertyValue("NumberingStyleName")

    for style, numbering in (("Standard", ""), ("Quotations", ""), ("Standard", "List 1")):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            cur = text.createTextCursor()
            text.insertString(cur, "Charlie", False)
            cur.setPropertyValue("ParaStyleName", style)
            if numbering:
                cur.setPropertyValue("NumberingStyleName", numbering)
            insert_content_at_position(doc, ctx, para + table, "end")
            one_call = tail_state(doc)
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            cur = text.createTextCursor()
            text.insertString(cur, "Charlie", False)
            cur.setPropertyValue("ParaStyleName", style)
            if numbering:
                cur.setPropertyValue("NumberingStyleName", numbering)
            insert_content_at_position(doc, ctx, para, "end")
            insert_content_at_position(doc, ctx, table, "end")
            two_calls = tail_state(doc)
        assert one_call == two_calls == ("Text body", ""), (style, numbering, one_call, two_calls)

    # A single table with no preceding imported paragraph keeps the previous paragraph's follow style.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Charlie")
        insert_content_at_position(doc, ctx, table, "end")
        assert tail_state(doc) == ("Standard", "")

    # An explicit style before the table sets the trailing paragraph's follow style.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Charlie")
        insert_content_at_position(doc, ctx, '<p data-lo-style="Quotations">Quoted</p>' + table, "end")
        assert tail_state(doc) == ("Quotations", "")

    # Restyling the kept trailing paragraph preserves inherited direct font formatting.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        text = doc.getText()
        cur = text.createTextCursor()
        text.insertString(cur, "Charlie", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValues(("CharFontName", "CharHeight"), ("Arial", 10.0))
        insert_content_at_position(doc, ctx, para + table, "end")
        insert_content_at_position(doc, ctx, "<p>Next clause</p>", "end")
        last = body_paragraphs(text)[-1]
        assert (last.getPropertyValue("CharFontName"), last.getPropertyValue("CharHeight")) == ("Arial", 10.0)

    # A final spacer paragraph requested by the caller keeps its own style.
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        doc.getText().setString("Charlie")
        insert_content_at_position(doc, ctx, para + table + '<p data-lo-style="Quotations">&nbsp;</p>', "end")
        assert tail_state(doc) == ("Quotations", "")

    # Inserting after the last paragraph matches target="end" on the kept trailing paragraph.
    for style, numbering in (("Standard", ""), ("Standard", "List 1")):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            text = doc.getText()
            cur = text.createTextCursor()
            text.insertString(cur, "Charlie", False)
            cur.setPropertyValue("ParaStyleName", style)
            if numbering:
                cur.setPropertyValue("NumberingStyleName", numbering)
            html_insert.insert_html_after_paragraph(doc, ctx, text, cur, para + table, apply_styles=True)
            assert tail_state(doc) == ("Text body", ""), (style, numbering, tail_state(doc))


def _reset_plain_body(doc: Any, ctx: Any, paragraph: str) -> None:
    reset_body(doc, ctx, paragraph)
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    reset_direct_char_formatting(cur, {})


@native_test
@with_native_doc("writer")
def test_partial_selection_inline_html_keeps_deleted_word_look_uno(ctx: Any, doc: Any) -> None:
    """Partial-paragraph selection HTML replace keeps the replaced text's direct look and undoes cleanly."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()
    undo_mgr = doc.getUndoManager()
    text = doc.getText()

    # Run of its own, first word of a longer run, and last word of a longer run.
    for paragraph, span, word in (
        ("Amount due: $500 today", "$500", "$500"),
        ("Amount due: five hundred today", "five hundred", "five"),
        ("Amount due: five hundred today", "five hundred", "hundred"),
    ):
        label = f"{span}/{word}"
        _reset_plain_body(doc, ctx, paragraph)
        rng = find_first(doc, span)
        assert rng is not None, span
        apply_own_look(rng)
        undo_mgr.clear()
        before_amount = word_look(doc, "Amount")
        controller.select(find_first(doc, word))
        res = tool.execute(tctx, target="selection", content=f"<b>{word}</b>")
        assert res.get("status") == "ok", f"{label}: {res}"
        assert text.getString() == paragraph, f"{label}: {text.getString()!r}"
        assert_kept_look(word_look(doc, word), bold=True, label=label)
        after_amount = word_look(doc, "Amount")
        assert after_amount["CharWeight"] == before_amount["CharWeight"], label
        assert int(after_amount["CharColor"]) == int(before_amount["CharColor"]), label
        assert int(after_amount["CharUnderline"]) == int(before_amount["CharUnderline"]), label
        undo_mgr.undo()
        assert text.getString() == paragraph, f"{label} undo: {text.getString()!r}"
        assert_kept_look(word_look(doc, word), bold=False, label=f"{label} undo")


@native_test
@with_native_doc("writer")
def test_partial_selection_inline_html_mixed_runs_and_plain_neighbour_uno(ctx: Any, doc: Any) -> None:
    """Mixed runs, plain neighbours, and note-only selections keep the neighbours' shared look."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()
    text = doc.getText()

    # Mixed deleted fonts keep the paragraph/neighbour font and size.
    _reset_plain_body(doc, ctx, "The Seller shall pay now")
    para = find_first(doc, "The Seller shall pay now")
    para.setPropertyValue("CharFontName", "DejaVu Sans")
    para.setPropertyValue("CharHeight", 11.0)
    find_first(doc, "Seller").setPropertyValue("CharFontName", "Liberation Serif")
    controller.select(find_first(doc, "Seller shall"))
    res = tool.execute(tctx, target="selection", content="<b>Buyer must</b>")
    assert res.get("status") == "ok", res
    buyer = find_first(doc, "Buyer must")
    assert buyer.getPropertyValue("CharFontName") == "DejaVu Sans"
    assert float(buyer.getPropertyValue("CharHeight")) == 11.0
    assert float(buyer.getPropertyValue("CharWeight")) >= 150.0

    # Plain text next to a differently formatted run does not pick up the neighbour's colour.
    _reset_plain_body(doc, ctx, "plain red next")
    find_first(doc, "red").setPropertyValue("CharColor", 0xFF0000)
    controller.select(find_first(doc, "plain"))
    res = tool.execute(tctx, target="selection", content="<b>plain</b>")
    assert res.get("status") == "ok", res
    plain = find_first(doc, "plain")
    assert float(plain.getPropertyValue("CharWeight")) >= 150.0
    assert int(plain.getPropertyValue("CharColor")) != 0xFF0000
    assert int(find_first(doc, "red").getPropertyValue("CharColor")) == 0xFF0000
    assert float(find_first(doc, "red").getPropertyValue("CharWeight")) == 100.0

    # A selection holding only a footnote number has no text portion, so the neighbour look stays.
    _reset_plain_body(doc, ctx, "Signed on by Bob")
    full = text.createTextCursor()
    full.gotoStart(False)
    full.gotoEnd(True)
    full.setPropertyValue("CharFontName", "DejaVu Sans")
    full.setPropertyValue("CharHeight", 11.0)
    fn_pos = text.createTextCursor()
    fn_pos.gotoStart(False)
    fn_pos.goRight(9, False)
    footnote = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(fn_pos, footnote, False)
    footnote.setString("note")
    fn_sel = text.createTextCursor()
    fn_sel.gotoStart(False)
    fn_sel.goRight(9, False)
    fn_sel.goRight(1, True)
    controller.select(fn_sel)
    res = tool.execute(tctx, target="selection", content="<b>x</b>")
    assert res.get("status") == "ok", res
    inserted = find_first(doc, "x")
    assert inserted.getPropertyValue("CharFontName") == "DejaVu Sans"
    assert float(inserted.getPropertyValue("CharHeight")) == 11.0
    assert float(inserted.getPropertyValue("CharWeight")) >= 150.0


@native_test
@with_native_doc("writer")
def test_partial_selection_inline_html_overrides_win_uno(ctx: Any, doc: Any) -> None:
    """New HTML colour and weight still win over the deleted look."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    controller = doc.getCurrentController()

    _reset_plain_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharColor", 0xFF0000)
    paid.setPropertyValue("CharUnderline", SINGLE)
    controller.select(paid)
    res = tool.execute(tctx, target="selection", content='<span style="color:#0000ff">$500</span>')
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert int(paid.getPropertyValue("CharColor")) == 0x0000FF
    assert int(paid.getPropertyValue("CharUnderline")) == SINGLE

    _reset_plain_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharWeight", 150.0)
    paid.setPropertyValue("CharColor", 0xFF0000)
    controller.select(paid)
    res = tool.execute(tctx, target="selection", content='<span style="font-weight:normal">$500</span>')
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert float(paid.getPropertyValue("CharWeight")) == 100.0
    assert int(paid.getPropertyValue("CharColor")) == 0xFF0000


@native_test
@with_native_doc("writer")
def test_insert_inline_at_cursor_keeps_host_font_and_size_uno(ctx: Any, doc: Any) -> None:
    """Untracked caret inline insert (and trailing space) keeps direct host font and size, including across Undo."""
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    # 1. Paragraph-level direct font/size (as DOCX paragraphs carry) with "<b>bold</b> ".
    _reset_plain_body(doc, ctx, "Hello world")
    whole = find_first(doc, "Hello world")
    whole.setPropertyValue("CharFontName", "Liberation Sans")
    whole.setPropertyValue("CharHeight", 9.0)
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    undo_mgr.clear()

    html_insert.insert_inline_at_cursor(doc, ctx, caret, "<b>bold</b> ")
    assert text.getString() == "Hello bold world", text.getString()
    bold_rng = find_first(doc, "bold")
    assert bold_rng.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(bold_rng.getPropertyValue("CharHeight")) == 9.0
    assert float(bold_rng.getPropertyValue("CharWeight")) >= 150.0
    space_rng = text.createTextCursorByRange(find_first(doc, "bold ").getEnd())
    space_rng.goLeft(1, True)
    assert space_rng.getString() == " "
    assert space_rng.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(space_rng.getPropertyValue("CharHeight")) == 9.0
    assert float(space_rng.getPropertyValue("CharWeight")) == 100.0
    tail_rng = find_first(doc, "world")
    assert tail_rng.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(tail_rng.getPropertyValue("CharHeight")) == 9.0

    # Undo preserves paragraph-level font/size (trailing-space reset did not drop them).
    _reset_plain_body(doc, ctx, "Hello world")
    whole = find_first(doc, "Hello world")
    whole.setPropertyValue("CharFontName", "Liberation Sans")
    whole.setPropertyValue("CharHeight", 9.0)
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    undo_mgr.clear()
    with WriterCompoundUndo(doc, "inline insert"):
        html_insert.insert_inline_at_cursor(doc, ctx, caret, "<b>bold</b> ")
    undo_mgr.undo()
    assert text.getString() == "Hello world", text.getString()
    for word in ("Hello", "world"):
        rng = find_first(doc, word)
        assert rng.getPropertyValue("CharFontName") == "Liberation Sans", word
        assert float(rng.getPropertyValue("CharHeight")) == 9.0, word

    # 2. Inline insert with character-style markup ("<em>hi</em> ") clears Emphasis on trailing space.
    _reset_plain_body(doc, ctx, "Hello world")
    whole = find_first(doc, "Hello world")
    whole.setPropertyValue("CharFontName", "Liberation Sans")
    whole.setPropertyValue("CharHeight", 9.0)
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())

    html_insert.insert_inline_at_cursor(doc, ctx, caret, "<em>hi</em> ")
    assert text.getString() == "Hello hi world", text.getString()
    hi_rng = find_first(doc, "hi")
    assert hi_rng.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(hi_rng.getPropertyValue("CharHeight")) == 9.0
    space_rng = text.createTextCursorByRange(find_first(doc, "hi ").getEnd())
    space_rng.goLeft(1, True)
    assert space_rng.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(space_rng.getPropertyValue("CharHeight")) == 9.0
    assert space_rng.getPropertyValue("CharStyleName") == ""

    # 3. Inline markup inside a bold run inherits the shared bold look, matching plain text.
    _reset_plain_body(doc, ctx, "Hello world")
    find_first(doc, "Hello world").setPropertyValue("CharWeight", 150.0)
    caret = text.createTextCursorByRange(find_first(doc, "lo w").getStart())
    html_insert.insert_inline_at_cursor(doc, ctx, caret, "<span>x</span>")
    assert text.getString() == "Helxlo world", text.getString()
    assert float(find_first(doc, "x").getPropertyValue("CharWeight")) >= 150.0


@native_test
@with_native_doc("writer")
def test_whole_para_selection_inline_html_keeps_para_font_and_clears_trail_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph selection inline HTML keeps direct paragraph font and clears trailing emphasis."""
    text = doc.getText()

    # 1. Trailing space after <u>x</u> is not underlined.
    _reset_plain_body(doc, ctx, "Hello world")
    whole = text.createTextCursor()
    whole.gotoStart(False)
    whole.gotoEnd(True)
    reset_direct_char_formatting(whole)
    insert_content_at_position(doc, ctx, "<u>x</u> ", "selection", selection=find_first(doc, "Hello world"))
    assert text.getString() == "x ", text.getString()
    space_rng = text.createTextCursorByRange(text.getEnd())
    space_rng.goLeft(1, True)
    assert space_rng.getString() == " "
    assert int(space_rng.getPropertyValue("CharUnderline")) == 0

    # 2. Direct font/size on the paragraph stays DIRECT_VALUE on the paragraph itself.
    _reset_plain_body(doc, ctx, "Hello world")
    para = body_paragraphs(text)[0]
    para.setPropertyValue("CharFontName", "Liberation Sans")
    para.setPropertyValue("CharHeight", 9.0)
    insert_content_at_position(doc, ctx, "<b>x</b> y", "selection", selection=find_first(doc, "Hello world"))
    assert text.getString() == "x y", text.getString()
    para_after = body_paragraphs(text)[0]
    assert para_after.getPropertyState("CharFontName").value == "DIRECT_VALUE"
    assert para_after.getPropertyValue("CharFontName") == "Liberation Sans"
    assert float(para_after.getPropertyValue("CharHeight")) == 9.0


@native_test
@with_native_doc("writer")
def test_insert_inline_at_cursor_keeps_point_bookmarks_uno(ctx: Any, doc: Any) -> None:
    """Caret inline HTML insert keeps an existing point bookmark and a newly anchored bookmark."""
    text = doc.getText()

    # 1. Point bookmark already at the caret survives at offset 6.
    _reset_plain_body(doc, ctx, "Hello world")
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("BM")
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    text.insertTextContent(caret, bm, False)
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    html_insert.insert_inline_at_cursor(doc, ctx, caret, "<b>x</b>")
    assert text.getString() == "Hello xworld", text.getString()
    assert doc.getBookmarks().hasByName("BM"), list(doc.getBookmarks().getElementNames())
    assert bookmark_offset(doc, "BM") == 6

    # 2. Bookmark anchor at the end of inserted inline HTML survives at offset 7.
    _reset_plain_body(doc, ctx, "Hello world")
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    html_insert.insert_inline_at_cursor(doc, ctx, caret, '<b>x</b><a id="foo"></a>')
    assert text.getString() == "Hello xworld", text.getString()
    assert doc.getBookmarks().hasByName("foo"), list(doc.getBookmarks().getElementNames())
    assert bookmark_offset(doc, "foo") == 7

    # 3. Same cases after an emoji (supplementary-plane char shifts clipped enumerations).
    _reset_plain_body(doc, ctx, "\U0001f600 Hello world")
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("BM")
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    text.insertTextContent(caret, bm, False)
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    html_insert.insert_inline_at_cursor(doc, ctx, caret, "<b>x</b>")
    assert text.getString() == "\U0001f600 Hello xworld", text.getString()
    assert doc.getBookmarks().hasByName("BM"), list(doc.getBookmarks().getElementNames())
    assert bookmark_offset(doc, "BM") == 8

    _reset_plain_body(doc, ctx, "\U0001f600 Hello world")
    caret = text.createTextCursorByRange(find_first(doc, "world").getStart())
    html_insert.insert_inline_at_cursor(doc, ctx, caret, '<b>x</b><a id="foo"></a>')
    assert text.getString() == "\U0001f600 Hello xworld", text.getString()
    assert doc.getBookmarks().hasByName("foo"), list(doc.getBookmarks().getElementNames())
    assert bookmark_offset(doc, "foo") == 9
