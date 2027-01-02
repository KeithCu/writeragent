# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for visual helpers."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from com.sun.star.awt import Point, Size
from com.sun.star.awt.FontSlant import ITALIC, NONE, OBLIQUE
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import (
    AS_CHARACTER,
    AT_CHARACTER,
    AT_PAGE,
    AT_PARAGRAPH,
)

from plugin.doc.text_helpers import is_writer_layout_copy, uno_same
from plugin.doc.visual_helpers import (
    DRAW_GRAPHIC_SERVICE,
    apply_character_properties,
    delete_graphic,
    get_active_draw_page,
    graphic_objects_in_selection,
    list_graphic_objects,
    remove_graphic_from_draw_pages,
    selected_graphic_object,
)
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, with_native_doc
from plugin.vision import vision_runner
from plugin.writer.images.image_tools import (
    export_graphic_object_to_bytes,
    graphic_from_bytes,
    insert_image_at_locator,
)
from tests.writer.doc_builders import (
    accept_all_changes,
    list_redline_types,
    reject_all_changes,
)


@native_test
@with_native_doc("writer")
def test_apply_character_properties_italic_uses_font_slant_italic(ctx, doc):
    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "Hello", False)
    cursor.gotoStart(False)
    cursor.gotoEnd(True)

    results = apply_character_properties(cursor, italic=True)
    assert results.get("CharPosture") is True
    posture = cursor.getPropertyValue("CharPosture")
    assert posture == ITALIC
    assert posture != OBLIQUE

    results = apply_character_properties(cursor, italic=False)
    assert results.get("CharPosture") is True
    assert cursor.getPropertyValue("CharPosture") == NONE


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_list_active_page_and_remove_uno(ctx: Any, doc: Any) -> None:
    controller = doc.getCurrentController()
    sheet = controller.getActiveSheet()
    page = sheet.getDrawPage()
    count_before = page.getCount()
    shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    other = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    page.add(shape)
    page.add(other)
    try:
        shape.setName("Logo")
        other.setName("Logo")

        items = list_graphic_objects(doc)
        assert any(
            item[0] == "Logo"
            and getattr(item, "sheet_index", None) == 0
            and getattr(item, "sheet_name", None) == sheet.getName()
            for item in items
        )
        assert get_active_draw_page(doc) == page

        # page.getByIndex returns a fresh wrapper distinct in Python identity from shape;
        # remove_graphic_from_draw_pages matches it via UNO identity (PyUNO_cmp), and
        # leaves the same-name sibling untouched when called again with the removed shape.
        removed_wrapper = page.getByIndex(count_before)
        assert remove_graphic_from_draw_pages(doc, removed_wrapper) is True
        assert page.getCount() == count_before + 1
        assert remove_graphic_from_draw_pages(doc, removed_wrapper) is False
        assert page.getCount() == count_before + 1
        assert page.getByIndex(count_before) == other
    finally:
        while page.getCount() > count_before:
            page.remove(page.getByIndex(page.getCount() - 1))


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_current_page_list_select_remove_uno(ctx: Any, doc: Any) -> None:
    controller = doc.getCurrentController()
    page = controller.getCurrentPage()
    shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    page.add(shape)
    shape.setName("Logo")

    controller.select(shape)
    assert selected_graphic_object(doc) == shape
    assert [name for name, _shape in list_graphic_objects(doc)] == ["Logo"]
    assert get_active_draw_page(doc) == page

    count_before = page.getCount()
    assert remove_graphic_from_draw_pages(doc, page.getByIndex(count_before - 1)) is True
    assert page.getCount() == count_before - 1


@native_test
@with_native_doc("writer")
def test_writer_active_draw_page_is_document_draw_page_uno(ctx: Any, doc: Any) -> None:
    assert doc.getCurrentController() is not None
    assert get_active_draw_page(doc) == doc.getDrawPage()


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_tracked_anchor_types_reject_and_accept_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Anchor text", False)

    for anchor_type in (AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH):
        graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
        graphic.setName(f"Pic_{anchor_type.value}")
        graphic.setPropertyValue("AnchorType", anchor_type)
        name = graphic.getName()

        doc.setPropertyValue("RecordChanges", True)
        try:
            assert delete_graphic(ctx, doc, graphic) is True
            assert list_redline_types(doc) == ["Delete"]
            assert doc.getGraphicObjects().hasByName(name) is True

            reject_all_changes(doc, ctx)
            assert doc.getGraphicObjects().hasByName(name) is True

            target = doc.getGraphicObjects().getByName(name)
            assert delete_graphic(ctx, doc, target) is True
            accept_all_changes(doc, ctx)
            assert doc.getGraphicObjects().hasByName(name) is False
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_adjacent_as_char_pictures_both_succeed_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    g1 = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    g1.setName("Adj1")
    g2 = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    g2.setName("Adj2")
    g1.setPropertyValue("AnchorType", AS_CHARACTER)
    g2.setPropertyValue("AnchorType", AS_CHARACTER)

    doc.setPropertyValue("RecordChanges", True)
    try:
        assert delete_graphic(ctx, doc, g1) is True
        assert delete_graphic(ctx, doc, g2) is True
        assert list_redline_types(doc) == ["Delete"]

        reject_all_changes(doc, ctx)
        assert doc.getGraphicObjects().hasByName("Adj1") is True
        assert doc.getGraphicObjects().hasByName("Adj2") is True

        assert delete_graphic(ctx, doc, doc.getGraphicObjects().getByName("Adj1")) is True
        assert delete_graphic(ctx, doc, doc.getGraphicObjects().getByName("Adj2")) is True
        accept_all_changes(doc, ctx)
        assert doc.getGraphicObjects().hasByName("Adj1") is False
        assert doc.getGraphicObjects().hasByName("Adj2") is False
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_preserves_view_selection_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Keep this selected\n", False)
    graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    graphic.setName("SelPic")

    sel_cur = text.createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.goRight(4, True)
    controller = doc.getCurrentController()
    controller.select(sel_cur)

    doc.setPropertyValue("RecordChanges", True)
    try:
        assert delete_graphic(ctx, doc, graphic) is True
        assert controller.getSelection().getByIndex(0).getString() == "Keep"
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_untrackable_raises_and_keeps_image_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    graphic.setName("ProtectedPic")
    graphic.setPropertyValue("ContentProtected", True)

    shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    doc.getDrawPage().add(shape)
    shape.setName("DrawPic")

    doc.setPropertyValue("RecordChanges", True)
    try:
        try:
            delete_graphic(ctx, doc, graphic)
            raise AssertionError("Expected ToolExecutionError for ContentProtected picture")
        except ToolExecutionError as exc:
            assert exc.code == "IMAGE_DELETE_NOT_TRACKABLE"
        assert doc.getGraphicObjects().hasByName("ProtectedPic") is True

        try:
            delete_graphic(ctx, doc, shape)
            raise AssertionError("Expected ToolExecutionError for GraphicObjectShape")
        except ToolExecutionError as exc:
            assert exc.code == "IMAGE_DELETE_NOT_TRACKABLE"
        assert any(name == "DrawPic" for name, _obj in list_graphic_objects(doc))
        assert list_redline_types(doc) == []
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_hidden_section_refuses_and_keeps_text_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Keep this body text\n", False)

    sec_cur = text.createTextCursor()
    sec_cur.gotoEnd(False)
    section = doc.createInstance("com.sun.star.text.TextSection")
    section.setName("HiddenSec")
    text.insertTextContent(sec_cur, section, False)
    sec_anchor = text.createTextCursorByRange(section.getAnchor())
    sec_anchor.collapseToEnd()
    doc.getCurrentController().select(sec_anchor)

    graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    graphic.setName("HiddenPic")
    section.setPropertyValue("IsVisible", False)

    body_sel = text.createTextCursor()
    body_sel.gotoStart(False)
    body_sel.goRight(4, True)
    doc.getCurrentController().select(body_sel)

    doc.setPropertyValue("RecordChanges", True)
    try:
        try:
            delete_graphic(ctx, doc, graphic)
            raise AssertionError("Expected ToolExecutionError for hidden-section picture")
        except ToolExecutionError as exc:
            assert exc.code == "IMAGE_DELETE_NOT_TRACKABLE"
        assert list_redline_types(doc) == []
        assert "Keep this body text" in text.getString()
        assert doc.getGraphicObjects().hasByName("HiddenPic") is True
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_recording_off_removes_immediately_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    graphic.setName("LivePic")
    name = graphic.getName()

    doc.setPropertyValue("RecordChanges", False)
    assert delete_graphic(ctx, doc, graphic) is False
    assert doc.getGraphicObjects().hasByName(name) is False


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_graphic_page_anchored_uno(ctx: Any, doc: Any) -> None:
    logo = logo_32_path()
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Keep this body text", False)

    graphic = insert_image_at_locator(ctx, doc, logo, width_mm=10, height_mm=10)
    graphic.setName("PagePic")
    graphic.setPropertyValue("AnchorType", AT_PAGE)
    graphic.setPropertyValue("AnchorPageNo", 1)
    assert graphic.getAnchor() is None
    expected_body = text.getString()

    doc.setPropertyValue("RecordChanges", False)
    assert delete_graphic(ctx, doc, graphic) is False
    assert doc.getGraphicObjects().hasByName("PagePic") is False

    doc.getUndoManager().undo()
    assert doc.getGraphicObjects().hasByName("PagePic") is True
    assert doc.getGraphicObjects().getByName("PagePic").getPropertyValue("AnchorType") == AT_PAGE

    page = doc.getDrawPage()
    count_before = page.getCount()
    shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    page.add(shape)
    shape.setName("PageDrawPic")
    shape.setPropertyValue("AnchorType", AT_PAGE)
    shape.setPropertyValue("AnchorPageNo", 1)
    assert shape.getAnchor() is None
    assert delete_graphic(ctx, doc, shape) is False
    assert page.getCount() == count_before
    assert text.getString() == expected_body


@native_test
@with_native_doc("writer", reuse=False)
def test_list_graphic_objects_header_picture_listed_once_uno(ctx: Any, doc: Any) -> None:
    """A header GraphicObjectShape on a 3-page doc is listed once at its real master slot."""
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("HeaderIsShared", True)
    header_text = page_style.getPropertyValue("HeaderText")

    shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
    size = Size()
    size.Width, size.Height = 3000, 1000
    shape.setSize(size)
    shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
    shape.setName("HeaderDrawPic")
    header_text.insertTextContent(header_text.getStart(), shape, False)

    body = doc.getText()
    cursor = body.createTextCursor()
    body.insertString(cursor, "Page 1", False)
    for num in (2, 3):
        body.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        body.insertString(cursor, f"Page {num}", False)

    doc.getCurrentController().getViewCursor().jumpToLastPage()
    assert doc.getDrawPage().getCount() == 3

    items = list_graphic_objects(doc)
    assert len(items) == 1
    assert items[0][0] == "HeaderDrawPic"
    assert items[0].shape_index == 2
    assert uno_same(items[0][1], shape)


@native_test
@with_native_doc("writer", reuse=False)
def test_selected_header_picture_layout_copy_maps_to_master_uno(ctx: Any, doc: Any) -> None:
    """Selecting a header picture layout copy returns that picture's master so Graphic export can run."""
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("HeaderIsShared", True)
    header_text = page_style.getPropertyValue("HeaderText")

    with open(logo_32_path(), "rb") as fh:
        png = fh.read()

    def _header_picture(x: int) -> Any:
        shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
        size = Size()
        size.Width, size.Height = 3000, 1000
        shape.setSize(size)
        pos = Point()
        pos.X, pos.Y = x, 0
        shape.setPosition(pos)
        shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
        shape.setPropertyValue("Graphic", graphic_from_bytes(ctx, png))
        shape.setName("HeaderDrawPic")
        header_text.insertTextContent(header_text.getStart(), shape, False)
        return shape

    first = _header_picture(0)
    second = _header_picture(4000)

    body = doc.getText()
    cursor = body.createTextCursor()
    body.insertString(cursor, "Page 1", False)
    for num in (2, 3):
        body.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        body.insertString(cursor, f"Page {num}", False)

    doc.getCurrentController().getViewCursor().jumpToLastPage()
    page = doc.getDrawPage()
    assert page.getCount() == 6

    cache: list[tuple[Any, list[Any]]] = []
    copies_by_master: dict[int, Any] = {}
    for i in range(page.getCount()):
        slot = page.getByIndex(i)
        if not is_writer_layout_copy(slot, cache):
            continue
        slot_x = slot.getPosition().X
        if slot_x == first.getPosition().X:
            copies_by_master[0] = slot
        elif slot_x == second.getPosition().X:
            copies_by_master[1] = slot
    assert set(copies_by_master) == {0, 1}
    assert not uno_same(copies_by_master[0], first)
    assert not uno_same(copies_by_master[1], second)

    controller = doc.getCurrentController()
    for copy, master in ((copies_by_master[0], first), (copies_by_master[1], second)):
        controller.select(copy)
        selected = selected_graphic_object(doc)
        assert selected is not None
        assert uno_same(selected, master)
        assert not is_writer_layout_copy(selected, [])

        pairs = graphic_objects_in_selection(doc)
        assert len(pairs) == 1
        assert pairs[0][0] == "HeaderDrawPic"
        assert uno_same(pairs[0][1], master)

        exported = export_graphic_object_to_bytes(ctx, selected)
        assert exported


@native_test
@with_native_doc("writer", reuse=False)
def test_graphic_objects_in_selection_deduplicates_header_copies_uno(ctx: Any, doc: Any) -> None:
    """Two copies of one header picture produce one OCR run; distinct same-named copies stay separate."""
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("HeaderIsShared", True)
    header_text = page_style.getPropertyValue("HeaderText")

    with open(logo_32_path(), "rb") as fh:
        png = fh.read()

    def _header_picture(x: int) -> Any:
        shape = doc.createInstance(DRAW_GRAPHIC_SERVICE)
        size = Size()
        size.Width, size.Height = 3000, 1000
        shape.setSize(size)
        pos = Point()
        pos.X, pos.Y = x, 0
        shape.setPosition(pos)
        shape.setPropertyValue("AnchorType", AT_PARAGRAPH)
        shape.setPropertyValue("Graphic", graphic_from_bytes(ctx, png))
        shape.setName("HeaderDrawPic")
        header_text.insertTextContent(header_text.getStart(), shape, False)
        return shape

    first = _header_picture(0)

    body = doc.getText()
    cursor = body.createTextCursor()
    body.insertString(cursor, "Page 1", False)
    for num in (2, 3):
        body.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.setPropertyValue("BreakType", PAGE_BEFORE)
        body.insertString(cursor, f"Page {num}", False)

    controller = doc.getCurrentController()
    controller.getViewCursor().jumpToLastPage()
    page = doc.getDrawPage()
    assert page.getCount() == 3

    cache: list[tuple[Any, list[Any]]] = []
    copies = [page.getByIndex(i) for i in range(page.getCount()) if is_writer_layout_copy(page.getByIndex(i), cache)]
    assert len(copies) == 2

    def _select_shapes(shapes: list[Any]) -> None:
        coll = ctx.ServiceManager.createInstanceWithContext("com.sun.star.drawing.ShapeCollection", ctx)
        for shape in shapes:
            coll.add(shape)
        assert controller.select(coll)

    _select_shapes(copies)
    pairs = graphic_objects_in_selection(doc)
    assert len(pairs) == 1
    assert pairs[0][0] == "HeaderDrawPic"
    assert uno_same(pairs[0][1], first)

    ocr_calls: list[str] = []
    insert_calls: list[str] = []

    def _fake_run_vision(_ctx: Any, spec: dict[str, Any], _image_bytes: bytes, context: Any = None, cancel: Any = None) -> dict[str, Any]:
        ocr_calls.append(spec["helper"])
        return {"status": "ok", "helper": spec["helper"], "full_text": "Header Text", "html": "<p>Header Text</p>", "metrics": {}, "warnings": []}

    def _fake_insert(_ctx: Any, _doc: Any, _result: dict[str, Any], *, params: Any = None, graphic: Any = None) -> tuple[str, bool]:
        insert_calls.append(params["image_name"])
        return ("inserted", False)

    with (
        patch.object(vision_runner, "run_vision", side_effect=_fake_run_vision),
        patch.object(vision_runner.vision_egress, "insert_vision_result", side_effect=_fake_insert),
    ):
        res = vision_runner.run_and_insert_vision_for_selection(ctx, doc, helper="extract_text")
    assert ocr_calls == ["extract_text"]
    assert insert_calls == ["HeaderDrawPic"]
    assert res["images_processed"] == 1
    assert res["image_names"] == ["HeaderDrawPic"]
    assert res["full_text"] == "Header Text"

    _select_shapes([copies[0], first])
    copy_and_master = graphic_objects_in_selection(doc)
    assert len(copy_and_master) == 1
    assert uno_same(copy_and_master[0][1], first)

    second = _header_picture(4000)
    controller.getViewCursor().jumpToFirstPage()
    controller.getViewCursor().jumpToLastPage()
    page = doc.getDrawPage()
    assert page.getCount() == 6

    cache = []
    first_copy = None
    second_copy = None
    for i in range(page.getCount()):
        slot = page.getByIndex(i)
        if not is_writer_layout_copy(slot, cache):
            continue
        if slot.getPosition().X == first.getPosition().X:
            first_copy = slot
        elif slot.getPosition().X == second.getPosition().X:
            second_copy = slot
    assert first_copy is not None and second_copy is not None

    _select_shapes([first_copy, second_copy])
    distinct_pairs = graphic_objects_in_selection(doc)
    assert len(distinct_pairs) == 2
    assert any(uno_same(g, first) for _n, g in distinct_pairs)
    assert any(uno_same(g, second) for _n, g in distinct_pairs)
