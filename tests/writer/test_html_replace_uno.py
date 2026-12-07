# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for html_replace (full-document and single-range replace)."""

from __future__ import annotations

from typing import Any

import uno  # noqa: F401
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.text_helpers import normalize_linebreaks
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer import html_replace
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_shape,
    body_structure,
    body_texts,
    clear_bookmarks,
    find_first,
    numbering_style_name,
    reject_all_changes,
    reset_body,
    seed_direct_margins,
    seed_three_paras,
)
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
def test_full_document_review_margins_follow_new_style_and_reject_keeps_old_uno(ctx: Any, doc: Any) -> None:
    """In review mode, imported paragraphs drop absorb formatting and reject restores old formatting."""
    from plugin.writer.html_replace import replace_full_document

    (
        para_styles,
        readback_top,
        readback_left,
        readback_spacing,
        readback_border,
        readback_num,
    ) = seed_direct_margins(doc)

    doc.setPropertyValue("RecordChanges", True)
    assert replace_full_document(doc, ctx, "<p>a</p><p>b</p>").unapplied_para == []

    border_names = ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder")
    paras = body_paragraphs(doc.getText())
    p_old = None
    for p in paras:
        text_val = p.getString()
        p_style = para_styles.getByName(p.getPropertyValue("ParaStyleName"))
        if "old" in text_val:
            p_old = p
            assert p.getPropertyValue("ParaTopMargin") == readback_top
            assert p.getPropertyValue("ParaLeftMargin") == readback_left
            ls = p.getPropertyValue("ParaLineSpacing")
            assert (int(ls.Mode), int(ls.Height)) == readback_spacing
            for b_name in border_names:
                b = p.getPropertyValue(b_name)
                assert int(b.OuterLineWidth) == int(readback_border.OuterLineWidth)
                assert int(b.Color) == int(readback_border.Color)
            assert str(p.getPropertyValue("NumberingStyleName")) == readback_num
        elif text_val in ("a", "b", ""):
            assert p.getPropertyValue("ParaTopMargin") == p_style.getPropertyValue("ParaTopMargin")
            assert p.getPropertyValue("ParaLeftMargin") == p_style.getPropertyValue("ParaLeftMargin")
            assert p.getPropertyValue("ParaTopMargin") != readback_top
            assert p.getPropertyValue("ParaLeftMargin") != readback_left
            if text_val in ("a", "b"):
                ls = p.getPropertyValue("ParaLineSpacing")
                style_ls = p_style.getPropertyValue("ParaLineSpacing")
                assert (int(ls.Mode), int(ls.Height)) == (int(style_ls.Mode), int(style_ls.Height))
                assert int(ls.Height) != 150
                for b_name in border_names:
                    b = p.getPropertyValue(b_name)
                    sb = p_style.getPropertyValue(b_name)
                    assert int(b.OuterLineWidth) == int(sb.OuterLineWidth)
                    assert int(b.Color) == int(sb.Color)
                    assert (int(b.OuterLineWidth), int(b.Color)) != (
                        int(readback_border.OuterLineWidth),
                        int(readback_border.Color),
                    )
                assert numbering_style_name(p.getPropertyValue("NumberingStyleName")) != "Numbering 123"
                assert numbering_style_name(p.getPropertyValue("NumberingStyleName")) == numbering_style_name(
                    p_style.getPropertyValue("NumberingStyleName")
                )

    assert p_old is not None, "Expected paragraph containing old text"

    # Verify no format redlines were recorded on the absorb paragraph
    rl_enum = doc.getRedlines().createEnumeration()
    rl_types = []
    while enum_has_more(rl_enum):
        rl = rl_enum.nextElement()
        rl_types.append(str(rl.getPropertyValue("RedlineType")))
    assert "Format" not in rl_types
    assert "ParagraphFormat" not in rl_types

    reject_all_changes(doc, ctx)

    assert "old" in doc.getText().getString()

    paras_after = body_paragraphs(doc.getText())
    p_restored = next((p for p in paras_after if "old" in p.getString()), None)
    assert p_restored is not None
    assert p_restored.getPropertyValue("ParaTopMargin") == readback_top
    assert p_restored.getPropertyValue("ParaLeftMargin") == readback_left
    ls_restored = p_restored.getPropertyValue("ParaLineSpacing")
    assert (int(ls_restored.Mode), int(ls_restored.Height)) == readback_spacing
    for b_name in border_names:
        b = p_restored.getPropertyValue(b_name)
        assert int(b.OuterLineWidth) == int(readback_border.OuterLineWidth)
        assert int(b.Color) == int(readback_border.Color)
    assert str(p_restored.getPropertyValue("NumberingStyleName")) == readback_num


@native_test
@with_native_doc("writer")
@roundtrip
def test_whole_paragraph_block_replace_leaves_no_empty_paragraph_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.compound_undo import WriterCompoundUndo
    from plugin.writer.html_replace import replace_single_range_with_content

    # Multi-paragraph block replace + undo
    seed_three_paras(doc)
    with WriterCompoundUndo(doc, "test-replace"):
        replace_single_range_with_content(doc, find_first(doc, "Replace me"), "<p>A</p><p>B</p>", ctx)
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "A",
        "B",
        "Keep after",
    ]
    doc.getUndoManager().undo()
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "Replace me",
        "Keep after",
    ]

    # Bullet list replace
    seed_three_paras(doc)
    replace_single_range_with_content(doc, find_first(doc, "Replace me"), "<ul><li>Item 1</li></ul>", ctx)
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "Item 1",
        "Keep after",
    ]

    # Content ending with a table preserves following paragraph's Heading 1 style
    seed_three_paras(doc, third_style="Heading 1")
    replace_single_range_with_content(
        doc,
        find_first(doc, "Replace me"),
        "<p>A</p><table><tr><td>C</td></tr></table>",
        ctx,
    )
    structure = body_shape(doc.getText())
    assert structure[0][1] == "Keep before"
    assert structure[1][1] == "A"
    assert structure[2] == ("TABLE", "")
    assert structure[3] == ("Heading 1", "Keep after")
    assert len(structure) == 4, structure

    # Replaced paragraph last in the text
    seed_three_paras(doc)
    replace_single_range_with_content(doc, find_first(doc, "Keep after"), "<p>End para</p>", ctx)
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "Replace me",
        "End para",
    ]

    # Empty <p></p> keeps exactly one empty paragraph
    seed_three_paras(doc)
    replace_single_range_with_content(doc, find_first(doc, "Replace me"), "<p></p>", ctx)
    assert [t for s, t in body_shape(doc.getText()) if s != "TABLE"] == [
        "Keep before",
        "",
        "Keep after",
    ]


@native_test
@with_native_doc("writer")
def test_full_document_review_mode_keeps_trailing_table_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_replace import replace_full_document

    table_html = "<table><tr><td>A</td><td>B</td></tr></table>"
    content = f"<h1>H</h1><p>p</p>{table_html}"
    text = doc.getText()

    def _seed(body: str) -> None:
        doc.setPropertyValue("RecordChanges", False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        if body:
            text.insertString(cur, body, False)

    # Untracked baseline
    _seed("Old para")
    replace_full_document(doc, ctx, content)
    untracked = body_structure(text)
    assert untracked == ["Paragraph:H", "Paragraph:p", "TextTable", "Paragraph:"]

    # Review mode: trailing table survives and Accept All matches untracked
    _seed("Old para")
    doc.setPropertyValue("RecordChanges", True)
    try:
        replace_full_document(doc, ctx, content)
        assert doc.getTextTables().getCount() == 1
        assert body_structure(text) == [
            "Paragraph:H",
            "Paragraph:p",
            "TextTable",
            "Paragraph:Old para",
        ]
        accept_all_changes(doc, ctx)
        assert body_structure(text) == untracked

        # Empty document + table-only under recording, then Reject All
        _seed("")
        doc.setPropertyValue("RecordChanges", True)
        replace_full_document(doc, ctx, table_html)
        assert doc.getTextTables().getCount() == 1
        reject_all_changes(doc, ctx)
        assert doc.getTextTables().getCount() == 0
        assert text.getString() == ""
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_partial_range_block_replace_keeps_surrounding_text_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_replace import replace_single_range_with_content
    from plugin.writer.html_insert import insert_content_at_position

    seed_three_paras(doc)
    replace_single_range_with_content(doc, find_first(doc, "place"), "<p>A</p><p>B</p>", ctx)
    assert body_texts(doc.getText()) == ["Keep before", "ReA", "B me", "Keep after"]

    seed_three_paras(doc)
    doc.getCurrentController().select(find_first(doc, "place"))
    insert_content_at_position(doc, ctx, "<p>A</p><p>B</p>", "selection")
    assert body_texts(doc.getText()) == ["Keep before", "ReA", "B me", "Keep after"]


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_range_bookmark_restored_same_paragraph_count_uno(ctx: Any, doc: Any) -> None:
    """A bookmark spanning the entire replaced range survives even when paragraph count is unchanged."""
    from plugin.writer.html_replace import replace_single_range_with_content

    doc.setPropertyValue("RecordChanges", False)
    body = doc.getText()
    body.setString("One.")
    for text in ("Two.", "Three."):
        body.insertControlCharacter(body.getEnd(), PARAGRAPH_BREAK, False)
        body.insertString(body.getEnd(), text, False)

    paras = body_paragraphs(body)
    cursor = body.createTextCursorByRange(paras[0].getStart())
    cursor.gotoRange(paras[1].getEnd(), True)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("Span")
    body.insertTextContent(cursor, bm, True)

    replace_single_range_with_content(doc, cursor, "<p>Uno.</p><p>Dos.</p>", ctx=ctx)
    assert doc.getBookmarks().hasByName("Span")
    anchor_text = normalize_linebreaks(doc.getBookmarks().getByName("Span").getAnchor().getString())
    assert anchor_text.startswith("Uno.") and anchor_text.endswith("Dos."), anchor_text


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_extends_bookmark_starting_before_match_uno(ctx: Any, doc: Any) -> None:
    """A range bookmark starting before a multi-paragraph recorded replace extends over the replacement."""
    text = doc.getText()
    for resolve, exp_bm in (
        (accept_all_changes, "Intro.\nAlpha NEW"),
        (reject_all_changes, "Intro.\nAlpha beta\ngamma"),
    ):
        reset_body(doc, ctx, "Intro.", "Alpha beta", "gamma delta")
        clear_bookmarks(doc)
        paras = body_paragraphs(text)
        bm_end = text.createTextCursorByRange(paras[2].getStart())
        bm_end.goRight(5, False)  # after "gamma"
        add_range_bookmark(doc, text, paras[0].getStart(), bm_end.getStart(), "_Ref1")
        rng_start = text.createTextCursorByRange(paras[1].getStart())
        rng_start.goRight(6, False)  # after "Alpha "
        rng = text.createTextCursorByRange(rng_start.getStart())
        rng.gotoRange(bm_end.getStart(), True)
        doc.setPropertyValue("RecordChanges", True)
        try:
            html_replace.replace_single_range_with_content(doc, rng, "<b>NEW</b>", ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        assert doc.getBookmarks().getByName("_Ref1").getAnchor().getString() == exp_bm
