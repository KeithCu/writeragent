# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for html_replace (full-document, single-range and header/footer replace)."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Any

import uno  # noqa: F401
from com.sun.star.awt import Size
from com.sun.star.awt.FontSlant import ITALIC, NONE as SLANT_NONE
from com.sun.star.awt.FontUnderline import SINGLE
from com.sun.star.style.TabAlign import RIGHT as TAB_ALIGN_RIGHT
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.RelOrientation import PAGE_FRAME
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH
from com.sun.star.text.VertOrientation import NONE as VERT_ORIENT_NONE

from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.text_helpers import iter_elements, normalize_linebreaks, set_para_props, set_paragraph_background
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.get_document_content import GetDocumentContent
from plugin.writer.html_replace import (
    replace_full_document,
    replace_single_range_with_content,
    replace_xtext_with_html,
)
from plugin.writer.page import PageSetHeaderFooterText
from plugin.writer.range_copy import shape_name
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    apply_own_look,
    assert_kept_look,
    body_paragraphs,
    body_shape,
    body_structure,
    body_texts,
    clear_bookmarks,
    find_first,
    insert_named_table,
    numbering_style_name,
    reject_all_changes,
    reloaded_as_docx,
    reset_body,
    seed_direct_margins,
    seed_three_paras,
    word_look,
)
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
def test_full_document_review_margins_follow_new_style_and_reject_keeps_old_uno(ctx: Any, doc: Any) -> None:
    """In review mode, imported paragraphs drop absorb formatting and reject restores old formatting."""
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
    seed_three_paras(doc)
    replace_single_range_with_content(doc, find_first(doc, "place"), "<p>A</p><p>B</p>", ctx)
    assert body_texts(doc.getText()) == ["Keep before", "ReA", "B me", "Keep after"]


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_range_bookmark_restored_same_paragraph_count_uno(ctx: Any, doc: Any) -> None:
    """A bookmark spanning the entire replaced range survives even when paragraph count is unchanged."""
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
            replace_single_range_with_content(doc, rng, "<b>NEW</b>", ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        assert normalize_linebreaks(doc.getBookmarks().getByName("_Ref1").getAnchor().getString()) == exp_bm


@native_test
@with_native_doc("writer", reuse=False)
def test_header_and_footer_write_preserves_direct_para_props_uno(ctx: Any, doc: Any) -> None:
    """replace_xtext_with_html preserves direct paragraph properties on header and footer writes."""

    std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    std.setPropertyValue("FooterIsOn", True)

    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = 8000
    ts.Alignment = TAB_ALIGN_RIGHT
    ts.FillChar = " "
    ts.DecimalChar = "."

    def _seed_region(region: Any, style_name: str, text_str: str) -> None:
        region.setString(text_str)
        para = body_paragraphs(region)[0]
        para.setPropertyValue("ParaStyleName", style_name)
        set_para_props(para, {"ParaTabStops": (ts,)})
        para.setPropertyValue("ParaWidows", 4)
        para.setPropertyValue("ParaLeftMargin", 500)

    # 1. Untracked header & footer writes keep tab stops and widows while honoring explicit data-lo-para.
    for prop_name, style_name in (("HeaderText", "Header"), ("FooterText", "Footer")):
        region = std.getPropertyValue(prop_name)
        _seed_region(region, style_name, "Left\tRight")
        replace_xtext_with_html(
            region,
            f'<p data-lo-style="{style_name}" data-lo-para="margin-left:1cm">Updated\tRight</p>',
            model=doc,
        )
        para = body_paragraphs(region)[0]
        assert para.getString() == "Updated\tRight"
        stops = [(t.Position, t.Alignment.value) for t in para.getPropertyValue("ParaTabStops")]
        assert len(stops) == 1 and abs(stops[0][0] - 8000) <= 5 and stops[0][1] == "RIGHT", stops
        assert para.getPropertyValue("ParaWidows") == 4
        assert abs(int(para.getPropertyValue("ParaLeftMargin")) - 1000) <= 5

    # 2. Count mismatch skips restore cleanly.
    hdr = std.getPropertyValue("HeaderText")
    _seed_region(hdr, "Header", "Single line")
    replace_xtext_with_html(
        hdr, '<p data-lo-style="Header">One</p><p data-lo-style="Header">Two</p>', model=doc
    )
    hparas = body_paragraphs(hdr)
    assert [p.getString() for p in hparas] == ["One", "Two"]
    for hp in hparas:
        assert hp.getPropertyState("ParaWidows").value != "DIRECT_VALUE"

    # 3. Recorded header write preserves direct props on Accept All and restores original on Reject All.
    for resolve, expected_text in (
        (accept_all_changes, "Updated\tRight"),
        (reject_all_changes, "Left\tRight"),
    ):
        _seed_region(hdr, "Header", "Left\tRight")
        doc.setPropertyValue("RecordChanges", True)
        try:
            replace_xtext_with_html(
                hdr, '<p data-lo-style="Header">Updated\tRight</p>', model=doc
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
        resolve(doc, ctx)
        para = body_paragraphs(hdr)[0]
        assert para.getString() == expected_text
        stops = [(t.Position, t.Alignment.value) for t in para.getPropertyValue("ParaTabStops")]
        assert len(stops) == 1 and abs(stops[0][0] - 8000) <= 5 and stops[0][1] == "RIGHT", stops
        assert para.getPropertyValue("ParaWidows") == 4
        assert abs(int(para.getPropertyValue("ParaLeftMargin")) - 500) <= 5

    # 4. Recorded table-only header rewrite over two Header paragraphs must not touch the struck
    # first paragraph when drop_leftover_paragraph merges forward after the table.
    hdr.setString("")
    hcur = hdr.createTextCursor()
    hcur.setPropertyValue("ParaStyleName", "Header")
    hdr.insertString(hcur, "Company", False)
    hdr.insertControlCharacter(hcur, PARAGRAPH_BREAK, False)
    hcur.setPropertyValue("ParaStyleName", "Header")
    hdr.insertString(hcur, "Address\tRight", False)
    hparas = body_paragraphs(hdr)
    set_para_props(hparas[1], {"ParaTabStops": (ts,)})
    hparas[1].setPropertyValue("ParaLeftMargin", 700)
    doc.setPropertyValue("RecordChanges", True)
    try:
        replace_xtext_with_html(
            hdr, "<table><tr><td>Logo</td></tr></table>", model=doc
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)
    restored = [p for p in body_paragraphs(hdr) if p.getString()]
    assert [p.getString() for p in restored] == ["Company", "Address\tRight"]
    assert restored[0].getPropertyState("ParaTabStops").value != "DIRECT_VALUE"
    assert restored[0].getPropertyState("ParaLeftMargin").value != "DIRECT_VALUE"
    addr_stops = [(t.Position, t.Alignment.value) for t in restored[1].getPropertyValue("ParaTabStops")]
    assert len(addr_stops) == 1 and abs(addr_stops[0][0] - 8000) <= 5 and addr_stops[0][1] == "RIGHT"
    assert abs(int(restored[1].getPropertyValue("ParaLeftMargin")) - 700) <= 5



@native_test
@with_native_doc("writer")
def test_recorded_header_write_keeps_cell_paragraph_styles_uno(ctx: Any, doc: Any) -> None:
    """Recorded header write restores <td> paragraph styles from the struck header table."""

    std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    header_text = std.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    cur = header_text.createTextCursor()
    header_text.insertTextContent(cur, tbl, False)
    cell = tbl.getCellByName("A1")
    cell_cur = cell.createTextCursor()
    cell_cur.setPropertyValue("ParaStyleName", "Standard")
    cell.insertString(cell_cur, "Firm", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        replace_xtext_with_html(
            header_text, "<table><tr><td>Firm</td></tr></table>", model=doc
        )
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = [el for el in iter_elements(header_text.createEnumeration()) if el.supportsService("com.sun.star.text.TextTable")]
    assert len(tables) == 1
    assert body_paragraphs(tables[0].getCellByName("A1"))[0].getPropertyValue("ParaStyleName") == "Standard"


@native_test
@with_native_doc("writer", reuse=False)
def test_header_heading_keeps_style_bottom_margin_uno(ctx: Any, doc: Any) -> None:
    """Header/footer HTML writes reset LO's 0.5 cm HTML_PARSPACE on headings with 0 bottom margin."""
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    fam.getByName("Heading 1").setPropertyValue("ParaBottomMargin", 0)
    std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    header = std.getPropertyValue("HeaderText")

    replace_xtext_with_html(header, "<h1>Title</h1><p>Line</p>", model=doc)
    paras = body_paragraphs(header)
    assert [p.getString() for p in paras] == ["Title", "Line"]
    for para in paras:
        style = fam.getByName(para.getPropertyValue("ParaStyleName"))
        assert int(para.getPropertyValue("ParaBottomMargin")) == int(
            style.getPropertyValue("ParaBottomMargin")
        ), para.getString()
    assert int(paras[0].getPropertyValue("ParaBottomMargin")) == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_header_ruby_base_with_tab_keeps_ruby(ctx: Any, doc: Any) -> None:
    """Header ruby with an inline tab in the base preserves both the tab and RubyText."""
    std = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    header = std.getPropertyValue("HeaderText")

    replace_xtext_with_html(header, "<p><ruby>漢\t字<rt>かんじ</rt></ruby></p>", model=doc)
    para = body_paragraphs(header)[0]
    assert para.getString() == "漢\t字"

    readings: list[str] = []
    enum = para.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if str(portion.getPropertyValue("TextPortionType") or "") == "Ruby":
            reading = portion.getPropertyValue("RubyText")
            if reading:
                readings.append(str(reading))
    assert "かんじ" in readings, readings


_PARA_ADJUST_CENTER = 3
_PARA_ADJUST_RIGHT = 1


@dataclass(frozen=True)
class _ParaLayout:
    adjust: int = _PARA_ADJUST_CENTER
    left: int = 1000
    top: int = 500
    bg: int = 0xFFEECC
    keep: bool = True
    num_style: str = "Numbering 123"


_DEFAULT_LAYOUT = _ParaLayout()
_ALT_LAYOUT = _ParaLayout(adjust=_PARA_ADJUST_RIGHT, left=2000, top=900, bg=0xCCDDEE, keep=False, num_style="")

_LIST_SNAPSHOT_PROPS = (
    "NumberingStyleName",
    "ListId",
    "NumberingLevel",
    "ParaIsNumberingRestart",
    "NumberingIsNumber",
    "ListLabelString",
)


def _list_para_snapshot(target: Any) -> list[tuple[Any, ...]]:
    return [
        (para.getString(), *(para.getPropertyValue(name) for name in _LIST_SNAPSHOT_PROPS))
        for para in body_paragraphs(target)
    ]


def _seed_formatted_paragraph(para: Any, style: str, layout: _ParaLayout = _DEFAULT_LAYOUT) -> None:
    para.setPropertyValue("ParaStyleName", style)
    set_para_props(
        para,
        {
            "ParaAdjust": layout.adjust,
            "ParaLeftMargin": layout.left,
            "ParaTopMargin": layout.top,
            "ParaKeepTogether": layout.keep,
        },
    )
    set_paragraph_background(para, layout.bg)
    if layout.num_style:
        para.setPropertyValue("NumberingStyleName", layout.num_style)


def _assert_paragraph_layout(
    para: Any,
    style: str,
    layout: _ParaLayout = _DEFAULT_LAYOUT,
    *,
    ctx_label: str = "",
) -> None:
    assert para.getPropertyValue("ParaStyleName") == style, f"{ctx_label}: style={para.getPropertyValue('ParaStyleName')!r}"
    assert int(para.getPropertyValue("ParaAdjust")) == layout.adjust, f"{ctx_label}: adjust={para.getPropertyValue('ParaAdjust')!r}"
    assert abs(int(para.getPropertyValue("ParaLeftMargin")) - layout.left) <= 5, f"{ctx_label}: left={para.getPropertyValue('ParaLeftMargin')!r}"
    assert abs(int(para.getPropertyValue("ParaTopMargin")) - layout.top) <= 5, f"{ctx_label}: top={para.getPropertyValue('ParaTopMargin')!r}"
    assert para.getPropertyValue("FillStyle").value == "SOLID", f"{ctx_label}: FillStyle={para.getPropertyValue('FillStyle')!r}"
    assert int(para.getPropertyValue("FillColor")) == layout.bg, f"{ctx_label}: FillColor={para.getPropertyValue('FillColor')!r}"
    assert bool(para.getPropertyValue("ParaKeepTogether")) is layout.keep, f"{ctx_label}: keep={para.getPropertyValue('ParaKeepTogether')!r}"
    assert numbering_style_name(para.getPropertyValue("NumberingStyleName")) == layout.num_style, (
        f"{ctx_label}: num={para.getPropertyValue('NumberingStyleName')!r}"
    )
    if layout.num_style:
        assert para.getPropertyValue("NumberingIsNumber") is True, (
            f"{ctx_label}: NumberingIsNumber={para.getPropertyValue('NumberingIsNumber')!r}"
        )
        assert para.getPropertyValue("ListLabelString"), (
            f"{ctx_label}: ListLabelString={para.getPropertyValue('ListLabelString')!r}"
        )


def _portion_runs(para: Any) -> list[tuple[str, float, str, str]]:
    runs: list[tuple[str, float, str, str]] = []
    for p in iter_elements(para.createEnumeration()):
        if p.getPropertyValue("TextPortionType") == "Text" and p.getString():
            runs.append((
                p.getString(),
                float(p.getPropertyValue("CharWeight")),
                p.getPropertyValue("CharPosture").value,
                str(p.getPropertyValue("HyperLinkURL") or ""),
            ))
    return runs


def _reset_target(doc: Any, location: str, lines: tuple[str, ...]) -> Any:
    body = doc.getText()
    body.setString("")
    if location == "body":
        target = body
    else:
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        body.insertTextContent(body.createTextCursor(), tbl, False)
        target = tbl.getCellByName("A1")
    cur = target.createTextCursor()
    for idx, line in enumerate(lines):
        if idx:
            target.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        target.insertString(cur, line, False)
    return target


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_inline_replace_keeps_paragraph_layout_and_list_uno(ctx: Any, doc: Any) -> None:
    """Inline search and anchor replaces keep direct paragraph layout, list, and style, with one-step Undo."""
    styles = ("Standard", "Text body", "Heading 1", "Title", "Quotations")
    cases = (
        ("two", "plain", "one plain three", "plain"),
        ("two", "<b>NEW</b>", "one NEW three", "bold"),
        ("two", "<i>new</i> words", "one new words three", "italic"),
        ("two", '<a href="https://example.com/">new</a>', "one new three", "link"),
        ("one two three", "<b>NEW</b>", "NEW", "whole_bold"),
    )
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()

    for location in ("body", "cell"):
        for style in styles:
            for old_text, content, expected_text, kind in cases:
                label = f"{location}/{style}/{kind}"
                target = _reset_target(doc, location, ("one two three",))
                para = body_paragraphs(target)[0]
                _seed_formatted_paragraph(para, style)
                _assert_paragraph_layout(para, style, ctx_label=f"{label} seed")
                before_runs = _portion_runs(para)
                style_weight = float(
                    doc.getStyleFamilies().getByName("ParagraphStyles").getByName(style).getPropertyValue("CharWeight")
                )
                undo_mgr.clear()

                res = tool.execute(tctx, target="search", old_content=old_text, content=content)
                assert res.get("status") == "ok", f"{label}: {res}"

                para = body_paragraphs(target)[0]
                assert para.getString() == expected_text, f"{label}: text={para.getString()!r}"
                _assert_paragraph_layout(para, style, ctx_label=label)

                runs = _portion_runs(para)
                if kind == "plain":
                    assert all(w == style_weight and pos == "NONE" and not url for _t, w, pos, url in runs), (
                        f"{label}: {runs}"
                    )
                elif kind == "bold":
                    assert any(t == "NEW" and w >= 150.0 for t, w, _pos, _url in runs), f"{label}: {runs}"
                    assert all(w == style_weight for t, w, _pos, _url in runs if t.strip() != "NEW"), (
                        f"{label}: {runs}"
                    )
                elif kind == "italic":
                    assert any(t == "new" and pos == "ITALIC" for t, _w, pos, _url in runs), f"{label}: {runs}"
                    assert any("words" in t and pos == "NONE" for t, _w, pos, _url in runs), f"{label}: {runs}"
                elif kind == "link":
                    assert any(t == "new" and url == "https://example.com/" for t, _w, _pos, url in runs), (
                        f"{label}: {runs}"
                    )
                elif kind == "whole_bold":
                    assert all(w >= 150.0 for _t, w, _pos, _url in runs), f"{label}: {runs}"

                undo_mgr.undo()
                para = body_paragraphs(target)[0]
                assert para.getString() == "one two three", f"{label} undo: text={para.getString()!r}"
                _assert_paragraph_layout(para, style, ctx_label=f"{label} undo")
                assert _portion_runs(para) == before_runs, f"{label} undo: {_portion_runs(para)} != {before_runs}"

        # Anchor replace inside one paragraph (plain and bold)
        for content, expected_text in (("plain", "one plain"), ("<b>NEW</b>", "one NEW")):
            label = f"{location}/anchor_one/{content}"
            target = _reset_target(doc, location, ("one two three",))
            _seed_formatted_paragraph(body_paragraphs(target)[0], "Heading 1")
            _assert_paragraph_layout(body_paragraphs(target)[0], "Heading 1", ctx_label=f"{label} seed")
            undo_mgr.clear()

            res = tool.execute(tctx, target="search", start_anchor="two", end_anchor="three", content=content)
            assert res.get("status") == "ok", f"{label}: {res}"
            para = body_paragraphs(target)[0]
            assert para.getString() == expected_text, f"{label}: text={para.getString()!r}"
            _assert_paragraph_layout(para, "Heading 1", ctx_label=label)

            undo_mgr.undo()
            para = body_paragraphs(target)[0]
            assert para.getString() == "one two three", f"{label} undo: text={para.getString()!r}"
            _assert_paragraph_layout(para, "Heading 1", ctx_label=f"{label} undo")

        # Anchor replace across two paragraphs keeps the first paragraph's layout and list
        for start_anchor, content, expected_text in (
            ("beta", "plain", "alpha plain delta"),
            ("beta", "<b>NEW</b>", "alpha NEW delta"),
            ("alpha", "plain", "plain delta"),
            ("alpha", "<b>NEW</b>", "NEW delta"),
        ):
            label = f"{location}/anchor_two/{start_anchor}/{content}"
            target = _reset_target(doc, location, ("alpha beta", "gamma delta"))
            p1, p2 = body_paragraphs(target)
            _seed_formatted_paragraph(p1, "Heading 1")
            _seed_formatted_paragraph(p2, "Text body", _ALT_LAYOUT)
            _assert_paragraph_layout(p1, "Heading 1", ctx_label=f"{label} seed p1")
            _assert_paragraph_layout(p2, "Text body", _ALT_LAYOUT, ctx_label=f"{label} seed p2")
            undo_mgr.clear()

            res = tool.execute(tctx, target="search", start_anchor=start_anchor, end_anchor="gamma", content=content)
            assert res.get("status") == "ok", f"{label}: {res}"
            paras = body_paragraphs(target)
            assert [p.getString() for p in paras] == [expected_text], f"{label}: {[p.getString() for p in paras]}"
            _assert_paragraph_layout(paras[0], "Heading 1", ctx_label=label)

            undo_mgr.undo()
            paras = body_paragraphs(target)
            assert [p.getString() for p in paras] == ["alpha beta", "gamma delta"], f"{label} undo"
            _assert_paragraph_layout(paras[0], "Heading 1", ctx_label=f"{label} undo p1")
            _assert_paragraph_layout(paras[1], "Text body", _ALT_LAYOUT, ctx_label=f"{label} undo p2")

    # Three-item list: replacing one word or the whole text of the middle nested/restarted item keeps all items' list state
    for old_text, expected_mid in (("middle", "item NEW two"), ("item middle two", "NEW")):
        label = f"body/list_mid/{old_text}"
        target = _reset_target(doc, "body", ("item one", "item middle two", "item three"))
        paras = body_paragraphs(target)
        for p in paras:
            p.setPropertyValue("NumberingStyleName", "Numbering 123")
        paras[1].setPropertyValue("NumberingLevel", 1)
        paras[1].setPropertyValue("ParaIsNumberingRestart", True)
        before = _list_para_snapshot(target)
        assert before[1][3] == 1 and before[1][4] is True and before[1][6], f"{label} seed: {before}"
        undo_mgr.clear()

        res = tool.execute(tctx, target="search", old_content=old_text, content="<b>NEW</b>")
        assert res.get("status") == "ok", f"{label}: {res}"
        after = _list_para_snapshot(target)
        assert [row[0] for row in after] == ["item one", expected_mid, "item three"], f"{label}: {after}"
        assert [row[1:] for row in after] == [row[1:] for row in before], f"{label}: {after} != {before}"

        undo_mgr.undo()
        assert _list_para_snapshot(target) == before, f"{label} undo"


def _select_paragraph(doc: Any, para: Any) -> None:
    cur = para.getText().createTextCursorByRange(para.getStart())
    cur.gotoEndOfParagraph(True)
    doc.getCurrentController().select(cur)


@native_test
@with_native_doc("writer", reuse=False)
def test_inline_replace_selected_paragraph_no_blank_line_uno(ctx: Any, doc: Any) -> None:
    """Rewriting a window-selected paragraph with inline HTML adds no blank paragraph and preserves format."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()
    target_text = "Please remedy this."
    contents = (
        ("bold", "<b>x</b>", "x", "bold"),
        ("bold_trail_ws", "<b>x</b> ", "x ", "bold"),
        ("link", '<a href="https://example.com/">x</a>', "x", "link"),
    )
    locations = (
        ("body_mid", "body", ("Before", target_text, "After"), 1),
        ("body_last", "body", ("Before", target_text), 1),
        ("cell", "cell", (target_text,), 0),
    )

    for loc_name, loc_kind, lines, para_idx in locations:
        for kind, content, expected_text, run_kind in contents:
            label = f"{loc_name}/{kind}"
            target = _reset_target(doc, loc_kind, lines)
            paras = body_paragraphs(target)
            _seed_formatted_paragraph(paras[para_idx], "Heading 1")
            _assert_paragraph_layout(paras[para_idx], "Heading 1", ctx_label=f"{label} seed")
            _select_paragraph(doc, paras[para_idx])
            undo_mgr.clear()

            res = tool.execute(tctx, target="search", old_content=target_text, content=content)
            assert res.get("status") == "ok", f"{label}: {res}"

            after = body_paragraphs(target)
            assert len(after) == len(lines), f"{label}: {[p.getString() for p in after]}"
            assert after[para_idx].getString() == expected_text, f"{label}: {after[para_idx].getString()!r}"
            _assert_paragraph_layout(after[para_idx], "Heading 1", ctx_label=label)
            runs = _portion_runs(after[para_idx])
            if run_kind == "bold":
                assert any(t == "x" and w >= 150.0 for t, w, _pos, _url in runs), f"{label}: {runs}"
            else:
                assert any(t == "x" and url == "https://example.com/" for t, _w, _pos, url in runs), (
                    f"{label}: {runs}"
                )

            undo_mgr.undo()
            assert [p.getString() for p in body_paragraphs(target)] == list(lines), f"{label} undo"

    # Floating picture added with nothing selected also leaves no blank paragraph.
    target = _reset_target(doc, "body", ("Before", target_text, "After"))
    doc.getCurrentController().select(target.getStart())
    with open(logo_32_path(), "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    pic_html = f'x<img src="data:image/png;base64,{b64}" align="right" width="32" height="32">'
    res = tool.execute(tctx, target="search", old_content=target_text, content=pic_html)
    assert res.get("status") == "ok", f"floating_pic: {res}"
    after = body_paragraphs(target)
    assert [p.getString() for p in after] == ["Before", "x", "After"], [p.getString() for p in after]
    assert doc.getGraphicObjects().getCount() == 1
    graphic = doc.getGraphicObjects().getByIndex(0)
    anchor_cur = target.createTextCursorByRange(graphic.getAnchor().getStart())
    anchor_cur.gotoStartOfParagraph(False)
    anchor_cur.gotoEndOfParagraph(True)
    assert anchor_cur.getString() == "x", anchor_cur.getString()

    # Recorded rewrite of this author's own tracked insertion empties the paragraph; Accept keeps no blank line.
    target = _reset_target(doc, "body", ("Before", "", "After"))
    doc.setPropertyValue("RecordChanges", True)
    try:
        target.insertString(body_paragraphs(target)[1].getStart(), target_text, False)
        _select_paragraph(doc, body_paragraphs(target)[1])
        res = tool.execute(tctx, target="search", old_content=target_text, content="<b>x</b>")
        assert res.get("status") == "ok", f"recording_own_insert: {res}"
        assert [p.getString() for p in body_paragraphs(target)] == ["Before", "x", "After"]
    finally:
        doc.setPropertyValue("RecordChanges", False)
    accept_all_changes(doc, ctx)
    assert [p.getString() for p in body_paragraphs(target)] == ["Before", "x", "After"]

    # Bold edit -> Undo (Writer selects the undone paragraph on default style) -> link edit keeps count and style.
    for loc_name, loc_kind, lines, para_idx in locations:
        label = f"undo_then_link/{loc_name}"
        target = _reset_target(doc, loc_kind, lines)
        orig_style = body_paragraphs(target)[para_idx].getPropertyValue("ParaStyleName")
        doc.getCurrentController().select(target.getStart())
        undo_mgr.clear()

        res = tool.execute(tctx, target="search", old_content=target_text, content=f"<b>{target_text}</b>")
        assert res.get("status") == "ok", f"{label} bold: {res}"
        undo_mgr.undo()

        sel = doc.getCurrentController().getSelection()
        assert sel.supportsService("com.sun.star.text.TextRanges"), f"{label} sel: {sel}"
        assert sel.getByIndex(0).getString() == target_text, f"{label} sel: {sel.getByIndex(0).getString()!r}"

        res = tool.execute(
            tctx,
            target="search",
            old_content=target_text,
            content='<a href="https://example.com/">x</a>',
        )
        assert res.get("status") == "ok", f"{label} link: {res}"

        after = body_paragraphs(target)
        assert len(after) == len(lines), f"{label}: {[p.getString() for p in after]}"
        assert after[para_idx].getString() == "x", f"{label}: {after[para_idx].getString()!r}"
        assert after[para_idx].getPropertyValue("ParaStyleName") == orig_style, (
            f"{label}: style={after[para_idx].getPropertyValue('ParaStyleName')!r}"
        )
        runs = _portion_runs(after[para_idx])
        assert any(t == "x" and url == "https://example.com/" for t, _w, _pos, url in runs), f"{label}: {runs}"


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_text_search_replace_keeps_header_text_boxes_uno(ctx: Any, doc: Any) -> None:
    """Replacing the lone paragraph of a header keeps its AT_PARAGRAPH text box, frame, logo, and pictures."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()
    undo_mgr = doc.getUndoManager()

    def _add_pic(text_obj: Any, where: Any, anchor_type: Any, name: str) -> None:
        pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        pic.GraphicURL = uno.systemPathToFileUrl(logo_32_path())
        pic.AnchorType = anchor_type
        text_obj.insertTextContent(where, pic, False)
        pic.setName(name)

    def _dp_names() -> list[str]:
        dp = doc.getDrawPage()
        return sorted(shape_name(dp.getByIndex(i)) for i in range(dp.getCount()))

    def _seed(kind: str) -> None:
        PageSetHeaderFooterText().execute(tctx, style="Standard", region="header", content="")
        header.setString("HeaderTok")
        if kind == "frame":
            frame = doc.createInstance("com.sun.star.text.TextFrame")
            frame.AnchorType = AT_PARAGRAPH
            frame.Width, frame.Height = 4000, 2000
            header.insertTextContent(header.getStart(), frame, False)
            frame.setName("HeaderBox")
            frame.getText().setString("Box text")
            _add_pic(frame.getText(), frame.getText().getEnd(), AS_CHARACTER, "BoxPic")
        elif kind == "textbox":
            shape = doc.createInstance("com.sun.star.drawing.CustomShape")
            shape.AnchorType = AT_PARAGRAPH
            shape.setSize(Size(4000, 2000))
            header.insertTextContent(header.getStart(), shape, False)
            shape.setName("HeaderTB")
            shape.setPropertyValue("TextBox", True)
            tb_text = shape.getPropertyValue("TextBoxContent").getText()
            tb_text.setString("TB text")
            _add_pic(tb_text, tb_text.getEnd(), AS_CHARACTER, "TBPic")
        else:
            _add_pic(header, header.getStart(), AT_PARAGRAPH, "HeaderLogo")

    cases = (
        ("frame", "<p>NewHdr</p>", "NewHdr"),
        ("frame", "<b>NewHdr</b>", "NewHdr"),
        ("frame", "<p></p>", ""),
        ("textbox", "<p>NewHdr</p>", "NewHdr"),
        ("textbox", "<b>NewHdr</b>", "NewHdr"),
        ("logo", "<p>NewHdr</p>", "NewHdr"),
    )
    for kind, content, expected_text in cases:
        _seed(kind)
        before_frames = tuple(doc.getTextFrames().getElementNames())
        before_dp = _dp_names()
        res = apply_tool.execute(tctx, target="search", old_content="HeaderTok", content=content)
        assert res.get("status") == "ok", (kind, content, res)
        assert header.getString() == expected_text, (kind, content, repr(header.getString()))
        assert tuple(doc.getTextFrames().getElementNames()) == before_frames, (kind, content)
        assert _dp_names() == before_dp, (kind, content, before_dp, _dp_names())
        undo_mgr.undo()
        assert header.getString() == "HeaderTok", (kind, content, "undo")
        assert tuple(doc.getTextFrames().getElementNames()) == before_frames, (kind, content, "undo frames")
        assert _dp_names() == before_dp, (kind, content, "undo dp")
        undo_mgr.redo()
        assert header.getString() == expected_text, (kind, content, "redo")
        assert tuple(doc.getTextFrames().getElementNames()) == before_frames, (kind, content, "redo frames")
        assert _dp_names() == before_dp, (kind, content, "redo dp")

    # A table replacing the lone paragraph also leaves no lost frame and no extra trailing paragraph.
    _seed("frame")
    res = apply_tool.execute(
        tctx, target="search", old_content="HeaderTok", content="<table><tr><td>A</td></tr></table>"
    )
    assert res.get("status") == "ok", res
    assert tuple(doc.getTextFrames().getElementNames()) == ("HeaderBox",)
    assert _dp_names() == ["BoxPic", "HeaderBox"]
    assert len(list(iter_elements(header.createEnumeration()))) == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_multi_para_header_and_plain_empty_replace_keep_frames_uno(ctx: Any, doc: Any) -> None:
    """Whole multi-paragraph header replaces and plain-text empty whole-text replaces keep AT_PARAGRAPH frames."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    body = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()
    undo_mgr = doc.getUndoManager()

    def _dp_names() -> list[str]:
        dp = doc.getDrawPage()
        return sorted(shape_name(dp.getByIndex(i)) for i in range(dp.getCount()))

    def _clear() -> None:
        header.setString("")
        body.setString("")
        for _pass in range(5):
            dp = doc.getDrawPage()
            if dp.getCount() == 0:
                break
            for idx in range(dp.getCount() - 1, -1, -1):
                dp.getByIndex(idx).dispose()

    def _seed(text_obj: Any, paras: tuple[str, ...], kind: str, anchor_para: int = 0) -> None:
        _clear()
        cur = text_obj.createTextCursor()
        for idx, line in enumerate(paras):
            if idx:
                text_obj.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            text_obj.insertString(cur, line, False)
        anchor = text_obj.createTextCursor()
        anchor.gotoStart(False)
        for _step in range(anchor_para):
            anchor.gotoNextParagraph(False)
        if kind == "frame":
            frame = doc.createInstance("com.sun.star.text.TextFrame")
            frame.AnchorType = AT_PARAGRAPH
            frame.Width, frame.Height = 4000, 2000
            text_obj.insertTextContent(anchor, frame, False)
            frame.setName("KeepBox")
            frame.getText().setString("Box text")
        elif kind == "textbox":
            shape = doc.createInstance("com.sun.star.drawing.CustomShape")
            shape.AnchorType = AT_PARAGRAPH
            shape.setSize(Size(4000, 2000))
            text_obj.insertTextContent(anchor, shape, False)
            shape.setName("KeepTB")
            shape.setPropertyValue("TextBox", True)
            shape.getPropertyValue("TextBoxContent").getText().setString("TB text")
        else:
            pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
            pic.GraphicURL = uno.systemPathToFileUrl(logo_32_path())
            pic.AnchorType = AT_PARAGRAPH
            text_obj.insertTextContent(anchor, pic, False)
            pic.setName("KeepLogo")

    # 1. Whole multi-paragraph header: HTML block, HTML inline, plain shrinking, and plain empty.
    # The frame's original paragraph still exists after the two-paragraph rewrite, so it is put back.
    for kind, anchor_para, content, expected, expect_moved in (
        ("frame", 0, "<p>New1</p><p>New2</p>", "New1\nNew2", False),
        ("textbox", 0, "<b>Inline</b>", "Inline", False),
        ("frame", 1, "New1", "New1", False),
        ("logo", 0, "", "", False),
    ):
        _seed(header, ("Hdr1", "Hdr2"), kind, anchor_para)
        before_dp = _dp_names()
        res = apply_tool.execute(tctx, target="search", old_content="Hdr1\nHdr2", content=content)
        assert res.get("status") == "ok", (kind, anchor_para, content, res)
        assert header.getString() == expected, (kind, anchor_para, content, repr(header.getString()))
        assert _dp_names() == before_dp, (kind, anchor_para, content, before_dp, _dp_names())
        warn_codes = [w.get("code") for w in res.get("warnings", [])]
        assert ("SHAPES_MOVED" in warn_codes) == expect_moved, (kind, content, warn_codes)
        if kind == "frame" and content == "<p>New1</p><p>New2</p>":
            box = doc.getTextFrames().getByName("KeepBox")
            anchor = box.getAnchor()
            cur = anchor.getText().createTextCursorByRange(anchor.getStart())
            cur.gotoStartOfParagraph(False)
            cur.gotoEndOfParagraph(True)
            assert cur.getString() == "New1", cur.getString()
        undo_mgr.undo()
        assert header.getString() == "Hdr1\nHdr2", (kind, anchor_para, content, "undo")
        assert _dp_names() == before_dp, (kind, anchor_para, content, "undo dp")
        undo_mgr.redo()
        assert header.getString() == expected, (kind, anchor_para, content, "redo")
        assert _dp_names() == before_dp, (kind, anchor_para, content, "redo dp")

    # 1b. Whole multi-paragraph header HTML: dropped picture wrapper deletes the picture, kept wrapper leaves one.
    _seed(header, ("Hdr1", "Hdr2"), "logo", 0)
    res = apply_tool.execute(tctx, target="search", old_content="Hdr1\nHdr2", content="<p>New1</p><p>New2</p>")
    assert res.get("status") == "ok" and _dp_names() == [], (res, _dp_names())
    undo_mgr.undo()
    assert _dp_names() == ["KeepLogo"], _dp_names()
    res = apply_tool.execute(
        tctx,
        target="search",
        old_content="Hdr1\nHdr2",
        content='<div><div id="KeepLogo"><img alt="" src=""/></div>New1</div><p>New2</p>',
    )
    assert res.get("status") == "ok" and _dp_names() == ["KeepLogo"], (res, _dp_names())

    # 2. Whole one-paragraph text: plain-text empty replacement in header and body keeps frame, style, and PageDescName.
    for where, text_obj, kind in (
        ("header", header, "frame"),
        ("header", header, "textbox"),
        ("body", body, "frame"),
        ("body", body, "logo"),
    ):
        _seed(text_obj, ("SoloTok",), kind)
        if where == "body" and kind == "frame":
            cur = body.createTextCursor()
            cur.gotoStart(False)
            cur.setPropertyValue("ParaStyleName", "Heading 1")
            cur.setPropertyValue("PageDescName", "First Page")
        before_dp = _dp_names()
        res = apply_tool.execute(tctx, target="search", old_content="SoloTok", content="")
        assert res.get("status") == "ok", (where, kind, res)
        assert text_obj.getString() == "", (where, kind, repr(text_obj.getString()))
        assert _dp_names() == before_dp, (where, kind, before_dp, _dp_names())
        if where == "body" and kind == "frame":
            cur = body.createTextCursor()
            cur.gotoStart(False)
            assert cur.getPropertyValue("ParaStyleName") == "Heading 1"
            assert cur.getPropertyValue("PageDescName") == "First Page"
        undo_mgr.undo()
        assert text_obj.getString() == "SoloTok", (where, kind, "undo")
        assert _dp_names() == before_dp, (where, kind, "undo dp")
        undo_mgr.redo()
        assert text_obj.getString() == "", (where, kind, "redo")
        assert _dp_names() == before_dp, (where, kind, "redo dp")

    # 3. Whole one-paragraph body ending in a footnote keeps the frame on plain empty replace.
    _seed(body, ("Solo",), "frame")
    fn = doc.createInstance("com.sun.star.text.Footnote")
    body.insertTextContent(body.getEnd(), fn, False)
    fn.getText().setString("note")
    res = apply_tool.execute(tctx, target="search", old_content="Solo1", content="")
    assert res.get("status") == "ok", res
    assert body.getString() == "" and _dp_names() == ["KeepBox"], (repr(body.getString()), _dp_names())
    assert doc.getFootnotes().getCount() == 0
    undo_mgr.undo()
    assert body.getString() == "Solo1" and _dp_names() == ["KeepBox"] and doc.getFootnotes().getCount() == 1

    # 4. Partial body multi-paragraph plain-text shrink keeps the anchored object on the surviving paragraph.
    _seed(body, ("Intro", "Mid1", "Mid2", "Mid3", "Tail"), "logo", anchor_para=2)
    res = apply_tool.execute(tctx, target="search", old_content="Mid1\nMid2\nMid3", content="Mid1\nMid3")
    assert res.get("status") == "ok", res
    assert body.getString() == "Intro\nMid1\nMid3\nTail"
    assert _dp_names() == ["KeepLogo"], _dp_names()

    # 5. Body with AT_PARAGRAPH + AT_CHARACTER frames: HTML read-edit-write keeps both once without crashing.
    get_tool = GetDocumentContent()
    _seed(body, ("Alpha one", "Beta two"), "frame", anchor_para=0)
    char_anchor = body.createTextCursor()
    char_anchor.gotoStart(False)
    char_anchor.gotoNextParagraph(False)
    char_anchor.goRight(4, False)
    char_frame = doc.createInstance("com.sun.star.text.TextFrame")
    char_frame.AnchorType = AT_CHARACTER
    char_frame.Width, char_frame.Height = 3000, 1500
    body.insertTextContent(char_anchor, char_frame, False)
    char_frame.setName("CharBox")
    char_frame.getText().setString("Char text")
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    edited_html = read["content"].replace("Alpha", "Gamma")
    res = apply_tool.execute(tctx, target="search", old_content="Alpha one\nBeta two", content=edited_html)
    assert res.get("status") == "ok", res
    assert body.getString() == "Gamma one\nBeta two", repr(body.getString())
    assert sorted(doc.getTextFrames().getElementNames()) == ["CharBox", "KeepBox"]
    assert _dp_names() == ["CharBox", "KeepBox"], _dp_names()
    undo_mgr.undo()
    assert body.getString() == "Alpha one\nBeta two"
    assert _dp_names() == ["CharBox", "KeepBox"], _dp_names()

    # 6. Two-paragraph body with AT_PARAGRAPH frame whose own text changes in HTML leaves one updated frame.
    _seed(body, ("Alpha one", "Beta two"), "frame", anchor_para=0)
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    edited_box_html = read["content"].replace("Box text", "Box CHANGED")
    res = apply_tool.execute(tctx, target="search", old_content="Alpha one\nBeta two", content=edited_box_html)
    assert res.get("status") == "ok", res
    assert tuple(doc.getTextFrames().getElementNames()) == ("KeepBox",), doc.getTextFrames().getElementNames()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"
    undo_mgr.undo()
    assert tuple(doc.getTextFrames().getElementNames()) == ("KeepBox",)
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text"

    # 6b. One-paragraph body with AT_PARAGRAPH frame whose own text changes in HTML leaves one updated frame.
    _seed(body, ("Solo",), "frame", anchor_para=0)
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    edited_box_html = read["content"].replace("Box text", "Box CHANGED")
    res = apply_tool.execute(tctx, target="search", old_content="Solo", content=edited_box_html)
    assert res.get("status") == "ok", res
    assert body.getString().count("Solo") == 1, repr(body.getString())
    assert tuple(doc.getTextFrames().getElementNames()) == ("KeepBox",), doc.getTextFrames().getElementNames()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"
    undo_mgr.undo()
    assert tuple(doc.getTextFrames().getElementNames()) == ("KeepBox",)
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text"
    assert body.getString() == "Solo"

    # 6c. Three-paragraph body replacing only the frame's paragraph with edited box text leaves one updated frame.
    _seed(body, ("Intro", "Solo", "Tail"), "frame", anchor_para=1)
    other_anchor = body.createTextCursor()
    other_anchor.gotoStart(False)
    other_anchor.gotoNextParagraph(False)
    other_frame = doc.createInstance("com.sun.star.text.TextFrame")
    other_frame.AnchorType = AT_PARAGRAPH
    other_frame.Width, other_frame.Height = 3000, 1500
    body.insertTextContent(other_anchor, other_frame, False)
    other_frame.setName("OtherBox")
    other_frame.getText().setString("Stay")
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    para_html = re.sub(r"<p\b[^>]*>Intro</p>\s*", "", read["content"])
    para_html = re.sub(r"\s*<p\b[^>]*>Tail</p>", "", para_html).strip()
    edited_para_html = para_html.replace("Box text", "Box CHANGED")
    res = apply_tool.execute(tctx, target="search", old_content="Solo", content=edited_para_html)
    assert res.get("status") == "ok", res
    assert sorted(doc.getTextFrames().getElementNames()) == ["KeepBox", "OtherBox"], doc.getTextFrames().getElementNames()
    assert _dp_names() == ["KeepBox", "OtherBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"
    assert doc.getTextFrames().getByName("OtherBox").getText().getString() == "Stay"
    undo_mgr.undo()
    assert sorted(doc.getTextFrames().getElementNames()) == ["KeepBox", "OtherBox"]
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text"
    assert doc.getTextFrames().getByName("OtherBox").getText().getString() == "Stay"
    assert body.getString() == "Intro\nSolo\nTail"
    undo_mgr.redo()
    assert _dp_names() == ["KeepBox", "OtherBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"

    # 6d. Same partial-body edit: AT_CHARACTER frame at paragraph start via search, and AT_PARAGRAPH via selection.
    _seed(body, ("Intro", "Solo", "Tail"), "frame", anchor_para=1)
    doc.getTextFrames().getByName("KeepBox").AnchorType = AT_CHARACTER
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    para_html = re.sub(r"<p\b[^>]*>Intro</p>\s*", "", read["content"])
    para_html = re.sub(r"\s*<p\b[^>]*>Tail</p>", "", para_html).strip()
    edited_para_html = para_html.replace("Box text", "Box CHANGED")
    res = apply_tool.execute(tctx, target="search", old_content="Solo", content=edited_para_html)
    assert res.get("status") == "ok", res
    assert _dp_names() == ["KeepBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"
    undo_mgr.undo()
    assert _dp_names() == ["KeepBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text"
    assert body.getString() == "Intro\nSolo\nTail"

    _seed(body, ("Intro", "Solo", "Tail"), "frame", anchor_para=1)
    read = get_tool.execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    para_html = re.sub(r"<p\b[^>]*>Intro</p>\s*", "", read["content"])
    para_html = re.sub(r"\s*<p\b[^>]*>Tail</p>", "", para_html).strip()
    edited_para_html = para_html.replace("Box text", "Box CHANGED")
    doc.getCurrentController().select(find_first(doc, "Solo"))
    res = apply_tool.execute(tctx, target="selection", content=edited_para_html)
    assert res.get("status") == "ok", res
    assert _dp_names() == ["KeepBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box CHANGED"
    undo_mgr.undo()
    assert _dp_names() == ["KeepBox"], _dp_names()
    assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text"
    assert body.getString() == "Intro\nSolo\nTail"

    # 6e. Track Changes on: rejecting a partial-body edited text box restores the original frame.
    for target in ("search", "selection"):
        _seed(body, ("Intro", "Solo", "Tail"), "frame", anchor_para=1)
        read = get_tool.execute(tctx, scope="full")
        assert read.get("status") == "ok", read
        para_html = re.sub(r"<p\b[^>]*>Intro</p>\s*", "", read["content"])
        para_html = re.sub(r"\s*<p\b[^>]*>Tail</p>", "", para_html).strip()
        edited_para_html = para_html.replace("Box text", "Box CHANGED")
        doc.setPropertyValue("RecordChanges", True)
        try:
            if target == "selection":
                doc.getCurrentController().select(find_first(doc, "Solo"))
                res = apply_tool.execute(tctx, target="selection", content=edited_para_html)
            else:
                res = apply_tool.execute(tctx, target="search", old_content="Solo", content=edited_para_html)
            assert res.get("status") == "ok", (target, res)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert _dp_names() == ["KeepBox"], (target, _dp_names())
        assert doc.getTextFrames().getByName("KeepBox").getText().getString() == "Box text", target
        assert body.getString() == "Intro\nSolo\nTail", (target, repr(body.getString()))

    # 7. Whole body holding a TextSection and AT_PARAGRAPH frame replaced with HTML returns ok (no crash).
    _seed(body, ("Aa", "Bb", "Cc"), "frame", anchor_para=0)
    sec_cur = body.createTextCursor()
    sec_cur.gotoStart(False)
    sec_cur.gotoNextParagraph(False)
    sec_cur.gotoEndOfParagraph(True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("MidSec")
    body.insertTextContent(sec_cur, sec, True)
    res = apply_tool.execute(tctx, target="search", old_content="Aa\nBb\nCc", content="<p>New</p>")
    assert res.get("status") == "ok", res
    assert body.getString() == "New", repr(body.getString())
    undo_mgr.undo()
    assert body.getString() == "Aa\nBb\nCc" and _dp_names() == ["KeepBox"]


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_body_search_replace_restores_shape_paragraph_uno(ctx: Any, doc: Any) -> None:
    """A whole-body HTML search replace puts an uncarried AT_PARAGRAPH shape back on its original paragraph."""
    reset_body(doc, ctx, "Intro paragraph.", "HOST shape paragraph here.", "Tail paragraph.")
    paras = body_paragraphs(doc.getText())
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[1].getStart(), shape, False)
    shape.setName("Callout1")
    shape.setString("Callout words")

    tctx = native_writer_tool_context(doc, ctx)
    wrote = ApplyDocumentContent().execute(
        tctx,
        target="search",
        start_anchor="Intro paragraph.",
        end_anchor="Tail paragraph.",
        content="<p>Intro paragraph.</p><p>HOSTx shape paragraph here.</p><p>Tail paragraph.</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == [
        "Intro paragraph.",
        "HOSTx shape paragraph here.",
        "Tail paragraph.",
    ]
    page = doc.getDrawPage()
    assert page.getCount() == 1
    kept = page.getByIndex(0)
    assert kept.getName() == "Callout1"
    anchor = kept.getAnchor()
    cur = anchor.getText().createTextCursorByRange(anchor.getStart())
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    assert cur.getString() == "HOSTx shape paragraph here.", cur.getString()
    assert not any(w.get("code") == "SHAPES_MOVED" for w in (wrote.get("warnings") or [])), wrote


def _anchor_paragraph_text(shape: Any) -> str:
    """Return the text of the paragraph *shape* is anchored to."""
    anchor = shape.getAnchor()
    cur = anchor.getText().createTextCursorByRange(anchor.getStart())
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    return cur.getString()


def _clear_draw_page(doc: Any) -> None:
    """Dispose leftover draw-page objects so the next case starts empty."""
    page = doc.getDrawPage()
    for idx in range(page.getCount() - 1, -1, -1):
        page.getByIndex(idx).dispose()


def _seed_body_anchor(doc: Any, ctx: Any, kind: str) -> Any:
    """Put an AT_PARAGRAPH drawing shape or text frame on ``HOST para.``."""
    _clear_draw_page(doc)
    reset_body(doc, ctx, "Intro para.", "HOST para.", "Tail para.")
    paras = body_paragraphs(doc.getText())
    if kind == "frame":
        obj = doc.createInstance("com.sun.star.text.TextFrame")
        obj.AnchorType = AT_PARAGRAPH
        obj.Width, obj.Height = 4000, 2000
        doc.getText().insertTextContent(paras[1].getStart(), obj, False)
        obj.setName("Box")
        obj.getText().setString("Box text")
        return obj
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[1].getStart(), shape, False)
    shape.setName("Box")
    shape.setString("Box text")
    return shape


def _rewrite_whole_body(doc: Any, ctx: Any, content: str) -> dict[str, Any]:
    """Replace the whole body through apply_content search from the first paragraph to the last."""
    texts = body_texts(doc.getText())
    return ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        start_anchor=texts[0],
        end_anchor=texts[-1],
        content=content,
    )


def _moved_warning(result: dict[str, Any]) -> bool:
    """True when the write reported ``SHAPES_MOVED``."""
    return any(w.get("code") == "SHAPES_MOVED" for w in (result.get("warnings") or []))


def _move_frame_wrapper_to_tail(html: str) -> str:
    """Move the exported Box wrapper so it sits with ``Tail para.``."""
    match = re.search(
        r"<!--Next 'div' is a draw:frame\. -->.*?clear:both[^>]*>[^<]*</div>",
        html,
        re.S,
    )
    assert match is not None, html
    wrapper = match.group(0)
    without = html.replace(wrapper, "", 1)
    assert "Tail para." in without, without
    return without.replace("Tail para.", wrapper + "Tail para.", 1)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_body_shape_follows_paragraph_text_uno(ctx: Any, doc: Any) -> None:
    """Whole-body rewrites keep uncarried shapes on the surviving host text, and carried frames follow their wrapper."""
    # Drawing shape: a prepended paragraph must not pull the box onto the old index.
    _seed_body_anchor(doc, ctx, "shape")
    wrote = _rewrite_whole_body(
        doc,
        ctx,
        "<p>NEW first.</p><p>Intro para.</p><p>HOST para.</p><p>Tail para.</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["NEW first.", "Intro para.", "HOST para.", "Tail para."]
    box = doc.getDrawPage().getByIndex(0)
    assert _anchor_paragraph_text(box) == "HOST para.", _anchor_paragraph_text(box)
    assert not _moved_warning(wrote), wrote
    undo_mgr = doc.getUndoManager()
    undo_mgr.undo()
    assert body_texts(doc.getText()) == ["Intro para.", "HOST para.", "Tail para."]
    assert _anchor_paragraph_text(doc.getDrawPage().getByIndex(0)) == "HOST para."
    undo_mgr.redo()
    assert _anchor_paragraph_text(doc.getDrawPage().getByIndex(0)) == "HOST para."

    # Drawing shape: delete the first paragraph and append one, so the count stays equal.
    _seed_body_anchor(doc, ctx, "shape")
    wrote = _rewrite_whole_body(
        doc,
        ctx,
        "<p>HOST para.</p><p>Tail para.</p><p>NEW last.</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["HOST para.", "Tail para.", "NEW last."]
    assert _anchor_paragraph_text(doc.getDrawPage().getByIndex(0)) == "HOST para."
    assert not _moved_warning(wrote), wrote

    # Drawing shape: the host paragraph is gone, so the write reports SHAPES_MOVED.
    _seed_body_anchor(doc, ctx, "shape")
    wrote = _rewrite_whole_body(doc, ctx, "<p>Intro para.</p><p>Tail para.</p>")
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["Intro para.", "Tail para."]
    assert _moved_warning(wrote), wrote

    # Text frame: read, prepend a paragraph, write the HTML back. The wrapper keeps HOST.
    _seed_body_anchor(doc, ctx, "frame")
    tctx = native_writer_tool_context(doc, ctx)
    read = GetDocumentContent().execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    wrote = _rewrite_whole_body(doc, ctx, "<p>NEW first.</p>" + read["content"])
    assert wrote.get("status") == "ok", wrote
    assert "HOST para." in body_texts(doc.getText())
    frame = doc.getTextFrames().getByName("Box")
    assert _anchor_paragraph_text(frame) == "HOST para.", _anchor_paragraph_text(frame)
    assert not _moved_warning(wrote), wrote

    # Text frame: moving the wrapper to Tail must leave the frame on Tail.
    _seed_body_anchor(doc, ctx, "frame")
    read = GetDocumentContent().execute(tctx, scope="full")
    assert read.get("status") == "ok", read
    wrote = _rewrite_whole_body(doc, ctx, _move_frame_wrapper_to_tail(read["content"]))
    assert wrote.get("status") == "ok", wrote
    frame = doc.getTextFrames().getByName("Box")
    assert _anchor_paragraph_text(frame) == "Tail para.", _anchor_paragraph_text(frame)
    assert not _moved_warning(wrote), wrote

    # Drawing shape on the first paragraph: a prepended line must keep the box on HOST.
    _clear_draw_page(doc)
    reset_body(doc, ctx, "HOST para.", "Mid para.", "Tail para.")
    paras = body_paragraphs(doc.getText())
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[0].getStart(), shape, False)
    shape.setName("Box")
    shape.setString("Box text")
    wrote = _rewrite_whole_body(
        doc,
        ctx,
        "<p>NEW first.</p><p>HOST para.</p><p>Mid para.</p><p>Tail para.</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == ["NEW first.", "HOST para.", "Mid para.", "Tail para."]
    assert _anchor_paragraph_text(doc.getDrawPage().getByIndex(0)) == "HOST para."
    assert not _moved_warning(wrote), wrote

    # One-line header: adding a line above keeps the frame on Acme Ltd and reports no move.
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    _clear_draw_page(doc)
    reset_body(doc, ctx, "")
    header.setString("Acme Ltd")
    header_paras = body_paragraphs(header)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.AnchorType = AT_PARAGRAPH
    frame.Width, frame.Height = 4000, 2000
    header.insertTextContent(header_paras[0].getStart(), frame, False)
    frame.setName("Box")
    frame.getText().setString("Box text")
    wrote = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="Acme Ltd",
        content="<p>Confidential</p><p>Acme Ltd</p>",
    )
    assert wrote.get("status") == "ok", wrote
    assert header.getString() == "Confidential\nAcme Ltd", repr(header.getString())
    assert _anchor_paragraph_text(doc.getTextFrames().getByName("Box")) == "Acme Ltd"
    assert not _moved_warning(wrote), wrote

    # PAGE_FRAME shape on a middle paragraph stays on HOST when only the last line is edited.
    _clear_draw_page(doc)
    filler = ["Line %d." % idx for idx in range(40)]
    reset_body(doc, ctx, "Intro para.", "HOST para.", *filler, "Tail para.")
    paras = body_paragraphs(doc.getText())
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(paras[1].getStart(), shape, False)
    shape.setName("Box")
    shape.setString("Box text")
    shape.setPropertyValue("VertOrient", VERT_ORIENT_NONE)
    shape.setPropertyValue("VertOrientRelation", PAGE_FRAME)
    shape.setPropertyValue("VertOrientPosition", 3000)
    html = "".join(
        "<p>%s</p>" % text
        for text in ["Intro para.", "HOST para.", *filler, "Tail edited."]
    )
    wrote = _rewrite_whole_body(doc, ctx, html)
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText())[-1] == "Tail edited."
    assert _anchor_paragraph_text(doc.getDrawPage().getByIndex(0)) == "HOST para."
    assert not _moved_warning(wrote), wrote


@native_test
@with_native_doc("writer")
def test_inline_search_html_replace_keeps_deleted_word_look_uno(ctx: Any, doc: Any) -> None:
    """Bolding a formatted word keeps its underline, italic, colour, size, font, highlight and small caps."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()
    text = doc.getText()

    def _seed(paragraph: str, span: str) -> None:
        reset_body(doc, ctx, paragraph)
        rng = find_first(doc, span)
        assert rng is not None, span
        apply_own_look(rng)
        undo_mgr.clear()

    # A word that is a run of its own, then the first and last word of a longer run.
    for paragraph, span, word in (
        ("Amount due: $500 today", "$500", "$500"),
        ("Amount due: five hundred today", "five hundred", "five"),
        ("Amount due: five hundred today", "five hundred", "hundred"),
    ):
        label = f"{span}/{word}"
        _seed(paragraph, span)
        before_amount = word_look(doc, "Amount")
        res = tool.execute(tctx, target="search", old_content=word, content=f"<b>{word}</b>")
        assert res.get("status") == "ok", f"{label}: {res}"
        assert text.getString() == paragraph, f"{label}: {text.getString()!r}"
        assert_kept_look(word_look(doc, word), bold=True, label=label)
        after_amount = word_look(doc, "Amount")
        assert after_amount["CharWeight"] == before_amount["CharWeight"], f"{label}: {after_amount}"
        assert int(after_amount["CharColor"]) == int(before_amount["CharColor"]), f"{label}: {after_amount}"
        assert int(after_amount["CharUnderline"]) == int(before_amount["CharUnderline"]), f"{label}: {after_amount}"
        undo_mgr.undo()
        assert text.getString() == paragraph, f"{label} undo: {text.getString()!r}"
        assert_kept_look(word_look(doc, word), bold=False, label=f"{label} undo")


@native_test
@with_native_doc("writer")
def test_inline_search_html_replace_markup_old_content_and_overrides_uno(ctx: Any, doc: Any) -> None:
    """HTML old_content does not restore bold; new HTML colour and weight win; a plain neighbour stays plain."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    reset_body(doc, ctx, "say two now")
    two = find_first(doc, "two")
    two.setPropertyValue("CharWeight", 150.0)
    two.setPropertyValue("CharColor", 0xFF0000)
    res = tool.execute(tctx, target="search", old_content="<b>two</b>", content="<i>two</i>")
    assert res.get("status") == "ok", res
    look = word_look(doc, "two")
    assert look["CharPosture"] == ITALIC, look
    assert float(look["CharWeight"]) == 100.0, look
    assert int(look["CharColor"]) == 0xFF0000, look

    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharColor", 0xFF0000)
    paid.setPropertyValue("CharUnderline", SINGLE)
    res = tool.execute(
        tctx,
        target="search",
        old_content="$500",
        content='<span style="color:#0000ff">$500</span>',
    )
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert int(paid.getPropertyValue("CharColor")) == 0x0000FF
    assert int(paid.getPropertyValue("CharUnderline")) == SINGLE

    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharWeight", 150.0)
    paid.setPropertyValue("CharColor", 0xFF0000)
    res = tool.execute(
        tctx,
        target="search",
        old_content="$500",
        content='<span style="font-weight:normal">$500</span>',
    )
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert float(paid.getPropertyValue("CharWeight")) == 100.0
    assert int(paid.getPropertyValue("CharColor")) == 0xFF0000

    reset_body(doc, ctx, "plain red next")
    red = find_first(doc, "red")
    red.setPropertyValue("CharColor", 0xFF0000)
    res = tool.execute(tctx, target="search", old_content="plain", content="<b>plain</b>")
    assert res.get("status") == "ok", res
    plain = find_first(doc, "plain")
    assert float(plain.getPropertyValue("CharWeight")) >= 150.0
    assert int(plain.getPropertyValue("CharColor")) != 0xFF0000
    assert text.getString() == "plain red next"
    assert int(find_first(doc, "red").getPropertyValue("CharColor")) == 0xFF0000
    assert float(find_first(doc, "red").getPropertyValue("CharWeight")) == 100.0


@native_test
@with_native_doc("writer")
def test_inline_search_html_replace_mixed_runs_and_tag_styles_uno(ctx: Any, doc: Any) -> None:
    """Mixed deleted runs follow the neighbours; nested tag styles keep both looks."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    # Keep this case first: reset_body keeps earlier character formatting, so a later
    # run can still see DejaVu Sans from a previous case even if the shaded word lost its font.
    # <strong> over a shaded word keeps the word's font.
    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharFontName", "DejaVu Sans")
    paid.setPropertyValue("CharShadingValue", 0)
    res = tool.execute(tctx, target="search", old_content="$500", content="<strong>$500</strong>")
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert paid.getPropertyValue("CharFontName") == "DejaVu Sans", paid.getPropertyValue("CharFontName")
    assert float(paid.getPropertyValue("CharWeight")) >= 150.0

    # Mixed deleted fonts keep the paragraph font the neighbours share.
    reset_body(doc, ctx, "The Seller shall pay now")
    para = find_first(doc, "The Seller shall pay now")
    para.setPropertyValue("CharFontName", "DejaVu Sans")
    para.setPropertyValue("CharHeight", 11.0)
    seller = find_first(doc, "Seller")
    seller.setPropertyValue("CharFontName", "Liberation Serif")
    res = tool.execute(tctx, target="search", old_content="Seller shall", content="<b>Buyer must</b>")
    assert res.get("status") == "ok", res
    buyer = find_first(doc, "Buyer must")
    assert buyer.getPropertyValue("CharFontName") == "DejaVu Sans", buyer.getPropertyValue("CharFontName")
    assert float(buyer.getPropertyValue("CharHeight")) == 11.0
    assert float(buyer.getPropertyValue("CharWeight")) >= 150.0

    # A phrase that is all red but only partly underlined stays red.
    reset_body(doc, ctx, "The Seller shall pay now")
    phrase = find_first(doc, "Seller shall")
    phrase.setPropertyValue("CharColor", 0xFF0000)
    find_first(doc, "Seller").setPropertyValue("CharUnderline", SINGLE)
    res = tool.execute(tctx, target="search", old_content="Seller shall", content="<b>Buyer must</b>")
    assert res.get("status") == "ok", res
    buyer = find_first(doc, "Buyer must")
    assert int(buyer.getPropertyValue("CharColor")) == 0xFF0000
    assert float(buyer.getPropertyValue("CharWeight")) >= 150.0

    # <strong> still bolds a word that is directly not bold.
    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharWeight", 100.0)
    paid.setPropertyValue("CharColor", 0xFF0000)
    res = tool.execute(tctx, target="search", old_content="$500", content="<strong>$500</strong>")
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert float(paid.getPropertyValue("CharWeight")) >= 150.0
    assert int(paid.getPropertyValue("CharColor")) == 0xFF0000

    # A new background replaces Word highlighting.
    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharHighlight", 0xFFFF00)
    res = tool.execute(
        tctx,
        target="search",
        old_content="$500",
        content='<span style="background-color:#00ff00">$500</span>',
    )
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    assert int(paid.getPropertyValue("CharBackColor")) == 0x00FF00
    highlight = int(paid.getPropertyValue("CharHighlight"))
    assert highlight in (-1, 0xFFFFFFFF), highlight

    reset_body(doc, ctx, "Amount due: $500 today")
    paid = find_first(doc, "$500")
    paid.setPropertyValue("CharHighlight", 0xFFFF00)
    res = tool.execute(
        tctx,
        target="search",
        old_content="$500",
        content='<span style="background-color:transparent">$500</span>',
    )
    assert res.get("status") == "ok", res
    paid = find_first(doc, "$500")
    highlight = int(paid.getPropertyValue("CharHighlight"))
    assert highlight in (-1, 0xFFFFFFFF), highlight

    # A regex needle with \[ is still plain text, so bold and underline stay.
    reset_body(doc, ctx, "Fill [Date] today")
    dated = find_first(doc, "[Date]")
    dated.setPropertyValue("CharWeight", 150.0)
    dated.setPropertyValue("CharUnderline", SINGLE)
    dated.setPropertyValue("CharPosture", ITALIC)
    res = tool.execute(
        tctx,
        target="search",
        old_content=r"\[Date\]",
        regex=True,
        content="<span>May 1</span>",
    )
    assert res.get("status") == "ok", res
    filled = find_first(doc, "May 1")
    assert float(filled.getPropertyValue("CharWeight")) >= 150.0
    assert int(filled.getPropertyValue("CharUnderline")) == SINGLE
    assert filled.getPropertyValue("CharPosture") == ITALIC

    # Tagged anchors do not restore the deleted run's bold.
    reset_body(doc, ctx, "say one two three now")
    span = find_first(doc, "one two three")
    span.setPropertyValue("CharWeight", 150.0)
    res = tool.execute(
        tctx,
        target="search",
        start_anchor="<b>one",
        end_anchor="three</b>",
        content="<i>uno</i>",
    )
    assert res.get("status") == "ok", res
    uno_word = find_first(doc, "uno")
    assert uno_word.getPropertyValue("CharPosture") == ITALIC
    assert float(uno_word.getPropertyValue("CharWeight")) == 100.0

    # A sentence in a character style keeps that style on text after a two-paragraph replace.
    styles = doc.getStyleFamilies().getByName("CharacterStyles")
    if not styles.hasByName("Defined"):
        style = doc.createInstance("com.sun.star.style.CharacterStyle")
        styles.insertByName("Defined", style)
    styles.getByName("Defined").setPropertyValue("CharPosture", ITALIC)
    reset_body(doc, ctx, "Pay the Net Amount now")
    sentence = find_first(doc, "Pay the Net Amount now")
    sentence.setPropertyValue("CharStyleName", "Defined")
    sentence.setPropertyValue("CharFontName", "DejaVu Sans")
    sentence.setPropertyValue("CharHeight", 11.0)
    res = tool.execute(
        tctx,
        target="search",
        old_content="Net Amount",
        content="<p><strong>One</strong></p><p>Two</p>",
    )
    assert res.get("status") == "ok", res
    two = find_first(doc, "Two")
    assert two.getPropertyValue("CharStyleName") == "Defined", two.getPropertyValue("CharStyleName")
    assert two.getPropertyValue("CharPosture") == ITALIC

    # A hand-set colour on a character style stays after <b>.
    styles.getByName("Defined").setPropertyValue("CharColor", 0x0000FF)
    reset_body(doc, ctx, "Net Amount")
    amount = find_first(doc, "Net Amount")
    amount.setPropertyValue("CharStyleName", "Defined")
    amount.setPropertyValue("CharColor", 0xFF0000)
    res = tool.execute(tctx, target="search", old_content="Net Amount", content="<b>Net Amount</b>")
    assert res.get("status") == "ok", res
    amount = find_first(doc, "Net Amount")
    assert int(amount.getPropertyValue("CharColor")) == 0xFF0000, amount.getPropertyValue("CharColor")

    # Nested <strong> and <em> keep both looks over a word that is directly not bold.
    for content in ("<strong><em>$700</em></strong>", "<em><strong>$700</strong></em>"):
        reset_body(doc, ctx, "Pay $700 now")
        paid = find_first(doc, "$700")
        paid.setPropertyValue("CharWeight", 100.0)
        paid.setPropertyValue("CharPosture", SLANT_NONE)
        res = tool.execute(tctx, target="search", old_content="$700", content=content)
        assert res.get("status") == "ok", f"{content}: {res}"
        paid = find_first(doc, "$700")
        assert float(paid.getPropertyValue("CharWeight")) >= 150.0, content
        assert paid.getPropertyValue("CharPosture") == ITALIC, content

    # A mixed complex-script weight does not drop the shared western bold.
    reset_body(doc, ctx, "Pay the Net Amount now")
    phrase = find_first(doc, "Net Amount")
    phrase.setPropertyValue("CharWeight", 150.0)
    find_first(doc, "Amount").setPropertyValue("CharWeightComplex", 150.0)
    res = tool.execute(tctx, target="search", old_content="Net Amount", content="<i>Net Amount</i>")
    assert res.get("status") == "ok", res
    kept = find_first(doc, "Net Amount")
    assert float(kept.getPropertyValue("CharWeight")) >= 150.0
    assert kept.getPropertyValue("CharPosture") == ITALIC

    # A mixed complex-script size does not drop the shared western size.
    reset_body(doc, ctx, "Pay the Net Amount now")
    phrase = find_first(doc, "Net Amount")
    phrase.setPropertyValue("CharHeight", 15.0)
    find_first(doc, "Amount").setPropertyValue("CharHeightComplex", 15.0)
    res = tool.execute(tctx, target="search", old_content="Net Amount", content="<b>Net Amount</b>")
    assert res.get("status") == "ok", res
    kept = find_first(doc, "Net Amount")
    assert float(kept.getPropertyValue("CharHeight")) == 15.0
    assert float(kept.getPropertyValue("CharWeight")) >= 150.0


@native_test
@with_native_doc("writer")
def test_inline_html_replace_undo_keeps_paragraph_font_and_size_uno(ctx: Any, doc: Any) -> None:
    """Undo of a partial inline HTML replace keeps whole-paragraph direct font and size."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    undo_mgr = doc.getUndoManager()
    text = doc.getText()

    for target in ("search", "selection"):
        reset_body(doc, ctx, "one two three")
        whole = find_first(doc, "one two three")
        whole.setPropertyValue("CharFontName", "DejaVu Sans")
        whole.setPropertyValue("CharHeight", 11.0)
        two = find_first(doc, "two")
        two.setPropertyValue("CharColor", 0xFF0000)
        two.setPropertyValue("CharUnderline", SINGLE)
        if target == "selection":
            doc.getCurrentController().select(two)
        undo_mgr.clear()

        if target == "search":
            res = tool.execute(tctx, target="search", old_content="two", content="<b>two</b>")
        else:
            res = tool.execute(tctx, target="selection", content="<b>two</b>")
        assert res.get("status") == "ok", f"{target}: {res}"
        assert text.getString() == "one two three"
        after_two = find_first(doc, "two")
        assert float(after_two.getPropertyValue("CharWeight")) >= 150.0, target
        assert int(after_two.getPropertyValue("CharColor")) == 0xFF0000, target
        assert int(after_two.getPropertyValue("CharUnderline")) == SINGLE, target

        undo_mgr.undo()
        assert text.getString() == "one two three", target
        for word in ("one", "two", "three"):
            rng = find_first(doc, word)
            assert rng.getPropertyValue("CharFontName") == "DejaVu Sans", f"{target}/{word}"
            assert float(rng.getPropertyValue("CharHeight")) == 11.0, f"{target}/{word}"
        undone_two = find_first(doc, "two")
        assert float(undone_two.getPropertyValue("CharWeight")) == 100.0, target
        assert int(undone_two.getPropertyValue("CharColor")) == 0xFF0000, target
        assert int(undone_two.getPropertyValue("CharUnderline")) == SINGLE, target

    # Clearing unwanted adjacent run formatting on the markers also keeps paragraph font across Undo.
    reset_body(doc, ctx, "one two three")
    whole = find_first(doc, "one two three")
    whole.setPropertyValue("CharFontName", "DejaVu Sans")
    whole.setPropertyValue("CharHeight", 11.0)
    one = find_first(doc, "one ")
    one.setPropertyValue("CharColor", 0xFF0000)
    one.setPropertyValue("CharStyleName", "Emphasis")
    undo_mgr.clear()

    res = tool.execute(tctx, target="search", old_content="two", content="<strong>two</strong>")
    assert res.get("status") == "ok", res
    after_two = find_first(doc, "two")
    assert float(after_two.getPropertyValue("CharWeight")) >= 150.0
    assert after_two.getPropertyValue("CharPosture") == SLANT_NONE
    assert int(after_two.getPropertyValue("CharColor")) != 0xFF0000

    undo_mgr.undo()
    for word in ("one", "two", "three"):
        rng = find_first(doc, word)
        assert rng.getPropertyValue("CharFontName") == "DejaVu Sans", word
        assert float(rng.getPropertyValue("CharHeight")) == 11.0, word

    # A word keeping Emphasis beside a red italic neighbour must clear the neighbour's colour from the markers.
    reset_body(doc, ctx, "one two three")
    whole = find_first(doc, "one two three")
    whole.setPropertyValue("CharFontName", "DejaVu Sans")
    whole.setPropertyValue("CharHeight", 11.0)
    one = find_first(doc, "one ")
    one.setPropertyValue("CharColor", 0xFF0000)
    one.setPropertyValue("CharPosture", ITALIC)
    find_first(doc, "two").setPropertyValue("CharStyleName", "Emphasis")
    undo_mgr.clear()

    res = tool.execute(tctx, target="search", old_content="two", content="<b>two</b>")
    assert res.get("status") == "ok", res
    after_two = find_first(doc, "two")
    assert after_two.getPropertyValue("CharStyleName") == "Emphasis"
    assert int(after_two.getPropertyValue("CharColor")) != 0xFF0000
    assert float(after_two.getPropertyValue("CharWeight")) >= 150.0

    undo_mgr.undo()
    for word in ("one", "two", "three"):
        rng = find_first(doc, word)
        assert rng.getPropertyValue("CharFontName") == "DejaVu Sans", word
        assert float(rng.getPropertyValue("CharHeight")) == 11.0, word


@native_test
@with_native_doc("writer")
def test_inline_html_replace_keeps_char_style_look_beside_direct_neighbour_uno(ctx: Any, doc: Any) -> None:
    """A replaced Emphasis word stays italic when the text after it has the same direct colour and is italic."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "two three")
    whole = find_first(doc, "two three")
    whole.setPropertyValue("CharFontName", "DejaVu Sans")
    whole.setPropertyValue("CharHeight", 11.0)
    three = find_first(doc, " three")
    three.setPropertyValue("CharColor", 0xFF0000)
    three.setPropertyValue("CharPosture", ITALIC)
    two = find_first(doc, "two")
    two.setPropertyValue("CharStyleName", "Emphasis")
    two.setPropertyValue("CharColor", 0xFF0000)

    res = tool.execute(tctx, target="search", old_content="two", content="<b>two</b>")
    assert res.get("status") == "ok", res
    after_two = find_first(doc, "two")
    assert after_two.getPropertyValue("CharStyleName") == "Emphasis"
    assert int(after_two.getPropertyValue("CharColor")) == 0xFF0000
    assert after_two.getPropertyValue("CharPosture") == ITALIC


@native_test
@with_native_doc("writer")
def test_inline_html_replace_keeps_char_style_and_superscript_uno(ctx: Any, doc: Any) -> None:
    """Partial inline HTML replace keeps Emphasis character style or superscript for search and selection."""
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    for target in ("search", "selection"):
        reset_body(doc, ctx, "one two three")
        two = find_first(doc, "two")
        two.setPropertyValue("CharStyleName", "Emphasis")
        if target == "selection":
            doc.getCurrentController().select(two)
            res = tool.execute(tctx, target="selection", content="<b>two</b>")
        else:
            res = tool.execute(tctx, target="search", old_content="two", content="<b>two</b>")
        assert res.get("status") == "ok", f"char_style/{target}: {res}"
        after_two = find_first(doc, "two")
        assert after_two.getPropertyValue("CharStyleName") == "Emphasis", target
        assert after_two.getPropertyValue("CharPosture") == ITALIC, target
        assert float(after_two.getPropertyValue("CharWeight")) >= 150.0, target

    # Tagged old_content drops the replaced word's Emphasis character style.
    reset_body(doc, ctx, "one two three")
    find_first(doc, "two").setPropertyValue("CharStyleName", "Emphasis")
    res = tool.execute(tctx, target="search", old_content="<em>two</em>", content="<b>two</b>")
    assert res.get("status") == "ok", res
    after_two = find_first(doc, "two")
    assert after_two.getPropertyValue("CharStyleName") == ""
    assert after_two.getPropertyValue("CharPosture") == SLANT_NONE
    assert float(after_two.getPropertyValue("CharWeight")) >= 150.0

    for target in ("search", "selection"):
        reset_body(doc, ctx, "x2 plus y")
        sup = find_first(doc, "2")
        sup.setPropertyValue("CharEscapement", 14000)
        sup.setPropertyValue("CharEscapementHeight", 58)
        if target == "selection":
            doc.getCurrentController().select(sup)
            res = tool.execute(tctx, target="selection", content="<b>2</b>")
        else:
            res = tool.execute(tctx, target="search", old_content="2", content="<b>2</b>")
        assert res.get("status") == "ok", f"super/{target}: {res}"
        after_sup = find_first(doc, "2")
        assert int(after_sup.getPropertyValue("CharEscapement")) == 14000, target
        assert int(after_sup.getPropertyValue("CharEscapementHeight")) == 58, target
        assert float(after_sup.getPropertyValue("CharWeight")) >= 150.0, target

    # Tagged old_content drops superscript; <sub> overrides superscript on plain old_content.
    reset_body(doc, ctx, "x2 plus y")
    sup = find_first(doc, "2")
    sup.setPropertyValue("CharEscapement", 14000)
    sup.setPropertyValue("CharEscapementHeight", 58)
    res = tool.execute(tctx, target="search", old_content="<sup>2</sup>", content="<b>2</b>")
    assert res.get("status") == "ok", res
    after_sup = find_first(doc, "2")
    assert int(after_sup.getPropertyValue("CharEscapement")) == 0
    assert float(after_sup.getPropertyValue("CharWeight")) >= 150.0

    reset_body(doc, ctx, "x2 plus y")
    sup = find_first(doc, "2")
    sup.setPropertyValue("CharEscapement", 14000)
    sup.setPropertyValue("CharEscapementHeight", 58)
    res = tool.execute(tctx, target="search", old_content="2", content="<sub>2</sub>")
    assert res.get("status") == "ok", res
    assert int(find_first(doc, "2").getPropertyValue("CharEscapement")) < 0

    # A plain word between two subscript runs must stay at baseline (CharAutoEscapement dropped with escapement).
    reset_body(doc, ctx, "one two three")
    for needle in ("one ", " three"):
        nbr = find_first(doc, needle)
        nbr.setPropertyValue("CharEscapement", -14000)
        nbr.setPropertyValue("CharEscapementHeight", 58)
    res = tool.execute(tctx, target="search", old_content="two", content="<b>two</b>")
    assert res.get("status") == "ok", res
    after_two = find_first(doc, "two")
    assert int(after_two.getPropertyValue("CharEscapement")) == 0
    assert float(after_two.getPropertyValue("CharWeight")) >= 150.0


def _docx_host_slice(html: str, old: str, new: str) -> str:
    """Return the host-paragraph slice of a two-paragraph read, with *old* replaced by *new*."""
    edited = html.replace(old, new)
    cut = edited.find("After paragraph")
    return edited[: edited.rfind("<p", 0, cut)] if cut >= 0 else edited


def _assert_docx_custom_box(doc: Any, name: str, text: str) -> Any:
    page = doc.getDrawPage()
    assert page.getCount() == 1, page.getCount()
    shape = page.getByIndex(0)
    assert shape.getName() == name, shape.getName()
    assert shape.getShapeType() == "com.sun.star.drawing.CustomShape", shape.getShapeType()
    assert shape.getPropertyValue("TextBox") is True
    assert shape.getPropertyValue("TextBoxContent").getText().getString() == text
    assert list(doc.getTextFrames().getElementNames()) == []
    return shape


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_docx_textbox_read_and_host_replace_uno(ctx: Any, doc: Any) -> None:
    """A TextFrame saved as .docx reopens as a CustomShape whose text full reads show, so host-paragraph HTML replaces keep the live box."""
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    for anchor in (AT_PARAGRAPH, AT_CHARACTER, AS_CHARACTER):
        reset_body(doc, ctx, "Before paragraph", "After paragraph")
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", anchor)
        frame.setSize(Size(4000, 1200))
        host = body_paragraphs(doc.getText())[0]
        if anchor == AS_CHARACTER:
            doc.getText().insertTextContent(host.getEnd(), frame, False)
        else:
            doc.getText().insertTextContent(host.getStart(), frame, False)
        frame.setName("MyBox")
        frame.getText().setString("Inside box")

        with reloaded_as_docx(ctx, doc) as rdoc:
            tctx = native_writer_tool_context(rdoc, ctx)
            undo_mgr = rdoc.getUndoManager()
            shape = _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
            anchor_value = shape.getPropertyValue("AnchorType").value
            read = get_tool.execute(tctx, scope="full")
            assert read.get("status") == "ok", (anchor, read)
            html = read["content"]
            assert 'id="MyBox"' in html and "Inside box" in html, (anchor, html)

            full = apply_tool.execute(
                tctx,
                target="full_document",
                content=html.replace("Before paragraph", "Replaced paragraph"),
            )
            assert full.get("status") == "ok", (anchor, full)
            assert rdoc.getText().getString() == "Replaced paragraph\nAfter paragraph"
            kept = _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
            assert kept.getPropertyValue("AnchorType").value == anchor_value
            undo_mgr.undo()
            assert rdoc.getText().getString() == "Before paragraph\nAfter paragraph"
            _assert_docx_custom_box(rdoc, "MyBox", "Inside box")

            html = get_tool.execute(tctx, scope="full")["content"]
            search = apply_tool.execute(
                tctx,
                target="search",
                old_content="Before paragraph",
                content=_docx_host_slice(html, "Before paragraph", "Replaced paragraph"),
            )
            assert search.get("status") == "ok", (anchor, search)
            assert rdoc.getText().getString() == "Replaced paragraph\nAfter paragraph"
            _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
            undo_mgr.undo()
            assert rdoc.getText().getString() == "Before paragraph\nAfter paragraph"
            _assert_docx_custom_box(rdoc, "MyBox", "Inside box")

            html = get_tool.execute(tctx, scope="full")["content"]
            edited_full = apply_tool.execute(
                tctx, target="full_document", content=html.replace("Inside box", "Edited box"),
            )
            assert edited_full.get("code") == "OBJECT_IN_REPLACE_RANGE", (anchor, edited_full)
            _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
            assert rdoc.getText().getString() == "Before paragraph\nAfter paragraph"

            edited_search = apply_tool.execute(
                tctx,
                target="search",
                old_content="Before paragraph",
                content=_docx_host_slice(html, "Inside box", "Edited box"),
            )
            assert edited_search.get("code") == "OBJECT_IN_REPLACE_RANGE", (anchor, edited_search)
            _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
            assert rdoc.getDrawPage().getCount() == 1
            assert rdoc.getText().getString() == "Before paragraph\nAfter paragraph"


def _insert_textbox_shape(doc: Any, xtext: Any, at: Any, name: str, text: str, anchor: Any) -> Any:
    """Insert a named CustomShape text box at *at* in *xtext*."""
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 1200))
    shape.setPropertyValue("AnchorType", anchor)
    xtext.insertTextContent(at, shape, False)
    shape.setName(name)
    shape.setPropertyValue("TextBox", True)
    shape.getPropertyValue("TextBoxContent").getText().setString(text)
    return shape


def _clear_frames_and_shapes(doc: Any) -> None:
    """Dispose leftover frames and draw-page objects so the next case starts empty."""
    frames = doc.getTextFrames()
    for name in list(frames.getElementNames()):
        frames.getByName(name).dispose()
    _clear_draw_page(doc)


def _shape_texts(doc: Any) -> list[tuple[str, str, str]]:
    page = doc.getDrawPage()
    out = []
    for idx in range(page.getCount()):
        shape = page.getByIndex(idx)
        kind = shape.getShapeType()
        if kind != "FrameShape" and shape.getPropertyValue("TextBox") is True:
            text = shape.getPropertyValue("TextBoxContent").getText().getString()
        else:
            text = shape.getString()
        out.append((shape.getName(), kind, text))
    return out


@native_test
@with_native_doc("writer", reuse=False)
def test_docx_textbox_edited_box_refused_uno(ctx: Any, doc: Any) -> None:
    """A host replace keeps a .docx text box; editing the box text is refused and leaves the CustomShape."""
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_CHARACTER)
    frame.setSize(Size(4000, 1200))
    host = body_paragraphs(doc.getText())[0]
    doc.getText().insertTextContent(host.getStart(), frame, False)
    frame.setName("MyBox")
    frame.getText().setString("Inside box")

    with reloaded_as_docx(ctx, doc) as rdoc:
        tctx = native_writer_tool_context(rdoc, ctx)
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
        html = GetDocumentContent().execute(tctx, scope="full")["content"]
        assert 'id="MyBox"' in html and "Inside box" in html, html
        kept = ApplyDocumentContent().execute(
            tctx, target="full_document", content=html.replace("Before paragraph", "Replaced paragraph"),
        )
        assert kept.get("status") == "ok", kept
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
        html = GetDocumentContent().execute(tctx, scope="full")["content"]
        refused = ApplyDocumentContent().execute(
            tctx, target="full_document", content=html.replace("Inside box", "Edited box"),
        )
        assert refused.get("code") == "OBJECT_IN_REPLACE_RANGE", refused
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")
        assert rdoc.getText().getString() == "Replaced paragraph\nAfter paragraph"


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_docx_textbox_repeated_names_and_heading_and_bold_uno(ctx: Any, doc: Any) -> None:
    """Repeated-name .docx boxes stay out of the read; a heading or bold-only box edit is refused."""
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()

    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    for idx, (para, text) in enumerate(zip(body_paragraphs(doc.getText()), ("Box one", "Box two"))):
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", AT_CHARACTER)
        frame.setSize(Size(4000, 1200))
        doc.getText().insertTextContent(para.getStart(), frame, False)
        frame.setName("DupBox%d" % idx)
        frame.getText().setString(text)
    with reloaded_as_docx(ctx, doc) as rdoc:
        tctx = native_writer_tool_context(rdoc, ctx)
        page = rdoc.getDrawPage()
        assert page.getCount() == 2, page.getCount()
        # Writer TextFrames cannot share a name; CustomShapes can, which is the .docx case.
        for idx in range(page.getCount()):
            page.getByIndex(idx).setName("Text Box 1")
        html = get_tool.execute(tctx, scope="full")["content"]
        assert "Box one" not in html and "Box two" not in html, html
        refused = apply_tool.execute(
            tctx, target="full_document", content=html.replace("Before paragraph", "Changed paragraph"),
        )
        assert refused.get("code") == "OBJECT_IN_REPLACE_RANGE", refused
        assert sorted(text for _name, _kind, text in _shape_texts(rdoc)) == ["Box one", "Box two"]
        html = get_tool.execute(tctx, scope="full")["content"]
        edited = apply_tool.execute(
            tctx,
            target="search",
            old_content="Before paragraph",
            content=_docx_host_slice(html, "Before paragraph", "Changed paragraph"),
        )
        assert edited.get("code") == "OBJECT_IN_REPLACE_RANGE", edited
        assert sorted(text for _name, _kind, text in _shape_texts(rdoc)) == ["Box one", "Box two"]

    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_CHARACTER)
    frame.setSize(Size(4000, 1200))
    host = body_paragraphs(doc.getText())[0]
    doc.getText().insertTextContent(host.getStart(), frame, False)
    frame.setName("MyBox")
    frame.getText().setString("Inside box")
    body_paragraphs(frame.getText())[0].setPropertyValue("ParaStyleName", "Heading 1")
    with reloaded_as_docx(ctx, doc) as rdoc:
        tctx = native_writer_tool_context(rdoc, ctx)
        html = get_tool.execute(tctx, scope="full")["content"]
        kept = apply_tool.execute(
            tctx, target="full_document", content=html.replace("Before paragraph", "Changed paragraph"),
        )
        assert kept.get("status") == "ok", kept
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")

        html = get_tool.execute(tctx, scope="full")["content"]
        bold = apply_tool.execute(
            tctx, target="full_document", content=html.replace("Inside box", "<b>Inside box</b>"),
        )
        assert bold.get("code") == "OBJECT_IN_REPLACE_RANGE", bold
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")

        rdoc.setPropertyValue("RecordChanges", True)
        recorded = apply_tool.execute(
            tctx, target="full_document", content=html.replace("Inside box", "<b>Inside box</b>"),
        )
        assert recorded.get("code") == "OBJECT_IN_REPLACE_RANGE", recorded
        rdoc.setPropertyValue("RecordChanges", False)
        _assert_docx_custom_box(rdoc, "MyBox", "Inside box")


@native_test
@with_native_doc("writer")
def test_at_paragraph_textbox_content_control_host_search_keeps_shape_uno(ctx: Any, doc: Any) -> None:
    """An unchanged AT_PARAGRAPH text box that holds a content control survives a host HTML search replace."""
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    host = body_paragraphs(doc.getText())[0]
    shape = _insert_textbox_shape(doc, doc.getText(), host.getStart(), "MyBox", "Inside box", AT_PARAGRAPH)
    box_text = shape.getPropertyValue("TextBoxContent").getText()
    cursor = box_text.createTextCursor()
    cursor.gotoEnd(True)
    box_text.insertTextContent(cursor, doc.createInstance("com.sun.star.text.ContentControl"), True)

    tctx = native_writer_tool_context(doc, ctx)
    html = GetDocumentContent().execute(tctx, scope="full")["content"]
    assert 'id="MyBox"' in html, html
    search = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Before paragraph",
        content=_docx_host_slice(html, "Before paragraph", "Changed paragraph"),
    )
    assert search.get("status") == "ok", search
    assert doc.getText().getString() == "Changed paragraph\nAfter paragraph"
    kept = doc.getDrawPage().getByIndex(0)
    assert kept.getName() == "MyBox", kept.getName()
    assert kept.getShapeType() == "com.sun.star.drawing.CustomShape", kept.getShapeType()
    assert kept.getPropertyValue("TextBox") is True
    assert kept.getPropertyValue("AnchorType").value == "AT_PARAGRAPH"
    assert "Inside box" in kept.getPropertyValue("TextBoxContent").getText().getString()


@native_test
@with_native_doc("writer")
def test_custom_shape_read_omit_and_host_replace_uno(ctx: Any, doc: Any) -> None:
    """Unnamed, repeated-name, and nested custom shapes stay out of the read; host edits keep the live objects."""
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    _clear_frames_and_shapes(doc)
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    host = body_paragraphs(doc.getText())[0]
    unnamed = _insert_textbox_shape(doc, doc.getText(), host.getStart(), "", "In shape", AT_PARAGRAPH)
    unnamed.setName("")
    html = get_tool.execute(tctx, scope="full")["content"]
    assert "In shape" not in html, html
    search = apply_tool.execute(
        tctx,
        target="search",
        old_content="Before paragraph",
        content=_docx_host_slice(html, "Before paragraph", "Changed paragraph"),
    )
    assert search.get("status") == "ok", search
    assert doc.getDrawPage().getCount() == 1, _shape_texts(doc)
    assert _shape_texts(doc)[0][2] == "In shape"
    assert list(doc.getTextFrames().getElementNames()) == []

    _clear_frames_and_shapes(doc)
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    host = body_paragraphs(doc.getText())[0]
    _insert_textbox_shape(doc, doc.getText(), host.getStart(), "Shape1", "One", AT_PARAGRAPH)
    _insert_textbox_shape(doc, doc.getText(), host.getStart(), "Shape1", "Two", AT_PARAGRAPH)
    html = get_tool.execute(tctx, scope="full")["content"]
    assert "One" not in html and "Two" not in html, html
    search = apply_tool.execute(
        tctx,
        target="search",
        old_content="Before paragraph",
        content=_docx_host_slice(html, "Before paragraph", "Changed paragraph"),
    )
    assert search.get("status") == "ok", search
    texts = sorted(text for _name, kind, text in _shape_texts(doc) if kind == "com.sun.star.drawing.CustomShape")
    assert texts == ["One", "Two"], _shape_texts(doc)
    assert list(doc.getTextFrames().getElementNames()) == []

    _clear_frames_and_shapes(doc)
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    host = body_paragraphs(doc.getText())[0]
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(4000, 2000))
    doc.getText().insertTextContent(host.getStart(), frame, False)
    frame.setName("Outer")
    frame.getText().setString("Frame text")
    frame.setPropertyValue("BackColor", 0xFFCC00)
    inner_host = body_paragraphs(frame.getText())[0]
    _insert_textbox_shape(doc, frame.getText(), inner_host.getEnd(), "InnerShape", "Shape text", AS_CHARACTER)
    html = get_tool.execute(tctx, scope="full")["content"]
    assert "Frame text" in html, html
    kept = apply_tool.execute(
        tctx, target="full_document", content=html.replace("Before paragraph", "Changed paragraph"),
    )
    assert kept.get("status") == "ok", kept
    frames = doc.getTextFrames()
    assert frames.hasByName("Outer")
    assert int(frames.getByName("Outer").getPropertyValue("BackColor")) == 0xFFCC00
    assert any(name == "InnerShape" for name, _kind, _text in _shape_texts(doc)), _shape_texts(doc)

    _clear_frames_and_shapes(doc)
    reset_body(doc, ctx, "Before paragraph", "After paragraph")
    other = body_paragraphs(doc.getText())[1]
    _insert_textbox_shape(doc, doc.getText(), other.getStart(), "Shape1", "Local", AT_CHARACTER)
    box = (
        '<div class="graphic-fr1" id="Shape1"><!--Next \'div\' was a \'draw:text-box\'.-->'
        "<div><p>Pasted</p></div></div>"
    )
    allowed = apply_tool.execute(
        tctx,
        target="search",
        old_content="Before paragraph",
        content="<p>%sChanged paragraph</p>" % box,
    )
    assert allowed.get("status") == "ok", allowed
    assert any(name == "Shape1" and text == "Local" for name, _kind, text in _shape_texts(doc)), _shape_texts(doc)


@native_test
@with_native_doc("writer")
def test_replace_single_range_untracked_preserves_table_name_uno(ctx: Any, doc: Any) -> None:
    """Untracked replace_single_range_with_content keeps the replaced table's name."""
    reset_body(doc, ctx, "Intro", "Before", "After", "Outro")
    text = doc.getText()
    anchor = find_first(doc, "After")
    insert_named_table(doc, "ContractPrices", 1, 1, {"A1": "Old"}, at=anchor.getStart())
    rng = text.createTextCursorByRange(find_first(doc, "Before").getStart())
    rng.gotoRange(find_first(doc, "After").getEnd(), True)
    replace_single_range_with_content(
        doc,
        rng,
        "<p>Before</p><table><tr><td>New</td></tr></table><p>After</p>",
        ctx,
    )
    tables = doc.getTextTables()
    assert tables.hasByName("ContractPrices"), list(tables.getElementNames())
    assert tables.getByName("ContractPrices").getCellByName("A1").getString() == "New"

    # Partial-paragraph range calls clear_or_strike before import, so old names must be captured first.
    reset_body(doc, ctx, "Intro", "Before", "After", "Outro")
    text = doc.getText()
    anchor = find_first(doc, "After")
    insert_named_table(doc, "ContractPrices", 1, 1, {"A1": "Old"}, at=anchor.getStart())
    partial = text.createTextCursorByRange(find_first(doc, "fore").getStart())
    partial.gotoRange(find_first(doc, "Aft").getEnd(), True)
    replace_single_range_with_content(
        doc,
        partial,
        "<p>X</p><table><tr><td>New</td></tr></table><p>Y</p>",
        ctx,
    )
    tables = doc.getTextTables()
    assert tables.hasByName("ContractPrices"), list(tables.getElementNames())
    assert tables.getByName("ContractPrices").getCellByName("A1").getString() == "New"
    assert body_texts(text) == ["Intro", "BeX", "Yer", "Outro"]
