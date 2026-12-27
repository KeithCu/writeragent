# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for slide lifecycle tools."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from com.sun.star.awt import Point, Size

from plugin.doc.compound_undo import undo_titles
from plugin.draw.bridge import DrawBridge, _is_slide_sorter, _settle_view_switch
from plugin.framework.uno_context import execute_dispatch
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool, settled_shapes


@native_test
@with_native_doc("impress")
def test_slide_rename_undo_redo_uno(ctx: Any, doc: Any) -> None:
    """slide_rename records one undo step that restores previous and new names."""
    page = doc.getDrawPages().getByIndex(0)
    page.Name = "Intro"
    um = doc.getUndoManager()
    um.clear()

    res = exec_tool(doc, ctx, "slide_rename", {"page": 0, "name": "Agenda"})
    assert res.get("status") == "ok", res
    assert page.Name == "Agenda"
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles
    assert "Rename slide" in titles[0]

    um.undo()
    assert page.Name == "Intro"

    um.redo()
    assert page.Name == "Agenda"


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_add_page0_undo_redo_impress_uno(ctx: Any, doc: Any) -> None:
    """slide_add(page=0) on Impress records one undo step and round-trips through undo/redo."""
    pages = doc.getDrawPages()
    pages.getByIndex(0).Name = "OriginalFirst"
    um = doc.getUndoManager()
    um.clear()

    res = exec_tool(doc, ctx, "slide_add", {"page": 0, "layout": "title"})
    assert res.get("status") == "ok", res
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "OriginalFirst"
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles

    um.undo()
    assert pages.getCount() == 1
    assert pages.getByIndex(0).Name == "OriginalFirst"

    um.redo()
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "OriginalFirst"


@native_test
@with_native_doc("draw", reuse=False)
def test_slide_add_page0_undo_redo_draw_uno(ctx: Any, doc: Any) -> None:
    """slide_add(page=0) on Draw records one undo step and round-trips through undo/redo."""
    pages = doc.getDrawPages()
    pages.getByIndex(0).Name = "OriginalDrawPage"
    um = doc.getUndoManager()
    um.clear()

    res = exec_tool(doc, ctx, "slide_add", {"page": 0})
    assert res.get("status") == "ok", res
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "OriginalDrawPage"
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles

    um.undo()
    assert pages.getCount() == 1
    assert pages.getByIndex(0).Name == "OriginalDrawPage"

    um.redo()
    assert pages.getCount() == 2
    assert pages.getByIndex(1).Name == "OriginalDrawPage"


def _add_marked_rectangle(doc: Any) -> None:
    """Name the only page "Orig" and put a rectangle with a known fill on it."""
    page = doc.getDrawPages().getByIndex(0)
    page.Name = "Orig"
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(rect)
    rect.setPosition(Point(1000, 1000))
    rect.setSize(Size(3000, 2000))
    rect.Name = "Keep"
    rect.FillColor = 0x123456


def _marked_pages(doc: Any) -> list[int]:
    """Indices of the pages that hold the marked rectangle."""
    pages = doc.getDrawPages()
    return [
        i
        for i in range(pages.getCount())
        for shape in settled_shapes(pages.getByIndex(i))
        if shape.Name == "Keep" and shape.FillColor == 0x123456
    ]


@native_test
@with_native_doc("draw", reuse=False)
def test_slide_add_page0_stranded_exchange_keeps_the_first_slides_shapes_uno(ctx: Any, doc: Any) -> None:
    """A front insert whose exchange cannot be reversed keeps the inserted page, which holds the user's shapes."""
    _add_marked_rectangle(doc)
    with (
        patch.object(DrawBridge, "_try_native_move", return_value=False),
        patch.object(DrawBridge, "_swap_page_meta", side_effect=RuntimeError("swap failed")),
        patch.object(DrawBridge, "_rollback_exchange", return_value=False),
    ):
        res = exec_tool(doc, ctx, "slide_add", {"page": 0}, doc_type="draw")
    assert res.get("status") == "error", res
    assert len(_marked_pages(doc)) == 1


@native_test
@with_native_doc("draw", reuse=False)
def test_slide_add_page0_failed_exchange_without_undo_removes_the_blank_page_uno(ctx: Any, doc: Any) -> None:
    """With undo locked no group rolls the insert back, so a cleanly failed exchange removes the blank page itself."""
    _add_marked_rectangle(doc)
    um = doc.getUndoManager()
    um.lock()
    try:
        with (
            patch.object(DrawBridge, "_try_native_move", return_value=False),
            patch.object(DrawBridge, "_swap_page_meta", side_effect=RuntimeError("swap failed")),
        ):
            res = exec_tool(doc, ctx, "slide_add", {"page": 0}, doc_type="draw")
    finally:
        um.unlock()
    assert res.get("status") == "error", res
    assert doc.getDrawPages().getCount() == 1
    assert _marked_pages(doc) == [0]


@native_test
@with_native_doc("draw", reuse=False)
def test_slide_add_page0_undo_after_unrecorded_insert_keeps_first_slide_uno(ctx: Any, doc: Any) -> None:
    """Undoing a fallback front insert restores the first slide even after a slide was added with no undo step."""
    _add_marked_rectangle(doc)
    pages = doc.getDrawPages()
    um = doc.getUndoManager()
    um.clear()

    with patch.object(DrawBridge, "_try_native_move", return_value=False):
        res = exec_tool(doc, ctx, "slide_add", {"page": 0}, doc_type="draw")
    assert res.get("status") == "ok", res
    DrawBridge(doc).insert_slide_from_master(master_index=0, after_index=1, switch=False)
    assert pages.getCount() == 3

    um.undo()
    assert pages.getCount() == 2
    assert pages.getByIndex(0).Name == "Orig"
    assert _marked_pages(doc) == [0]

    um.redo()
    assert pages.getCount() == 3
    assert pages.getByIndex(1).Name == "Orig"
    assert _marked_pages(doc) == [1]


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_duplicate_keeps_shape_names_in_one_undo_step_uno(ctx: Any, doc: Any) -> None:
    """LibreOffice renames "Box1" to "Box 1" on the duplicated slide."""
    page = doc.getDrawPages().getByIndex(0)
    for name in ("Box1", "Box3"):
        shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
        page.add(shape)
        shape.Name = name

    def names(index: int) -> list[str]:
        slide = doc.getDrawPages().getByIndex(index)
        return [slide.getByIndex(i).Name for i in range(slide.getCount())]

    before = names(0)
    um = doc.getUndoManager()
    um.clear()
    res = exec_tool(doc, ctx, "slide_duplicate", {"page": 0})
    assert res.get("status") == "ok", res
    assert names(1) == before
    assert names(0) == before
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert doc.getDrawPages().getCount() == 1
    assert names(0) == before


def _duplicate_slide_with_pictures(ctx: Any, doc: Any) -> None:
    """Duplicate a slide holding a rectangle and two pictures, and check every name."""
    page = doc.getDrawPages().getByIndex(0)
    # The rectangle comes first: LibreOffice keeps a picture's name after a differently named shape.
    for service, name in (("RectangleShape", "Box1"), ("GraphicObjectShape", "Picture 1"), ("GraphicObjectShape", "Logo")):
        shape = doc.createInstance(f"com.sun.star.drawing.{service}")
        page.add(shape)
        shape.Name = name
    doc.getUndoManager().clear()

    res = exec_tool(doc, ctx, "slide_duplicate", {"page": 0})
    assert res.get("status") == "ok", res

    def named(index: int) -> list[str]:
        slide = doc.getDrawPages().getByIndex(index)
        # The default slide's two placeholders come first and have no name.
        return [slide.getByIndex(i).Name for i in range(2, slide.getCount())]

    source, copy = named(0), named(1)
    assert source == ["Box1", "Picture 1", "Logo"], (source, copy)
    assert copy[0] == "Box1", (source, copy)
    pictures = source[1:] + copy[1:]
    assert all(pictures) and len(set(pictures)) == len(pictures), (source, copy)
    for name in ("Picture 1", "Logo"):
        info = exec_tool(doc, ctx, "image_get_info", {"name": name})
        assert info.get("status") == "ok", info


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_duplicate_gives_pictures_unique_names_uno(ctx: Any, doc: Any) -> None:
    _duplicate_slide_with_pictures(ctx, doc)
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    doc.getUndoManager().undo()
    assert doc.getDrawPages().getCount() == 1


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_duplicate_fallback_gives_pictures_unique_names_uno(ctx: Any, doc: Any) -> None:
    with patch.object(DrawBridge, "duplicate_slide_with_undo", return_value=None):
        _duplicate_slide_with_pictures(ctx, doc)


@native_test
@with_native_doc("impress", hidden=False)
def test_slide_delete_in_slide_sorter_uno(ctx: Any, doc: Any) -> None:
    """slide_delete in Impress Slide Sorter stays safe when the last slide is current."""
    pages = doc.getDrawPages()
    while pages.getCount() < 3:
        pages.insertNewByIndex(pages.getCount() - 1)
    for idx, name in enumerate(("A", "B", "C")):
        pages.getByIndex(idx).Name = name
    controller = doc.getCurrentController()
    try:
        execute_dispatch(ctx, controller, ".uno:DiaMode")
        assert _settle_view_switch(ctx, controller, want_sorter=True)
        assert _is_slide_sorter(controller)

        controller.setCurrentPage(pages.getByIndex(2))
        res = exec_tool(doc, ctx, "slide_delete", {"page": 2})
        assert res.get("status") == "ok", res
        assert res.get("active_page_index") == 1, res
        assert pages.getCount() == 2
        assert controller.getCurrentPage().Name == "B"

        pages.insertNewByIndex(pages.getCount() - 1)
        pages.getByIndex(2).Name = "D"
        controller.setCurrentPage(pages.getByIndex(2))
        res = exec_tool(doc, ctx, "slide_delete", {"page": 0})
        assert res.get("status") == "ok", res
        assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["B", "D"]
        assert controller.getCurrentPage().Name == "D"
    finally:
        execute_dispatch(ctx, controller, ".uno:NormalMultiPaneGUI")
        _settle_view_switch(ctx, controller, want_sorter=False)
        process_events_to_idle(ctx, rounds=2, force=True)
