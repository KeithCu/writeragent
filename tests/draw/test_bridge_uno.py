# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native checks for slide insert index and chat-context page identity."""

import json

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.draw.draw_tool_helpers import settled_shapes
from com.sun.star.awt import Point, Size


def _exec(doc, ctx, name, args):
    res = TestingFactory.execute_tool(doc, ctx, name, args, doc_type="impress")
    return res if isinstance(res, dict) else json.loads(res)


def _names(pages):
    return [pages.getByIndex(i).Name for i in range(pages.getCount())]


def _rename(page, name):
    page.Name = name


@native_test
@with_native_doc("impress")
def test_add_slide_page_zero_shifts_existing_and_reports_zero(ctx, doc):
    """slide_add(page=0) must occupy index 0 and point follow-up tools there."""
    pages = doc.getDrawPages()
    first = pages.getByIndex(0)
    _rename(first, "KEEP")
    marker = doc.createInstance("com.sun.star.drawing.RectangleShape")
    marker.setPosition(Point(100, 100))
    marker.setSize(Size(1000, 800))
    first.add(marker)
    marker.Name = "MARKER"
    kept_shapes = first.getCount()

    added = _exec(doc, ctx, "slide_add", {"page": 0, "layout": "blank"})
    assert added.get("status") == "ok", added
    assert added.get("active_page_index") == 0, added
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "KEEP"
    assert pages.getByIndex(1).getCount() == kept_shapes
    new_page = pages.getByIndex(0)
    assert new_page.Name != "KEEP"

    def _has_marker(page) -> bool:
        return any(getattr(shape, "Name", "") == "MARKER" for shape in settled_shapes(page))

    assert _has_marker(pages.getByIndex(1)), "existing slide lost its shape during insert at 0"
    assert not _has_marker(new_page), "new slide at 0 took the previous slide's shape"

    current = doc.getCurrentController().getCurrentPage()
    assert current is not None
    # Follow-up tools use the controller page. It must be the new slide.
    from plugin.framework.uno_context import uno_same

    assert uno_same(current, new_page), "controller stayed on the pre-insert slide"
    shaped = _exec(
        doc,
        ctx,
        "shape_upsert",
        {"action": "create", "shape_type": "rectangle", "x": 200, "y": 200, "width": 1000, "height": 500},
    )
    assert shaped.get("status") == "ok", shaped
    assert shaped.get("page") == 0, shaped
    assert _has_marker(pages.getByIndex(1))
    assert not _has_marker(pages.getByIndex(0))
    assert pages.getByIndex(0).getCount() == shaped.get("shape_count_after")


@native_test
@with_native_doc("impress")
def test_add_slide_middle_index_matches_reported_active_page(ctx, doc):
    pages = doc.getDrawPages()
    _rename(pages.getByIndex(0), "A")
    _exec(doc, ctx, "slide_add", {"layout": "blank"})
    _rename(pages.getByIndex(1), "B")
    _exec(doc, ctx, "slide_add", {"layout": "blank"})
    _rename(pages.getByIndex(2), "C")

    added = _exec(doc, ctx, "slide_add", {"page": 1, "layout": "blank"})
    assert added.get("status") == "ok", added
    assert added.get("active_page_index") == 1, added
    assert _names(pages)[0] == "A"
    assert _names(pages)[2] == "B"
    assert _names(pages)[3] == "C"
    assert _names(pages)[1] not in ("A", "B", "C")
    from plugin.framework.uno_context import uno_same

    current = doc.getCurrentController().getCurrentPage()
    assert uno_same(current, pages.getByIndex(1))


@native_test
@with_native_doc("impress")
def test_insert_slide_from_master_uses_real_index(ctx, doc):
    """Insert after slide 0 on a two-slide deck must sit at index 1, not the end."""
    from plugin.draw.bridge import DrawBridge

    pages = doc.getDrawPages()
    _rename(pages.getByIndex(0), "A")
    bridge = DrawBridge(doc)
    _page, idx = bridge.insert_slide_from_master(after_index=0, switch=True)
    assert idx == 1
    _rename(pages.getByIndex(1), "NEW")
    assert _names(pages) == ["A", "NEW"]


@native_test
@with_native_doc("impress")
def test_draw_context_active_slide_index_matches_controller(ctx, doc):
    from plugin.draw.bridge import DrawBridge, get_draw_context_for_chat
    from plugin.framework.uno_context import uno_same

    pages = doc.getDrawPages()
    bridge = DrawBridge(doc)
    bridge.create_slide(None, switch=True)
    current = doc.getCurrentController().getCurrentPage()
    real = -1
    for i in range(pages.getCount()):
        if uno_same(pages.getByIndex(i), current):
            real = i
            break
    assert real >= 0
    text = get_draw_context_for_chat(doc, 8000)
    assert "Active Slide Index: %d" % real in text
    assert "Active Slide Index: -1" not in text
    assert "Slide Size: width=" in text
    assert "(1/100 mm)" in text


@native_test
@with_native_doc("impress")
def test_move_and_front_insert_keep_unnamed_slides_unnamed(ctx, doc):
    from plugin.draw.bridge import DrawBridge

    pages = doc.getDrawPages()
    while pages.getCount() < 4:
        pages.insertNewByIndex(pages.getCount() - 1)
    _rename(pages.getByIndex(1), "Named")

    bridge = DrawBridge(doc)
    assert bridge.move_slide(0, 3) is True
    bridge.create_slide(0, switch=False)
    pages.insertNewByIndex(0)

    assert _names(pages) == ["page1", "page2", "Named", "page4", "page5", "page6"]


@native_test
@with_native_doc("impress")
def test_shape_text_and_has_text_on_impress_shapes(ctx, doc):
    """Pin shape_has_text and shape_text against real Impress UNO shapes."""
    from plugin.draw.bridge import find_notes_shape, shape_has_text, shape_text

    page = doc.getDrawPages().getByIndex(0)

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.setPosition(Point(1000, 1000))
    rect.setSize(Size(3000, 1500))
    page.add(rect)
    rect.setString("hello")
    assert shape_has_text(rect) is True
    assert shape_text(rect) == "hello"

    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.setPosition(Point(1000, 3000))
    line.setSize(Size(3000, 0))
    page.add(line)
    assert shape_has_text(line) is True
    assert shape_text(line) == ""

    measure = doc.createInstance("com.sun.star.drawing.MeasureShape")
    measure.setPosition(Point(1000, 3500))
    measure.setSize(Size(3000, 500))
    page.add(measure)
    assert shape_has_text(measure) is True
    measure_text = shape_text(measure)
    assert isinstance(measure_text, str) and measure_text != ""

    group = doc.createInstance("com.sun.star.drawing.GroupShape")
    page.add(group)
    assert shape_has_text(group) is False
    assert shape_text(group) is None

    table = doc.createInstance("com.sun.star.drawing.TableShape")
    table.setPosition(Point(1000, 4000))
    table.setSize(Size(4000, 2000))
    page.add(table)
    assert shape_has_text(table) is False
    assert shape_text(table) is None

    ctrl = doc.createInstance("com.sun.star.drawing.ControlShape")
    ctrl.setPosition(Point(6000, 1000))
    ctrl.setSize(Size(3000, 1000))
    ctrl.setControl(doc.createInstance("com.sun.star.form.component.TextField"))
    page.add(ctrl)
    assert shape_has_text(ctrl) is False
    assert shape_text(ctrl) is None

    notes_page = page.getNotesPage()
    notes_shape = find_notes_shape(notes_page)
    assert notes_shape is not None
    assert shape_has_text(notes_shape) is True
    assert shape_text(notes_shape) == ""

    page_shapes = [
        notes_page.getByIndex(i)
        for i in range(notes_page.getCount())
        if notes_page.getByIndex(i).getShapeType() == "com.sun.star.presentation.PageShape"
    ]
    assert page_shapes, "expected a PageShape on the Impress notes page"
    assert shape_has_text(page_shapes[0]) is False
    assert shape_text(page_shapes[0]) is None
