# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Impress speaker notes undo and redo."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.draw.draw_tool_helpers import exec_tool


@native_test
@with_native_doc("impress", reuse=False)
def test_slide_set_notes_and_append_undo_redo_uno(ctx: Any, doc: Any) -> None:
    """slide_set_notes (replace and append) records one step per change, skips no-ops, and round-trips undo/redo."""
    um = doc.getUndoManager()
    um.clear()

    first = exec_tool(doc, ctx, "slide_set_notes", {"page": 0, "text": "Opening note"})
    assert first.get("status") == "ok", first
    titles_1 = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles_1) == 1, titles_1

    # Writing the same text is a no-op and adds no step.
    same = exec_tool(doc, ctx, "slide_set_notes", {"page": 0, "text": "Opening note"})
    assert same.get("status") == "ok", same
    assert tuple(um.getAllUndoActionTitles() or ()) == titles_1

    appended = exec_tool(doc, ctx, "slide_set_notes", {"page": 0, "text": "Second line", "append": True})
    assert appended.get("status") == "ok", appended
    titles_2 = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles_2) == 2, titles_2
    assert exec_tool(doc, ctx, "slide_get_notes", {"page": 0})["notes"] == "Opening note\nSecond line"

    um.undo()
    assert exec_tool(doc, ctx, "slide_get_notes", {"page": 0})["notes"] == "Opening note"

    um.undo()
    assert exec_tool(doc, ctx, "slide_get_notes", {"page": 0})["notes"] == ""

    um.redo()
    assert exec_tool(doc, ctx, "slide_get_notes", {"page": 0})["notes"] == "Opening note"

    um.redo()
    assert exec_tool(doc, ctx, "slide_get_notes", {"page": 0})["notes"] == "Opening note\nSecond line"
