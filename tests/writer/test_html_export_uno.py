# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for Writer HTML range export (html_export)."""

import re
import tempfile
from pathlib import Path
from typing import Any, NamedTuple

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.awt.FontSlant import ITALIC
from com.sun.star.awt.FontUnderline import SINGLE
from com.sun.star.style.CaseMap import SMALLCAPS, UPPERCASE
from com.sun.star.beans import PropertyValue
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH
from com.sun.star.text.WritingMode2 import LR_TB, RL_TB
from com.sun.star.util import DateTime

from plugin.app import get_tools
from plugin.doc.text_helpers import iter_elements, redline_endpoints
from plugin.framework.scratch_writer import close_scratch_document
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import pinned_writer_tool_context
from plugin.writer import html_export
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.html_import_prep import strip_export_list_labels
from tests.testing_utils import TestingFactory, with_native_doc
from tests.writer.corpus_fixture import write_word_legal_headings
from tests.writer.doc_builders import (
    accept_all_changes,
    body_elements,
    body_paragraphs,
    body_shape,
    list_redline_types,
    reject_all_changes,
    seed_styled_body,
)
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_export_keeps_bold_inside_odd_para_uno(ctx: Any, doc: Any) -> None:
    """Range export preserves emphasis even when the source paragraph carries unusual Para* values."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "plain ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "BOLD", False)
    cur.setPropertyValue("CharWeight", 100.0)
    text.insertString(cur, " tail", False)

    para = text.createTextCursor()
    para.gotoStart(False)
    para.gotoEndOfParagraph(True)
    para.setPropertyValue("ParaLeftMargin", 5000)
    para.setPropertyValue("ParaFirstLineIndent", -2000)
    para.setPropertyValue("ParaBackColor", 0xFFE4C4)

    from plugin.writer.html_export import _range_to_content_via_temp_doc

    html = _range_to_content_via_temp_doc(doc, ctx, 0, 16, None)
    assert "BOLD" in html, html
    compact = html.lower().replace(" ", "")
    has_emphasis = (
        "<strong>" in compact
        or "<b>" in compact
        or "font-weight:bold" in compact
        or "font-weight:700" in compact
    )
    assert has_emphasis, html


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_xtext_keeps_nested_text_table_uno(ctx: Any, doc: Any) -> None:
    """_copy_cell_xtext preserves nested in-cell TextTables in the destination."""
    text = doc.getText()
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(2, 2)
    text.insertTextContent(text.getEnd(), outer, False)
    host = outer.getCellByName("B2")
    host.setString("EXPORT_CAPTION")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 2)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("ExportNested")
    nested.getCellByName("A1").setString("NEST_A")
    nested.getCellByName("B1").setString("NEST_B")

    from plugin.framework.scratch_writer import new_blank_writer
    from plugin.writer.range_copy import copy_xtext_into_doc
    from plugin.writer.specialized.tables import TableGetCells, TableList

    temp_doc = None
    try:
        temp_doc = new_blank_writer(ctx)
        copy_xtext_into_doc(doc, doc.getText(), temp_doc)
        tool_ctx = TestingFactory.create_context(doc=temp_doc, ctx=ctx, env="native")
        listed = TableList().execute(tool_ctx)
        assert listed.get("status") == "ok", listed
        assert listed["count"] >= 2, listed
        hosted = {}
        for entry in listed["tables"]:
            hosted.update(entry.get("nested_in_cells") or {})
        assert hosted, listed
        nested_name = next(iter(hosted.values()))[0]
        cells = TableGetCells().execute(tool_ctx, name=nested_name)
        assert cells["cells"]["A1"] == "NEST_A"
        assert cells["cells"]["B1"] == "NEST_B"
        parent_name = next(
            t["name"] for t in listed["tables"] if t.get("nested_in_cells")
        )
        parent_cells = TableGetCells().execute(tool_ctx, name=parent_name)
        assert "EXPORT_CAPTION" in (parent_cells["cells"].get("B2") or "")
    finally:
        if temp_doc is not None:
            close_scratch_document(temp_doc)


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_table_keeps_merged_banner_d2_uno(ctx: Any, doc: Any) -> None:
    """HTML copy keeps D2 after an A1:D1 merge and preserves column widths on merged and plain tables."""
    from plugin.framework.scratch_writer import new_blank_writer
    from plugin.writer.range_copy import copy_xtext_into_doc, set_table_column_separators
    from plugin.writer.specialized.tables import TableGetCells, TableList

    def _make_seps(positions: tuple[int, ...]) -> list[Any]:
        seps = []
        for pos in positions:
            sep: Any = uno.createUnoStruct("com.sun.star.text.TableColumnSeparator")
            sep.Position = pos
            sep.IsVisible = True
            seps.append(sep)
        return seps

    def _row_seps(tbl: Any) -> list[list[int]]:
        rows = tbl.getRows()
        return [
            [int(s.Position) for s in (rows.getByIndex(idx).getPropertyValue("TableColumnSeparators") or ())]
            for idx in range(int(rows.getCount()))
        ]

    text = doc.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(5, 4)
    text.insertTextContent(text.getEnd(), table, False)
    table.setName("ExportMerged")
    # Set separators before mergeRange: afterwards the table-level write is ignored.
    set_table_column_separators(table, _make_seps((1500, 4000, 6000)))
    table.getCellByName("A1").setString("Title")
    cursor = table.createCursorByCellName("A1")
    cursor.gotoCellByName("D1", True)
    cursor.mergeRange()
    table.getCellByName("D2").setString("Telèfon responsable")

    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    plain = doc.createInstance("com.sun.star.text.TextTable")
    plain.initialize(2, 3)
    text.insertTextContent(text.getEnd(), plain, False)
    plain.setName("ExportPlain")
    set_table_column_separators(plain, _make_seps((1500, 6000)))

    temp_doc = None
    try:
        temp_doc = new_blank_writer(ctx)
        copy_xtext_into_doc(doc, doc.getText(), temp_doc)
        tool_ctx = TestingFactory.create_context(doc=temp_doc, ctx=ctx, env="native")
        listed = TableList().execute(tool_ctx)
        assert listed.get("status") == "ok", listed
        assert listed["count"] >= 2, listed
        dest_name = listed["tables"][0]["name"]
        cells = TableGetCells().execute(tool_ctx, name=dest_name)
        assert cells.get("status") == "ok", cells
        assert cells["cells"].get("D2") == "Telèfon responsable", cells

        for src_tbl in (table, plain):
            dst_tbl = temp_doc.getTextTables().getByName(src_tbl.getName())
            src_rows = _row_seps(src_tbl)
            dst_rows = _row_seps(dst_tbl)
            assert len(dst_rows) == len(src_rows), (src_tbl.getName(), src_rows, dst_rows)
            for r_idx, (src_pos, dst_pos) in enumerate(zip(src_rows, dst_rows)):
                assert len(dst_pos) == len(src_pos), (src_tbl.getName(), r_idx, src_pos, dst_pos)
                for sp, dp in zip(src_pos, dst_pos):
                    assert abs(dp - sp) <= 1, (src_tbl.getName(), r_idx, src_pos, dst_pos)
    finally:
        if temp_doc is not None:
            close_scratch_document(temp_doc)


def _outline_paragraph(text, chunk, url):
    """Insert *chunk* at the end of *text* and set its outline hyperlink."""
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertString(cursor, chunk, False)
    sel = text.createTextCursorByRange(cursor.getEnd())
    if not sel.goLeft(len(chunk), True):
        raise AssertionError("could not select inserted run %r" % chunk)
    sel.setPropertyValue("HyperLinkURL", url)


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_export_returns_the_outline_entry_uno(ctx: Any, doc: Any) -> None:
    """A selected outline TOC line must export that line, including its href.

    Discussion #819: scope=selection hung and then returned an unrelated body
    paragraph, with no href. The view cursor is checked first so a bad
    controller selection is not blamed on the exporter. The outline line is
    the second paragraph, so an offset walk that lands early would export the
    body sentence instead.
    """
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.html_export import _range_to_content_via_temp_doc

    outline = "#2.3.4.TOC_ENTRY_TITLE.|outline"
    body = "BODY_SENTENCE_UNIQUE"
    toc = "2.3.4. TOC_ENTRY_TITLE\t42"
    text = doc.getText()
    text.setString("")
    text.insertString(text.getEnd(), body, False)
    text.insertControlCharacter(text.getEnd(), 0, False)
    _outline_paragraph(text, toc, outline)

    enum = text.createEnumeration()
    enum.nextElement()
    second = enum.nextElement()
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(second.getStart(), False)
    vc.gotoRange(second.getEnd(), True)
    selected = vc.getString() or ""
    assert "TOC_ENTRY_TITLE" in selected, selected
    assert body not in selected, selected

    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    result = GetDocumentContent().execute(tool_ctx, scope="selection", max_chars=5000)
    assert result.get("status") == "ok", result
    content = result.get("content") or ""
    assert "TOC_ENTRY_TITLE" in content, content
    assert body not in content, content
    assert "|outline" in content or "%7Coutline" in content, content

    # scope=range still uses offsets. The second paragraph starts after the
    # body text plus the paragraph break.
    start = len(body) + 1
    ranged = _range_to_content_via_temp_doc(doc, ctx, start, start + len(toc), None)
    assert "TOC_ENTRY_TITLE" in ranged, ranged
    assert body not in ranged, ranged
    assert "|outline" in ranged or "%7Coutline" in ranged, ranged


def _hrefs(html: str) -> list[str]:
    import re
    return re.findall(r'href="([^"]*)"', html)


@native_test
@with_native_doc("writer")
@roundtrip
def test_split_outline_run_does_not_shift_the_next_href_uno(ctx: Any, doc: Any) -> None:
    """A bold split is two portions and one anchor; the next link keeps its own URL."""
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent

    left = "#1.Left.|outline"
    right = "#2.Right.|outline"
    text = doc.getText()
    text.setString("")
    cursor = text.createTextCursor()
    text.insertString(cursor, "LeftBOLD", False)
    whole = text.createTextCursorByRange(cursor.getEnd())
    assert whole.goLeft(len("LeftBOLD"), True)
    whole.setPropertyValue("HyperLinkURL", left)
    bold = text.createTextCursor()
    bold.gotoStart(False)
    assert bold.goRight(4, False)
    assert bold.goRight(4, True)
    bold.setPropertyValue("CharWeight", 150.0)
    text.insertString(cursor, "Right", False)
    right_sel = text.createTextCursorByRange(cursor.getEnd())
    assert right_sel.goLeft(len("Right"), True)
    right_sel.setPropertyValue("HyperLinkURL", right)

    para = text.createTextCursor()
    para.gotoStart(False)
    para.gotoEndOfParagraph(True)
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(para.getStart(), False)
    vc.gotoRange(para.getEnd(), True)
    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    result = GetDocumentContent().execute(tool_ctx, scope="selection", max_chars=5000)
    assert result.get("status") == "ok", result
    content = result.get("content") or ""
    hrefs = _hrefs(content)
    assert left in hrefs, content
    assert right in hrefs, content
    assert hrefs.index(left) < hrefs.index(right), hrefs


@native_test
@with_native_doc("writer")
def test_content_index_selection_exports_the_entry_uno(ctx: Any, doc: Any) -> None:
    """A selection inside a real content index exports that entry, not the body sentence."""
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.specialized.indexes import IndexesCreate

    text = doc.getText()
    text.setString("")
    text.insertString(text.getEnd(), "TOC_ENTRY_TITLE", False)
    heading = text.createTextCursor()
    heading.gotoStart(False)
    heading.gotoEndOfParagraph(True)
    heading.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertControlCharacter(text.getEnd(), 0, False)
    text.insertString(text.getEnd(), "BODY_SENTENCE_UNIQUE", False)
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    created = IndexesCreate().execute(tctx, kind="toc", title="Contents", target="beginning", create_from_outline=True)
    assert created.get("status") == "ok", created

    entry = None
    enum = text.createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        try:
            chunk = para.getString() or ""
        except Exception:
            continue
        if "TOC_ENTRY_TITLE" in chunk and "\t" in chunk:
            entry = para
            break
    assert entry is not None, text.getString()
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(entry.getStart(), False)
    vc.gotoRange(entry.getEnd(), True)
    selected = vc.getString() or ""
    assert "TOC_ENTRY_TITLE" in selected, selected
    assert "BODY_SENTENCE_UNIQUE" not in selected, selected
    page = selected.split("\t", 1)[1].strip()
    assert page, selected

    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    result = GetDocumentContent().execute(tool_ctx, scope="selection", max_chars=5000)
    assert result.get("status") == "ok", result
    content = result.get("content") or ""
    assert "TOC_ENTRY_TITLE" in content, content
    assert page in content, content
    assert "BODY_SENTENCE_UNIQUE" not in content, content


def _seed_ruby_paragraph(doc: Any) -> None:
    """漢字 + ruby かんじ + trailing です, via cursor properties (not a text field)."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "漢字です", False)
    cur.gotoStart(False)
    cur.goRight(2, True)
    cur.setPropertyValue("RubyText", "かんじ")
    cur.setPropertyValue("RubyIsAbove", True)


def _assert_semantic_ruby(html: str) -> None:
    """Base and reading stay distinct; reading is in <rt>, not glued body text."""
    assert "漢字かんじです" not in html, html
    assert "<ruby>" in html, html
    assert "<rt>かんじ</rt>" in html, html
    assert "漢字" in html, html
    assert "です" in html, html


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_get_document_content_emits_semantic_ruby_uno(ctx: Any, doc: Any) -> None:
    """Full XHTML export emits semantic <ruby>/<rt> markup instead of concatenating base and reading."""
    from plugin.writer.get_document_content import GetDocumentContent

    _seed_ruby_paragraph(doc)
    assert doc.getText().getString() == "漢字です"

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    result = GetDocumentContent().execute(tool_ctx, scope="full")
    assert result.get("status") == "ok", result
    _assert_semantic_ruby(result.get("content") or "")


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_get_document_content_preserves_ruby_reading_uno(ctx: Any, doc: Any) -> None:
    """Range copy preserves RubyText so the reading appears in <rt>."""
    from plugin.writer.get_document_content import GetDocumentContent

    _seed_ruby_paragraph(doc)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    assert full.get("status") == "ok", full
    doc_len = int(full.get("document_length") or 0)
    assert doc_len >= 4, full
    result = GetDocumentContent().execute(
        tool_ctx, scope="range", start=0, end=doc_len,
    )
    assert result.get("status") == "ok", result
    _assert_semantic_ruby(result.get("content") or "")


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_get_document_content_preserves_ruby_reading_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent

    _seed_ruby_paragraph(doc)
    text = doc.getText()
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(text.getStart(), False)
    vc.gotoRange(text.getEnd(), True)
    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    result = GetDocumentContent().execute(tool_ctx, scope="selection")
    assert result.get("status") == "ok", result
    _assert_semantic_ruby(result.get("content") or "")


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_sees_ruby_base_not_reading_uno(ctx: Any, doc: Any) -> None:
    """Paragraph getString() / LO find are base-only; reading is not searchable text.

    Unchanged in Phase 1: ruby is a portion mark, not a TextField, so
    search still matches 漢字 and not かんじ.
    """
    _seed_ruby_paragraph(doc)
    text = doc.getText()
    assert text.getString() == "漢字です"
    from plugin.writer.search_find import find_first_range

    found_base = find_first_range(doc, "漢字")
    assert found_base is not None
    assert "漢字" in found_base.getString()
    assert "かんじ" not in found_base.getString()
    assert find_first_range(doc, "かんじ") is None

@native_test
@with_native_doc("writer")
@roundtrip
def test_export_table_cell_selection_uno(ctx: Any, doc: Any) -> None:
    """A selection inside a table cell must export correctly instead of returning empty."""
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(2, 2)
    text.insertTextContent(text.getEnd(), table, False)

    cell = table.getCellByName("A1")
    cell.setString("Hello Table Selection")

    cursor = cell.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(6, False)
    cursor.goRight(5, True) # select "Table"

    doc.getCurrentController().select(cursor)

    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    result = GetDocumentContent().execute(tool_ctx, scope="selection", max_chars=5000)

    assert result.get("status") == "ok", result
    content = result.get("content") or ""

    assert "Table" in content, content
    assert "Hello" not in content and "Selection" not in content, content


@native_test
@with_native_doc("writer")
def test_selection_and_range_export_includes_math_tex_uno(ctx: Any, doc: Any) -> None:
    """Selection and range export must preserve inline ($) and display ($$) formulas."""
    from plugin.framework.tool import ToolContext
    from plugin.app import get_services
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.math.math_mml_convert import insert_writer_math_formula

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Start ", False)
    insert_writer_math_formula(doc, cur, "a + b", display_block=False)
    text.insertString(cur, " middle", False)
    insert_writer_math_formula(doc, cur, "x", display_block=True)
    text.insertString(cur, "End", False)

    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")

    # Scope selection covering all text
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(text.getStart(), False)
    vc.gotoRange(text.getEnd(), True)
    sel_res = GetDocumentContent().execute(tool_ctx, scope="selection")
    assert sel_res.get("status") == "ok", sel_res
    sel_html = sel_res.get("content") or ""
    assert "$$" in sel_html, sel_html
    assert sel_html.count("$$") == 2, sel_html
    idx_inline = sel_html.find("$a")
    idx_display = sel_html.find("$$x$$")
    assert idx_inline != -1 and idx_display != -1, sel_html
    assert idx_inline < idx_display, sel_html

    # Scope range covering the full character count
    full_len = len(text.getString())
    range_res = GetDocumentContent().execute(
        tool_ctx, scope="range", start=0, end=full_len
    )
    assert range_res.get("status") == "ok", range_res
    range_html = range_res.get("content") or ""
    assert "$$" in range_html, range_html
    assert range_html.count("$$") == 2, range_html
    r_idx_inline = range_html.find("$a")
    r_idx_display = range_html.find("$$x$$")
    assert r_idx_inline != -1 and r_idx_display != -1, range_html
    assert r_idx_inline < r_idx_display, range_html


@native_test
@with_native_doc("writer")
@roundtrip
def test_header_math_xtext_to_content_uno(ctx: Any, doc: Any) -> None:
    """A formula in a header must export its TeX through xtext_to_content."""
    from plugin.writer.html_export import xtext_to_content
    from plugin.writer.math.math_mml_convert import insert_writer_math_formula

    styles = doc.getStyleFamilies().getByName("PageStyles")
    style_name = "Standard" if styles.hasByName("Standard") else styles.getElementNames()[0]
    style = styles.getByName(style_name)
    style.setPropertyValue("HeaderIsOn", True)
    header_text = style.getPropertyValue("HeaderText")
    cur = header_text.createTextCursor()
    header_text.insertString(cur, "Header math: ", False)
    insert_writer_math_formula(doc, cur, "y = m x + b", display_block=False)

    content = xtext_to_content(header_text, doc, ctx)
    assert content, "Expected non-empty HTML from header xtext_to_content"
    assert "$y = m x + b$" in content, content


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_and_header_reads_report_line_height_uno(ctx: Any, doc: Any) -> None:
    """Range and header reads must report hand-set line height in data-lo-para."""
    import re

    from plugin.writer import html_export

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha spaced line", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Beta indented", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Gamma plain", False)

    en = text.createEnumeration()
    paras = []
    while enum_has_more(en):
        paras.append(en.nextElement())

    ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
    ls.Mode = 0
    ls.Height = 150
    paras[0].setPropertyValue("ParaLineSpacing", ls)
    paras[1].setPropertyValue("ParaLeftMargin", 1000)

    n = len(text.getString())
    range_html = html_export.document_to_content(doc, ctx, scope="range", range_start=0, range_end=n)
    xtext_html = html_export.xtext_to_content(text, doc, ctx)

    for html in (range_html, xtext_html):
        paras_html = re.findall(r"<p\b[^>]*>", html)
        assert len(paras_html) >= 3
        assert 'data-lo-para="line-height:150%"' in paras_html[0]
        assert "data-lo-para=" not in paras_html[2]


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_export_custom_para_style_keeps_name_uno(ctx: Any, doc: Any) -> None:
    """A custom paragraph style cloned into scratch keeps its name and avoids direct CSS."""
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    standard = para_styles.getByName("Standard")
    custom = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("CustomBody", custom)
    custom.setPropertyValue("ParaLeftMargin", 2000)
    custom.setPropertyValue("CharFontName", standard.getPropertyValue("CharFontName"))

    text = doc.getText()
    text.setString("Styled body")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEndOfParagraph(True)
    cursor.setPropertyValue("ParaStyleName", "CustomBody")

    from plugin.writer import html_export

    html = html_export.document_to_content(
        doc, ctx, scope="range", range_start=0, range_end=len(text.getString())
    )
    assert 'data-lo-style="CustomBody"' in html, html
    assert "Styled body" in html, html
    assert "margin-left" not in html, html
    assert "margin-right" not in html, html
    assert "margin-top" not in html, html
    assert "margin-bottom" not in html, html
    assert "font-family" not in html, html


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_export_parent_chain_names_the_child_uno(ctx: Any, doc: Any) -> None:
    """Cloning a child style copies missing parent styles first, preserving inheritance."""
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    parent_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("LetterParent", parent_style)
    parent_style.setPropertyValue("ParaLeftMargin", 2000)
    ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
    ls.Mode = 0
    ls.Height = 150
    parent_style.setPropertyValue("ParaLineSpacing", ls)

    child_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("LetterChild", child_style)
    child_style.setParentStyle("LetterParent")

    from plugin.framework.scratch_writer import new_blank_writer
    from plugin.writer.range_copy import _clone_missing_paragraph_style, release_scratch_style_holds

    temp_doc = new_blank_writer(ctx)
    try:
        dest_family = temp_doc.getStyleFamilies().getByName("ParagraphStyles")
        dest_standard = dest_family.getByName("Standard")
        dest_standard.setPropertyValue("ParaBackColor", 0xAABBCC)

        cloned = _clone_missing_paragraph_style(doc, temp_doc, dest_family, "LetterChild")
        assert cloned is True
        assert dest_family.hasByName("LetterParent")
        assert dest_family.hasByName("LetterChild")

        dest_child = dest_family.getByName("LetterChild")
        assert dest_child.getParentStyle() == "LetterParent"
        assert abs(dest_child.getPropertyValue("ParaLeftMargin") - 2000) <= 1
        assert dest_child.getPropertyState("ParaLeftMargin").value != "DIRECT_VALUE"

        assert dest_standard.getPropertyValue("ParaBackColor") == 0xAABBCC

        dest_parent = dest_family.getByName("LetterParent")
        assert dest_parent.getPropertyValue("ParaLineSpacing").Height == 150
    finally:
        close_scratch_document(temp_doc)
        release_scratch_style_holds(temp_doc)

    text = doc.getText()
    text.setString("Child paragraph")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEndOfParagraph(True)
    cursor.setPropertyValue("ParaStyleName", "LetterChild")

    from plugin.writer import html_export

    html = html_export.document_to_content(
        doc, ctx, scope="range", range_start=0, range_end=len(text.getString())
    )
    assert 'data-lo-style="LetterChild"' in html, html
    assert "Child paragraph" in html, html
    assert "margin-left" not in html, html


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_export_missing_follow_style_keeps_name_uno(ctx: Any, doc: Any) -> None:
    """A custom style whose FollowStyle is missing still exports its data-lo-style token."""
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("FollowedHead", style)
    style.setPropertyValue("FollowStyle", "NoSuchFollow")

    text = doc.getText()
    text.setString("Followed heading")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEndOfParagraph(True)
    cursor.setPropertyValue("ParaStyleName", "FollowedHead")

    from plugin.writer import html_export

    html = html_export.document_to_content(
        doc, ctx, scope="range", range_start=0, range_end=len(text.getString())
    )
    assert 'data-lo-style="FollowedHead"' in html, html
    assert "Followed heading" in html, html


@native_test
@with_native_doc("writer")
def test_full_read_keeps_outline_link_targets_uno(ctx: Any, doc: Any) -> None:
    """Full-document XHTML read restores stored |outline hrefs over #a_... anchors."""
    from plugin.app import get_services
    from plugin.framework.tool import ToolContext
    from plugin.writer.get_document_content import GetDocumentContent

    tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
    html = (
        "<h1>Getting Started</h1>"
        "<p>Intro text</p>"
        '<p><a href="#Getting Started|outline">see here</a> '
        '<a href="https://example.com/">ext</a> '
        '<a href="#Intro &amp; More|outline"><b>bo</b>ld</a></p>'
        "<h2>Intro &amp; More</h2>"
        "<table>"
        '<tr><td><a href="#Getting Started|outline">c1</a></td><td>c2</td></tr>'
        '<tr><td>c3</td><td><a href="#Intro &amp; More|outline">c4</a></td></tr>'
        "</table>"
    )
    apply_res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert apply_res.get("status") == "ok", apply_res

    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        if para.supportsService("com.sun.star.text.Paragraph") and para.getString() == "Intro text":
            fn = doc.createInstance("com.sun.star.text.Footnote")
            doc.getText().insertTextContent(para.getEnd(), fn, False)
            fn.setString("Footnote text")
            break

    read_res = GetDocumentContent().execute(tool_ctx, scope="full", max_chars=20000)
    assert read_res.get("status") == "ok", read_res
    content = read_res.get("content") or ""
    hrefs = _hrefs(content)
    assert not any(h.startswith("#a_") for h in hrefs), hrefs
    assert "#ftn0" in hrefs, hrefs
    non_ftn = [h for h in hrefs if "ftn" not in h]
    assert non_ftn == [
        "#Getting Started|outline",
        "https://example.com/",
        "#Intro &amp; More|outline",
        "#Getting Started|outline",
        "#Intro &amp; More|outline",
    ], non_ftn


@native_test
@with_native_doc("writer")
def test_range_and_selection_reads_report_paragraph_font_like_full_read_uno(ctx: Any, doc: Any) -> None:
    """Id 306: range and selection reads report paragraph font/colour in data-lo-para like full."""
    import re

    from plugin.writer import html_export

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Beta has italic run", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Gamma bold with plain word", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Eps plain", False)

    paras = []
    enum = text.createEnumeration()
    while enum_has_more(enum):
        paras.append(enum.nextElement())

    p0 = text.createTextCursorByRange(paras[0].getStart())
    p0.gotoEndOfParagraph(True)
    p0.setPropertyValue("CharFontName", "Liberation Mono")
    r0 = text.createTextCursorByRange(paras[0].getStart())
    r0.goRight(9, False)
    r0.goRight(6, True)
    r0.setPropertyValue("CharPosture", ITALIC)

    p1 = text.createTextCursorByRange(paras[1].getStart())
    p1.gotoEndOfParagraph(True)
    p1.setPropertyValue("CharWeight", 150.0)
    r1 = text.createTextCursorByRange(paras[1].getStart())
    r1.goRight(16, False)
    r1.goRight(5, True)
    r1.setPropertyValue("CharWeight", 100.0)

    total = len(text.getString())
    full = html_export.document_to_content(doc, ctx, scope="full")
    rng = html_export.document_to_content(doc, ctx, scope="range", range_start=0, range_end=total)

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    vc.gotoEnd(True)
    sel = html_export.document_to_content(doc, ctx, scope="selection")

    partial = html_export.document_to_content(doc, ctx, scope="range", range_start=9, range_end=35)

    def blocks(html: str) -> list[str]:
        return re.findall(r"<p\b.*?</p>", re.sub(r"\s+", " ", html))

    full_blocks = blocks(full)
    rng_blocks = blocks(rng)
    sel_blocks = blocks(sel)
    assert rng_blocks == full_blocks, (rng_blocks, full_blocks)
    assert sel_blocks == full_blocks, (sel_blocks, full_blocks)

    open0, body0 = rng_blocks[0].split(">", 1)
    assert "data-lo-para=" in open0 and "font-family:" in open0, rng_blocks[0]
    assert "font-family" not in body0, rng_blocks[0]

    open1, body1 = rng_blocks[1].split(">", 1)
    assert "data-lo-para=" in open1 and "font-weight:bold" in open1, rng_blocks[1]
    assert "font-weight:normal" in body1, rng_blocks[1]

    partial_blocks = blocks(partial)
    partial_open0 = partial_blocks[0].split(">", 1)[0]
    assert "data-lo-para=" in partial_open0 and "font-family:" in partial_open0, partial_blocks[0]


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_range_read_after_tables_is_not_shifted_uno(ctx: Any, doc: Any) -> None:
    """_offset_window stays aligned with read_visible_body across tables."""
    import re
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    def _body_structure() -> list[str]:
        return ["TextTable" if style == "TABLE" else f"Paragraph:{text}" for style, text in body_shape(doc.getText())]

    def _reset_and_build(layout: str) -> tuple[list[str], list[str]]:
        while doc.getTextTables().getCount() > 0:
            doc.getTextTables().getByIndex(0).dispose()
        text = doc.getText()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        cur.gotoStart(False)

        def _add_table(cell_text: str) -> None:
            tbl = doc.createInstance("com.sun.star.text.TextTable")
            tbl.initialize(1, 1)
            text.insertTextContent(text.getEnd(), tbl, False)
            tbl.getCellByName("A1").setString(cell_text)

        def _fill_trailing_para(s: str) -> None:
            cur.gotoEnd(False)
            text.insertString(cur, s, False)

        if layout == "middle":
            text.insertString(cur, "Alpha", False)
            _add_table("T1")
            _fill_trailing_para("Beta")
            return ["Alpha", "T1", "Beta"], ["Paragraph:Alpha", "TextTable", "Paragraph:Beta"]
        if layout == "leading":
            _add_table("T1")
            _fill_trailing_para("Beta")
            return ["T1", "Beta"], ["TextTable", "Paragraph:Beta"]
        if layout == "adjacent_and_later":
            text.insertString(cur, "Alpha", False)
            _add_table("T1")
            _add_table("T2")
            _fill_trailing_para("Beta")
            _add_table("T3")
            _fill_trailing_para("Gamma")
            return (
                ["Alpha", "T1", "T2", "Beta", "T3", "Gamma"],
                ["Paragraph:Alpha", "TextTable", "TextTable", "Paragraph:Beta", "TextTable", "Paragraph:Gamma"],
            )
        # empty paragraph after table
        text.insertString(cur, "Alpha", False)
        _add_table("T1")
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        _fill_trailing_para("Gamma")
        return ["Alpha", "T1", "Gamma"], ["Paragraph:Alpha", "TextTable", "Paragraph:", "Paragraph:Gamma"]

    for layout in ("middle", "leading", "adjacent_and_later", "empty_after"):
        words, expected_structure = _reset_and_build(layout)
        assert _body_structure() == expected_structure, (layout, _body_structure())
        full_str, _, _ = read_visible_body(doc)
        for word in words:
            offset = full_str.index(word)
            html = document_to_content(
                doc, ctx, scope="range", range_start=offset, range_end=offset + len(word)
            )
            plain = re.sub(r"<[^>]+>", "", html).strip()
            assert plain == word, (layout, word, offset, html)


@native_test
@with_native_doc("writer")
def test_range_read_table_with_pending_deletion_uno(ctx: Any, doc: Any) -> None:
    """Range offsets stay aligned with read_visible_body across a table holding a pending deletion."""
    import re
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    text.insertTextContent(text.getEnd(), tbl, False)
    cell_a = tbl.getCellByName("A1")
    cell_a.setString("Keep GONE")
    tbl.getCellByName("B1").setString("Right")

    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "After", False)

    # Record a pending tracked deletion inside cell A1.
    doc.setPropertyValue("RecordChanges", True)
    cell_cur = cell_a.createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.goRight(5, False)
    cell_cur.goRight(4, True)
    cell_cur.setString("")
    doc.setPropertyValue("RecordChanges", False)

    full_str, _, _ = read_visible_body(doc)
    assert "Keep" in full_str
    assert "GONE" not in full_str
    for word in ("Keep", "Right", "After"):
        offset = full_str.index(word)
        html = document_to_content(
            doc, ctx, scope="range", range_start=offset, range_end=offset + len(word)
        )
        plain = re.sub(r"<[^>]+>", "", html).strip()
        if word == "After":
            assert plain == word, (word, offset, full_str, html)
        else:
            # Tables are read whole, so both cells appear in the table HTML.
            assert word in plain, (word, offset, full_str, html)


@native_test
@with_native_doc("writer")
def test_range_and_selection_reads_include_tables_uno(ctx: Any, doc: Any) -> None:
    import re
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaLeftMargin", 1000)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "Lead paragraph", False)

    for tbl_name, cell_text, url in (("FirstTbl", "One", ""), ("SecondTbl", "Two", "")):
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getEnd(), tbl, False)
        tbl.setName(tbl_name)
        tbl.getCellByName("A1").setString(cell_text)

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    cur.gotoEnd(False)

    link_tbl = doc.createInstance("com.sun.star.text.TextTable")
    link_tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), link_tbl, False)
    link_tbl.setName("LinkTbl")
    c_cur = link_tbl.getCellByName("A1").createTextCursor()
    link_tbl.getCellByName("A1").insertString(c_cur, "CellLink", False)
    c_cur.goLeft(len("CellLink"), True)
    c_cur.setPropertyValue("HyperLinkURL", "https://cell.example.com/")

    cur.gotoEnd(False)
    text.insertString(cur, "TailLink", False)
    cur.goLeft(len("TailLink"), True)
    cur.setPropertyValue("HyperLinkURL", "https://tail.example.com/")

    full_html = document_to_content(doc, ctx, scope="full")
    full_order = re.findall(r"<(?:p|table)\b", full_html)
    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
    range_order = re.findall(r"<(?:p|table)\b", range_html)
    assert range_order == full_order, (range_order, full_order)
    for name in ("FirstTbl", "SecondTbl", "LinkTbl"):
        assert re.search(rf'class="[^"]*\btable-{name}\b[^"]*"', range_html), (name, range_html)
    assert re.search(
        r'<a\b[^>]*\bhref="https://cell\.example\.com/"[^>]*>(?:<[^>]+>)*CellLink(?:<[^>]+>)*</a>',
        range_html,
    ), range_html
    assert re.search(
        r'<a\b[^>]*\bhref="https://tail\.example\.com/"[^>]*>(?:<[^>]+>)*TailLink(?:<[^>]+>)*</a>',
        range_html,
    ), range_html

    # Selection spanning only the first two tables returns only tables.
    sel_cur = text.createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.gotoEndOfParagraph(False)
    sel_cur.gotoNextParagraph(True)
    doc.getCurrentController().select(sel_cur)
    sel_tables_html = document_to_content(doc, ctx, scope="selection")
    assert "<table" in sel_tables_html
    outside_tables = re.sub(r"<table\b.*?</table>", "", sel_tables_html, flags=re.DOTALL)
    assert "<p" not in outside_tables and not outside_tables.strip(), sel_tables_html

    # Selection of one paragraph has no table.
    p_cur = text.createTextCursor()
    p_cur.gotoStart(False)
    p_cur.gotoEndOfParagraph(True)
    doc.getCurrentController().select(p_cur)
    sel_para_html = document_to_content(doc, ctx, scope="selection")
    assert "<table" not in sel_para_html
    assert "Lead paragraph" in sel_para_html

    # Offset inside a table returns that table block.
    raw = text.getString()
    idx = raw.index("One")
    tbl_slice = document_to_content(doc, ctx, scope="range", range_start=idx, range_end=idx + 1)
    assert "FirstTbl" in tbl_slice


@native_test
@with_native_doc("writer")
def test_range_read_table_cells_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content
    from plugin.writer.record_changes import record_changes

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Before", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.getEnd(), tbl, False)

    # Cell A1: nested table followed by text.
    a1 = tbl.getCellByName("A1")
    a1_cur = a1.createTextCursor()
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    a1.insertTextContent(a1_cur, nested, False)
    nested.getCellByName("A1").setString("Inner")
    a1.insertString(a1_cur, "AfterNested", False)

    # Cell B1: two paragraphs, red run, date field, tracked deletion.
    b1 = tbl.getCellByName("B1")
    b1_cur = b1.createTextCursor()
    b1.insertString(b1_cur, "Plain ", False)
    b1.insertString(b1_cur, "Red", False)
    b1_cur.goLeft(len("Red"), True)
    b1_cur.setPropertyValue("CharColor", 0xFF0000)
    b1_cur.gotoEnd(False)
    b1_cur.setPropertyValue("CharColor", -1)
    date_field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    date_field.setPropertyValue("IsDate", True)
    b1.insertTextContent(b1_cur, date_field, False)
    b1.insertControlCharacter(b1_cur, 0, False)
    b1.insertString(b1_cur, "Keep GONE", False)
    del_cur = b1.createTextCursor()
    del_cur.gotoEnd(False)
    del_cur.goLeft(len("GONE"), True)
    with record_changes(doc, True):
        del_cur.setString("")
    assert "Delete" in list_redline_types(doc)

    # Row 2: merged then split cell.
    row_cur = tbl.createCursorByCellName("A2")
    row_cur.gotoCellByName("B2", True)
    row_cur.mergeRange()
    row_cur.splitRange(2, False)
    tbl.getCellByName("A2").setString("MergedCell")
    tbl.getCellByName("B2").setString("SplitRight")

    cur.gotoEnd(False)
    text.insertString(cur, "After", False)

    import re

    html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
    assert "Inner" in html
    assert "AfterNested" in html
    assert re.search(
        r'color\s*:\s*(?:#ff0000|rgb\(\s*255\s*,\s*0\s*,\s*0\s*\))[^>]*>Red<',
        html,
        re.IGNORECASE,
    ), html
    assert 'title="date"' in html
    td_b1 = re.search(r"<td\b[^>]*>((?:(?!</?td\b).)*?Red.*?)</td>", html, re.DOTALL)
    assert td_b1 is not None and len(re.findall(r"<p\b", td_b1.group(1))) == 2, html
    assert "Keep" in html
    assert "GONE" not in html
    assert "MergedCell" in html
    assert "SplitRight" in html


@native_test
@with_native_doc("writer")
@roundtrip
def test_para_adjust_start_round_trip_ltr_and_rtl_uno(ctx: Any, doc: Any) -> None:
    import unittest
    from plugin.writer.html_export import document_to_content
    from plugin.writer.html_replace import replace_full_document

    text = doc.getText()
    cur = text.createTextCursor()
    try:
        cur.setPropertyValue("ParaAdjust", 5)
    except Exception:
        raise unittest.SkipTest("ParagraphAdjust.START unavailable")
    if int(cur.getPropertyValue("ParaAdjust")) != 5:
        raise unittest.SkipTest("ParagraphAdjust.START unavailable")
    cur.setPropertyValue("WritingMode", LR_TB)
    text.insertString(cur, "LTR start", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaAdjust", 5)
    cur.setPropertyValue("WritingMode", RL_TB)
    text.insertString(cur, "RTL start", False)

    html = document_to_content(doc, ctx, scope="full")
    assert "text-align:start" in html, html

    replace_full_document(doc, ctx, html)

    enum = doc.getText().createEnumeration()
    adjusts = []
    while enum_has_more(enum):
        el = enum.nextElement()
        adjusts.append(int(el.getPropertyValue("ParaAdjust")))
    assert adjusts == [5, 5], adjusts


@native_test
@with_native_doc("writer")
@roundtrip
def test_selection_starting_in_table_exports_whole_tables_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import live_selection_range, selection_cursor_snapshot
    from plugin.framework.errors import uno_read
    from plugin.framework.uno_context import execute_dispatch, uno_same
    from plugin.writer.html_export import document_to_content

    def _reset_and_add_table(cell_text: str) -> Any:
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getEnd(), tbl, False)
        tbl.getCellByName("A1").setString(cell_text)
        return tbl

    text = doc.getText()
    controller = doc.getCurrentController()

    def _ctrl_a_whole_doc(cell: Any, presses: int = 3) -> None:
        controller.select(cell.getStart())
        # In a non-empty cell, Ctrl+A expands: cell -> table -> (outer cell -> outer table ->) document.
        for _ in range(presses):
            execute_dispatch(ctx, controller, ".uno:SelectAll")
        sel = live_selection_range(controller)
        assert sel is not None and not uno_same(sel.getText(), text)

    # [T, tail], [T, T, tail], [T, mid, T, tail], and nested leading table via Ctrl+A and snapshot.
    cases = [
        (["T0"], "tail", ["T0", "tail"]),
        (["T0", "T1"], "tail", ["T0", "T1", "tail"]),
    ]
    for table_cells, tail, expected in cases:
        text.setString("")
        tables = [_reset_and_add_table(c) for c in table_cells]
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, tail, False)

        _ctrl_a_whole_doc(tables[0].getCellByName("A1"))
        html = document_to_content(doc, ctx, scope="selection")
        for token in expected:
            assert token in html, (expected, html)
        snap = selection_cursor_snapshot(doc)
        html_snap = document_to_content(doc, ctx, scope="selection", selection=snap)
        for token in expected:
            assert token in html_snap, (expected, html_snap)

    # [T, mid, T, tail]
    text.setString("")
    t0 = _reset_and_add_table("T0")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "mid", False)
    _reset_and_add_table("T1")
    cur.gotoEnd(False)
    text.insertString(cur, "tail", False)
    _ctrl_a_whole_doc(t0.getCellByName("A1"))
    html = document_to_content(doc, ctx, scope="selection")
    for token in ("T0", "mid", "T1", "tail"):
        assert token in html, html

    # Nested leading table
    text.setString("")
    outer = _reset_and_add_table("OUTER")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    cell_a1 = outer.getCellByName("A1")
    cell_a1.insertTextContent(cell_a1.getEnd(), nested, False)
    nested.getCellByName("A1").setString("INNER")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "tail", False)
    _ctrl_a_whole_doc(nested.getCellByName("A1"), presses=5)
    html = document_to_content(doc, ctx, scope="selection")
    for token in ("OUTER", "INNER", "tail"):
        assert token in html, html

    # ['BEFORE_PARA', T, 'tail'] with a body-text selection starting in T and ending in 'tail'
    # exercises the SwXBodyText form of _table_start_range (SwCursor::IsSelOvr forbids
    # Shift+Down from leaving a table, so pass the range directly).
    from types import SimpleNamespace

    text.setString("BEFORE_PARA")
    tbl = _reset_and_add_table("T0")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "tail", False)
    body_sel = SimpleNamespace(
        getText=lambda: text,
        getStart=lambda: tbl.getCellByName("A1").getStart(),
        getEnd=lambda: text.getEnd(),
    )
    assert uno_read(lambda: text.createTextCursorByRange(body_sel.getStart()), None) is None
    html = document_to_content(doc, ctx, scope="selection", selection=body_sel)
    assert "T0" in html and "tail" in html and "BEFORE_PARA" not in html, html

    # In-cell selection unchanged.
    cell_cur = tbl.getCellByName("A1").createTextCursor()
    cell_cur.gotoStart(False)
    cell_cur.gotoEnd(True)
    controller.select(cell_cur)
    html_cell = document_to_content(doc, ctx, scope="selection")
    assert "T0" in html_cell and "tail" not in html_cell, html_cell


@native_test
@with_native_doc("writer")
def test_html_export_hides_multi_para_deletion_in_range_selection_table_links_ruby_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_string_without_tracked_deletions
    from plugin.tests.testing_utils import strike_across_paragraphs
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    strike_across_paragraphs(doc, text)

    # 1. Range read across all paragraphs: no gone.
    full_len = len(get_string_without_tracked_deletions(text))
    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=full_len)
    assert "gone" not in range_html, range_html
    assert "Keep" in range_html and "Tail" in range_html and "After" in range_html

    # 2. Range from Tail's visible offset returns Tail.
    visible_str = get_string_without_tracked_deletions(text)
    tail_off = visible_str.index("Tail")
    tail_html = document_to_content(
        doc, ctx, scope="range", range_start=tail_off, range_end=tail_off + len("Tail")
    )
    assert "Tail" in tail_html and "gone" not in tail_html, tail_html

    # 3. Selection from gone2 paragraph to the end: no gone.
    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    sel_cur = text.createTextCursorByRange(paras[2].getStart())
    sel_cur.gotoRange(text.getEnd(), True)
    doc.getCurrentController().select(sel_cur)
    sel_html = document_to_content(doc, ctx, scope="selection")
    assert "gone" not in sel_html, sel_html
    assert "Tail" in sel_html and "After" in sel_html


@native_test(nightly=True)
@with_native_doc("writer")
def test_range_and_selection_export_keep_pictures_and_names_uno(ctx: Any, doc: Any) -> None:
    import base64
    import os
    import re
    import tempfile
    from plugin.doc.text_helpers import normalize_linebreaks
    from plugin.framework.uno_context import execute_dispatch
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.html_export import document_to_content

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)

    def _add_pic(target_text: Any, anchor_type: Any, name: str, at_end: bool = True) -> None:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", anchor_type)
        g.setPropertyValue("Width", 400)
        g.setPropertyValue("Height", 400)
        cur = target_text.createTextCursor()
        if at_end:
            cur.gotoEnd(False)
        else:
            cur.gotoStart(False)
        target_text.insertTextContent(cur, g, False)
        g.setName(name)

    def _img_ids(html: str) -> list[str]:
        return re.findall(r'<(?:div|span)\b[^>]*\bid="([^"]+)"[^>]*>\s*(?:<p\b[^>]*>\s*)?<img\b', html)

    try:
        text = doc.getText()
        controller = doc.getCurrentController()

        # 1. Earlier picture shifts automatic names; range & selection keep real names across 3 anchors.
        for anchor_type in (AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH):
            tag = anchor_type.value
            text.setString("intro")
            _add_pic(text, AT_PARAGRAPH, f"EarlierPic_{tag}")
            cur = text.createTextCursor()
            cur.gotoEnd(False)
            text.insertControlCharacter(cur, 0, False)
            cur.gotoEnd(False)
            text.insertString(cur, "one ", False)
            _add_pic(text, anchor_type, f"PicA_{tag}")
            cur.gotoEnd(False)
            text.insertString(cur, " two ", False)
            _add_pic(text, anchor_type, f"PicB_{tag}")
            cur.gotoEnd(False)
            text.insertString(cur, " three", False)

            full_html = document_to_content(doc, ctx, scope="full", include_images=False)
            full_ids = _img_ids(full_html)
            assert f"PicA_{tag}" in full_ids and f"PicB_{tag}" in full_ids, full_html

            # Range read covering the second paragraph.
            full_str = normalize_linebreaks(text.getString())
            p2_start = full_str.index("one")
            range_html = document_to_content(
                doc, ctx, scope="range", range_start=p2_start, range_end=len(full_str), include_images=False
            )
            assert _img_ids(range_html) == [f"PicA_{tag}", f"PicB_{tag}"], range_html

            # Selection read over the second paragraph.
            sel_cur = text.createTextCursor()
            sel_cur.gotoEnd(False)
            sel_cur.gotoStartOfParagraph(True)
            controller.select(sel_cur)
            sel_html = document_to_content(doc, ctx, scope="selection", include_images=False)
            assert _img_ids(sel_html) == [f"PicA_{tag}", f"PicB_{tag}"], sel_html

        # 2. Selection write-back keeps both pictures, off and recorded + Accept.
        text.setString("")
        text.insertString(text.getStart(), "one ", False)
        _add_pic(text, AS_CHARACTER, "SelA")
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertString(cur, " two ", False)
        _add_pic(text, AS_CHARACTER, "SelB")
        cur.gotoEnd(False)
        text.insertString(cur, " three", False)

        sel_cur = text.createTextCursor()
        sel_cur.gotoStart(False)
        sel_cur.gotoEnd(True)
        controller.select(sel_cur)
        sel_html = document_to_content(doc, ctx, scope="selection", include_images=False)
        tctx = native_writer_tool_context(doc, ctx)
        res = ApplyDocumentContent().execute(
            tctx, target="selection", content=sel_html.replace("three", "THREE")
        )
        assert res.get("status") == "ok", res
        assert doc.getGraphicObjects().getCount() == 2
        after1 = document_to_content(doc, ctx, scope="full", include_images=False)
        assert re.search(r"one.*SelA.*two.*SelB.*THREE", after1, re.DOTALL), after1

        doc.setPropertyValue("RecordChanges", True)
        try:
            sel_cur = text.createTextCursor()
            sel_cur.gotoStart(False)
            sel_cur.gotoEnd(True)
            controller.select(sel_cur)
            sel_html2 = document_to_content(doc, ctx, scope="selection", include_images=False)
            res2 = ApplyDocumentContent().execute(
                tctx, target="selection", content=sel_html2.replace("one", "ONE")
            )
            assert res2.get("status") == "ok", res2
            execute_dispatch(ctx, controller, ".uno:AcceptAllTrackedChanges")
            assert doc.getGraphicObjects().getCount() == 2
            after2 = document_to_content(doc, ctx, scope="full", include_images=False)
            assert re.search(r"ONE.*<img\b.*two.*<img\b.*THREE", after2, re.DOTALL), after2
        finally:
            doc.setPropertyValue("RecordChanges", False)

        # 3. Image-only first paragraph is included at range_start=0.
        text.setString("")
        _add_pic(text, AT_PARAGRAPH, "FirstParaPic", at_end=False)
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "after", False)
        r0 = document_to_content(doc, ctx, scope="range", range_start=0, range_end=3, include_images=False)
        assert "FirstParaPic" in _img_ids(r0), r0

        # 4. Cell picture in range and selection reads (AS_CHARACTER and AT_PARAGRAPH).
        text.setString("")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(text.getStart(), tbl, False)
        cell = tbl.getCellByName("A1")
        cell.setString("cell")
        _add_pic(cell, AT_PARAGRAPH, "CellPicPara")
        _add_pic(cell, AS_CHARACTER, "CellPicInline")
        r_cell = document_to_content(doc, ctx, scope="range", range_start=0, range_end=10, include_images=False)
        assert {"CellPicPara", "CellPicInline"}.issubset(_img_ids(r_cell)), r_cell
        cell_cur = cell.createTextCursor()
        cell_cur.gotoStart(False)
        cell_cur.gotoEnd(True)
        controller.select(cell_cur)
        s_cell = document_to_content(doc, ctx, scope="selection", include_images=False)
        assert {"CellPicPara", "CellPicInline"}.issubset(_img_ids(s_cell)), s_cell

        # 5. Formula paragraph with a picture in range and selection reads (_copy_formula_runs).
        text.setString("")
        math_obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        math_obj.CLSID = "078B7ABA-54FC-457F-8551-6147e776a997"
        text.insertTextContent(text.getStart(), math_obj, False)
        math_obj.getEmbeddedObject().Formula = "x^2"
        _add_pic(text, AS_CHARACTER, "FormulaPic")
        r_math = document_to_content(doc, ctx, scope="range", range_start=0, range_end=5, include_images=False)
        assert "FormulaPic" in _img_ids(r_math), r_math
        sel_math = text.createTextCursor()
        sel_math.gotoStart(False)
        sel_math.gotoEnd(True)
        controller.select(sel_math)
        s_math = document_to_content(doc, ctx, scope="selection", include_images=False)
        assert "FormulaPic" in _img_ids(s_math), s_math
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_html_export_range_over_struck_table_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_string_without_tracked_deletions
    from plugin.tests.testing_utils import strike_across_table
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    strike_across_table(doc, text)

    vis_len = len(get_string_without_tracked_deletions(text))
    html_tbl = document_to_content(doc, ctx, scope="range", range_start=0, range_end=vis_len)
    assert "<table" not in html_tbl.lower(), html_tbl
    assert "CellGone" not in html_tbl, html_tbl


@native_test
@with_native_doc("writer")
def test_html_export_full_read_skips_mid_deletion_outline_link_uno(ctx: Any, doc: Any) -> None:
    import re
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    c = text.createTextCursor()
    text.insertString(c, "KeepHeading", False)
    c.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertControlCharacter(c, 0, False)
    c.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(c, "StartGone", False)
    text.insertControlCharacter(c, 0, False)
    text.insertString(c, "StruckLink", False)
    c.gotoStartOfParagraph(True)
    c.setPropertyValue("HyperLinkURL", "#KeepHeading|outline")
    c.gotoEndOfParagraph(False)
    text.insertControlCharacter(c, 0, False)
    text.insertString(c, "EndGone ", False)
    text.insertString(c, "LiveLink", False)
    c.goLeft(len("LiveLink"), True)
    c.setPropertyValue("HyperLinkURL", "#KeepHeading|outline")

    # Strike from StartGone (plain text) through EndGone; StruckLink sits in the middle para.
    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    d = text.createTextCursorByRange(paras[1].getStart())
    e = text.createTextCursorByRange(paras[3].getStart())
    e.goRight(len("EndGone "), False)
    d.gotoRange(e, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        d.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert doc.getRedlines().getCount() == 1
    mid_enum = paras[2].createEnumeration()
    while enum_has_more(mid_enum):
        assert mid_enum.nextElement().getPropertyValue("TextPortionType") != "Redline"

    full_html = document_to_content(doc, ctx, scope="full")
    m = re.search(r'<a\b[^>]*\bhref="([^"]*)"[^>]*>LiveLink</a>', full_html)
    assert m is not None, full_html
    assert m.group(1) in ("#KeepHeading|outline", "#KeepHeading%7Coutline"), m.group(1)


@native_test
@with_native_doc("writer")
def test_html_export_full_read_skips_mid_deletion_ruby_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    rc = text.createTextCursor()
    text.insertString(rc, "start", False)
    text.insertControlCharacter(rc, 0, False)
    text.insertString(rc, "漢", False)
    rc.gotoStartOfParagraph(True)
    rc.setPropertyValue("RubyText", "かん")
    rc.gotoEndOfParagraph(False)
    text.insertControlCharacter(rc, 0, False)
    text.insertString(rc, "end 漢", False)

    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    d = text.createTextCursorByRange(paras[0].getStart())
    e = text.createTextCursorByRange(paras[2].getStart())
    e.goRight(len("end "), False)
    d.gotoRange(e, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        d.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert doc.getRedlines().getCount() == 1
    mid_enum = paras[1].createEnumeration()
    while enum_has_more(mid_enum):
        assert mid_enum.nextElement().getPropertyValue("TextPortionType") != "Redline"

    ruby_html = document_to_content(doc, ctx, scope="full")
    assert "<ruby>" not in ruby_html, ruby_html


@native_test
@with_native_doc("writer")
def test_full_html_joins_deleted_paragraph_breaks_and_list_joins_uno(ctx, doc):
    import re
    from plugin.doc.text_helpers import get_string_without_tracked_deletions
    from plugin.tests.testing_utils import strike_across_paragraphs
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    strike_across_paragraphs(doc, text)
    redline_count = doc.getRedlines().getCount()
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    frames_before = desktop.getFrames().getCount()

    html = document_to_content(doc, ctx, scope="full")
    assert doc.getRedlines().getCount() == redline_count
    assert desktop.getFrames().getCount() == frames_before
    p_texts = re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.DOTALL)
    assert any("Start" in p and "Tail" in p for p in p_texts), html
    assert len(p_texts) == 3, html

    full_len = len(get_string_without_tracked_deletions(text))
    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=full_len)
    range_ps = re.findall(r"<p\b[^>]*>(.*?)</p>", range_html, re.DOTALL)
    assert any("Start" in p and "Tail" in p for p in range_ps), range_html
    assert len(range_ps) == 3, range_html

    # List join: 3 numbered items, strike across middle item (deletes both breaks -> one item).
    text.setString("")
    cur = text.createTextCursor()
    for idx, label in enumerate(("One", "Two", "Three")):
        if idx > 0:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, label, False)
        cur.gotoStartOfParagraph(False)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        cur.gotoEndOfParagraph(False)

    enum = text.createEnumeration()
    items = []
    while enum_has_more(enum):
        items.append(enum.nextElement())
    d_cur = text.createTextCursorByRange(items[0].getEnd())
    d_cur.gotoRange(items[2].getStart(), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        d_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    list_html = document_to_content(doc, ctx, scope="full")
    li_texts = re.findall(r"<li\b[^>]*>(.*?)</li>", list_html, re.DOTALL)
    assert len(li_texts) == 1 and "One" in li_texts[0] and "Three" in li_texts[0], list_html

    # Range read over a deleted break whose continuation starts with an astral emoji keeps bold aligned.
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "")
    text.insertString(cur, "Intro old", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "old 🙂 ", False)
    b_start = cur.getEnd()
    text.insertString(cur, "bold", False)
    b_cur = text.createTextCursorByRange(b_start)
    b_cur.gotoRange(cur.getEnd(), True)
    b_cur.setPropertyValue("CharWeight", 150.0)
    cur.gotoEnd(False)
    cur.setPropertyValue("CharWeight", 100.0)
    text.insertString(cur, " tail", False)

    enum2 = text.createEnumeration()
    a0 = enum2.nextElement()
    a1 = enum2.nextElement()
    d2 = text.createTextCursorByRange(a0.getStart())
    d2.goRight(len("Intro"), False)
    d2_end = text.createTextCursorByRange(a1.getStart())
    d2_end.goRight(len("old"), False)
    d2.gotoRange(d2_end, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        d2.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    astral_len = len(get_string_without_tracked_deletions(text))
    astral_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=astral_len)
    assert re.search(r'<span[^>]*font-weight:\s*bold[^>]*>bold</span>', astral_html), astral_html
    assert "Intro 🙂 " in re.sub(r"<[^>]+>", "", astral_html), astral_html


@native_test
@with_native_doc("writer")
def test_full_html_struck_range_with_comment_stays_one_paragraph_uno(ctx, doc):
    import re
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("Keep struck rest")
    ann_cur = text.createTextCursor()
    ann_cur.gotoStart(False)
    ann_cur.goRight(len("Keep str"), False)
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.setPropertyValue("Author", "Tester")
    ann.setPropertyValue("Content", "note")
    text.insertTextContent(ann_cur, ann, False)

    del_cur = text.createTextCursor()
    del_cur.gotoStart(False)
    del_cur.goRight(len("Keep "), False)
    del_cur.goRight(len("struck ") + 1, True)  # includes annotation anchor
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    html = document_to_content(doc, ctx, scope="full")
    p_texts = re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.DOTALL)
    assert len(p_texts) == 1, html
    assert "Keep" in p_texts[0] and "rest" in p_texts[0], html


@native_test
@with_native_doc("writer")
def test_titled_frame_omits_title_from_content_uno(ctx, doc):
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("TitledFrame")
    frame.setPropertyValue("Title", "SecretFrameTitle")
    frame.setPropertyValue("Width", 2000)
    frame.setPropertyValue("Height", 1000)
    text.insertTextContent(text.getStart(), frame, False)
    frame.getText().setString("FrameBody")

    html = document_to_content(doc, ctx, scope="full")
    assert "FrameBody" in html
    assert "SecretFrameTitle" not in html


def _setup_struck_doc(
    doc: Any,
    paragraphs: list[str],
    del_start: tuple[int, int],
    del_end: tuple[int, int],
    styles: list[str] | None = None,
) -> None:
    """Populate *doc* with *paragraphs* and record a deletion from (p, off) to (p, off)."""
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, p in enumerate(paragraphs):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        if styles:
            cur.setPropertyValue("ParaStyleName", styles[idx])
        if p:
            text.insertString(cur, p, False)

    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    sel = text.createTextCursorByRange(paras[del_start[0]].getStart())
    if del_start[1]:
        sel.goRight(del_start[1], False)
    end_cur = text.createTextCursorByRange(paras[del_end[0]].getStart())
    if del_end[1]:
        end_cur.goRight(del_end[1], False)
    sel.gotoRange(end_cur, True)
    doc.setPropertyValue("RecordChanges", True)
    sel.setString("")


def _block_styles_and_texts(html: str) -> list[tuple[str | None, str]]:
    import html as _html
    import re

    out: list[tuple[str | None, str]] = []
    for tag, attrs, inner in re.findall(r"<(p|h[1-6])\b([^>]*)(?<!/)>(.*?)</\1>", html, re.DOTALL):
        m = re.search(r'data-lo-style="([^"]+)"', attrs)
        style = m.group(1) if m else None
        text = _html.unescape(re.sub(r"<[^>]+>", "", inner))
        out.append((style, text))
    return out


@native_test(nightly=True)
@with_native_doc("writer")
def test_struck_paragraphs_omitted_full_and_range_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    four_styles = ["Heading 1", "Standard", "Quotations", "Text body"]
    two_styles = ["Heading 1", "Text body"]
    cases = [
        (["AA", "BB", "", "CC"], four_styles, (1, 0), (1, 2), [("Heading1", "AA"), ("Quotations", "\xa0"), ("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (1, 0), (2, 0), [("Heading1", "AA"), ("Quotations", "\xa0"), ("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (0, 2), (1, 2), [("Heading1", "AA"), ("Quotations", "\xa0"), ("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (1, 2), (2, 0), [("Heading1", "AA"), ("Standard", "BB"), ("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (2, 0), (3, 0), [("Heading1", "AA"), ("Standard", "BB"), ("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (0, 0), (3, 0), [("Textbody", "CC")]),
        (["AA", "BB", "", "CC"], four_styles, (0, 2), (2, 0), [("Heading1", "AA"), ("Textbody", "CC")]),
        (["AA", "CC"], two_styles, (0, 2), (1, 2), [("Heading1", "AA")]),
        (["AA", "CC"], two_styles, (0, 0), (1, 2), []),
    ]
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    for paragraphs, styles, d_start, d_end, expected in cases:
        _setup_struck_doc(doc, paragraphs, d_start, d_end, styles=styles)
        redlines_before = doc.getRedlines().getCount()
        frames_before = desktop.getFrames().getCount()
        full_html = document_to_content(doc, ctx, scope="full")
        assert _block_styles_and_texts(full_html) == expected, (paragraphs, d_start, d_end, full_html)
        doc_len = len(read_visible_body(doc)[0])
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=doc_len + 1)
        assert _block_styles_and_texts(range_html) == expected, (paragraphs, d_start, d_end, range_html)
        assert doc.getRedlines().getCount() == redlines_before
        assert desktop.getFrames().getCount() == frames_before


@native_test
@with_native_doc("writer")
def test_commented_deletion_keeps_paragraph_and_list_numbers_uno(ctx: Any, doc: Any) -> None:
    import re
    from plugin.writer.html_export import document_to_content

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    for idx, label in enumerate(("Apple", "Banana split", "Cherry")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, label, False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        found = doc.createSearchDescriptor()
        found.setSearchString(" split")
        hit = doc.findFirst(found)
        hit.setString("")
        # Every review-mode deletion WriterAgent records carries a comment.
        enum = doc.getRedlines().createEnumeration()
        while enum_has_more(enum):
            enum.nextElement().setPropertyValue("RedlineComment", "checked by Bob")
        full_html = document_to_content(doc, ctx, scope="full")
        items = [
            (
                re.sub(r"<[^>]+>", "", lbl).strip(),
                re.sub(r"<[^>]+>", "", body).replace("\xa0", "").strip(),
            )
            for lbl, body in re.findall(r"<li><p[^>]*>(<span[^>]*>[^<]*</span>)(.*?)</p></li>", full_html, re.DOTALL)
        ]
        assert items == [("1.", "Apple"), ("2.", "Banana"), ("3.", "Cherry")], full_html
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_numbered_list_with_struck_middle_item_uno(ctx: Any, doc: Any) -> None:
    import re
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    for idx, label in enumerate(("First", "Middle", "Third")):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, label, False)

    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    doc.setPropertyValue("RecordChanges", True)
    try:
        sel = text.createTextCursorByRange(paras[1].getStart())
        sel.gotoRange(paras[2].getStart(), True)
        sel.setString("")
        full_html = re.sub(r"\n+", "\n", document_to_content(doc, ctx, scope="full")).strip()
        doc_len = len(read_visible_body(doc)[0])
        range_html = re.sub(
            r"\n+", "\n", document_to_content(doc, ctx, scope="range", range_start=0, range_end=doc_len + 1)
        ).strip()
        for label, html in (("full", full_html), ("range", range_html)):
            assert "Middle" not in html, (label, html)
            assert html.count("<ol>") == 1 and html.count("<li>") == 2, (label, html)
            assert 'data-lo-list="Numbering 123"' in html, (label, html)
            items = [
                (
                    re.sub(r"<[^>]+>", "", lbl).strip(),
                    re.sub(r"<[^>]+>", "", body).replace("\xa0", "").strip(),
                )
                for lbl, body in re.findall(r"<li><p[^>]*>(<span[^>]*>[^<]*</span>)(.*?)</p></li>", html, re.DOTALL)
            ]
            assert items == [("1.", "First"), ("3.", "Third")], (label, html)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_multi_paragraph_deletion_exact_output_uno(ctx: Any, doc: Any) -> None:
    import re
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    _setup_struck_doc(doc, ["Keep before", "Deleted 1", "Deleted 2", "Deleted 3", "Keep after"], (1, 0), (4, 0))
    expected = (
        '<p data-lo-style="Standard">Keep before</p>\n'
        '<p data-lo-style="Standard">Keep after</p>'
    )
    full_html = re.sub(r"\n+", "\n", document_to_content(doc, ctx, scope="full")).strip()
    doc_len = len(read_visible_body(doc)[0])
    range_html = re.sub(
        r"\n+", "\n", document_to_content(doc, ctx, scope="range", range_start=0, range_end=doc_len + 1)
    ).strip()
    assert full_html == expected, full_html
    assert range_html == expected, range_html


@native_test
@with_native_doc("writer")
def test_struck_text_with_live_paragraph_anchored_image_kept_uno(ctx: Any, doc: Any) -> None:
    import base64
    import os
    import tempfile
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(png)
        img_path = f.name

    try:
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "AA", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "BB", False)
        graphic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        graphic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        graphic.setPropertyValue(
            "AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AT_PARAGRAPH")
        )
        cur.gotoStartOfParagraph(False)
        text.insertTextContent(cur, graphic, False)

        enum = text.createEnumeration()
        paras = []
        while enum_has_more(enum):
            paras.append(enum.nextElement())
        sel = text.createTextCursorByRange(paras[1].getStart())
        sel.gotoEndOfParagraph(True)
        doc.setPropertyValue("RecordChanges", True)
        sel.setString("")

        full_html = document_to_content(doc, ctx, scope="full", include_images=True)
        doc_len = len(read_visible_body(doc)[0])
        range_html = document_to_content(
            doc, ctx, scope="range", range_start=0, range_end=doc_len + 1, include_images=True
        )
        assert "<img" in full_html, full_html
        assert "<img" in range_html, range_html
        assert "BB" not in full_html and "BB" not in range_html
        assert read_visible_body(doc)[2] == []
    finally:
        os.unlink(img_path)


@native_test(nightly=True)
@with_native_doc("writer")
def test_exported_blocks_match_accepted_paragraph_count_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content

    cases = [
        (["AA", "BB", "", "CC"], (1, 0), (2, 0)),
        (["AA", "BB", "", "CC"], (1, 2), (2, 0)),
        (["AA", "BB", "", "CC"], (2, 0), (3, 0)),
        (["AA", "BB", "", "CC"], (0, 2), (2, 0)),
        (["AA", "BB", "", "CC"], (0, 0), (3, 0)),
        (["AA", "CC"], (0, 2), (1, 2)),
        (["AA", "CC"], (0, 2), (1, 0)),
    ]
    for paragraphs, d_start, d_end in cases:
        _setup_struck_doc(doc, paragraphs, d_start, d_end)
        blocks = _block_styles_and_texts(document_to_content(doc, ctx, scope="full"))
        accept_all_changes(doc, ctx)
        enum = doc.getText().createEnumeration()
        accepted_count = 0
        while enum_has_more(enum):
            enum.nextElement()
            accepted_count += 1
        assert len(blocks) == accepted_count, (paragraphs, d_start, d_end, blocks, accepted_count)

    # Text struck without its paragraph break is also omitted, though Accept All leaves an empty paragraph.
    text_only_cases = [
        (["AA", "BB", "", "CC"], (1, 0), (1, 2), 3, 4),
        (["AA", "CC"], (0, 0), (1, 2), 0, 1),
    ]
    for paragraphs, d_start, d_end, expected_exported, expected_accepted in text_only_cases:
        _setup_struck_doc(doc, paragraphs, d_start, d_end)
        blocks = _block_styles_and_texts(document_to_content(doc, ctx, scope="full"))
        assert len(blocks) == expected_exported, (paragraphs, d_start, d_end, blocks)
        accept_all_changes(doc, ctx)
        enum = doc.getText().createEnumeration()
        accepted_count = 0
        while enum_has_more(enum):
            enum.nextElement()
            accepted_count += 1
        assert accepted_count == expected_accepted, (paragraphs, d_start, d_end, accepted_count)


@native_test
@with_native_doc("writer")
def test_whole_doc_strike_list_and_heading_omitted_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content

    # Whole-document strike of two paragraphs must not leak struck text via StarWriter fallback.
    _setup_struck_doc(doc, ["FirstGone", "SecondGone"], (0, 0), (1, 10))
    whole_html = document_to_content(doc, ctx, scope="full")
    assert whole_html == "", whole_html

    # Struck numbered list item and struck Heading 1 are omitted.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "StruckH1", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
    text.insertString(cur, "StruckItem", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("NumberingStyleName", "")
    text.insertString(cur, "LiveTail", False)

    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        paras.append(enum.nextElement())
    doc.setPropertyValue("RecordChanges", True)
    for idx in (0, 1):
        c = text.createTextCursorByRange(paras[idx].getStart())
        c.gotoEndOfParagraph(True)
        c.setString("")
    html = document_to_content(doc, ctx, scope="full")
    assert html == '<p data-lo-style="Standard">LiveTail</p>', html


@native_test
@with_native_doc("writer")
def test_full_html_struck_run_keeps_direct_formatting_uno(ctx, doc):
    import re

    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "BoldPara", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Keep StruckRun", False)

    bold_cur = text.createTextCursorByRange(text.getStart())
    bold_cur.gotoEndOfParagraph(True)
    bold_cur.setPropertyValue("CharWeight", 150.0)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = text.createTextCursor()
        del_cur.gotoEnd(False)
        del_cur.goLeft(len("StruckRun"), True)
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    html = document_to_content(doc, ctx, scope="full")
    assert "StruckRun" not in html
    blocks = re.findall(r"<p\b.*?</p>", re.sub(r"\s+", " ", html))
    bold_block = next(b for b in blocks if "BoldPara" in b)
    keep_block = next(b for b in blocks if "Keep" in b)
    bold_open = bold_block.split(">", 1)[0]
    keep_open = keep_block.split(">", 1)[0]
    assert "data-lo-para=" in bold_open and "font-weight:bold" in bold_open, bold_block
    assert "data-lo-para=" not in keep_open, keep_block


_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _insert_tiny_png(doc: Any, target_text: Any, cursor: Any, anchor_type: Any, name: str) -> str:
    import base64
    import os
    import tempfile

    png = base64.b64decode(_TINY_PNG_B64)
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(png)
    g = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
    g.setPropertyValue("AnchorType", anchor_type)
    g.setPropertyValue("Width", 400)
    g.setPropertyValue("Height", 400)
    target_text.insertTextContent(cursor, g, False)
    g.setName(name)
    return img_path


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_delete_table_omitted_from_full_and_range_reads_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_document_length
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content
    from plugin.writer.specialized.tables import TableDelete

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Before", False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(cur, tbl, False)
    tbl.setName("DelTbl")
    tbl.getCellByName("A1").setString("CellOne")
    tbl.getCellByName("B2").setString("CellTwo")
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "After", False)

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableDelete().execute(tctx, name="DelTbl")
        assert res["status"] == "ok", res
        len_before = get_document_length(doc)
        full_html = document_to_content(doc, ctx, scope="full")
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len_before)
        assert get_document_length(doc) == len_before
        for html in (full_html, range_html):
            assert "<table" not in html, html
            assert "CellOne" not in html, html
            assert "CellTwo" not in html, html
            assert "Before" in html and "After" in html, html
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert doc.getTextTables().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_body_with_only_struck_table_returns_empty_full_read_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.html_export import document_to_content
    from plugin.writer.specialized.tables import TableDelete

    text = doc.getText()
    cur = text.createTextCursor()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    tbl.setName("OnlyTbl")
    tbl.getCellByName("A1").setString("SECRET")

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableDelete().execute(tctx, name="OnlyTbl")
        assert res["status"] == "ok", res
        warnings: list[str] = []
        html = document_to_content(doc, ctx, scope="full", walk_warnings=warnings)
        assert warnings == [], warnings
        assert html == "", repr(html)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_nested_delete_table_omitted_from_full_and_range_reads_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_document_length
    from plugin.writer.html_export import document_to_content
    from plugin.writer.specialized.tables import TableDelete

    text = doc.getText()
    cur = text.createTextCursor()
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 1)
    text.insertTextContent(cur, outer, False)
    outer.setName("OuterTbl")
    host_cell = outer.getCellByName("A1")
    host_cur = host_cell.createTextCursor()
    host_cell.insertString(host_cur, "HostText", False)
    host_cell.insertControlCharacter(host_cur, 0, False)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host_cell.insertTextContent(host_cur, inner, False)
    inner.setName("InnerTbl")
    inner.getCellByName("A1").setString("InnerGone")

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableDelete().execute(tctx, name="InnerTbl")
        assert res["status"] == "ok", res
        full_html = document_to_content(doc, ctx, scope="full")
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc))
        for html in (full_html, range_html):
            assert "HostText" in html, html
            assert "InnerGone" not in html, html
            assert html.count("<table") == 1, html
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_row_and_struck_cell_para_omission_agrees_in_full_and_range_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_document_length
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 1)
    text.insertTextContent(cur, tbl, False)
    tbl.setName("RowTbl")

    a1 = tbl.getCellByName("A1")
    c1 = a1.createTextCursor()
    a1.insertString(c1, "Top", False)
    a1.insertControlCharacter(c1, 0, False)
    a1.insertString(c1, "MidGone", False)
    a1.insertControlCharacter(c1, 0, False)
    a1.insertString(c1, "Bot", False)
    a2 = tbl.getCellByName("A2")
    a2.setString("Row2Gone")

    doc.setPropertyValue("RecordChanges", True)
    try:
        # Strike MidGone (middle paragraph of A1)
        del_cur = a1.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.gotoNextParagraph(False)
        del_cur.gotoEndOfParagraph(True)
        del_cur.setString("")
        # Delete row 2 via dispatch
        doc.getCurrentController().select(a2.getStart())
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:DeleteRows")

        full_html = document_to_content(doc, ctx, scope="full")
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc))
        assert "Row2Gone" not in full_html and "Row2Gone" not in range_html
        assert full_html.count("<tr") == 2 and range_html.count("<tr") == 2
        assert _block_styles_and_texts(full_html) == [(None, "Top"), (None, "Bot")], full_html
        assert _block_styles_and_texts(range_html) == [(None, "Top"), (None, "Bot")], range_html
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_struck_as_character_image_only_table_omitted_uno(ctx: Any, doc: Any) -> None:
    import os
    from plugin.doc.text_helpers import DeletionState, get_document_length
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content
    from plugin.writer.range_copy import table_is_struck
    from plugin.writer.specialized.tables import TableDelete

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Lead", False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    tbl.setName("ImgTbl")
    a1 = tbl.getCellByName("A1")
    img_path = _insert_tiny_png(doc, a1, a1.createTextCursor(), AS_CHARACTER, "CellImg")

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableDelete().execute(tctx, name="ImgTbl")
        assert res["status"] == "ok", res
        assert table_is_struck(doc, tbl, DeletionState()) is True
        full_html = document_to_content(doc, ctx, scope="full")
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc))
        assert "<table" not in full_html and "<table" not in range_html
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert doc.getTextTables().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)
        if os.path.exists(img_path):
            os.remove(img_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_deletion_ending_on_inline_image_omitted_in_full_and_range_uno(ctx: Any, doc: Any) -> None:
    import os
    from plugin.doc.text_helpers import get_document_length
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "AA", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "BB", False)
    text.insertControlCharacter(cur, 0, False)
    img_path = _insert_tiny_png(doc, text, cur, AS_CHARACTER, "InlineEndImg")
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "CC", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = text.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.gotoNextParagraph(False)
        del_cur.gotoNextParagraph(True)
        del_cur.gotoEndOfParagraph(True)
        del_cur.setString("")

        full_html = document_to_content(doc, ctx, scope="full", include_images=True)
        range_html = document_to_content(
            doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc), include_images=True
        )
        assert "<img" not in full_html and "<img" not in range_html
        assert _block_styles_and_texts(full_html) == [("Standard", "AA"), ("Standard", "CC")], full_html
        assert _block_styles_and_texts(range_html) == [("Standard", "AA"), ("Standard", "CC")], range_html
    finally:
        doc.setPropertyValue("RecordChanges", False)
        if os.path.exists(img_path):
            os.remove(img_path)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_deletion_spanning_at_paragraph_image_omits_image_in_range_and_accept_uno(ctx: Any, doc: Any) -> None:
    import os
    from plugin.doc.text_helpers import get_document_length
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "AA", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "BB", False)
    img_cur = text.createTextCursorByRange(cur)
    img_path = _insert_tiny_png(doc, text, img_cur, AT_PARAGRAPH, "MidAtParaImg")
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "CC", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "DD", False)

    pre_range_html = document_to_content(
        doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc), include_images=True
    )
    assert "<img" in pre_range_html, pre_range_html

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = text.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.goRight(1, False)
        del_cur.gotoNextParagraph(True)
        del_cur.gotoNextParagraph(True)
        del_cur.goRight(1, True)
        del_cur.setString("")

        full_html = document_to_content(doc, ctx, scope="full", include_images=True)
        range_html = document_to_content(
            doc, ctx, scope="range", range_start=0, range_end=get_document_length(doc), include_images=True
        )
        assert _block_styles_and_texts(full_html) == [
            ("Standard", "AC"), ("Standard", "DD")
        ], full_html
        assert _block_styles_and_texts(range_html) == [
            ("Standard", "AC"), ("Standard", "DD")
        ], range_html
        assert "<img" not in full_html and "<img" not in range_html
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert doc.getGraphicObjects().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)
        if os.path.exists(img_path):
            os.remove(img_path)


@native_test
@with_native_doc("writer")
def test_full_export_includes_hidden_and_conditional_sections_uno(ctx, doc):
    from plugin.framework.html_stripper import html_to_search_text
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "aaa", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "hid", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "cond", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "ccc", False)

    p_cur = text.createTextCursor()
    p_cur.gotoStart(False)
    p_cur.gotoNextParagraph(False)
    p_cur.gotoEndOfParagraph(True)
    sec_plain = doc.createInstance("com.sun.star.text.TextSection")
    sec_plain.setName("PlainHid")
    sec_plain.setPropertyValue("IsVisible", False)
    text.insertTextContent(p_cur, sec_plain, True)

    p_cur.gotoNextParagraph(False)
    p_cur.gotoStartOfParagraph(False)
    p_cur.gotoEndOfParagraph(True)
    sec_cond = doc.createInstance("com.sun.star.text.TextSection")
    sec_cond.setName("CondHid")
    sec_cond.setPropertyValue("Condition", "1 == 1")
    sec_cond.setPropertyValue("IsVisible", False)
    text.insertTextContent(p_cur, sec_cond, True)

    doc.setModified(False)
    full_html = document_to_content(doc, ctx, scope="full")
    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
    assert "display:condition" not in full_html
    assert html_to_search_text(full_html).strip() == html_to_search_text(range_html).strip()
    assert "hid" in full_html and "cond" in full_html
    assert doc.getTextSections().getByName("PlainHid").getPropertyValue("IsVisible") is False
    assert doc.getTextSections().getByName("CondHid").getPropertyValue("IsVisible") is False
    assert doc.isModified() is False


@native_test
@with_native_doc("writer")
def test_range_export_keeps_ruby_after_content_control_uno(ctx, doc):
    from plugin.doc.text_helpers import visible_body_range
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("CTRL 漢字")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(4, True)
    ctrl = doc.createInstance("com.sun.star.text.ContentControl")
    text.insertTextContent(cur, ctrl, True)

    ruby_rng = visible_body_range(doc, 5, 7)
    assert ruby_rng is not None
    ruby_cur = ruby_rng.cursor
    assert ruby_cur.getString() == "漢字"
    ruby_cur.setPropertyValue("RubyText", "かんじ")
    ruby_cur.setPropertyValue("RubyIsAbove", True)
    ruby_cur.setPropertyValue("RubyAdjust", 0)

    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=7)
    assert "<ruby>漢字<rt>かんじ</rt></ruby>" in range_html


@native_test
@with_native_doc("writer")
def test_full_export_rewrites_bare_shapes_and_drops_empty_or_controls_uno(ctx, doc):
    import re
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("Host")

    def _add_shape(service: str, name: str, title: str, label: str = ""):
        shape = doc.createInstance(service)
        shape.setPosition(Point(1000, 1000))
        shape.setSize(Size(3000, 1000))
        text.insertTextContent(text.getEnd(), shape, False)
        shape.setName(name)
        shape.setPropertyValue("Title", title)
        if label:
            shape.setString(label)
        return shape

    _add_shape("com.sun.star.drawing.RectangleShape", "RectText", "TITLE-R1", "TEXT-R1")
    _add_shape("com.sun.star.drawing.RectangleShape", "RectEmpty", "TITLE-R2")
    _add_shape("com.sun.star.drawing.ConnectorShape", "ConnEmpty", "TITLE-C1")
    _add_shape("com.sun.star.drawing.ControlShape", "Ctrl1", "TITLE-CTRL")

    html = document_to_content(doc, ctx, scope="full")
    assert "TITLE-" not in html
    assert "RectEmpty" not in html
    assert "ConnEmpty" not in html
    assert "Ctrl1" not in html
    assert re.search(r'id="RectText"[^>]*>(?:(?!</span>|</div>).)*TEXT-R1', html, re.DOTALL), html
    assert html.count("<p") == 1, html


@native_test
@with_native_doc("writer")
def test_full_export_drops_ole_metadata_and_keeps_preview_and_math_uno(ctx, doc):
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("Before\n")

    for clsid in (
        "12DCAE26-281F-416F-a234-c3086127382e",  # Chart
        "47BBB4CB-CE4C-4E80-a591-42d9ae74950f",  # Calc
    ):
        ole = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        ole.setPropertyValue("CLSID", clsid)
        text.insertTextContent(text.getEnd(), ole, False)

    formula = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    formula.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
    text.insertTextContent(text.getEnd(), formula, False)
    formula.getEmbeddedObject().setPropertyValue("Formula", "a over b")

    import re

    html = document_to_content(doc, ctx, scope="full", include_images=False)
    assert "LibreOffice/" not in html
    assert "background-image:url()" not in html
    assert "base64" not in html
    assert 'id="Object1"' in html
    assert 'id="Object2"' in html
    assert r"\frac{a}{b}" in html
    visible = re.sub(r"<[^>]+>", " ", html).split()
    assert sorted(visible) == [r"$\frac{a}{b}$", "Before"], visible


@native_test
@with_native_doc("writer")
@roundtrip
def test_range_export_keeps_picture_and_surrounding_text_links_uno(ctx, doc):
    import os
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    for anchor_type in (AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH):
        for i in range(doc.getGraphicObjects().getCount() - 1, -1, -1):
            doc.getGraphicObjects().getByIndex(i).dispose()
        text.setString("first ")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(5, True)
        cur.setPropertyValue("HyperLinkURL", "https://text/l")
        cur.collapseToEnd()
        cur.goRight(1, False)
        img_path = _insert_tiny_png(doc, text, cur, anchor_type, "PicLink")
        try:
            doc.getGraphicObjects().getByIndex(0).setPropertyValue("HyperLinkURL", "https://pic/l")
            text.insertString(text.getEnd(), " other", False)
            ocur = text.createTextCursor()
            ocur.gotoEnd(False)
            ocur.goLeft(5, True)
            ocur.setPropertyValue("HyperLinkURL", "https://other/o")
            html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
            expected = (
                ["https://pic/l", "https://text/l", "https://other/o"]
                if anchor_type == AT_PARAGRAPH
                else ["https://text/l", "https://pic/l", "https://other/o"]
            )
            assert _hrefs(html) == expected, (anchor_type, html)
        finally:
            os.unlink(img_path)

    # Unlinked AS_CHARACTER picture inside a text link followed by a different link.
    for i in range(doc.getGraphicObjects().getCount() - 1, -1, -1):
        doc.getGraphicObjects().getByIndex(i).dispose()
    text.setString("before after other")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(12, True)
    cur.setPropertyValue("HyperLinkURL", "https://text/l")
    cur.collapseToStart()
    cur.goRight(7, False)
    img_path = _insert_tiny_png(doc, text, cur, AS_CHARACTER, "UnlinkedInside")
    try:
        ocur = text.createTextCursor()
        ocur.gotoEnd(False)
        ocur.goLeft(5, True)
        ocur.setPropertyValue("HyperLinkURL", "https://other/o")
        html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
        assert _hrefs(html) == ["https://text/l", "https://text/l", "https://other/o"], html
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
@roundtrip
def test_outline_picture_link_and_text_outline_link_restore_uno(ctx, doc):
    import os
    from plugin.writer.html_export import document_to_content

    text = doc.getText()
    text.setString("Heading Target\nGo ")
    hcur = text.createTextCursor()
    hcur.gotoStart(False)
    hcur.setPropertyValue("ParaStyleName", "Heading 1")
    ecur = text.createTextCursor()
    ecur.gotoEnd(False)
    ecur.goLeft(2, True)
    ecur.setPropertyValue("HyperLinkURL", "#1.Heading%20Target|outline")
    ecur.collapseToEnd()
    img_path = _insert_tiny_png(doc, text, ecur, AS_CHARACTER, "PicOutline")
    try:
        doc.getGraphicObjects().getByIndex(0).setPropertyValue("HyperLinkURL", "#1.Heading%20Target|outline")
        full_html = document_to_content(doc, ctx, scope="full")
        range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=len(text.getString()))
        assert _hrefs(full_html) == ["#1.Heading%20Target|outline", "#1.Heading%20Target|outline"], full_html
        assert _hrefs(range_html) == ["#1.Heading%20Target|outline", "#1.Heading%20Target|outline"], range_html
    finally:
        os.unlink(img_path)


# Heavy fixture (560 shared-list items, failed XHTML pass + StarWriter fallback, then range read);
# takes ~19 s on Linux CI and runs ~2x slower over Windows URP.
@native_test(nightly=True)
def test_shared_list_full_read_hides_tracked_deletions_uno(ctx):
    """Shared-list XHTML fallback hides pending deletions and points at scope='range'."""
    import os
    import tempfile

    from plugin.app import get_services
    from plugin.framework.tool import ToolContext
    from plugin.writer.get_document_content import GetDocumentContent
    from tests.writer.redlined_contract_fixture import DELETED, INSERTED, build_redlined_contract

    contract = build_redlined_contract(
        articles=20,
        sections=4,
        clauses=7,
        tables=2,
        multi_every=40,
        shared_list=True,
    )
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "shared_list.fodt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(contract.xml)
        url = uno.systemPathToFileUrl(path)
        desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        hidden = PropertyValue()
        hidden.Name, hidden.Value = "Hidden", True
        doc = desktop.loadComponentFromURL(url, "_blank", 0, (hidden,))
        assert doc is not None
        tool_ctx = None
        try:
            tool_ctx = ToolContext(doc, ctx, "writer", get_services(), "test")
            get_content = GetDocumentContent()

            # Relies on odf2xhtml countListItem recursion hitting xsltMaxDepth on 560 shared-style items;
            # if LibreOffice fixes that recursion, retarget this test to whatever triggers fallback.
            full_res = get_content.execute(tool_ctx, scope="full", max_chars=500000)
            assert full_res.get("status") == "ok", full_res
            assert full_res.get("warning"), full_res
            full_content = full_res.get("content") or ""
            assert DELETED.strip() not in full_content
            assert "whole struck clause" not in full_content
            assert INSERTED.strip() in full_content
            assert "Clause 1:" in full_content

            range_res = get_content.execute(tool_ctx, scope="range", start=0, end=5000)
            assert range_res.get("status") == "ok", range_res
            assert not range_res.get("warning"), range_res
            assert "data-lo-style" in (range_res.get("content") or "")
        finally:
            tool_ctx = None
            TestingFactory.close_doc(doc)
            doc = None


@native_test
@with_native_doc("writer")
def test_full_read_with_pending_deletions_leaves_document_unchanged_uno(ctx: Any, doc: Any) -> None:
    """Full reads of a document with pending deletions keep styles, bookmarks, and modified state."""
    from plugin.writer import html_export

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()

    def add_para(content: str, style: str, *, bookmark: str | None = None, first: bool = False) -> None:
        if not first:
            text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
        cur.setPropertyValue("ParaStyleName", style)
        text.insertString(cur, content, False)
        if bookmark:
            bm = doc.createInstance("com.sun.star.text.Bookmark")
            bm.setName(bookmark)
            bm_cur = text.createTextCursorByRange(cur.getEnd())
            bm_cur.gotoStartOfParagraph(False)
            bm_cur.gotoRange(cur.getEnd(), True)
            text.insertTextContent(bm_cur, bm, True)

    add_para("Opening paragraph.", "Text body", first=True)
    add_para("This whole clause is struck.", "Text body", bookmark="BM_struck")
    add_para("Fees", "Heading 1")
    add_para("Alice owes fees.", "Text body", bookmark="BM_alice")

    paras: list[Any] = []
    enum = text.createEnumeration()
    while enum_has_more(enum):
        paras.append(enum.nextElement())

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_p2 = text.createTextCursorByRange(paras[1].getStart())
        del_p2.gotoEndOfParagraph(True)
        del_p2.goRight(1, True)  # include the trailing paragraph mark
        del_p2.setString("")

        del_alice = text.createTextCursorByRange(paras[3].getStart())
        del_alice.goRight(6, True)  # "Alice "
        del_alice.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    doc.setModified(False)

    def para_styles() -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        enum = text.createEnumeration()
        while enum_has_more(enum):
            p = enum.nextElement()
            out.append((p.getPropertyValue("ParaStyleName"), p.getString()))
        return out

    styles_before = para_styles()
    redlines_before = doc.getRedlines().getCount()
    assert set(doc.getBookmarks().getElementNames()) == {"BM_alice", "BM_struck"}

    html1 = html_export.document_to_content(doc, ctx, scope="full")
    html2 = html_export.document_to_content(doc, ctx, scope="full")

    assert para_styles() == styles_before, (para_styles(), styles_before)
    assert set(doc.getBookmarks().getElementNames()) == {"BM_alice", "BM_struck"}, doc.getBookmarks().getElementNames()
    assert doc.getRedlines().getCount() == redlines_before, (doc.getRedlines().getCount(), redlines_before)
    assert doc.isModified() is False, doc.isModified()
    assert html1 == html2
    assert "Fees" in html1, html1
    assert "This whole clause is struck." not in html1, html1

    reject_all_changes(doc, ctx)
    restored = para_styles()
    assert restored[1] == ("Text body", "This whole clause is struck."), restored
    assert doc.getBookmarks().hasByName("BM_struck"), doc.getBookmarks().getElementNames()


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_fallback_read_cleans_images_and_refuses_writeback_uno(ctx: Any, doc: Any) -> None:
    """Fallback read embeds/cleans images and apply_content refuses writing it or its blocks back."""
    import glob
    import os
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()

    # Footnote paragraph
    text.insertString(cur, "Footnote anchor here.", False)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    fn.setLabel("1")
    text.insertTextContent(cur, fn, False)
    fn.getText().setString("Footnote body.")
    text.insertControlCharacter(cur, 0, False)

    # Page number field paragraph
    text.insertString(cur, "Page field: ", False)
    pg = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    text.insertTextContent(cur, pg, False)
    text.insertControlCharacter(cur, 0, False)

    # Inline picture
    text.insertString(cur, "Picture: ", False)
    img_path = _insert_tiny_png(doc, text, cur, AS_CHARACTER, "LogoPicture")
    try:
        text.insertControlCharacter(cur, 0, False)

        # 800-item bulleted list to trigger XHTML odf2xhtml listItemSibling recursion limit
        cur.setPropertyValue("NumberingStyleName", "List 1")
        for idx in range(800):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, f"Item {idx}", False)

        tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
        temp_dir = tempfile.gettempdir()
        before_pngs = set(glob.glob(os.path.join(temp_dir, "*_html_*")))

        read_res = GetDocumentContent().execute(tctx, scope="full", max_chars=500000)
        assert read_res["status"] == "ok", read_res
        assert read_res.get("warning"), read_res
        after_pngs = set(glob.glob(os.path.join(temp_dir, "*_html_*")))
        assert after_pngs == before_pngs, after_pngs - before_pngs

        content = read_res["content"]
        # Full-document write-back must be refused (FALLBACKS-01).
        full_write = ApplyDocumentContent().execute(tctx, target="full_document", content=content)
        assert full_write["status"] == "error", full_write
        assert full_write["code"] == "INVALID_PARAM", full_write

        # Single-block write-back of the footnote paragraph must be refused (FALLBACKS-02).
        fn_start = content.index("Footnote")
        p_start = content.rindex("<p", 0, fn_start)
        p_end = content.index("</p>", fn_start) + len("</p>")
        fn_block = content[p_start:p_end]
        block_write = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Footnote anchor here.", content=fn_block,
        )
        assert block_write["status"] == "error", block_write
        assert block_write["code"] == "INVALID_PARAM", block_write
        assert doc.getFootnotes().getCount() == 1
        assert doc.getGraphicObjects().getCount() == 1
    finally:
        os.unlink(img_path)


def _heading_anchor_labels(html: str) -> dict[str, str]:
    """Return ``{heading_text: anchor_span_label}`` for every ``<hN><a id="a_...">`` in *html*."""
    from html.parser import HTMLParser

    class _Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.found: dict[str, str] = {}
            self._stack: list[dict[str, Any]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            attr_map = dict(attrs)
            if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self._stack.append({
                    "tag": t,
                    "has_anchor": False,
                    "in_anchor": False,
                    "in_span": False,
                    "label": [],
                    "text": [],
                    "div_depth": 0,
                })
                return
            if not self._stack:
                return
            top = self._stack[-1]
            if t == "div":
                top["div_depth"] += 1
            elif t == "a" and top["div_depth"] == 0 and not top["has_anchor"] and (attr_map.get("id") or "").startswith("a_"):
                top["has_anchor"] = True
                top["in_anchor"] = True
            elif t == "span" and top["in_anchor"]:
                top["in_span"] = True

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t == "a":
                self.handle_starttag(tag, attrs)
                self.handle_endtag(tag)

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if not self._stack:
                return
            top = self._stack[-1]
            if t == top["tag"] and top["div_depth"] == 0:
                entry = self._stack.pop()
                if entry["has_anchor"]:
                    self.found["".join(entry["text"]).strip("\r\n")] = "".join(entry["label"])
            elif t == "div" and top["div_depth"] > 0:
                top["div_depth"] -= 1
            elif t == "span" and top["in_span"]:
                top["in_span"] = False
            elif t == "a" and top["in_anchor"]:
                top["in_anchor"] = False
                top["in_span"] = False

        def handle_data(self, data: str) -> None:
            if not self._stack:
                return
            top = self._stack[-1]
            if top["in_span"]:
                top["label"].append(data)
            elif not top["in_anchor"] and top["div_depth"] == 0:
                top["text"].append(data)

    parser = _Parser()
    parser.feed(html)
    parser.close()
    return parser.found


def _assert_read_labels_match_live(ctx: Any, doc: Any) -> dict[str, str]:
    """Assert full, range, and selection reads show each live heading's ``ListLabelString``."""
    from plugin.doc.text_helpers import (
        DeletionState,
        build_heading_tree,
        iter_elements,
        iter_xtext_paragraphs,
    )
    from plugin.framework.uno_context import supports_service
    from plugin.writer.html_export import document_to_content
    from plugin.writer.html_import_prep import strip_export_heading_numbers
    from plugin.writer.range_copy import is_list_rule

    live_labels: dict[str, str] = {}
    for para, _state in iter_xtext_paragraphs(doc.getText(), DeletionState()):
        level = para.getPropertyValue("OutlineLevel")
        if level <= 0 or is_list_rule(para.getPropertyValue("NumberingStyleName")):
            continue
        title = str(para.getString() or "")
        if not title.strip():
            continue
        live_labels[title] = str(para.getPropertyValue("ListLabelString") or "")

    assert live_labels, "fixture produced no live outline headings"

    # Cross-check body outline paragraphs against build_heading_tree's chapter_number.
    tree_by_text: dict[str, Any] = {}

    def _walk_tree(node: Any) -> None:
        for child in node.get("children", ()):
            if str(child.get("text") or "").strip():
                tree_by_text[child["text"]] = child
            _walk_tree(child)

    _walk_tree(build_heading_tree(doc))
    for el in iter_elements(doc.getText().createEnumeration()):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        if el.getPropertyValue("OutlineLevel") <= 0 or is_list_rule(el.getPropertyValue("NumberingStyleName")):
            continue
        title = str(el.getString() or "")
        if not title.strip():
            continue
        expected_cn = live_labels[title].rstrip(".")
        node = tree_by_text[title]
        if expected_cn:
            assert node.get("chapter_number") == expected_cn, (title, node, expected_cn)
        else:
            assert "chapter_number" not in node, (title, node)

    body_text = doc.getText()
    sel_cur = body_text.createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.gotoEnd(True)
    reads = {
        "full": document_to_content(doc, ctx, scope="full"),
        "range": document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6),
        "selection": document_to_content(doc, ctx, scope="selection", selection=sel_cur),
    }

    full_labels: dict[str, str] = {}
    for scope_name, html in reads.items():
        parsed = _heading_anchor_labels(html)
        for title, expected in live_labels.items():
            assert title in parsed, (scope_name, title, parsed, html)
            assert parsed[title] == expected, (scope_name, title, parsed[title], expected, html)
        assert 'id="a_' not in strip_export_heading_numbers(html), (scope_name, html)
        if scope_name == "full":
            full_labels = parsed
    return full_labels


@native_test
@with_native_doc("writer", reuse=False)
def test_read_heading_numbers_match_live_labels_uno(ctx: Any, doc: Any) -> None:
    """Full, range, and selection reads show live ListLabelString across unnumbered, restarted, table, section, and frame headings."""
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()

    def _add_para(style: str, content: str, *, break_before: bool = True, **props: Any) -> Any:
        if break_before:
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", style)
        cur.setPropertyValue("NumberingIsNumber", True)
        cur.setPropertyValue("ParaIsNumberingRestart", False)
        for k, v in props.items():
            cur.setPropertyValue(k, v)
        start = cur.getStart()
        text.insertString(cur, content, False)
        return start, cur.getEnd()

    _add_para("Standard", "Preamble", break_before=False)
    _add_para("Heading 1", "Chapter One")
    _add_para("Heading 2", "Section Alpha", NumberingIsNumber=False)
    _add_para("Heading 3", "Subsection One")

    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    cell = tbl.getCellByName("A1")
    cell_cur = cell.createTextCursor()
    cell_cur.setPropertyValue("ParaStyleName", "Heading 2")
    cell.insertString(cell_cur, "Cell heading", False)

    cur.gotoEnd(False)
    _add_para("Heading 2", "Section Beta", break_before=False)
    sec_start, _ = _add_para(
        "Heading 1",
        "Chapter Two",
        ParaIsNumberingRestart=True,
        NumberingStartValue=7,
    )
    _, sec_end = _add_para("Heading 2", "Section Gamma")
    _add_para("Standard", "Plain outline", OutlineLevel=2)
    _add_para("Heading 1", "\t")
    _add_para("Heading 1", "Tab\tinside")
    _add_para("Heading 1", "Введение")

    sec_cur = text.createTextCursorByRange(sec_start)
    sec_cur.gotoRange(sec_end, True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("NumberedSection")
    text.insertTextContent(sec_cur, sec, True)

    # Frame titled "<body heading> sidebar" anchored on the preamble paragraph BEFORE
    # body Heading 1 "Chapter One" must not steal its number.
    sidebar_frame = doc.createInstance("com.sun.star.text.TextFrame")
    sidebar_frame.setName("SidebarHeadingFrame")
    sidebar_frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    sidebar_frame.setPropertyValue("Width", 3000)
    sidebar_frame.setPropertyValue("Height", 1200)
    text.insertTextContent(text.getStart(), sidebar_frame, False)
    sf_text = sidebar_frame.getText()
    sf_cur = sf_text.createTextCursor()
    sf_cur.setPropertyValue("ParaStyleName", "Heading 1")
    sf_text.insertString(sf_cur, "Chapter One sidebar", False)

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("HeadingFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setPropertyValue("Width", 3000)
    frame.setPropertyValue("Height", 1200)
    text.insertTextContent(text.getStart(), frame, False)
    f_text = frame.getText()
    f_cur = f_text.createTextCursor()
    f_cur.setPropertyValue("ParaStyleName", "Heading 2")
    f_text.insertString(f_cur, "Frame heading", False)

    enable_chapter_numbering(doc, suffix="")

    # Preconditions: live labels exercise unnumbered skip + restart that odf2xhtml miscounts.
    live_by_text = _live_labels_by_text(doc)
    assert live_by_text["Subsection One"] == "1.1.1", live_by_text
    assert live_by_text["Chapter Two"] == "7", live_by_text

    full_labels = _assert_read_labels_match_live(ctx, doc)
    assert full_labels.get("Chapter One sidebar") == "", full_labels
    assert full_labels.get("Frame heading") == "", full_labels
    assert full_labels.get("Chapter One") == "1", full_labels

    # Confirm the sidebar frame heading was indeed exported before body "Chapter One".
    from plugin.writer.html_export import document_to_content

    full_html = document_to_content(doc, ctx, scope="full")
    assert full_html.index("Chapter One sidebar") < full_html.index('id="a_1_Chapter_One"'), full_html


def _live_labels_by_text(doc: Any) -> dict[str, str]:
    """Return ``{paragraph_text: ListLabelString}`` for every top-level body paragraph."""
    live_by_text: dict[str, str] = {}
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.Paragraph"):
            live_by_text[str(el.getString() or "")] = str(el.getPropertyValue("ListLabelString") or "")
    return live_by_text


@native_test
def test_read_heading_numbers_word_legal_docx_uno(ctx: Any) -> None:
    """Word legal numbering (isLgl) and unnumbered Heading 1 match live ListLabelString across read scopes."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_legal_headings.docx"
        write_word_legal_headings(path)
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            live_by_text = _live_labels_by_text(doc)
            assert live_by_text["Interpretation rules"] == "1.1", live_by_text
            assert live_by_text["Unnumbered heading one"] == "", live_by_text
            _assert_read_labels_match_live(ctx, doc)


@native_test
def test_word_unnumbered_heading_reads_unnumbered_and_full_write_keeps_labels_uno(ctx: Any) -> None:
    """Word heading with numId=0 emits data-lo-list-unnumbered on full/range reads and stays unnumbered on write."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_legal_headings.docx"
        write_word_legal_headings(path)
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            full_html = html_export.document_to_content(doc, ctx, scope="full")
            range_html = html_export.document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6)
            for label, html in (("full", full_html), ("range", range_html)):
                matching_lines = [line for line in html.splitlines() if "Unnumbered heading one" in line]
                assert len(matching_lines) == 1, (label, matching_lines, html)
                assert 'data-lo-list-unnumbered="true"' in matching_lines[0], (label, matching_lines[0])
                assert html.count("data-lo-list-unnumbered") == 1, (label, html)

            tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native", doc_type="writer")
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=full_html)
            assert res["status"] == "ok", res
            warnings = [w for w in (res.get("warnings") or []) if w.get("code") == "NUMBERING_LOST"]
            assert not warnings, warnings

            live_by_text = _live_labels_by_text(doc)
            expected = {
                "Definitions": "Article I.",
                "Interpretation rules": "1.1",
                "Unnumbered heading one": "",
                "Fees": "Article II.",
            }
            for heading, expected_label in expected.items():
                assert live_by_text.get(heading) == expected_label, (heading, live_by_text)


@native_test
@with_native_doc("writer", reuse=False)
def test_read_heading_numbers_start_with_uno(ctx: Any, doc: Any) -> None:
    """Chapter Numbering StartWith=3 shows 3 / 3.1 across full, range, and selection reads."""
    from tests.writer.chapter_numbering_fixtures import (
        enable_chapter_numbering,
        insert_chapter_heading_fixture,
    )

    insert_chapter_heading_fixture(doc)
    enable_chapter_numbering(doc, start_with=3)

    live_by_text = _live_labels_by_text(doc)
    assert live_by_text["Section Alpha"] == "3.1", live_by_text
    _assert_read_labels_match_live(ctx, doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_read_heading_numbers_with_tracked_deletions_uno(ctx: Any, doc: Any) -> None:
    """Tracked deletions inside headings, wholly struck headings, and struck tables keep later heading labels intact."""
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.html_export import document_to_content
    from plugin.writer.html_import_prep import strip_export_heading_numbers
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()

    def _add_para(style: str, content: str, *, break_before: bool = True) -> None:
        if break_before:
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", style)
        text.insertString(cur, content, False)

    def _add_table(name: str, style: str, cell_text: str) -> Any:
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(cur, tbl, False)
        tbl.setName(name)
        cell = tbl.getCellByName("A1")
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", style)
        cell.insertString(cell_cur, cell_text, False)
        cur.gotoEnd(False)
        return tbl

    _add_para("Heading 1", "Termination and Renewal", break_before=False)
    _add_para("Heading 1", "Old Clause")
    struck_tbl = _add_table("StruckHeadingTable", "Heading 2", "Struck Table Heading")
    _add_para("Heading 1", "Fees", break_before=False)
    live_tbl = _add_table("LiveHeadingTable", "Heading 2", "Cell Fee and Tax")
    _add_para("Heading 2", "Payment Terms", break_before=False)

    enable_chapter_numbering(doc, suffix="")

    controller = doc.getCurrentController()
    doc.setPropertyValue("RecordChanges", True)
    try:
        # 1. Partial deletion in body heading: "Termination and Renewal" -> "Termination".
        del_cur = text.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.goRight(len("Termination"), False)
        del_cur.goRight(len(" and Renewal"), True)
        del_cur.setString("")

        # 2. Wholly deleted body heading: "Old Clause" (including its paragraph break).
        del_cur.gotoStart(False)
        del_cur.gotoNextParagraph(False)
        del_cur.gotoEndOfParagraph(True)
        del_cur.goRight(1, True)
        del_cur.setString("")

        # 3. Tracked-deleted table holding a heading.
        controller.select(struck_tbl.getCellByName("A1").getStart())
        execute_dispatch(ctx, controller, ".uno:DeleteTable")

        # 4. Partial deletion in live table cell heading: "Cell Fee and Tax" -> "Cell Fee".
        live_cell = live_tbl.getCellByName("A1")
        cell_del = live_cell.createTextCursor()
        cell_del.gotoStart(False)
        cell_del.goRight(len("Cell Fee"), False)
        cell_del.goRight(len(" and Tax"), True)
        cell_del.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Record live ListLabelString values for the surviving headings (indexed by visible text).
    from plugin.doc.text_helpers import DeletionState, get_string_without_tracked_deletions

    expected: dict[str, str] = {}
    state = DeletionState()
    enum = text.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.Paragraph"):
            vis = get_string_without_tracked_deletions(el, state)
            if vis in ("Termination", "Fees", "Payment Terms"):
                expected[vis] = str(el.getPropertyValue("ListLabelString") or "")
    live_cell_para = live_tbl.getCellByName("A1").createEnumeration().nextElement()
    expected["Cell Fee"] = str(live_cell_para.getPropertyValue("ListLabelString") or "")

    assert len(expected) == 4 and all(expected.values()), expected

    sel_cur = text.createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.gotoEnd(True)
    reads = {
        "full": document_to_content(doc, ctx, scope="full"),
        "range": document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6),
        "selection": document_to_content(doc, ctx, scope="selection", selection=sel_cur),
    }
    for scope_name, html in reads.items():
        parsed = _heading_anchor_labels(html)
        for title, label in expected.items():
            assert title in parsed, (scope_name, title, parsed, html)
            assert parsed[title] == label, (scope_name, title, parsed[title], label, html)
        assert "Old Clause" not in parsed, (scope_name, parsed)
        assert "Struck Table Heading" not in parsed, (scope_name, parsed)
        assert 'id="a_' not in strip_export_heading_numbers(html), (scope_name, html)


@native_test
def test_read_heading_numbers_list_style_headings_uno(ctx: Any) -> None:
    """List-numbered headings (WWNum1 on Heading 1/2) match live ListLabelString across full, mid-list range/selection, and tracked-deletion reads."""
    import html as html_mod
    import re
    import tempfile
    from pathlib import Path

    from plugin.writer.html_export import document_to_content
    from plugin.writer.html_import_prep import strip_export_heading_numbers, strip_export_list_labels
    from tests.writer import corpus_fixture as cf

    list_heading_re = re.compile(
        r'<h(?P<lvl>[1-6])\b[^>]*>\s*'
        r'<span\b[^>]*display:block;float:(?:left|right);min-width:[^>]*?(?:/>|>(?P<label>[^<]*)</span>)'
        r'\s*<a id="(?P<id>a_[^"]*)">(?P<title>[^<]*)</a>',
    )

    def _parse_list_headings(html: str) -> dict[str, tuple[int, str, str]]:
        return {
            html_mod.unescape(m["title"]): (
                int(m["lvl"]),
                html_mod.unescape(m["label"] or ""),
                m["id"],
            )
            for m in list_heading_re.finditer(html)
        }

    word_styles = (
        '<w:style w:type="paragraph" w:styleId="Heading1">'
        '<w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="Heading2">'
        '<w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
        "</w:style>"
    )
    word_numbering = (
        '<w:abstractNum w:abstractNumId="0">'
        '<w:lvl w:ilvl="0">'
        '<w:start w:val="1"/><w:numFmt w:val="upperRoman"/><w:lvlText w:val="Article %1."/>'
        "</w:lvl>"
        '<w:lvl w:ilvl="1">'
        '<w:start w:val="1"/><w:numFmt w:val="decimal"/><w:isLgl/><w:lvlText w:val="%1.%2"/>'
        "</w:lvl>"
        "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    )

    def _num(lvl: int) -> str:
        return f'<w:numPr><w:ilvl w:val="{lvl}"/><w:numId w:val="1"/></w:numPr>'

    body_xml = (
        cf.para(cf.run("Definitions"), "Heading1", _num(0))
        + cf.para(cf.run("Meaning of terms"), "Heading2", _num(1))
        + cf.para(cf.run("Body one."))
        + cf.para(cf.run("Services"), "Heading1", _num(0))
        + cf.para(cf.run("Scope of services"), "Heading2", _num(1))
        + cf.para(cf.run("Body two."))
    )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_list_headings.docx"
        cf.write_docx(path, body_xml, styles=word_styles, numbering=word_numbering)
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            text = doc.getText()
            paras: list[Any] = []
            enum = text.createEnumeration()
            while enum_has_more(enum):
                el = enum.nextElement()
                if el.supportsService("com.sun.star.text.Paragraph"):
                    paras.append(el)

            live = {str(p.getString()): str(p.getPropertyValue("ListLabelString") or "") for p in paras}
            assert live["Definitions"] == "Article I.", live
            assert live["Meaning of terms"] == "1.1", live
            assert live["Services"] == "Article II.", live
            assert live["Scope of services"] == "2.1", live

            # 1. Full read matches live labels and strips cleanly on write-back.
            full = document_to_content(doc, ctx, scope="full")
            full_parsed = _parse_list_headings(full)
            assert full_parsed == {
                "Definitions": (1, "Article I.", "a_Article_I__Definitions"),
                "Meaning of terms": (2, "1.1", "a_1_1_Meaning_of_terms"),
                "Services": (1, "Article II.", "a_Article_II__Services"),
                "Scope of services": (2, "2.1", "a_2_1_Scope_of_services"),
            }, (full_parsed, full)
            cleaned_full = strip_export_list_labels(strip_export_heading_numbers(full))
            assert 'id="a_' not in cleaned_full and "display:block;float:" not in cleaned_full, cleaned_full

            # 2. Mid-list selection and range reads keep live Article II. / 2.1 (not Article I. / 1.1).
            sel = text.createTextCursorByRange(paras[3].getStart())
            sel.gotoRange(paras[4].getEnd(), True)
            sel_html = document_to_content(doc, ctx, scope="selection", selection=sel)
            prefix_len = len("\n".join(str(p.getString()) for p in paras[:3]) + "\n")
            rng_html = document_to_content(doc, ctx, scope="range", range_start=prefix_len, range_end=10**6)
            for scope_name, html in (("selection", sel_html), ("range", rng_html)):
                parsed = _parse_list_headings(html)
                assert parsed == {
                    "Services": (1, "Article II.", "a_Article_II__Services"),
                    "Scope of services": (2, "2.1", "a_2_1_Scope_of_services"),
                }, (scope_name, parsed, html)
                cleaned = strip_export_list_labels(strip_export_heading_numbers(html))
                assert 'id="a_' not in cleaned and "display:block;float:" not in cleaned, (scope_name, cleaned)

            # 3. Tracked deletion of the first list heading keeps "Meaning of terms" at live "1.1" (not "1.2").
            doc.setPropertyValue("RecordChanges", True)
            try:
                del_cur = text.createTextCursorByRange(paras[0].getStart())
                del_cur.gotoEndOfParagraph(True)
                del_cur.goRight(1, True)
                del_cur.setString("")
            finally:
                doc.setPropertyValue("RecordChanges", False)

            full_del = document_to_content(doc, ctx, scope="full")
            del_parsed = _parse_list_headings(full_del)
            assert del_parsed == {
                "Meaning of terms": (2, "1.1", "a_1_1_Meaning_of_terms"),
                "Services": (1, "Article II.", "a_Article_II__Services"),
                "Scope of services": (2, "2.1", "a_2_1_Scope_of_services"),
            }, (del_parsed, full_del)
            assert "Definitions" not in del_parsed, del_parsed


@native_test
@with_native_doc("writer", reuse=False)
def test_read_heading_numbers_unnumbered_list_cell_heading_uno(ctx: Any, doc: Any) -> None:
    """An unnumbered list-rule Heading 1 in a table cell does not steal the next body heading's number."""
    from plugin.writer.html_export import document_to_content
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    enable_chapter_numbering(doc, suffix="")
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Lead", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)
    cell = tbl.getCellByName("A1")
    cell_cur = cell.createTextCursor()
    cell_cur.setPropertyValue("ParaStyleName", "Heading 1")
    cell_cur.setPropertyValue("NumberingStyleName", "List 1")
    cell_cur.setPropertyValue("NumberingIsNumber", False)
    cell.insertString(cell_cur, "Intro", False)

    cur.gotoEnd(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "Intro", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "Second", False)

    cell_enum = cell.createEnumeration()
    assert enum_has_more(cell_enum)
    cell_para = cell_enum.nextElement()
    assert cell_para.getPropertyValue("OutlineLevel") == 1
    assert cell_para.getPropertyValue("NumberingStyleName") == "List 1"
    assert cell_para.getPropertyValue("NumberingIsNumber") is False

    full_html = document_to_content(doc, ctx, scope="full")
    assert 'id="a_1_Intro"' in full_html, full_html

    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    sel_html = document_to_content(doc, ctx, scope="selection", selection=sel)
    rng_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6)
    for scope_name, html in (("range", rng_html), ("selection", sel_html)):
        assert 'id="a_1_Intro"' in html, (scope_name, html)
        assert 'id="a_2_Second"' in html, (scope_name, html)


@native_test
@with_native_doc("writer")
def test_merged_formula_paragraph_exports_inline_tex_uno(ctx: Any, doc: Any) -> None:
    """Centered formula-only host merged with continuation text exports inline TeX ($x$)."""
    from plugin.doc.text_helpers import get_string_without_tracked_deletions, iter_elements
    from plugin.writer.html_export import document_to_content
    from plugin.writer.math.math_mml_convert import insert_writer_math_formula

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    insert_writer_math_formula(doc, cur, "x", display_block=True)
    text.insertString(cur, "old tail", False)

    paras = list(iter_elements(text.createEnumeration()))
    formula_para, tail_para = paras[-2], paras[-1]
    del_cur = text.createTextCursorByRange(formula_para.getEnd())
    del_cur.gotoRange(tail_para.getStart(), True)
    del_cur.goRight(len("old "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    visible_len = len(get_string_without_tracked_deletions(text))
    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=visible_len)
    assert "$x$" in range_html, range_html
    assert "$$" not in range_html, range_html

    full_html = document_to_content(doc, ctx, scope="full")
    assert "$x$" in full_html, full_html
    assert "$$" not in full_html, full_html

    # Control: plain centered formula paragraph with no tracked change keeps display TeX.
    text.setString("")
    cur = text.createTextCursor()
    insert_writer_math_formula(doc, cur, "x", display_block=True)
    ctrl_len = len(get_string_without_tracked_deletions(text))
    ctrl_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=ctrl_len)
    assert "$$x$$" in ctrl_html, ctrl_html


@native_test
@with_native_doc("writer")
def test_merged_formula_in_table_cell_exports_inline_tex_uno(ctx: Any, doc: Any) -> None:
    """Centered formula in a table cell joined across a deleted break exports inline TeX ($x$)."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.writer.html_export import document_to_content
    from plugin.writer.math.math_mml_convert import insert_writer_math_formula

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(cur, tbl, False)

    cell = tbl.getCellByName("A1")
    cell_cur = cell.createTextCursor()
    insert_writer_math_formula(doc, cell_cur, "x", display_block=True)
    cell.insertString(cell_cur, "old tail", False)

    paras = list(iter_elements(cell.createEnumeration()))
    formula_para, tail_para = paras[-2], paras[-1]
    del_cur = cell.createTextCursorByRange(formula_para.getEnd())
    del_cur.gotoRange(tail_para.getStart(), True)
    del_cur.goRight(len("old "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    range_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6)
    assert "$x$" in range_html, range_html
    assert "$$" not in range_html, range_html

    full_html = document_to_content(doc, ctx, scope="full")
    assert "$x$" in full_html, full_html
    assert "$$" not in full_html, full_html

    # Case 2 in a cell: "Lead text", display formula, "after"; strike break before formula.
    cell.setString("")
    cell_cur = cell.createTextCursor()
    cell.insertString(cell_cur, "Lead text", False)
    insert_writer_math_formula(doc, cell_cur, "x", display_block=True)
    cell.insertString(cell_cur, "after", False)

    paras = list(iter_elements(cell.createEnumeration()))
    lead_para, formula_para = paras[0], paras[1]
    del_cur = cell.createTextCursorByRange(lead_para.getEnd())
    del_cur.gotoRange(formula_para.getStart(), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    case2_html = document_to_content(doc, ctx, scope="range", range_start=0, range_end=10**6)
    assert r"\(x\)" in case2_html or "$x$" in case2_html, case2_html
    assert "$$" not in case2_html, case2_html


class _AdjacentListCase(NamedTuple):
    name: str
    rows: list[tuple[str, str, dict[str, Any]]]
    list_tag: str
    list_attr: str
    list_id_attr: str | None
    expected_items: tuple[str, ...]
    excluded_items: tuple[str, ...]
    partial_inset: int
    partial_expected: str


def _list_item_texts(html: str) -> list[str]:
    cleaned = strip_export_list_labels(html)
    return [re.sub(r"<[^>]+>", "", item).strip() for item in re.findall(r"<li\b[^>]*>(.*?)</li>", cleaned, re.S)]


def _has_delete_ending_at(doc: Any, text: Any, target_start: Any) -> bool:
    """True when *doc* has a Delete redline whose document-order end sits at *target_start*.

    Keep every ``SwXRedline`` proxy alive across the scan so URP does not release one while
    ``getByIndex`` fetches the next (same guard as ``list_redlines``).
    """
    redlines = doc.getRedlines()
    held = [redlines.getByIndex(idx) for idx in range(redlines.getCount())]
    for rl in held:
        if rl.getPropertyValue("RedlineType") != "Delete":
            continue
        _start, end = redline_endpoints(rl)
        if text.compareRegionStarts(end, target_start) == 0:
            return True
    return False


@native_test(nightly=True)
def test_recorded_selection_read_second_of_two_adjacent_lists_uno(ctx: Any) -> None:
    """After a recorded replace of the first of two adjacent lists, selecting the second returns its content."""
    num = {"NumberingStyleName": "Numbering 123"}
    cases = (
        _AdjacentListCase(
            name="adjacent_list_ids",
            rows=[
                ("Standard", "L1 one", num),
                ("Standard", "L1 two", num),
                ("Standard", "L2 one", {**num, "ListId": "rt_list_b"}),
                ("Standard", "L2 two", {**num, "ListId": "rt_list_b"}),
            ],
            list_tag="<ol>",
            list_attr='data-lo-list="Numbering 123"',
            list_id_attr='data-lo-list-id="rt_list_b"',
            expected_items=("L2 one", "L2 two"),
            excluded_items=("L1 one", "L1 two"),
            partial_inset=1,
            partial_expected="2 one",
        ),
        _AdjacentListCase(
            name="new_list_next_to_existing",
            rows=[
                ("Standard", "N one", num),
                ("Standard", "N two", num),
                ("Standard", "B one", {"NumberingStyleName": "List 1"}),
                ("Standard", "B two", {"NumberingStyleName": "List 1"}),
            ],
            list_tag="<ul>",
            list_attr='data-lo-list="List 1"',
            list_id_attr=None,
            expected_items=("B one", "B two"),
            excluded_items=("N one", "N two"),
            partial_inset=2,
            partial_expected="one",
        ),
    )

    for case in cases:
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            seed_styled_body(doc, [(style, text_val) for style, text_val, _props in case.rows])
            for para, (_style, _text_val, props) in zip(body_paragraphs(doc.getText()), case.rows):
                for key, val in props.items():
                    para.setPropertyValue(key, val)

            doc.setPropertyValue("RecordChanges", True)
            text = doc.getText()
            els = body_elements(text)
            list1_start, list1_end = els[0].getStart(), els[1].getEnd()
            list2_start, list2_end = els[2].getStart(), els[3].getEnd()

            # Replace the first list while recording so a spanning Delete ends at offset 0 of list 2.
            cur1 = text.createTextCursorByRange(list1_start)
            cur1.gotoRange(list1_end, True)
            doc.getCurrentController().select(cur1)
            tool_ctx1 = pinned_writer_tool_context(doc, ctx)
            read1 = get_tools().execute("get_content", tool_ctx1, scope="selection")
            assert read1.get("status") == "ok" and read1.get("content"), (case.name, read1)
            wrote1 = get_tools().execute("apply_content", tool_ctx1, target="selection", content=read1["content"])
            assert wrote1.get("status") == "ok" and wrote1.get("tracked") is True, (case.name, wrote1)
            assert "Delete" in list_redline_types(doc), (case.name, list_redline_types(doc))
            assert _has_delete_ending_at(doc, text, list2_start), (
                case.name,
                "expected recorded Delete redline ending at list 2 start",
            )

            # Read the second list via its anchored range across the closing Delete marker.
            cur2 = text.createTextCursorByRange(list2_start)
            cur2.gotoRange(list2_end, True)
            doc.getCurrentController().select(cur2)
            read2 = get_tools().execute("get_content", pinned_writer_tool_context(doc, ctx), scope="selection")
            assert read2.get("status") == "ok", (case.name, read2)
            assert "warning" not in read2, (case.name, read2)
            html2 = read2["content"]
            assert case.list_tag in html2, (case.name, html2)
            assert case.list_attr in html2, (case.name, html2)
            if case.list_id_attr is not None:
                assert case.list_id_attr in html2, (case.name, html2)
            else:
                assert "data-lo-list-id=" not in html2, (case.name, html2)
            assert _list_item_texts(html2) == list(case.expected_items), (case.name, html2)
            for item in case.excluded_items:
                assert item not in html2, (case.name, item, html2)

            # A partial selection starting past offset 0 of list 2's first item also stays aligned.
            partial = text.createTextCursorByRange(list2_start)
            partial.goRight(case.partial_inset, False)
            partial.gotoEndOfParagraph(True)
            doc.getCurrentController().select(partial)
            read_partial = get_tools().execute("get_content", pinned_writer_tool_context(doc, ctx), scope="selection")
            assert read_partial.get("status") == "ok" and "warning" not in read_partial, (case.name, read_partial)
            assert _list_item_texts(read_partial["content"]) == [case.partial_expected], (
                case.name,
                read_partial["content"],
            )
            for item in case.excluded_items:
                assert item not in read_partial["content"], (case.name, item, read_partial["content"])


_FIXED_DATE_SPAN_RE = re.compile(
    r'<span\b(?=[^>]*\btitle="date")(?=[^>]*\bdata-fixed="true")'
    r'(?=[^>]*\bdata-datetime="2020-02-03T00:00:00")[^>]*>'
)


def _seed_signed_fixed_date(doc: Any) -> None:
    """One body paragraph with a fixed 2020-02-03 date between the two spaces in "Signed on  by Acme."."""
    text = doc.getText()
    text.setString("Signed on  by Acme.")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(10, False)
    field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    when = DateTime()
    when.Year, when.Month, when.Day, when.Hours, when.Minutes, when.Seconds = 2020, 2, 3, 0, 0, 0
    field.setPropertyValue("IsFixed", True)
    field.setPropertyValue("IsDate", True)
    field.setPropertyValue("DateTimeValue", when)
    text.insertTextContent(cursor, field, False)
    doc.getTextFields().refresh()


def _datetime_fields(doc: Any) -> list[Any]:
    enum = doc.getTextFields().createEnumeration()
    found: list[Any] = []
    while enum_has_more(enum):
        field = enum.nextElement()
        if field.supportsService("com.sun.star.text.textfield.DateTime"):
            found.append(field)
    return found


@native_test
@with_native_doc("writer")
def test_body_reads_keep_fixed_date_field_uno(ctx: Any, doc: Any) -> None:
    """A body or range read of a fixed date keeps its data-* attributes, and writing that span back keeps the date."""
    _seed_signed_fixed_date(doc)
    doc.setPropertyValue("RecordChanges", False)
    tool_ctx = pinned_writer_tool_context(doc, ctx)

    full = get_tools().execute("get_content", tool_ctx, scope="full")
    assert full.get("status") == "ok", full
    assert _FIXED_DATE_SPAN_RE.search(full["content"]), full["content"]

    ranged = get_tools().execute(
        "get_content", tool_ctx, scope="range", start=0, end=full["document_length"],
    )
    assert ranged.get("status") == "ok", ranged
    assert _FIXED_DATE_SPAN_RE.search(ranged["content"]), ranged["content"]

    wrote = get_tools().execute(
        "apply_content", tool_ctx, target="full_document", content=full["content"],
    )
    assert wrote.get("status") == "ok", wrote
    dates = _datetime_fields(doc)
    assert len(dates) == 1 and dates[0].getPropertyValue("IsFixed"), dates
    when = dates[0].getPropertyValue("DateTimeValue")
    assert (when.Year, when.Month, when.Day) == (2020, 2, 3), when

    with TestingFactory.native_doc(ctx, reuse=False) as recorded:
        _seed_signed_fixed_date(recorded)
        recorded.setPropertyValue("RecordChanges", True)
        rec_ctx = pinned_writer_tool_context(recorded, ctx)
        rec_read = get_tools().execute("get_content", rec_ctx, scope="full")
        assert rec_read.get("status") == "ok", rec_read
        rec_wrote = get_tools().execute(
            "apply_content", rec_ctx, target="full_document", content=rec_read["content"],
        )
        assert rec_wrote.get("status") == "ok", rec_wrote
        accept_all_changes(recorded, ctx)
        recorded.getTextFields().refresh()
        rec_dates = _datetime_fields(recorded)
        assert len(rec_dates) == 1 and rec_dates[0].getPropertyValue("IsFixed"), rec_dates
        rec_when = rec_dates[0].getPropertyValue("DateTimeValue")
        assert (rec_when.Year, rec_when.Month, rec_when.Day) == (2020, 2, 3), rec_when


def _paragraph_texts(html: str) -> list[str]:
    texts = []
    for para in re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.DOTALL):
        texts.append(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", para)).strip())
    return texts


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_range_seek_lands_on_block_start_uno(ctx, doc):
    """Every sought offset lands on a paragraph start that is not inside a deletion."""
    from plugin.doc.text_helpers import TrackedDeletions, _body_blocks
    from plugin.writer.html_export import _seek_offset, document_to_content
    from tests.doc.test_text_helpers_uno import _mixed_length_body

    text = _mixed_length_body(doc)
    blocks = list(_body_blocks(doc, text))
    total = blocks[-1].end
    deletions = TrackedDeletions(doc)
    landed = 0
    for offset in range(1, total + 1):
        found = _seek_offset(doc, text, offset, deletions)
        if found is None:
            continue
        point, base = found
        assert base <= offset
        matched = [
            block for block in blocks
            if block.para is not None and text.compareRegionStarts(block.para.getStart(), point) == 0
        ]
        assert len(matched) == 1, (offset, base)
        assert base == matched[0].start
        assert matched[0].opened is False
        landed += 1
    later = [block for block in blocks if block.para is not None and block.start > 0 and not block.opened]
    assert later
    assert _seek_offset(doc, text, later[-1].start, deletions) is not None
    assert landed > 0
    # The paragraph ends in a bookmark and a comment. The range read copies it from a
    # selection whose bounds are 0 and the paragraph length.
    beta = next(block for block in blocks if block.text == "Beta three four.")
    assert beta.start > 0 and beta.opened is False
    assert _seek_offset(doc, text, beta.start, deletions) is not None
    html = document_to_content(doc, ctx, scope="range", range_start=beta.start, range_end=beta.end)
    assert "Beta three four." in html


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_range_seek_jumps_over_a_long_deletion_uno(ctx, doc):
    """A range seek inside a long deletion jumps to that deletion's start.

    The landing is the first deleted paragraph, whose predecessor ends in live text
    (200 characters, so the next visible offset is 201). Counting ``visible_lead_length``
    stays at most 3; one step per deleted paragraph would measure the lead about once
    per two paragraphs.
    """
    from unittest.mock import patch

    from plugin.doc.text_helpers import TrackedDeletions, iter_elements, read_visible_body
    from plugin.writer.html_export import _seek_offset, document_to_content, visible_lead_length

    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "L" * 200, False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    for _n in range(200):
        text.insertString(cursor, "d", False)
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "TARGET text here", False)
    paragraphs = list(iter_elements(text.createEnumeration()))
    doc.setPropertyValue("RecordChanges", True)
    try:
        deleted = text.createTextCursorByRange(paragraphs[1].getStart())
        deleted.gotoRange(paragraphs[-1].getStart(), True)
        deleted.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    visible = read_visible_body(doc)[0]
    start = visible.index("TARGET")
    calls = 0

    def _counting(body, point, widths):
        nonlocal calls
        calls += 1
        return visible_lead_length(body, point, widths)

    with patch("plugin.writer.html_export.visible_lead_length", _counting):
        found = _seek_offset(doc, text, start, TrackedDeletions(doc))
    assert found is not None
    assert found[1] == 201
    assert calls <= 3
    html = document_to_content(doc, ctx, scope="range", range_start=start, range_end=start + 6)
    assert "TARGET" in html


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_after_trailing_table_keeps_table_uno(ctx, doc):
    """A range that ends on the empty paragraph after a table still contains the table."""
    from plugin.doc.text_helpers import TrackedDeletions, read_visible_body
    from plugin.writer.html_export import _seek_offset, document_to_content

    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "One", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "x" * 30, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    text.insertTextContent(text.getEnd(), table, False)
    table.getCellByName("A1").setString("sig A")
    table.getCellByName("B1").setString("sig B")
    visible = read_visible_body(doc)[0]
    assert "sig A" in visible[-20:]
    start = len(visible) - 20
    html = document_to_content(doc, ctx, scope="range", range_start=start, range_end=len(visible))
    assert "sig A" in html
    assert _seek_offset(doc, text, start, TrackedDeletions(doc)) is not None


@native_test
@with_native_doc("writer", reuse=False)
def test_selection_after_deleted_break_starts_at_host_uno(ctx, doc):
    """A selection inside the paragraph after a deleted break starts the walk on its predecessor."""
    from plugin.doc.text_helpers import TrackedDeletions, iter_elements
    from plugin.writer.html_export import _selection_start, document_to_content

    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "Before.", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "Host paragraph stays.", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "Tail continues here.", False)
    paragraphs = [el for el in iter_elements(text.createEnumeration())]
    host, tail = paragraphs[1], paragraphs[2]
    doc.setPropertyValue("RecordChanges", True)
    try:
        deleted = text.createTextCursorByRange(host.getEnd())
        deleted.goRight(1, True)
        deleted.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    inside = text.createTextCursorByRange(tail.getStart())
    inside.goRight(4, False)
    inside.gotoEndOfParagraph(True)
    point = _selection_start(text, inside, TrackedDeletions(doc))
    assert point is not None
    assert text.compareRegionStarts(host.getStart(), point) == 0

    # The selection that covers the host and Q is the joined paragraph a full read shows.
    covered = text.createTextCursorByRange(host.getStart())
    covered.gotoRange(tail.getEnd(), True)
    full = document_to_content(doc, ctx, scope="full")
    selected = document_to_content(doc, ctx, scope="selection", selection=covered)
    full_paras = [para for para in _paragraph_texts(full) if "continues" in para]
    selected_paras = [para for para in _paragraph_texts(selected) if "continues" in para]
    assert full_paras and selected_paras, (full, selected)
    assert "Host paragraph stays." in selected_paras[0]
    assert selected_paras[0] == full_paras[0]

    # The selection that starts inside Q steps back to the host and then trims Q.
    # Its exported text is the live tail, with none of the host.
    inside_html = document_to_content(doc, ctx, scope="selection", selection=inside)
    inside_paras = [para for para in _paragraph_texts(inside_html) if "continues" in para]
    assert inside_paras == ["continues here."], inside_html
    assert "Host" not in inside_html


@native_test
@with_native_doc("writer")
def test_small_caps_and_letter_case_survive_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """Small caps and all caps, on part of a paragraph or all of it, are in the read and come back on the write."""
    text = doc.getText()
    text.setString("One two three\rWhole line")
    first, second = body_paragraphs(text)
    looks = (("two", first, SMALLCAPS), ("three", first, UPPERCASE), ("Whole line", second, SMALLCAPS))
    for words, para, case in looks:
        cursor = text.createTextCursorByRange(para.getStart())
        cursor.goRight(para.getString().index(words), False)
        cursor.goRight(len(words), True)
        cursor.setPropertyValue("CharCaseMap", case)

    def cases() -> list[tuple[str, int]]:
        return [
            (run.getString().strip(), run.getPropertyValue("CharCaseMap"))
            for para in body_paragraphs(text)
            for run in iter_elements(para.createEnumeration())
            if run.getString().strip()
        ]

    before = cases()
    assert before == [("One", 0), ("two", SMALLCAPS), ("three", UPPERCASE), ("Whole line", SMALLCAPS)]
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert cases() == before, read


@native_test
@with_native_doc("writer")
def test_tabs_after_spaces_and_underlined_tabs_survive_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """A signature line keeps its underlined tabs, and a tab after a space stays a tab."""
    text = doc.getText()
    text.setString("Signed:\t\t\t\rDate: \tPlace")
    signed, date = body_paragraphs(text)
    line = text.createTextCursorByRange(signed.getEnd())
    line.goLeft(2, True)
    line.setPropertyValue("CharUnderline", SINGLE)
    tab = text.createTextCursorByRange(date.getStart())
    tab.goRight(len("Date:"), False)
    tab.goRight(2, True)
    tab.setPropertyValue("CharPosture", ITALIC)

    def look() -> list[tuple[str, str]]:
        return [
            (
                para.getString(),
                "".join(
                    run.getString() for run in iter_elements(para.createEnumeration()) if run.getPropertyValue("CharUnderline")
                ),
            )
            for para in body_paragraphs(text)
        ]

    before = look()
    assert before == [("Signed:\t\t\t", "\t\t"), ("Date: \tPlace", "")]
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert look() == before, (look(), read)


@native_test
@with_native_doc("writer")
def test_superscript_and_subscript_survive_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """The th of 10th stays raised and the 2 of H2O stays lowered."""
    text = doc.getText()
    text.setString("On the 10th, H2O")
    for start, length, raise_by in ((len("On the 10"), 2, 14000), (len("On the 10th, H"), 1, -14000)):
        run = text.createTextCursorByRange(text.getStart())
        run.goRight(start, False)
        run.goRight(length, True)
        run.setPropertyValue("CharEscapement", raise_by)
        run.setPropertyValue("CharEscapementHeight", 58)
    th = text.createTextCursorByRange(text.getStart())
    th.goRight(len("On the 10"), False)
    th.goRight(1, True)
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("Mark")
    text.insertTextContent(th, bookmark, True)

    def look() -> list[tuple[str, int, int]]:
        return [
            (run.getString(), (up := run.getPropertyValue("CharEscapement")) and up // abs(up), run.getPropertyValue("CharEscapementHeight"))
            for run in iter_elements(body_paragraphs(text)[0].createEnumeration())
            if run.getString()
        ]

    before = look()
    assert before == [("On the 10", 0, 100), ("t", 1, 58), ("h", 1, 58), (", H", 0, 100), ("2", -1, 58), ("O", 0, 100)]
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert look() == before, read


@native_test
@with_native_doc("writer", reuse=False)
def test_automatic_color_in_a_colored_heading_and_link_survives_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """Text set back to the automatic color stays black where the style around it has a color."""
    styles = doc.getStyleFamilies()
    styles.getByName("ParagraphStyles").getByName("Heading 1").setPropertyValue("CharColor", 0x2E74B5)
    link_color = styles.getByName("CharacterStyles").getByName("Internet link").getPropertyValue("CharColor")
    text = doc.getText()
    text.setString("Blue black\rSee the site here\rPlain words\rStrong words")
    heading, linked, plain, strong = body_paragraphs(text)
    heading.setPropertyValue("ParaStyleName", "Heading 1")

    def run(para: Any, start: int, length: int) -> Any:
        cursor = text.createTextCursorByRange(para.getStart())
        cursor.goRight(start, False)
        cursor.goRight(length, True)
        return cursor

    run(linked, 4, 8).setPropertyValue("HyperLinkURL", "https://example.com/")
    run(strong, 0, 12).setPropertyValue("CharStyleName", "Strong Emphasis")
    for part in (run(heading, 5, 5), run(linked, 8, 4), run(plain, 6, 5), run(strong, 7, 5)):
        part.setPropertyValue("CharColor", -1)

    def look() -> list[tuple[str, int]]:
        return [
            (char, max(part.getPropertyValue("CharColor"), 0))
            for para in body_paragraphs(text)
            for part in iter_elements(para.createEnumeration())
            for char in part.getString()
        ]

    before = look()
    assert [color for _char, color in before[:10]] == [0x2E74B5] * 5 + [0] * 5
    assert [color for _char, color in before[14:22]] == [link_color] * 4 + [0] * 4
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    assert "color" not in read[read.index("Plain") :], read
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert look() == before, read


@native_test
@with_native_doc("writer")
def test_blank_paragraph_with_a_bookmark_survives_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """The XHTML export leaves a blank paragraph that holds a bookmark without its filler; the read adds it."""
    text = doc.getText()
    text.setString("One\r\rThree")
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("Mark")
    text.insertTextContent(body_paragraphs(text)[1].getStart(), bookmark, False)
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    paras = body_paragraphs(text)
    assert [para.getString() for para in paras] == ["One", "", "Three"], read
    anchor = doc.getBookmarks().getByName("Mark").getAnchor()
    assert text.compareRegionStarts(anchor, paras[1].getStart()) == 0, read


@native_test
@with_native_doc("writer")
def test_blank_list_item_and_tab_only_paragraph_survive_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """A blank list item stays blank and keeps its bookmark, and the style after a tab alone on a line stays."""
    text = doc.getText()
    text.setString("One\r\rThree\r\t\rHead\rEnd")
    paras = body_paragraphs(text)
    for para in paras[:3]:
        para.setPropertyValue("NumberingStyleName", "List 1")
    paras[4].setPropertyValue("ParaStyleName", "Heading 1")
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("Mark")
    text.insertTextContent(paras[1].getStart(), bookmark, False)

    def look() -> list[tuple[str, str]]:
        return [(para.getString(), para.getPropertyValue("ParaStyleName")) for para in body_paragraphs(text)]

    before = look()
    assert before[1][0] == "" and before[4] == ("Head", "Heading 1")
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert look() == before, read
    assert doc.getBookmarks().hasByName("Mark"), read


@native_test
@with_native_doc("writer", reuse=False)
def test_font_of_a_few_words_and_a_checkbox_survives_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """A font that the document's font list doesn't hold is shown and written back, also on a checkbox."""
    text = doc.getText()
    text.setString("Send the form today\r\u2610 Yes")
    first, second = body_paragraphs(text)
    for para, start, length, font in ((first, 9, 4, "Georgia"), (second, 0, 1, "Segoe UI Symbol")):
        run = text.createTextCursorByRange(para.getStart())
        run.goRight(start, False)
        run.goRight(length, True)
        run.setPropertyValue("CharFontName", font)

    def look() -> list[tuple[str, str]]:
        return [
            (char, run.getPropertyValue("CharFontName"))
            for para in body_paragraphs(text)
            for run in iter_elements(para.createEnumeration())
            for char in run.getString()
        ]

    before = look()
    assert [font for char, font in before if char in "f\u2610"] == ["Georgia", "Segoe UI Symbol"]
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert look() == before, read


@native_test
@with_native_doc("writer")
def test_tabs_after_a_line_break_and_after_many_spaces_survive_read_then_write_uno(ctx: Any, doc: Any) -> None:
    """A tab stays a tab on the second line of a paragraph and behind 8 or more spaces, and those spaces stay."""
    text = doc.getText()
    lines = ["[ ]\tFirst box\n[ ] \tSecond box", "Agreement #" + " " * 24 + "\tLast saved", "Name" + " " * 9 + "\t\tDate", "Eight" + " " * 8 + "only"]
    text.setString("\r".join(lines))
    for para in body_paragraphs(text):
        # Not from the start, so that the text with the tab is a run of its own.
        run = text.createTextCursorByRange(para.getStart())
        run.goRight(1, False)
        run.gotoEndOfParagraph(True)
        run.setPropertyValue("CharWeight", 150.0)
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read}, doc_type="writer"
    )
    assert wrote["status"] == "ok", wrote
    assert [para.getString() for para in body_paragraphs(text)] == lines, read
