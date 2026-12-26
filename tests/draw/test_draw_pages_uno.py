# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for slide lifecycle tools."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool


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
