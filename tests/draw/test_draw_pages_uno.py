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
