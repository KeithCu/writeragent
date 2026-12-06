# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Applying a paragraph style via apply_style must not wipe DIRECT
# character emphasis (color/bold/highlight) already set on the target text. Default
# clear_direct is style_props: house font/size win, bold/italic/colour stay. The
# helper captures Char* that differ from the old style default and restores
# everything except STYLE_GOVERNED_CHAR_PROPERTIES (font name/size).
import uno  # noqa: F401

from plugin.testing_runner import native_test
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.style_apply import ApplyStyle
from plugin.writer.styles import StyleUpdate
from plugin.tests.testing_utils import (
    TestingFactory,
    with_native_doc,
)

_HOUSE_FONT = "Liberation Sans"
_DIRECT_FONT = "Times New Roman"


@native_test
@with_native_doc("writer")
def test_apply_paragraph_style_preserves_direct_char_format_uno(ctx, doc):
    """Applying a PARAGRAPH style must not wipe DIRECT character formatting
    (color/bold) already set on the text."""
    text = doc.getText()

    # 1) insert text
    insert_cur = text.createTextCursor()
    text.insertString(insert_cur, "Important contract clause.", False)

    # 2) apply DIRECT character formatting over the whole text
    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharColor", 0xFF0000)   # red
    fmt.setPropertyValue("CharWeight", 150.0)     # com.sun.star.awt.FontWeight.BOLD

    # sanity: the direct formatting was actually applied
    assert int(fmt.getPropertyValue("CharColor")) == 0xFF0000
    assert fmt.getPropertyValue("CharWeight") == 150.0

    # 3) apply a PARAGRAPH style via the tool (target = whole document)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles", target="full_document",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"

    # 4) EXPECTED: the direct character formatting survives the paragraph style
    chk = text.createTextCursorByRange(text.getStart())
    chk.gotoEnd(True)
    assert int(chk.getPropertyValue("CharColor")) == 0xFF0000, \
        "apply_style wiped the direct character COLOR"
    assert chk.getPropertyValue("CharWeight") == 150.0, \
        "apply_style wiped the direct character BOLD"


@native_test
@with_native_doc("writer")
def test_apply_paragraph_style_via_search_preserves_whole_paragraph_uno(ctx, doc):
    """When a PARAGRAPH style is applied with target='search' matching only a SUBSTRING,
    the style still resets the WHOLE paragraph's direct char formatting. The capture
    therefore covers the whole paragraph, not just the matched range, so direct
    formatting OUTSIDE the match survives too."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Result figures by a judge final.", False)

    # whole paragraph red + bold (direct)
    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharColor", 0xFF0000)
    fmt.setPropertyValue("CharWeight", 150.0)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    # search matches ONLY a substring in the middle of the paragraph
    res = ApplyStyle().execute(
        tool_ctx, style="Quotations", family="ParagraphStyles",
        target="search", old_content="by a judge",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"

    # check a portion OUTSIDE the matched range ("Result", the first word): it must
    # keep red+bold, which fails if only the matched "by a judge" is captured.
    lead = text.createTextCursorByRange(text.getStart())
    lead.goRight(6, True)  # "Result"
    assert int(lead.getPropertyValue("CharColor")) == 0xFF0000, \
        "direct COLOR lost outside the matched range"
    assert lead.getPropertyValue("CharWeight") == 150.0, \
        "direct BOLD lost outside the matched range"


@native_test
@with_native_doc("writer")
def test_apply_paragraph_style_preserves_char_back_color_uno(ctx, doc):
    """Direct highlight (CharBackColor) must survive a paragraph style change."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Highlighted clause text.", False)

    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharBackColor", 0xFFFF00)  # yellow highlight

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Quotations", family="ParagraphStyles", target="full_document",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"

    chk = text.createTextCursorByRange(text.getStart())
    chk.gotoEnd(True)
    assert int(chk.getPropertyValue("CharBackColor")) == 0xFFFF00, \
        "apply_style wiped the direct highlight (CharBackColor)"


@native_test
@with_native_doc("writer")
def test_apply_paragraph_style_preserves_applied_character_style_uno(ctx, doc):
    """An applied character style (CharStyleName) should survive paragraph style change."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Emphasized legal term.", False)

    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharStyleName", "Emphasis")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Heading 2", family="ParagraphStyles", target="full_document",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"

    chk = text.createTextCursorByRange(text.getStart())
    chk.gotoEnd(True)
    assert chk.getPropertyValue("CharStyleName") == "Emphasis", \
        "apply_style wiped the applied character style"


@native_test
@with_native_doc("writer")
def test_apply_paragraph_style_multi_paragraph_selection_uno(ctx, doc):
    """Direct formatting in both paragraphs must survive when style applies to a two-para span."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "First paragraph here.", False)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    text.insertString(cur, "Second paragraph here.", False)

    for start_offset in (0, len("First paragraph here.") + 1):
        fmt = text.createTextCursor()
        fmt.gotoStart(False)
        fmt.goRight(start_offset, False)
        fmt.goRight(21 if start_offset == 0 else 22, True)
        fmt.setPropertyValue("CharColor", 0xFF0000)

    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    # Simulate selection spanning both paragraphs via full_document (same capture path).
    res = ApplyStyle().execute(
        tool_ctx, style="Text body", family="ParagraphStyles", target="full_document",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"

    p1 = text.createTextCursor()
    p1.gotoStart(False)
    p1.goRight(5, True)
    assert int(p1.getPropertyValue("CharColor")) == 0xFF0000, \
        "direct COLOR lost in first paragraph"

    p2 = text.createTextCursor()
    p2.gotoStart(False)
    p2.goRight(len("First paragraph here.") + 1 + 6, True)
    assert int(p2.getPropertyValue("CharColor")) == 0xFF0000, \
        "direct COLOR lost in second paragraph"


@native_test
@with_native_doc("writer")
def test_apply_style_default_shows_house_font_keeps_bold_uno(ctx, doc):
    """Lawyer path: Times + bold → update Standard house font → apply Standard with
    no clear_direct arg → house font shows, bold survives. Small models must not
    need a retry-with-style_props dance."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Lawyer clause in Times.", False)

    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharFontName", _DIRECT_FONT)
    fmt.setPropertyValue("CharWeight", 150.0)
    assert fmt.getPropertyValue("CharFontName") == _DIRECT_FONT
    assert fmt.getPropertyValue("CharWeight") == 150.0

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    upd = StyleUpdate().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        property_updates={"CharFontName": _HOUSE_FONT},
    )
    assert upd.get("status") == "ok", upd

    res = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        target="search", old_content="Lawyer clause in Times.",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"
    assert "hint" not in res
    assert res.get("removed_char_overrides", {}).get("CharFontName") == _DIRECT_FONT

    chk = text.createTextCursorByRange(text.getStart())
    chk.gotoEnd(True)
    assert chk.getPropertyValue("CharFontName") == _HOUSE_FONT, (
        "default apply_style left the direct font standing (house font should win): %r"
        % chk.getPropertyValue("CharFontName"))
    assert chk.getPropertyValue("CharWeight") == 150.0, (
        "default apply_style wiped bold; style_props must keep emphasis")


@native_test
@with_native_doc("writer")
def test_apply_style_explicit_none_keeps_direct_font_uno(ctx, doc):
    """clear_direct='none' is the opt-in that still masks Times over the house font."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Keep Times on this clause.", False)

    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    fmt.setPropertyValue("CharFontName", _DIRECT_FONT)
    fmt.setPropertyValue("CharWeight", 150.0)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    upd = StyleUpdate().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        property_updates={"CharFontName": _HOUSE_FONT},
    )
    assert upd.get("status") == "ok", upd

    res = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        target="search", old_content="Keep Times on this clause.",
        clear_direct="none",
        all_matches=False,
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"
    assert "hint" not in res
    assert res.get("preserved_char_overrides", {}).get("CharFontName") == _DIRECT_FONT

    chk = text.createTextCursorByRange(text.getStart())
    chk.gotoEnd(True)
    assert chk.getPropertyValue("CharFontName") == _DIRECT_FONT, (
        "explicit none must keep the direct font, got %r" % chk.getPropertyValue("CharFontName"))
    assert chk.getPropertyValue("CharWeight") == 150.0


@native_test
@with_native_doc("writer")
def test_apply_style_returns_structured_fields_uno(ctx, doc):
    """apply_style returns target/applied; matched=True only when target='search'."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Mark this clause.", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    res = ApplyStyle().execute(tool_ctx, style="Standard", family="ParagraphStyles", target="full_document", all_matches=False, clear_direct='style_props')
    assert res.get("status") == "ok", res
    assert res.get("applied") is True, res
    assert res.get("target") == "full_document", res
    assert "matched" not in res, res  # full_document is not a search

    res2 = ApplyStyle().execute(tool_ctx, style="Standard", family="ParagraphStyles", target="search", old_content="Mark this clause.", all_matches=False, clear_direct='style_props')
    assert res2.get("status") == "ok", res2
    assert res2.get("target") == "search", res2
    assert res2.get("matched") is True, res2


@native_test
@with_native_doc("writer")
def test_apply_style_search_miss_reports_not_matched_uno(ctx, doc):
    """A target='search' miss returns an error carrying matched=False / applied!=True
    (no silent ok), consistent with apply_content's no-match."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Some clause text.", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        target="search", old_content="NOT-PRESENT-XYZ",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "error", res
    assert res.get("matched") is False, res
    assert res.get("applied") is not True, res


@native_test
@with_native_doc("writer")
def test_apply_style_preserve_italic_char_posture_uno(ctx, doc):
    """Direct italic (FontSlant enum) preserved with clear_direct='none', reported as int 2."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Italic contract clause.", False)

    fmt = text.createTextCursorByRange(text.getStart())
    fmt.gotoEnd(True)
    slant = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")
    fmt.setPropertyValue("CharPosture", slant)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        target="search", old_content="Italic contract clause.",
        clear_direct="none",
        all_matches=False,
    )
    assert res.get("status") == "ok", f"apply_style failed: {res}"
    assert res.get("preserved_char_overrides", {}).get("CharPosture") == 2


@native_test
@with_native_doc("writer")
def test_apply_style_full_document_keeps_cell_formatting_uno(ctx, doc):
    """apply_style captures and preserves direct formatting inside table cells and nested tables."""
    text = doc.getText()
    text.setString("")
    body_cur = text.createTextCursor()
    text.insertString(body_cur, "Before", False)
    text.insertControlCharacter(body_cur, 0, False)
    tbl_anchor = body_cur.getStart()
    text.insertString(body_cur, "After table", False)

    def _format_cell(cell, content):
        cell.setString(content)
        cur = cell.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("CharWeight", 150.0)
        cur.setPropertyValue("CharColor", 0xFF0000)
        cur.setPropertyValue("CharFontName", _DIRECT_FONT)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    text.insertTextContent(tbl_anchor, tbl, False)
    _format_cell(tbl.getCellByName("A1"), "Outer bold red mono")

    host = tbl.getCellByName("B1")
    host.setString("")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host.insertTextContent(host.getEnd(), nested, False)
    _format_cell(nested.getCellByName("A1"), "Nested bold red mono")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res_none = ApplyStyle().execute(
        tool_ctx, style="Quotations", family="ParagraphStyles",
        target="full_document", clear_direct="none",
        all_matches=False,
    )
    assert res_none.get("status") == "ok", res_none
    assert res_none.get("preserved_char_overrides"), res_none

    for idx, cell in enumerate((tbl.getCellByName("A1"), nested.getCellByName("A1"))):
        chk = cell.createTextCursor()
        chk.gotoStart(False)
        chk.gotoEnd(True)
        assert chk.getPropertyValue("CharWeight") == 150.0, (idx, res_none)
        assert int(chk.getPropertyValue("CharColor")) == 0xFF0000, (idx, res_none)
        assert chk.getPropertyValue("CharFontName") == _DIRECT_FONT, (idx, res_none)

    res_default = ApplyStyle().execute(
        tool_ctx, style="Standard", family="ParagraphStyles",
        target="full_document", clear_direct="style_props",
        all_matches=False,
    )
    assert res_default.get("status") == "ok", res_default
    style_font = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard").getPropertyValue("CharFontName")
    for idx, cell in enumerate((tbl.getCellByName("A1"), nested.getCellByName("A1"))):
        chk = cell.createTextCursor()
        chk.gotoStart(False)
        chk.gotoEnd(True)
        assert chk.getPropertyValue("CharWeight") == 150.0, (idx, res_default)
        assert int(chk.getPropertyValue("CharColor")) == 0xFF0000, (idx, res_default)
        assert chk.getPropertyValue("CharFontName") == style_font, (
            idx,
            chk.getPropertyValue("CharFontName"),
            style_font,
            chk.getPropertyValue("ParaStyleName"),
            res_default,
        )


@native_test
@with_native_doc("writer")
def test_apply_style_over_emphasis_char_style_no_capture_incomplete_uno(ctx, doc):
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Plain ", False)
    cur.setPropertyValue("CharStyleName", "Emphasis")
    text.insertString(cur, "emphasized", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Text body", family="ParagraphStyles", target="full_document",
        all_matches=False,
        clear_direct='style_props',
    )
    assert res.get("status") == "ok", res
    assert not res.get("capture_incomplete"), res
    assert not res.get("warning"), res

    chk = text.createTextCursor()
    chk.gotoEnd(False)
    chk.goLeft(len("emphasized"), True)
    assert chk.getPropertyValue("CharStyleName") == "Emphasis"


@native_test
@with_native_doc("writer")
def test_apply_style_leaves_runs_inheriting_style_colors_uno(ctx, doc):
    """Restyling a paragraph must not stamp direct colour items onto its runs; later style
    colour, underline, highlight and overline changes must reach them, while direct theme
    colour and bold survive."""
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Plain ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "bold ", False)
    cur.setPropertyValue("CharWeight", 100.0)
    cur.setPropertyValue("CharColor", 0x4472C4)
    cur.setPropertyValue("CharColorTheme", 4)
    cur.setPropertyValue("CharColorTintOrShade", 4000)
    text.insertString(cur, "themed", False)

    sel = text.createTextCursor()
    sel.gotoEnd(False)
    sel.goLeft(len("themed"), True)
    cc = sel.getPropertyValue("CharComplexColor")
    sel.setPropertyValue("CharBackColor", 0x4472C4)
    sel.setPropertyValue("CharBackgroundComplexColor", cc)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyStyle().execute(
        tool_ctx, style="Quotations", family="ParagraphStyles", target="full_document",
        all_matches=False, clear_direct="style_props",
    )
    assert res.get("status") == "ok", res

    quot = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Quotations")
    quot.setPropertyValue("CharColor", 0x0000FF)
    quot.setPropertyValue("CharBackColor", 0x00FF00)
    quot.setPropertyValue("CharUnderline", 1)
    quot.setPropertyValue("CharOverline", 1)

    for offset, length, expect_weight in ((0, len("Plain"), 100.0), (len("Plain "), len("bold"), 150.0)):
        chk = text.createTextCursor()
        chk.gotoStart(False)
        chk.goRight(offset, False)
        chk.goRight(length, True)
        assert int(chk.getPropertyValue("CharColor")) == 0x0000FF, (offset, chk.getPropertyValue("CharColor"))
        assert int(chk.getPropertyValue("CharBackColor")) == 0x00FF00, (offset, chk.getPropertyValue("CharBackColor"))
        assert int(chk.getPropertyValue("CharUnderline")) == 1, (offset, chk.getPropertyValue("CharUnderline"))
        assert int(chk.getPropertyValue("CharOverline")) == 1, (offset, chk.getPropertyValue("CharOverline"))
        assert chk.getPropertyValue("CharWeight") == expect_weight

    themed = text.createTextCursor()
    themed.gotoEnd(False)
    themed.goLeft(len("themed"), True)
    assert int(themed.getPropertyValue("CharColor")) == 0x4472C4
    assert int(themed.getPropertyValue("CharColorTheme")) == 4
    assert int(themed.getPropertyValue("CharColorTintOrShade")) == 4000
    assert int(themed.getPropertyValue("CharComplexColor").getThemeColorType()) == 4
    assert int(themed.getPropertyValue("CharBackgroundComplexColor").getThemeColorType()) == 4


@native_test
@with_native_doc("writer")
def test_full_document_write_leaves_runs_inheriting_style_colors_uno(ctx, doc):
    """Full-document HTML write restyles imported paragraphs from Text body to Standard;
    runs must remain style-inherited so later style colour and decoration changes reach them."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = '<p data-lo-style="Standard">Clause 1. <span style="font-weight:bold">Important</span> text.</p>'
    wres = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert wres.get("status") == "ok", wres

    std = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")
    std.setPropertyValue("CharColor", 0xAA0000)
    std.setPropertyValue("CharBackColor", 0x00FF00)
    std.setPropertyValue("CharUnderline", 1)
    std.setPropertyValue("CharOverline", 1)

    text = doc.getText()
    for offset, length, expect_weight in (
        (0, len("Clause 1."), 100.0),
        (len("Clause 1. "), len("Important"), 150.0),
    ):
        chk = text.createTextCursor()
        chk.gotoStart(False)
        chk.goRight(offset, False)
        chk.goRight(length, True)
        assert int(chk.getPropertyValue("CharColor")) == 0xAA0000, (offset, chk.getPropertyValue("CharColor"))
        assert int(chk.getPropertyValue("CharBackColor")) == 0x00FF00, (offset, chk.getPropertyValue("CharBackColor"))
        assert int(chk.getPropertyValue("CharUnderline")) == 1, (offset, chk.getPropertyValue("CharUnderline"))
        assert int(chk.getPropertyValue("CharOverline")) == 1, (offset, chk.getPropertyValue("CharOverline"))
        assert chk.getPropertyValue("CharWeight") == expect_weight
