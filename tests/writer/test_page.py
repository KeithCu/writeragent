from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import ToolExecutionError
from plugin.framework.i18n import _ as tr
from plugin.framework.tool import prepare_tool_call
from plugin.tests.testing_utils import DisposedException, TestingFactory
from plugin.writer import write_report

from plugin.writer.page import (
    PAGE_STYLE_UNDO_CLEARED_WARNING,
    PageGetHeaderFooterText,
    PageGetStyleProperties,
    PageReplaceHeaderFooterText,
    PageSetStyleProperties,
    PageSetHeaderFooterText,
    PageSetColumns,
    _disable_blocked_by_content,
    _region_graphics_report,
    _region_holds_content,
    default_page_style_name,
    flag_page_style_undo_cleared,
    mirrored_region_message,
    region_mirrors_shared,
    _scan_region_content,
    copy_page_style,
    set_header_footer_auto_height,
    write_lands_in_shared,
)
from plugin.writer.range_copy import region_shapes


def test_get_page_style_properties_without_header_or_footer():
    """A new Writer document has header and footer off, and LibreOffice then leaves their
    measures void (None, checked live); None / 100.0 made the whole read fail."""
    from plugin.writer.page import get_page_style_properties

    void_when_off = {"HeaderHeight", "FooterHeight", "HeaderBodyDistance", "FooterBodyDistance"}
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda name: (
        None if name in void_when_off
        else False if name.endswith("IsOn")
        else MagicMock(value="ALL") if name == "PageStyleLayout"
        else 2000
    )
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value.getByName.return_value = style

    res = get_page_style_properties(doc, "Standard")

    assert res["status"] == "ok"
    props = res["properties"]
    assert props["header_is_on"] is False and props["header_height_mm"] is None
    assert props["footer_body_distance_mm"] is None
    assert props["left_margin_mm"] == 20.0


def test_get_page_style_properties():
    doc = MagicMock()
    families = MagicMock()
    page_styles = MagicMock()
    style = MagicMock()

    doc.getStyleFamilies.return_value = families
    families.getByName.return_value = page_styles
    page_styles.hasByName.return_value = True
    page_styles.getByName.return_value = style

    def get_prop(name):
        props = {
            "Width": 21000,
            "Height": 29700,
            "IsLandscape": False,
            "LeftMargin": 2000,
            "RightMargin": 2000,
            "TopMargin": 2000,
            "BottomMargin": 2000,
            "GutterMargin": 0,
            "HeaderIsOn": True,
            "FooterIsOn": False,
            "HeaderIsShared": True,
            "FooterIsShared": True,
            "HeaderHeight": 500,
            "FooterHeight": 500,
            "HeaderBodyDistance": 500,
            "FooterBodyDistance": 500,
            "BackColor": 16777215,
            "BackTransparent": True,
            "NumberingType": 4,
            "FootnoteHeight": 0,
            "RegisterParagraphStyle": "",
            "PageStyleLayout": MagicMock(value="ALL"),
        }
        return props[name]

    style.getPropertyValue.side_effect = get_prop

    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool = PageGetStyleProperties()
    res = tool.execute(ctx, style="Standard")

    assert res["status"] == "ok"
    assert res["properties"]["width_mm"] == 210.0
    assert res["properties"]["height_mm"] == 297.0
    assert res["properties"]["header_is_on"] is True
    assert res["properties"]["footer_is_on"] is False


def _attach_page_styles(doc, names):
    styles = doc.getStyleFamilies.return_value.getByName.return_value
    styles.hasByName.side_effect = lambda name: name in names
    styles.getElementNames.return_value = tuple(sorted(names))
    return styles


# --- header/footer: what plain text cannot carry ------------------------------------------


def _enum_of(items):
    """UNO-style enumeration over *items* (hasMoreElements/nextElement)."""
    e = MagicMock()
    rest = list(items)
    e.hasMoreElements.side_effect = lambda: True if rest else False
    e.nextElement.side_effect = lambda: rest.pop(0)
    return e


def _portion(kind, field=None):
    p = MagicMock()
    p.getPropertyValue.side_effect = lambda n: kind if n == "TextPortionType" else field
    return p


def _paragraph(portions, anchored=()):
    para = MagicMock()
    para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para.createEnumeration.side_effect = lambda: _enum_of(portions)
    para.createContentEnumeration.side_effect = lambda _service: _enum_of(anchored)
    return para


def _page_style_doc(text_obj, shapes=()):
    doc = MagicMock()
    families, page_styles, style = MagicMock(), MagicMock(), MagicMock()
    doc.getStyleFamilies.return_value = families
    families.getByName.return_value = page_styles
    page_styles.hasByName.return_value = True
    page_styles.getByName.return_value = style
    # Return an int for *Height* properties so numeric division works when text_obj is a plain wrapper.
    style.getPropertyValue.side_effect = lambda n: True if n.endswith("IsOn") else (500 if "Height" in n else text_obj)
    draw_page = MagicMock()
    draw_page.getCount.return_value = len(shapes)
    draw_page.getByIndex.side_effect = lambda i: shapes[i]
    doc.getDrawPage.return_value = draw_page
    return doc, style


def _logo_anchored_in(text_obj, name="TIMBRE"):
    shape = MagicMock()
    shape.getName.return_value = name
    shape.getAnchor.return_value.getText.return_value = text_obj
    return shape


def _page_number_field():
    field = MagicMock()
    field.getPresentation.side_effect = lambda cmd: "Page Number" if cmd is True else "1"
    return field


def test_get_header_propagates_export_error_and_disposal():
    from plugin.framework.errors import DocumentDisposedError, ToolExecutionError

    text_obj = MagicMock()
    doc, _style = _page_style_doc(text_obj)
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    with (
        patch("plugin.writer.page.xtext_to_content", side_effect=ToolExecutionError("Could not read the document: boom")),
        pytest.raises(ToolExecutionError, match="boom"),
    ):
        PageGetHeaderFooterText().execute(ctx, style="Standard", region="header", include_images=True)
    with (
        patch(
            "plugin.writer.page.xtext_to_content",
            side_effect=DocumentDisposedError("closed", object_type="document"),
        ),
        pytest.raises(DocumentDisposedError),
    ):
        PageGetHeaderFooterText().execute(ctx, style="Standard", region="header", include_images=True)


def test_set_header_footer_text_warns_when_turning_the_region_on_clears_undo():
    """Turning the header on is a page-style write, which empties LibreOffice's undo stack; the result says so."""
    from unittest.mock import patch

    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([_portion("Text")])])
    doc, style = _page_style_doc(text_obj)
    style.getPropertyValue.side_effect = lambda n: False if n.endswith("IsOn") else (500 if "Height" in n else text_obj)

    with patch("plugin.writer.page.replace_xtext_with_html", return_value=write_report.WriteReport()):
        res = PageSetHeaderFooterText().execute(
            TestingFactory.create_context(doc=doc, doc_type="writer"),
            style="Standard", region="header", content="<p>Header</p>")

    assert res["status"] == "ok", res
    style.setPropertyValue.assert_any_call("HeaderIsOn", True)
    assert res.get("warning"), res


def test_scan_region_warns_when_portion_cap_is_hit(monkeypatch):
    """A header walk that hits the cap warns, so the fields past the cap are not dropped silently."""
    from plugin.writer import page as pg

    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([
        _paragraph([
            _portion("TextField", _page_number_field()),
            _portion("TextField", _page_number_field()),
        ]),
    ])
    doc = MagicMock()
    doc.getDrawPage.return_value.getCount.return_value = 0
    monkeypatch.setattr(pg, "_SCAN_PORTION_LIMIT", 1)
    scan = pg._scan_region_content(doc, text_obj)

    assert "warning" in scan
    assert "cap 1" in scan["warning"]
    assert "incomplete" in scan["warning"]


def test_get_header_footer_surfaces_walk_cap_warning(monkeypatch):
    from unittest.mock import patch

    from plugin.writer import page as pg

    text_obj = MagicMock()
    extra = [_portion("Text") for _idx in range(3)]
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph(extra)])
    doc, _style = _page_style_doc(text_obj)
    monkeypatch.setattr(pg, "_SCAN_PORTION_LIMIT", 1)
    with patch("plugin.writer.page.xtext_to_content", return_value="<p>plain</p>"):
        res = PageGetHeaderFooterText().execute(
            TestingFactory.create_context(doc=doc, doc_type="writer"),
            style="Standard", region="header", include_images=True)

    assert res["status"] == "ok"
    assert "cap 1" in res["warning"]


def test_first_page_region_uses_the_header_height_properties():
    """_height_props must key off header/footer, not the exact region name."""
    from plugin.writer.page import _height_props

    assert _height_props("header_first")[0] == "HeaderIsDynamicHeight"
    assert _height_props("footer_left")[0] == "FooterIsDynamicHeight"


class _EqualWrapper:
    """Two distinct Python objects that compare equal via ``==``."""

    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _EqualWrapper) and self._inner is other._inner

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def test_set_page_style_properties_writes_first_is_shared():
    doc = MagicMock()
    families, page_styles, style = MagicMock(), MagicMock(), MagicMock()
    style.getPropertyValue.side_effect = lambda prop: True if prop == "HeaderIsOn" else MagicMock()
    doc.getStyleFamilies.return_value = families
    families.getByName.return_value = page_styles
    page_styles.hasByName.return_value = True
    page_styles.getByName.return_value = style

    res = PageSetStyleProperties().execute(
        TestingFactory.create_context(doc=doc, doc_type="writer"),
        style="Standard", first_is_shared=False)

    assert res["status"] == "ok"
    assert "first_is_shared" in res["updated"]
    style.setPropertyValue.assert_any_call("FirstIsShared", False)


# --- header/footer off: refuse while the region still holds content ----------------------


def _empty_text_obj():
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_obj.createEnumeration.side_effect = lambda: _enum_of([])
    return text_obj


def test_region_holds_content_is_false_for_empty_or_whitespace():
    doc, _style = _page_style_doc(_empty_text_obj())
    assert _region_holds_content(doc, None) is False
    empty = _empty_text_obj()
    assert _region_holds_content(doc, empty) is False
    ws = MagicMock()
    ws.getString.return_value = "  \n"
    ws.createEnumeration.side_effect = lambda: _enum_of([])
    assert _region_holds_content(doc, ws) is False


def test_region_holds_content_sees_text_fields_images_and_tables():
    text_obj = MagicMock()
    text_obj.getString.return_value = "Letterhead"
    text_obj.createEnumeration.side_effect = lambda: _enum_of([])
    doc, _style = _page_style_doc(text_obj)
    assert _region_holds_content(doc, text_obj) is True

    field_obj = MagicMock()
    field_obj.getString.return_value = ""
    field_obj.createEnumeration.side_effect = lambda: _enum_of([
        _paragraph([_portion("TextField", _page_number_field())]),
    ])
    doc_f, _style_f = _page_style_doc(field_obj)
    assert _region_holds_content(doc_f, field_obj) is True

    logo_obj = MagicMock()
    logo_obj.getString.return_value = ""
    logo = _logo_anchored_in(logo_obj)
    logo_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([], anchored=[logo])])
    doc_i, _style_i = _page_style_doc(logo_obj, shapes=[logo])
    assert _region_holds_content(doc_i, logo_obj) is True

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table_obj = MagicMock()
    table_obj.getString.return_value = ""
    table_obj.createEnumeration.side_effect = lambda: _enum_of([table])
    doc_t, _style_t = _page_style_doc(table_obj)
    assert _region_holds_content(doc_t, table_obj) is True


def test_set_style_properties_refuses_footer_off_while_logo_remains():
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    logo = _logo_anchored_in(text_obj)
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([], anchored=[logo])])
    doc, style = _page_style_doc(text_obj, shapes=[logo])

    res = PageSetStyleProperties().execute(
        TestingFactory.create_context(doc=doc, doc_type="writer"),
        style="Standard", footer_is_on=False)

    assert res["status"] == "error"
    assert "footer" in res["message"]
    style.setPropertyValue.assert_not_called()


@pytest.mark.parametrize("broken", ["getString", "createEnumeration", "drawPage"])
def test_set_style_properties_refuses_header_off_when_read_fails(broken):
    """A failed read is not "no content": the guard fails closed."""
    text_obj = _empty_text_obj()
    doc, style = _page_style_doc(text_obj)
    if broken == "getString":
        text_obj.getString.side_effect = RuntimeError("bridge hiccup")
    elif broken == "createEnumeration":
        text_obj.createEnumeration.side_effect = RuntimeError("bridge hiccup")
    else:
        doc.getDrawPage.side_effect = RuntimeError("bridge hiccup")

    res = PageSetStyleProperties().execute(
        TestingFactory.create_context(doc=doc, doc_type="writer"),
        style="Standard", header_is_on=False)

    assert res["status"] == "error"
    assert "Cannot turn the header off" in res["message"]
    assert "bridge hiccup" in res["message"]
    style.setPropertyValue.assert_not_called()


def test_scan_region_skips_table_element_and_marks_has_table():
    doc = MagicMock()
    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.createEnumeration.side_effect = AttributeError("no enumeration")
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_obj.createEnumeration.side_effect = lambda: _enum_of([table])
    scan = _scan_region_content(doc, text_obj)
    assert scan["has_table"] is True
    assert scan["paragraph_count"] == 1
    assert _region_holds_content(doc, text_obj) is True


def test_disable_guard_refuses_when_region_text_unreadable():
    doc, style = _page_style_doc(_empty_text_obj())
    style.getPropertyValue.side_effect = RuntimeError("no HeaderText")
    msg = _disable_blocked_by_content(doc, style, {"footer_is_on": False})
    assert msg is not None and "Cannot turn the footer off" in msg


def test_disable_guard_propagates_disposal():
    text_obj = _empty_text_obj()
    text_obj.getString.side_effect = DisposedException("gone")
    doc, style = _page_style_doc(text_obj)
    with pytest.raises(DisposedException):
        _disable_blocked_by_content(doc, style, {"header_is_on": False})


def test_disable_guard_skips_page_anchored_shape():
    """A page-anchored shape has no anchor text; it must not block an empty header."""
    shape = MagicMock()
    shape.getAnchor.return_value = None
    doc, style = _page_style_doc(_empty_text_obj(), shapes=[shape])
    assert _disable_blocked_by_content(doc, style, {"header_is_on": False}) is None


def test_region_mirrors_shared_is_true_only_for_bool_true():
    style = MagicMock()
    style.getPropertyValue.return_value = True
    assert region_mirrors_shared(style, "header_first") is True
    assert region_mirrors_shared(style, "footer_left") is True
    assert region_mirrors_shared(style, "header") is False
    style.getPropertyValue.return_value = False
    assert region_mirrors_shared(style, "header_first") is False
    style.getPropertyValue.return_value = MagicMock()
    assert region_mirrors_shared(style, "header_first") is False


def test_write_lands_in_shared_and_message_cover_first_and_left():
    def style_with(**props):
        style = MagicMock()
        style.getPropertyValue.side_effect = props.__getitem__
        return style

    off_unshared = style_with(HeaderIsOn=False, FooterIsOn=False, FirstIsShared=False, HeaderIsShared=False)
    on_shared = style_with(HeaderIsOn=True, FooterIsOn=True, FirstIsShared=True, HeaderIsShared=True)
    on_unshared = style_with(HeaderIsOn=True, FooterIsOn=True, FirstIsShared=False, HeaderIsShared=False)

    assert write_lands_in_shared(off_unshared, "header") is False
    assert write_lands_in_shared(off_unshared, "footer_first") is True
    assert write_lands_in_shared(off_unshared, "header_left") is True
    assert write_lands_in_shared(on_shared, "footer_first") is True
    assert write_lands_in_shared(on_shared, "header_left") is True
    assert write_lands_in_shared(on_unshared, "footer_first") is False
    assert write_lands_in_shared(on_unshared, "header_left") is False

    msg_first = mirrored_region_message("footer_first")
    assert "region='footer'" in msg_first
    assert "footer_is_on=true" in msg_first and "first_is_shared=false" in msg_first
    msg_left = mirrored_region_message("header_left")
    assert "region='header'" in msg_left
    assert "header_is_on=true" in msg_left and "header_is_shared=false" in msg_left
    assert "footer_is_shared=false" in mirrored_region_message("footer_left")


def test_disable_ignores_stale_first_page_mirror_when_shared():
    """GHA 35466498641: Windows HeaderTextFirst leftover while FirstIsShared."""
    shared = _empty_text_obj()
    leftover = _empty_text_obj()
    leftover.getString.return_value = "Stale first-page letterhead"
    doc, style = _page_style_doc(shared)
    style.getPropertyValue.side_effect = lambda n: {
        "HeaderIsOn": True,
        "FooterIsOn": True,
        "FirstIsShared": True,
        "HeaderIsShared": True,
        "FooterIsShared": True,
        "HeaderText": shared,
        "FooterText": shared,
        "HeaderTextFirst": leftover,
        "FooterTextFirst": leftover,
        "HeaderTextLeft": leftover,
        "FooterTextLeft": leftover,
    }[n]
    assert _disable_blocked_by_content(doc, style, {"header_is_on": False}) is None


# ---- D5: page break happy paths + last-paragraph edge ------------------------

def _pagebreak_doc(found_next=True):
    doc = MagicMock()
    doc.getTextSections.return_value.hasElements.return_value = False
    found = MagicMock()
    para = MagicMock()
    para.gotoNextParagraph.return_value = found_next
    para.getPropertyValue.return_value = None
    para.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    found.getText.return_value.createTextCursorByRange.return_value = para
    doc.findFirst.return_value = found
    return doc, para


# ---- D5: insert_page_break anchored -----------------------------------------

@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="plain"),
        pytest.param({"page_style": "Nope", "restart_page_number": 1}, id="with_page_style"),
    ],
)
def test_page_break_both_anchors_rejected(extra):
    from plugin.writer.page import PageInsertBreak

    doc = MagicMock()
    res = PageInsertBreak().execute(SimpleNamespace(doc=doc), before_text="a", after_text="b", **extra)
    assert res["status"] == "error" and "only one" in res["message"]
    doc.getStyleFamilies.assert_not_called()


def test_page_break_anchor_not_found():
    from plugin.writer.page import PageInsertBreak
    doc = MagicMock()
    doc.getDrawPage.return_value = None
    doc.findFirst.return_value = None
    res = PageInsertBreak().execute(SimpleNamespace(doc=doc), before_text="Signature", occurrence=0)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert "before_text not found in document" in res["message"]


def test_page_break_anchor_occurrence_out_of_range():
    from plugin.writer.page import PageInsertBreak
    doc = MagicMock()
    m1 = MagicMock()
    doc.findFirst.return_value = m1
    doc.findNext.return_value = None
    res = PageInsertBreak().execute(SimpleNamespace(doc=doc), before_text="Signature", occurrence=1)
    assert res["status"] == "error"
    assert res["code"] == "OCCURRENCE_OUT_OF_RANGE"
    assert "use 0..0" in res["message"]


def test_page_break_anchor_strips_markup_before_find():
    from plugin.writer.page import PageInsertBreak
    from plugin.writer.search_normalize import escape_for_lo_regex

    doc, para = _pagebreak_doc()
    res = PageInsertBreak().execute(SimpleNamespace(doc=doc), before_text="<b>Assinaturas</b>", occurrence=0)
    assert res["status"] == "ok"
    assert doc.createSearchDescriptor.return_value.SearchString == escape_for_lo_regex("Assinaturas", fold=False)


def test_page_break_restart_without_page_style_errors():
    from plugin.writer.page import PageInsertBreak

    doc, para = _pagebreak_doc()
    res = PageInsertBreak().execute(
        SimpleNamespace(doc=doc),
        before_text="Assinaturas",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "error"
    assert res["message"] == "restart_page_number requires page_style."
    para.setPropertyValue.assert_not_called()
    doc.findFirst.assert_not_called()
    doc.getStyleFamilies.assert_not_called()


def test_page_break_restart_rejects_non_positive():
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.page import PageInsertBreak

    for val in (0, -1, 32768):
        doc, para = _pagebreak_doc()
        _attach_page_styles(doc, {"Annex"})
        res = PageInsertBreak().execute(
            SimpleNamespace(doc=doc),
            before_text="Assinaturas",
            page_style="Annex",
            restart_page_number=val,
            occurrence=0,
        )
        assert res["status"] == "error"
        assert res["message"] == "restart_page_number must be an integer from 1 to 32767."
        para.setPropertyValue.assert_not_called()

    for bad_type in (True, 1.5, "abc"):
        prep = prepare_tool_call(
            PageInsertBreak(),
            SimpleNamespace(doc_type="writer"),
            "page_insert_break",
            {"before_text": "Assinaturas", "page_style": "Annex", "restart_page_number": bad_type},
        )
        assert prep.error is not None
        assert prep.error["code"] == "VALIDATION_ERROR"


def test_page_break_page_style_must_be_a_string():
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.page import PageInsertBreak

    prep = prepare_tool_call(
        PageInsertBreak(),
        SimpleNamespace(doc_type="writer"),
        "page_insert_break",
        {"before_text": "Assinaturas", "page_style": ["Annex"]},
    )
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"


def test_page_break_empty_style_with_restart_does_not_resolve():
    from plugin.writer.page import PageInsertBreak

    doc, para = _pagebreak_doc()
    res = PageInsertBreak().execute(
        SimpleNamespace(doc=doc),
        before_text="Assinaturas",
        page_style="",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "error"
    assert res["message"] == "restart_page_number requires page_style."
    doc.getStyleFamilies.assert_not_called()


def test_region_graphics_report_counts_and_skips():
    """AT_PARAGRAPH frames are not TextGraphicObject; they and shortfalls are reported."""
    src = MagicMock()
    dest = MagicMock()
    g1 = MagicMock()
    g1.supportsService.return_value = True
    g1.getName.return_value = "logo1"
    g2 = MagicMock()
    g2.supportsService.return_value = True
    g2.getName.return_value = "logo2"
    frame = MagicMock()
    frame.supportsService.return_value = False
    frame.getName.return_value = "frame"
    dest_g = MagicMock()
    dest_g.supportsService.return_value = True
    doc = MagicMock()

    with patch(
        "plugin.writer.page.region_shapes",
        side_effect=[([(g1, MagicMock()), (g2, MagicMock()), (frame, MagicMock())], False), ([(dest_g, MagicMock())], False)],
    ):
        copied, skipped = _region_graphics_report(doc, src, dest)

    assert copied == 1
    assert skipped == ["frame", "1 image(s)"]


# --- header/footer: replace one substring, leave fields and graphics -----------


@pytest.fixture
def fake_cursor_replace(monkeypatch):
    """The fake cursors have no portions for the real replace; record the write on the cursor."""

    def replace(_session, _doc, cursor, text, _review, **_kwargs):
        cursor.setString(text)
        return write_report.FORMATTING_KEPT

    monkeypatch.setattr("plugin.writer.page.record_preserve_replace", replace)


class _ReplaceCursor:
    """goRight cursor over a portion-index string. ``\\x01`` is one field step."""

    def __init__(self, hay, pos=0, text=None):
        self.hay = hay
        self.pos = pos
        self.anchor = pos
        self.written = None
        self.text = text

    def goRight(self, count, expand):
        count = int(count)
        nxt = self.pos + count
        if nxt > len(self.hay):
            return False
        if not expand:
            self.anchor = nxt
        else:
            self.anchor = self.pos
        self.pos = nxt
        return True

    def getString(self):
        if self.written is not None:
            return self.written
        start, end = (self.anchor, self.pos) if self.anchor <= self.pos else (self.pos, self.anchor)
        return self.hay[start:end]

    def setString(self, value):
        self.written = value

    def getText(self):
        return self.text

    def getStart(self):
        return ("start", self.anchor)

    def getEnd(self):
        return ("end", self.pos)


def _text_portion(text, start=0):
    portion = _portion("Text")
    portion.getString.return_value = text
    portion.getStart.return_value = start
    return portion


def _replace_doc(portions, shapes=(), hay=""):
    """Page style whose footer enumerates *portions*. Cursors walk *hay*."""
    text_obj = MagicMock()
    for portion in portions:
        portion.getText.return_value = text_obj
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph(portions)])
    text_obj.createTextCursorByRange.side_effect = lambda rng: _ReplaceCursor(
        hay, rng if isinstance(rng, int) else 0, text_obj
    )
    doc, _style = _page_style_doc(text_obj, shapes=shapes)
    return doc, text_obj


def _cursors_for(text_obj, hay):
    """Record every cursor the replace tool builds so tests can see setString."""
    seen = []

    def make(rng):
        cursor = _ReplaceCursor(hay, rng if isinstance(rng, int) else 0, text_obj)
        seen.append(cursor)
        return cursor

    text_obj.createTextCursorByRange.side_effect = make
    return seen


def _replace(doc, **kwargs):
    args = {"style": "Standard", "region": "footer", "old_content": "Annex", "content": "Appendix", "all_matches": False}
    args.update(kwargs)
    return PageReplaceHeaderFooterText().execute(SimpleNamespace(doc=doc, ctx=None), **args)


def test_replace_header_footer_rejects_bad_args():
    doc = MagicMock()
    tool = PageReplaceHeaderFooterText()
    both = tool.execute(
        SimpleNamespace(doc=doc), style="Standard", region="footer", old_content="Annex", content="A",
        occurrence=1, all_matches=True,
    )
    assert both["status"] == "error" and "all_matches" in both["message"]
    neg = tool.execute(
        SimpleNamespace(doc=doc), style="Standard", region="footer", old_content="Annex", content="A",
        occurrence=-1, all_matches=False,
    )
    assert neg["status"] == "error" and "occurrence must be a non-negative integer." in neg["message"]
    empty = tool.execute(SimpleNamespace(doc=doc), style="Standard", region="footer", old_content="", content="A", all_matches=False)
    assert empty["status"] == "error" and "old_content" in empty["message"]
    ok, err = tool.validate({"region": "nope", "old_content": "Annex", "content": "A"})
    assert ok is False and err is not None and "region" in err
    doc.getStyleFamilies.assert_not_called()


def test_replace_header_footer_skips_mirrored_region_without_writing():
    text_obj = MagicMock()
    doc, style = _page_style_doc(text_obj)

    def props(name):
        if name == "FirstIsShared":
            return True
        if name.endswith("IsOn"):
            return True
        return text_obj

    style.getPropertyValue.side_effect = props
    res = _replace(doc, region="footer_first", old_content="Annex", content="Appendix")
    assert res["status"] == "skipped" and res["mirrored"] is True
    assert "region='footer'" in res["message"]
    text_obj.createTextCursorByRange.assert_not_called()


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_occurrence_and_all_matches():
    portions = [_text_portion("Annex and Annex")]
    hay = "Annex and Annex"
    doc, text_obj = _replace_doc(portions, hay=hay)
    seen = _cursors_for(text_obj, hay)
    second = _replace(doc, old_content="Annex", content="Appendix", occurrence=1)
    assert second["status"] == "ok" and second["replaced_count"] == 1
    assert len(seen) == 1 and seen[0].written == "Appendix" and seen[0].pos == 15

    doc_all, text_all = _replace_doc(portions, hay=hay)
    seen_all = _cursors_for(text_all, hay)
    res_all = _replace(doc_all, old_content="Annex", content="Appendix", all_matches=True)
    assert res_all["status"] == "ok" and res_all["replaced_count"] == 2
    assert [c.written for c in seen_all] == ["Appendix", "Appendix"]

    doc_past, _text_past = _replace_doc(portions, hay=hay)
    past = _replace(doc_past, old_content="Annex", content="Appendix", occurrence=5)
    assert past["status"] == "error" and "past the end" in past["message"]


def test_fold_case_sensitivity():
    from plugin.writer.page import _fold

    # Default / insensitive: lowercases matching length
    assert _fold("Hello World", "hello", case_sensitive=False) == ("hello world", "hello")
    # Case-sensitive: keeps exact casing
    assert _fold("Hello World", "hello", case_sensitive=True) == ("Hello World", "hello")
    # Length-changing lower (Turkish İ lowers to i + combining dot, changing length)
    # stays exact compare to keep character offset alignments accurate
    turkish_i = "\u0130"
    assert _fold(turkish_i, turkish_i, case_sensitive=False) == (turkish_i, turkish_i)


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_default_case_insensitive():
    portions = [_text_portion("Hello World")]
    hay = "Hello World"
    doc, text_obj = _replace_doc(portions, hay=hay)
    seen = _cursors_for(text_obj, hay)
    res = _replace(doc, old_content="hello", content="Hi")
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_case_sensitive"] is False
    assert len(seen) == 1 and seen[0].written == "Hi"


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_emoji_all_matches_uses_cursor_indexes():
    hay = "😀 x 😀 y 😀"
    portions = [_text_portion(hay)]
    doc, text_obj = _replace_doc(portions, hay=hay)
    seen = _cursors_for(text_obj, hay)
    res = _replace(doc, old_content="😀", content="🎉", all_matches=True)
    assert res["status"] == "ok", res
    assert [c.anchor for c in seen] == [0, 4, 8]
    assert res["replaced_count"] == 3


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_undo_leak_says_text_was_written():
    doc, text_obj = _replace_doc([_text_portion("Annex")], hay="Annex")
    seen = _cursors_for(text_obj, "Annex")
    um = doc.getUndoManager.return_value
    um.isLocked.return_value = False
    um.leaveUndoContext.side_effect = [RuntimeError("leave failed"), None]
    res = _replace(doc)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_CONTEXT_LEAK"
    assert "The edit was applied" in res["message"]
    assert "leave failed" in res["message"]
    assert [c.written for c in seen] == ["Appendix"]


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_refused_write_is_not_reported_as_written():
    doc, text_obj = _replace_doc([_text_portion("Annex")], hay="Annex")
    failing_cursor = MagicMock()
    failing_cursor.getString.return_value = "Annex"
    failing_cursor.getText.return_value = text_obj
    failing_cursor.setString.side_effect = RuntimeError("write boom")
    text_obj.createTextCursorByRange.side_effect = lambda _rng: failing_cursor
    um = doc.getUndoManager.return_value
    um.isLocked.return_value = False
    # The write fails before anything lands, so every read of the stack (the tool's group and
    # record_mutation's nested one) sees it empty.
    um.getAllUndoActionTitles.return_value = ()
    res = _replace(doc)
    assert res["status"] == "error"
    assert "write boom" in res["message"]
    assert "Rollback failed" not in res["message"]
    assert res.get("code") != "ROLLBACK_FAILED"


def test_mm_to_hmm_rounds():
    from plugin.writer.page import _mm_to_hmm
    assert _mm_to_hmm(2.3) == 230
    assert _mm_to_hmm(0) == 0
    with pytest.raises((TypeError, ValueError)):
        _mm_to_hmm(True)
    with pytest.raises((TypeError, ValueError)):
        _mm_to_hmm(-1)


def test_set_page_style_stops_and_reports_updated():
    from plugin.writer.page import PageSetStyleProperties
    doc = MagicMock()
    style = MagicMock()
    def set_prop(prop, val):
        if prop == "Height":
            raise RuntimeError("Height failed")
    style.setPropertyValue.side_effect = set_prop
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res = PageSetStyleProperties().execute(ctx, style="Standard", width_mm=10, height_mm=20)
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert res["updated"] == ["width"]
    assert "height" in res["failed"]


def test_set_page_style_bad_mm_writes_nothing():
    from plugin.writer.page import PageSetStyleProperties
    doc = MagicMock()
    style = MagicMock()
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    with pytest.raises(ValueError, match="non-negative"):
        PageSetStyleProperties().execute(ctx, style="Standard", width_mm=-1)
    style.setPropertyValue.assert_not_called()


def test_page_style_layout_read_and_write():
    from plugin.writer.page import get_page_style_properties, PageSetStyleProperties

    doc = MagicMock()
    style = MagicMock()
    layout_enum = SimpleNamespace(value="ALL")
    style.getPropertyValue.side_effect = lambda prop: layout_enum if prop == "PageStyleLayout" else 21000
    doc.getStyleFamilies().getByName().getByName.return_value = style
    res = get_page_style_properties(doc, "Standard")
    assert res["properties"]["page_style_layout"] == 0

    ctx = SimpleNamespace(doc=doc)
    with pytest.raises(ValueError, match="page_style_layout"):
        PageSetStyleProperties().execute(ctx, style="Standard", page_style_layout=4)
    style.setPropertyValue.assert_not_called()

    res_ok = PageSetStyleProperties().execute(ctx, style="Standard", page_style_layout=1)
    assert res_ok["status"] == "ok"
    style.setPropertyValue.assert_any_call("PageStyleLayout", 1)


def test_register_paragraph_style_missing_still_reads():
    from plugin.writer.page import get_page_style_properties
    doc = MagicMock()
    style = MagicMock()
    def get_prop(prop):
        if prop == "RegisterParagraphStyle":
            raise RuntimeError("property missing")
        if prop == "Width":
            return 21000
        if prop == "PageStyleLayout":
            return MagicMock(value="ALL")
        return None
    style.getPropertyValue.side_effect = get_prop
    doc.getStyleFamilies().getByName().getByName.return_value = style

    res = get_page_style_properties(doc, "Standard")
    assert res["status"] == "ok"
    assert res["properties"]["width_mm"] == 210.0
    assert "register_paragraph_style" not in res["properties"]


def test_set_header_empty_content_on_disabled_region_is_noop():
    """Clearing a header that is already off must not turn it on or touch the page style."""
    text_obj = MagicMock()
    doc, style = _page_style_doc(text_obj)
    style.getPropertyValue.side_effect = lambda n: False if n.endswith("IsOn") else (500 if "Height" in n else text_obj)

    res = PageSetHeaderFooterText().execute(
        TestingFactory.create_context(doc=doc, doc_type="writer"),
        style="Standard", region="header", content="",
    )

    assert res["status"] == "ok", res
    assert res["updated"] is False
    header_on_writes = [c.args for c in style.setPropertyValue.call_args_list if c.args[0] == "HeaderIsOn"]
    assert header_on_writes == []


def test_set_header_rolls_back_enable_when_import_fails():
    from plugin.writer.page import PageSetHeaderFooterText
    doc = MagicMock()
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda prop: False if prop == "HeaderIsOn" else MagicMock()
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    with patch("plugin.writer.page.replace_xtext_with_html", side_effect=RuntimeError("import failed")):
        res = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>Test</p>")
        assert res["status"] == "error"
        calls = [c.args for c in style.setPropertyValue.call_args_list if c.args[0] == "HeaderIsOn"]
        assert calls[0] == ("HeaderIsOn", True)
        assert calls[1] == ("HeaderIsOn", False)


@pytest.mark.parametrize(
    ("kwargs", "expected_param"),
    [
        ({"column_count": 0}, "column_count"),
        ({"column_count": 100}, "column_count"),
        ({"column_count": 2, "spacing_mm": -1}, "spacing_mm"),
        ({"column_count": 2, "spacing_mm": float("nan")}, "spacing_mm"),
        ({"column_count": 2, "spacing_mm": float("inf")}, "spacing_mm"),
    ],
)
def test_page_set_columns_rejects_bad_values_before_touching_doc(
    kwargs: dict[str, object], expected_param: str
) -> None:
    doc = MagicMock()
    ctx = SimpleNamespace(doc=doc)

    res = PageSetColumns().execute(ctx, **{"style": "Standard", "spacing_mm": 0, **kwargs})
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert res["details"]["parameter"] == expected_param
    doc.getStyleFamilies.assert_not_called()


def test_page_set_columns_accepts_cap() -> None:
    doc = MagicMock()
    style = MagicMock()
    text_columns = MagicMock()
    text_columns.getColumns.return_value = [MagicMock(RightMargin=0, LeftMargin=0) for _ in range(99)]
    style.getPropertyValue.return_value = text_columns
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res = PageSetColumns().execute(ctx, style="Standard", column_count=99, spacing_mm=0)
    assert res["status"] == "ok"
    text_columns.setColumnCount.assert_called_once_with(99)


def test_get_columns_marks_relative_width():
    from plugin.writer.page import PageGetColumns
    doc = MagicMock()
    style = MagicMock()
    text_columns = MagicMock()
    col = MagicMock(Width=100, LeftMargin=0, RightMargin=0)
    text_columns.getColumnCount.return_value = 1
    text_columns.getColumns.return_value = [col]
    style.getPropertyValue.return_value = text_columns
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res = PageGetColumns().execute(ctx, style="Standard")
    assert res["status"] == "ok"
    assert len(res["columns"]) == 1
    assert res["columns"][0]["width_unit"] == "relative"


def test_anchor_point_on_first_character_blocks():
    from plugin.writer.page import _anchor_point_in_match
    text = MagicMock()
    p0 = MagicMock()
    p2 = MagicMock()
    cursor = MagicMock()
    cursor.getStart.return_value = p0
    cursor.getEnd.return_value = p2

    anchor = MagicMock()
    # Case 1: anchor is on the first character (p0)
    anchor.getStart.return_value = p0
    def cmp_first(left, right):
        if left == p0 and right == p0:
            return 0
        if left == p0 and right == p2:
            return 1
        return 0
    text.compareRegionStarts.side_effect = cmp_first
    assert _anchor_point_in_match(text, anchor, cursor) is True

    # Case 2: anchor is on the match end (p2)
    anchor.getStart.return_value = p2
    def cmp_end(left, right):
        if left == p2 and right == p2:
            return 0
        if left == p2 and right == p0:
            return -1
        return 0
    text.compareRegionStarts.side_effect = cmp_end
    assert _anchor_point_in_match(text, anchor, cursor) is False

    # Case 3: anchor is strictly before the match
    p_before = MagicMock()
    anchor.getStart.return_value = p_before
    def cmp_before(left, right):
        if left == p_before and right == p0:
            return 1
        return 0
    text.compareRegionStarts.side_effect = cmp_before
    assert _anchor_point_in_match(text, anchor, cursor) is False


def test_page_break_in_table_cell_errors():
    from plugin.writer.page import PageInsertBreak

    # Anchor path: para is in text table
    doc, para = _pagebreak_doc()
    para.getPropertyValue.side_effect = lambda prop: object() if prop == "TextTable" else None
    res = PageInsertBreak().execute(SimpleNamespace(doc=doc), before_text="Anchor", occurrence=0)
    assert res["status"] == "error"
    assert "table cell" in res["message"]
    para.setPropertyValue.assert_not_called()

    # View-cursor path: model cursor is in text table
    doc2 = MagicMock()
    controller = MagicMock()
    view_cursor = MagicMock()
    start_pos = MagicMock()
    text_obj = MagicMock()
    text_cursor = MagicMock()
    text_cursor.getPropertyValue.side_effect = lambda prop: object() if prop == "TextTable" else None
    doc2.getCurrentController.return_value = controller
    controller.getSelection.return_value = None
    controller.getViewCursor.return_value = view_cursor
    view_cursor.getStart.return_value = start_pos
    view_cursor.getText.return_value = text_obj
    text_obj.createTextCursorByRange.return_value = text_cursor

    ctx = SimpleNamespace(doc=doc2, selection_pin=None)
    res2 = PageInsertBreak().execute(ctx)
    assert res2["status"] == "error"
    assert "table cell" in res2["message"]
    text_cursor.setPropertyValue.assert_not_called()


def test_page_break_page_style_in_table_cell_still_errors():
    from plugin.writer.page import PageInsertBreak

    # Anchor path: para is in text table
    doc, para = _pagebreak_doc()
    _attach_page_styles(doc, {"Annex"})
    para.getPropertyValue.side_effect = lambda prop: object() if prop == "TextTable" else None
    res = PageInsertBreak().execute(
        SimpleNamespace(doc=doc),
        before_text="Anchor",
        page_style="Annex",
        restart_page_number=1,
        occurrence=0,
    )
    assert res["status"] == "error"
    assert "table cell" in res["message"]
    para.setPropertyValue.assert_not_called()

    # View-cursor path: model cursor is in text table
    doc2 = MagicMock()
    _attach_page_styles(doc2, {"Annex"})
    controller = MagicMock()
    view_cursor = MagicMock()
    start_pos = MagicMock()
    text_obj = MagicMock()
    text_cursor = MagicMock()
    text_cursor.getPropertyValue.side_effect = lambda prop: object() if prop == "TextTable" else None
    doc2.getCurrentController.return_value = controller
    controller.getSelection.return_value = None
    controller.getViewCursor.return_value = view_cursor
    view_cursor.getStart.return_value = start_pos
    view_cursor.getText.return_value = text_obj
    text_obj.createTextCursorByRange.return_value = text_cursor

    ctx = SimpleNamespace(doc=doc2, selection_pin=None)
    res2 = PageInsertBreak().execute(ctx, page_style="Annex")
    assert res2["status"] == "error"
    assert "table cell" in res2["message"]
    text_cursor.setPropertyValue.assert_not_called()


def test_scan_region_content_raises_on_unreadable_portion():
    """Unreadable portions in a header/footer region enumeration must raise.

    The region scanner does not silently ignore portion read failures. Callers
    that tolerate partial reads decide when to wrap the walk in uno_read.
    """
    portion = MagicMock()
    portion.getPropertyValue.side_effect = RuntimeError("bridge hiccup")
    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([portion])])
    doc = MagicMock()
    with pytest.raises(RuntimeError, match="Unreadable text portion"):
        _scan_region_content(doc, text_obj)


def test_get_header_footer_omits_scan_extras_when_draw_page_unreadable():
    """An unreadable draw page drops extra scan metadata without failing the get tool.

    When reading shapes from the draw page raises an error, the scan falls back
    to an empty scan rather than returning partially populated extras.
    """
    portion = _portion("TextField", field=_page_number_field())
    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([portion])])
    doc, _style = _page_style_doc(text_obj)
    doc.getDrawPage.side_effect = RuntimeError("bridge hiccup")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    with patch("plugin.writer.page.xtext_to_content", return_value="<p>x</p>"):
        res = PageGetHeaderFooterText().execute(ctx, style="Standard", region="header", include_images=True)
    assert res["status"] == "ok"
    assert res["content"] == "<p>x</p>"
    assert "fields" not in res
    assert "images" not in res
    assert res["paragraph_count"] == 0


def test_get_header_footer_reports_disposed_region_text():
    """Accessing region text on a disposed document returns DOCUMENT_DISPOSED."""

    text_obj = MagicMock()
    doc, style = _page_style_doc(text_obj)

    def props(name):
        if name == "HeaderText":
            raise DisposedException("closed")
        if name.endswith("IsOn"):
            return True
        return text_obj

    style.getPropertyValue.side_effect = props
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    res = PageGetHeaderFooterText().execute_safe(ctx, style="Standard", region="header", include_images=True)
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"


def test_replace_reports_disposed_instead_of_region_off():
    """A disposed document returns DOCUMENT_DISPOSED rather than reporting the region is off.

    When reading the region's IsOn flag fails due to document disposal, uno_read raises
    so the tool reports document disposal instead of claiming the region is turned off.
    """

    text_obj = MagicMock()
    doc, style = _page_style_doc(text_obj)

    def props(name):
        if name == "FooterIsOn":
            raise DisposedException("closed")
        return text_obj

    style.getPropertyValue.side_effect = props
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    res = PageReplaceHeaderFooterText().execute_safe(
        ctx, style="Standard", region="footer", old_content="a", content="b", all_matches=False
    )
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"
    assert "is off" not in res["message"]


def test_replace_refuses_when_draw_page_unreadable():
    """An unreadable draw page fails the replace tool before modifying any content.

    If the draw page cannot be read, the anchor check cannot verify whether an image
    would be affected. The operation fails closed and no text is written.
    """
    doc, text_obj = _replace_doc([_text_portion("Annex")], hay="Annex")
    seen = _cursors_for(text_obj, "Annex")
    doc.getDrawPage.side_effect = RuntimeError("bridge hiccup")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    res = PageReplaceHeaderFooterText().execute_safe(
        ctx, style="Standard", region="footer", old_content="Annex", content="B", all_matches=False
    )
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert seen and all(c.written is None for c in seen)


def test_region_shapes_returns_each_shape_of_the_text_once():
    """A page-anchored shape, a per-page copy and a repeated entry on the draw page are all left out."""
    text_obj = MagicMock()
    page_shape = MagicMock()
    page_shape.getAnchor.return_value = None
    shape = _logo_anchored_in(text_obj)
    page_copy = _logo_anchored_in(text_obj)
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([], anchored=[shape])])
    doc, _style = _page_style_doc(text_obj, shapes=[page_shape, page_copy, shape, shape])
    shapes, struck = region_shapes(doc, text_obj)
    assert struck is False
    assert [found for found, _anchor in shapes] == [shape]


def test_copy_page_style_unreadable_region_copies_as_empty_and_disposal_raises():
    """An unreadable region walk copies as empty; document disposal raises.

    When cloning a page style whose region cannot be walked, the region is copied
    as empty rather than failing the clone. If the failure is due to document
    disposal, uno_read raises DocumentDisposedError immediately.
    """
    from plugin.framework.errors import DocumentDisposedError

    src_text = MagicMock()
    src_text.getString.return_value = ""
    src_text.createEnumeration.side_effect = lambda: _enum_of(
        [_paragraph([_portion("TextField", field=_page_number_field())])]
    )

    dest_text = MagicMock()
    dest_text.getString.return_value = ""

    source = MagicMock()
    source.getParentStyle.return_value = ""

    def _src_get_prop(name: str):
        if name == "HeaderIsOn":
            return True
        if name.endswith("IsOn"):
            return False
        if name == "HeaderText":
            return src_text
        return 0

    source.getPropertyValue.side_effect = _src_get_prop

    clone = MagicMock()

    def _clone_get_prop(name: str):
        if name == "HeaderText":
            return dest_text
        return 0

    clone.getPropertyValue.side_effect = _clone_get_prop

    family = MagicMock()
    family.hasByName.side_effect = lambda name: name == "Src"
    family.getByName.return_value = source
    family.getElementNames.return_value = ("Src",)

    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = family
    doc.createInstance.return_value = clone

    with patch("plugin.writer.page.copy_direct_style_properties", return_value=([], [])), \
         patch("plugin.writer.page.copy_flow_into_xtext") as mock_flow:
        doc.getDrawPage.side_effect = RuntimeError("bridge hiccup")
        res = copy_page_style(doc, "Src", "Dst")
        assert res["shapes_copied"] == 0
        mock_flow.assert_not_called()

        doc.getDrawPage.side_effect = DisposedException("closed")
        with pytest.raises(DocumentDisposedError):
            copy_page_style(doc, "Src", "Dst2")


def test_page_set_header_footer_text_flags_layout_change_only():
    style = MagicMock()
    props = {"HeaderIsOn": False, "HeaderIsDynamicHeight": None, "HeaderText": MagicMock()}

    def get_prop(name):
        return props[name]

    def set_prop(name, val):
        props[name] = val
        if name == "HeaderIsOn" and val and props["HeaderIsDynamicHeight"] is None:
            props["HeaderIsDynamicHeight"] = True

    style.getPropertyValue.side_effect = get_prop
    style.setPropertyValue.side_effect = set_prop

    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: True if name == "RecordChanges" else None
    family = MagicMock()
    family.hasByName.return_value = True
    family.getByName.return_value = style
    doc.getStyleFamilies.return_value.getByName.return_value = family

    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    with (
        patch("plugin.writer.page.replace_xtext_with_html", return_value=MagicMock(style_skips=[])),
        patch("plugin.writer.page.attach_write_report", side_effect=lambda r, _rep: r),
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"),
    ):
        first = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>H1</p>")
        second = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>H2</p>")

    assert first.get("style_unreviewed") is True
    assert "style_unreviewed" not in second


def _redline_portion(redline_type: str, is_start: bool) -> MagicMock:
    p = MagicMock()

    def _get_prop(name: str):
        if name == "TextPortionType":
            return "Redline"
        if name == "RedlineType":
            return redline_type
        if name == "IsStart":
            return is_start
        if name == "IsCollapsed":
            return False
        return None

    p.getPropertyValue.side_effect = _get_prop
    return p


def _field_portion(presentation: str, content: str) -> MagicMock:
    field = MagicMock()
    field.getPresentation.side_effect = lambda show_cmd: content if show_cmd else presentation
    return _portion("TextField", field=field)


def _table_mock(cells: dict[str, MagicMock], *, row_flags: tuple[bool, ...] = (True,)) -> MagicMock:
    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = tuple(cells.keys())
    table.getCellByName.side_effect = lambda name: cells[name]
    rows = MagicMock()
    rows.getCount.return_value = len(row_flags)
    row_objs = []
    for flag in row_flags:
        r = MagicMock()
        r.getPropertyValue.side_effect = lambda prop, f=flag: f if prop == "HasTextChangesOnly" else None
        row_objs.append(r)
    rows.getByIndex.side_effect = lambda i: row_objs[i]
    table.getRows.return_value = rows
    return table


def _para_mock(portions, anchored=()) -> MagicMock:
    para = _paragraph(portions, anchored)
    para.supportsService.return_value = False
    return para


def test_scan_region_leaves_out_struck_table_and_fields():
    cell = MagicMock()
    logo = _logo_anchored_in(cell, name="CellLogo")
    cell.createEnumeration.side_effect = lambda: _enum_of([_para_mock([_field_portion("1", "Page number")], [logo])])
    table = _table_mock({"A1": cell})

    p1 = _para_mock([_redline_portion("Delete", True)])
    p2 = _para_mock([_field_portion("5", "Page count"), _redline_portion("Delete", False)])
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_obj.createEnumeration.side_effect = lambda: _enum_of([p1, table, p2])

    doc, _style = _page_style_doc(text_obj, shapes=(logo,))
    scan = _scan_region_content(doc, text_obj)
    assert scan["fields"] == []
    assert scan["images"] == []
    assert scan["has_table"] is False
    assert scan["has_struck"] is True
    assert scan["paragraph_count"] == 1
    assert _region_holds_content(doc, text_obj) is True


def test_scan_region_counts_first_paragraph_that_starts_struck():
    from plugin.doc.text_helpers import DeletionState

    p1 = _para_mock([_redline_portion("Delete", True), _redline_portion("Delete", False)])
    p2 = _para_mock([_field_portion("1", "Page number")])
    one_para = MagicMock()
    one_para.createEnumeration.side_effect = lambda: _enum_of([p1])
    two_paras = MagicMock()
    two_paras.createEnumeration.side_effect = lambda: _enum_of([p1, p2])
    doc, _style = _page_style_doc(one_para)

    with patch("plugin.writer.page.TrackedDeletions") as td_cls:
        td_cls.return_value.state_at.return_value = DeletionState(True)
        assert _scan_region_content(doc, one_para)["paragraph_count"] == 1
        assert _scan_region_content(doc, two_paras)["paragraph_count"] == 2


def test_scan_region_portion_cap_closes_open_deletion(monkeypatch):
    import plugin.writer.page as pg

    monkeypatch.setattr(pg, "_SCAN_PORTION_LIMIT", 1)
    p1 = _para_mock([_redline_portion("Delete", True), _redline_portion("Delete", False)])
    p2 = _para_mock([_field_portion("1", "Page number")])
    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([p1, p2])
    doc, _style = _page_style_doc(text_obj)
    scan = _scan_region_content(doc, text_obj)
    assert [f["content"] for f in scan["fields"]] == ["Page number"]
    assert "warning" in scan


def test_set_header_footer_keeps_error_code():
    from plugin.framework.errors import ToolExecutionError

    doc, _style = _page_style_doc(MagicMock())
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    with patch(
        "plugin.writer.page.replace_xtext_with_html",
        side_effect=ToolExecutionError("bad table", code="TABLE_INSERT_FAILED"),
    ):
        res = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>x</p>")
    assert res["status"] == "error"
    assert res["code"] == "TABLE_INSERT_FAILED"


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_codes():
    from plugin.doc.compound_undo import undo_unavailable_message

    # Locked undo with two matches and all_matches -> UNDO_UNAVAILABLE, nothing written
    doc, text_obj = _replace_doc([_text_portion("Annex and Annex")], hay="Annex and Annex")
    seen = _cursors_for(text_obj, "Annex and Annex")
    doc.getUndoManager.return_value.isLocked.return_value = True
    res = _replace(doc, all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert undo_unavailable_message("this header or footer replace") in res["message"]
    assert seen and all(c.written is None for c in seen)

    # Locked undo with one match -> UNDO_UNAVAILABLE, nothing written
    doc2, text_obj2 = _replace_doc([_text_portion("Annex")], hay="Annex")
    seen2 = _cursors_for(text_obj2, "Annex")
    doc2.getUndoManager.return_value.isLocked.return_value = True
    res2 = _replace(doc2)
    assert res2["status"] == "error"
    assert res2["code"] == "UNDO_UNAVAILABLE"
    assert undo_unavailable_message("this header or footer replace") in res2["message"]
    assert seen2 and all(c.written is None for c in seen2)

    # setString fails and undo raises -> ROLLBACK_FAILED
    doc3, text_obj3 = _replace_doc([_text_portion("Annex")], hay="Annex")
    failing_cursor = MagicMock()
    failing_cursor.getString.return_value = "Annex"
    failing_cursor.getText.return_value = text_obj3
    failing_cursor.setString.side_effect = RuntimeError("write boom")
    text_obj3.createTextCursorByRange.side_effect = lambda _rng: failing_cursor
    um3 = doc3.getUndoManager.return_value
    um3.isLocked.return_value = False
    undo_title = None

    def _enter(t):
        nonlocal undo_title
        undo_title = t

    um3.enterUndoContext.side_effect = _enter
    um3.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    um3.undo.side_effect = RuntimeError("undo boom")
    res3 = _replace(doc3)
    assert res3["status"] == "error"
    assert res3["code"] == "ROLLBACK_FAILED"


def test_page_set_style_properties_invalid_back_color_writes_nothing():
    from plugin.framework.errors import ToolExecutionError
    from plugin.framework.tool import prepare_tool_call

    style = MagicMock()
    doc = MagicMock()
    family = MagicMock()
    family.hasByName.return_value = True
    family.getByName.return_value = style
    doc.getStyleFamilies.return_value.getByName.return_value = family

    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool = PageSetStyleProperties()
    prepared = prepare_tool_call(
        tool,
        ctx,
        "page_set_style_properties",
        {"style": "Standard", "width_mm": 210, "back_color": "notacolor"},
    )
    assert prepared.error is None, prepared.error
    with pytest.raises(ToolExecutionError) as exc_info:
        tool.execute(ctx, **prepared.kwargs)

    assert exc_info.value.code == "INVALID_PARAM"
    style.setPropertyValue.assert_not_called()


def _cursor_portion(kind: str, text: str = "", *, is_start: bool = False, start: int = 0):
    p = MagicMock()
    p.getPropertyValue.side_effect = lambda name: (
        kind if name == "TextPortionType"
        else ("Delete" if name == "RedlineType" else (False if name == "IsCollapsed" else is_start))
    )
    p.getString.return_value = text
    p.getStart.return_value = start
    return p


def _cursor_para(portions, *, is_table: bool = False):
    para = MagicMock()
    para.supportsService.side_effect = lambda svc: is_table and svc == "com.sun.star.text.TextTable"
    if is_table:
        para.createEnumeration.side_effect = AssertionError("TextTable has no createEnumeration")
    else:
        para.createEnumeration.return_value = _enum_of(portions)
    return para


@pytest.mark.usefixtures("fake_cursor_replace")
def test_replace_header_footer_skips_struck_portions():
    from plugin.writer.page import _find_region_matches

    # Case 1: live "Annex ", struck "Annex", live " Annex" in one paragraph, driven through the tool.
    portions = [
        _cursor_portion("Text", "Annex ", start=0),
        _cursor_portion("Redline", is_start=True),
        _cursor_portion("Text", "Annex", start=6),
        _cursor_portion("Redline", is_start=False),
        _cursor_portion("Text", " Annex", start=11),
    ]
    hay = "Annex Annex Annex"
    doc, text_obj = _replace_doc(portions, hay=hay)
    seen = _cursors_for(text_obj, hay)
    res = _replace(doc, old_content="Annex", content="Appendix", all_matches=True)
    assert res["status"] == "ok" and res["replaced_count"] == 2
    assert [(c.anchor, c.pos, c.written) for c in seen] == [
        (0, 5, "Appendix"),
        (12, 17, "Appendix"),
    ]

    # Case 2: deletion opens in paragraph 1 and closes in paragraph 2.
    doc2 = MagicMock()
    doc2.getRedlines.return_value.hasElements.return_value = False
    p2a_first = _cursor_portion("Text", "Annex ", start=0)
    p2a = _cursor_para([
        p2a_first,
        _cursor_portion("Redline", is_start=True),
        _cursor_portion("Text", "Annex", start=6),
    ])
    p2b_last = _cursor_portion("Text", " Annex", start=6)
    p2b = _cursor_para([
        _cursor_portion("Text", "Annex", start=0),
        _cursor_portion("Redline", is_start=False),
        p2b_last,
    ])
    t2 = MagicMock()
    t2.createEnumeration.return_value = _enum_of([p2a, p2b])
    hits2, _ = _find_region_matches(doc2, t2, "Annex", True)
    assert [(h[0], h[1]) for h in hits2] == [(p2a_first, 0), (p2b_last, 1)]

    # Case 3: a table cell is searched in reading order after the paragraph before it.
    p3_text = _cursor_portion("Text", "Annex")
    p3 = _cursor_para([p3_text])
    cell_text = _cursor_portion("Text", "Annex")
    cell_para = _cursor_para([cell_text])
    cell = MagicMock()
    cell.createEnumeration.side_effect = lambda: _enum_of([cell_para])
    tbl = MagicMock()
    tbl.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextTable"
    tbl.getCellNames.return_value = ("A1", "B1")
    empty_cell = MagicMock()
    empty_cell.createEnumeration.side_effect = lambda: _enum_of([_cursor_para([_cursor_portion("Text", "Logo")])])
    tbl.getCellByName.side_effect = lambda name: cell if name == "B1" else empty_cell
    t3 = MagicMock()
    t3.createEnumeration.side_effect = lambda: _enum_of([p3, tbl])
    hits3, _ = _find_region_matches(doc2, t3, "Annex", True)
    assert [(h[0], h[1]) for h in hits3] == [(p3_text, 0), (cell_text, 0)]


def test_scan_region_content_sees_nested_fields_and_redlines_in_content_control():
    from plugin.writer.page import _scan_region_content
    from tests.testing_utils import FakeUnoEnum, FakeUnoPara, FakeUnoPortion

    field = MagicMock()
    field.getPresentation.side_effect = lambda show_cmd: "Page" if show_cmd else "1"
    nested_field = MagicMock()
    nested_field.getPropertyValue.side_effect = lambda name: field if name == "TextField" else ("TextField" if name == "TextPortionType" else None)
    cc_field = FakeUnoPortion("ContentControl", inner=[nested_field])

    struck_field = MagicMock()
    struck_field.getPropertyValue.side_effect = lambda name: field if name == "TextField" else ("TextField" if name == "TextPortionType" else None)
    cc_struck = FakeUnoPortion(
        "ContentControl",
        inner=[
            FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
            struck_field,
            FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        ],
    )

    para = FakeUnoPara([cc_field, cc_struck])
    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: FakeUnoEnum([para])
    doc = MagicMock()
    doc.getDrawPage.return_value.getCount.return_value = 0

    scan = _scan_region_content(doc, text_obj)
    assert scan["fields"] == [{"presentation": "1", "content": "Page"}]
    assert scan["has_struck"] is True


@pytest.mark.parametrize(
    ("current", "expected_writes"),
    [
        ({"HeaderIsDynamicHeight": True, "HeaderDynamicSpacing": True}, []),
        ({"HeaderIsDynamicHeight": False, "HeaderDynamicSpacing": True}, [("HeaderIsDynamicHeight", True)]),
        ({"HeaderIsDynamicHeight": True, "HeaderDynamicSpacing": False}, [("HeaderDynamicSpacing", True)]),
    ],
)
def test_set_header_footer_auto_height_writes_only_what_differs(current, expected_writes):
    """Every page-style write empties LibreOffice's undo stack, so unchanged values are not written."""
    style = MagicMock()
    style.getPropertyValue.side_effect = current.__getitem__

    wrote = set_header_footer_auto_height(style, "header", True)

    assert [c.args for c in style.setPropertyValue.call_args_list] == expected_writes
    assert wrote is bool(expected_writes)


def test_page_set_columns_preserves_spacing_when_omitted() -> None:
    from plugin.writer.page import PageSetColumns

    assert "default" not in PageSetColumns.parameters["properties"]["spacing_mm"]

    doc = MagicMock()
    style = MagicMock()
    text_columns = MagicMock()
    text_columns.getColumnCount.return_value = 2
    col1 = MagicMock(RightMargin=400, LeftMargin=0)
    col2 = MagicMock(RightMargin=0, LeftMargin=400)
    col3 = MagicMock(RightMargin=0, LeftMargin=0)
    text_columns.getColumns.side_effect = [
        (col1, col2),
        (col1, col2, col3),
    ]
    style.getPropertyValue.return_value = text_columns
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res = PageSetColumns().execute(ctx, style="Standard", column_count=3)

    assert res["status"] == "ok"
    assert res["spacing_mm"] == 8.0
    text_columns.setColumnCount.assert_called_once_with(3)
    assert col1.RightMargin == 400
    assert col2.LeftMargin == 400
    assert col2.RightMargin == 400
    assert col3.LeftMargin == 400
    style.setPropertyValue.assert_called_once_with("TextColumns", text_columns)


def test_page_set_columns_noop_when_spacing_omitted_and_count_matches() -> None:
    from plugin.writer.page import PageSetColumns

    doc = MagicMock()
    style = MagicMock()
    text_columns = MagicMock()
    text_columns.getColumnCount.return_value = 2
    col1 = MagicMock(RightMargin=350, LeftMargin=0)
    col2 = MagicMock(RightMargin=0, LeftMargin=350)
    text_columns.getColumns.return_value = (col1, col2)
    style.getPropertyValue.return_value = text_columns
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res = PageSetColumns().execute(ctx, style="Standard", column_count=2)

    assert res == {
        "status": "ok",
        "style_name": "Standard",
        "column_count": 2,
        "spacing_mm": 7.0,
    }
    text_columns.setColumnCount.assert_not_called()
    style.setPropertyValue.assert_not_called()


def test_page_set_columns_noop_when_explicit_spacing_matches() -> None:
    from plugin.writer.page import PageSetColumns

    def _run(count: int, spacing_mm: float, cols: tuple[Any, ...]) -> tuple[dict[str, Any], MagicMock, MagicMock]:
        doc = MagicMock()
        style = MagicMock()
        text_columns = MagicMock()
        text_columns.getColumnCount.return_value = len(cols)
        text_columns.getColumns.return_value = cols
        style.getPropertyValue.return_value = text_columns
        doc.getStyleFamilies().getByName().getByName.return_value = style
        res = PageSetColumns().execute(
            SimpleNamespace(doc=doc), style="Standard", column_count=count, spacing_mm=spacing_mm
        )
        return res, text_columns, style

    # 2 equal columns, twip-equivalent gap (251 and 250 hmm both map to 142 twips): skip write.
    res, tc, style = _run(
        2, 5.0, (SimpleNamespace(Width=32767, LeftMargin=0, RightMargin=251), SimpleNamespace(Width=32768, LeftMargin=250, RightMargin=0))
    )
    assert res == {"status": "ok", "style_name": "Standard", "column_count": 2, "spacing_mm": 5.0}
    tc.setColumnCount.assert_not_called()
    style.setPropertyValue.assert_not_called()

    # 1 column with zero margins (or LibreOffice's 0-column representation): skip write even when spacing_mm is passed.
    res, tc, style = _run(1, 0.0, (SimpleNamespace(Width=65535, LeftMargin=0, RightMargin=0),))
    assert res == {"status": "ok", "style_name": "Standard", "column_count": 1, "spacing_mm": 0.0}
    tc.setColumnCount.assert_not_called()
    style.setPropertyValue.assert_not_called()

    res, tc, style = _run(1, 0.0, ())
    assert res == {"status": "ok", "style_name": "Standard", "column_count": 1, "spacing_mm": 0.0}
    tc.setColumnCount.assert_not_called()
    style.setPropertyValue.assert_not_called()

    # Unequal widths or different gap still write.
    _, tc_unequal, style_unequal = _run(
        2, 5.0, (SimpleNamespace(Width=40000, LeftMargin=0, RightMargin=250), SimpleNamespace(Width=25535, LeftMargin=250, RightMargin=0))
    )
    tc_unequal.setColumnCount.assert_called_once_with(2)
    style_unequal.setPropertyValue.assert_called_once()

    _, tc_gap, style_gap = _run(
        2, 5.0, (SimpleNamespace(Width=32767, LeftMargin=0, RightMargin=350), SimpleNamespace(Width=32768, LeftMargin=350, RightMargin=0))
    )
    tc_gap.setColumnCount.assert_called_once_with(2)
    style_gap.setPropertyValue.assert_called_once()


def test_flag_page_style_undo_cleared_and_page_tools_warn() -> None:
    expected = tr(PAGE_STYLE_UNDO_CLEARED_WARNING)

    # Cleared: prior steps -> empty stack.
    doc_cleared = MagicMock()
    doc_cleared.getUndoManager().getAllUndoActionTitles.return_value = ()
    res: dict[str, object] = {"status": "ok"}
    flag_page_style_undo_cleared(res, doc_cleared, ("Typing",))
    assert res["warning"] == expected

    # Empty before -> no warning.
    res_empty_before: dict[str, object] = {"status": "ok"}
    flag_page_style_undo_cleared(res_empty_before, doc_cleared, ())
    assert "warning" not in res_empty_before

    # Unreadable after -> no warning.
    doc_unreadable = MagicMock()
    doc_unreadable.getUndoManager().getAllUndoActionTitles.side_effect = RuntimeError("fail")
    res_unreadable: dict[str, object] = {"status": "ok"}
    flag_page_style_undo_cleared(res_unreadable, doc_unreadable, ("Typing",))
    assert "warning" not in res_unreadable

    # Still has steps after -> no warning unless cleared=True.
    doc_kept = MagicMock()
    doc_kept.getUndoManager().getAllUndoActionTitles.return_value = ("Typing",)
    res_kept: dict[str, object] = {"status": "ok"}
    flag_page_style_undo_cleared(res_kept, doc_kept, ("Typing",))
    assert "warning" not in res_kept
    flag_page_style_undo_cleared(res_kept, doc_kept, (), cleared=True)
    assert res_kept["warning"] == expected

    # PageSetStyleProperties warns when undo is emptied, silent on no-op.
    style = MagicMock()
    doc = MagicMock()
    doc.getStyleFamilies().getByName().getByName.return_value = style
    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ()]
    ctx = SimpleNamespace(doc=doc)
    res_props = PageSetStyleProperties().execute(ctx, style="Standard", left_margin_mm=20)
    assert res_props["status"] == "ok"
    assert res_props["warning"] == expected

    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ("Typing",)]
    res_noop = PageSetStyleProperties().execute(ctx, style="Standard")
    assert res_noop["status"] == "ok"
    assert "warning" not in res_noop

    # PageSetColumns warns when undo is emptied.
    text_columns = MagicMock()
    text_columns.getColumnCount.return_value = 1
    col1 = MagicMock(RightMargin=0, LeftMargin=0)
    col2 = MagicMock(RightMargin=0, LeftMargin=0)
    text_columns.getColumns.return_value = (col1, col2)
    style.getPropertyValue.return_value = text_columns
    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ()]
    res_cols = PageSetColumns().execute(ctx, style="Standard", column_count=2, spacing_mm=5)
    assert res_cols["status"] == "ok"
    assert res_cols["warning"] == expected


def test_page_set_header_footer_text_error_keeps_reason_and_details() -> None:
    expected = tr(PAGE_STYLE_UNDO_CLEARED_WARNING)
    undo_stack: list[str] = ["Typing"]
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda name: (
        False if name == "HeaderIsOn" else None if name == "HeaderIsDynamicHeight" else MagicMock()
    )
    style.setPropertyValue.side_effect = lambda name, val: undo_stack.clear() if name == "HeaderIsOn" and val else None
    doc = MagicMock()
    doc.getUndoManager().getAllUndoActionTitles.side_effect = lambda: tuple(undo_stack)
    doc.getStyleFamilies().getByName().hasByName.return_value = True
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    with patch("plugin.writer.page.replace_xtext_with_html", side_effect=RuntimeError()):
        res_empty = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>H</p>")
    assert res_empty["status"] == "error"
    assert res_empty["code"] == "TOOL_EXECUTION_ERROR"
    assert res_empty["message"].endswith("RuntimeError")
    assert res_empty["warning"] == expected

    undo_stack[:] = ["Typing"]
    with patch(
        "plugin.writer.page.replace_xtext_with_html",
        side_effect=ToolExecutionError("refused", code="INVALID_PARAM", details={"x": 1}),
    ):
        res_domain = PageSetHeaderFooterText().execute(ctx, style="Standard", region="header", content="<p>H</p>")
    assert res_domain["status"] == "error"
    assert res_domain["code"] == "INVALID_PARAM"
    assert res_domain["details"] == {"x": 1}
    assert res_domain["message"] == "refused"
    assert res_domain["warning"] == expected


def test_page_set_style_properties_skips_equal_values() -> None:
    doc = MagicMock()
    doc.RecordChanges = True
    style = MagicMock()
    # 2499 hmm is 25 mm rounded to Writer's internal twips (1417 twips).
    props = {"LeftMargin": 2499, "IsLandscape": False, "Width": 21000, "Height": 29700}
    style.getPropertyValue.side_effect = props.__getitem__
    doc.getStyleFamilies().getByName().getByName.return_value = style
    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ("Typing",)]
    ctx = SimpleNamespace(doc=doc)

    res = PageSetStyleProperties().execute(ctx, style="Standard", left_margin_mm=25, is_landscape=False)
    assert res["status"] == "ok"
    assert res["updated"] == []
    assert "style_unreviewed" not in res
    assert "warning" not in res
    style.setPropertyValue.assert_not_called()

    # A change that moves to the next twip still writes.
    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ()]
    res_changed = PageSetStyleProperties().execute(ctx, style="Standard", left_margin_mm=25.02)
    assert res_changed["status"] == "ok"
    assert res_changed["updated"] == ["left_margin"]
    style.setPropertyValue.assert_called_once_with("LeftMargin", 2502)


def test_page_set_style_properties_refuses_header_footer_props_when_off() -> None:
    doc = MagicMock()
    style = MagicMock()
    props: dict[str, object] = {"HeaderIsOn": False, "FooterIsOn": False}
    style.getPropertyValue.side_effect = props.get
    doc.getStyleFamilies().getByName().getByName.return_value = style
    ctx = SimpleNamespace(doc=doc)

    res_hdr = PageSetStyleProperties().execute(ctx, style="Standard", header_height_mm=25)
    assert res_hdr["status"] == "error"
    assert "header_height_mm" in res_hdr["message"]
    assert "header_is_on=true" in res_hdr["message"]

    res_ftr = PageSetStyleProperties().execute(ctx, style="Standard", footer_is_shared=False)
    assert res_ftr["status"] == "error"
    assert "footer_is_shared" in res_ftr["message"]

    res_first = PageSetStyleProperties().execute(ctx, style="Standard", first_is_shared=False)
    assert res_first["status"] == "error"
    assert "first_is_shared" in res_first["message"]

    style.setPropertyValue.assert_not_called()

    # Mixed call: valid settings still apply, and skipped ones come back in warnings (not warning).
    doc.getUndoManager().getAllUndoActionTitles.side_effect = [("Typing",), ()]
    res_mixed = PageSetStyleProperties().execute(
        ctx, style="Standard", left_margin_mm=30, header_is_on=False, header_height_mm=0
    )
    assert res_mixed["status"] == "ok"
    assert res_mixed["updated"] == ["left_margin"]
    assert "header_height_mm" in " ".join(res_mixed["warnings"])
    assert "Nothing was changed" not in " ".join(res_mixed["warnings"])
    assert "warning" in res_mixed
    style.setPropertyValue.assert_called_once_with("LeftMargin", 3000)

    # Allowed when enabling the region in the same call.
    res_enable = PageSetStyleProperties().execute(ctx, style="Standard", header_is_on=True, header_height_mm=25)
    assert res_enable["status"] == "ok"
    assert res_enable["updated"] == ["header_is_on", "header_height"]

    # first_is_shared is allowed when either region is on.
    props["FooterIsOn"] = True
    res_first_ok = PageSetStyleProperties().execute(ctx, style="Standard", first_is_shared=False)
    assert res_first_ok["status"] == "ok"
    assert res_first_ok["updated"] == ["first_is_shared"]


def _page_style_choice_doc(*, first_page_style: str, in_use: dict[str, bool]):
    styles = {}
    for name, used in in_use.items():
        style = MagicMock()
        style.isInUse.return_value = used
        styles[name] = style
    family = MagicMock()
    family.hasByName.side_effect = lambda name: name in styles
    family.getByName.side_effect = lambda name: styles[name]
    family.getElementNames.return_value = tuple(styles)
    families = MagicMock()
    families.getByName.return_value = family
    doc = MagicMock()
    doc.getStyleFamilies.return_value = families
    para = MagicMock()
    para.supportsService.side_effect = lambda name: name == "com.sun.star.text.Paragraph"
    para.getPropertyValue.side_effect = lambda prop: first_page_style if prop == "PageStyleName" else None
    text = MagicMock()
    text.createEnumeration.side_effect = lambda: _enum_of([para])
    doc.getText.return_value = text
    return doc, styles


def test_default_page_style_name_keeps_standard_when_a_page_uses_it():
    """Standard stays the omitted-style target while a page uses it, even if the first page does not."""
    doc, _styles = _page_style_choice_doc(
        first_page_style="First Page",
        in_use={"Standard": True, "First Page": True},
    )
    assert default_page_style_name(doc) == "Standard"


def test_default_page_style_name_uses_first_page_when_standard_is_unused():
    """When no page uses Standard, the omitted-style target is the first page's style."""
    doc, _styles = _page_style_choice_doc(
        first_page_style="Converted1",
        in_use={"Standard": False, "Converted1": True},
    )
    assert default_page_style_name(doc) == "Converted1"


def test_header_footer_named_unused_style_notes_that_nothing_shows():
    """A named page style that no page uses is still read, and the result says nothing shows."""
    text_obj = MagicMock()
    text_obj.createEnumeration.side_effect = lambda: _enum_of([_paragraph([_portion("Text")])])
    doc, styles = _page_style_choice_doc(
        first_page_style="Converted1",
        in_use={"Standard": False, "Converted1": True},
    )
    style = styles["Standard"]
    style.getPropertyValue.side_effect = lambda n: True if n.endswith("IsOn") else (500 if "Height" in n else text_obj)
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    prep = prepare_tool_call(
        PageGetHeaderFooterText(),
        ctx,
        "page_get_header_footer_text",
        {"region": "footer", "style": "Standard", "include_images": False},
    )
    assert prep.error is None, prep.error
    with patch("plugin.writer.page.xtext_to_content", return_value="<p>Hidden</p>"):
        res = PageGetHeaderFooterText().execute(ctx, **prep.kwargs)
    assert res["status"] == "ok", res
    assert res["style_name"] == "Standard"
    assert "note" in res
    assert "Converted1" in res["note"]
    assert "nothing shows" in res["note"]


def test_header_footer_omitted_style_uses_first_page_when_standard_unused():
    """Omitting style after schema fill reads the first page when Standard lays out no page."""
    first_text = MagicMock()
    first_text.createEnumeration.side_effect = lambda: _enum_of([_paragraph([_portion("Text")])])
    standard_text = MagicMock()
    standard_text.createEnumeration.side_effect = lambda: _enum_of([_paragraph([_portion("Text")])])
    doc, styles = _page_style_choice_doc(
        first_page_style="Converted1",
        in_use={"Standard": False, "Converted1": True},
    )

    def props_for(text_obj):
        return lambda n: True if n.endswith("IsOn") else (500 if "Height" in n else text_obj)

    styles["Converted1"].getPropertyValue.side_effect = props_for(first_text)
    styles["Standard"].getPropertyValue.side_effect = props_for(standard_text)
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    prep = prepare_tool_call(
        PageGetHeaderFooterText(),
        ctx,
        "page_get_header_footer_text",
        {"region": "footer", "include_images": False},
    )
    assert prep.error is None, prep.error
    with patch("plugin.writer.page.xtext_to_content", side_effect=lambda text, *_a, **_k: (
        "<p>Shown</p>" if text is first_text else "<p>Hidden</p>"
    )):
        res = PageGetHeaderFooterText().execute(ctx, **prep.kwargs)
    assert res["status"] == "ok", res
    assert res["style_name"] == "Converted1"
    assert res["content"] == "<p>Shown</p>"
    assert "note" not in res


def test_page_insert_break_respects_protected_section_on_all_paths():
    """PageInsertBreak refuses PROTECTED_SECTION for before_text, after_text (paragraph and table), and selection."""
    from plugin.writer.edit_locks import EditLock
    from plugin.writer.page import PageInsertBreak
    from plugin.writer.search_normalize import MatchMode

    lock = EditLock("PROTECTED_SECTION", "LockedSec", "Section 'LockedSec' is protected.")
    tool = PageInsertBreak()

    def _run_anchored(before_text=None, after_text=None, table_behind=None, outer_section=None):
        cursor = MagicMock()
        cursor.gotoNextParagraph.return_value = True
        text = MagicMock()
        text.createTextCursorByRange.return_value = cursor
        found = MagicMock()
        found.getText.return_value = text
        doc = MagicMock()
        ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
        with (
            patch("plugin.writer.page.occurrence_range_or_error", return_value=(found, None, MatchMode(True, False))),
            patch("plugin.writer.page._in_text_table", return_value=False),
            patch("plugin.writer.page._table_behind", return_value=table_behind),
            patch("plugin.writer.page.blocking_section", return_value=outer_section),
            patch("plugin.writer.page.edit_lock", return_value=lock) as mock_lock,
            patch("plugin.writer.page._apply_page_break") as mock_apply,
        ):
            kw = {"before_text": before_text, "occurrence": 0} if before_text else {"after_text": after_text, "occurrence": 0}
            res = tool.execute(ctx, **kw)
            return res, mock_lock, mock_apply, cursor

    res, mock_lock, mock_apply, cursor = _run_anchored(before_text="Locked")
    assert res["status"] == "error" and res["code"] == "PROTECTED_SECTION"
    mock_lock.assert_called_once_with(mock_lock.call_args.args[0], cursor)
    mock_apply.assert_not_called()

    # An index whose outermost blocking section is the index itself skips edit_lock.
    index_sec = MagicMock()
    index_sec.getPropertyValue.return_value = object()
    res_toc, mock_lock_toc, mock_apply_toc, _cursor_toc = _run_anchored(after_text="Intro", outer_section=index_sec)
    assert res_toc["status"] == "ok"
    mock_lock_toc.assert_not_called()
    mock_apply_toc.assert_called_once()

    # An index wrapped by a user-protected section has that outer section returned, so edit_lock still runs.
    outer_user_sec = MagicMock()
    outer_user_sec.getPropertyValue.return_value = None
    res_wrapped, mock_lock_wrapped, mock_apply_wrapped, cursor_wrapped = _run_anchored(
        after_text="Sec intro", outer_section=outer_user_sec
    )
    assert res_wrapped["status"] == "error" and res_wrapped["code"] == "PROTECTED_SECTION"
    mock_lock_wrapped.assert_called_once_with(mock_lock_wrapped.call_args.args[0], cursor_wrapped)
    mock_apply_wrapped.assert_not_called()

    tbl = MagicMock()
    cell = MagicMock()
    tbl.getCellByName.return_value = cell
    with patch("plugin.writer.page.writer_named_cells", return_value=["A1"]):
        res, mock_lock, mock_apply, _cursor = _run_anchored(after_text="Lead", table_behind=tbl)
    assert res["status"] == "error" and res["code"] == "PROTECTED_SECTION"
    mock_lock.assert_called_once_with(mock_lock.call_args.args[0], cell, table=tbl)
    mock_apply.assert_not_called()

    sel_cursor = MagicMock()
    sel_text = MagicMock()
    sel_text.createTextCursorByRange.return_value = sel_cursor
    rng = MagicMock()
    rng.getText.return_value = sel_text
    doc = MagicMock()
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    with (
        patch("plugin.writer.page.require_selection_range", return_value=rng),
        patch("plugin.writer.page._in_text_table", return_value=False),
        patch("plugin.writer.page.blocking_section", return_value=None),
        patch("plugin.writer.page.edit_lock", return_value=lock) as mock_lock,
        patch("plugin.writer.page._apply_page_break") as mock_apply,
    ):
        res = tool.execute(ctx)
    assert res["status"] == "error" and res["code"] == "PROTECTED_SECTION"
    mock_lock.assert_called_once_with(doc, sel_cursor)
    mock_apply.assert_not_called()
