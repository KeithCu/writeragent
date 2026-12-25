# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for agent undo snapshots (/undo)."""

from plugin.doc import agent_undo as au
from plugin.draw.bridge import _is_slide_sorter, _settle_view_switch
from plugin.framework.uno_context import execute_dispatch
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from tests.draw.draw_tool_helpers import exec_tool


@native_test
def test_agent_undo_writer_round_trip(ctx):
    with TestingFactory.native_doc(ctx, "writer") as doc:
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "Before agent", False)
        au.record_agent_turn_before(doc)
        cursor.gotoEnd(False)
        text.insertString(cursor, " after agent", False)
        au.record_agent_turn_after(doc)
        msg = au.undo_last_agent_edit(doc)
        assert "steps" in msg
        assert "after agent" not in doc.getText().getString()


@native_test
@with_native_doc("impress", hidden=False)
def test_undo_last_agent_edit_in_slide_sorter_uno(ctx, doc):
    """/undo in Impress Slide Sorter restores the previous slide when kept and stays safe when removing the last."""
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

        # Undoing an edit that leaves the user's current slide in the deck restores it.
        controller.setCurrentPage(pages.getByIndex(2))
        um = doc.getUndoManager()
        um.clear()
        au.record_agent_turn_before(doc)
        renamed = exec_tool(doc, ctx, "slide_rename", {"page": 1, "name": "Beta"})
        assert renamed.get("status") == "ok", renamed
        au.record_agent_turn_after(doc)

        msg = au.undo_last_agent_edit(doc)
        assert "1 steps" in msg, msg
        assert pages.getByIndex(1).Name == "B"
        assert controller.getCurrentPage().Name == "C"

        # Undoing a slide_add when the added last slide is current does not abort LibreOffice.
        um.clear()
        au.record_agent_turn_before(doc)
        added = exec_tool(doc, ctx, "slide_add", {"layout": "blank", "activate": True})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 4
        au.record_agent_turn_after(doc)

        msg = au.undo_last_agent_edit(doc)
        assert "1 steps" in msg, msg
        assert pages.getCount() == 3
        assert controller.getCurrentPage().Name == "A"

        um.redo()
        assert pages.getCount() == 4
    finally:
        execute_dispatch(ctx, controller, ".uno:NormalMultiPaneGUI")
        _settle_view_switch(ctx, controller, want_sorter=False)
        process_events_to_idle(ctx, rounds=2, force=True)
