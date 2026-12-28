# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""page_get_objects must not clone the view cursor through the body XText.

jumpToEndOfPage can land inside a table cell. Body createTextCursorByRange then
raises RuntimeException: End of content node doesn't have the proper start node.
"""
from unittest.mock import MagicMock

import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.writer import structural
from plugin.writer.structural import GetPageObjects, _at_page_anchor_page


def _empty_named_collection():
    coll = MagicMock()
    coll.getElementNames.return_value = ()
    return coll


def _make_doc(draw=None, tables=None, frames=None):
    doc = MagicMock()
    doc.getGraphicObjects.return_value = _empty_named_collection()
    doc.getTextTables.return_value = tables if tables is not None else _empty_named_collection()
    doc.getTextFrames.return_value = frames if frames is not None else _empty_named_collection()
    if draw is not None:
        doc.getDrawPage.return_value = draw
    return doc


def test_scan_page_reports_custom_shape_type(monkeypatch):
    from types import SimpleNamespace

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    tool = GetPageObjects()
    doc = _make_doc()
    shape = MagicMock()
    shape.supportsService.side_effect = lambda s: s == "com.sun.star.drawing.Shape"

    def _props(name: str):
        if name == "AnchorType":
            return at_page
        if name == "AnchorPageNo":
            return 1
        if name == "CustomShapeGeometry":
            return (SimpleNamespace(Name="Type", Value="rectangle"),)
        raise RuntimeError(f"no {name}")

    shape.getPropertyValue.side_effect = _props
    shape.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    shape.Name = "Box1"
    shape.getString.return_value = "hi"
    shape.getPosition.return_value = MagicMock(X=1, Y=2)
    shape.getSize.return_value = MagicMock(Width=3, Height=4)

    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = shape
    doc.getDrawPage.return_value = draw

    result = tool._scan_page(doc, MagicMock(), 1)
    assert result["shapes"][0]["type"] == "CustomShape"
    assert result["shapes"][0]["custom_shape_type"] == "rectangle"


def test_scan_page_at_page_shape_uses_anchor_page_no_without_view_hop(monkeypatch):
    """AT_PAGE shapes use AnchorPageNo — never _page_at_range / gotoRange."""

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    tool = GetPageObjects()
    doc = _make_doc()

    def _page_shape_props(name: str):
        if name == "AnchorType":
            return at_page
        if name == "AnchorPageNo":
            return 2
        raise RuntimeError(f"no {name}")

    shape = MagicMock()
    shape.getPropertyValue.side_effect = _page_shape_props
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.Name = "PageBox"
    shape.getString.return_value = ""
    pos = MagicMock(X=1, Y=2)
    size = MagicMock(Width=3, Height=4)
    shape.getPosition.return_value = pos
    shape.getSize.return_value = size
    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = shape
    doc.getDrawPage.return_value = draw

    vc = MagicMock()
    result = tool._scan_page(doc, vc, 2)
    assert len(result["shapes"]) == 1
    assert result["shapes"][0]["name"] == "PageBox"
    vc.gotoRange.assert_not_called()


@pytest.mark.parametrize(
    "exc, expect_disposed",
    [
        pytest.param(RuntimeError("position cannot be determined with this method"), False, id="keeps_shape_on_runtime_error"),
        pytest.param(DocumentDisposedError("Document was closed"), True, id="reraises_disposal"),
    ],
)
def test_scan_page_geometry_exception(monkeypatch, exc, expect_disposed):
    """One shape whose position cannot be read must not abort the page (#2028), unless disposed."""
    from types import SimpleNamespace

    at_page = SimpleNamespace(value="AT_PAGE")
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    def anchor_props(name, extra):
        if name == "AnchorType":
            return at_page
        if name == "AnchorPageNo":
            return 2
        if name in extra:
            return extra[name]
        raise RuntimeError("no %s" % name)

    bad = MagicMock()
    bad.getPropertyValue.side_effect = lambda name: anchor_props(name, {})
    bad.getShapeType.return_value = "FrameShape"
    bad.Name = "Fly"
    bad.getString.return_value = ""
    bad.getPosition.side_effect = exc

    pos = SimpleNamespace(X=10, Y=20)
    size = SimpleNamespace(Width=30, Height=40)
    good = MagicMock()
    good.getPropertyValue.side_effect = lambda name: anchor_props(name, {"HoriOrientPosition": pos.X, "VertOrientPosition": pos.Y})
    good.getPosition.return_value = pos
    good.getSize.return_value = size
    good.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    good.Name = "Box"
    good.getString.return_value = ""

    draw = MagicMock()
    draw.getCount.return_value = 2
    draw.getByIndex.side_effect = [bad, good]
    doc = _make_doc(draw=draw)

    if expect_disposed:
        with pytest.raises(DocumentDisposedError):
            GetPageObjects()._scan_page(doc, MagicMock(), 2)
    else:
        result = GetPageObjects()._scan_page(doc, MagicMock(), 2)
        assert [s["name"] for s in result["shapes"]] == ["Fly", "Box"]
        assert result["shapes"][0]["geometry"] is None
        geom = result["shapes"][1]["geometry"]
        assert {k: geom[k] for k in ("x", "y", "width", "height", "position_relative_to")} == {
            "x": 10, "y": 20, "width": 30, "height": 40, "position_relative_to": "anchor",
        }
        assert geom["anchor_type"] == "AT_PAGE"

    bad.getPosition.assert_called_once()


def test_scan_page_at_page_frame_skips_view_hop(monkeypatch):
    """AT_PAGE frames use AnchorPageNo the same way shapes do."""

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)

    frames = MagicMock()
    frames.getElementNames.return_value = ("PageFrame",)
    frame = MagicMock()
    frame.getPropertyValue.side_effect = lambda name: {
        "AnchorType": at_page,
        "AnchorPageNo": 3,
        "Size": MagicMock(Width=400, Height=200),
    }[name]
    frames.getByName.return_value = frame

    tool = GetPageObjects()
    draw = MagicMock()
    draw.getCount.return_value = 0
    doc = _make_doc(draw=draw, frames=frames)

    vc = MagicMock()
    result = tool._scan_page(doc, vc, 3)
    assert result["frames"] == [{"name": "PageFrame", "width_mm": 4, "height_mm": 2}]
    vc.gotoRange.assert_not_called()


def test_at_page_anchor_page_ignores_paragraph_anchor(monkeypatch):
    monkeypatch.setattr(structural, "AT_PAGE", object())
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: 0 if name == "AnchorPageNo" else object()
    assert _at_page_anchor_page(obj) is None


def _quiet_writer(elements):
    """Writer stub whose page scan has nothing to hop, plus a view cursor."""
    from plugin.tests.testing_utils import WriterDocStub

    doc = WriterDocStub(elements)
    empty = _empty_named_collection()
    doc.getGraphicObjects = lambda: empty
    doc.getTextTables = lambda: empty
    doc.getTextFrames = lambda: empty
    draw = MagicMock()
    draw.getCount.return_value = 0
    doc.getDrawPage = lambda: draw
    vc = MagicMock()
    vc.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    doc.getCurrentController = lambda: MagicMock(getViewCursor=lambda: vc)
    return doc


class _RecordingDocumentService:
    """Records the paragraph index page_get_objects resolved, then returns a page."""

    def __init__(self, resolve=None):
        self.seen = []
        self._resolve = resolve

    def resolve_locator(self, doc, locator):
        if self._resolve is not None:
            return self._resolve(doc, locator)
        from plugin.doc.document_helpers import resolve_locator

        return resolve_locator(doc, locator)

    def get_page_for_paragraph(self, _model, para_index):
        self.seen.append(para_index)
        return 5


def test_get_page_objects_missing_heading_text_is_an_error():
    from plugin.tests.testing_utils import ElementStub

    tool = GetPageObjects()
    doc = _quiet_writer([ElementStub("Preamble")])
    svc = _RecordingDocumentService()
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document = svc
    result = tool.execute(ctx, locator="heading_text:Missing")
    assert result["status"] == "error"
    assert "No heading matching 'Missing'" in result["message"]
    assert svc.seen == []


def test_get_page_objects_paragraph_zero_is_a_real_index():
    tool = GetPageObjects()
    draw = MagicMock()
    draw.getCount.return_value = 0
    doc = _make_doc(draw=draw)
    doc.getText.return_value.getStart.side_effect = RuntimeError("leave failed")
    vc = MagicMock()
    vc.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    doc.getCurrentController.return_value = MagicMock(getViewCursor=MagicMock(return_value=vc))
    svc = _RecordingDocumentService(resolve=lambda _doc, _locator: {"para_index": 0})
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document = svc
    result = tool.execute(ctx, locator="paragraph:0")
    assert result["status"] == "ok"
    assert svc.seen == [0]


def test_execute_skips_lock_when_page_hop_fails():
    """Empty page is valid — a failed hop must not lock (or invent a cell)."""
    tool = GetPageObjects()
    own = MagicMock()
    own.createTextCursorByRange.return_value = MagicMock(name="saved")
    body_start = MagicMock(name="body_start")
    body = MagicMock()
    body.getStart.return_value = body_start
    vc = MagicMock()
    vc.getText.return_value = own

    def fail_leave(rng, expand):
        if rng is body_start:
            raise RuntimeError("cannot leave nested XText")

    vc.gotoRange.side_effect = fail_leave
    draw = MagicMock()
    draw.getCount.return_value = 0
    doc = _make_doc(draw=draw)
    doc.getText.return_value = body
    doc.getCurrentController.return_value = MagicMock(getViewCursor=MagicMock(return_value=vc))
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document.get_page_count.return_value = 4
    result = tool.execute(ctx, page=3)
    assert result.get("status") == "ok"
    doc.lockControllers.assert_not_called()
    doc.unlockControllers.assert_not_called()


def test_get_page_objects_paragraph_page_resolution_failure_returns_tool_error():
    """Verify that if get_page_for_paragraph raises ToolExecutionError, execute returns tool error."""
    from plugin.framework.errors import ToolExecutionError

    tool = GetPageObjects()
    doc = MagicMock()
    svc = MagicMock()
    svc.resolve_locator.return_value = {"para_index": 42}
    svc.get_page_for_paragraph.side_effect = ToolExecutionError("Paragraph index 42 not found")

    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document = svc

    res = tool.execute(ctx, locator="paragraph:42")
    assert res.get("status") == "error"
    assert "Paragraph index 42 not found" in res.get("message", "")


def test_scan_page_geometry_as_char_baseline_offset(monkeypatch):
    """AS_CHARACTER objects report anchor-relative x/y; y is the negative baseline offset."""
    from types import SimpleNamespace

    as_char = SimpleNamespace(value="AS_CHARACTER")
    monkeypatch.setattr(structural, "AT_PAGE", object())
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", as_char)
    props = {"AnchorType": as_char, "HoriOrientPosition": 0, "VertOrientPosition": -2000}

    def _props(name):
        if name in props:
            return props[name]
        raise RuntimeError("no %s" % name)

    shape = MagicMock()
    shape.getPropertyValue.side_effect = _props
    shape.getShapeType.return_value = "FrameShape"
    shape.Name = "Pic"
    shape.getString.return_value = ""
    shape.getSize.return_value = SimpleNamespace(Width=3000, Height=2000)
    shape.getPosition.side_effect = RuntimeError("position cannot be determined with this method")
    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = shape
    doc = _make_doc(draw=draw)
    tool = GetPageObjects()
    monkeypatch.setattr(tool, "_page_at_range", lambda *a, **k: 1)

    result = tool._scan_page(doc, MagicMock(), 1)
    assert result["shapes"][0]["geometry"] == {"x": 0, "y": -2000, "width": 3000, "height": 2000, "position_relative_to": "anchor", "anchor_type": "AS_CHARACTER"}


def test_scan_page_geometry_no_orient_props_is_page_relative(monkeypatch):
    """Without orient properties, x/y come from getPosition()."""
    from types import SimpleNamespace

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    def _props(name):
        if name == "AnchorType":
            return at_page
        if name == "AnchorPageNo":
            return 1
        raise RuntimeError("no %s" % name)

    shape = MagicMock()
    shape.getPropertyValue.side_effect = _props
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.Name = "Box"
    shape.getString.return_value = ""
    shape.getSize.return_value = SimpleNamespace(Width=5, Height=6)
    shape.getPosition.return_value = SimpleNamespace(X=7, Y=8)
    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = shape
    doc = _make_doc(draw=draw)

    result = GetPageObjects()._scan_page(doc, MagicMock(), 1)
    assert result["shapes"][0]["geometry"] == {"x": 7, "y": 8, "width": 5, "height": 6, "position_relative_to": "page"}


def test_execute_page_zero_scans_first_page(monkeypatch):
    from types import SimpleNamespace

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: (
        at_page if name == "AnchorType"
        else 1 if name == "AnchorPageNo"
        else SimpleNamespace(Width=100, Height=200) if name == "Size"
        else ""
    )
    graphics = MagicMock()
    graphics.getElementNames.return_value = ("FirstPagePic",)
    graphics.getByName.return_value = graphic

    draw = MagicMock()
    draw.getCount.return_value = 0
    doc = _make_doc(draw=draw)
    doc.getGraphicObjects.return_value = graphics
    vc = MagicMock()
    doc.getCurrentController.return_value = MagicMock(getViewCursor=MagicMock(return_value=vc))
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document.get_page_count.return_value = 2

    res0 = GetPageObjects().execute(ctx, page=0)
    assert res0["status"] == "ok"
    assert res0["page"] == 0
    assert [i["name"] for i in res0["images"]] == ["FirstPagePic"]

    res1 = GetPageObjects().execute(ctx, page=1)
    assert res1["status"] == "ok"
    assert res1["page"] == 1
    assert res1["images"] == []


def test_execute_negative_page_is_error():
    ctx = MagicMock()
    ctx.doc = _make_doc()
    res = GetPageObjects().execute(ctx, page=-1)
    assert res["status"] == "error"
    assert "non-negative" in res["message"]


def test_execute_page_count_unresolved_is_error():
    ctx = MagicMock()
    ctx.doc = _make_doc()
    ctx.services.document.get_page_count.return_value = 0
    res = GetPageObjects().execute(ctx, page=0)
    assert res["status"] == "error"
    assert "Cannot resolve page count" in res["message"]


def test_scan_page_lists_grouped_text_box_frame(monkeypatch):
    from types import SimpleNamespace

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    frame = MagicMock()
    frame.getName.return_value = "Frame1"
    frame.getPropertyValue.side_effect = (
        lambda p: SimpleNamespace(Width=3000, Height=2000) if p == "Size" else None
    )

    child = MagicMock()
    child.Name = "S0"
    child.getName.return_value = "S0"
    child.supportsService.return_value = False
    child.getPropertyValue.side_effect = lambda p: {"TextBox": True, "TextBoxContent": frame}.get(p)

    group = MagicMock()
    group.Name = "Grp"
    group.getName.return_value = "Grp"
    group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    group.supportsService.side_effect = lambda svc: svc == "com.sun.star.drawing.GroupShape"
    group.getCount.return_value = 1
    group.getByIndex.return_value = child
    group.getSize.return_value = SimpleNamespace(Width=3000, Height=2000)
    group.getPosition.return_value = SimpleNamespace(X=10, Y=20)
    group.getPropertyValue.side_effect = lambda p: {"AnchorType": at_page, "AnchorPageNo": 2}.get(
        p, False if p == "TextBox" else None
    )

    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = group
    doc = _make_doc(draw=draw)

    result = GetPageObjects()._scan_page(doc, MagicMock(), 2)
    assert result["frames"] == [
        {"name": "Frame1", "width_mm": 30, "height_mm": 20, "shape_index": "0.0", "shape_name": "S0"}
    ]
    assert [s["name"] for s in result["shapes"]] == ["Grp"]


@pytest.mark.parametrize(
    "exc, expect_disposed",
    [
        pytest.param(RuntimeError("bad TextBoxContent"), False, id="skips_frame_on_runtime_error"),
        pytest.param(DocumentDisposedError("Document was closed"), True, id="reraises_disposal"),
    ],
)
def test_scan_page_text_box_frame_read_failure(monkeypatch, exc, expect_disposed):
    from types import SimpleNamespace

    at_page = object()
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", object())
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())

    def _props(p: str):
        if p == "AnchorType":
            return at_page
        if p == "AnchorPageNo":
            return 2
        if p == "TextBox":
            return True
        if p == "TextBoxContent":
            raise exc
        raise RuntimeError(p)

    shape = MagicMock()
    shape.Name = "BrokenBox"
    shape.getName.return_value = "BrokenBox"
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.getString.return_value = ""
    shape.getSize.return_value = SimpleNamespace(Width=100, Height=200)
    shape.getPosition.return_value = SimpleNamespace(X=0, Y=0)
    shape.getPropertyValue.side_effect = _props

    draw = MagicMock()
    draw.getCount.return_value = 1
    draw.getByIndex.return_value = shape
    doc = _make_doc(draw=draw)

    if expect_disposed:
        with pytest.raises(DocumentDisposedError):
            GetPageObjects()._scan_page(doc, MagicMock(), 2)
    else:
        result = GetPageObjects()._scan_page(doc, MagicMock(), 2)
        assert [s["name"] for s in result["shapes"]] == ["BrokenBox"]
        assert result["frames"] == []


def test_get_page_objects_no_view_cursor_wins_over_unresolved_page_count():
    tool = GetPageObjects()
    doc = _make_doc()
    doc.getCurrentController.return_value.getViewCursor.side_effect = AttributeError("getViewCursor")
    doc_svc = MagicMock()
    doc_svc.get_page_count.return_value = 0
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.document = doc_svc

    res = tool.execute(ctx, page=0)
    assert res["status"] == "error"
    assert "Cannot resolve view cursor page:" in res["message"]


def test_scan_page_header_footer_shapes_once_with_working_index_and_location(monkeypatch):
    from types import SimpleNamespace
    from plugin.doc import text_helpers
    from plugin.draw import tree as tree_mod
    from plugin.writer import match_location

    at_page = SimpleNamespace(value="AT_PAGE")
    at_para = SimpleNamespace(value="AT_PARAGRAPH")
    monkeypatch.setattr(structural, "AT_PAGE", at_page)
    monkeypatch.setattr(structural, "AT_PARAGRAPH", at_para)
    monkeypatch.setattr(structural, "AT_CHARACTER", object())
    monkeypatch.setattr(structural, "AS_CHARACTER", object())
    monkeypatch.setattr(text_helpers, "uno_same", lambda a, b: a is b)
    monkeypatch.setattr(tree_mod, "uno_same", lambda a, b: a is b)
    monkeypatch.setattr(match_location, "uno_same", lambda a, b: a is b)
    monkeypatch.setattr(structural, "uno_same", lambda a, b: a is b)

    class _Enum:
        def __init__(self, items):
            self._it = iter(items)
            self._next = None
            self._has = False
            self._advance()

        def _advance(self):
            try:
                self._next = next(self._it)
                self._has = True
            except StopIteration:
                self._has = False

        def hasMoreElements(self):
            return self._has

        def nextElement(self):
            v = self._next
            self._advance()
            return v

    class _HFText:
        def __init__(self):
            self.masters = []

        def getImplementationName(self):
            return "SwXHeadFootText"

        def createEnumeration(self):
            para = SimpleNamespace(
                supportsService=lambda service: service == "com.sun.star.text.Paragraph",
                createContentEnumeration=lambda _s: _Enum(self.masters),
                createEnumeration=lambda: _Enum([]),
            )
            return _Enum([para])

    header_text = _HFText()
    first_header_text = _HFText()
    footer_text = _HFText()

    def _make_hf_shape(name, stype, hftext, text=""):
        s = MagicMock()
        s.Name = name
        s.getName.return_value = name
        s.getShapeType.return_value = stype
        s.getString.return_value = text
        s.getPosition.return_value = SimpleNamespace(X=0, Y=100)
        s.getSize.return_value = SimpleNamespace(Width=8000, Height=10)
        s.getAnchor.return_value = SimpleNamespace(getText=lambda: hftext)
        def _shape_props(p):
            vals = {
                "AnchorType": at_para,
                "HoriOrientPosition": 0,
                "VertOrientPosition": 100,
                "TextBox": False,
            }
            if p in vals:
                return vals[p]
            raise RuntimeError(p)

        s.getPropertyValue.side_effect = _shape_props
        return s

    hl_c0 = _make_hf_shape("HL", "com.sun.star.drawing.LineShape", header_text)
    hl_m = _make_hf_shape("HL", "com.sun.star.drawing.LineShape", header_text)
    fh_m = _make_hf_shape("FH", "com.sun.star.drawing.LineShape", first_header_text)
    ft_c0 = _make_hf_shape("FT", "com.sun.star.drawing.TextShape", footer_text, "Footer")
    ft_m = _make_hf_shape("FT", "com.sun.star.drawing.TextShape", footer_text, "Footer")
    header_text.masters = [hl_m]
    first_header_text.masters = [fh_m]
    footer_text.masters = [ft_m]

    items = [hl_c0, hl_m, fh_m, ft_c0, ft_m]
    draw = MagicMock()
    draw.getImplementationName.return_value = "SwFmDrawPage"
    draw.getCount.return_value = len(items)
    draw.getByIndex.side_effect = lambda idx: items[idx]

    style = SimpleNamespace(
        Name="Standard",
        isInUse=lambda: True,
        HeaderText=header_text,
        HeaderTextLeft=header_text,
        HeaderTextRight=header_text,
        HeaderTextFirst=first_header_text,
        FooterText=footer_text,
        FooterTextLeft=footer_text,
        FooterTextRight=footer_text,
        FooterTextFirst=footer_text,
        getPropertyValue=lambda p: {
            "HeaderIsOn": True,
            "HeaderIsShared": True,
            "FooterIsOn": True,
            "FooterIsShared": True,
            "FirstIsShared": False,
            "HeaderText": header_text,
            "HeaderTextFirst": first_header_text,
            "FooterText": footer_text,
            "FooterTextFirst": footer_text,
        }[p],
    )
    page_styles = MagicMock()
    page_styles.getCount.return_value = 1
    page_styles.getByIndex.return_value = style
    page_styles.getByName.return_value = style

    doc = _make_doc(draw=draw)
    doc.getStyleFamilies.return_value.getByName.return_value = page_styles

    cur_page = {"p": 1}
    vc = MagicMock()

    def _jump(p):
        cur_page["p"] = p
        return True

    vc.jumpToPage.side_effect = _jump
    vc.getPage.side_effect = lambda: cur_page["p"]
    vc.getPropertyValue.side_effect = lambda p: "Standard" if p == "PageStyleName" else None

    tool = GetPageObjects()
    p1 = tool._scan_page(doc, vc, 1)
    assert [(s["name"], s["index"], s["location"]) for s in p1["shapes"]] == [
        ("FH", 2, "header"),
        ("FT", 4, "footer"),
    ]
    p2 = tool._scan_page(doc, vc, 2)
    assert [(s["name"], s["index"], s["location"]) for s in p2["shapes"]] == [
        ("HL", 1, "header"),
        ("FT", 4, "footer"),
    ]
