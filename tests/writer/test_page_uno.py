# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO: header/footer region membership and refuse-off-while-content-remains.

Missing XText identity (bare ``!=`` on distinct PyUNO wrappers) was the disaster
for wipe: ``_scan_region_content`` skipped the logo and ``setString`` looked
safe. The logo test locks get/scan metadata — a false miss is still wrong — and
does not require refuse-on-set. The remaining tests pin
``page_set_style_properties`` refusing header/footer off while content remains.
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest.mock

import uno

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import iter_elements, iter_portions
from plugin.framework.i18n import _ as tr
from plugin.framework.uno_context import create_property_value, enum_has_more, uno_same
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    logo_32_path,
    pinned_writer_tool_context,
    TestingFactory,
    with_native_doc,
    writer_services_tool_context,
)
from com.sun.star.awt.FontWeight import BOLD
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH
from tests.writer.doc_builders import accept_all_changes, insert_toc, list_redlines, recording_as, reject_all_changes

from plugin.writer.images.image_tools import (
    _file_url_for_path,
    _graphic_from_provider,
    insert_image_into_header_footer,
)
from plugin.writer.page import (
    PAGE_STYLE_UNDO_CLEARED_WARNING,
    PageGetHeaderFooterText,
    PageInsertBreak,
    PageReplaceHeaderFooterText,
    PageSetColumns,
    PageSetHeaderFooterText,
    PageSetStyleProperties,
    _scan_region_content,
    copy_page_style,
    resolve_page_style,
)
from plugin.writer.styles import StyleClone
from plugin.writer.surgical_replace import record_preserve_replace
from com.sun.star.drawing.FillStyle import NONE as FILL_NONE, SOLID
from com.sun.star.style.BreakType import NONE, PAGE_BEFORE
from com.sun.star.text import GraphicCrop
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.PageNumberType import CURRENT, NEXT
from com.sun.star.text.WrapTextMode import NONE as WRAP_NONE


def _style_name(doc):
    styles = doc.getStyleFamilies().getByName("PageStyles")
    if styles.hasByName("Standard"):
        return "Standard"
    return styles.getElementNames()[0]


def _style(doc):
    name = _style_name(doc)
    return doc.getStyleFamilies().getByName("PageStyles").getByName(name), name


def _set_text(doc, ctx, region, content, **kwargs):
    return PageSetHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=_style_name(doc), region=region, content=content, **kwargs,
    )


def _set_props(doc, ctx, **kwargs):
    return PageSetStyleProperties().execute(
        writer_services_tool_context(doc, ctx), style=_style_name(doc), **kwargs,
    )


@native_test
@with_native_doc("writer")
def test_header_logo_visible_to_scan_and_get(ctx, doc):
    path = logo_32_path()

    placed = insert_image_into_header_footer(
        doc, path, "header", width_mm=15, height_mm=15, title="HEADER_LOGO", ctx=ctx)
    graphic = placed["graphic"]
    assert graphic is not None, "failed to insert AS_CHARACTER graphic into the header"
    try:
        graphic.setName("HEADER_LOGO")
    except Exception:
        pass
    try:
        expected_name = str(graphic.getName()) or None
    except Exception:
        expected_name = None

    style = resolve_page_style(doc, "Standard")
    header_text = style.getPropertyValue("HeaderText")
    scan = _scan_region_content(doc, header_text)
    draw_count = 0
    try:
        draw_count = int(doc.getDrawPage().getCount())
    except Exception:
        pass
    assert scan["images"], (
        "scan missed the header logo (XText identity). images=%r draw_page_count=%s. "
        "A false miss is wrong for get/metadata; historically it also made wipe look safe."
        % (scan["images"], draw_count)
    )
    if expected_name:
        assert expected_name in scan["images"], scan["images"]

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", include_images=True)
    assert res["status"] == "ok", res
    assert res.get("images"), "page_get missed the header logo: %r" % (res,)
    if expected_name:
        assert expected_name in res["images"], res["images"]

    # Membership: the shape's anchor text is the header XText even when wrappers differ.
    shape = doc.getDrawPage().getByIndex(0)
    anchor_text = shape.getAnchor().getText()
    assert uno_same(anchor_text, header_text), (
        "uno_same must treat the shape anchor XText as the page-style HeaderText "
        "(is=%s ===%s)" % (anchor_text is header_text, anchor_text == header_text)
    )


@native_test
@with_native_doc("writer")
def test_disable_header_refuses_while_text_remains(ctx, doc):
    applied = _set_text(doc, ctx, "header", "<p>Keep this header</p>")
    assert applied["status"] == "ok"
    style, _name = _style(doc)
    assert style.getPropertyValue("HeaderIsOn") is True
    before = style.getPropertyValue("HeaderText").getString()

    res = _set_props(doc, ctx, header_is_on=False)
    assert res["status"] == "error"
    assert "page_set_header_footer_text" in res["message"]
    assert style.getPropertyValue("HeaderIsOn") is True
    after = style.getPropertyValue("HeaderText").getString()
    assert "Keep this header" in after
    assert after == before


@native_test
@with_native_doc("writer")
def test_disable_header_ok_after_clear(ctx, doc):
    applied = _set_text(doc, ctx, "header", "<p>Temporary header</p>")
    assert applied["status"] == "ok"
    cleared = _set_text(doc, ctx, "header", "")
    assert cleared["status"] == "ok"
    # Shared first page is the fixture: leftover FirstIsShared=False +
    # header_first from a prior letterhead test is not this scenario
    # (GHA 35466498641). Product also skips mirror regions when shared.
    style, _name = _style(doc)
    style.setPropertyValue("FirstIsShared", True)

    res = _set_props(doc, ctx, header_is_on=False)
    assert res["status"] == "ok", res
    style, _name = _style(doc)
    assert style.getPropertyValue("HeaderIsOn") is False


@native_test
@with_native_doc("writer")
def test_disable_footer_refuses_while_text_remains(ctx, doc):
    applied = _set_text(doc, ctx, "footer", "<p>Keep this footer</p>")
    assert applied["status"] == "ok"
    style, _name = _style(doc)
    res = _set_props(doc, ctx, footer_is_on=False)
    assert res["status"] == "error"
    assert "footer" in res["message"]
    assert style.getPropertyValue("FooterIsOn") is True
    assert "Keep this footer" in style.getPropertyValue("FooterText").getString()


@native_test
@with_native_doc("writer")
def test_enable_header_allowed_with_content(ctx, doc):
    applied = _set_text(doc, ctx, "header", "<p>Already on</p>")
    assert applied["status"] == "ok"
    res = _set_props(doc, ctx, header_is_on=True)
    assert res["status"] == "ok"
    style, _name = _style(doc)
    assert style.getPropertyValue("HeaderIsOn") is True
    assert "Already on" in style.getPropertyValue("HeaderText").getString()


@native_test
@with_native_doc("writer")
def test_disable_empty_header_allowed(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FirstIsShared", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    res = _set_props(doc, ctx, header_is_on=False)
    assert res["status"] == "ok", res
    assert style.getPropertyValue("HeaderIsOn") is False


@native_test
@with_native_doc("writer")
def test_disable_header_refuses_while_table_remains(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    header.insertTextContent(header.createTextCursor(), tbl, False)
    tbl.getCellByName("A1").setString("Logo cell")
    tbl.getCellByName("B1").setString("Address cell")

    res = _set_props(doc, ctx, header_is_on=False)
    assert res["status"] == "error"
    assert "still has content" in res["message"]
    assert style.getPropertyValue("HeaderIsOn") is True
    # getString() on a header table is empty / not the cell text — the table
    # itself must still be there (the refuse is what keeps it).
    header = style.getPropertyValue("HeaderText")
    found_table = False
    enum = header.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        try:
            if el.supportsService("com.sun.star.text.TextTable") is True:
                assert el.getCellByName("A1").getString() == "Logo cell"
                found_table = True
                break
        except Exception:
            continue
    assert found_table, "letterhead table must remain after refused disable"


@native_test
@with_native_doc("writer")
def test_disable_header_refuses_first_page_letterhead(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FirstIsShared", False)
    shared = _set_text(doc, ctx, "header", "")
    first = _set_text(doc, ctx, "header_first", "<p>First-page letterhead</p>")
    assert shared["status"] == "ok" and first["status"] == "ok"

    res = _set_props(doc, ctx, header_is_on=False)
    assert res["status"] == "error"
    assert "header_first" in res["message"]
    assert style.getPropertyValue("HeaderIsOn") is True
    assert "First-page letterhead" in style.getPropertyValue("HeaderTextFirst").getString()


@native_test
@with_native_doc("writer")
def test_page_insert_break_no_anchor(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.setString("This is a paragraph with some text.")

    view_cursor = doc.getCurrentController().getViewCursor()
    view_cursor.gotoStart(False)
    view_cursor.goRight(10, True) # Select "This is a "

    assert view_cursor.getString() == "This is a "

    tool = PageInsertBreak()
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = tool.execute(tool_ctx)

    assert res["status"] == "ok"

    # SwXTextViewCursor implements XTextViewCursor, not XParagraphCursor.
    # gotoEndOfParagraph exists only on a model TextCursor and always raises
    # AttributeError here, so the paragraph checks never ran. gotoStart would
    # also drop the selection this path must leave on the original ten characters.
    assert view_cursor.getString() == "This is a "

    para = text.createTextCursorByRange(view_cursor.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    assert para.getString() == "This is a paragraph with some text."

    assert para.getPropertyValue("BreakType") == PAGE_BEFORE
    assert view_cursor.getString() == "This is a "


def _para_with_text(doc, needle):
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        para = enum.nextElement()
        try:
            if needle in para.getString():
                return para
        except Exception:
            continue
    return None


@native_test
@with_native_doc("writer")
def test_page_insert_break_applies_cloned_style_and_restarts_numbering(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexRestart1424"):
        pages.removeByName("AnnexRestart1424")
    copy_page_style(doc, _style_name(doc), "AnnexRestart1424")

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.setPropertyValue("PageDescName", "")
    cursor.setPropertyValue("BreakType", NONE)
    cursor.setPropertyToDefault("PageNumberOffset")
    text.insertString(cursor, "Body stays.", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "Annex start", False)

    tool = PageInsertBreak()
    res = tool.execute(
        writer_services_tool_context(doc, ctx),
        before_text="Annex start",
        page_style="AnnexRestart1424",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "ok"
    assert res["page_style"] == "AnnexRestart1424"
    assert res["restart_page_number"] == 1
    assert "before" in res["message"]
    assert set(res) == {"status", "message", "page_style", "restart_page_number", "matched_case_sensitive", "matched_folded"}
    assert res["matched_case_sensitive"] is True

    annex_para = _para_with_text(doc, "Annex start")
    assert annex_para is not None
    assert annex_para.getPropertyValue("BreakType") == PAGE_BEFORE
    assert annex_para.getPropertyValue("PageDescName") == "AnnexRestart1424"
    assert int(annex_para.getPropertyValue("PageNumberOffset")) == 1

    body_para = _para_with_text(doc, "Body stays.")
    assert body_para is not None
    assert body_para.getPropertyValue("BreakType") != PAGE_BEFORE
    assert body_para.getPropertyValue("PageDescName") != "AnnexRestart1424"


@native_test
@with_native_doc("writer")
def test_page_insert_break_after_text_styles_the_following_paragraph(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexAfter1424"):
        pages.removeByName("AnnexAfter1424")
    copy_page_style(doc, _style_name(doc), "AnnexAfter1424")

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.setPropertyValue("PageDescName", "")
    cursor.setPropertyValue("BreakType", NONE)
    cursor.setPropertyToDefault("PageNumberOffset")
    text.insertString(cursor, "Lead clause", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "Annex start", False)

    tool = PageInsertBreak()
    res = tool.execute(
        writer_services_tool_context(doc, ctx),
        after_text="Lead clause",
        page_style="AnnexAfter1424",
        restart_page_number=3,
        occurrence=0,
    )
    assert res["status"] == "ok"
    assert "after" in res["message"]

    annex_para = _para_with_text(doc, "Annex start")
    assert annex_para is not None
    assert annex_para.getPropertyValue("BreakType") == PAGE_BEFORE
    assert annex_para.getPropertyValue("PageDescName") == "AnnexAfter1424"
    assert int(annex_para.getPropertyValue("PageNumberOffset")) == 3

    lead_para = _para_with_text(doc, "Lead clause")
    assert lead_para is not None
    assert lead_para.getPropertyValue("BreakType") != PAGE_BEFORE
    assert lead_para.getPropertyValue("PageDescName") != "AnnexAfter1424"


@native_test
@with_native_doc("writer")
def test_page_insert_break_unknown_style_changes_nothing(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.setPropertyValue("PageDescName", "")
    cursor.setPropertyValue("BreakType", NONE)
    cursor.setPropertyToDefault("PageNumberOffset")
    text.insertString(cursor, "Annex start", False)

    tool = PageInsertBreak()
    res = tool.execute(
        writer_services_tool_context(doc, ctx),
        before_text="Annex start",
        page_style="MissingAnnex1424",
        occurrence=0,
    )
    assert res["status"] == "error"
    assert "No page style named 'MissingAnnex1424'" in res["message"]

    para = _para_with_text(doc, "Annex start")
    assert para is not None
    assert "Annex start" in para.getString()
    assert para.getPropertyValue("BreakType") != PAGE_BEFORE
    assert para.getPropertyValue("PageDescName") != "MissingAnnex1424"
    assert int(para.getPropertyValue("PageNumberOffset") or 0) == 0


@native_test
@with_native_doc("writer")
def test_page_insert_break_after_last_paragraph_does_not_apply_style(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexLast1424"):
        pages.removeByName("AnnexLast1424")
    copy_page_style(doc, _style_name(doc), "AnnexLast1424")

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.setPropertyValue("PageDescName", "")
    cursor.setPropertyValue("BreakType", NONE)
    cursor.setPropertyToDefault("PageNumberOffset")
    text.insertString(cursor, "Only paragraph", False)

    tool = PageInsertBreak()
    res = tool.execute(
        writer_services_tool_context(doc, ctx),
        after_text="Only paragraph",
        page_style="AnnexLast1424",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "error"
    assert "last paragraph" in res["message"]

    para = _para_with_text(doc, "Only paragraph")
    assert para is not None
    assert para.getPropertyValue("BreakType") != PAGE_BEFORE
    assert para.getPropertyValue("PageDescName") != "AnnexLast1424"


@native_test
@with_native_doc("writer")
def test_page_insert_break_view_cursor_applies_style_and_keeps_selection(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexCursor1424"):
        pages.removeByName("AnnexCursor1424")
    copy_page_style(doc, _style_name(doc), "AnnexCursor1424")

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.setString("This is a paragraph with some text.")

    view_cursor = doc.getCurrentController().getViewCursor()
    view_cursor.gotoStart(False)
    view_cursor.goRight(10, True)  # Select "This is a "

    assert view_cursor.getString() == "This is a "

    tool = PageInsertBreak()
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = tool.execute(tool_ctx, page_style="AnnexCursor1424", restart_page_number=2)

    assert res["status"] == "ok"
    assert res["message"] == "Page break inserted."
    assert view_cursor.getString() == "This is a "

    para = text.createTextCursorByRange(view_cursor.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    assert para.getString() == "This is a paragraph with some text."

    assert para.getPropertyValue("BreakType") == PAGE_BEFORE
    assert para.getPropertyValue("PageDescName") == "AnnexCursor1424"
    assert int(para.getPropertyValue("PageNumberOffset")) == 2
    assert view_cursor.getString() == "This is a "


def _shapes_anchored_in(doc, text_obj):
    found = []
    draw_page = doc.getDrawPage()
    for i in range(int(draw_page.getCount())):
        shape = draw_page.getByIndex(i)
        try:
            if uno_same(shape.getAnchor().getText(), text_obj):
                found.append(shape)
        except Exception:
            continue
    return found


@native_test
@with_native_doc("writer")
def test_copy_page_style_keeps_footer_field_and_graphic(ctx, doc):
    """Direct margin, footer field, and a floating hyperlink survive; the source shape stays.

    Probes C1, C3, C4. HTML import does not carry AT_PARAGRAPH graphics, so the
    cloner re-creates them on the draw page.
    """
    logo = logo_32_path()
    graphic = _graphic_from_provider(ctx, _file_url_for_path(logo))
    assert graphic is not None, "GraphicProvider could not load the fixture"

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexFooterClone"):
        pages.removeByName("AnnexFooterClone")

    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    style.setPropertyValue("LeftMargin", 1234)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Annex 1 ")
    cursor = footer.createTextCursor()
    cursor.gotoEnd(False)
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer.insertTextContent(cursor, field, False)

    shape = doc.createInstance("com.sun.star.text.TextGraphicObject")
    shape.setPropertyValue("Graphic", graphic)
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shape.setPropertyValue("Width", 1500)
    shape.setPropertyValue("Height", 1500)
    shape.setPropertyValue("HyperLinkURL", "https://example.com/index")
    shape.setPropertyValue("Title", "back-to-index")
    cursor.gotoEnd(False)
    footer.insertTextContent(cursor, shape, False)
    source_url = shape.getPropertyValue("HyperLinkURL")
    source_scan = _scan_region_content(doc, footer)
    assert source_scan["fields"], source_scan

    stats = copy_page_style(doc, name, "AnnexFooterClone")

    assert stats["shapes_copied"] >= 1, stats
    clone = pages.getByName("AnnexFooterClone")
    assert clone.getPropertyValue("FollowStyle") == "AnnexFooterClone"
    assert abs(int(clone.getPropertyValue("LeftMargin")) - int(style.getPropertyValue("LeftMargin"))) <= 2

    clone_footer = clone.getPropertyValue("FooterText")
    assert "Annex" in clone_footer.getString(), clone_footer.getString()
    scan = _scan_region_content(doc, clone_footer)
    assert scan["fields"], (scan, clone_footer.getString())

    clones = _shapes_anchored_in(doc, clone_footer)
    linked = [s for s in clones if s.getPropertyValue("HyperLinkURL") == "https://example.com/index"]
    assert linked, "clone footer lost the floating hyperlink"
    assert linked[0].getPropertyValue("Title") == "back-to-index"

    sources = _shapes_anchored_in(doc, footer)
    assert sources, "source footer graphic was moved instead of copied"
    assert any(s.getPropertyValue("HyperLinkURL") == source_url for s in sources)


@native_test
@with_native_doc("writer")
def test_replace_footer_keeps_field_and_graphic(ctx, doc):
    """Title and a literal after a field change; the page field and hyperlink stay.

    Probes A and A'. The date field's visible text is longer than one cursor step,
    so a getString() index would miss "274". "Annex 1: Intro" is split by a bold
    run so the match has to span portions.
    """
    logo = logo_32_path()
    graphic = _graphic_from_provider(ctx, _file_url_for_path(logo))
    assert graphic is not None, "GraphicProvider could not load the fixture"

    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Annex 1: Intro")
    bold = footer.createTextCursor()
    bold.gotoStart(False)
    bold.goRight(len("Annex"), True)
    bold.setPropertyValue("CharWeight", 150.0)

    cursor = footer.createTextCursor()
    cursor.gotoEnd(False)
    page_field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer.insertTextContent(cursor, page_field, False)
    cursor.gotoEnd(False)
    footer.insertString(cursor, " ", False)
    cursor.gotoEnd(False)
    date_field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    footer.insertTextContent(cursor, date_field, False)
    shown = date_field.getPresentation(False)
    assert isinstance(shown, str) and len(shown) != 1, shown
    cursor.gotoEnd(False)
    footer.insertString(cursor, "274", False)

    shape = doc.createInstance("com.sun.star.text.TextGraphicObject")
    shape.setPropertyValue("Graphic", graphic)
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shape.setPropertyValue("Width", 1500)
    shape.setPropertyValue("Height", 1500)
    shape.setPropertyValue("HyperLinkURL", "https://example.com/index")
    cursor.gotoEnd(False)
    footer.insertTextContent(cursor, shape, False)

    tool = PageReplaceHeaderFooterText()
    tool_ctx = writer_services_tool_context(doc, ctx)
    title = tool.execute(
        tool_ctx, style=name, region="footer",
        old_content="Annex 1: Intro", content="Annex A: Methods", all_matches=False,
    )
    assert title["status"] == "ok", title
    assert title["replaced_count"] == 1
    assert title["fields_preserved"] >= 1
    assert title["shapes_preserved"] >= 1

    literal = tool.execute(
        tool_ctx, style=name, region="footer", old_content="274", content="300", all_matches=False,
    )
    assert literal["status"] == "ok", literal
    plain = footer.getString()
    assert "Annex A: Methods" in plain, plain
    assert "274" not in plain, plain
    assert "300" in plain, plain
    assert "Annex 1" not in plain, plain
    scan = _scan_region_content(doc, footer)
    assert len(scan["fields"]) >= 2, scan
    linked = [
        s for s in _shapes_anchored_in(doc, footer)
        if s.getPropertyValue("HyperLinkURL") == "https://example.com/index"
    ]
    assert linked, "footer graphic or its hyperlink was dropped"


@native_test
@with_native_doc("writer")
def test_replace_footer_new_word_keeps_the_old_words_look(ctx, doc):
    """The new word looks like the word it replaces, not like the text in front of it.

    Bold, red and a link are the three cases; a bookmark starting with the word keeps the new
    word inside it, page fields on both sides stay, and one Undo takes each replace back.
    """
    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Confidential Page tail")

    def span(start, length):
        cursor = footer.createTextCursor()
        cursor.gotoStart(False)
        cursor.goRight(start, False)
        cursor.goRight(length, True)
        return cursor

    lead = span(0, len("Confidential "))
    lead.setPropertyValue("CharWeight", 150.0)
    lead.setPropertyValue("CharColor", 0xFF0000)
    word = span(len("Confidential "), len("Page"))
    word.setPropertyValue("HyperLinkURL", "https://example.com/page")
    bookmark = doc.createInstance("com.sun.star.text.Bookmark")
    bookmark.setName("footer_mark")
    footer.insertTextContent(span(len("Confidential "), len("Page tail")), bookmark, True)
    end = footer.createTextCursor()
    end.gotoEnd(False)
    footer.insertTextContent(end, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    start = footer.createTextCursor()
    start.gotoStart(False)
    footer.insertTextContent(start, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    before = footer.getString()
    undo = doc.getUndoManager()
    undo.clear()

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content="Page", content="Sheet", all_matches=False,
    )
    assert res["status"] == "ok", res
    assert res["fields_preserved"] == 2, res
    new_word = span(1 + len("Confidential "), len("Sheet"))
    assert new_word.getString() == "Sheet", footer.getString()
    assert new_word.getPropertyValue("CharWeight") == 100.0
    assert new_word.getPropertyValue("CharColor") != 0xFF0000
    assert new_word.getPropertyValue("HyperLinkURL") == "https://example.com/page"
    assert doc.getBookmarks().getByName("footer_mark").getAnchor().getString() == "Sheet tail"
    undo.undo()
    assert footer.getString() == before
    assert not undo.isUndoPossible(), undo.getAllUndoActionTitles()

    # Emptying the bookmark's whole text is refused with the body's error code.
    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content="Page tail", content="", all_matches=False,
    )
    assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", res
    assert footer.getString() == before


@native_test
@with_native_doc("writer")
def test_replace_footer_all_matches_keep_their_own_look(ctx, doc):
    """Two matches with different formatting each keep theirs, and one Undo restores both."""
    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("a Page b Page c")

    def span(start, length):
        cursor = footer.createTextCursor()
        cursor.gotoStart(False)
        cursor.goRight(start, False)
        cursor.goRight(length, True)
        return cursor

    span(0, 2).setPropertyValue("CharWeight", 150.0)
    span(2, 4).setPropertyValue("CharUnderline", 1)
    span(9, 4).setPropertyValue("CharColor", 0xFF0000)
    undo = doc.getUndoManager()
    undo.clear()

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content="Page", content="Sheet", all_matches=True,
    )
    assert res["status"] == "ok" and res["replaced_count"] == 2, res
    assert footer.getString() == "a Sheet b Sheet c"
    first, second = span(2, 5), span(10, 5)
    assert first.getPropertyValue("CharWeight") == 100.0
    assert first.getPropertyValue("CharUnderline") == 1
    assert first.getPropertyValue("CharColor") != 0xFF0000
    assert second.getPropertyValue("CharUnderline") == 0
    assert second.getPropertyValue("CharColor") == 0xFF0000
    undo.undo()
    assert footer.getString() == "a Page b Page c"
    assert not undo.isUndoPossible(), undo.getAllUndoActionTitles()

    # A CRLF in the new text is one line break, not a new paragraph followed by a line break.
    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content="b", content="L1\r\nL2", all_matches=False,
    )
    assert res["status"] == "ok", res
    assert footer.getString().replace("\r\n", "\n") == "a Page L1\nL2 Page c"
    assert len(list(iter_elements(footer.createEnumeration()))) == 1


def _footer_runs(footer):
    """``(text, bold, link)`` for each non-empty portion of the footer's first paragraph."""
    paragraph = next(iter(iter_elements(footer.createEnumeration())))
    return [
        (p.getString(), p.getPropertyValue("CharWeight") == 150.0, p.getPropertyValue("HyperLinkURL"))
        for p, _kind in iter_portions(paragraph.createEnumeration())
        if p.getString()
    ]


def _replace_in_footer(doc, ctx, name, old, new):
    return PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content=old, content=new, all_matches=False,
    )


@native_test
@with_native_doc("writer")
def test_replace_footer_changes_only_the_words_that_differ(ctx, doc):
    """Bold and links stay on their words when the match mixes formats; a full rewrite warns."""
    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")

    def fill(text, start, length, prop, value):
        footer.setString(text)
        cursor = footer.createTextCursor()
        cursor.gotoStart(False)
        cursor.goRight(start, False)
        cursor.goRight(length, True)
        cursor.setPropertyValue(prop, value)

    fill("Confidential Draft v1 end", 0, 12, "CharWeight", 150.0)
    res = _replace_in_footer(doc, ctx, name, "Confidential Draft v1", "Strictly Confidential Draft v1")
    assert res["status"] == "ok" and "warnings" not in res, res
    assert _footer_runs(footer) == [("Strictly Confidential", True, ""), (" Draft v1 end", False, "")]

    url = "https://a.example/"
    fill("See Acme site for v1", 4, 9, "HyperLinkURL", url)
    res = _replace_in_footer(doc, ctx, name, "See Acme site for", "Please visit Acme site for")
    assert res["status"] == "ok", res
    assert _footer_runs(footer) == [("Please visit ", False, ""), ("Acme site", False, url), (" for v1", False, "")]

    fill("Confidential Draft v1 end", 0, 12, "CharWeight", 150.0)
    res = _replace_in_footer(doc, ctx, name, "Confidential Draft v1", "Public release version 2")
    assert res["status"] == "ok", res
    assert any("may have shifted" in warning for warning in res.get("warnings", [])), res


@native_test
@with_native_doc("writer")
def test_replace_footer_reports_no_change_when_text_already_reads_so(ctx, doc):
    """A case-insensitive match that already reads as asked is not reported as a change or a redline."""
    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("See Draft end")
    for recording in (False, True):
        doc.setPropertyValue("RecordChanges", recording)
        res = _replace_in_footer(doc, ctx, name, "draft", "Draft")
        assert res["status"] == "ok" and res["replaced_count"] == 0, res
        assert res["message"].startswith("No change needed") and "tracked" not in res, res
        assert not list_redlines(doc)


@native_test
@with_native_doc("writer")
def test_replace_footer_failed_second_match_drops_the_first_review_record(ctx, doc):
    """In Record mode a later match that fails rolls back the text and the earlier match's record."""
    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("a Page b Page c")
    sessions = []

    def fail_second(session, *args, **kwargs):
        sessions.append(session)
        if len(sessions) == 2:
            assert session.changes, "the first match recorded nothing"
            raise RuntimeError("second write failed")
        return record_preserve_replace(session, *args, **kwargs)

    with (
        unittest.mock.patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=True),
        unittest.mock.patch("plugin.writer.page.record_preserve_replace", fail_second),
    ):
        res = PageReplaceHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx), style=name, region="footer",
            old_content="Page", content="Sheet", all_matches=True,
        )
    assert res["status"] == "error" and "second write failed" in res["message"], res
    assert footer.getString() == "a Page b Page c"
    assert not sessions[0].changes


@native_test
@with_native_doc("writer")
def test_replace_footer_refuses_character_anchor_inside_match(ctx, doc):
    """AT_CHARACTER inside the match is refused and the footer text stays."""
    logo = logo_32_path()
    graphic = _graphic_from_provider(ctx, _file_url_for_path(logo))
    assert graphic is not None

    style, name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Annex 1: Intro")
    cursor = footer.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(len("Annex "), False)
    shape = doc.createInstance("com.sun.star.text.TextGraphicObject")
    shape.setPropertyValue("Graphic", graphic)
    shape.setPropertyValue("AnchorType", AT_CHARACTER)
    shape.setPropertyValue("Width", 800)
    shape.setPropertyValue("Height", 800)
    footer.insertTextContent(cursor, shape, False)
    before = footer.getString()

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=name, region="footer",
        old_content="Annex 1: Intro", content="Annex A: Methods", all_matches=False,
    )
    assert res["status"] == "error", res
    assert footer.getString() == before
    assert _shapes_anchored_in(doc, footer), "refuse path removed the graphic"

@native_test
@with_native_doc("writer")
def test_copy_page_style_clones_height_and_fields_correctly(ctx, doc):
    """
    Verifies fixes for discussion #1424:
    1. Header/footer heights and body distances match the source.
    2. Footer paragraph count doesn't increase (no trailing empty para).
    3. PageNumber fields retain SubType and aren't reset to previous-page (0).
    """
    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("CloneBug1424"):
        pages.removeByName("CloneBug1424")

    style, name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("HeaderBodyDistance", 500)
    style.setPropertyValue("HeaderHeight", 1500)

    style.setPropertyValue("FooterIsOn", True)
    style.setPropertyValue("FooterBodyDistance", 600)
    style.setPropertyValue("FooterHeight", 1200)

    # Set up footer with a CURRENT PageNumber field and ONLY 1 paragraph
    footer = style.getPropertyValue("FooterText")
    footer.setString("Page ")
    cursor = footer.createTextCursor()
    cursor.gotoEnd(False)

    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    field.setPropertyValue("SubType", CURRENT)
    footer.insertTextContent(cursor, field, False)

    # Clone the page style
    stats = copy_page_style(doc, name, "CloneBug1424")
    assert stats["properties_copied"] > 0

    clone = pages.getByName("CloneBug1424")

    # 1. Check heights and distances
    assert abs(int(clone.getPropertyValue("HeaderBodyDistance")) - 500) <= 2
    assert clone.getPropertyValue("HeaderBodyDistance") == style.getPropertyValue("HeaderBodyDistance")
    assert abs(int(clone.getPropertyValue("HeaderHeight")) - 1500) <= 2
    assert clone.getPropertyValue("HeaderHeight") == style.getPropertyValue("HeaderHeight")
    assert abs(int(clone.getPropertyValue("FooterBodyDistance")) - 600) <= 2
    assert clone.getPropertyValue("FooterBodyDistance") == style.getPropertyValue("FooterBodyDistance")
    assert abs(int(clone.getPropertyValue("FooterHeight")) - 1200) <= 2
    assert clone.getPropertyValue("FooterHeight") == style.getPropertyValue("FooterHeight")

    # 2. Check paragraph count
    clone_footer = clone.getPropertyValue("FooterText")
    enum = clone_footer.createEnumeration()
    para_count = 0
    while enum_has_more(enum):
        enum.nextElement()
        para_count += 1
    assert para_count == 1, "Cloned footer should have exactly 1 paragraph, got %d" % para_count

    # 3. Check PageNumber field properties (SubType)
    # Get the fields from the clone_footer
    scan = _scan_region_content(doc, clone_footer)
    assert scan["fields"], "No fields found in cloned footer"

    # We inserted 1 field, find its SubType
    # We can walk the cloned footer to find the textfield
    clone_cursor = clone_footer.createTextCursor()
    clone_cursor.gotoStart(False)

    enum = clone_footer.createEnumeration()
    found_field = False
    while enum_has_more(enum):
        para = enum.nextElement()
        portions = para.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") == "TextField":
                cloned_field = portion.getPropertyValue("TextField")
                if cloned_field.supportsService("com.sun.star.text.textfield.PageNumber"):
                    found_field = True
                    # Assert it's CURRENT (1)
                    assert cloned_field.getPropertyValue("SubType") == CURRENT
    assert found_field, "Could not locate cloned PageNumber field to check SubType"

@native_test
@with_native_doc("writer")
def test_copy_page_style_clones_next_page_number_and_roman(ctx, doc):
    """
    Verifies NEXT-page field with offset 1 and roman numeral survives clone.
    """
    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("CloneBug1424_Next"):
        pages.removeByName("CloneBug1424_Next")

    style, name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Next Page: ")
    cursor = header.createTextCursor()
    cursor.gotoEnd(False)

    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    field.setPropertyValue("SubType", NEXT)
    field.setPropertyValue("Offset", 1)
    field.setPropertyValue("NumberingType", 2) # ROMAN_UPPER
    header.insertTextContent(cursor, field, False)

    # Clone the page style
    stats = copy_page_style(doc, name, "CloneBug1424_Next")
    assert stats["properties_copied"] > 0

    clone = pages.getByName("CloneBug1424_Next")
    clone_header = clone.getPropertyValue("HeaderText")

    enum = clone_header.createEnumeration()
    found_field = False
    while enum_has_more(enum):
        para = enum.nextElement()
        portions = para.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") == "TextField":
                cloned_field = portion.getPropertyValue("TextField")
                if cloned_field.supportsService("com.sun.star.text.textfield.PageNumber"):
                    found_field = True
                    assert cloned_field.getPropertyValue("SubType") == NEXT
                    assert cloned_field.getPropertyValue("Offset") == 1
                    assert cloned_field.getPropertyValue("NumberingType") == 2
    assert found_field, "Could not locate cloned PageNumber field to check properties"


@native_test
@with_native_doc("writer")
def test_is_landscape_does_not_swap_unless_sizes_passed_uno(ctx, doc):
    style, name = _style(doc)
    w_snap = int(style.getPropertyValue("Width"))
    h_snap = int(style.getPropertyValue("Height"))

    res1 = _set_props(doc, ctx, is_landscape=True)
    assert res1["status"] == "ok", res1
    assert style.getPropertyValue("IsLandscape") is True
    assert int(style.getPropertyValue("Width")) == w_snap
    assert int(style.getPropertyValue("Height")) == h_snap

    res2 = _set_props(doc, ctx, is_landscape=True, width_mm=297, height_mm=210)
    assert res2["status"] == "ok", res2
    assert style.getPropertyValue("IsLandscape") is True
    assert abs(int(style.getPropertyValue("Width")) - 29700) <= 2
    assert abs(int(style.getPropertyValue("Height")) - 21000) <= 2


@native_test
@with_native_doc("writer")
def test_numbering_type_roman_upper_uno(ctx, doc):
    from plugin.writer.page import get_page_style_properties

    res = _set_props(doc, ctx, numbering_type=2)
    assert res["status"] == "ok", res

    props = get_page_style_properties(doc, _style_name(doc))
    assert props["properties"]["numbering_type"] == 2


@native_test
@with_native_doc("writer")
def test_page_break_inside_table_cell_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)

    cell = table.getCellByName("A1")
    cell_text = cell.getText()
    cell_cursor = cell_text.createTextCursor()
    cell_cursor.setString("UniqueCellWord")

    tool = PageInsertBreak()
    res = tool.execute(writer_services_tool_context(doc, ctx), before_text="UniqueCellWord", occurrence=0)
    assert res["status"] == "error", res
    assert "table cell" in res["message"]

    assert cell_cursor.getPropertyValue("BreakType") != PAGE_BEFORE


@native_test
@with_native_doc("writer")
def test_page_break_inside_table_cell_with_page_style_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    pages = doc.getStyleFamilies().getByName("PageStyles")
    if pages.hasByName("AnnexCell1424"):
        pages.removeByName("AnnexCell1424")
    copy_page_style(doc, _style_name(doc), "AnnexCell1424")

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)

    cell = table.getCellByName("A1")
    cell_text = cell.getText()
    cell_cursor = cell_text.createTextCursor()
    cell_cursor.setString("UniqueCellWord")

    tool = PageInsertBreak()
    res = tool.execute(
        writer_services_tool_context(doc, ctx),
        before_text="UniqueCellWord",
        page_style="AnnexCell1424",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "error", res
    assert "table cell" in res["message"]

    assert cell_cursor.getPropertyValue("BreakType") != PAGE_BEFORE
    assert cell_cursor.getPropertyValue("PageDescName") != "AnnexCell1424"


@native_test
@with_native_doc("writer")
def test_column_spacing_zero_uno(ctx, doc):
    from plugin.writer.page import PageSetColumns, PageGetColumns

    set_tool = PageSetColumns()
    get_tool = PageGetColumns()
    tool_ctx = writer_services_tool_context(doc, ctx)
    s_name = _style_name(doc)

    res1 = set_tool.execute(tool_ctx, style=s_name, column_count=2, spacing_mm=5)
    assert res1["status"] == "ok", res1

    res2 = set_tool.execute(tool_ctx, style=s_name, column_count=2, spacing_mm=0)
    assert res2["status"] == "ok", res2

    cols_res = get_tool.execute(tool_ctx, style=s_name)
    assert cols_res["status"] == "ok", cols_res
    cols = cols_res["columns"]
    assert len(cols) == 2
    assert cols[0]["right_margin_mm"] == 0.0
    assert cols[1]["left_margin_mm"] == 0.0


@native_test
@with_native_doc("writer")
def test_page_insert_break_anchor_matches_nbsp_and_curly_quotes(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertString(cursor, "Annex\u00a0\u201cstart\u201d", False)

    tool = PageInsertBreak()
    res = tool.execute(writer_services_tool_context(doc, ctx), before_text='Annex "start"', occurrence=0)
    assert res["status"] == "ok", res

    para = _para_with_text(doc, "start")
    assert para is not None
    assert para.getPropertyValue("BreakType") == PAGE_BEFORE


@native_test
@with_native_doc("writer")
def test_page_set_columns_over_cap_leaves_style_uno(ctx, doc):
    from plugin.writer.page import PageGetColumns, PageSetColumns

    set_tool = PageSetColumns()
    get_tool = PageGetColumns()
    tool_ctx = writer_services_tool_context(doc, ctx)
    style, s_name = _style(doc)

    res1 = set_tool.execute(tool_ctx, style=s_name, column_count=2, spacing_mm=5)
    assert res1["status"] == "ok", res1

    res_err = set_tool.execute_safe(tool_ctx, style=s_name, column_count=100, spacing_mm=0)
    assert res_err["status"] == "error", res_err
    assert res_err["code"] == "INVALID_PARAM", res_err

    text_columns = style.getPropertyValue("TextColumns")
    assert text_columns.getColumnCount() == 2

    cols_res = get_tool.execute(tool_ctx, style=s_name)
    assert cols_res["status"] == "ok", cols_res
    cols = cols_res["columns"]
    assert len(cols) == 2
    assert cols[0]["right_margin_mm"] == 2.5
    assert cols[1]["left_margin_mm"] == 2.5


@native_test
@with_native_doc("writer")
def test_page_style_clone_copies_cell_and_nested_cell_logos_uno(ctx, doc):
    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 1)
    header.insertTextContent(header.getStart(), outer, False)
    outer_cell = outer.getCellByName("A1")
    logo_url = _file_url_for_path(logo_32_path())
    g_outer = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g_outer.setPropertyValue("Graphic", _graphic_from_provider(ctx, logo_url))
    g_outer.setPropertyValue("AnchorType", AT_PARAGRAPH)
    g_outer.setPropertyValue("Width", 400)
    g_outer.setPropertyValue("Height", 400)
    outer_cell.insertTextContent(outer_cell.getStart(), g_outer, False)
    g_outer.setName("OuterCellLogo")

    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    outer_cell.insertTextContent(outer_cell.getStart(), inner, False)
    inner_cell = inner.getCellByName("A1")
    g_inner = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g_inner.setPropertyValue("Graphic", _graphic_from_provider(ctx, logo_url))
    g_inner.setPropertyValue("AnchorType", AT_PARAGRAPH)
    g_inner.setPropertyValue("Width", 400)
    g_inner.setPropertyValue("Height", 400)
    inner_cell.insertTextContent(inner_cell.getStart(), g_inner, False)
    g_inner.setName("InnerCellLogo")

    res = copy_page_style(doc, s_name, "ClonedWithCellLogos")
    assert res["shapes_copied"] == 2, res
    assert res["skipped_shapes"] == [], res

    cloned_style = resolve_page_style(doc, "ClonedWithCellLogos")
    scan = _scan_region_content(doc, cloned_style.getPropertyValue("HeaderText"))
    assert len(scan["images"]) == 2, scan


@native_test
@with_native_doc("writer")
def test_page_style_clone_preserves_graphic_layout_and_image_only_header_uno(ctx, doc):
    from plugin.writer.range_copy import region_shapes

    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    logo_url = _file_url_for_path(logo_32_path())
    crop = GraphicCrop(100, 50, 25, 75)
    gfx = doc.createInstance("com.sun.star.text.TextGraphicObject")
    gfx.setPropertyValue("Graphic", _graphic_from_provider(ctx, logo_url))
    gfx.setPropertyValue("AnchorType", AT_PARAGRAPH)
    gfx.setPropertyValue("Width", 500)
    gfx.setPropertyValue("Height", 500)
    gfx.setPropertyValue("TextWrap", WRAP_NONE)
    gfx.setPropertyValue("LeftMargin", 150)
    gfx.setPropertyValue("RightMargin", 250)
    gfx.setPropertyValue("GraphicCrop", crop)
    gfx.setPropertyValue("HoriOrient", 0)
    gfx.setPropertyValue("VertOrient", 0)
    gfx.setPropertyValue("HoriOrientPosition", 300)
    gfx.setPropertyValue("VertOrientPosition", 100)
    header.insertTextContent(header.getStart(), gfx, False)
    gfx.setName("HeaderLayoutLogo")

    res = copy_page_style(doc, s_name, "ClonedLayoutLogo")
    assert res["shapes_copied"] == 1, res
    assert res["skipped_shapes"] == [], res

    cloned_style = resolve_page_style(doc, "ClonedLayoutLogo")
    cloned_header = cloned_style.getPropertyValue("HeaderText")
    shapes = region_shapes(doc, cloned_header)[0]
    assert len(shapes) == 1
    cloned_gfx = shapes[0][0]
    assert cloned_gfx.getPropertyValue("TextWrap") == WRAP_NONE
    assert cloned_gfx.getPropertyValue("LeftMargin") == 150
    assert cloned_gfx.getPropertyValue("RightMargin") == 250
    src_crop = gfx.getPropertyValue("GraphicCrop")
    assert (src_crop.Top, src_crop.Bottom, src_crop.Left, src_crop.Right) != (0, 0, 0, 0)
    cloned_crop = cloned_gfx.getPropertyValue("GraphicCrop")
    assert (cloned_crop.Top, cloned_crop.Bottom, cloned_crop.Left, cloned_crop.Right) == (
        src_crop.Top, src_crop.Bottom, src_crop.Left, src_crop.Right
    )
    assert cloned_gfx.getPropertyValue("HoriOrientPosition") == 300
    assert cloned_gfx.getPropertyValue("VertOrientPosition") == gfx.getPropertyValue("VertOrientPosition")

    # AS_CHARACTER and AT_CHARACTER in "AB" header stay anchored between "A" and "B".
    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    for idx, anchor_type in enumerate((AS_CHARACTER, AT_CHARACTER)):
        s_inline_name = f"InlineSrc_{idx}"
        s_inline = doc.createInstance("com.sun.star.style.PageStyle")
        page_styles.insertByName(s_inline_name, s_inline)
        s_inline.setPropertyValue("HeaderIsOn", True)
        h_inline = s_inline.getPropertyValue("HeaderText")
        h_inline.setString("AB")
        cur = h_inline.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(1, False)
        g_in = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g_in.setPropertyValue("Graphic", _graphic_from_provider(ctx, logo_url))
        g_in.setPropertyValue("AnchorType", anchor_type)
        g_in.setPropertyValue("Width", 300)
        g_in.setPropertyValue("Height", 300)
        h_inline.insertTextContent(cur, g_in, False)

        clone_name = f"ClonedInline_{idx}"
        res_in = copy_page_style(doc, s_inline_name, clone_name)
        assert res_in["shapes_copied"] == 1, res_in
        c_header = resolve_page_style(doc, clone_name).getPropertyValue("HeaderText")
        c_shapes = region_shapes(doc, c_header)[0]
        assert len(c_shapes) == 1
        measure = c_header.createTextCursor()
        measure.gotoStart(False)
        measure.gotoRange(c_shapes[0][0].getAnchor().getStart(), True)
        assert measure.getString() == "A", (anchor_type.value, measure.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_page_back_color_schema_variants_reach_page_style_uno(ctx, doc):
    """Every back_color form the schema accepts goes through argument preparation and lands as BackColor."""
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.page import get_page_style_properties

    tool = PageSetStyleProperties()
    tool_ctx = writer_services_tool_context(doc, ctx)
    style, s_name = _style(doc)
    # (argument, BackColor read back, FillStyle, FillTransparence). -1 is LibreOffice's COL_TRANSPARENT,
    # which turns the fill off; 0x7FFF0000 is red with its alpha byte kept as about 50% transparency.
    cases = [
        ("#FF0000", 0xFF0000, SOLID, 0),
        ("red", 0xFF0000, SOLID, 0),
        ("transparent", -1, FILL_NONE, 0),
        (-1, -1, FILL_NONE, 0),
        (2147418112, 2147418112, SOLID, 50),
    ]
    for raw, back_color, fill_style, transparence in cases:
        # Start each case from a different solid fill so a write that does nothing cannot pass.
        style.setPropertyValue("BackColor", 0x00FF00)
        prepared = prepare_tool_call(tool, tool_ctx, "page_set_style_properties", {"style": s_name, "back_color": raw})
        assert prepared.error is None, (raw, prepared.error)
        res = tool.execute(tool_ctx, **prepared.kwargs)
        assert res["status"] == "ok", (raw, res)
        assert style.getPropertyValue("BackColor") == back_color, raw
        assert style.getPropertyValue("BackTransparent") is (fill_style == FILL_NONE), raw
        assert style.getPropertyValue("FillStyle") == fill_style, raw
        assert style.getPropertyValue("FillTransparence") == transparence, raw

    # The back_color that page_get_style_properties reports for a half-transparent fill writes back unchanged.
    style.setPropertyValue("FillStyle", SOLID)
    style.setPropertyValue("FillColor", 0xFF0000)
    style.setPropertyValue("FillTransparence", 50)
    props = get_page_style_properties(doc, s_name)["properties"]
    res_rt = tool.execute(tool_ctx, style=s_name, back_color=props["back_color"])
    assert res_rt["status"] == "ok", res_rt
    assert style.getPropertyValue("FillColor") == 0xFF0000
    assert style.getPropertyValue("FillTransparence") == 50


@native_test
@with_native_doc("writer")
def test_replace_header_ignores_struck_text_uno(ctx, doc):

    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Acme one Acme")

    doc.setPropertyValue("RecordChanges", True)
    try:
        assert _set_text(doc, ctx, "header", "<p>Acme two Acme</p>")["status"] == "ok"
        tool = PageReplaceHeaderFooterText()
        res1 = tool.execute(
            writer_services_tool_context(doc, ctx),
            style=s_name,
            region="header",
            old_content="Acme",
            content="Beta",
            all_matches=True,
        )
        assert res1["status"] == "ok", res1
        assert res1["replaced_count"] == 2, res1

        res2 = tool.execute(
            writer_services_tool_context(doc, ctx),
            style=s_name,
            region="header",
            old_content="Acme",
            content="Gamma",
            all_matches=True,
        )
        assert res2["status"] == "error" and "not found" in res2["message"].lower(), res2

        reject_all_changes(doc, ctx)
        assert header.getString() == "Acme one Acme"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_replace_header_with_table_uno(ctx, doc):
    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    cur = header.createTextCursor()
    cur.gotoEnd(False)
    header.insertString(cur, "Acme", False)

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx),
        style=s_name,
        region="header",
        old_content="Acme",
        content="Beta",
        all_matches=False,
    )
    assert res["status"] == "ok", res
    assert res["replaced_count"] == 1, res


@native_test
@with_native_doc("writer")
def test_copy_page_style_leaves_out_struck_header_uno(ctx, doc):
    from plugin.writer.range_copy import region_shapes

    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "first", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "second", False)

    gfx = doc.createInstance("com.sun.star.text.TextGraphicObject")
    gfx.setPropertyValue("Graphic", _graphic_from_provider(ctx, _file_url_for_path(logo_32_path())))
    gfx.setPropertyValue("AnchorType", AT_PARAGRAPH)
    gfx.setPropertyValue("Width", 300)
    gfx.setPropertyValue("Height", 300)
    header.insertTextContent(header.getStart(), gfx, False)
    gfx.setName("CloneLogo")

    doc.setPropertyValue("RecordChanges", True)
    try:
        from plugin.doc.text_helpers import iter_elements
        from plugin.writer.page import PageGetHeaderFooterText

        got = PageGetHeaderFooterText().execute(writer_services_tool_context(doc, ctx), style=s_name, region="header", include_images=False)
        assert got["status"] == "ok", got
        wrote = _set_text(doc, ctx, "header", got["content"])
        assert wrote["status"] == "ok", wrote
        res = copy_page_style(doc, s_name, "ClonedStruckHeader")
        assert res["shapes_copied"] == 1, res
        cloned_header = resolve_page_style(doc, "ClonedStruckHeader").getPropertyValue("HeaderText")
        paras = [p.getString() for p in iter_elements(cloned_header.createEnumeration())]
        assert paras == ["first", "second"], paras
        assert len(region_shapes(doc, cloned_header)[0]) == 1
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_page_insert_break_uses_pinned_caret_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha beta gamma", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second para", False)
    cur.gotoStart(False)
    cur.goRight(6, False)
    controller = doc.getCurrentController()
    controller.select(cur)

    tctx = pinned_writer_tool_context(doc, ctx)
    controller.getViewCursor().gotoEnd(False)

    res = PageInsertBreak().execute(tctx)
    assert res["status"] == "ok", res

    paras = []
    enum = text.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        paras.append((el.getString(), el.getPropertyValue("BreakType")))
    assert paras == [("Alpha beta gamma", PAGE_BEFORE), ("Second para", NONE)], paras


@native_test
@with_native_doc("writer")
def test_page_replace_header_footer_with_controls_fields_and_frame_uno(ctx, doc):
    tool = PageReplaceHeaderFooterText()
    tool_ctx = writer_services_tool_context(doc, ctx)
    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    # 1. ContentControl, MetadataField, and Input field before "yy" all replace "yy" -> "ZZ".
    for kind in ("ContentControl", "MetadataField", "Input"):
        header.setString("")
        cur = header.createTextCursor()
        if kind == "Input":
            header.insertString(cur, "xx ", False)
            fld = doc.createInstance("com.sun.star.text.TextField.Input")
            fld.setPropertyValue("Content", "CTRL")
            header.insertTextContent(cur, fld, False)
            header.insertString(cur, " yy", False)
        else:
            header.setString("xx CTRL yy")
            cur.gotoStart(False)
            cur.goRight(3, False)
            cur.goRight(4, True)
            svc = (
                "com.sun.star.text.ContentControl"
                if kind == "ContentControl"
                else "com.sun.star.text.textfield.MetadataField"
            )
            header.insertTextContent(cur, doc.createInstance(svc), True)

        res = tool.execute_safe(tool_ctx, style=s_name, region="header", old_content="yy", content="ZZ", all_matches=False)
        assert res["status"] == "ok", (kind, res)
        assert header.getString() == "xx CTRL ZZ", (kind, header.getString())

    # 2. AS_CHARACTER frame before "yy".
    header.setString("")
    cur = header.createTextCursor()
    header.insertString(cur, "xx ", False)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AS_CHARACTER)
    frame.Width = 500
    frame.Height = 500
    header.insertTextContent(cur, frame, False)
    header.insertString(cur, " yy", False)
    res_frame = tool.execute_safe(tool_ctx, style=s_name, region="header", old_content="yy", content="ZZ", all_matches=False)
    assert res_frame["status"] == "ok", res_frame
    assert header.getString() == "xx  ZZ"

    # 3. Replacing text inside a ContentControl keeps the ContentControl portion intact;
    # a match crossing a control edge ("x CT") is refused with unchanged text.
    header.setString("xx CTRL yy")
    cur = header.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, False)
    cur.goRight(4, True)
    header.insertTextContent(cur, doc.createInstance("com.sun.star.text.ContentControl"), True)
    res_edge = tool.execute_safe(tool_ctx, style=s_name, region="header", old_content="x CT", content="NO", all_matches=False)
    assert res_edge["status"] == "error", res_edge
    assert header.getString() == "xx CTRL yy"

    res_inner = tool.execute_safe(tool_ctx, style=s_name, region="header", old_content="CTRL", content="DONE", all_matches=False)
    assert res_inner["status"] == "ok", res_inner
    assert header.getString() == "xx DONE yy"
    para = header.createEnumeration().nextElement()
    kinds = []
    penum = para.createEnumeration()
    while enum_has_more(penum):
        kinds.append(penum.nextElement().getPropertyValue("TextPortionType"))
    assert "ContentControl" in kinds, kinds


def _header_paragraph_and_table(header):
    """First live paragraph string and the first table in *header*."""
    para_text = None
    table = None
    enum = header.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable") is True:
            table = el
        elif para_text is None:
            para_text = el.getString()
    return para_text, table


@native_test
@with_native_doc("writer")
def test_replace_header_table_cell_text_uno(ctx, doc):
    """A header table cell is searched with the region's paragraphs; replace stays in the cell."""
    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Draft")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    end = header.createTextCursor()
    end.gotoEnd(False)
    header.insertTextContent(end, tbl, False)
    tbl.getCellByName("A1").setString("Logo")
    cell = tbl.getCellByName("B1")
    cell.setString("Draft")
    look = cell.createTextCursor()
    look.gotoStart(False)
    look.gotoEnd(True)
    look.setPropertyValue("CharWeight", BOLD)

    tool = PageReplaceHeaderFooterText()
    tctx = writer_services_tool_context(doc, ctx)
    missing = tool.execute(
        tctx, style=style_name, region="header", old_content="Nope", content="Final", all_matches=False
    )
    assert missing["status"] == "error", missing
    assert missing["message"] == "'Nope' was not found in the header of page style '%s'." % style_name

    second = tool.execute(
        tctx,
        style=style_name,
        region="header",
        old_content="Draft",
        content="Final",
        occurrence=1,
        all_matches=False,
    )
    assert second["status"] == "ok" and second["replaced_count"] == 1, second
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == "Draft", para_text
    assert table.getCellByName("A1").getString() == "Logo"
    assert table.getCellByName("B1").getString() == "Final"
    kept = table.getCellByName("B1").createTextCursor()
    kept.gotoStart(False)
    kept.gotoEnd(True)
    assert kept.getPropertyValue("CharWeight") == BOLD

    doc.getUndoManager().undo()
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == "Draft" and table.getCellByName("B1").getString() == "Draft"

    both = tool.execute(
        tctx, style=style_name, region="header", old_content="Draft", content="Final", all_matches=True
    )
    assert both["status"] == "ok" and both["replaced_count"] == 2, both
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == "Final", para_text
    assert table.getCellByName("B1").getString() == "Final"
    kept = table.getCellByName("B1").createTextCursor()
    kept.gotoStart(False)
    kept.gotoEnd(True)
    assert kept.getPropertyValue("CharWeight") == BOLD

    doc.getUndoManager().undo()
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == "Draft", para_text
    assert table.getCellByName("B1").getString() == "Draft"
    kept = table.getCellByName("B1").createTextCursor()
    kept.gotoStart(False)
    kept.gotoEnd(True)
    assert kept.getPropertyValue("CharWeight") == BOLD

    table.getCellByName("B1").setPropertyValue("IsProtected", True)
    locked = tool.execute(
        tctx,
        style=style_name,
        region="header",
        old_content="Draft",
        content="Final",
        occurrence=1,
        all_matches=False,
    )
    assert locked["status"] == "error" and locked.get("code") == "CELLS_PROTECTED", locked
    assert table.getCellByName("B1").getString() == "Draft"
    para_text, _table = _header_paragraph_and_table(header)
    assert para_text == "Draft", para_text


@native_test
@with_native_doc("writer")
def test_replace_header_skips_locked_and_value_cells_uno(ctx, doc):
    """all_matches edits a header paragraph and a nested-table host cell, and skips locked cells."""
    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    header.setString("placeholder")
    end = header.createTextCursor()
    end.gotoEnd(False)
    header.insertTextContent(end, tbl, False)
    number = tbl.getCellByName("A2")
    number.setValue(1200.0)
    needle = number.getString()
    header_para = header.createEnumeration().nextElement()
    header_para.setString(needle)
    host = tbl.getCellByName("A1")
    host.setString("%s host" % needle)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host_end = host.createTextCursor()
    host_end.gotoEnd(False)
    host.insertTextContent(host_end, inner, False)
    inner.getCellByName("A1").setString("inner")
    protected = tbl.getCellByName("B1")
    protected.setString(needle)
    protected.setPropertyValue("IsProtected", True)
    tbl.getCellByName("B2").setString("keep")

    tool = PageReplaceHeaderFooterText()
    tctx = writer_services_tool_context(doc, ctx)
    res = tool.execute(
        tctx, style=style_name, region="header", old_content=needle, content="Final", all_matches=True
    )
    assert res["status"] == "ok" and res["replaced_count"] == 2, res
    assert "B1" in res["message"] and "A2" in res["message"], res
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == "Final", para_text
    assert table.getCellByName("A1").getString().startswith("Final host")
    nested = None
    cell_enum = table.getCellByName("A1").createEnumeration()
    while enum_has_more(cell_enum):
        el = cell_enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable") is True:
            nested = el
    assert nested is not None
    assert nested.getCellByName("A1").getString() == "inner"
    assert table.getCellByName("B1").getString() == needle
    assert table.getCellByName("A2").getString() == needle
    assert table.getCellByName("A2").getValue() == 1200.0
    assert table.getCellByName("B2").getString() == "keep"
    header_tables = 0
    header_enum = header.createEnumeration()
    while enum_has_more(header_enum):
        el = header_enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable") is True:
            header_tables += 1
    assert header_tables == 1

    doc.getUndoManager().undo()
    para_text, table = _header_paragraph_and_table(header)
    assert para_text == needle, para_text
    assert table.getCellByName("A1").getString().startswith("%s host" % needle)
    nested = None
    cell_enum = table.getCellByName("A1").createEnumeration()
    while enum_has_more(cell_enum):
        el = cell_enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable") is True:
            nested = el
    assert nested is not None
    assert nested.getCellByName("A1").getString() == "inner"
    assert table.getCellByName("B1").getString() == needle
    assert table.getCellByName("A2").getValue() == 1200.0

    # Reading order: header paragraph, A1 host, B1, A2. Occurrence 3 is the number cell.
    number_only = tool.execute(
        tctx,
        style=style_name,
        region="header",
        old_content=needle,
        content="Final",
        occurrence=3,
        all_matches=False,
    )
    assert number_only["status"] == "error" and number_only.get("code") == "VALUE_OR_FORMULA_CELL", number_only
    assert table.getCellByName("A2").getValue() == 1200.0


@native_test
@with_native_doc("writer")
def test_replace_header_refuses_cell_in_pending_row_insertion_uno(ctx, doc):
    """A recorded header-cell replace over Alice's pending row insertion is refused; Reject All still removes the row."""
    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Lead")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    end = header.createTextCursor()
    end.gotoEnd(False)
    header.insertTextContent(end, tbl, False)
    tbl.getCellByName("A1").setString("Kept Draft")
    with recording_as(doc, ctx, "Alice"):
        tbl.getRows().insertByIndex(1, 1)
        tbl.getCellByName("A2").setString("Draft row")
        tbl.getCellByName("B2").setString("x")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = PageReplaceHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx),
            style=style_name,
            region="header",
            old_content="Draft",
            content="Final",
            occurrence=1,
            all_matches=False,
        )
        assert res["status"] == "error" and res.get("code") == "CELL_IN_PENDING_INSERTION", res
        assert tbl.getCellByName("A2").getString() == "Draft row"
        assert tbl.getRows().getCount() == 2
    finally:
        doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)
    _para_text, table = _header_paragraph_and_table(header)
    assert table.getRows().getCount() == 1
    assert table.getCellByName("A1").getString() == "Kept Draft"


@native_test
@with_native_doc("writer")
def test_replace_header_table_cell_refreshes_formula_uno(ctx, doc):
    """Replacing text in a header cell recalculates a Writer formula that reads it; Undo and Redo keep both."""
    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Lead")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    end = header.createTextCursor()
    end.gotoEnd(False)
    header.insertTextContent(end, tbl, False)
    tbl.getCellByName("A1").setString("12")
    tbl.getCellByName("B1").setFormula("<A1>*2")
    assert tbl.getCellByName("B1").getString() == "24"

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx),
        style=style_name,
        region="header",
        old_content="12",
        content="15",
        all_matches=False,
    )
    assert res["status"] == "ok" and res["replaced_count"] == 1, res
    assert tbl.getCellByName("A1").getString() == "15"
    assert tbl.getCellByName("B1").getString() == "30"

    um = doc.getUndoManager()
    um.undo()
    assert tbl.getCellByName("A1").getString() == "12"
    assert tbl.getCellByName("B1").getString() == "24"
    um.redo()
    assert tbl.getCellByName("A1").getString() == "15"
    assert tbl.getCellByName("B1").getString() == "30"


@native_test
@with_native_doc("writer")
def test_replace_header_after_inline_logo_uno(ctx, doc):
    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    g = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g.setPropertyValue("AnchorType", AS_CHARACTER)
    g.setPropertyValue("GraphicURL", _file_url_for_path(logo_32_path()))
    header.insertTextContent(cur, g, False)
    header.insertString(cur, " OldText", False)

    res = PageReplaceHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx),
        style=style_name,
        region="header",
        old_content="OldText",
        content="NewText",
        all_matches=False,
    )
    assert res["status"] == "ok", res
    assert "NewText" in header.getString()
    assert "OldText" not in header.getString()
    assert doc.getDrawPage().getCount() == 1


@native_test
@with_native_doc("writer")
def test_copy_page_style_joins_struck_paragraphs_uno(ctx, doc):
    from plugin.doc.text_helpers import iter_elements

    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "keep one", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "two tail", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "gone", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "after", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = header.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.goRight(4, False)
        del_cur.gotoNextParagraph(True)
        del_cur.goRight(4, True)
        del_cur.setString("")

        gone_para = [p for p in iter_elements(header.createEnumeration()) if p.getString() == "gone"][0]
        mid_cur = header.createTextCursorByRange(gone_para)
        mid_cur.gotoStartOfParagraph(False)
        mid_cur.gotoEndOfParagraph(True)
        mid_cur.setString("")

        copy_page_style(doc, style_name, "ClonedStyle")

        cloned_header = doc.getStyleFamilies().getByName("PageStyles").getByName("ClonedStyle").getPropertyValue("HeaderText")
        cloned_paras = []
        enum = cloned_header.createEnumeration()
        while enum_has_more(enum):
            cloned_paras.append(enum.nextElement().getString())

        accept_all_changes(doc, ctx)
        accept_paras = []
        enum2 = header.createEnumeration()
        while enum_has_more(enum2):
            accept_paras.append(enum2.nextElement().getString())

        assert accept_paras == ["keeptail", "", "after"], accept_paras
        assert cloned_paras == accept_paras, (cloned_paras, accept_paras)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_scan_region_content_sees_nested_input_field_in_content_control_uno(ctx, doc):
    style, _ = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    cur = header.createTextCursor()
    cc_start = cur.getStart()
    inp = doc.createInstance("com.sun.star.text.TextField.Input")
    inp.setPropertyValue("Content", "hdr-val")
    header.insertTextContent(cur, inp, False)
    cc_cur = header.createTextCursorByRange(cc_start)
    cc_cur.gotoRange(cur.getEnd(), True)
    cc = doc.createInstance("com.sun.star.text.ContentControl")
    header.insertTextContent(cc_cur, cc, True)

    scan = _scan_region_content(doc, header)
    assert any(f["presentation"] == "hdr-val" for f in scan["fields"]), scan

    # MetadataField at top level is still listed in scan["fields"].
    header.setString("meta-val")
    mcur = header.createTextCursor()
    mcur.gotoStart(False)
    mcur.gotoEnd(True)
    meta = doc.createInstance("com.sun.star.text.textfield.MetadataField")
    header.insertTextContent(mcur, meta, True)

    scan_meta = _scan_region_content(doc, header)
    assert any(f["presentation"] == "meta-val" for f in scan_meta["fields"]), scan_meta


def _seed_header_with_alice_redlines(ctx, doc):
    from plugin.writer import review_authors

    style, _ = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Head keeps HEADDEL word end.")

    prev_author = review_authors.begin(ctx)
    review_authors.set_office_author(ctx, "Alice")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = header.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Head keeps "), False)
        cur.goRight(len("HEADDEL "), True)
        cur.setString("")

        ins = header.createTextCursor()
        ins.gotoEnd(False)
        header.insertString(ins, " HEADINS", False)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)
    return header


@native_test
@with_native_doc("writer", reuse=False)
def test_set_header_refuses_unrecorded_rewrite_over_pending_changes_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer.page import PageGetHeaderFooterText

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        header = _seed_header_with_alice_redlines(ctx, doc)
        before_count = doc.getRedlines().getCount()
        assert before_count == 2

        tctx = writer_services_tool_context(doc, ctx)
        read_res = PageGetHeaderFooterText().execute(
            tctx, style="Standard", region="header", include_images=False
        )
        assert read_res["status"] == "ok", read_res

        res = _set_text(doc, ctx, "header", read_res["content"])
        assert res.get("status") == "error", res
        assert res.get("code") == "PENDING_TRACKED_CHANGES", res
        assert doc.getRedlines().getCount() == before_count

        reject_all_changes(doc, ctx)
        assert header.getString() == "Head keeps HEADDEL word end."
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_set_header_in_record_mode_is_tracked_and_rejects_uno(ctx, doc):
    from plugin.framework.config import get_config, save

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        header = _seed_header_with_alice_redlines(ctx, doc)
        res = _set_text(doc, ctx, "header", "<p>Brand new header</p>")
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res
        assert "style_unreviewed" not in res, res
        alice = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc) if r["RedlineAuthor"] == "Alice"]
        assert alice == [("Delete", "Alice")], alice

        reject_all_changes(doc, ctx)
        assert header.getString() == "Head keeps HEADDEL word end."
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_header_in_record_mode_is_tracked_and_rejects_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors

    style, _ = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Old header ACME text")

    prev_author = review_authors.begin(ctx)
    review_authors.set_office_author(ctx, "Alice")
    doc.setPropertyValue("RecordChanges", True)
    try:
        ins = header.createTextCursor()
        ins.gotoEnd(False)
        header.insertString(ins, " ALIHDR", False)

        cur = header.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Old header "), False)
        cur.goRight(len("ACME "), True)
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)

    prev_mode = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = PageReplaceHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx),
            style="Standard",
            region="header",
            old_content="ALIHDR",
            content="X3",
            all_matches=False,
        )
        assert res.get("status") == "ok", res
        assert res.get("tracked") is True, res
        assert "style_unreviewed" not in res, res

        reject_all_changes(doc, ctx)
        assert header.getString() == "Old header ACME text"
    finally:
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_header_unrecorded_over_foreign_insertion_refused_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors

    style, _ = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Old header ACME text")

    prev_author = review_authors.begin(ctx)
    review_authors.set_office_author(ctx, "Alice")
    doc.setPropertyValue("RecordChanges", True)
    try:
        ins = header.createTextCursor()
        ins.gotoEnd(False)
        header.insertString(ins, " ALIHDR", False)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)

    prev_mode = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        res = PageReplaceHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx),
            style="Standard",
            region="header",
            old_content="ALIHDR",
            content="X3",
            all_matches=False,
        )
        assert res.get("status") == "error", res
        assert res.get("code") == "MATCH_IN_PENDING_INSERTION", res
        assert header.getString() == "Old header ACME text ALIHDR"

        reject_all_changes(doc, ctx)
        assert header.getString() == "Old header ACME text"
    finally:
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_header_write_while_user_records_reports_tracked_without_review_mode_uno(ctx, doc):
    """Review Off, user's own Track Changes on: the header write is tracked, pending review, and has no review_mode."""

    style, _ = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Old header ACME")

    doc.setPropertyValue("RecordChanges", True)
    try:
        written = _set_text(doc, ctx, "header", "<p>New header line</p>")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert written["status"] == "ok", written
    assert written.get("tracked") is True and written.get("pending_review") is True, written
    assert "review_mode" not in written, written
    reject_all_changes(doc, ctx)
    assert header.getString() == "Old header ACME"


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_header_footer_single_match_refuses_while_undo_locked_uno(ctx, doc):
    """Single-match header/footer replace refuses with UNDO_UNAVAILABLE when undo is locked."""
    from plugin.doc.compound_undo import undo_titles

    style, _ = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("See Annex A.")
    titles_before = undo_titles(doc)

    um = doc.getUndoManager()
    um.lock()
    try:
        res = PageReplaceHeaderFooterText().execute(
            writer_services_tool_context(doc, ctx),
            style="Standard",
            region="footer",
            old_content="Annex",
            content="Schedule",
            all_matches=False,
        )
    finally:
        um.unlock()

    assert res.get("status") == "error", res
    assert res.get("code") == "UNDO_UNAVAILABLE", res
    assert footer.getString() == "See Annex A."
    assert undo_titles(doc) == titles_before


def _footer_with_description_and_page_field(doc, *, include_user_field=False):
    doc.getDocumentProperties().Description = "Matter 1234"
    style, _ = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Ref ")
    cur = footer.createTextCursor()
    cur.gotoEnd(False)
    if include_user_field:
        master = doc.createInstance("com.sun.star.text.fieldmaster.User")
        master.setPropertyValue("Name", "Client")
        master.setPropertyValue("Content", "Acme")
        uf = doc.createInstance("com.sun.star.text.textfield.User")
        uf.attachTextFieldMaster(master)
        footer.insertTextContent(cur, uf, False)
    footer.insertTextContent(cur, doc.createInstance("com.sun.star.text.textfield.docinfo.Description"), False)
    footer.insertString(cur, " p ", False)
    pn = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    pn.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    footer.insertTextContent(cur, pn, False)
    doc.getTextFields().refresh()
    return footer


def _read_footer_without_description_span(doc, ctx):
    tctx = writer_services_tool_context(doc, ctx)
    read_res = PageGetHeaderFooterText().execute(
        tctx, style="Standard", region="footer", include_images=False
    )
    assert read_res.get("status") == "ok", read_res
    return re.sub(
        r'<span\b[^>]*\btitle="description"[^>]*>(.*?)</span>',
        r"\1",
        read_res["content"],
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_warns_about_fields_it_cannot_recreate_uno(ctx, doc):
    """page_set_header_footer_text emits FIELD_NOT_RESTORED for live fields outside HEADER_FIELD_SPECS."""
    footer = _footer_with_description_and_page_field(doc, include_user_field=True)
    text_before = footer.getString()

    # Replacement content that drops the unrestorable <span title="description"> span
    # triggers the FIELD_NOT_RESTORED warning (keeping the span is refused). The User
    # field (Acme) has no span in the read, but its shown text is unchanged so it is restored.
    dropped_span_html = _read_footer_without_description_span(doc, ctx)
    set_res = _set_text(doc, ctx, "footer", dropped_span_html)
    assert set_res.get("status") == "ok", set_res
    warnings = [w for w in (set_res.get("warnings") or []) if w.get("code") == "FIELD_NOT_RESTORED"]
    assert len(warnings) == 1, set_res
    msg = warnings[0].get("message", "")
    assert "Acme" not in msg, msg
    assert "Matter 1234" in msg, msg
    assert "Page number" not in msg, msg

    assert footer.getString() == text_before
    live_fields = [
        portion
        for para in iter_elements(footer.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration(), include_metadata_fields=True)
        if kind == "TextField"
    ]
    assert len(live_fields) == 2, live_fields


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_keeps_field_not_restored_when_shape_walk_fails_uno(ctx, doc):
    """page_set_header_footer_text keeps FIELD_NOT_RESTORED even if the draw-page shape walk would fail."""
    _footer_with_description_and_page_field(doc)
    dropped_span_html = _read_footer_without_description_span(doc, ctx)
    with unittest.mock.patch("plugin.writer.page.region_shapes", side_effect=RuntimeError("shape read failed")):
        set_res = _set_text(doc, ctx, "footer", dropped_span_html)
    assert set_res.get("status") == "ok", set_res
    warnings = [w for w in (set_res.get("warnings") or []) if w.get("code") == "FIELD_NOT_RESTORED"]
    assert len(warnings) == 1, set_res
    assert "Matter 1234" in warnings[0].get("message", ""), warnings[0]


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_refuses_unrestorable_field_span_and_keeps_region_uno(ctx, doc):
    """page_set_header_footer_text refuses a field span outside HEADER_FIELD_SPECS with FIELD_NOT_RESTORED and leaves the footer unchanged."""
    style, _ = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Original Footer")

    res = _set_text(doc, ctx, "footer", '<p><span title="description">d</span></p>')
    assert res.get("status") == "error", res
    assert res.get("code") == "FIELD_NOT_RESTORED", res
    assert footer.getString() == "Original Footer"


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_refused_field_span_keeps_undo_and_auto_height_uno(ctx, doc):
    """Refused field span does not change FooterIsDynamicHeight or clear undo history."""
    style, _ = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    style.setPropertyValue("FooterIsDynamicHeight", True)

    text = doc.getText()
    text.insertString(text.getEnd(), "x", False)
    before = undo_titles(doc)
    assert before

    res = _set_text(doc, ctx, "footer", '<p><span title="description">d</span></p>', auto_height=False)
    assert res.get("status") == "error", res
    assert res.get("code") == "FIELD_NOT_RESTORED", res
    assert undo_titles(doc) == before
    assert style.getPropertyValue("FooterIsDynamicHeight") is True


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_refused_field_span_keeps_region_off_and_undo_uno(ctx, doc):
    """Refused field span does not turn FooterIsOn on or clear undo history."""
    style, _ = _style(doc)
    style.setPropertyValue("FooterIsOn", False)

    text = doc.getText()
    text.insertString(text.getEnd(), "x", False)
    before = undo_titles(doc)
    assert before

    res = _set_text(doc, ctx, "footer", '<p><span title="description">d</span></p>')
    assert res.get("status") == "error", res
    assert res.get("code") == "FIELD_NOT_RESTORED", res
    assert undo_titles(doc) == before
    assert style.getPropertyValue("FooterIsOn") is False


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_with_style_and_restart_is_one_undo_step_uno(ctx, doc):
    """page_insert_break with page_style and restart_page_number lands in one undo step."""
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "First para", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Second para", False)

    um = doc.getUndoManager()
    um.clear()
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = PageInsertBreak().execute(
        tctx,
        before_text="Second para",
        occurrence=0,
        page_style="Standard",
        restart_page_number=3,
    )
    assert res["status"] == "ok", res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    sd = doc.createSearchDescriptor()
    sd.SearchString = "Second para"
    found = doc.findFirst(sd)
    assert found is not None
    para_cur = text.createTextCursorByRange(found.getStart())
    assert para_cur.getPropertyValue("BreakType") == NONE
    assert not para_cur.getPropertyValue("PageDescName")
    assert (para_cur.getPropertyValue("PageNumberOffset") or 0) == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_style_clone_page_style_keeps_first_and_left_headers_uno(ctx, doc):
    """Cloning a page style keeps FirstIsShared/HeaderIsShared/FooterIsShared and distinct region texts."""
    styles = doc.getStyleFamilies().getByName("PageStyles")
    name = _style_name(doc)
    src = styles.getByName(name)
    src.setPropertyValue("HeaderIsOn", True)
    src.setPropertyValue("FooterIsOn", True)
    src.setPropertyValue("FirstIsShared", False)
    src.setPropertyValue("HeaderIsShared", False)
    src.setPropertyValue("FooterIsShared", False)
    src.getPropertyValue("HeaderText").setString("SHARED")
    src.getPropertyValue("HeaderTextFirst").setString("FIRST")
    src.getPropertyValue("HeaderTextLeft").setString("LEFT_HDR")
    src.getPropertyValue("FooterText").setString("FOOT")
    src.getPropertyValue("FooterTextFirst").setString("FIRST_FOOT")
    src.getPropertyValue("FooterTextLeft").setString("LEFT_FOOT")

    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = StyleClone().execute(tctx, style=name, new_style="Copy", family="PageStyles")
    assert res["status"] == "ok", res

    clone = styles.getByName("Copy")
    assert clone.getPropertyValue("HeaderIsOn") is True
    assert clone.getPropertyValue("FooterIsOn") is True
    assert clone.getPropertyValue("FirstIsShared") is False
    assert clone.getPropertyValue("HeaderIsShared") is False
    assert clone.getPropertyValue("FooterIsShared") is False
    assert clone.getPropertyValue("HeaderText").getString() == "SHARED"
    assert clone.getPropertyValue("HeaderTextFirst").getString() == "FIRST"
    assert clone.getPropertyValue("HeaderTextLeft").getString() == "LEFT_HDR"
    assert clone.getPropertyValue("FooterText").getString() == "FOOT"
    assert clone.getPropertyValue("FooterTextFirst").getString() == "FIRST_FOOT"
    assert clone.getPropertyValue("FooterTextLeft").getString() == "LEFT_FOOT"


@native_test
@with_native_doc("writer", reuse=False)
def test_page_tools_warn_when_clearing_undo_uno(ctx, doc):
    """page_set_style_properties, page_set_columns, and page style_clone warn when they clear prior undo steps."""
    expected_warning = tr(PAGE_STYLE_UNDO_CLEARED_WARNING)
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    name = _style_name(doc)
    body = doc.getText()

    # Empty undo stack before: no warning.
    doc.getUndoManager().clear()
    res_empty = PageSetStyleProperties().execute(tctx, style=name, left_margin_mm=22)
    assert res_empty["status"] == "ok", res_empty
    assert "warning" not in res_empty, res_empty

    # 1. page_set_style_properties with prior edit -> clears undo and warns.
    body.insertString(body.getEnd(), "edit1 ", False)
    assert undo_titles(doc)
    res_props = PageSetStyleProperties().execute(tctx, style=name, left_margin_mm=25)
    assert res_props["status"] == "ok", res_props
    assert undo_titles(doc) == ()
    assert res_props.get("warning") == expected_warning, res_props

    # Setting an equal value skips the write, preserves undo, and does not warn.
    body.insertString(body.getEnd(), "edit_eq ", False)
    before_eq = undo_titles(doc)
    assert before_eq
    res_eq = PageSetStyleProperties().execute(tctx, style=name, left_margin_mm=25)
    assert res_eq["status"] == "ok", res_eq
    assert res_eq["updated"] == [], res_eq
    assert undo_titles(doc) == before_eq
    assert "warning" not in res_eq, res_eq

    # Setting header_height_mm while the header is off refuses and preserves undo.
    res_hdr_off = PageSetStyleProperties().execute(tctx, style=name, header_height_mm=25)
    assert res_hdr_off["status"] == "error", res_hdr_off
    assert undo_titles(doc) == before_eq

    # No-op page_set_style_properties preserves undo and does not warn.
    body.insertString(body.getEnd(), "edit_noop ", False)
    before_noop = undo_titles(doc)
    assert before_noop
    res_noop = PageSetStyleProperties().execute(tctx, style=name)
    assert res_noop["status"] == "ok", res_noop
    assert undo_titles(doc) == before_noop
    assert "warning" not in res_noop, res_noop

    # 2. page_set_columns with prior edit -> clears undo and warns.
    res_cols = PageSetColumns().execute(tctx, style=name, column_count=2, spacing_mm=5)
    assert res_cols["status"] == "ok", res_cols
    assert undo_titles(doc) == ()
    assert res_cols.get("warning") == expected_warning, res_cols

    # Repeating the same 2-column layout preserves undo and does not warn.
    body.insertString(body.getEnd(), "edit_cols2_noop ", False)
    before_cols2 = undo_titles(doc)
    assert before_cols2
    res_cols_noop = PageSetColumns().execute(tctx, style=name, column_count=2, spacing_mm=5)
    assert res_cols_noop["status"] == "ok", res_cols_noop
    assert undo_titles(doc) == before_cols2
    assert "warning" not in res_cols_noop, res_cols_noop

    # Repeating a 1-column layout (stored as 0 columns by Writer) also preserves undo and does not warn.
    res_col1 = PageSetColumns().execute(tctx, style=name, column_count=1, spacing_mm=0)
    assert res_col1["status"] == "ok", res_col1
    body.insertString(body.getEnd(), "edit_col1_noop ", False)
    before_col1 = undo_titles(doc)
    assert before_col1
    res_col1_noop = PageSetColumns().execute(tctx, style=name, column_count=1, spacing_mm=0)
    assert res_col1_noop["status"] == "ok", res_col1_noop
    assert undo_titles(doc) == before_col1
    assert "warning" not in res_col1_noop, res_col1_noop

    # 3. style_clone(family=PageStyles) with header text and prior edit -> clears undo and warns.
    styles = doc.getStyleFamilies().getByName("PageStyles")
    src = styles.getByName(name)
    src.setPropertyValue("HeaderIsOn", True)
    src.getPropertyValue("HeaderText").setString("HDR")
    body.insertString(body.getEnd(), "edit3 ", False)
    assert undo_titles(doc)
    res_clone = StyleClone().execute(tctx, style=name, new_style="UndoClone", family="PageStyles")
    assert res_clone["status"] == "ok", res_clone
    assert undo_titles(doc) == ()
    assert res_clone.get("warning") == expected_warning, res_clone

    # 4. A page-style clone that fails during text copy after clearing undo still warns.
    body.insertString(body.getEnd(), "edit4 ", False)
    assert undo_titles(doc)
    with unittest.mock.patch("plugin.writer.page.copy_flow_into_xtext", side_effect=RuntimeError("boom")):
        res_fail = StyleClone().execute(tctx, style=name, new_style="UndoCloneFail", family="PageStyles")
    assert res_fail["status"] == "error", res_fail
    assert undo_titles(doc) == ()
    assert res_fail.get("warning") == expected_warning, res_fail
    assert not styles.hasByName("UndoCloneFail")


def _build_around_table(doc, *, paragraph_behind):
    """Paragraph "Target", a 1x1 table and, when *paragraph_behind*, a paragraph "z".

    Without *paragraph_behind* the text ends with the table.
    """
    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "Target", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)
    table.getCellByName("A1").setString("cell")
    if paragraph_behind:
        text.insertString(text.getEnd(), "z", False)
    else:
        list(iter_elements(text.createEnumeration()))[-1].dispose()


def _table_page(doc):
    view = doc.getCurrentController().getViewCursor()
    view.gotoRange(doc.getTextTables().getByIndex(0).getCellByName("A1").getStart(), False)
    return view.getPage()


def _assert_only_table_starts_page_two(doc):
    paragraphs = [el for el in iter_elements(doc.getText().createEnumeration()) if el.supportsService("com.sun.star.text.Paragraph")]
    assert all(p.getPropertyValue("BreakType") == NONE for p in paragraphs)
    assert _table_page(doc) == 2


def _check_break_after_text_before_table(ctx, doc, *, paragraph_behind):
    from plugin.writer.page import PageInsertBreak

    _build_around_table(doc, paragraph_behind=paragraph_behind)
    um = doc.getUndoManager()
    um.clear()

    res = PageInsertBreak().execute(writer_services_tool_context(doc, ctx), after_text="Target", occurrence=0)
    assert res["status"] == "ok", res
    assert "table" in res["message"]
    _assert_only_table_starts_page_two(doc)

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    with tempfile.TemporaryDirectory() as tmpdir:
        url = uno.systemPathToFileUrl(os.path.join(tmpdir, "break.docx"))
        doc.storeToURL(url, (create_property_value("FilterName", "MS Word 2007 XML"),))
        reopened = desktop.loadComponentFromURL(url, "_blank", 0, (create_property_value("Hidden", True),))
        try:
            _assert_only_table_starts_page_two(reopened)
        finally:
            TestingFactory.close_doc(reopened)

    um.undo()
    assert doc.getTextTables().getByIndex(0).getPropertyValue("BreakType") == NONE
    assert _table_page(doc) == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_before_table_uno(ctx, doc):
    _check_break_after_text_before_table(ctx, doc, paragraph_behind=True)


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_before_last_table_uno(ctx, doc):
    _check_break_after_text_before_table(ctx, doc, paragraph_behind=False)


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_styles_the_following_table_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    copy_page_style(doc, _style_name(doc), "AnnexTable")
    _build_around_table(doc, paragraph_behind=True)

    res = PageInsertBreak().execute(
        writer_services_tool_context(doc, ctx),
        after_text="Target",
        page_style="AnnexTable",
        restart_page_number=3,
        occurrence=0,
    )
    assert res["status"] == "ok", res
    table = doc.getTextTables().getByIndex(0)
    assert table.getPropertyValue("PageDescName") == "AnnexTable"
    assert int(table.getPropertyValue("PageNumberOffset")) == 3
    behind = _para_with_text(doc, "z")
    assert behind is not None
    assert not behind.getPropertyValue("PageDescName")


def _strike_first_table(ctx, doc):
    """Delete the only table as a tracked change and return it."""
    from plugin.writer.specialized.tables import TableDelete

    table = doc.getTextTables().getByIndex(0)
    with recording_as(doc, ctx):
        res = TableDelete().execute(writer_services_tool_context(doc, ctx), name=table.getName())
    assert res["status"] == "ok", res
    return table


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_skips_a_struck_table_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    _build_around_table(doc, paragraph_behind=True)
    struck = _strike_first_table(ctx, doc)

    res = PageInsertBreak().execute(writer_services_tool_context(doc, ctx), after_text="Target", occurrence=0)
    assert res["status"] == "ok", res
    assert struck.getPropertyValue("BreakType") == NONE
    assert _para_with_text(doc, "z").getPropertyValue("BreakType") == PAGE_BEFORE


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_breaks_the_live_table_behind_a_struck_one_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    _build_around_table(doc, paragraph_behind=True)
    live = doc.createInstance("com.sun.star.text.TextTable")
    live.initialize(1, 1)
    text = doc.getText()
    text.insertTextContent(_para_with_text(doc, "z").getAnchor().getStart(), live, False)
    _strike_first_table(ctx, doc)

    res = PageInsertBreak().execute(writer_services_tool_context(doc, ctx), after_text="Target", occurrence=0)
    assert res["status"] == "ok", res
    accept_all_changes(doc, ctx)

    assert doc.getTextTables().getCount() == 1
    assert doc.getTextTables().getByIndex(0).getPropertyValue("BreakType") == PAGE_BEFORE
    assert _para_with_text(doc, "z").getPropertyValue("BreakType") == NONE


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_after_text_ignores_a_table_further_on_uno(ctx, doc):
    from plugin.writer.page import PageInsertBreak

    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "Target", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    text.insertString(cursor, "z", False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)
    text.insertString(text.getEnd(), "end", False)

    res = PageInsertBreak().execute(writer_services_tool_context(doc, ctx), after_text="Target", occurrence=0)
    assert res["status"] == "ok", res
    para = _para_with_text(doc, "z")
    assert para is not None
    assert para.getPropertyValue("BreakType") == PAGE_BEFORE
    assert doc.getTextTables().getByIndex(0).getPropertyValue("BreakType") == NONE


def _footer_plain(doc, style_name):
    style = doc.getStyleFamilies().getByName("PageStyles").getByName(style_name)
    if not style.getPropertyValue("FooterIsOn"):
        return ""
    text = style.getPropertyValue("FooterText")
    return "" if text is None else text.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_header_footer_tools_follow_page_styles_in_use_uno(ctx, doc):
    """Omitted header/footer style follows pages in use; a named unused style says nothing shows."""
    from plugin.app import get_tools

    styles = doc.getStyleFamilies().getByName("PageStyles")
    tctx = writer_services_tool_context(doc, ctx)
    tools = get_tools()

    def get_footer(**kwargs):
        return tools.execute(
            "page_get_header_footer_text", tctx, region="footer", include_images=False, **kwargs
        )

    def set_footer(content, **kwargs):
        return tools.execute(
            "page_set_header_footer_text", tctx, region="footer", content=content, **kwargs
        )

    text = doc.getText()
    text.setString("Body")
    wrote = set_footer("<p>StdFooter</p>")
    assert wrote["status"] == "ok", wrote
    assert wrote["style_name"] == "Standard", wrote
    got = get_footer()
    assert got["status"] == "ok", got
    assert got["style_name"] == "Standard", got
    assert "StdFooter" in got["content"]

    # First page uses another style, but Standard still lays out a later page.
    text.createTextCursor().setPropertyValue("PageDescName", "First Page")
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Later", False)
    text.createTextCursorByRange(text.getEnd()).setPropertyValue("PageDescName", "Standard")
    assert styles.getByName("Standard").isInUse()
    assert styles.getByName("First Page").isInUse()
    first_wrote = set_footer("<p>FirstFooter</p>", style="First Page")
    assert first_wrote["status"] == "ok", first_wrote
    got = get_footer()
    assert got["style_name"] == "Standard", got
    assert "StdFooter" in got["content"]
    assert "FirstFooter" not in got["content"]
    wrote = set_footer("<p>StdFooter2</p>")
    assert wrote["style_name"] == "Standard", wrote
    assert "StdFooter2" in _footer_plain(doc, "Standard")
    assert "FirstFooter" in _footer_plain(doc, "First Page")

    # The only paragraph starts on its own page style, so Standard lays out no page.
    text.setString("Only")
    text.createTextCursor().setPropertyValue("PageDescName", "First Page")
    assert not styles.getByName("Standard").isInUse()
    shown = set_footer("<p>ShownFooter</p>", style="First Page")
    assert shown["status"] == "ok", shown
    hidden = set_footer("<p>HiddenFooter</p>", style="Standard")
    assert hidden["status"] == "ok", hidden
    assert hidden["style_name"] == "Standard", hidden
    assert "note" in hidden, hidden
    assert "First Page" in hidden["note"]
    assert "nothing shows" in hidden["note"]
    named = get_footer(style="Standard")
    assert named["style_name"] == "Standard", named
    assert "HiddenFooter" in named["content"]
    assert "note" in named, named
    assert "First Page" in named["note"]
    got = get_footer()
    assert got["style_name"] == "First Page", got
    assert "ShownFooter" in got["content"]
    assert "HiddenFooter" not in got["content"]
    wrote = set_footer("<p>ChangedFooter</p>")
    assert wrote["status"] == "ok", wrote
    assert wrote["style_name"] == "First Page", wrote
    assert "ChangedFooter" in _footer_plain(doc, "First Page")
    assert "HiddenFooter" in _footer_plain(doc, "Standard")

    replaced = tools.execute(
        "page_replace_header_footer_text",
        tctx,
        region="footer",
        old_content="ChangedFooter",
        content="ReplacedFooter",
    )
    assert replaced["status"] == "ok", replaced
    assert replaced["style_name"] == "First Page", replaced
    assert "ReplacedFooter" in _footer_plain(doc, "First Page")
    missed = tools.execute(
        "page_replace_header_footer_text",
        tctx,
        region="footer",
        old_content="Nope",
        content="X",
        style="Standard",
    )
    assert missed["status"] == "error", missed
    assert "note" in missed, missed
    assert "nothing shows" in missed["note"]
    assert "First Page" in missed["note"]


@native_test
@with_native_doc("writer", reuse=False)
def test_omitted_header_footer_style_uses_leading_table_page_uno(ctx, doc):
    """A leading table's page style is the omitted-style target when Standard lays out no page."""
    from plugin.app import get_tools

    styles = doc.getStyleFamilies().getByName("PageStyles")
    text = doc.getText()
    text.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getStart(), table, False)
    table.getCellByName("A1").setString("Cover")
    table.setPropertyValue("PageDescName", "First Page")
    text.insertString(text.getEnd(), "Later", False)
    for element in iter_elements(text.createEnumeration()):
        if element.supportsService("com.sun.star.text.Paragraph") and element.getString() == "Later":
            element.setPropertyValue("PageDescName", "Landscape")
    assert not styles.getByName("Standard").isInUse()
    assert styles.getByName("First Page").isInUse()
    assert styles.getByName("Landscape").isInUse()

    tctx = writer_services_tool_context(doc, ctx)
    tools = get_tools()
    first = tools.execute(
        "page_set_header_footer_text", tctx, region="footer", content="<p>TableFooter</p>", style="First Page"
    )
    assert first["status"] == "ok", first
    later = tools.execute(
        "page_set_header_footer_text", tctx, region="footer", content="<p>LaterFooter</p>", style="Landscape"
    )
    assert later["status"] == "ok", later

    got = tools.execute("page_get_header_footer_text", tctx, region="footer", include_images=False)
    assert got["status"] == "ok", got
    assert got["style_name"] == "First Page", got
    assert "TableFooter" in got["content"]
    assert "LaterFooter" not in got["content"]

    wrote = tools.execute(
        "page_set_header_footer_text", tctx, region="footer", content="<p>ChangedTableFooter</p>"
    )
    assert wrote["status"] == "ok", wrote
    assert wrote["style_name"] == "First Page", wrote
    assert "ChangedTableFooter" in _footer_plain(doc, "First Page")
    assert "LaterFooter" in _footer_plain(doc, "Landscape")


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_before_toc_is_allowed(ctx, doc):
    """Starting a TOC on a new page works via after_text on the preceding paragraph and survives toc.update()."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Intro line", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    toc = insert_toc(doc, cur, title="Contents")
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    for heading, body in (
        ("Alpha chapter", "Alpha body"),
        ("Beta chapter", "Beta body"),
        ("Gamma chapter", "Gamma body"),
    ):
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, heading, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Text body")
        text.insertString(cur, body, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    toc.update()

    def _title_break():
        for elem in iter_elements(text.createEnumeration()):
            if elem.supportsService("com.sun.star.text.Paragraph") and elem.getString() == "Contents":
                return elem.getPropertyValue("BreakType")
        return None

    res = PageInsertBreak().execute(
        writer_services_tool_context(doc, ctx), after_text="Intro line", occurrence=0
    )
    assert res["status"] == "ok", res
    assert _title_break() == PAGE_BEFORE
    toc.update()
    assert _title_break() == PAGE_BEFORE


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_refuses_protected_section_uno(ctx, doc):
    """page_insert_break refuses PROTECTED_SECTION on before_text, after_text, and selection inside a protected section."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Before para", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Locked first", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Locked second", False)
    paras = [e for e in iter_elements(text.createEnumeration()) if e.supportsService("com.sun.star.text.Paragraph")]
    sec_cur = text.createTextCursorByRange(paras[1].getStart())
    sec_cur.gotoRange(paras[2].getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("LockedSec")
    sec.setPropertyValue("IsProtected", True)
    text.insertTextContent(sec_cur, sec, True)
    assert "Locked first" in sec.getAnchor().getString() and "Locked second" in sec.getAnchor().getString()

    tctx = writer_services_tool_context(doc, ctx)
    tool = PageInsertBreak()

    res_before = tool.execute(tctx, before_text="Locked first", occurrence=0)
    assert res_before["status"] == "error" and res_before["code"] == "PROTECTED_SECTION", res_before

    res_after = tool.execute(tctx, after_text="Before para", occurrence=0)
    assert res_after["status"] == "error" and res_after["code"] == "PROTECTED_SECTION", res_after

    sel_cur = text.createTextCursorByRange(sec.getAnchor().getStart())
    doc.getCurrentController().select(sel_cur)
    pinned_tctx = pinned_writer_tool_context(doc, ctx)
    res_sel = tool.execute(pinned_tctx)
    assert res_sel["status"] == "error" and res_sel["code"] == "PROTECTED_SECTION", res_sel

    for elem in iter_elements(text.createEnumeration()):
        if elem.supportsService("com.sun.star.text.Paragraph"):
            assert elem.getPropertyValue("BreakType") == NONE, elem.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_page_insert_break_refuses_toc_in_protected_section_uno(ctx, doc):
    """A TOC wrapped in a user-protected section is still refused with PROTECTED_SECTION."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Lead para", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Sec intro", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    toc = insert_toc(doc, cur, title="Contents")
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Sec tail", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    for heading, body in (("Alpha chapter", "Alpha body"), ("Beta chapter", "Beta body")):
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, heading, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Text body")
        text.insertString(cur, body, False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    toc.update()

    paras = [e for e in iter_elements(text.createEnumeration()) if e.supportsService("com.sun.star.text.Paragraph")]
    sec_intro = next(p for p in paras if p.getString() == "Sec intro")
    sec_tail = next(p for p in paras if p.getString() == "Sec tail")
    sec_cur = text.createTextCursorByRange(sec_intro.getStart())
    sec_cur.gotoRange(sec_tail.getEnd(), True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("UserLocked")
    text.insertTextContent(sec_cur, sec, True)
    sec.setPropertyValue("IsProtected", True)

    res = PageInsertBreak().execute(
        writer_services_tool_context(doc, ctx), after_text="Sec intro", occurrence=0
    )
    assert res["status"] == "error" and res["code"] == "PROTECTED_SECTION", res
    contents_para = next(
        e for e in iter_elements(text.createEnumeration())
        if e.supportsService("com.sun.star.text.Paragraph") and e.getString() == "Contents"
    )
    assert contents_para.getPropertyValue("BreakType") == NONE
