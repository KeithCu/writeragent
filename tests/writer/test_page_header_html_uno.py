# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live UNO: page_get / page_set header-footer HTML roundtrip.

Logos, fields, and tables set without force; get still lists scan extras.
"""

from __future__ import annotations

import base64
import os
import tempfile

import uno

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import PROPERTY_READONLY, cell_paragraphs, iter_elements, iter_portions, set_para_props
from plugin.framework import i18n
from plugin.framework.uno_context import enum_has_more, supports_service, uno_same
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    fill_five_paragraphs,
    logo_32_path,
    strike_middle_three_paragraphs,
    with_native_doc,
    writer_services_tool_context,
)
from plugin.writer.page import (
    PAGE_STYLE_UNDO_CLEARED_WARNING,
    PageGetHeaderFooterText,
    PageSetHeaderFooterText,
    PageSetStyleProperties,
    _scan_region_content,
)
from plugin.writer.range_copy import region_shapes, shape_name
from plugin.writer.watermark import PageGetWatermark, PageSetWatermark
from tests.writer.doc_builders import accept_all_changes, body_paragraphs, body_shape, body_texts, insert_form_field, list_redline_types, reject_all_changes
from com.sun.star.awt import Size
from com.sun.star.awt.FontSlant import ITALIC, NONE as SLANT_NONE
from com.sun.star.beans import PropertyValue
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.style.TabAlign import RIGHT as TAB_ALIGN_RIGHT
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.PageNumberType import CURRENT
from com.sun.star.text.ReferenceFieldSource import STYLE as REF_STYLE
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH
from com.sun.star.util import DateTime as UnoDateTime

# Known-good 1x1 PNG (not the truncated IDAT that libpng rejects).
_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _style_name(doc):
    styles = doc.getStyleFamilies().getByName("PageStyles")
    if styles.hasByName("Standard"):
        return "Standard"
    return styles.getElementNames()[0]


def _style(doc):
    name = _style_name(doc)
    return doc.getStyleFamilies().getByName("PageStyles").getByName(name), name


def _get(doc, ctx, region, **kwargs):
    return PageGetHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=_style_name(doc), region=region, **{"include_images": True, **kwargs},
    )


def _set(doc, ctx, region, content, **kwargs):
    return PageSetHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style=_style_name(doc), region=region, content=content, **kwargs,
    )


def _region_text(doc, region):
    from plugin.writer.page import REGION_PROPS

    style, _name = _style(doc)
    _is_on, text_prop = REGION_PROPS[region]
    return style.getPropertyValue(text_prop)


def _field_contents(doc, region):

    scan = _scan_region_content(doc, _region_text(doc, region))
    return [f.get("content", "") for f in scan.get("fields", [])]


@native_test
@with_native_doc("writer")
def test_plain_header_footer_html_roundtrip(ctx, doc):
    set_h = _set(doc, ctx, "header", "<p>Plain header line</p>", auto_height=True)
    set_f = _set(doc, ctx, "footer", "<p>Plain footer line</p>")
    assert set_h["status"] == "ok" and set_h.get("format") == "html"
    assert set_f["status"] == "ok"

    got_h = _get(doc, ctx, "header")
    got_f = _get(doc, ctx, "footer")
    assert got_h["status"] == "ok" and got_h.get("format") == "html"
    assert "Plain header line" in got_h["content"]
    assert "Plain footer line" in got_f["content"]

    again = _set(doc, ctx, "header", got_h["content"])
    assert again["status"] == "ok"
    got2 = _get(doc, ctx, "header")
    assert "Plain header line" in got2["content"]


@native_test
@with_native_doc("writer")
def test_page_number_field_survives_html_roundtrip(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Confidential | ")
    cur = footer.createTextCursor()
    cur.gotoEnd(False)
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    try:

        field.setPropertyValue("PageNumberType", CURRENT)
        field.setPropertyValue("NumberingType", 4)
    except Exception:
        pass
    footer.insertTextContent(cur, field, False)

    got = _get(doc, ctx, "footer")
    assert got["status"] == "ok"
    assert "Confidential" in got["content"]
    assert 'title="page-number"' in got["content"] or "WA-FIELD:page-number" in got["content"]
    assert got.get("fields"), "get must list the live field, not only HTML: %r" % got

    applied = _set(doc, ctx, "footer", got["content"])
    assert applied["status"] == "ok"
    got2 = _get(doc, ctx, "footer")
    assert "Confidential" in got2["content"]
    contents = _field_contents(doc, "footer")
    assert contents, "page-number field must survive apply of the exported HTML: %r / %r" % (
        contents, got2,
    )
    assert any("page" in c.lower() for c in contents), contents


@native_test
@with_native_doc("writer")
def test_apply_field_html_creates_live_field(ctx, doc):
    """apply→get: HTML that represents a field (body export shape) becomes a UNO field."""
    html = '<p>Page <span title="page-number"/> of report</p>'
    applied = _set(doc, ctx, "header", html)
    assert applied["status"] == "ok"
    got = _get(doc, ctx, "header")
    assert "Page" in got["content"]
    assert got.get("fields") or 'title="page-number"' in got["content"]
    contents = _field_contents(doc, "header")
    assert contents, "import of <span title=\"page-number\"/> must restore a field: %r" % got


@native_test
@with_native_doc("writer")
def test_apply_letterhead_field_html_creates_live_fields(ctx, doc):
    """apply→get: letterhead XHTML titles restore as live UNO fields."""
    html = (
        '<p><span title="chapter"/> | <span title="author-name"/> | '
        '<span title="file-name"/> | <span title="title"/> | '
        '<span title="subject"/></p>'
    )
    applied = _set(doc, ctx, "header", html)
    assert applied["status"] == "ok"
    contents = _field_contents(doc, "header")
    assert len(contents) >= 5, (
        "chapter/author-name/file-name/title/subject must restore: %r" % contents
    )


@native_test
@with_native_doc("writer")
def test_table_letterhead_html_roundtrip(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    header.insertTextContent(header.createTextCursor(), tbl, False)
    tbl.getCellByName("A1").setString("Logo cell")
    tbl.getCellByName("B1").setString("Address cell")

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok"
    assert "<table" in got["content"].lower()
    assert "Logo cell" in got["content"]
    assert "Address cell" in got["content"]

    applied = _set(doc, ctx, "header", got["content"])
    assert applied["status"] == "ok"
    got2 = _get(doc, ctx, "header")
    assert "<table" in got2["content"].lower()
    assert "Logo cell" in got2["content"]
    assert "Address cell" in got2["content"]


@native_test
@with_native_doc("writer")
def test_apply_table_html_then_get(ctx, doc):
    html = "<table><tr><td>Left head</td><td>Right head</td></tr></table>"
    applied = _set(doc, ctx, "footer", html)
    assert applied["status"] == "ok"
    got = _get(doc, ctx, "footer")
    assert "Left head" in got["content"]
    assert "Right head" in got["content"]


@native_test
@with_native_doc("writer")
def test_as_character_logo_html_roundtrip(ctx, doc):
    from plugin.writer.images.image_tools import insert_image_into_header_footer

    fd, path = tempfile.mkstemp(suffix=".png")
    try:
        os.write(fd, _PNG_BYTES)
        os.close(fd)
        style, _name = _style(doc)
        style.setPropertyValue("HeaderIsOn", True)
        insert_image_into_header_footer(
            doc, path, "header", width_mm=12, height_mm=12, style_name=_style_name(doc), ctx=ctx,
        )
        got = _get(doc, ctx, "header", include_images=True)
        assert got["status"] == "ok"
        assert "<img" in got["content"].lower(), "logo must be in the HTML, not dropped: %r" % got["content"][:400]
        assert got.get("images"), "scan must still list the logo: %r" % got

        applied = _set(doc, ctx, "header", got["content"], auto_height=True)
        assert applied["status"] == "ok"
        got2 = _get(doc, ctx, "header", include_images=True)
        assert "<img" in got2["content"].lower(), "logo must survive apply of its HTML: %r" % got2["content"][:400]
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


@native_test
@with_native_doc("writer")
def test_first_page_header_is_its_own_html(ctx, doc):
    style, _name = _style(doc)
    # FirstIsShared is ignored while the header is off (property reads None).
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FirstIsShared", False)
    set_shared = _set(doc, ctx, "header", "<p>Shared header copy</p>")
    set_first = _set(doc, ctx, "header_first", "<p>First-page letterhead</p>")
    assert set_shared["status"] == "ok"
    assert set_first["status"] == "ok"

    got_shared = _get(doc, ctx, "header")
    got_first = _get(doc, ctx, "header_first")
    assert "Shared header copy" in got_shared["content"]
    assert "First-page letterhead" in got_first["content"]
    assert "First-page letterhead" not in got_shared["content"]
    assert "Shared header copy" not in got_first["content"]

    applied = _set(doc, ctx, "header_first", got_first["content"])
    assert applied["status"] == "ok"
    got_first2 = _get(doc, ctx, "header_first")
    assert "First-page letterhead" in got_first2["content"]
    assert "Shared header copy" in _get(doc, ctx, "header")["content"]


@native_test
@with_native_doc("writer")
def test_first_page_footer_analogue(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    style.setPropertyValue("FirstIsShared", False)
    _set(doc, ctx, "footer", "<p>Shared footer copy</p>")
    _set(doc, ctx, "footer_first", "<p>First-page footer</p>")
    got_shared = _get(doc, ctx, "footer")
    got_first = _get(doc, ctx, "footer_first")
    assert "Shared footer copy" in got_shared["content"]
    assert "First-page footer" in got_first["content"]


@native_test
@with_native_doc("writer")
def test_search_still_reaches_header_after_html_set(ctx, doc):
    """findFirst still reaches header text after an HTML header write."""
    # findFirst only searches headers of in-use page styles. Windows pool
    # reuse can leave PageDescName='First Page' while we write Standard.
    # Pin the body to Standard before the set.
    try:
        body = doc.getText().createTextCursor()
        body.gotoStart(False)
        body.gotoEnd(True)
        body.setPropertyValue("PageDescName", "Standard")
    except Exception:
        pass
    token = "UniqueHeaderTokenXYZ4229"
    applied = _set(doc, ctx, "header", "<p>%s</p>" % token)
    assert applied["status"] == "ok"
    # Windows findFirst can miss a just-written header until idle
    # (GHA 35466498641). Test-only — not in page_set_header_footer_text.
    from plugin.framework.vcl_pumping import process_events_to_idle

    process_events_to_idle(ctx, force=True)
    sd = doc.createSearchDescriptor()
    sd.SearchString = token
    found = doc.findFirst(sd)
    assert found is not None, "findFirst must still see header text"
    header = _region_text(doc, "header")
    from plugin.framework.uno_context import uno_same

    assert uno_same(found.getText(), header) or token in header.getString()


@native_test
@with_native_doc("writer")
def test_apply_document_content_search_reaches_header_uno(ctx, doc):
    """Verify ApplyDocumentContent search reaches and updates header text in place while leaving body text untouched."""
    # findFirst only searches headers of in-use page styles. Pin the body to
    # Standard so the header style matches the active page style.
    try:
        body = doc.getText().createTextCursor()
        body.gotoStart(False)
        body.gotoEnd(True)
        body.setPropertyValue("PageDescName", "Standard")
    except Exception:
        pass
    token = "UniqueHeaderTokenXYZ4230"
    applied = _set(doc, ctx, "header", "<p>%s</p>" % token)
    assert applied["status"] == "ok"

    from plugin.framework.vcl_pumping import process_events_to_idle

    process_events_to_idle(ctx, force=True)

    initial_body = doc.getText().getString()

    from plugin.writer.apply_document_content import ApplyDocumentContent

    res = ApplyDocumentContent().execute(
        writer_services_tool_context(doc, ctx),
        target="search",
        old_content=token,
        content="<p>New</p>",
    )
    assert res.get("status") == "ok", res
    assert "New" in _region_text(doc, "header").getString()
    assert token not in _region_text(doc, "header").getString()
    assert doc.getText().getString() == initial_body


@native_test
@with_native_doc("writer")
def test_set_header_first_does_not_write_shared_header_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FirstIsShared", True)
    _set(doc, ctx, "header", "<p>Original shared header text</p>")

    res = _set(doc, ctx, "header_first", "<p>Different first page text</p>")
    assert res["status"] == "skipped"
    assert res.get("mirrored") is True

    got = _get(doc, ctx, "header")
    assert "Original shared header text" in got["content"]
    assert "Different first page text" not in got["content"]


@native_test
@with_native_doc("writer")
def test_set_header_first_while_header_off_skips_without_enabling_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", False)
    style.setPropertyValue("FooterIsOn", False)
    style.setPropertyValue("FirstIsShared", False)

    res = _set(doc, ctx, "header_first", "<p>Different first page text</p>")
    assert res["status"] == "skipped"
    assert res.get("mirrored") is True
    assert style.getPropertyValue("HeaderIsOn") is False


@native_test
@with_native_doc("writer")
def test_empty_header_write_on_disabled_region_is_noop_uno(ctx, doc):
    """content='' on a header that is already off leaves it off and keeps undo."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", False)
    text = doc.getText()
    text.insertString(text.getEnd(), "seed", False)
    before = undo_titles(doc)
    res = _set(doc, ctx, "header", "")
    assert res["status"] == "ok", res
    assert res["updated"] is False
    assert style.getPropertyValue("HeaderIsOn") is False
    assert undo_titles(doc) == before


@native_test
@with_native_doc("writer")
def test_replace_emoji_in_header_uno(ctx, doc):
    from plugin.writer.page import PageReplaceHeaderFooterText

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header_text = style.getPropertyValue("HeaderText")
    header_text.setString("A😀B")

    tool = PageReplaceHeaderFooterText()
    res = tool.execute(
        writer_services_tool_context(doc, ctx), style=_style_name(doc), region="header",
        old_content="😀", content="X", all_matches=False,
    )
    assert res["status"] == "ok", res
    assert header_text.getString() == "AXB"


def _setup_header_with_field_and_logo(doc, ctx):
    from plugin.writer.images.image_tools import insert_image_into_header_footer

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Page ")

    cur = header.createTextCursor()
    cur.gotoEnd(False)
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    try:
        field.setPropertyValue("PageNumberType", CURRENT)
        field.setPropertyValue("NumberingType", 4)
    except Exception:
        pass
    header.insertTextContent(cur, field, False)

    fd, path = tempfile.mkstemp(suffix=".png")
    try:
        os.write(fd, _PNG_BYTES)
        os.close(fd)
        insert_image_into_header_footer(
            doc, path, "header", width_mm=10, height_mm=10, style_name=_style_name(doc), ctx=ctx,
        )
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass
    return header


@native_test
@with_native_doc("writer")
def test_undo_rollback_restores_header_fields_and_logo(ctx, doc):
    from plugin.writer.html_import import insert_html_fragment_at_cursor

    header = _setup_header_with_field_and_logo(doc, ctx)
    scan_before = _scan_region_content(doc, header)
    assert scan_before["fields"] and scan_before["images"]

    mgr = doc.getUndoManager()
    title = "test_undo_probe"
    mgr.enterUndoContext(title)
    cur = header.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setString("")
    insert_html_fragment_at_cursor(cur, "<p>replaced</p>", wrap=False)
    mgr.leaveUndoContext()

    titles = mgr.getAllUndoActionTitles()
    assert titles and titles[0] == title
    mgr.undo()

    scan_after = _scan_region_content(doc, header)
    assert len(scan_after["fields"]) == len(scan_before["fields"])
    assert len(scan_after["images"]) == len(scan_before["images"])


@native_test
@with_native_doc("writer")
def test_page_set_header_undo_rollback_on_import_failure(ctx, doc):
    from unittest.mock import patch

    header = _setup_header_with_field_and_logo(doc, ctx)
    scan_before = _scan_region_content(doc, header)
    assert scan_before["fields"] and scan_before["images"]

    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=RuntimeError("injected import failure"),
    ):
        res = _set(doc, ctx, "header", "<p>failed import</p>")

    assert res["status"] == "error"
    scan_after = _scan_region_content(doc, header)
    assert len(scan_after["fields"]) == len(scan_before["fields"])
    assert len(scan_after["images"]) == len(scan_before["images"])


@native_test
@with_native_doc("writer")
def test_page_set_header_undo_rollback_on_field_restore_failure(ctx, doc):
    from unittest.mock import patch

    header = _setup_header_with_field_and_logo(doc, ctx)
    scan_before = _scan_region_content(doc, header)
    assert scan_before["fields"] and scan_before["images"]

    with patch(
        "plugin.writer.field_restore.restore_field_placeholders",
        side_effect=RuntimeError("injected field restore failure"),
    ):
        res = _set(doc, ctx, "header", '<p>Page <span title="page-number"/></p>')

    assert res["status"] == "error"
    scan_after = _scan_region_content(doc, header)
    assert len(scan_after["fields"]) == len(scan_before["fields"])
    assert len(scan_after["images"]) == len(scan_before["images"])


@native_test
@with_native_doc("writer")
def test_header_trailing_paragraph_cleanup_single_undo_step_uno(ctx, doc):
    """Trailing empty paragraph cleanup is inside the undo context so one undo restores OLD."""
    from plugin.writer.html_replace import replace_xtext_with_html

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("OLD")

    replace_xtext_with_html(header, "<p>New header</p><p></p>", model=doc)
    assert header.getString().strip() == "New header"

    doc.getUndoManager().undo()
    assert header.getString().strip() == "OLD"


def _first_paragraph(text_obj):
    return text_obj.createEnumeration().nextElement()


@native_test
@with_native_doc("writer")
def test_header_data_lo_style_and_para_round_trip_uno(ctx, doc):
    """data-lo-style / data-lo-para apply on a header write and come back from the read.

    Writer stores lengths in twips, so 1cm (1000 in 1/100 mm) can read back as 999 or 1001.
    """
    html = '<p data-lo-style="Header" data-lo-para="margin-left:1cm; text-align:center">Letterhead</p>'
    res = _set(doc, ctx, "header", html)
    assert res["status"] == "ok", res
    assert "warnings" not in res, res

    para = _first_paragraph(_region_text(doc, "header"))
    assert para.getPropertyValue("ParaStyleName") == "Header"
    assert abs(para.getPropertyValue("ParaLeftMargin") - 1000) <= 1
    assert para.getPropertyValue("ParaAdjust") == 3  # CENTER

    read = _get(doc, ctx, "header")["content"]
    assert 'data-lo-style="Header"' in read, read
    assert "text-align:center" in read and "margin-left:" in read, read
    # Values the paragraph inherits from its style are not reported as overrides.
    assert "margin-right" not in read and "margin-top" not in read, read

    res2 = _set(doc, ctx, "header", read)
    assert res2["status"] == "ok", res2
    assert "warnings" not in res2, (res2, read)
    para = _first_paragraph(_region_text(doc, "header"))
    assert para.getString() == "Letterhead"
    assert para.getPropertyValue("ParaStyleName") == "Header"
    assert abs(para.getPropertyValue("ParaLeftMargin") - 1000) <= 1


@native_test
@with_native_doc("writer")
def test_header_unapplied_data_lo_para_is_reported_uno(ctx, doc):
    """A property with no paragraph counterpart warns, and the weight beside it is applied."""
    res = _set(doc, ctx, "footer", '<p data-lo-para="font-weight:bold; text-shadow:none">Footer</p>')
    assert res["status"] == "ok", res
    assert res.get("warnings") == [
        {"code": "PARA_PROPERTY_UNSUPPORTED", "message": "data-lo-para property 'text-shadow' was not applied"}
    ], res
    footer = _region_text(doc, "footer")
    assert footer.getString().strip() == "Footer"
    run = next(iter_elements(_first_paragraph(footer).createEnumeration()))
    assert run.getPropertyValue("CharWeight") == 150.0


@native_test
@with_native_doc("writer")
def test_header_invalid_fixed_datetime_warns_uno(ctx, doc):
    bad_dt = "2024-03-24T10:00"
    res = _set(
        doc,
        ctx,
        "header",
        f'<p><span title="date" data-fixed="true" data-datetime="{bad_dt}">3/24/24</span></p>',
    )
    assert res["status"] == "ok", res
    warnings = [w for w in res.get("warnings", []) if w["code"] == "FIELD_DATETIME_INVALID"]
    assert warnings and bad_dt in warnings[0]["message"], res


@native_test
@with_native_doc("writer")
def test_header_custom_style_read_reports_margin_uno(ctx, doc):
    """A custom paragraph style copied into the scratch doc keeps its name and inherited margin."""
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    custom = doc.createInstance("com.sun.star.style.ParagraphStyle")
    para_styles.insertByName("CustomLetterhead", custom)
    custom.setPropertyValue("ParaLeftMargin", 2000)
    custom.setPropertyValue("ParaAdjust", 3)

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Letterhead Header")
    para = _first_paragraph(header)
    para.setPropertyValue("ParaStyleName", "CustomLetterhead")

    read = _get(doc, ctx, "header")["content"]
    assert 'data-lo-style="CustomLetterhead"' in read, read
    assert "Letterhead Header" in read, read
    assert "margin-left" not in read, read
    assert "text-align" not in read, read

    res = _set(doc, ctx, "header", read)
    assert res.get("status") == "ok", res
    warnings = res.get("warnings") or []
    assert not any("CustomLetterhead" in (w.get("message", "") if isinstance(w, dict) else str(w)) for w in warnings)

    para_after = _first_paragraph(_region_text(doc, "header"))
    assert para_after.getPropertyValue("ParaStyleName") == "CustomLetterhead"
    assert para_after.getPropertyState("ParaLeftMargin").value == "DEFAULT_VALUE"
    assert abs(para_after.getPropertyValue("ParaLeftMargin") - 2000) <= 1


@native_test
@with_native_doc("writer")
def test_header_read_does_not_repeat_run_formatting_uno(ctx, doc):
    """Header reads paint runs after plain insertion so formatting never leaks across runs."""
    from plugin.writer.html_export import xtext_to_content

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    cur = header.createTextCursor()

    # Paragraph 1: italic middle run
    header.insertString(cur, "Beta has ", False)
    cur.setPropertyValue("CharPosture", ITALIC)
    header.insertString(cur, "italic", False)
    cur.setPropertyValue("CharPosture", 0)
    header.insertString(cur, " run", False)

    # Paragraph 2: bold first run + plain second run (applied as a run, not paragraph-wide)
    header.insertControlCharacter(cur, 0, False)
    p2_start = cur.getStart()
    header.insertString(cur, "Bold plain", False)
    p2_bold = header.createTextCursorByRange(p2_start)
    p2_bold.goRight(4, True)
    p2_bold.setPropertyValue("CharWeight", 150.0)

    # Paragraph 3: hyperlink followed by plain text
    header.insertControlCharacter(cur, 0, False)
    p3_start = cur.getStart()
    header.insertString(cur, "Link after", False)
    p3_link = header.createTextCursorByRange(p3_start)
    p3_link.goRight(4, True)
    p3_link.setPropertyValue("HyperLinkURL", "https://example.com/")

    # Paragraph 4: bold page-number field
    header.insertControlCharacter(cur, 0, False)
    p4_start = cur.getStart()
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    header.insertTextContent(cur, field, False)
    p4_bold = header.createTextCursorByRange(p4_start)
    p4_bold.gotoEndOfParagraph(True)
    p4_bold.setPropertyValue("CharWeight", 150.0)

    # Paragraph 5: plain paragraph after a bold-ended paragraph
    header.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("CharWeight", 150.0)
    header.insertString(cur, "Ends bold", False)
    header.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("CharWeight", 100.0)
    header.insertString(cur, "Next plain", False)

    import re

    html = xtext_to_content(header, doc, ctx)
    lines = re.findall(r"<p\b.*?</p>", html, re.DOTALL)
    assert len(lines) == 6, html

    p1 = lines[0]
    p1_rest, n = re.subn(
        r'<(?:em|i)\b[^>]*>italic</(?:em|i)>|<span\b[^>]*font-style\s*:\s*italic[^>]*>italic</span>',
        "",
        p1,
        count=1,
    )
    assert n == 1, p1
    assert "<em" not in p1_rest and "<i" not in p1_rest and "font-style" not in p1_rest, p1

    p2 = lines[1]
    assert "data-lo-para" not in p2, p2
    assert "font-weight:bold" in p2 or "<strong>Bold</strong>" in p2 or "<b>Bold</b>" in p2, p2
    assert "plain" in p2 and "font-weight:bold" not in p2.split("Bold", 1)[1], p2

    p3 = lines[2]
    assert 'href="https://example.com/"' in p3 and "</a> after" in p3, p3

    p4 = lines[3]
    assert 'title="page-number"' in p4 and ("<strong>" in p4 or "<b>" in p4 or "font-weight:bold" in p4), p4

    p6 = lines[5]
    assert "<strong>" not in p6 and "<b>" not in p6 and "font-weight:bold" not in p6, p6


@native_test
@with_native_doc("writer")
def test_header_read_skips_tracked_deletions_uno(ctx, doc):
    from plugin.writer.html_export import xtext_to_content
    from plugin.writer.record_changes import record_changes

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "Keep GONE tail", False)
    cur.gotoStart(False)
    cur.goRight(len("Keep "), False)
    cur.goRight(len("GONE "), True)
    with record_changes(doc, True):
        cur.setString("")
    cur.gotoEnd(False)
    header.insertControlCharacter(cur, 0, False)
    title_field = doc.createInstance("com.sun.star.text.textfield.docinfo.Title")
    header.insertTextContent(cur, title_field, False)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getEnd(), tbl, False)
    cell = tbl.getCellByName("A1")
    c_cur = cell.createTextCursor()
    cell.insertString(c_cur, "CellKeep CELLGONE end", False)
    c_cur.gotoStart(False)
    c_cur.goRight(len("CellKeep "), False)
    c_cur.goRight(len("CELLGONE "), True)
    with record_changes(doc, True):
        c_cur.setString("")

    assert "Delete" in list_redline_types(doc)

    html = xtext_to_content(header, doc, ctx)
    assert "Keep tail" in html, html
    assert "GONE" not in html, html
    assert 'title="title"' in html, html
    assert "CellKeep end" in html, html
    assert "CELLGONE" not in html, html


@native_test
@with_native_doc("writer")
def test_header_read_graphic_position_uno(ctx, doc):
    from plugin.writer.html_export import xtext_to_content
    from plugin.writer.record_changes import record_changes

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "DEL ", False)
    cur.gotoStart(False)
    cur.goRight(len("DEL "), True)
    with record_changes(doc, True):
        cur.setString("")
    assert "Delete" in list_redline_types(doc)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("Cell")

    cur.gotoEnd(False)
    date_field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    date_field.setPropertyValue("IsDate", True)
    header.insertTextContent(cur, date_field, False)
    header.insertString(cur, " before ", False)

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(_PNG_BYTES)
        img_path = f.name
    try:
        import uno

        def _make_graphic(anchor_type, title):
            g = doc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            g.setPropertyValue("AnchorType", anchor_type)
            g.setPropertyValue("Width", 500)
            g.setPropertyValue("Height", 500)
            g.setPropertyValue("Title", title)
            return g

        header.insertTextContent(cur, _make_graphic(AS_CHARACTER, "inline_logo"), False)
        header.insertString(cur, " after", False)
        header.insertTextContent(cur, _make_graphic(AT_CHARACTER, "at_char_logo"), False)
        header.insertTextContent(cur, _make_graphic(AT_PARAGRAPH, "at_para_logo"), False)
    finally:
        os.unlink(img_path)

    html = xtext_to_content(header, doc, ctx)
    assert "DEL" not in html
    assert html.count("<img") == 3, html
    before_idx = html.index("before")
    after_idx = html.index("after")
    img_idx = html.index("<img", before_idx)
    assert before_idx < img_idx < after_idx, html


@native_test
@with_native_doc("writer")
def test_header_table_round_trip_adds_no_paragraph_uno(ctx, doc):
    import re
    from plugin.writer.html_export import xtext_to_content

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "before", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("cell")
    cur.gotoEnd(False)
    header.insertString(cur, "after", False)

    html = xtext_to_content(header, doc, ctx)
    paras = re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.DOTALL)
    texts = [re.sub(r"<[^>]+>", "", p).strip() for p in paras]
    assert "" not in texts, (texts, html)


def _header_structure(header):
    """``"T"`` per table and ``"P:<text>"`` per paragraph of *header*."""
    return ["T" if style == "TABLE" else "P:" + text for style, text in body_shape(header)]


def _insert_borderless_1x1_table(doc, header, anchor, text="c"):
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(anchor, tbl, False)
    no_line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    no_line.LineStyle = 0x7FFF
    no_line.LineWidth = 0
    cell = tbl.getCellByName("A1")
    for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
        cell.setPropertyValue(bprop, no_line)
    cell.setString(text)
    return tbl


@native_test
@with_native_doc("writer")
def test_header_table_shapes_cleared_and_trailing_para_style_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    # [T, b]
    header.setString("")
    _insert_borderless_1x1_table(doc, header, header.getStart())
    cur = header.createTextCursor()
    cur.gotoEnd(False)
    header.insertString(cur, "b", False)
    res = _set(doc, ctx, "header", "<p>z</p>")
    assert res.get("status") == "ok", res
    assert _header_structure(header) == ["P:z"]

    # [a, T] without tail paragraph
    header.setString("a")
    _insert_borderless_1x1_table(doc, header, header.getEnd())
    elems = list(iter_elements(header.createEnumeration()))
    elems[-1].dispose()
    assert _header_structure(header) == ["P:a", "T"]
    res = _set(doc, ctx, "header", "<p>z</p>")
    assert res.get("status") == "ok", res
    assert _header_structure(header) == ["P:z"]

    # [T] only
    header.setString("")
    _insert_borderless_1x1_table(doc, header, header.getStart())
    elems = list(iter_elements(header.createEnumeration()))
    elems[-1].dispose()
    assert _header_structure(header) == ["T"]
    res = _set(doc, ctx, "header", "<p>z</p>")
    assert res.get("status") == "ok", res
    assert _header_structure(header) == ["P:z"]

    # Writing a table keeps a trailing paragraph of style Header, and round-trips cleanly.
    header.createTextCursor().setPropertyValue("ParaStyleName", "Header")
    res = _set(doc, ctx, "header", "<table><tr><td>h</td></tr></table>")
    assert res.get("status") == "ok", res
    assert _header_structure(header) == ["T", "P:"]
    elems = list(iter_elements(header.createEnumeration()))
    assert elems[-1].getPropertyValue("ParaStyleName") == "Header", elems[-1].getPropertyValue("ParaStyleName")

    for _ in range(2):
        got = _get(doc, ctx, "header")
        assert got.get("status") == "ok", got
        res = _set(doc, ctx, "header", got["content"])
        assert res.get("status") == "ok", res
        assert _header_structure(header) == ["T", "P:"]


@native_test
@with_native_doc("writer")
def test_header_table_recorded_accept_uno(ctx, doc):

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    tbl.getCellByName("A1").setString("c")
    cur = header.createTextCursor()
    cur.gotoEnd(False)
    header.insertString(cur, "b", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = _set(doc, ctx, "header", "<p>z</p>")
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert _header_structure(header) == ["P:z", "P:"]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_table_cell_as_character_logo_round_trip_uno(ctx, doc):
    import uno

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    cell = tbl.getCellByName("A1")

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(_PNG_BYTES)
        img_path = f.name
    try:
        g = doc.createInstance("com.sun.star.text.TextGraphicObject")
        g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        g.setPropertyValue("AnchorType", AS_CHARACTER)
        g.setPropertyValue("Width", 500)
        g.setPropertyValue("Height", 500)
        cell.insertTextContent(cell.getStart(), g, False)
    finally:
        os.unlink(img_path)

    for _ in range(2):
        got = _get(doc, ctx, "header")
        assert got.get("status") == "ok", got
        assert "<img" in got["content"], got
        res = _set(doc, ctx, "header", got["content"])
        assert res.get("status") == "ok", res

    graphics = doc.getGraphicObjects()
    assert graphics.getCount() == 1
    anchor_text = graphics.getByIndex(0).getAnchor().getText()
    assert anchor_text.supportsService("com.sun.star.text.CellProperties")


def _write_temp_png_file():
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(_PNG_BYTES)
    return img_path


def _insert_header_logo(doc, target_text, img_path, anchor_type, *, name="LogoPic", title="ti", desc="de", offset=0, link_url=""):
    import uno

    g = doc.createInstance("com.sun.star.text.TextGraphicObject")
    g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
    g.setPropertyValue("AnchorType", anchor_type)
    g.setPropertyValue("Width", 500)
    g.setPropertyValue("Height", 500)
    if offset or anchor_type.value != "AS_CHARACTER":
        g.setPropertyValue("HoriOrient", 0)
        g.setPropertyValue("HoriOrientPosition", 500)
        g.setPropertyValue("VertOrient", 0)
        g.setPropertyValue("VertOrientPosition", offset)
    cur = target_text.createTextCursor()
    cur.gotoEnd(False)
    target_text.insertTextContent(cur, g, False)
    g.setName(name)
    g.setPropertyValue("Title", title)
    g.setPropertyValue("Description", desc)
    if link_url:
        g.setPropertyValue("HyperLinkURL", link_url)
    return g


# Twelve documents x two header get/set round trips, each opening a hidden scratch Writer
# for the XHTML export; ~8 s on Linux CI, 15-33 s on Windows runners.
@native_test(nightly=True)
def test_header_logo_roundtrip_matrix_uno(ctx):
    img_path = _write_temp_png_file()
    try:
        for in_cell in (False, True):
            for anchor_type in (AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH):
                for include_images in (True, False):
                    doc = TestingFactory.create_native_doc(ctx, "writer")
                    try:
                        style, _ = _style(doc)
                        style.setPropertyValue("HeaderIsOn", True)
                        header = style.getPropertyValue("HeaderText")
                        if in_cell:
                            tbl = doc.createInstance("com.sun.star.text.TextTable")
                            tbl.initialize(1, 1)
                            header.insertTextContent(header.getStart(), tbl, False)
                            target = tbl.getCellByName("A1")
                        else:
                            target = header
                        target.setString("abc")
                        orig = _insert_header_logo(
                            doc,
                            target,
                            img_path,
                            anchor_type,
                            name="BrandLogo",
                            title="ti",
                            desc="de",
                            offset=300 if anchor_type == AT_PARAGRAPH else 0,
                        )
                        orig_pos = (orig.getPropertyValue("HoriOrientPosition"), orig.getPropertyValue("VertOrientPosition"))

                        for _ in range(2):
                            got = _get(doc, ctx, "header", include_images=include_images)
                            assert got.get("status") == "ok", got
                            res = _set(doc, ctx, "header", got["content"])
                            assert res.get("status") == "ok", res

                        assert doc.getTextFrames().getCount() == 0
                        graphics = doc.getGraphicObjects()
                        assert graphics.getCount() == 1
                        pic = graphics.getByIndex(0)
                        assert pic.getName() == "BrandLogo"
                        assert pic.getPropertyValue("AnchorType") == anchor_type
                        if anchor_type in (AT_PARAGRAPH, AT_CHARACTER):
                            assert (pic.getPropertyValue("HoriOrientPosition"), pic.getPropertyValue("VertOrientPosition")) == orig_pos
                        assert pic.getPropertyValue("Title") == "ti"
                        assert pic.getPropertyValue("Description") == "de"
                        if in_cell:
                            assert pic.getAnchor().getText().supportsService("com.sun.star.text.CellProperties")
                            assert doc.getTextTables().getByIndex(0).getCellByName("A1").getString().strip() == "abc"
                        else:
                            assert header.getString().strip() == "abc"

                        doc.getUndoManager().undo()
                        assert doc.getGraphicObjects().getCount() == 1
                    finally:
                        TestingFactory.close_doc(doc)
    finally:
        os.unlink(img_path)


@native_test(nightly=True)
@with_native_doc("writer")
def test_header_logo_recording_hyperlink_refusals_and_nested_scan_uno(ctx, doc):
    from unittest.mock import patch
    from plugin.writer import html_import

    img_path = _write_temp_png_file()
    try:
        style, _ = _style(doc)
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        header.setString("abc")
        orig = _insert_header_logo(
            doc, header, img_path, AT_PARAGRAPH, name="LinkLogo", link_url="https://example.com/logo"
        )
        orig_size = orig.getSize()

        # Hyperlink and size survive round-trip.
        got = _get(doc, ctx, "header", include_images=True)
        assert _set(doc, ctx, "header", got["content"]).get("status") == "ok"
        pic = doc.getGraphicObjects().getByIndex(0)
        assert pic.getPropertyValue("HyperLinkURL") == "https://example.com/logo"
        assert (pic.getSize().Width, pic.getSize().Height) == (orig_size.Width, orig_size.Height)

        # Unknown src="" wrapper is refused and leaves header unchanged.
        err_img = _set(doc, ctx, "header", '<p>changed</p><div id="NoSuchPic"><img src=""/></div>')
        assert err_img.get("status") == "error"
        assert header.getString().strip() == "abc"

        # Failed table import inside header rolls back and leaves header unchanged.
        with patch.object(html_import, "insert_html_fragment_at_cursor"):
            err_tbl = _set(doc, ctx, "header", "<p>x</p><table><tr><td>c</td></tr></table>")
        assert err_tbl.get("status") == "error"
        assert err_tbl.get("code") == "TABLE_INSERT_FAILED", err_tbl
        assert "Table insert produced no table in document." in err_tbl.get("message", ""), err_tbl
        assert header.getString().strip() == "abc"

        # Recording: Accept and Reject each leave one logo for AT_PARAGRAPH, AS_CHARACTER,
        # AT_CHARACTER, and a cell original (fresh doc per case).

        for rec_in_cell, rec_anchor in (
            (False, AT_PARAGRAPH),
            (False, AS_CHARACTER),
            (False, AT_CHARACTER),
            (True, AT_PARAGRAPH),
        ):
            rdoc = TestingFactory.create_native_doc(ctx, "writer")
            try:
                rstyle, _ = _style(rdoc)
                rstyle.setPropertyValue("HeaderIsOn", True)
                rheader = rstyle.getPropertyValue("HeaderText")
                if rec_in_cell:
                    tbl = rdoc.createInstance("com.sun.star.text.TextTable")
                    tbl.initialize(1, 1)
                    rheader.insertTextContent(rheader.getStart(), tbl, False)
                    rec_target = tbl.getCellByName("A1")
                else:
                    rec_target = rheader
                if rec_anchor == AT_CHARACTER:
                    # Anchor mid-paragraph so Accept deletes it and _insert_copy runs.
                    rec_target.setString("a")
                    _insert_header_logo(
                        rdoc, rec_target, img_path, rec_anchor, name=f"Rec_{rec_in_cell}_{rec_anchor.value}"
                    )
                    rcur = rec_target.createTextCursor()
                    rcur.gotoEnd(False)
                    rec_target.insertString(rcur, "bc", False)
                else:
                    rec_target.setString("abc")
                    _insert_header_logo(
                        rdoc, rec_target, img_path, rec_anchor, name=f"Rec_{rec_in_cell}_{rec_anchor.value}"
                    )
                rdoc.setPropertyValue("RecordChanges", True)
                got_rec = _get(rdoc, ctx, "header", include_images=True)
                assert _set(rdoc, ctx, "header", got_rec["content"].replace("abc", "def")).get("status") == "ok"
                accept_all_changes(rdoc, ctx)
                assert rdoc.getGraphicObjects().getCount() == 1, (
                    rec_in_cell,
                    rec_anchor,
                    rdoc.getGraphicObjects().getCount(),
                )

                got_rej = _get(rdoc, ctx, "header", include_images=True)
                assert _set(rdoc, ctx, "header", got_rej["content"].replace("def", "ghi")).get("status") == "ok"
                reject_all_changes(rdoc, ctx)
                assert rdoc.getGraphicObjects().getCount() == 1, (
                    rec_in_cell,
                    rec_anchor,
                    rdoc.getGraphicObjects().getCount(),
                )
            finally:
                TestingFactory.close_doc(rdoc)

        # Recorded AT_CHARACTER at the end of the last paragraph: 1-para header keeps the
        # surviving original; 2-para header deletes it on Accept and keeps the restored copy.
        for two_paras in (False, True):
            rdoc = TestingFactory.create_native_doc(ctx, "writer")
            try:
                rstyle, _ = _style(rdoc)
                rstyle.setPropertyValue("HeaderIsOn", True)
                rheader = rstyle.getPropertyValue("HeaderText")
                rcur = rheader.createTextCursor()
                rcur.gotoStart(False)
                rheader.insertString(rcur, "first", False)
                if two_paras:
                    rcur.gotoEnd(False)
                    rheader.insertControlCharacter(rcur, 0, False)
                    rcur.gotoEnd(False)
                    rheader.insertString(rcur, "second", False)
                _insert_header_logo(
                    rdoc, rheader, img_path, AT_CHARACTER, name=f"EndChar_{two_paras}"
                )
                rdoc.setPropertyValue("RecordChanges", True)
                got = _get(rdoc, ctx, "header", include_images=True)
                assert _set(rdoc, ctx, "header", got["content"].replace("first", "FIRST")).get("status") == "ok"
                accept_all_changes(rdoc, ctx)
                assert rdoc.getGraphicObjects().getCount() == 1, two_paras
            finally:
                TestingFactory.close_doc(rdoc)

        # Edge: wrapper copied from another region (body) creates a new logo in header and leaves body untouched.
        header.setString("")
        body = doc.getText()
        body.setString("body")
        _insert_header_logo(doc, body, img_path, AT_PARAGRAPH, name="BodyLogo")
        from plugin.writer.html_export import document_to_content

        body_html = document_to_content(doc, ctx, scope="full", include_images=False)
        assert _set(doc, ctx, "header", body_html).get("status") == "ok"
        assert doc.getGraphicObjects().getCount() == 2

        # Edge: unknown wrapper id WITH data imports inline and takes that name.
        import base64

        b64 = base64.b64encode(_PNG_BYTES).decode("ascii")
        assert _set(doc, ctx, "header", f'<p><span id="FreshLogo"><img src="data:image/png;base64,{b64}"/></span></p>').get("status") == "ok"
        assert doc.getGraphicObjects().hasByName("FreshLogo")

        # Nested-cell logo appears in _scan_region_content / images list.
        header.setString("")
        outer = doc.createInstance("com.sun.star.text.TextTable")
        outer.initialize(1, 1)
        header.insertTextContent(header.getStart(), outer, False)
        outer_cell = outer.getCellByName("A1")
        _insert_header_logo(doc, outer_cell, img_path, AT_PARAGRAPH, name="OuterCellLogo")
        inner = doc.createInstance("com.sun.star.text.TextTable")
        inner.initialize(1, 1)
        outer_cell.insertTextContent(outer_cell.getStart(), inner, False)
        _insert_header_logo(doc, inner.getCellByName("A1"), img_path, AT_PARAGRAPH, name="InnerCellLogo")
        scan = _scan_region_content(doc, header)
        assert {"OuterCellLogo", "InnerCellLogo"}.issubset(scan["images"]), scan["images"]
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_header_html_hides_multi_para_deletion_and_keeps_live_page_number_attrs_uno(ctx, doc):
    from plugin.writer.html_export import xtext_to_content

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    paras = fill_five_paragraphs(header)

    # Insert both fields with RecordChanges off before striking so the middle field stays tracked-deleted.
    struck_field = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    struck_field.setPropertyValue("NumberingType", 4)  # ARABIC (offapi/com/sun/star/style/NumberingType.idl)
    live_field = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    live_field.setPropertyValue("NumberingType", 2)  # ROMAN_UPPER

    mid_cur = header.createTextCursorByRange(paras[2].getStart())
    header.insertTextContent(mid_cur, struck_field, False)
    end_cur = header.createTextCursorByRange(paras[4].getEnd())
    header.insertTextContent(end_cur, live_field, False)

    strike_middle_three_paragraphs(doc, header, paras)

    field_enum = doc.getTextFields().createEnumeration()
    page_fields = []
    while enum_has_more(field_enum):
        f = field_enum.nextElement()
        if f.supportsService("com.sun.star.text.textfield.PageNumber"):
            page_fields.append(f)
    assert len(page_fields) == 2, page_fields

    html = xtext_to_content(header, doc, ctx)
    assert "gone" not in html, html
    assert html.count('data-numbering-type="ROMAN_UPPER"') == 1, html


@native_test
@with_native_doc("writer")
def test_header_table_delete_recorded_round_trip_stays_deleted_uno(ctx, doc):
    from plugin.writer.specialized.tables import TableDelete

    style, style_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "top", False)
    header.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    header.insertTextContent(cur, tbl, False)
    for cell_name in ("A1", "B1", "A2", "B2"):
        tbl.getCellByName(cell_name).setString(cell_name)
    a1 = tbl.getCellByName("A1")
    a1_cur = a1.createTextCursor()
    a1_cur.gotoEnd(False)
    a1.insertTextContent(a1_cur, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    cur.gotoEnd(False)
    header.insertString(cur, "tail", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_res = TableDelete().execute(writer_services_tool_context(doc, ctx), name=tbl.getName())
        assert del_res["status"] == "ok", del_res
        assert del_res.get("pending_review") is True, del_res
        assert "T" in _header_structure(header), _header_structure(header)

        got = _get(doc, ctx, "header")
        assert got["status"] == "ok"
        assert "<table" not in got["content"], got["content"]
        assert got.get("fields", []) == [], got
        assert got["paragraph_count"] == 2, got
        assert _scan_region_content(doc, header)["has_struck"] is True
        off_res = PageSetStyleProperties().execute(
            writer_services_tool_context(doc, ctx), style=style_name, header_is_on=False,
        )
        assert off_res["status"] == "error"

        assert _set(doc, ctx, "header", got["content"]).get("status") == "ok"
        accept_all_changes(doc, ctx)
        assert "T" not in _header_structure(header), _header_structure(header)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_cell_text_struck_keeps_table_uno(ctx, doc):

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "top", False)
    header.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(cur, tbl, False)
    a1 = tbl.getCellByName("A1")
    a1.setString("cell text")
    cur.gotoEnd(False)
    header.insertString(cur, "tail A", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        c = a1.createTextCursor()
        c.gotoStart(False)
        c.gotoEnd(True)
        c.setString("")
        got = _get(doc, ctx, "header")
        assert got["status"] == "ok"
        assert "<table" in got["content"], got["content"]
        accept_all_changes(doc, ctx)
        assert "T" in _header_structure(header), _header_structure(header)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_table_cell_deleted_break_stays_deleted_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    a1 = tbl.getCellByName("A1")
    cur = a1.createTextCursor()
    a1.insertString(cur, "First", False)
    a1.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    a1.insertString(cur, "Second", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = a1.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.gotoEndOfParagraph(False)
        del_cur.gotoNextParagraph(True)
        del_cur.setString("")

        got = _get(doc, ctx, "header")
        assert got["status"] == "ok", got
        assert "FirstSecond" in got["content"], got["content"]

        res = _set(doc, ctx, "header", got["content"])
        assert res["status"] == "ok", res
        accept_all_changes(doc, ctx)
        live_tbl = next(el for el in iter_elements(header.createEnumeration()) if supports_service(el, "com.sun.star.text.TextTable"))
        paras = [el.getString() for el in iter_elements(live_tbl.getCellByName("A1").createEnumeration())]
        assert paras == ["FirstSecond"], paras
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_table_second_recorded_write_not_duplicated_uno(ctx, doc):

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    cur = header.createTextCursor()
    header.insertString(cur, "top ", False)
    cur.gotoEnd(False)
    header.insertTextContent(cur, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    header.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    header.insertTextContent(cur, tbl, False)
    a1 = tbl.getCellByName("A1")
    a1.insertTextContent(a1.createTextCursor(), doc.createInstance("com.sun.star.text.textfield.PageCount"), False)
    cur.gotoEnd(False)
    header.insertString(cur, "tail", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        for _idx in range(2):
            got = _get(doc, ctx, "header")
            assert got["status"] == "ok"
            assert got["content"].count("<table") == 1, got["content"]
            assert len(got.get("fields", [])) == 2, got
            assert _set(doc, ctx, "header", got["content"]).get("status") == "ok"
        got_before_accept = _get(doc, ctx, "header")
        accept_all_changes(doc, ctx)
        structure = _header_structure(header)
        assert structure.count("T") == 1, structure
        assert got_before_accept["paragraph_count"] == len(structure), (got_before_accept, structure)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_scan_lists_body_cell_and_nested_cell_fields_in_order_uno(ctx, doc):
    """Fields in a header paragraph, a table cell and a nested table cell are listed in reading order."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    cur = header.createTextCursor()
    title = doc.createInstance("com.sun.star.text.textfield.docinfo.Title")
    header.insertTextContent(cur, title, False)
    header.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    subject = doc.createInstance("com.sun.star.text.textfield.docinfo.Subject")
    header.insertTextContent(cur, subject, False)

    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 2)
    second_para = header.createTextCursor()
    second_para.gotoStart(False)
    second_para.gotoNextParagraph(False)
    header.insertTextContent(second_para, outer, False)
    a1 = outer.getCellByName("A1")
    page_number = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    page_number.setPropertyValue("SubType", CURRENT)
    a1.insertTextContent(a1.createTextCursor(), page_number, False)
    b1 = outer.getCellByName("B1")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    b1.insertTextContent(b1.createTextCursor(), inner, False)
    inner_a1 = inner.getCellByName("A1")
    word_count = doc.createInstance("com.sun.star.text.textfield.WordCount")
    inner_a1.insertTextContent(inner_a1.createTextCursor(), word_count, False)

    structure = ["T" if el.supportsService("com.sun.star.text.TextTable") else "P" for el in iter_elements(header.createEnumeration())]
    assert structure == ["P", "T", "P"], structure
    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got
    # content is getPresentation(True), the field's own name in the UI language, so the expected
    # order is built from the inserted fields themselves.
    expected = [f.getPresentation(True) for f in (title, page_number, word_count, subject)]
    assert len(set(expected)) == 4, expected
    assert [f["content"] for f in got.get("fields", [])] == expected, got
    assert got["paragraph_count"] == 3, got


@native_test
@with_native_doc("writer", reuse=False)
def test_set_header_with_logo_imports_html_and_keeps_undo_uno(ctx, doc):
    """A header that already holds a logo takes new HTML without a page-style write."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Frame")
    _insert_at_para_logo(ctx, doc, header, at_end=False, name="HeldLogo")
    body = doc.getText()
    body.insertString(body.getEnd(), "body edit", False)
    before = undo_titles(doc)
    assert before

    b64 = base64.b64encode(_PNG_BYTES).decode("ascii")
    res = _set(doc, ctx, "header", f'<p>ESCRITORIO ZOLET <img src="data:image/png;base64,{b64}" alt="TIMBRE"/></p>')
    assert res["status"] == "ok", res
    # The header was already on, so no page-style write ran: no undo warning, and the earlier
    # edits are still on the undo stack under the header rewrite.
    assert "warning" not in res, res
    assert style.getPropertyValue("HeaderIsOn") is True
    after = undo_titles(doc)
    assert len(after) > len(before) and after[-len(before):] == before, (before, after)
    assert "ESCRITORIO ZOLET" in header.getString()
    assert "Frame" not in header.getString()
    assert _scan_region_content(doc, header)["images"], "the imported image is not in the header"


@native_test
@with_native_doc("writer", reuse=False)
def test_set_footer_turns_on_a_region_that_is_off_uno(ctx, doc):
    """A plain-text write to a footer that is off turns the footer on and puts the text in it."""
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", False)

    res = _set(doc, ctx, "footer", "Rua Exemplo, 123")
    assert res["status"] == "ok", res
    assert style.getPropertyValue("FooterIsOn") is True
    assert style.getPropertyValue("FooterText").getString() == "Rua Exemplo, 123"
    # Turning the footer on is a page-style write, which empties the undo stack, so the agent is told.
    assert res.get("warning") == i18n._(PAGE_STYLE_UNDO_CLEARED_WARNING), res


@native_test
@with_native_doc("writer")
def test_header_html_decodes_html5_entities_uno(ctx, doc):
    res = _set(doc, ctx, "header", "<p>&check; &lt;b&gt;</p>")
    assert res.get("status") == "ok", res
    assert _region_text(doc, "header").getString() == "✓ <b>"


def _insert_at_para_logo(ctx, doc, header, at_end: bool, name: str = "LogoPic") -> None:
    fd, img_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    with open(img_path, "wb") as f:
        f.write(_PNG_BYTES)
    try:
        provider = ctx.getServiceManager().createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        pv = PropertyValue()
        pv.Name = "URL"
        pv.Value = uno.systemPathToFileUrl(img_path)
        gfx = doc.createInstance("com.sun.star.text.TextGraphicObject")
        gfx.setPropertyValue("Graphic", provider.queryGraphic((pv,)))
        gfx.setPropertyValue("AnchorType", AT_PARAGRAPH)
        gfx.setPropertyValue("Width", 300)
        gfx.setPropertyValue("Height", 300)
        header.insertTextContent(header.getEnd() if at_end else header.getStart(), gfx, False)
        gfx.setName(name)
    finally:
        if os.path.exists(img_path):
            os.unlink(img_path)


@native_test(nightly=True)
@with_native_doc("writer")
def test_header_recorded_round_trips_keep_one_logo_uno(ctx, doc):

    for case_idx, (lines, at_end) in enumerate([(["one", "two"], False), (["one", "two"], True), (["one"], False)]):
        style, _name = _style(doc)
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        doc.setPropertyValue("RecordChanges", False)
        header.setString("")
        cur = header.createTextCursor()
        for l_idx, line in enumerate(lines):
            if l_idx:
                header.insertControlCharacter(cur, 0, False)
            header.insertString(cur, line, False)
        _insert_at_para_logo(ctx, doc, header, at_end=at_end, name=f"Logo_{case_idx}")

        doc.setPropertyValue("RecordChanges", True)
        try:
            counts = []
            for _round in range(3):
                got = _get(doc, ctx, "header")
                assert got["status"] == "ok", got
                assert got["content"].count("<img") == 1, (case_idx, got["content"])
                assert len(got.get("images", [])) == 1, (case_idx, got)
                assert _set(doc, ctx, "header", got["content"]).get("status") == "ok"
                counts.append(len(_header_structure(header)))
            assert counts[1] == counts[0] and counts[2] == counts[0], (case_idx, counts)
            accept_all_changes(doc, ctx)
            assert doc.getGraphicObjects().getCount() == 1, (case_idx, doc.getGraphicObjects().getElementNames())
            struct = _header_structure(header)
            assert struct == [f"P:{line}" for line in lines] + ["P:"], (case_idx, struct)
        finally:
            doc.setPropertyValue("RecordChanges", False)
            accept_all_changes(doc, ctx)
            header.setString("")
            for gname in list(doc.getGraphicObjects().getElementNames()):
                doc.getGraphicObjects().getByName(gname).dispose()


@native_test
@with_native_doc("writer")
def test_header_recorded_table_rewrites_do_not_grow_uno(ctx, doc):

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("a\nb")
    cur = header.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(1, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(cur, tbl, False)
    orig_structure = _header_structure(header)

    doc.setPropertyValue("RecordChanges", True)
    try:
        counts = []
        for _round in range(3):
            res = _set(doc, ctx, "header", "<p>n</p><table><tr><td>c</td></tr></table><p>z</p>")
            assert res["status"] == "ok", res
            counts.append(len(_header_structure(header)))
        assert len(set(counts)) == 1, counts
        reject_all_changes(doc, ctx)
        assert _header_structure(header) == orig_structure
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_struck_logo_blocks_disable_uno(ctx, doc):

    style, s_name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    # A space, not a letter: getString() still returns struck text, so only the struck logo
    # can make the region count as holding content.
    header.setString(" ")
    _insert_at_para_logo(ctx, doc, header, at_end=False, name="StruckOnlyLogo")

    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = header.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        got = _get(doc, ctx, "header")
        assert got["status"] == "ok", got
        assert not got.get("images"), got
        # The scan leaves the struck logo out of images, yet the struck logo still keeps the header on.
        assert _scan_region_content(doc, header)["images"] == []
        res = PageSetStyleProperties().execute(writer_services_tool_context(doc, ctx), style=s_name, header_is_on=False)
        assert res["status"] == "error", res
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_recorded_trailing_table_without_tail_clears_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("a")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("c")
    elems = list(iter_elements(header.createEnumeration()))
    elems[-1].dispose()
    assert _header_structure(header) == ["P:a", "T"]

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = _set(doc, ctx, "header", "<p>z</p>")
        assert res["status"] == "ok", res
        accept_all_changes(doc, ctx)
        struct = _header_structure(header)
        assert struct == ["P:z", "P:"], struct
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_header_table_omits_nested_struck_table_uno(ctx, doc):
    from plugin.writer.specialized.tables import TableDelete

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 1)
    header.insertTextContent(header.getEnd(), outer, False)
    outer.setName("HdrOuter")
    host_cell = outer.getCellByName("A1")
    host_cur = host_cell.createTextCursor()
    host_cell.insertString(host_cur, "HdrHost", False)
    host_cell.insertControlCharacter(host_cur, 0, False)
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host_cell.insertTextContent(host_cur, inner, False)
    inner.setName("HdrInner")
    inner.getCellByName("A1").setString("HdrInnerGone")

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TableDelete().execute(writer_services_tool_context(doc, ctx), name="HdrInner")
        assert res["status"] == "ok", res
        got = _get(doc, ctx, "header")
        assert got["status"] == "ok", got
        html = got["content"]
        assert "HdrHost" in html, html
        assert "HdrInnerGone" not in html, html
        assert html.count("<table") == 1, html
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
def test_header_recorded_leading_table_rewrites_do_not_grow_uno(ctx):

    def _seed(rdoc, case):
        style, _ = _style(rdoc)
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        if case in ("tb", "t_empty"):
            tbl = rdoc.createInstance("com.sun.star.text.TextTable")
            tbl.initialize(1, 1)
            header.insertTextContent(header.getStart(), tbl, False)
            if case == "tb":
                cur = header.createTextCursor()
                cur.gotoEnd(False)
                header.insertString(cur, "b", False)
        elif case == "one_two":
            cur = header.createTextCursor()
            header.insertString(cur, "one", False)
            header.insertControlCharacter(cur, 0, False)
            header.insertString(cur, "two", False)
        return header

    table_p = "<table><tr><td><p>x</p></td></tr></table><p>z</p>"
    table_only = "<table><tr><td><p>x</p></td></tr></table>"

    for case in ("tb", "t_empty", "one_two", "empty"):
        for html in (table_p, table_only):
            rdoc = TestingFactory.create_native_doc(ctx, "writer")
            try:
                header = _seed(rdoc, case)
                orig = _header_structure(header)
                rdoc.setPropertyValue("RecordChanges", True)
                lengths = []
                for _i in range(3):
                    res = _set(rdoc, ctx, "header", html)
                    assert res["status"] == "ok", res
                    lengths.append(len(_header_structure(header)))
                assert len(set(lengths)) == 1, (case, html, lengths)

                # Reject All: [one, two] exact; original leading table has one leading blank; empty checks constant length only.
                reject_all_changes(rdoc, ctx)
                rejected = _header_structure(header)
                if case == "one_two":
                    assert rejected == ["P:one", "P:two"], (case, html, rejected)
                elif case in ("tb", "t_empty"):
                    assert rejected == ["P:", *orig], (case, html, rejected)
            finally:
                TestingFactory.close_doc(rdoc)

        # Accept All & Undo/Redo stability on one recorded write.
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            header = _seed(rdoc, case)
            orig = _header_structure(header)
            rdoc.setPropertyValue("RecordChanges", True)
            res = _set(rdoc, ctx, "header", table_p)
            assert res["status"] == "ok", res
            undo_mgr = rdoc.getUndoManager()
            undo_mgr.undo()
            assert _header_structure(header) == orig, case
            undo_mgr.redo()
            undo_mgr.undo()
            assert _header_structure(header) == orig, case
            undo_mgr.redo()
            accept_all_changes(rdoc, ctx)
            accepted = _header_structure(header)
            assert accepted == ["T", "P:z", "P:"], (case, accepted)
        finally:
            TestingFactory.close_doc(rdoc)


@native_test
def test_header_recorded_heading_does_not_leak_uno(ctx):
    for recording in (True, False):
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            style, _ = _style(rdoc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            cur = header.createTextCursor()
            cur.setPropertyValue("ParaStyleName", "Heading 1")
            header.insertString(cur, "Title", False)
            header.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("ParaStyleName", "Header")
            header.insertString(cur, "Body", False)

            hdr_style = rdoc.getStyleFamilies().getByName("ParagraphStyles").getByName("Header")
            h1_style = rdoc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
            if recording:
                rdoc.setPropertyValue("RecordChanges", True)

            got1 = _get(rdoc, ctx, "header")
            assert got1["status"] == "ok", got1
            res = _set(rdoc, ctx, "header", got1["content"])
            assert res["status"] == "ok", res

            got2 = _get(rdoc, ctx, "header")
            assert got2["status"] == "ok", got2
            assert "data-lo-para" not in got2["content"], (recording, got2["content"])

            paras = []
            enum = header.createEnumeration()
            while enum_has_more(enum):
                el = enum.nextElement()
                if el.getString():
                    paras.append(el)
            # Imported Heading 1 and Header paragraphs come first (ahead of any old struck paragraphs).
            h1_para, body_para = paras[0], paras[1]
            assert h1_para.getString() == "Title" and body_para.getString() == "Body", (
                recording,
                h1_para.getString(),
                body_para.getString(),
            )
            assert body_para.getPropertyValue("CharHeight") == hdr_style.getPropertyValue("CharHeight"), recording
            assert body_para.getPropertyValue("CharFontName") == hdr_style.getPropertyValue("CharFontName"), recording
            assert h1_para.getPropertyValue("ParaTopMargin") == h1_style.getPropertyValue("ParaTopMargin"), recording
            assert h1_para.getPropertyValue("ParaBottomMargin") == h1_style.getPropertyValue("ParaBottomMargin"), recording
        finally:
            TestingFactory.close_doc(rdoc)


@native_test(nightly=True)
def test_header_field_round_trip_keeps_spacing_uno(ctx):
    for html, expected, field_count in (
        ('<p>Page <span title="page-number"/> of ten</p>', "Page 1 of ten", 1),
        ('<p><span title="page-number"/>/<span title="page-number"/></p>', "1/1", 2),
        ('<p><span title="page-number"/><span title="page-number"/></p>', "11", 2),
    ):
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            style, _ = _style(rdoc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            res = _set(rdoc, ctx, "header", html)
            assert res["status"] == "ok", res
            assert header.getString() == expected, (html, header.getString(), expected)
            for round_idx in range(3):
                got = _get(rdoc, ctx, "header")
                assert got["status"] == "ok", got
                if round_idx == 0:
                    assert len(got["fields"]) == field_count, (html, got["fields"])
                res = _set(rdoc, ctx, "header", got["content"])
                assert res["status"] == "ok", res
            assert header.getString() == expected, (html, header.getString(), expected)
        finally:
            TestingFactory.close_doc(rdoc)


@native_test
def test_header_read_joins_paragraphs_like_accept_uno(ctx):
    import re
    import uno

    def _block_tags_and_texts(html):
        return [
            (tag.lower(), re.sub(r"<[^>]+>", "", inner).replace("\xa0", "").replace("&nbsp;", ""))
            for tag, inner in re.findall(r"<(p|h[1-6])\b[^>]*>(.*?)</\1>", html, re.S)
        ]

    def _accept_tags_and_texts(rdoc, header):
        accept_all_changes(rdoc, ctx)
        items = []
        enum = header.createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            style_name = el.getPropertyValue("ParaStyleName")
            tag = f"h{style_name.split()[-1]}" if style_name.startswith("Heading ") else "p"
            items.append((tag, el.getString()))
        return items

    # 1. Partly struck join + text-only middle strike.
    rdoc = TestingFactory.create_native_doc(ctx, "writer")
    try:
        style, _ = _style(rdoc)
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        cur = header.createTextCursor()
        header.insertString(cur, "keep one", False)
        header.insertControlCharacter(cur, 0, False)
        header.insertString(cur, "two", False)
        header.insertControlCharacter(cur, 0, False)
        header.insertString(cur, "three tail", False)
        header.insertControlCharacter(cur, 0, False)
        header.insertString(cur, "gone", False)
        header.insertControlCharacter(cur, 0, False)
        header.insertString(cur, "after", False)

        rdoc.setPropertyValue("RecordChanges", True)
        # Strike " one\ntwo\nthree " across 3 paragraphs.
        del_cur = header.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.goRight(4, False)
        del_cur.gotoNextParagraph(True)
        del_cur.gotoNextParagraph(True)
        del_cur.goRight(6, True)
        del_cur.setString("")
        # Strike "gone" text only on its paragraph.
        gone_para = [p for p in iter_elements(header.createEnumeration()) if p.getString() == "gone"][0]
        mid_cur = header.createTextCursorByRange(gone_para)
        mid_cur.gotoStartOfParagraph(False)
        mid_cur.gotoEndOfParagraph(True)
        mid_cur.setString("")

        got = _get(rdoc, ctx, "header")
        assert got["status"] == "ok", got
        read_items = _block_tags_and_texts(got["content"])
        expected = _accept_tags_and_texts(rdoc, header)
        assert expected == [("p", "keeptail"), ("p", ""), ("p", "after")], expected
        assert read_items == expected, (read_items, expected)
    finally:
        TestingFactory.close_doc(rdoc)

    # 2. Wholly struck Heading 1 lead joined to live Header paragraph takes Header style.
    rdoc = TestingFactory.create_native_doc(ctx, "writer")
    try:
        style, _ = _style(rdoc)
        style.setPropertyValue("HeaderIsOn", True)
        header = style.getPropertyValue("HeaderText")
        cur = header.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        header.insertString(cur, "StruckH1", False)
        header.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Header")
        header.insertString(cur, "Body", False)

        rdoc.setPropertyValue("RecordChanges", True)
        del_cur = header.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.gotoNextParagraph(True)
        del_cur.setString("")

        got = _get(rdoc, ctx, "header")
        assert got["status"] == "ok", got
        read_items = _block_tags_and_texts(got["content"])
        expected = _accept_tags_and_texts(rdoc, header)
        assert expected == [("p", "Body")], expected
        assert read_items == expected, (read_items, expected)
    finally:
        TestingFactory.close_doc(rdoc)

    # 3. Dropped struck last paragraph hands its surviving logo to the paragraph before it.
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(_PNG_BYTES)
        img_path = f.name
    try:
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            style, _ = _style(rdoc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            cur = header.createTextCursor()
            header.insertString(cur, "Live", False)
            header.insertControlCharacter(cur, 0, False)
            header.insertString(cur, "LastGone", False)
            g = rdoc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("AnchorType", AT_PARAGRAPH)
            g.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
            header.insertTextContent(cur, g, False)

            rdoc.setPropertyValue("RecordChanges", True)
            del_cur = header.createTextCursor()
            del_cur.gotoStart(False)
            del_cur.gotoNextParagraph(False)
            del_cur.gotoEndOfParagraph(True)
            del_cur.setString("")

            got = _get(rdoc, ctx, "header")
            assert got["status"] == "ok", got
            assert got["content"].count('data-lo-style="Header"') == 1, got["content"]
            assert "Live" in got["content"] and "LastGone" not in got["content"], got["content"]
            assert got["content"].count("<img") == 1, got["content"]
        finally:
            TestingFactory.close_doc(rdoc)
    finally:
        if os.path.exists(img_path):
            os.unlink(img_path)


@native_test
def test_header_read_keeps_edge_logo_drops_cell_logo_uno(ctx):
    import uno

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        f.write(_PNG_BYTES)
        img_path = f.name
    img_url = uno.systemPathToFileUrl(img_path)
    try:
        # AT_CHARACTER logo at the end edge of a deletion is kept in read and survives Accept.
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            style, _ = _style(rdoc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            cur = header.createTextCursor()
            header.insertString(cur, "ab", False)
            header.insertControlCharacter(cur, 0, False)
            header.insertString(cur, "cdef", False)
            cur.gotoStart(False)
            cur.gotoNextParagraph(False)
            cur.goRight(2, False)
            g = rdoc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("AnchorType", AT_CHARACTER)
            g.setPropertyValue("GraphicURL", img_url)
            header.insertTextContent(cur, g, False)

            rdoc.setPropertyValue("RecordChanges", True)
            del_cur = header.createTextCursor()
            del_cur.gotoStart(False)
            del_cur.goRight(2, False)
            del_cur.gotoNextParagraph(True)
            del_cur.goRight(2, True)
            del_cur.setString("")

            got = _get(rdoc, ctx, "header")
            assert got["status"] == "ok", got
            assert got["content"].count("<img") == 1, got["content"]
            accept_all_changes(rdoc, ctx)
            assert rdoc.getDrawPage().getCount() == 1
        finally:
            TestingFactory.close_doc(rdoc)

        # Struck AT_PARAGRAPH logo inside a live cell has no <img> in header read.
        rdoc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            style, _ = _style(rdoc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            tbl = rdoc.createInstance("com.sun.star.text.TextTable")
            tbl.initialize(1, 1)
            header.insertTextContent(header.getStart(), tbl, False)
            cell = tbl.getCellByName("A1")
            ccur = cell.createTextCursor()
            cell.insertString(ccur, "keep", False)
            cell.insertControlCharacter(ccur, 0, False)
            cell.insertString(ccur, "drop", False)
            g = rdoc.createInstance("com.sun.star.text.TextGraphicObject")
            g.setPropertyValue("AnchorType", AT_PARAGRAPH)
            g.setPropertyValue("GraphicURL", img_url)
            cell.insertTextContent(ccur, g, False)

            rdoc.setPropertyValue("RecordChanges", True)
            del_cur = cell.createTextCursor()
            del_cur.gotoStart(False)
            del_cur.gotoEndOfParagraph(False)
            del_cur.gotoNextParagraph(True)
            del_cur.gotoEndOfParagraph(True)
            del_cur.setString("")

            got = _get(rdoc, ctx, "header")
            assert got["status"] == "ok", got
            assert "<img" not in got["content"], got["content"]
            accept_all_changes(rdoc, ctx)
            assert rdoc.getDrawPage().getCount() == 0
        finally:
            TestingFactory.close_doc(rdoc)
    finally:
        if os.path.exists(img_path):
            os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_header_write_keeps_picture_link_target_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    # Unrecorded AS_CHARACTER: target kept on re-insert.
    img_path = _write_temp_png_file()
    try:
        _insert_header_logo(doc, header, img_path, AS_CHARACTER, name="HdrAsChar", link_url="https://example.com/old")
        pic = doc.getGraphicObjects().getByName("HdrAsChar")
        pic.setPropertyValue("HyperLinkTarget", "_blank")
        html = _get(doc, ctx, "header")["content"].replace("https://example.com/old", "https://example.com/new")
        res = _set(doc, ctx, "header", html)
        assert res["status"] == "ok", res
        pic2 = doc.getGraphicObjects().getByName("HdrAsChar")
        assert pic2.getPropertyValue("HyperLinkURL") == "https://example.com/new"
        assert pic2.getPropertyValue("HyperLinkTarget") == "_blank"

        # Recorded AT_PARAGRAPH: survivor gets new URL and keeps target.
        for i in range(doc.getGraphicObjects().getCount() - 1, -1, -1):
            doc.getGraphicObjects().getByIndex(i).dispose()
        header.setString("only")
        _insert_header_logo(doc, header, img_path, AT_PARAGRAPH, name="HdrAtPara", link_url="https://example.com/old")
        orig_pic = doc.getGraphicObjects().getByName("HdrAtPara")
        orig_pic.setPropertyValue("HyperLinkTarget", "_blank")
        html_p = _get(doc, ctx, "header")["content"].replace("https://example.com/old", "https://example.com/new")
        doc.setPropertyValue("RecordChanges", True)
        try:
            from plugin.framework.uno_context import uno_same

            res_p = _set(doc, ctx, "header", html_p)
            assert res_p["status"] == "ok", res_p
            assert doc.getGraphicObjects().getCount() == 1
            pic3 = doc.getGraphicObjects().getByName("HdrAtPara")
            assert uno_same(pic3, orig_pic)
            assert pic3.getPropertyValue("HyperLinkURL") == "https://example.com/new"
            assert pic3.getPropertyValue("HyperLinkTarget") == "_blank"
        finally:
            doc.setPropertyValue("RecordChanges", False)
    finally:
        os.unlink(img_path)


@native_test
@with_native_doc("writer")
def test_page_set_header_preserves_tex_backslashes_uno(ctx, doc):
    res = _set(doc, ctx, "header", r"<p>Rate $\nu$ and \(\tau\) a\nb</p>")
    assert res["status"] == "ok", res
    visible = _region_text(doc, "header").getString()
    assert r"$\nu$" in visible, visible
    assert r"\(\tau\)" in visible, visible


@native_test
@with_native_doc("writer")
def test_header_page_count_keeps_visible_numbering_uno(ctx, doc):
    body = doc.getText()
    body.setString("Page 1")
    cur = body.createTextCursor()
    cur.gotoEnd(False)
    for idx in (2, 3):
        body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("BreakType", PAGE_BEFORE)
        body.insertString(cur, f"Page {idx}", False)

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("NumberingType", 3)

    for nt, shown in ((4, "3"), (2, "III"), (7, "iii")):
        header = style.getPropertyValue("HeaderText")
        header.setString("of ")
        hcur = header.createTextCursor()
        hcur.gotoEnd(False)
        field = doc.createInstance("com.sun.star.text.textfield.PageCount")
        field.setPropertyValue("NumberingType", nt)
        header.insertTextContent(hcur, field, False)
        doc.getTextFields().refresh()
        assert style.getPropertyValue("HeaderText").getString() == f"of {shown}"

        got = _get(doc, ctx, "header")
        assert got["status"] == "ok", got
        res = _set(doc, ctx, "header", got["content"].replace("of ", "out of "))
        assert res["status"] == "ok", res
        doc.getTextFields().refresh()
        assert style.getPropertyValue("HeaderText").getString() == f"out of {shown}"

    res = _set(doc, ctx, "header", '<p>of <span title="page-count"/></p>')
    assert res["status"] == "ok", res
    doc.getTextFields().refresh()
    assert style.getPropertyValue("HeaderText").getString() == "of 3"


@native_test
def test_header_fields_keep_properties_on_roundtrip_uno(ctx):
    """Header file-name, fixed date/author, and chapter fields keep properties across page_get -> page_set."""
    with tempfile.TemporaryDirectory() as td:
        doc = TestingFactory.create_native_doc(ctx, "writer")
        try:
            url = uno.systemPathToFileUrl(os.path.join(td, "contract.odt"))
            doc.storeAsURL(url, ())

            style, _name = _style(doc)
            style.setPropertyValue("HeaderIsOn", True)
            header = style.getPropertyValue("HeaderText")
            cur = header.createTextCursor()

            fn = doc.createInstance("com.sun.star.text.textfield.FileName")
            fn.setPropertyValue("FileFormat", 2)  # NAME
            header.insertTextContent(cur, fn, False)
            header.insertString(cur, " | ", False)

            fn_fixed = doc.createInstance("com.sun.star.text.textfield.FileName")
            fn_fixed.setPropertyValue("FileFormat", 0)  # FULL
            fn_fixed.setPropertyValue("IsFixed", True)
            fn_fixed.setPropertyValue("CurrentPresentation", "X")
            header.insertTextContent(cur, fn_fixed, False)
            header.insertString(cur, " | ", False)

            dt = doc.createInstance("com.sun.star.text.textfield.DateTime")
            dt.setPropertyValue("IsDate", True)
            dt.setPropertyValue("IsFixed", True)
            dv = UnoDateTime()
            dv.Year, dv.Month, dv.Day = 2020, 1, 2
            dt.setPropertyValue("DateTimeValue", dv)
            header.insertTextContent(cur, dt, False)
            header.insertString(cur, " | ", False)

            dt_live = doc.createInstance("com.sun.star.text.textfield.DateTime")
            dt_live.setPropertyValue("IsDate", True)
            dt_live.setPropertyValue("IsFixed", False)
            header.insertTextContent(cur, dt_live, False)
            header.insertString(cur, " | ", False)

            au = doc.createInstance("com.sun.star.text.textfield.Author")
            au.setPropertyValue("IsFixed", True)
            au.setPropertyValue("FullName", True)
            au.setPropertyValue("Content", "Other Person")
            header.insertTextContent(cur, au, False)
            header.insertString(cur, " | ", False)

            ch = doc.createInstance("com.sun.star.text.textfield.Chapter")
            ch.setPropertyValue("ChapterFormat", 2)
            ch.setPropertyValue("Level", 1)
            header.insertTextContent(cur, ch, False)

            doc.getTextFields().refresh()
            got = _get(doc, ctx, "header")
            assert got["status"] == "ok", got
            res = _set(doc, ctx, "header", got["content"])
            assert res["status"] == "ok", res
            doc.getTextFields().refresh()

            restored_header = style.getPropertyValue("HeaderText")
            fields_by_svc: dict[str, list] = {}
            para_enum = restored_header.createEnumeration()
            while enum_has_more(para_enum):
                para = para_enum.nextElement()
                portion_enum = para.createEnumeration()
                while enum_has_more(portion_enum):
                    portion = portion_enum.nextElement()
                    if portion.getPropertyValue("TextPortionType") == "TextField":
                        tf = portion.getPropertyValue("TextField")
                        for svc in ("FileName", "DateTime", "Author", "Chapter"):
                            if tf.supportsService(f"com.sun.star.text.textfield.{svc}"):
                                fields_by_svc.setdefault(svc, []).append(tf)

            assert set(fields_by_svc) == {"FileName", "DateTime", "Author", "Chapter"}, fields_by_svc
            assert len(fields_by_svc["FileName"]) == 2
            assert len(fields_by_svc["DateTime"]) == 2

            rf_fn, rf_fn_fixed = fields_by_svc["FileName"]
            assert rf_fn.getPropertyValue("FileFormat") == 2
            assert rf_fn.getPropertyValue("IsFixed") is False
            assert rf_fn.getPropertyValue("CurrentPresentation") == "contract"

            assert rf_fn_fixed.getPropertyValue("FileFormat") == 0
            assert rf_fn_fixed.getPropertyValue("IsFixed") is True
            assert rf_fn_fixed.getPropertyValue("CurrentPresentation") == "X"

            rf_dt, rf_dt_live = fields_by_svc["DateTime"]
            assert rf_dt.getPropertyValue("IsDate") is True
            assert rf_dt.getPropertyValue("IsFixed") is True
            rf_dv = rf_dt.getPropertyValue("DateTimeValue")
            assert (rf_dv.Year, rf_dv.Month, rf_dv.Day) == (2020, 1, 2)

            assert rf_dt_live.getPropertyValue("IsDate") is True
            assert rf_dt_live.getPropertyValue("IsFixed") is False

            rf_au = fields_by_svc["Author"][0]
            assert rf_au.getPropertyValue("IsFixed") is True
            assert rf_au.getPropertyValue("FullName") is True
            assert rf_au.getPropertyValue("Content") == "Other Person"

            rf_ch = fields_by_svc["Chapter"][0]
            assert rf_ch.getPropertyValue("ChapterFormat") == 2
            assert rf_ch.getPropertyValue("Level") == 1
        finally:
            TestingFactory.close_doc(doc)
        assert os.listdir(td) == ["contract.odt"], os.listdir(td)


@native_test
@with_native_doc("writer")
def test_header_logo_past_tag_limit_round_trips_uno(ctx, doc):
    from plugin.writer.images.image_tools import insert_image_into_header_footer

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    insert_image_into_header_footer(
        doc, logo_32_path(), "header", width_mm=12, height_mm=12, style_name=_style_name(doc), ctx=ctx,
    )
    got = _get(doc, ctx, "header", include_images=True)
    assert got["status"] == "ok", got
    images = got.get("images") or []
    assert images, got

    applied = _set(doc, ctx, "header", got["content"])
    assert applied["status"] == "ok", applied
    got2 = _get(doc, ctx, "header", include_images=True)
    assert got2["status"] == "ok", got2
    assert images[0] in (got2.get("images") or []), got2
    assert "<img" not in _region_text(doc, "header").getString()


@native_test
def test_header_logo_space_and_blank_line_round_trip_uno(ctx):
    import tempfile
    from pathlib import Path
    import uno
    from plugin.tests.testing_utils import TestingFactory
    from tests.writer.corpus_fixture import logo, para, run, write_docx

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "header_logo.docx"
        write_docx(
            path,
            para(run("Body")),
            header=para(logo() + run(" Acme LLP"), "Header")
            + para(run("Acme\xa0Street"), "Header")
            + para("", "Header")
            + para(run("Suite 100"), "Header"),
        )
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as loaded:
            before = _region_text(loaded, "header").getString()
            got = _get(loaded, ctx, "header", include_images=True)
            assert got.get("status") == "ok", got
            applied = _set(loaded, ctx, "header", got["content"])
            assert applied.get("status") == "ok", applied
            after = _region_text(loaded, "header").getString()
            assert after == before, (repr(after), repr(before))
            assert after.startswith(" Acme LLP"), repr(after)
            assert "\n\n" in after.replace("\r\n", "\n"), repr(after)
            assert "Acme\xa0Street" in after, repr(after)


def _collect_header_fields(header):
    """Return all TextField objects in *header* in paragraph/portion order."""
    fields = []
    para_enum = header.createEnumeration()
    while enum_has_more(para_enum):
        para = para_enum.nextElement()
        portion_enum = para.createEnumeration()
        while enum_has_more(portion_enum):
            portion = portion_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") == "TextField":
                fields.append(portion.getPropertyValue("TextField"))
    return fields


@native_test
@with_native_doc("writer")
def test_header_datetime_number_format_roundtrip_uno(ctx, doc):
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")

    # Default unformatted date and time fields must omit data-number-format*.
    def_date = doc.createInstance("com.sun.star.text.textfield.DateTime")
    def_date.setPropertyValue("IsDate", True)
    def_time = doc.createInstance("com.sun.star.text.textfield.DateTime")
    def_time.setPropertyValue("IsDate", False)
    header.insertTextContent(header.getEnd(), def_date, False)
    header.insertString(header.getEnd(), " | ", False)
    header.insertTextContent(header.getEnd(), def_time, False)
    doc.getTextFields().refresh()
    got_default = _get(doc, ctx, "header")
    assert got_default["status"] == "ok", got_default
    assert "data-number-format" not in got_default["content"], got_default["content"]

    header.setString("")
    nf = doc.getNumberFormats()
    # Explicit en-US and de-DE locales so the month-name assertions do not depend on the profile locale.
    en_us = uno.createUnoStruct("com.sun.star.lang.Locale")
    en_us.Language, en_us.Country = "en", "US"
    de_de = uno.createUnoStruct("com.sun.star.lang.Locale")
    de_de.Language, de_de.Country = "de", "DE"

    date_key = nf.queryKey("MMMM d, yyyy", en_us, False)
    if date_key == -1:
        date_key = nf.addNew("MMMM d, yyyy", en_us)
    time_key = nf.queryKey("HH:mm:ss", en_us, False)
    if time_key == -1:
        time_key = nf.addNew("HH:mm:ss", en_us)
    de_key = nf.queryKey("TT. MMMM JJJJ", de_de, False)
    if de_key == -1:
        de_key = nf.addNew("TT. MMMM JJJJ", de_de)

    dt_val = uno.createUnoStruct("com.sun.star.util.DateTime")
    dt_val.Year, dt_val.Month, dt_val.Day = 2020, 1, 2
    dt_val.Hours, dt_val.Minutes, dt_val.Seconds = 14, 5, 9

    f_date = doc.createInstance("com.sun.star.text.textfield.DateTime")
    f_date.setPropertyValue("IsDate", True)
    f_date.setPropertyValue("IsFixed", True)
    f_date.setPropertyValue("DateTimeValue", dt_val)
    f_date.setPropertyValue("NumberFormat", date_key)

    f_time = doc.createInstance("com.sun.star.text.textfield.DateTime")
    f_time.setPropertyValue("IsDate", False)
    f_time.setPropertyValue("IsFixed", True)
    f_time.setPropertyValue("DateTimeValue", dt_val)
    f_time.setPropertyValue("NumberFormat", time_key)

    f_de = doc.createInstance("com.sun.star.text.textfield.DateTime")
    f_de.setPropertyValue("IsDate", True)
    f_de.setPropertyValue("IsFixed", True)
    f_de.setPropertyValue("DateTimeValue", dt_val)
    f_de.setPropertyValue("NumberFormat", de_key)

    header.insertTextContent(header.getEnd(), f_date, False)
    header.insertString(header.getEnd(), " | ", False)
    header.insertTextContent(header.getEnd(), f_time, False)
    header.insertString(header.getEnd(), " | ", False)
    header.insertTextContent(header.getEnd(), f_de, False)
    doc.getTextFields().refresh()

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got
    assert "data-number-format=" in got["content"], got["content"]
    assert 'data-number-format-locale="de-DE"' in got["content"], got["content"]

    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    doc.getTextFields().refresh()

    restored = _collect_header_fields(style.getPropertyValue("HeaderText"))
    assert len(restored) == 3, restored
    rf_date, rf_time, rf_de = restored
    assert rf_date.supportsService("com.sun.star.text.textfield.DateTime")
    assert rf_date.getPropertyValue("IsDate") is True
    assert rf_date.getPresentation(False) == "January 2, 2020"
    assert nf.getByKey(rf_date.getPropertyValue("NumberFormat")).getPropertyValue("FormatString") == "MMMM D, YYYY"

    assert rf_time.supportsService("com.sun.star.text.textfield.DateTime")
    assert rf_time.getPropertyValue("IsDate") is False
    assert rf_time.getPresentation(False) == "14:05:09"
    assert nf.getByKey(rf_time.getPropertyValue("NumberFormat")).getPropertyValue("FormatString") == "HH:MM:SS"

    assert rf_de.supportsService("com.sun.star.text.textfield.DateTime")
    assert rf_de.getPropertyValue("IsDate") is True
    assert rf_de.getPresentation(False) == "02. Januar 2020"
    de_props = nf.getByKey(rf_de.getPropertyValue("NumberFormat"))
    assert de_props.getPropertyValue("FormatString") == "TT. MMMM JJJJ"
    de_loc = de_props.getPropertyValue("Locale")
    assert (de_loc.Language, de_loc.Country) == ("de", "DE")


@native_test
@with_native_doc("writer")
def test_header_docinfo_fixed_and_docstat_fields_roundtrip_uno(ctx, doc):
    doc.getText().setString("Hello world from Writer")

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")

    f_title = doc.createInstance("com.sun.star.text.textfield.docinfo.Title")
    f_title.setPropertyValue("IsFixed", True)
    f_title.setPropertyValue("CurrentPresentation", "Frozen Title")

    f_subject = doc.createInstance("com.sun.star.text.textfield.docinfo.Subject")
    f_subject.setPropertyValue("IsFixed", True)
    f_subject.setPropertyValue("CurrentPresentation", "Frozen Subject")

    docstat_services = (
        "com.sun.star.text.textfield.WordCount",
        "com.sun.star.text.textfield.CharacterCount",
        "com.sun.star.text.textfield.ParagraphCount",
        "com.sun.star.text.textfield.TableCount",
        "com.sun.star.text.textfield.GraphicObjectCount",
        "com.sun.star.text.textfield.EmbeddedObjectCount",
    )

    header.insertTextContent(header.getEnd(), f_title, False)
    header.insertString(header.getEnd(), " | ", False)
    header.insertTextContent(header.getEnd(), f_subject, False)
    for svc in docstat_services:
        header.insertString(header.getEnd(), " | ", False)
        f_stat = doc.createInstance(svc)
        f_stat.setPropertyValue("NumberingType", 2)  # ROMAN_UPPER (non-default)
        header.insertTextContent(header.getEnd(), f_stat, False)
    doc.getTextFields().refresh()

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got

    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    doc.getTextFields().refresh()

    restored = _collect_header_fields(style.getPropertyValue("HeaderText"))
    expected_services = (
        "com.sun.star.text.textfield.docinfo.Title",
        "com.sun.star.text.textfield.docinfo.Subject",
        *docstat_services,
    )
    assert len(restored) == len(expected_services), restored
    for tf, svc in zip(restored, expected_services):
        assert tf.supportsService(svc), f"Expected {svc}, got {tf.getSupportedServiceNames()}"

    assert restored[0].getPropertyValue("IsFixed") is True
    assert restored[0].getPresentation(False) == "Frozen Title"
    assert restored[1].getPropertyValue("IsFixed") is True
    assert restored[1].getPresentation(False) == "Frozen Subject"
    for tf in restored[2:]:
        assert tf.getPropertyValue("NumberingType") == 2
    pres = restored[4].getPresentation(False)
    assert pres in ("I", "II"), f"Unexpected ParagraphCount presentation: {pres!r}"


@native_test
@with_native_doc("writer", reuse=False)
def test_header_set_does_not_bleed_last_paragraph_font_or_custom_style_uno(ctx, doc):
    """page_set_header_footer_text clears leftover char formatting and custom style before import (PAGE-10, PARAGRAPH-04)."""

    def _runs(text_obj):
        out = []
        for para in iter_elements(text_obj.createEnumeration()):
            if not para.supportsService("com.sun.star.text.Paragraph"):
                continue
            row = [
                (
                    r.getString(),
                    float(r.getPropertyValue("CharHeight")),
                    float(r.getPropertyValue("CharWeight")),
                )
                for r in iter_elements(para.createEnumeration())
                if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
            ]
            out.append(row)
        return out

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")

    # 1. Whole-paragraph 8pt on line 2 must not bleed onto 12pt line 1.
    header.setString("Acme LLP")
    cur = header.createTextCursor()
    cur.gotoEnd(False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "1 Main Street, Springfield", False)
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    cur.setPropertyValue("CharHeight", 8.0)
    before_h1 = _runs(header)[0][0][1]
    assert before_h1 > 8.0

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    after1 = _runs(_region_text(doc, "header"))
    assert after1[0][0][1] == before_h1, after1

    # 2. Trailing 8pt run on line 2 round-trips without bleeding onto line 1 or the prefix of line 2.
    header = _region_text(doc, "header")
    header.setString("")
    cur = header.createTextCursor()
    cur.setAllPropertiesToDefault()
    header.insertString(cur, "Acme LLP", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "1 Main Street, Springfield", False)
    cur.gotoEnd(False)
    cur.goLeft(len("Springfield"), True)
    cur.setPropertyValue("CharHeight", 8.0)

    got2 = _get(doc, ctx, "header")
    assert got2["status"] == "ok", got2
    res2 = _set(doc, ctx, "header", got2["content"])
    assert res2["status"] == "ok", res2
    after2 = _runs(_region_text(doc, "header"))
    assert after2 == [
        [("Acme LLP", before_h1, 100.0)],
        [("1 Main Street, ", before_h1, 100.0), ("Springfield", 8.0, 100.0)],
    ], after2

    # 3. Bold last paragraph must not bleed bold onto line 1.
    header = _region_text(doc, "header")
    header.setString("")
    cur = header.createTextCursor()
    cur.setAllPropertiesToDefault()
    header.insertString(cur, "Acme LLP", False)
    header.insertControlCharacter(cur, 0, False)
    header.insertString(cur, "Bold disclaimer", False)
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    cur.setPropertyValue("CharWeight", 150.0)

    got3 = _get(doc, ctx, "header")
    assert got3["status"] == "ok", got3
    res3 = _set(doc, ctx, "header", got3["content"])
    assert res3["status"] == "ok", res3
    after3 = _runs(_region_text(doc, "header"))
    assert after3[0][0][2] == 100.0, after3

    # 4. Custom header style with FollowStyle == self does not stamp size/slant/colour onto a Header paragraph.
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    lead = doc.createInstance("com.sun.star.style.ParagraphStyle")
    fam.insertByName("HeaderLead", lead)
    lead.setParentStyle("Header")
    lead.setPropertyValue("FollowStyle", "HeaderLead")
    lead.setPropertyValue("CharHeight", 20.0)
    lead.setPropertyValue("CharPosture", ITALIC)
    lead.setPropertyValue("CharColor", 0x336699)

    header = _region_text(doc, "header")
    header.setString("")
    cur = header.createTextCursor()
    cur.setAllPropertiesToDefault()
    cur.setPropertyValue("ParaStyleName", "HeaderLead")
    header.insertString(cur, "Firm Name", False)
    header.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Header")
    header.insertString(cur, "Address line", False)

    got4 = _get(doc, ctx, "header")
    assert got4["status"] == "ok", got4
    res4 = _set(doc, ctx, "header", got4["content"])
    assert res4["status"] == "ok", res4
    paras4 = [p for p in iter_elements(_region_text(doc, "header").createEnumeration()) if p.getString()]
    assert len(paras4) == 2, [p.getString() for p in paras4]
    assert paras4[1].getPropertyValue("ParaStyleName") == "Header"
    assert float(paras4[1].getPropertyValue("CharHeight")) == before_h1
    assert paras4[1].getPropertyValue("CharPosture") == SLANT_NONE
    assert int(paras4[1].getPropertyValue("CharColor")) == -1

    # 5. Table-only header write preserves any surviving paragraph style (not just Header/Footer).
    header = _region_text(doc, "header")
    header.setString("")
    cur = header.createTextCursor()
    cur.setPropertyValue("ParaStyleName", "Header left")
    res5 = _set(doc, ctx, "header", "<table><tr><td>h</td></tr></table>")
    assert res5["status"] == "ok", res5
    elems5 = list(iter_elements(_region_text(doc, "header").createEnumeration()))
    assert elems5[-1].getPropertyValue("ParaStyleName") == "Header left"


@native_test
@with_native_doc("writer")
def test_header_tabs_roundtrip_uno(ctx, doc):
    """Header tabs exported via body.xsl tabHandling round-trip as tabs with no trailing space."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Acme LLP\tDraft\tPage 1")

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got
    assert "Acme LLP\tDraft\tPage 1" in got["content"], got["content"]

    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    assert style.getPropertyValue("HeaderText").getString() == "Acme LLP\tDraft\tPage 1"


def _right_tab(pos: int):
    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = pos
    ts.Alignment = TAB_ALIGN_RIGHT
    ts.FillChar = " "
    ts.DecimalChar = "."
    return ts


def _insert_page_number_field(doc, text, cur) -> None:
    field = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    field.setPropertyValue("NumberingType", uno.getConstantByName("com.sun.star.style.NumberingType.ARABIC"))
    field.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    text.insertTextContent(cur, field, False)


def _para_tab_positions(para) -> list[int]:
    return [int(t.Position) for t in (para.getPropertyValue("ParaTabStops") or ())]


def _assert_direct_tabs(para, expected: int, label: str) -> None:
    assert para.getPropertyState("ParaTabStops").value == "DIRECT_VALUE", label
    stops = _para_tab_positions(para)
    assert len(stops) == 1 and abs(stops[0] - expected) <= 5, (label, stops)


@native_test(nightly=True)
@with_native_doc("writer")
def test_footer_line_count_change_keeps_tab_stops_uno(ctx, doc):
    """Adding or removing a footer line keeps the other lines' own tab stops; one Undo restores the footer."""
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)

    def _seed_two_lines() -> None:
        footer = style.getPropertyValue("FooterText")
        footer.setString("")
        cur = footer.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Footer")
        footer.insertString(cur, "Contract 12\tPage ", False)
        _insert_page_number_field(doc, footer, cur)
        footer.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Footer")
        footer.insertString(cur, "Confidential\tDraft", False)
        paras = body_paragraphs(footer)
        set_para_props(paras[0], {"ParaTabStops": (_right_tab(8000),)})
        set_para_props(paras[1], {"ParaTabStops": (_right_tab(5000),)})

    def _footer_paras():
        return body_paragraphs(style.getPropertyValue("FooterText"))

    def _rewrite(html: str) -> None:
        res = _set(doc, ctx, "footer", html)
        assert res["status"] == "ok", res

    # Add a line at the end.
    _seed_two_lines()
    got = _get(doc, ctx, "footer")
    assert got["status"] == "ok", got
    _rewrite(got["content"] + "<p>Added at end</p>")
    paras = _footer_paras()
    assert len(paras) == 3, [p.getString() for p in paras]
    _assert_direct_tabs(paras[0], 8000, "end-add first")
    _assert_direct_tabs(paras[1], 5000, "end-add second")
    doc.getUndoManager().undo()
    paras = _footer_paras()
    assert len(paras) == 2, [p.getString() for p in paras]
    _assert_direct_tabs(paras[0], 8000, "undo first")
    _assert_direct_tabs(paras[1], 5000, "undo second")

    # Add a line at the start.
    _seed_two_lines()
    got = _get(doc, ctx, "footer")
    _rewrite("<p>Added at start</p>" + got["content"])
    paras = _footer_paras()
    assert len(paras) == 3, [p.getString() for p in paras]
    _assert_direct_tabs(paras[1], 8000, "start-add first kept")
    _assert_direct_tabs(paras[2], 5000, "start-add second kept")

    # Remove the second line.
    _seed_two_lines()
    got = _get(doc, ctx, "footer")
    first_html = got["content"].split("</p>", 1)[0] + "</p>"
    _rewrite(first_html)
    paras = _footer_paras()
    assert len(paras) == 1, [p.getString() for p in paras]
    _assert_direct_tabs(paras[0], 8000, "remove second")

    # One line with tab stops and a page number, then a second line added.
    footer = style.getPropertyValue("FooterText")
    footer.setString("")
    cur = footer.createTextCursor()
    cur.setPropertyValue("ParaStyleName", "Footer")
    footer.insertString(cur, "Contract 12\tPage ", False)
    _insert_page_number_field(doc, footer, cur)
    set_para_props(body_paragraphs(footer)[0], {"ParaTabStops": (_right_tab(8000),)})
    got = _get(doc, ctx, "footer")
    _rewrite(got["content"] + "<p>Second line</p>")
    paras = _footer_paras()
    assert len(paras) == 2, [p.getString() for p in paras]
    _assert_direct_tabs(paras[0], 8000, "one-line add")


@native_test
@with_native_doc("writer")
def test_header_write_keeps_line_breaks_uno(ctx, doc):
    res = _set(
        doc,
        ctx,
        "header",
        "<p>Acme Corp<br/></p><p><br/></p><p>Suite 5<br/> Floor 2</p>",
    )
    assert res["status"] == "ok", res
    assert body_texts(_region_text(doc, "header")) == [
        "Acme Corp\n",
        "\n",
        "Suite 5\n Floor 2",
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_header_heading_does_not_inherit_standard_char_formatting_uno(ctx, doc):
    """Header h4 keeps its bold style and normal-weight span without picking up Standard underline or case."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    standard = styles.getByName("Standard")
    standard.setPropertyValue("CharWeight", 100.0)
    standard.setPropertyValue("CharUnderline", 1)
    standard.setPropertyValue("CharCaseMap", 1)
    h4 = styles.getByName("Heading 4")
    h4.setPropertyValue("CharWeight", 150.0)
    h4.setPropertyValue("CharUnderline", 0)
    h4.setPropertyValue("CharCaseMap", 0)

    res = _set(
        doc,
        ctx,
        "header",
        '<h4>Fees <span style="font-weight:normal">not refundable</span></h4>',
    )
    assert res["status"] == "ok", res
    para = next(iter_elements(_region_text(doc, "header").createEnumeration()))
    runs = [
        (
            run.getString(),
            run.getPropertyValue("CharWeight"),
            run.getPropertyValue("CharUnderline"),
            run.getPropertyValue("CharCaseMap"),
        )
        for run in iter_elements(para.createEnumeration())
    ]
    assert runs == [
        ("Fees ", 150.0, 0, 0),
        ("not refundable", 100.0, 0, 0),
    ], runs


def _add_frame(doc, text, where, name, anchor_type):
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.AnchorType = anchor_type
    frame.Width, frame.Height = 3000, 800
    text.insertTextContent(where, frame, False)
    frame.setName(name)
    frame.getText().setString("Page")
    return frame


def _add_logo(doc, text):
    logo = doc.createInstance("com.sun.star.text.TextGraphicObject")
    logo.GraphicURL = uno.systemPathToFileUrl(logo_32_path())
    logo.AnchorType = AT_PARAGRAPH
    text.insertTextContent(text.getStart(), logo, False)
    logo.setName("Logo")


def _shape_names(doc, region="header"):
    return sorted(shape_name(s) for s, _anchor in region_shapes(doc, _region_text(doc, region))[0])


def _set_watermark(doc, ctx):
    res = PageSetWatermark().execute(TestingFactory.create_context(doc=doc, ctx=ctx), text="DRAFT")
    assert res["status"] == "ok", res


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_keeps_watermark_and_frames_uno(ctx, doc):
    """A read and write back keeps the watermark and every floating frame, also through Undo and Redo."""
    assert _set(doc, ctx, "header", "<p>First line</p><p>Second line</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    header = _region_text(doc, "header")
    middle = header.createTextCursorByRange(header.getStart())
    middle.goRight(3, False)
    _add_frame(doc, header, header.getStart(), "ParaFrame", AT_PARAGRAPH)
    _add_frame(doc, header, middle, "CharFrame", AT_CHARACTER)
    names = _shape_names(doc)
    assert len(names) == 3 and names[0] == "CharFrame" and names[1] == "ParaFrame", names

    content = _get(doc, ctx, "header")["content"].replace("Second", "Changed")
    res = _set(doc, ctx, "header", content)
    assert res["status"] == "ok", res
    assert header.getString() == "First line\nChanged line"
    assert _shape_names(doc) == names
    assert doc.getTextFrames().getByName("ParaFrame").getString() == "Page"
    got = PageGetWatermark().execute(TestingFactory.create_context(doc=doc, ctx=ctx))
    assert got["watermark"]["text"] == "DRAFT", got

    doc.getUndoManager().undo()
    assert header.getString() == "First line\nSecond line"
    assert _shape_names(doc) == names
    doc.getUndoManager().redo()
    assert header.getString() == "First line\nChanged line"
    assert _shape_names(doc) == names

    # Tables, and a header that holds a watermark and no text.
    assert _set(doc, ctx, "header", "<table><tr><td>A</td><td>B</td></tr></table>")["status"] == "ok"
    table = header.createEnumeration().nextElement()
    assert [table.getCellByName(cell).getString() for cell in table.getCellNames()] == ["A", "B"]
    assert _shape_names(doc) == names
    assert _set(doc, ctx, "header", "<p>After table</p>")["status"] == "ok"
    assert header.getString() == "After table"
    assert _shape_names(doc) == names


@native_test
@with_native_doc("writer", reuse=False)
def test_header_shown_on_two_pages_keeps_each_shape_once_uno(ctx, doc):
    """The draw page lists each header shape once per page; a rewrite sees and keeps one of each."""
    body = doc.getText()
    body.setString("One")
    body.insertControlCharacter(body.getEnd(), PARAGRAPH_BREAK, False)
    body.createTextCursorByRange(body.getEnd()).setPropertyValue("BreakType", PAGE_BEFORE)
    assert _set(doc, ctx, "header", "<p>Old</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    header = _region_text(doc, "header")
    _add_frame(doc, header, header.getStart(), "Fr", AT_PARAGRAPH)
    _add_logo(doc, header)
    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.AnchorType = AT_CHARACTER
    header.insertTextContent(header.getStart(), line, False)
    doc.reformat()
    names = _shape_names(doc)
    assert len(names) == 4, names
    draw_page = doc.getDrawPage()
    entries = [draw_page.getByIndex(i) for i in range(draw_page.getCount())]
    assert sum(uno_same(s.getAnchor().getText(), header) for s in entries) == 8
    assert sorted(_scan_region_content(doc, header)["images"]) == names

    res = _set(doc, ctx, "header", "<p>New</p>")
    assert res["status"] == "ok", res
    assert header.getString() == "New"
    names.remove("Logo")
    assert _shape_names(doc) == names
    doc.reformat()
    assert _shape_names(doc) == names


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_watermarked_header_write_keeps_watermark_uno(ctx, doc):
    _set_watermark(doc, ctx)
    names = _shape_names(doc)
    assert len(names) == 1
    assert _set(doc, ctx, "header", _get(doc, ctx, "header")["content"] or "<p></p>")["status"] == "ok"
    assert _shape_names(doc) == names
    assert _set(doc, ctx, "header", "<p>Title</p>")["status"] == "ok"
    header = _region_text(doc, "header")
    assert header.getString() == "Title"
    assert _shape_names(doc) == names

    # Content that imports as nothing empties the text and still keeps every shape.
    _add_frame(doc, header, header.getStart(), "ParaFrame", AT_PARAGRAPH)
    names = _shape_names(doc)
    assert _set(doc, ctx, "header", "<p>A</p><p>B</p>")["status"] == "ok"
    res = _set(doc, ctx, "header", "<p></p>")
    assert res["status"] == "ok", res
    assert header.getString() == ""
    assert _shape_names(doc) == names
    doc.getUndoManager().undo()
    assert header.getString() == "A\nB"
    assert _shape_names(doc) == names
    doc.getUndoManager().redo()
    assert header.getString() == ""
    assert _shape_names(doc) == names


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_rewrite_replaces_floating_logo_and_keeps_frame_uno(ctx, doc):
    """The HTML owns pictures: a carried logo is not doubled and a dropped one goes, while the frame stays."""
    assert _set(doc, ctx, "footer", "<p>Foot</p>")["status"] == "ok"
    footer = _region_text(doc, "footer")
    _add_logo(doc, footer)
    _add_frame(doc, footer, footer.getEnd(), "PageFrame", AT_PARAGRAPH)

    res = _set(doc, ctx, "footer", _get(doc, ctx, "footer")["content"])
    assert res["status"] == "ok", res
    assert _shape_names(doc, "footer") == ["Logo", "PageFrame"]
    assert _set(doc, ctx, "footer", "<p>Bare</p>")["status"] == "ok"
    assert footer.getString() == "Bare"
    assert _shape_names(doc, "footer") == ["PageFrame"]

    # A footer with a logo and a frame but no text.
    assert _set(doc, ctx, "footer", "<p></p>")["status"] == "ok"
    _add_logo(doc, footer)
    assert _set(doc, ctx, "footer", "<p>Text only</p>")["status"] == "ok"
    assert footer.getString() == "Text only"
    assert _shape_names(doc, "footer") == ["PageFrame"]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_header_rewrites_keep_watermark_uno(ctx, doc):
    """Two recorded writes keep the watermark after Accept All, and after Reject All."""
    assert _set(doc, ctx, "header", "<p>Old</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    names = _shape_names(doc)
    header = _region_text(doc, "header")
    for finish, text in ((reject_all_changes, "Old"), (accept_all_changes, "Two")):
        doc.RecordChanges = True
        for content in ("<p>One</p>", "<p>Two</p>"):
            res = _set(doc, ctx, "header", content)
            assert res["status"] == "ok", res
        doc.RecordChanges = False
        finish(doc, ctx)
        assert header.getString().strip() == text
        assert _shape_names(doc) == names


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_footer_rewrite_rejected_keeps_logo_and_frame_uno(ctx, doc):
    assert _set(doc, ctx, "footer", "<p>Foot</p>")["status"] == "ok"
    footer = _region_text(doc, "footer")
    _add_logo(doc, footer)
    _add_frame(doc, footer, footer.getEnd(), "PageFrame", AT_PARAGRAPH)
    doc.RecordChanges = True
    res = _set(doc, ctx, "footer", "<p>New</p>")
    doc.RecordChanges = False
    assert res["status"] == "ok", res
    reject_all_changes(doc, ctx)
    assert footer.getString() == "Foot"
    assert _shape_names(doc, "footer") == ["Logo", "PageFrame"]


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_refuses_when_a_shape_cannot_stay_uno(ctx, doc):
    """An inline frame, and a recorded rewrite of several paragraphs, refuse and change nothing."""
    assert _set(doc, ctx, "header", "<p>One</p><p>Two</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    names = _shape_names(doc)
    header = _region_text(doc, "header")
    doc.RecordChanges = True
    res = _set(doc, ctx, "header", "<p>New</p>")
    doc.RecordChanges = False
    assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", res
    assert names[0] in res["message"]
    assert header.getString() == "One\nTwo"
    assert _shape_names(doc) == names
    assert not list_redline_types(doc)

    _add_frame(doc, header, header.getEnd(), "Inline", AS_CHARACTER)
    res = _set(doc, ctx, "header", "<p>New</p>")
    assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", res
    assert "'Inline'" in res["message"] and names[0] not in res["message"]
    assert header.getString() == "One\nTwo"
    assert _shape_names(doc) == ["Inline", *names]


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_refuses_control_or_metadata_beside_a_shape_uno(ctx, doc):
    """LibreOffice dies when the object is cleared around a frame while *held* still refers to it."""
    assert _set(doc, ctx, "header", "<p>Hello world</p>")["status"] == "ok"
    header = _region_text(doc, "header")
    _add_frame(doc, header, header.getStart(), "Fr", AT_PARAGRAPH)
    for service in ("ContentControl", "InContentMetadata", "textfield.MetadataField"):
        middle = header.createTextCursorByRange(header.getStart())
        middle.goRight(3, False)
        middle.goRight(4, True)
        held = doc.createInstance("com.sun.star.text." + service)
        header.insertTextContent(middle, held, True)
        res = _set(doc, ctx, "header", "<p>New</p>")
        assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", res
        assert "'Fr'" in res["message"], res
        assert header.getString() == "Hello world"
        assert _shape_names(doc) == ["Fr"]
        assert held.getAnchor() is not None
        # Without the frame the same write goes through. A content control whose inner text
        # survived is kept, so reset the header before the next service inserts on the same span.
        doc.getTextFrames().getByName("Fr").dispose()
        del held
        assert _set(doc, ctx, "header", "<p>Hello world</p>")["status"] == "ok"
        header.setString("Hello world")
        _add_frame(doc, header, header.getStart(), "Fr", AT_PARAGRAPH)


@native_test
@with_native_doc("writer", reuse=False)
def test_refused_header_write_keeps_undo_and_auto_height_uno(ctx, doc):
    """auto_height reaches the page style only after the content write succeeds."""
    assert _set(doc, ctx, "header", "<p>Old</p>")["status"] == "ok"
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsDynamicHeight", True)
    style.setPropertyValue("HeaderDynamicSpacing", False)
    header = _region_text(doc, "header")
    frame = _add_frame(doc, header, header.getEnd(), "Inline", AS_CHARACTER)
    body = doc.getText()
    body.insertString(body.getEnd(), "body edit", False)
    before = undo_titles(doc)
    assert before

    res = _set(doc, ctx, "header", "<p>New</p>", auto_height=False)
    assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", res
    assert undo_titles(doc) == before
    assert style.getPropertyValue("HeaderIsDynamicHeight") is True
    assert style.getPropertyValue("HeaderDynamicSpacing") is False

    frame.dispose()
    res = _set(doc, ctx, "header", "<p>New</p>", auto_height=False)
    assert res["status"] == "ok", res
    assert header.getString() == "New"
    assert style.getPropertyValue("HeaderIsDynamicHeight") is False
    assert style.getPropertyValue("HeaderDynamicSpacing") is False
    assert res.get("warning") == i18n._(PAGE_STYLE_UNDO_CLEARED_WARNING), res


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_clears_text_after_leading_section_uno(ctx, doc):
    """A header that starts with a section still loses the old lines after a rewrite, and keeps the frame."""
    assert _set(doc, ctx, "header", "<p>Sec line</p><p>Old A</p><p>Old B</p>")["status"] == "ok"
    header = _region_text(doc, "header")
    _add_frame(doc, header, header.getEnd(), "Fr", AT_PARAGRAPH)
    sec_cur = header.createTextCursor()
    sec_cur.gotoStart(False)
    sec_cur.gotoEndOfParagraph(True)
    sec = doc.createInstance("com.sun.star.text.TextSection")
    sec.setName("LeadSec")
    header.insertTextContent(sec_cur, sec, True)
    res = _set(doc, ctx, "header", "<p>New</p>")
    assert res["status"] == "ok", res
    text = header.getString()
    assert "New" in text, repr(text)
    assert "Old A" not in text and "Old B" not in text and "Sec line" not in text, repr(text)
    assert _shape_names(doc) == ["Fr"], _shape_names(doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_clears_fieldmark_beside_watermark_uno(ctx, doc):
    assert _set(doc, ctx, "header", "<p>Hello </p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    names = _shape_names(doc)
    header = _region_text(doc, "header")
    insert_form_field(doc, header.getEnd(), "formtext")
    assert "Goods" in header.getString()
    res = _set(doc, ctx, "header", "<p>New</p>")
    assert res["status"] == "ok", res
    assert header.getString() == "New"
    assert len(list(iter_elements(header.createEnumeration()))) == 1
    assert _shape_names(doc) == names


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_warns_when_a_frame_changes_paragraph_uno(ctx, doc):
    """Only shapes positioned from their anchor are named: the watermark is placed on the page."""
    assert _set(doc, ctx, "header", "<p>One</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    header = _region_text(doc, "header")
    _add_frame(doc, header, header.getStart(), "Fr", AT_PARAGRAPH)
    assert "warnings" not in _set(doc, ctx, "header", "<p>Same</p>")
    res = _set(doc, ctx, "header", "<p>One</p><p>Two</p>")
    assert res["status"] == "ok" and "warnings" not in res, res
    header = _region_text(doc, "header")
    frame = doc.getTextFrames().getByName("Fr")
    first = next(iter_elements(header.createEnumeration()))
    assert header.compareRegionStarts(first.getStart(), frame.getAnchor().getStart()) == 0

    # A frame that ends up below a new table moved too.
    assert _set(doc, ctx, "header", "<p>Solo</p>")["status"] == "ok"
    res = _set(doc, ctx, "header", "<table><tr><td>A</td></tr></table>")
    assert [w["code"] for w in res["warnings"]] == ["SHAPES_MOVED"], res

    # The paragraph added between two adjacent tables counts, so the same write again moves nothing.
    tables = "<table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table>"
    assert _set(doc, ctx, "header", tables)["status"] == "ok"
    res = _set(doc, ctx, "header", tables)
    assert res["status"] == "ok" and "warnings" not in res, res


@native_test
@with_native_doc("writer", reuse=False)
def test_blank_header_write_names_removed_shapes_uno(ctx, doc):
    """content='' still clears everything, so the header can be turned off, and says what went."""
    assert _set(doc, ctx, "header", "<p>Old</p>")["status"] == "ok"
    _set_watermark(doc, ctx)
    names = _shape_names(doc)
    res = _set(doc, ctx, "header", "")
    assert res["status"] == "ok", res
    removed = [w for w in res["warnings"] if w["code"] == "SHAPES_REMOVED"]
    assert len(removed) == 1 and names[0] in removed[0]["message"], res
    assert _shape_names(doc) == []


@native_test
@with_native_doc("writer", reuse=False)
def test_set_header_names_other_page_styles_in_use_uno(ctx, doc):
    text = doc.getText()
    text.setString("Cover")
    assert "note" not in _set(doc, ctx, "header", "<p>H</p>")
    cursor = text.createTextCursor()
    cursor.setPropertyValue("PageDescName", "First Page")
    text.insertControlCharacter(text.getEnd(), PARAGRAPH_BREAK, False)
    text.insertString(text.getEnd(), "Wide", False)
    text.createTextCursorByRange(text.getEnd()).setPropertyValue("PageDescName", "Landscape")
    res = PageSetHeaderFooterText().execute(
        writer_services_tool_context(doc, ctx), style="Landscape", region="header", content="<p>H</p>"
    )
    assert res["status"] == "ok", res
    assert "'First Page'" in res["note"] and "'Standard'" not in res["note"], res["note"]
    # Standard lays out no page here, so the write is on none of them.
    note = _set(doc, ctx, "header", "<p>H</p>")["note"]
    assert "'First Page'" in note and "'Landscape'" in note, note


def _header_tables(doc, region="header"):
    return [
        el
        for el in iter_elements(_region_text(doc, region).createEnumeration())
        if supports_service(el, "com.sun.star.text.TextTable")
    ]


def _sep_positions(tbl):
    return [int(sep.Position) for sep in (tbl.getPropertyValue("TableColumnSeparators") or ())]


def _first_table_metrics(doc, region="header"):
    """Read (Width, TableBorder2, sep positions) without keeping the SwXTextTable proxy alive across Undo/Redo."""
    tbl = _header_tables(doc, region)[0]
    return (
        int(tbl.getPropertyValue("Width")),
        tbl.getPropertyValue("TableBorder2"),
        _sep_positions(tbl),
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_rewrite_keeps_borders_width_and_columns_uno(ctx, doc):
    """Writing a header table's HTML back (unchanged or with another paragraph) keeps borders, width, columns, and look."""
    from plugin.framework.uno_context import uno_any

    res = _set(doc, ctx, "header", "<p>Company</p><table border='1'><tr><td>a</td><td>b</td></tr></table>")
    assert res["status"] == "ok", res
    before_width, before_border, before_seps = _first_table_metrics(doc)
    assert before_width < 5000, before_width
    assert before_border.TopLine.LineWidth > 0

    got = _get(doc, ctx, "header")
    assert got["status"] == "ok", got

    # 1. Unchanged write-back keeps Width, TableBorder2, and TableColumnSeparators exactly.
    res2 = _set(doc, ctx, "header", got["content"])
    assert res2["status"] == "ok", res2
    assert _first_table_metrics(doc) == (before_width, before_border, before_seps)

    # 2. Adding a paragraph keeps the table's look with no separator drift, and Undo/Redo round-trips it cleanly.
    res3 = _set(doc, ctx, "header", "<p>Tagline</p>" + got["content"])
    assert res3["status"] == "ok", res3
    assert _first_table_metrics(doc) == (before_width, before_border, before_seps)
    assert "Tagline" in _region_text(doc, "header").getString()

    doc.getUndoManager().undo()
    assert "Tagline" not in _region_text(doc, "header").getString()
    assert _first_table_metrics(doc) == (before_width, before_border, before_seps)
    doc.getUndoManager().redo()
    assert "Tagline" in _region_text(doc, "header").getString()
    assert _first_table_metrics(doc) == (before_width, before_border, before_seps)

    # 3. Letterhead table with bottom line, alignment, custom width, column split, margins, table & cell background, and custom name.
    header = _region_text(doc, "header")
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl, False)
    tbl.setName("Letterhead")
    tbl.setPropertyValue("HoriOrient", 2)  # CENTER
    tbl.setPropertyValue("Width", 12000)
    tbl.setPropertyValue("TopMargin", 200)
    tbl.setPropertyValue("BottomMargin", 300)
    tbl.setPropertyValue("BackColor", 0xF0F0F0)
    tbl.setPropertyValue("BackTransparent", False)
    seps = list(tbl.getPropertyValue("TableColumnSeparators"))
    seps[0].Position = 3000
    uno.invoke(tbl, "setPropertyValue", ("TableColumnSeparators", uno_any("[]com.sun.star.text.TableColumnSeparator", tuple(seps))))
    tb = tbl.getPropertyValue("TableBorder2")
    no_line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    no_line.LineStyle = 0x7FFF
    no_line.LineWidth = 0
    for attr in ("TopLine", "LeftLine", "RightLine", "HorizontalLine", "VerticalLine"):
        setattr(tb, attr, no_line)
    bottom_line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    bottom_line.Color = 0x1133AA
    bottom_line.OuterLineWidth = 53
    bottom_line.LineWidth = 53
    bottom_line.LineStyle = 0
    tb.BottomLine = bottom_line
    tbl.setPropertyValue("TableBorder2", tb)
    tbl.getCellByName("A1").setPropertyValue("BackColor", 0xDDEEFF)
    tbl.getCellByName("A1").setPropertyValue("BackTransparent", False)
    tbl.getCellByName("B2").setPropertyValue("WritingMode", 3)
    tbl.getCellByName("B2").setPropertyValue("IsProtected", True)
    tbl.getCellByName("A1").setString("Acme LLP")
    tbl.getCellByName("B1").setString("1 High St")
    tbl.getCellByName("A2").setString("555-0100")
    tbl.getCellByName("B2").setString("info@acme.test")

    lh_top = int(tbl.getPropertyValue("TopMargin"))
    lh_bottom = int(tbl.getPropertyValue("BottomMargin"))
    lh_border = tbl.getPropertyValue("TableBorder2")
    lh_seps = _sep_positions(tbl)
    got_lh = _get(doc, ctx, "header")
    assert got_lh["status"] == "ok", got_lh
    res_lh = _set(doc, ctx, "header", got_lh["content"].replace("555-0100", "555-0199"))
    assert res_lh["status"] == "ok", res_lh

    new_lh = _header_tables(doc)[0]
    assert new_lh.getName() == "Letterhead"
    assert new_lh.getCellByName("A2").getString() == "555-0199"
    assert int(new_lh.getPropertyValue("Width")) == 12000
    assert int(new_lh.getPropertyValue("HoriOrient")) == 2
    assert int(new_lh.getPropertyValue("TopMargin")) == lh_top and lh_top > 0
    assert int(new_lh.getPropertyValue("BottomMargin")) == lh_bottom and lh_bottom > 0
    assert int(new_lh.getPropertyValue("BackColor")) == 0xF0F0F0
    assert new_lh.getPropertyValue("BackTransparent") is False
    assert new_lh.getPropertyValue("TableBorder2") == lh_border
    assert _sep_positions(new_lh) == lh_seps
    assert int(new_lh.getCellByName("A1").getPropertyValue("BackColor")) == 0xDDEEFF
    assert int(new_lh.getCellByName("B2").getPropertyValue("WritingMode")) == 3
    assert new_lh.getCellByName("B2").getPropertyValue("IsProtected") is True

    # 4. Full-width three-column table keeps [3333, 6666] across repeated rewrites with zero drift.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    wide_tbl = doc.createInstance("com.sun.star.text.TextTable")
    wide_tbl.initialize(1, 3)
    header.insertTextContent(header.getStart(), wide_tbl, False)
    wide_tbl.setPropertyValue("BackColor", 0xF5F5F5)
    wide_tbl.setPropertyValue("BackTransparent", False)
    wide_seps = _sep_positions(wide_tbl)
    assert wide_seps == [3333, 6666], wide_seps
    for _idx in range(3):
        got_wide = _get(doc, ctx, "header")
        assert got_wide["status"] == "ok", got_wide
        assert _set(doc, ctx, "header", got_wide["content"])["status"] == "ok"
        assert _sep_positions(_header_tables(doc)[0]) == wide_seps


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_header_table_rewrite_honors_requested_html_look_and_alignment_uno(ctx, doc):
    """Explicit HTML look requests apply per property group while keeping the rest of the old table look."""

    def _border_line(width_hmm: int) -> object:
        ln = uno.createUnoStruct("com.sun.star.table.BorderLine2")
        ln.OuterLineWidth = width_hmm
        ln.LineWidth = width_hmm
        ln.LineStyle = 0
        return ln

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)

    # 1. bgcolor on a bordered table applies the red cell fill and keeps the bottom border.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    header = _region_text(doc, "header")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    header.insertTextContent(header.getStart(), tbl, False)
    tbl.getCellByName("A1").setPropertyValue("BottomBorder", _border_line(53))
    r_bg = _set(doc, ctx, "header", "<table><tr><td bgcolor='#ff0000'>xA1</td><td>xB1</td></tr></table>")
    assert r_bg["status"] == "ok", r_bg
    new_t = _header_tables(doc)[0]
    assert int(new_t.getCellByName("A1").getPropertyValue("BackColor")) == 0xFF0000
    assert int(new_t.getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) == 53

    # 2. width='50%' on a plain full-width table applies the requested relative width.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl2 = doc.createInstance("com.sun.star.text.TextTable")
    tbl2.initialize(1, 2)
    header.insertTextContent(header.getStart(), tbl2, False)
    full_width = int(tbl2.getPropertyValue("Width"))
    r_w = _set(doc, ctx, "header", "<table width='50%'><tr><td>xA1</td><td>xB1</td></tr></table>")
    assert r_w["status"] == "ok", r_w
    new_t2 = _header_tables(doc)[0]
    assert new_t2.getPropertyValue("IsWidthRelative") is True
    assert int(new_t2.getPropertyValue("RelativeWidth")) == 50
    assert int(new_t2.getPropertyValue("HoriOrient")) != 6
    assert int(new_t2.getPropertyValue("Width")) < full_width

    # 3. A 0.5 pt (18/100 mm) bordered 8 cm table keeps its borders and width when a cell gets align='center'.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl3 = doc.createInstance("com.sun.star.text.TextTable")
    tbl3.initialize(1, 2)
    header.insertTextContent(header.getStart(), tbl3, False)
    tbl3.setPropertyValue("HoriOrient", 3)
    tbl3.setPropertyValue("Width", 8000)
    thin = _border_line(18)
    for cname in ("A1", "B1"):
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl3.getCellByName(cname).setPropertyValue(bprop, thin)
    before_w3 = int(tbl3.getPropertyValue("Width"))
    r_align = _set(doc, ctx, "header", "<p>Co</p><table><tr><td>xA1</td><td align='center'>xB1</td></tr></table>")
    assert r_align["status"] == "ok", r_align
    new_t3 = _header_tables(doc)[0]
    assert int(new_t3.getPropertyValue("Width")) == before_w3
    for cname in ("A1", "B1"):
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            assert int(new_t3.getCellByName(cname).getPropertyValue(bprop).OuterLineWidth) == 18
    assert int(cell_paragraphs(new_t3.getCellByName("B1"))[0].getPropertyValue("ParaAdjust")) == 3

    # 4. border='1' on a plain borderless table still adds visible borders.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    assert _set(doc, ctx, "header", "<table><tr><td>a</td><td>b</td></tr></table>")["status"] == "ok"
    assert int(_header_tables(doc)[0].getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) == 0
    r_b = _set(doc, ctx, "header", "<table border='1'><tr><td>a</td><td>b</td></tr></table>")
    assert r_b["status"] == "ok", r_b
    new_t4 = _header_tables(doc)[0]
    assert int(new_t4.getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) > 0

    # 5. Right-aligned (1) and END-aligned (6, as from .docx) cells keep their raw ParaAdjust across write-back.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl5 = doc.createInstance("com.sun.star.text.TextTable")
    tbl5.initialize(1, 2)
    header.insertTextContent(header.getStart(), tbl5, False)
    tbl5.getCellByName("A1").setString("Right")
    tbl5.getCellByName("B1").setString("End")
    cell_paragraphs(tbl5.getCellByName("A1"))[0].setPropertyValue("ParaAdjust", 1)
    cell_paragraphs(tbl5.getCellByName("B1"))[0].setPropertyValue("ParaAdjust", 6)
    got5 = _get(doc, ctx, "header")
    assert got5["status"] == "ok", got5
    r5 = _set(doc, ctx, "header", got5["content"].replace("Right", "Right2"))
    assert r5["status"] == "ok", r5
    new_t5 = _header_tables(doc)[0]
    assert int(cell_paragraphs(new_t5.getCellByName("A1"))[0].getPropertyValue("ParaAdjust")) == 1
    assert int(cell_paragraphs(new_t5.getCellByName("B1"))[0].getPropertyValue("ParaAdjust")) == 6

    # 6. Boxing one cell keeps the letterhead line under the last row.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl6 = doc.createInstance("com.sun.star.text.TextTable")
    tbl6.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl6, False)
    for cname in tbl6.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl6.getCellByName(cname).setPropertyValue(bprop, _border_line(0))
    for cname in ("A2", "B2"):
        tbl6.getCellByName(cname).setPropertyValue("BottomBorder", _border_line(53))
    r6 = _set(
        doc,
        ctx,
        "header",
        "<table><tr><td style='border:1px solid #ff0000'>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
    )
    assert r6["status"] == "ok", r6
    new_t6 = _header_tables(doc)[0]
    for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
        assert int(new_t6.getCellByName("A1").getPropertyValue(bprop).OuterLineWidth) > 0
    for cname in ("A2", "B2"):
        assert int(new_t6.getCellByName(cname).getPropertyValue("BottomBorder").OuterLineWidth) == 53

    # 6b. Adding a bottom border to every cell of a 1x2 table keeps the old 53-wide top line.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl6b = doc.createInstance("com.sun.star.text.TextTable")
    tbl6b.initialize(1, 2)
    header.insertTextContent(header.getStart(), tbl6b, False)
    for cname in tbl6b.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl6b.getCellByName(cname).setPropertyValue(bprop, _border_line(0))
        tbl6b.getCellByName(cname).setPropertyValue("TopBorder", _border_line(53))
    r6b = _set(
        doc,
        ctx,
        "header",
        "<table><tr><td style='border-bottom:1px solid #000'>a</td>"
        "<td style='border-bottom:1px solid #000'>b</td></tr></table>",
    )
    assert r6b["status"] == "ok", r6b
    new_t6b = _header_tables(doc)[0]
    for cname in ("A1", "B1"):
        assert int(new_t6b.getCellByName(cname).getPropertyValue("TopBorder").OuterLineWidth) == 53
        assert int(new_t6b.getCellByName(cname).getPropertyValue("BottomBorder").OuterLineWidth) > 0

    # 6c. border-bottom on every cell of a 53-wide 2x2 grid clears row 2's opposing top
    #     so the new inner line is not hidden, while row 1's top and outer left stay 53.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl6c = doc.createInstance("com.sun.star.text.TextTable")
    tbl6c.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl6c, False)
    for cname in tbl6c.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl6c.getCellByName(cname).setPropertyValue(bprop, _border_line(53))
    r6c = _set(
        doc,
        ctx,
        "header",
        "<table>"
        "<tr><td style='border-bottom:1px solid #ff0000'>a</td><td style='border-bottom:1px solid #ff0000'>b</td></tr>"
        "<tr><td style='border-bottom:1px solid #ff0000'>c</td><td style='border-bottom:1px solid #ff0000'>d</td></tr>"
        "</table>",
    )
    assert r6c["status"] == "ok", r6c
    new_t6c = _header_tables(doc)[0]
    for cname in ("A2", "B2"):
        assert int(new_t6c.getCellByName(cname).getPropertyValue("TopBorder").OuterLineWidth) < 53
    for cname in ("A1", "B1"):
        assert int(new_t6c.getCellByName(cname).getPropertyValue("TopBorder").OuterLineWidth) == 53
        assert int(new_t6c.getCellByName(cname).getPropertyValue("BottomBorder").OuterLineWidth) > 0
        assert int(new_t6c.getCellByName(cname).getPropertyValue("BottomBorder").OuterLineWidth) < 53
    for cname in ("A1", "A2"):
        assert int(new_t6c.getCellByName(cname).getPropertyValue("LeftBorder").OuterLineWidth) == 53

    # 6d. A single-sided full red grid over a 53-wide 2x2 grid clears opposing inner edges so no 53 survives.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl6d = doc.createInstance("com.sun.star.text.TextTable")
    tbl6d.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl6d, False)
    for cname in tbl6d.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl6d.getCellByName(cname).setPropertyValue(bprop, _border_line(53))
    r6d = _set(
        doc,
        ctx,
        "header",
        "<table>"
        "<tr>"
        "<td style='border-left:1px solid #ff0000;border-top:1px solid #ff0000'>a</td>"
        "<td style='border-left:1px solid #ff0000;border-top:1px solid #ff0000;border-right:1px solid #ff0000'>b</td>"
        "</tr>"
        "<tr>"
        "<td style='border-left:1px solid #ff0000;border-top:1px solid #ff0000;border-bottom:1px solid #ff0000'>c</td>"
        "<td style='border-left:1px solid #ff0000;border-top:1px solid #ff0000;border-right:1px solid #ff0000;border-bottom:1px solid #ff0000'>d</td>"
        "</tr>"
        "</table>",
    )
    assert r6d["status"] == "ok", r6d
    new_t6d = _header_tables(doc)[0]
    for cname in new_t6d.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            assert int(new_t6d.getCellByName(cname).getPropertyValue(bprop).OuterLineWidth) < 53
    for cname in ("A2", "B2"):
        assert int(new_t6d.getCellByName(cname).getPropertyValue("TopBorder").OuterLineWidth) > 0
    for cname in ("B1", "B2"):
        assert int(new_t6d.getCellByName(cname).getPropertyValue("LeftBorder").OuterLineWidth) > 0

    # 6e. With separate borders, a new line under A1 keeps A2's own 53-wide top line.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl6e = doc.createInstance("com.sun.star.text.TextTable")
    tbl6e.initialize(2, 1)
    header.insertTextContent(header.getStart(), tbl6e, False)
    tbl6e.setPropertyValue("CollapsingBorders", False)
    for cname in tbl6e.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl6e.getCellByName(cname).setPropertyValue(bprop, _border_line(0))
    tbl6e.getCellByName("A2").setPropertyValue("TopBorder", _border_line(53))
    r6e = _set(
        doc,
        ctx,
        "header",
        "<table><tr><td style='border-bottom:1px solid #ff0000'>a</td></tr><tr><td>b</td></tr></table>",
    )
    assert r6e["status"] == "ok", r6e
    new_t6e = _header_tables(doc)[0]
    assert new_t6e.getPropertyValue("CollapsingBorders") is False
    assert int(new_t6e.getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) > 0
    assert int(new_t6e.getCellByName("A2").getPropertyValue("TopBorder").OuterLineWidth) == 53

    # 7. border='1' over a thick 53-wide grid replaces all old grid lines (no surviving 53 inner tops)
    #    and preserves TableTemplateName.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl7 = doc.createInstance("com.sun.star.text.TextTable")
    tbl7.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl7, False)
    tbl7.setPropertyValue("TableTemplateName", "Academic")
    for cname in tbl7.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            tbl7.getCellByName(cname).setPropertyValue(bprop, _border_line(53))
    r7 = _set(
        doc,
        ctx,
        "header",
        "<table border='1'><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
    )
    assert r7["status"] == "ok", r7
    new_t7 = _header_tables(doc)[0]
    assert new_t7.getPropertyValue("TableTemplateName") == "Academic"
    # LibreOffice stores a shared edge on the upper cell, so A2 and B2 TopBorder read 0.
    for cname in new_t7.getCellNames():
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            assert int(new_t7.getCellByName(cname).getPropertyValue(bprop).OuterLineWidth) < 53
    assert int(new_t7.getCellByName("A1").getPropertyValue("TopBorder").OuterLineWidth) > 0
    assert int(new_t7.getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) > 0
    assert int(new_t7.getCellByName("A1").getPropertyValue("RightBorder").OuterLineWidth) > 0

    # 8. Table centring, cell valign, and repeating <thead> are applied while keeping the rest of the look.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl8 = doc.createInstance("com.sun.star.text.TextTable")
    tbl8.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl8, False)
    tbl8.setPropertyValue("HoriOrient", 3)
    tbl8.setPropertyValue("Width", 8000)
    before_w8 = int(tbl8.getPropertyValue("Width"))
    tbl8.getCellByName("B1").setPropertyValue("BottomBorder", _border_line(53))
    r8 = _set(
        doc,
        ctx,
        "header",
        "<table align='center'><thead><tr><td valign='bottom'>a</td><td>b</td></tr></thead>"
        "<tbody><tr><td>c</td><td>d</td></tr></tbody></table>",
    )
    assert r8["status"] == "ok", r8
    new_t8 = _header_tables(doc)[0]
    assert int(new_t8.getPropertyValue("HoriOrient")) == 2
    assert int(new_t8.getPropertyValue("Width")) == before_w8
    assert int(new_t8.getPropertyValue("HeaderRowCount")) == 1
    assert int(new_t8.getCellByName("A1").getPropertyValue("VertOrient")) == 3
    assert int(new_t8.getCellByName("B1").getPropertyValue("BottomBorder").OuterLineWidth) == 53

    # 9. Table bgcolor clears old cell fills beneath it; row bgcolor clears only that row's old cell fills.
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    tbl9 = doc.createInstance("com.sun.star.text.TextTable")
    tbl9.initialize(2, 2)
    header.insertTextContent(header.getStart(), tbl9, False)
    for cname in tbl9.getCellNames():
        tbl9.getCellByName(cname).setPropertyValue("BackColor", 0x0000FF)
        tbl9.getCellByName(cname).setPropertyValue("BackTransparent", False)
    r9_row = _set(
        doc,
        ctx,
        "header",
        "<table><tr bgcolor='#00ff00'><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
    )
    assert r9_row["status"] == "ok", r9_row
    new_t9 = _header_tables(doc)[0]
    assert int(new_t9.getRows().getByIndex(0).getPropertyValue("BackColor")) == 0x00FF00
    assert int(new_t9.getCellByName("A1").getPropertyValue("BackColor")) == -1
    assert int(new_t9.getCellByName("B1").getPropertyValue("BackColor")) == -1
    assert int(new_t9.getCellByName("A2").getPropertyValue("BackColor")) == 0x0000FF
    assert int(new_t9.getCellByName("B2").getPropertyValue("BackColor")) == 0x0000FF

    r9_tbl = _set(
        doc,
        ctx,
        "header",
        "<table bgcolor='#00ff00'><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
    )
    assert r9_tbl["status"] == "ok", r9_tbl
    new_t9b = _header_tables(doc)[0]
    assert int(new_t9b.getPropertyValue("BackColor")) == 0x00FF00
    for cname in ("A1", "B1", "A2", "B2"):
        assert int(new_t9b.getCellByName(cname).getPropertyValue("BackColor")) == -1


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_header_table_cell_keeps_para_styles_when_para_count_changes_uno(ctx, doc):
    """Cell paragraph styles and alignment survive adding or removing paragraphs in a header table."""
    firm = ("Heading 1", 1)
    addr = ("Quotations", 3)
    cases = (
        ("1 High St", ("Acme", "1 High St", "555"), [firm, addr, addr]),
        ("1 High St", ("Acme Ltd", "2 High St", "555"), [firm, addr, addr]),
        ("1 High St", ("Est. 1990", "Acme", "1 High St"), [firm, firm, addr]),
        ("1 High St", ("1 High St",), [addr]),
        ("1 High St", ("Acme",), [firm]),
        ("Tel:\t555", ("Est. 1990", "Acme", "Tel:\t555"), [firm, firm, addr]),
        ("", ("Est. 1990", "Acme", ""), [firm, firm, addr]),
    )
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    for second_line, new_lines, expected in cases:
        assert _set(doc, ctx, "header", "")["status"] == "ok"
        header = _region_text(doc, "header")
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        header.insertTextContent(header.getStart(), tbl, False)
        cell = tbl.getCellByName("A1")
        cursor = cell.createTextCursor()
        cell.insertString(cursor, "Acme", False)
        cell.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        if second_line:
            cell.insertString(cursor, second_line, False)
        paras = cell_paragraphs(cell)
        assert len(paras) == 2
        for para, (style, adjust) in zip(paras, (firm, addr)):
            para.setPropertyValue("ParaStyleName", style)
            para.setPropertyValue("ParaAdjust", adjust)

        html = "<table><tr><td>" + "".join(f"<p>{line or '&nbsp;'}</p>" for line in new_lines) + "</td></tr></table>"
        res = _set(doc, ctx, "header", html)
        assert res["status"] == "ok", (second_line, new_lines, res)
        got_paras = cell_paragraphs(_header_tables(doc)[0].getCellByName("A1"))
        actual = [
            (str(p.getPropertyValue("ParaStyleName")), int(p.getPropertyValue("ParaAdjust")))
            for p in got_paras
        ]
        assert actual == expected, (second_line, new_lines, actual, expected)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_rewrite_refuses_shape_or_count_change_uno(ctx, doc):
    """Changing a formatted header table's shape or count, or rewriting nested/formula tables, refuses; content='' clears."""
    assert _set(doc, ctx, "header", "<p>Company</p><table border='1'><tr><td>a</td><td>b</td></tr></table>")["status"] == "ok"
    orig = _header_tables(doc)[0]
    orig_width = int(orig.getPropertyValue("Width"))
    orig_border = orig.getPropertyValue("TableBorder2")
    orig_seps = _sep_positions(orig)
    got = _get(doc, ctx, "header")["content"]

    for bad_html in (
        "<p>Company</p><table><tr><td>a</td><td>b</td><td>c</td></tr></table>",
        got + "<table><tr><td>extra</td></tr></table>",
        "<p>Only text</p>",
    ):
        res = _set(doc, ctx, "header", bad_html)
        assert res["status"] == "error" and res["code"] == "OBJECT_IN_REPLACE_RANGE", (bad_html, res)
        assert "table_manage_structure" in res["message"], res
        assert "page_replace_header_footer_text" in res["message"], res
        tables = _header_tables(doc)
        assert len(tables) == 1
        tbl = tables[0]
        assert tuple(tbl.getCellNames()) == ("A1", "B1")
        assert [tbl.getCellByName(c).getString() for c in ("A1", "B1")] == ["a", "b"]
        assert int(tbl.getPropertyValue("Width")) == orig_width
        assert tbl.getPropertyValue("TableBorder2") == orig_border
        assert _sep_positions(tbl) == orig_seps

    # Blank content still clears the region so the header can be disabled.
    cleared = _set(doc, ctx, "header", "")
    assert cleared["status"] == "ok", cleared
    assert _header_tables(doc) == []

    # Nested table refuses before clearing; content='' still clears.
    header = _region_text(doc, "header")
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(1, 2)
    header.insertTextContent(header.getStart(), outer, False)
    outer.setName("OuterTbl")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    outer.getCellByName("A1").insertTextContent(outer.getCellByName("A1").getStart(), inner, False)
    inner.setName("InnerTbl")
    got_nested = _get(doc, ctx, "header")["content"]
    res_nested = _set(doc, ctx, "header", got_nested)
    assert res_nested["status"] == "error" and res_nested["code"] == "OBJECT_IN_REPLACE_RANGE", res_nested
    assert "OuterTbl" in res_nested["message"] and "nested table" in res_nested["message"], res_nested
    assert doc.getTextTables().hasByName("InnerTbl")
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    assert _header_tables(doc) == []

    # Formula cell refuses before clearing; content='' still clears.
    ftbl = doc.createInstance("com.sun.star.text.TextTable")
    ftbl.initialize(1, 2)
    header.insertTextContent(header.getStart(), ftbl, False)
    ftbl.setName("CalcTbl")
    ftbl.getCellByName("A1").setValue(21)
    ftbl.getCellByName("B1").setFormula("<A1>*2")
    got_formula = _get(doc, ctx, "header")["content"]
    res_formula = _set(doc, ctx, "header", got_formula)
    assert res_formula["status"] == "error" and res_formula["code"] == "OBJECT_IN_REPLACE_RANGE", res_formula
    assert "CalcTbl" in res_formula["message"] and "value or formula" in res_formula["message"], res_formula
    assert _header_tables(doc)[0].getCellByName("B1").getFormula() == "<A1>*2"
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    assert _header_tables(doc) == []

    # Native 0.5 pt (18/100 mm) grid counts as bordered/formatted so adding a row refuses instead of wiping lines.
    thin_tbl = doc.createInstance("com.sun.star.text.TextTable")
    thin_tbl.initialize(1, 2)
    header.insertTextContent(header.getStart(), thin_tbl, False)
    thin_tbl.setPropertyValue("HoriOrient", 3)
    thin_tbl.setPropertyValue("Width", 8000)
    thin_line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    thin_line.OuterLineWidth = 18
    thin_line.LineWidth = 18
    thin_line.LineStyle = 0
    for cname in ("A1", "B1"):
        for bprop in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
            thin_tbl.getCellByName(cname).setPropertyValue(bprop, thin_line)
    res_thin = _set(
        doc,
        ctx,
        "header",
        "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
    )
    assert res_thin["status"] == "error" and res_thin["code"] == "OBJECT_IN_REPLACE_RANGE", res_thin
    assert len(_header_tables(doc)[0].getCellNames()) == 2
    assert int(_header_tables(doc)[0].getCellByName("A1").getPropertyValue("BottomBorder").OuterLineWidth) == 18
    assert _set(doc, ctx, "header", "")["status"] == "ok"
    assert _header_tables(doc) == []


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_align_left_right_keeps_table_uno(ctx, doc):
    """Rewriting an unformatted header table with align='left' or 'right' keeps the floating table."""
    for align in ("left", "right"):
        assert _set(doc, ctx, "header", "<table><tr><td>Old A</td><td>Old B</td></tr></table>")["status"] == "ok"
        res = _set(doc, ctx, "header", f'<table align="{align}"><tr><td>New A</td><td>New B</td></tr></table>')
        assert res["status"] == "ok", (align, res)
        tables = doc.getTextTables()
        assert tables.getCount() == 1, (align, list(tables.getElementNames()))
        tbl = tables.getByIndex(0)
        assert [tbl.getCellByName(c).getString() for c in ("A1", "B1")] == ["New A", "New B"], align
        assert doc.getTextFrames().getCount() == 1, align
        assert _set(doc, ctx, "header", "")["status"] == "ok"
        assert doc.getTextTables().getCount() == 0

    res = _set(doc, ctx, "header", '<p>Intro</p><table align="left"><tr><td>A</td></tr></table>')
    assert res["status"] == "ok", res
    assert _region_text(doc, "header").getString() == "Intro\n"
    assert doc.getTextTables().getCount() == 1
    assert doc.getTextFrames().getCount() == 1


def _header_portion_types(header):
    kinds = []
    for para in iter_elements(header.createEnumeration()):
        if supports_service(para, "com.sun.star.text.TextTable"):
            kinds.append("Table")
            continue
        enum = para.createEnumeration()
        while enum_has_more(enum):
            kinds.append(enum.nextElement().getPropertyValue("TextPortionType"))
    return kinds


def _walk_region_controls(text, keep_control):
    found = []

    def _walk(portion_enum, where):
        while enum_has_more(portion_enum):
            portion = portion_enum.nextElement()
            if portion.getPropertyValue("TextPortionType") != "ContentControl":
                continue
            control = portion.getPropertyValue("ContentControl")
            if control is None:
                continue
            alias = control.getPropertyValue("Alias")
            inner = control.getAnchor().getString()
            nested = control.createEnumeration()
            # Drop the control before the next portion: a live wrapper held across Undo/Redo
            # crashes LibreOffice on the next Alias read (CreateXContentControl).
            if keep_control:
                found.append((where, alias, inner, control))
            else:
                found.append((alias, inner))
                control = None
            _walk(nested, where)

    def _walk_para(para, where):
        _walk(para.createEnumeration(), where)

    for el in iter_elements(text.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            for cell_name in el.getCellNames():
                for para in cell_paragraphs(el.getCellByName(cell_name)):
                    _walk_para(para, cell_name)
        elif supports_service(el, "com.sun.star.text.Paragraph"):
            _walk_para(el, "")
    return found


def _region_controls(text):
    return _walk_region_controls(text, True)


def _control_alias_inners(text):
    return _walk_region_controls(text, False)


def _control_props(control):
    info = control.getPropertySetInfo()
    values = {}
    for prop in info.getProperties():
        if prop.Attributes & PROPERTY_READONLY:
            continue
        value = control.getPropertyValue(prop.Name)
        if prop.Name == "ListItems":
            value = tuple(
                tuple((item.Name, item.Value) for item in entry)
                for entry in (value or ())
            )
        values[prop.Name] = value
    return values


def _shape_by_name(doc, name):
    return next(
        doc.getDrawPage().getByIndex(i)
        for i in range(doc.getDrawPage().getCount())
        if doc.getDrawPage().getByIndex(i).getName() == name
    )


_ORIENT_PROPS = (
    "HoriOrient", "HoriOrientRelation", "HoriOrientPosition",
    "VertOrient", "VertOrientRelation", "VertOrientPosition",
)


def _shape_orient(shape):
    return {name: shape.getPropertyValue(name) for name in _ORIENT_PROPS}


def _shape_anchor_pos(doc, header, name):
    live = _shape_by_name(doc, name)
    paras = [el for el in iter_elements(header.createEnumeration())]
    para_idx = max(
        i for i, el in enumerate(paras) if header.compareRegionStarts(el.getStart(), live.getAnchor().getStart()) >= 0
    )
    cur = header.createTextCursorByRange(paras[para_idx].getStart())
    cur.gotoRange(live.getAnchor().getStart(), True)
    return para_idx, len(cur.getString())


def _insert_user_field(doc, text, name, content):
    master = doc.createInstance("com.sun.star.text.fieldmaster.User")
    master.setPropertyValue("Name", name)
    master.setPropertyValue("Content", content)
    field = doc.createInstance("com.sun.star.text.textfield.User")
    field.attachTextFieldMaster(master)
    text.insertTextContent(text.getEnd(), field, False)
    return field


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_content_control_uno(ctx, doc):
    """A header content control the HTML does not mention is wrapped again after the write."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    header.insertTextContent(header.getEnd(), doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    header.insertString(header.getEnd(), " Letterhead", False)
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getEnd())
    cur.goLeft(len("Letterhead"), True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Head")
    header.insertTextContent(cur, control, True)
    before_plain = _control_props(control)
    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "2026-12-28", False)
    date_para = list(iter_elements(header.createEnumeration()))[-1]
    date_cur = header.createTextCursorByRange(date_para.getStart())
    date_cur.gotoEndOfParagraph(True)
    date_control = doc.createInstance("com.sun.star.text.ContentControl")
    date_control.setPropertyValue("Alias", "When")
    date_control.setPropertyValue("Date", True)
    date_control.setPropertyValue("DateFormat", "YYYY-MM-DD")
    date_control.setPropertyValue("DateLanguage", "en-US")
    header.insertTextContent(date_cur, date_control, True)
    before_date = _control_props(date_control)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    controls = _region_controls(header)
    assert [(alias, inner) for _where, alias, inner, _ctrl in controls] == [
        ("Head", "Letterhead"), ("When", "2026-12-28"),
    ], controls
    by_alias = {alias: ctrl for _where, alias, _inner, ctrl in controls}
    assert _control_props(by_alias["Head"]) == before_plain, (_control_props(by_alias["Head"]), before_plain)
    assert _control_props(by_alias["When"]) == before_date, (_control_props(by_alias["When"]), before_date)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_styleref_uno(ctx, doc):
    """A STYLEREF GetReference whose shown heading survived the write is put back as a live field."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    body = doc.getText()
    body.setString("Chapter Title")
    next(iter_elements(body.createEnumeration())).setPropertyValue("ParaStyleName", "Heading 1")
    ref = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref.setPropertyValue("ReferenceFieldSource", REF_STYLE)
    ref.setPropertyValue("SourceName", "Heading 1")
    ref.setPropertyValue("ReferenceFieldFlags", 1)
    header.insertTextContent(header.getStart(), ref, False)
    doc.getTextFields().refresh()
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    field = next(
        portion.getPropertyValue("TextField")
        for para in iter_elements(header.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    )
    assert field.getPropertyValue("ReferenceFieldFlags") == 1, field.getPropertyValue("ReferenceFieldFlags")
    assert not any(w.get("code") == "FIELD_NOT_RESTORED" for w in (res.get("warnings") or [])), res


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_writeback_keeps_seven_point_field_and_blank_line_uno(ctx, doc):
    """A 7pt page-number field and a 7pt blank last line stay 7pt after an identity footer write."""
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Pg ")
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer.insertTextContent(footer.getEnd(), field, False)
    run = footer.createTextCursorByRange(field.getAnchor())
    run.setPropertyValue("CharHeight", 7.0)
    footer.insertString(footer.getEnd(), " tail", False)
    tail = footer.createTextCursorByRange(footer.getEnd())
    tail.goLeft(5, True)
    tail.setPropertyValue("CharHeight", 7.0)
    footer.insertControlCharacter(footer.getEnd(), PARAGRAPH_BREAK, False)
    last = list(iter_elements(footer.createEnumeration()))[-1]
    last.setPropertyValue("CharHeight", 7.0)
    got = _get(doc, ctx, "footer")
    res = _set(doc, ctx, "footer", got["content"])
    assert res["status"] == "ok", res
    footer = style.getPropertyValue("FooterText")
    field_heights = [
        float(portion.getPropertyValue("CharHeight"))
        for para in iter_elements(footer.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    ]
    paras = list(iter_elements(footer.createEnumeration()))
    assert field_heights == [7.0], field_heights
    assert float(paras[-1].getPropertyValue("CharHeight")) == 7.0, paras[-1].getPropertyValue("CharHeight")


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_identity_write_keeps_space_after_styled_field_and_para_size_uno(ctx, doc):
    """A footer identity write keeps an ordinary space after a styled field and a 7pt last paragraph at 7pt."""
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("Pg ")
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    footer.insertTextContent(footer.getEnd(), field, False)
    footer.createTextCursorByRange(field.getAnchor()).setPropertyValue("CharHeight", 7.0)
    footer.insertString(footer.getEnd(), " tail", False)
    tail = footer.createTextCursorByRange(footer.getEnd())
    tail.goLeft(5, True)
    tail.setPropertyValue("CharHeight", 7.0)
    footer.insertControlCharacter(footer.getEnd(), PARAGRAPH_BREAK, False)
    footer.insertString(footer.getEnd(), "Footer", False)
    paras = list(iter_elements(footer.createEnumeration()))
    paras[-1].setPropertyValue("CharHeight", 7.0)
    got = _get(doc, ctx, "footer")
    res = _set(doc, ctx, "footer", got["content"])
    assert res["status"] == "ok", res
    paras = list(iter_elements(style.getPropertyValue("FooterText").createEnumeration()))
    assert paras[0].getString() == "Pg  tail", repr(paras[0].getString())
    assert float(paras[-1].getPropertyValue("CharHeight")) == 7.0, paras[-1].getPropertyValue("CharHeight")
    assert paras[-1].getPropertyState("CharHeight").value == "DIRECT_VALUE"


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_identity_write_keeps_space_after_styled_field_and_footer_para_size_uno(ctx, doc):
    """Identity writes keep space/NBSP after a styled field and keep 7pt footer/body paragraph size."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FooterIsOn", True)
    tctx = writer_services_tool_context(doc, ctx)

    def _fill_styled_field(xtext, sep=" "):
        xtext.setString("Pg ")
        next(iter_elements(xtext.createEnumeration())).setPropertyToDefault("CharHeight")
        field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
        xtext.insertTextContent(xtext.getEnd(), field, False)
        xtext.createTextCursorByRange(field.getAnchor()).setPropertyValue("CharHeight", 7.0)
        xtext.insertString(xtext.getEnd(), sep + "tail", False)
        tail = xtext.createTextCursorByRange(xtext.getEnd())
        tail.goLeft(5, True)
        tail.setPropertyValue("CharHeight", 7.0)

    def _fill_para_7pt(xtext):
        xtext.setString("Pg ")
        field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
        xtext.insertTextContent(xtext.getEnd(), field, False)
        xtext.insertString(xtext.getEnd(), " tail", False)
        next(iter_elements(xtext.createEnumeration())).setPropertyValue("CharHeight", 7.0)

    for recording in (False, True):
        # Ordinary space after a styled field stays an ASCII space; 7pt footer/body paragraphs stay 7pt.
        doc.setPropertyValue("RecordChanges", False)
        _fill_styled_field(style.getPropertyValue("HeaderText"), " ")
        _fill_styled_field(doc.getText(), " ")
        _fill_para_7pt(style.getPropertyValue("FooterText"))
        doc.setPropertyValue("RecordChanges", recording)

        got_h = _get(doc, ctx, "header")
        res_h = _set(doc, ctx, "header", got_h["content"])
        assert res_h["status"] == "ok", res_h
        header_p0 = next(iter_elements(style.getPropertyValue("HeaderText").createEnumeration()))
        assert header_p0.getString() == "Pg  tail", (recording, repr(header_p0.getString()))

        got_b = GetDocumentContent().execute(tctx)
        res_b = ApplyDocumentContent().execute(tctx, target="full_document", content=got_b["content"])
        assert res_b["status"] == "ok", res_b
        body_p0 = next(iter_elements(doc.getText().createEnumeration()))
        assert body_p0.getString() == "Pg  tail", (recording, repr(body_p0.getString()))

        got_f = _get(doc, ctx, "footer")
        res_f = _set(doc, ctx, "footer", got_f["content"])
        assert res_f["status"] == "ok", res_f
        footer_p0 = next(iter_elements(style.getPropertyValue("FooterText").createEnumeration()))
        assert float(footer_p0.getPropertyValue("CharHeight")) == 7.0, (
            recording, footer_p0.getPropertyValue("CharHeight"),
        )
        assert footer_p0.getPropertyState("CharHeight").value == "DIRECT_VALUE"

        # 7pt body paragraph keeps paragraph-level 7pt on a full_document identity write.
        doc.setPropertyValue("RecordChanges", False)
        _fill_para_7pt(doc.getText())
        doc.setPropertyValue("RecordChanges", recording)
        got_b7 = GetDocumentContent().execute(tctx)
        res_b7 = ApplyDocumentContent().execute(tctx, target="full_document", content=got_b7["content"])
        assert res_b7["status"] == "ok", res_b7
        body_7pt_p0 = next(iter_elements(doc.getText().createEnumeration()))
        assert float(body_7pt_p0.getPropertyValue("CharHeight")) == 7.0, (
            recording, body_7pt_p0.getPropertyValue("CharHeight"),
        )
        assert body_7pt_p0.getPropertyState("CharHeight").value == "DIRECT_VALUE"

        # A real U+00A0 after a styled field survives an identity write in header and body.
        doc.setPropertyValue("RecordChanges", False)
        _fill_styled_field(style.getPropertyValue("HeaderText"), "\xa0")
        _fill_styled_field(doc.getText(), "\xa0")
        doc.setPropertyValue("RecordChanges", recording)

        got_hn = _get(doc, ctx, "header")
        res_hn = _set(doc, ctx, "header", got_hn["content"])
        assert res_hn["status"] == "ok", res_hn
        header_pn = next(iter_elements(style.getPropertyValue("HeaderText").createEnumeration()))
        assert header_pn.getString() == "Pg \xa0tail", (recording, repr(header_pn.getString()))

        got_bn = GetDocumentContent().execute(tctx)
        res_bn = ApplyDocumentContent().execute(tctx, target="full_document", content=got_bn["content"])
        assert res_bn["status"] == "ok", res_bn
        body_pn = next(iter_elements(doc.getText().createEnumeration()))
        assert body_pn.getString() == "Pg \xa0tail", (recording, repr(body_pn.getString()))


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_writeback_clears_imported_cell_margin_uno(ctx, doc):
    """A header table write does not leave the HTML import's 499 bottom margin on cell paragraphs."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    header.insertTextContent(header.getStart(), table, False)
    table.getCellByName("A1").setString("Cell")
    cell_para = next(iter_elements(table.getCellByName("A1").createEnumeration()))
    before = int(cell_para.getPropertyValue("ParaBottomMargin"))
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    table = next(el for el in iter_elements(header.createEnumeration()) if supports_service(el, "com.sun.star.text.TextTable"))
    cell_para = next(iter_elements(table.getCellByName("A1").createEnumeration()))
    assert int(cell_para.getPropertyValue("ParaBottomMargin")) == before, (
        before, cell_para.getPropertyValue("ParaBottomMargin"),
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_restores_shape_anchors_uno(ctx, doc):
    """A drawing shape and a text frame keep their anchor and alignment after write, Undo, and Redo."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Letterhead line")
    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "Second", False)
    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "Third", False)
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setSize(Size(2000, 800))
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getStart(), shape, False)
    shape.setName("Logo")
    shape.setPropertyValue("HoriOrient", 2)
    shape.setPropertyValue("HoriOrientRelation", 1)
    frame = _add_frame(doc, header, header.getStart(), "Box", AT_PARAGRAPH)
    frame.setPropertyValue("HoriOrient", 1)
    frame.setPropertyValue("HoriOrientRelation", 1)
    before = {name: (_shape_anchor_pos(doc, header, name), _shape_orient(_shape_by_name(doc, name))) for name in ("Logo", "Box")}
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")

    def _now():
        return {name: (_shape_anchor_pos(doc, header, name), _shape_orient(_shape_by_name(doc, name))) for name in ("Logo", "Box")}

    assert _now() == before, (_now(), before)
    assert not any(w.get("code") == "SHAPES_MOVED" for w in (res.get("warnings") or [])), res
    doc.getUndoManager().undo()
    header = _region_text(doc, "header")
    assert _now() == before, (_now(), before)
    doc.getUndoManager().redo()
    header = _region_text(doc, "header")
    assert _now() == before, (_now(), before)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_rewrite_follows_surviving_paragraph_text_uno(ctx, doc):
    """A drawing shape and a text frame on Hdr2 follow Hdr2 when a line is prepended, and warn when Hdr2 is deleted."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)

    def _reset_header():
        dp = doc.getDrawPage()
        for idx in range(dp.getCount() - 1, -1, -1):
            dp.getByIndex(idx).dispose()
        header = style.getPropertyValue("HeaderText")
        header.setString("Hdr1")
        for line in ("Hdr2", "Hdr3"):
            header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
            header.insertString(header.getEnd(), line, False)
        return header

    for kind, name in (("shape", "BoxShape"), ("frame", "BoxFrame")):
        header = _reset_header()
        paras = list(iter_elements(header.createEnumeration()))
        if kind == "shape":
            obj = doc.createInstance("com.sun.star.drawing.CustomShape")
            obj.setSize(Size(3000, 1200))
            obj.setPropertyValue("AnchorType", AT_PARAGRAPH)
            header.insertTextContent(paras[1].getStart(), obj, False)
            obj.setName(name)
            obj.setString("Box text")
        else:
            _add_frame(doc, header, paras[1].getStart(), name, AT_PARAGRAPH)

        # Prepending a header line keeps the object on Hdr2 (now index 2) with no warning.
        res = _set(doc, ctx, "header", "<p>NEW hdr</p><p>Hdr1</p><p>Hdr2</p><p>Hdr3</p>")
        assert res["status"] == "ok", (kind, res)
        assert not any(w.get("code") == "SHAPES_MOVED" for w in (res.get("warnings") or [])), (kind, res)
        header = _region_text(doc, "header")
        assert _shape_anchor_pos(doc, header, name)[0] == 2, (kind, _shape_anchor_pos(doc, header, name))

        doc.getUndoManager().undo()
        header = _region_text(doc, "header")
        assert _shape_anchor_pos(doc, header, name)[0] == 1, (kind, "undo")
        doc.getUndoManager().redo()
        header = _region_text(doc, "header")
        assert _shape_anchor_pos(doc, header, name)[0] == 2, (kind, "redo")

        # Deleting the host line while other lines survive keeps the old index (2, not the last line 3) and reports SHAPES_MOVED.
        res = _set(doc, ctx, "header", "<p>NEW hdr</p><p>Hdr1</p><p>Hdr3</p><p>Hdr4</p>")
        assert res["status"] == "ok", (kind, res)
        assert [w["code"] for w in res.get("warnings", []) if w.get("code") == "SHAPES_MOVED"] == ["SHAPES_MOVED"], (kind, res)
        pos = _shape_anchor_pos(doc, _region_text(doc, "header"), name)
        assert pos[0] == 2, (kind, pos)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_user_field_grab_bag_uno(ctx, doc):
    """A User field whose run carries a grab bag and a character style survives an identity header write."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Ref ")
    field = _insert_user_field(doc, header, "Client", "Acme")
    header.insertString(header.getEnd(), ", tail", False)
    run = header.createTextCursorByRange(field.getAnchor())
    run.setPropertyValue("CharHeight", 7.0)
    run.setPropertyValue("CharStyleName", "Emphasis")
    # Writer rejects an untyped grab-bag sequence; PyUNO also rejects uno.Any
    # outside uno.invoke.
    uno.invoke(
        run,
        "setPropertyValue",
        (
            "CharInteropGrabBag",
            uno.Any(
                "[]com.sun.star.beans.PropertyValue",
                (PropertyValue(Name="CharThemeColor", Value="accent1"),),
            ),
        ),
    )
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    portion = next(
        portion
        for para in iter_elements(header.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    )
    assert float(portion.getPropertyValue("CharHeight")) == 7.0
    assert portion.getPropertyValue("CharStyleName") == "Emphasis"
    bag = portion.getPropertyValue("CharInteropGrabBag")
    assert any(item.Name == "CharThemeColor" and item.Value == "accent1" for item in bag), bag


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_header_writeback_places_content_controls_by_position_uno(ctx, doc):
    """Content controls stay on the same span when inner text repeats, a field precedes them, two share a line, a table cell holds the same text, or controls nest."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)

    def _identity():
        got = _get(doc, ctx, "header")
        res = _set(doc, ctx, "header", got["content"])
        assert res["status"] == "ok", res
        return _region_text(doc, "header")

    header = style.getPropertyValue("HeaderText")
    header.setString("Rev 1 of 1")
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getEnd())
    cur.goLeft(1, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Total")
    header.insertTextContent(cur, control, True)
    header = _identity()
    assert [(alias, inner) for _w, alias, inner, _c in _region_controls(header)] == [("Total", "1")]
    para = next(iter_elements(header.createEnumeration()))
    text = para.getString()
    assert text == "Rev 1 of 1", text
    wrapped = [
        control.getAnchor().getString()
        for _w, _a, _i, control in _region_controls(header)
    ]
    assert wrapped == ["1"]
    # The first "1" is earlier in the line; the control must stay on the last one.
    start = header.createTextCursorByRange(para.getStart())
    start.goRight(4, True)
    assert start.getString() == "Rev ", start.getString()

    header = style.getPropertyValue("HeaderText")
    header.setString("")
    _insert_user_field(doc, header, "Title", "Master Services Agreement")
    header.insertString(header.getEnd(), " - ", False)
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getEnd())
    header.insertString(header.getEnd(), "Acme Corp", False)
    cur = header.createTextCursorByRange(header.getEnd())
    cur.goLeft(9, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Client")
    header.insertTextContent(cur, control, True)
    header = _identity()
    assert [(alias, inner) for _w, alias, inner, _c in _region_controls(header)] == [("Client", "Acme Corp")]

    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme Matter: 1234")
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getStart())
    cur.goRight(8, False)
    cur.goRight(4, True)
    first = doc.createInstance("com.sun.star.text.ContentControl")
    first.setPropertyValue("Alias", "Client")
    header.insertTextContent(cur, first, True)
    para = next(iter_elements(header.createEnumeration()))
    joined_end = header.createTextCursorByRange(para.getEnd())
    joined_end.goLeft(4, True)
    second = doc.createInstance("com.sun.star.text.ContentControl")
    second.setPropertyValue("Alias", "Matter")
    header.insertTextContent(joined_end, second, True)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    assert _control_alias_inners(header) == [("Matter", "1234")]
    assert any(
        w.get("code") == "CONTROL_NOT_RESTORED" and "Client" in w.get("message", "")
        for w in (res.get("warnings") or [])
    ), res

    header = style.getPropertyValue("HeaderText")
    header.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    header.insertTextContent(header.getStart(), table, False)
    table.getCellByName("A1").setString("Acme")
    cell = table.getCellByName("B1")
    cell.setString("Client: Acme")
    para = next(iter_elements(cell.createEnumeration()))
    cur = cell.createTextCursorByRange(para.getEnd())
    cur.goLeft(4, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Client")
    cell.insertTextContent(cur, control, True)
    header = _identity()
    assert [(where, alias, inner) for where, alias, inner, _c in _region_controls(header)] == [
        ("B1", "Client", "Acme"),
    ]

    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme Corp")
    para = next(iter_elements(header.createEnumeration()))
    inner_cur = header.createTextCursorByRange(para.getEnd())
    inner_cur.goLeft(4, True)
    inner = doc.createInstance("com.sun.star.text.ContentControl")
    inner.setPropertyValue("Alias", "Inner")
    header.insertTextContent(inner_cur, inner, True)
    para = next(iter_elements(header.createEnumeration()))
    outer_cur = header.createTextCursorByRange(para.getStart())
    outer_cur.goRight(len("Client: "), False)
    outer_cur.gotoEndOfParagraph(True)
    outer = doc.createInstance("com.sun.star.text.ContentControl")
    outer.setPropertyValue("Alias", "Outer")
    header.insertTextContent(outer_cur, outer, True)
    del inner, outer
    before_text = header.getString()
    before_spans = _control_alias_inners(header)
    header = _identity()
    assert set(_control_alias_inners(header)) == {("Outer", "Acme Corp"), ("Inner", "Corp")}
    um = doc.getUndoManager()
    um.undo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert set(_control_alias_inners(header)) == set(before_spans)
    um.redo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert set(_control_alias_inners(header)) == {("Outer", "Acme Corp"), ("Inner", "Corp")}
    um.undo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert set(_control_alias_inners(header)) == set(before_spans)
    um.redo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert set(_control_alias_inners(header)) == {("Outer", "Acme Corp"), ("Inner", "Corp")}

    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme Corp")
    para = next(iter_elements(header.createEnumeration()))
    inner_cur = header.createTextCursorByRange(para.getStart())
    inner_cur.goRight(len("Client: "), False)
    inner_cur.goRight(4, True)
    inner = doc.createInstance("com.sun.star.text.ContentControl")
    inner.setPropertyValue("Alias", "Inner")
    header.insertTextContent(inner_cur, inner, True)
    para = next(iter_elements(header.createEnumeration()))
    outer_cur = header.createTextCursorByRange(para.getStart())
    outer_cur.goRight(len("Client: "), False)
    outer_cur.gotoEndOfParagraph(True)
    outer = doc.createInstance("com.sun.star.text.ContentControl")
    outer.setPropertyValue("Alias", "Outer")
    header.insertTextContent(outer_cur, outer, True)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    assert _control_alias_inners(header) == [("Outer", "Acme Corp")]
    assert any(
        w.get("code") == "CONTROL_NOT_RESTORED" and "Inner" in w.get("message", "")
        for w in (res.get("warnings") or [])
    ), res


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_drops_control_followed_by_text_uno(ctx, doc):
    """A control with text after it is named and dropped; a control that ends its paragraph stays. Undo and Redo keep the header text."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme")
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getEnd())
    cur.goLeft(4, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Client")
    header.insertTextContent(cur, control, True)
    header.insertString(header.getEnd(), " end", False)
    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    header.insertString(header.getEnd(), "Matter: 1234", False)
    last = list(iter_elements(header.createEnumeration()))[-1]
    matter_cur = header.createTextCursorByRange(last.getEnd())
    matter_cur.goLeft(4, True)
    matter = doc.createInstance("com.sun.star.text.ContentControl")
    matter.setPropertyValue("Alias", "Matter")
    header.insertTextContent(matter_cur, matter, True)
    del control, matter
    before_text = header.getString()
    before_spans = _control_alias_inners(header)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert _control_alias_inners(header) == [("Matter", "1234")]
    assert any(
        w.get("code") == "CONTROL_NOT_RESTORED" and "Client" in w.get("message", "")
        for w in (res.get("warnings") or [])
    ), res
    um = doc.getUndoManager()
    um.undo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert _control_alias_inners(header) == before_spans
    um.redo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert _control_alias_inners(header) == [("Matter", "1234")]
    um.undo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert _control_alias_inners(header) == before_spans
    um.redo()
    header = _region_text(doc, "header")
    assert header.getString() == before_text, header.getString()
    assert _control_alias_inners(header) == [("Matter", "1234")]


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_drops_empty_control_uno(ctx, doc):
    """An empty content control is named in CONTROL_NOT_RESTORED and is not put back."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme")
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Empty")
    header.insertTextContent(header.getEnd(), control, False)
    del control
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    assert any(
        w.get("code") == "CONTROL_NOT_RESTORED" and "Empty" in w.get("message", "")
        for w in (res.get("warnings") or [])
    ), res
    assert _control_alias_inners(header) == []


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_dropdown_control_properties_uno(ctx, doc):
    """A locked dropdown bound to custom XML keeps its writable properties, including two list items."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Status: Open")
    para = next(iter_elements(header.createEnumeration()))
    cur = header.createTextCursorByRange(para.getStart())
    cur.goRight(8, False)
    cur.goRight(4, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    header.insertTextContent(cur, control, True)
    items = (
        (PropertyValue(Name="DisplayText", Value="Open"), PropertyValue(Name="Value", Value="open")),
        (PropertyValue(Name="DisplayText", Value="Closed"), PropertyValue(Name="Value", Value="closed")),
    )
    uno.invoke(control, "setPropertyValue", ("ListItems", uno.Any("[][]com.sun.star.beans.PropertyValue", items)))
    control.setPropertyValue("DropDown", True)
    control.setPropertyValue("Alias", "Status")
    control.setPropertyValue("Tag", "st")
    control.setPropertyValue("Id", 4242)
    control.setPropertyValue("Lock", "sdtLocked")
    control.setPropertyValue("DataBindingXpath", "/ns0:root/ns0:status")
    before = _control_props(control)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    restored = _region_controls(header)
    assert len(restored) == 1, restored
    assert _control_props(restored[0][3]) == before, (_control_props(restored[0][3]), before)
    assert len(before["ListItems"]) == 2, before["ListItems"]


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_footer_table_writeback_keeps_trailing_blank_line_size_uno(ctx, doc):
    """A 7pt blank paragraph after a footer table stays 7pt after an identity write."""
    style, _name = _style(doc)
    style.setPropertyValue("FooterIsOn", True)
    footer = style.getPropertyValue("FooterText")
    footer.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    footer.insertTextContent(footer.getStart(), table, False)
    cell = table.getCellByName("B1")
    cell.setString("Page ")
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    cell.insertTextContent(cell.getEnd(), field, False)
    run = cell.createTextCursorByRange(field.getAnchor())
    run.setPropertyValue("CharHeight", 7.0)
    last = list(iter_elements(footer.createEnumeration()))[-1]
    last.setPropertyValue("CharHeight", 7.0)
    got = _get(doc, ctx, "footer")
    res = _set(doc, ctx, "footer", got["content"])
    assert res["status"] == "ok", res
    footer = style.getPropertyValue("FooterText")
    last = list(iter_elements(footer.createEnumeration()))[-1]
    assert float(last.getPropertyValue("CharHeight")) == 7.0, last.getPropertyValue("CharHeight")


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_writeback_restores_cell_user_field_uno(ctx, doc):
    """A User field in a header table cell is put back after an identity write."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    header.insertTextContent(header.getStart(), table, False)
    table.getCellByName("A1").setString("Left")
    cell = table.getCellByName("B1")
    cell.setString("Ref ")
    _insert_user_field(doc, cell, "Client", "Acme")
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    table = next(el for el in iter_elements(header.createEnumeration()) if supports_service(el, "com.sun.star.text.TextTable"))
    kinds = [
        kind
        for para in cell_paragraphs(table.getCellByName("B1"))
        for _portion, kind in iter_portions(para.createEnumeration())
    ]
    assert "TextField" in kinds, kinds
    assert not any(w.get("code") == "FIELD_NOT_RESTORED" for w in (res.get("warnings") or [])), res


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_character_anchors_through_undo_redo_uno(ctx, doc):
    """An AT_CHARACTER drawing shape and text frame stay at paragraph 1 offset 7 through two Undo/Redo rounds."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)

    def _three_paragraphs():
        header = style.getPropertyValue("HeaderText")
        header.setString("First line")
        header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
        header.insertString(header.getEnd(), "Second line", False)
        header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
        header.insertString(header.getEnd(), "Third line", False)
        return header

    def _at_offset_7(header):
        para = list(iter_elements(header.createEnumeration()))[1]
        cur = header.createTextCursorByRange(para.getStart())
        cur.goRight(7, False)
        return cur

    def _check(name):
        header = _region_text(doc, "header")
        live = _shape_by_name(doc, name)
        assert live is not None
        assert _shape_anchor_pos(doc, header, name) == (1, 7), _shape_anchor_pos(doc, header, name)

    def _undo_redo_twice(name):
        um = doc.getUndoManager()
        _check(name)
        um.undo()
        _check(name)
        um.redo()
        _check(name)
        um.undo()
        _check(name)
        um.redo()
        _check(name)

    header = _three_paragraphs()
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    shape.setSize(Size(2000, 800))
    shape.setPropertyValue("AnchorType", AT_CHARACTER)
    header.insertTextContent(_at_offset_7(header), shape, False)
    shape.setName("Logo")
    assert _shape_anchor_pos(doc, header, "Logo") == (1, 7)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    _undo_redo_twice("Logo")

    header = _three_paragraphs()
    _add_frame(doc, header, _at_offset_7(header), "Box", AT_CHARACTER)
    assert _shape_anchor_pos(doc, header, "Box") == (1, 7)
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    _undo_redo_twice("Box")


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_field_takes_requested_formatting_uno(ctx, doc):
    """A User field takes the new HTML's 14 pt size and keeps a saved colour the HTML does not set."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Ref ")
    field = _insert_user_field(doc, header, "Client", "Acme")
    header.insertString(header.getEnd(), ", tail", False)
    run = header.createTextCursorByRange(field.getAnchor())
    run.setPropertyValue("CharHeight", 7.0)
    run.setPropertyValue("CharColor", 0x336699)
    res = _set(doc, ctx, "header", '<p>Ref <span style="font-size:14pt">Acme</span>, tail</p>')
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    portion = next(
        portion
        for para in iter_elements(header.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    )
    assert float(portion.getPropertyValue("CharHeight")) == 14.0, portion.getPropertyValue("CharHeight")
    assert int(portion.getPropertyValue("CharColor")) == 0x336699, portion.getPropertyValue("CharColor")


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_uninstalled_field_font_uno(ctx, doc):
    """An identity header write keeps a User field's uninstalled font name, family, and pitch."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Ref ")
    field = _insert_user_field(doc, header, "Client", "Acme")
    header.insertString(header.getEnd(), ", tail", False)
    run = header.createTextCursorByRange(field.getAnchor())
    run.setPropertyValue("CharFontName", "Foo Sans")
    portion = next(
        portion
        for para in iter_elements(header.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    )
    before_family = portion.getPropertyValue("CharFontFamily")
    before_pitch = portion.getPropertyValue("CharFontPitch")
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    portion = next(
        portion
        for para in iter_elements(header.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "TextField"
    )
    assert portion.getPropertyValue("CharFontName") == "Foo Sans", portion.getPropertyValue("CharFontName")
    assert portion.getPropertyValue("CharFontFamily") == before_family, (
        portion.getPropertyValue("CharFontFamily"), before_family,
    )
    assert portion.getPropertyValue("CharFontPitch") == before_pitch, (
        portion.getPropertyValue("CharFontPitch"), before_pitch,
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_keeps_nesting_of_equal_span_controls_uno(ctx, doc):
    """Two content controls that cover the same text keep Outer wrapping Inner after an identity write."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("Client: Acme")
    para = next(iter_elements(header.createEnumeration()))
    inner_cur = header.createTextCursorByRange(para.getEnd())
    inner_cur.goLeft(4, True)
    inner = doc.createInstance("com.sun.star.text.ContentControl")
    inner.setPropertyValue("Alias", "Inner")
    header.insertTextContent(inner_cur, inner, True)
    para = next(iter_elements(header.createEnumeration()))
    outer_cur = header.createTextCursorByRange(para.getStart())
    outer_cur.goRight(len("Client: "), False)
    outer_cur.gotoEndOfParagraph(True)
    outer = doc.createInstance("com.sun.star.text.ContentControl")
    outer.setPropertyValue("Alias", "Outer")
    header.insertTextContent(outer_cur, outer, True)
    del inner, outer
    header = _region_text(doc, "header")
    assert _control_alias_inners(header) == [("Outer", "Acme"), ("Inner", "Acme")]
    got = _get(doc, ctx, "header")
    res = _set(doc, ctx, "header", got["content"])
    assert res["status"] == "ok", res
    header = _region_text(doc, "header")
    assert _control_alias_inners(header) == [("Outer", "Acme"), ("Inner", "Acme")]


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_recorded_rewrite_keeps_struck_cell_margin_uno(ctx, doc):
    """A recorded header table rewrite leaves a direct 499 cell margin on the struck table for Reject All."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString("")
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    header.insertTextContent(header.getStart(), table, False)
    table.getCellByName("A1").setString("Cell")
    cell_para = next(iter_elements(table.getCellByName("A1").createEnumeration()))
    cell_para.setPropertyValue("ParaBottomMargin", 499)
    got = _get(doc, ctx, "header")
    content = got["content"].replace("Cell", "Changed")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = _set(doc, ctx, "header", content)
        assert res["status"] == "ok", res
        live = next(
            tbl for tbl in _header_tables(doc)
            if tbl.getCellByName("A1").getString() == "Changed"
        )
        new_para = next(iter_elements(live.getCellByName("A1").createEnumeration()))
        assert int(new_para.getPropertyValue("ParaBottomMargin")) != 499, new_para.getPropertyValue("ParaBottomMargin")
        reject_all_changes(doc, ctx)
        header = _region_text(doc, "header")
        table = next(el for el in iter_elements(header.createEnumeration()) if supports_service(el, "com.sun.star.text.TextTable"))
        cell_para = next(iter_elements(table.getCellByName("A1").createEnumeration()))
        assert int(cell_para.getPropertyValue("ParaBottomMargin")) == 499, cell_para.getPropertyValue("ParaBottomMargin")
        assert cell_para.getPropertyState("ParaBottomMargin").value == "DIRECT_VALUE"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_header_writeback_does_not_move_cell_field_to_new_table_uno(ctx, doc):
    """A cell User field or content control is not moved into a newly added table when the table count changes."""
    style, _name = _style(doc)
    style.setPropertyValue("HeaderIsOn", True)

    def _borderless_cell_table():
        header = style.getPropertyValue("HeaderText")
        header.setString("")
        table = doc.createInstance("com.sun.star.text.TextTable")
        table.initialize(1, 1)
        header.insertTextContent(header.getStart(), table, False)
        empty = uno.createUnoStruct("com.sun.star.table.BorderLine")
        borders = table.getPropertyValue("TableBorder")
        for line in ("TopLine", "BottomLine", "LeftLine", "RightLine", "HorizontalLine", "VerticalLine"):
            setattr(borders, line, empty)
        table.setPropertyValue("TableBorder", borders)
        return table.getCellByName("A1")

    two_tables = (
        "<table><tr><td>Acme</td></tr></table><p>Between</p><table><tr><td>Acme</td></tr></table>"
    )

    cell = _borderless_cell_table()
    _insert_user_field(doc, cell, "Client", "Acme")
    res = _set(doc, ctx, "header", two_tables)
    assert res["status"] == "ok", res
    for tbl in _header_tables(doc):
        kinds = [
            kind
            for para in cell_paragraphs(tbl.getCellByName("A1"))
            for _portion, kind in iter_portions(para.createEnumeration())
        ]
        assert "TextField" not in kinds, kinds
    assert any(
        w.get("code") == "FIELD_NOT_RESTORED" and "Acme" in w.get("message", "")
        for w in (res.get("warnings") or [])
    ), res

    cell = _borderless_cell_table()
    cell.setString("Acme")
    para = next(iter_elements(cell.createEnumeration()))
    cur = cell.createTextCursorByRange(para.getEnd())
    cur.goLeft(4, True)
    control = doc.createInstance("com.sun.star.text.ContentControl")
    control.setPropertyValue("Alias", "Client")
    cell.insertTextContent(cur, control, True)
    res = _set(doc, ctx, "header", two_tables)
    assert res["status"] == "ok", res
    assert any(w.get("code") == "CONTROL_NOT_RESTORED" for w in (res.get("warnings") or [])), res
    header = _region_text(doc, "header")
    assert _control_alias_inners(header) == [], _control_alias_inners(header)
