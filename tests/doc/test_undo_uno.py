# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for the document_undo tool against LibreOffice's real undo titles."""

from plugin.doc.undo import Undo
from plugin.draw.bridge import _is_slide_sorter, _settle_view_switch
from plugin.framework.uno_context import execute_dispatch
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.edit_review import EditReviewSession
from tests.draw.draw_tool_helpers import exec_tool
from tests.writer.doc_builders import find_first, list_redlines, reject_all_changes, reset_body


def _replace_fn(doc, old, new):
    def fn():
        found = find_first(doc, old)
        cursor = found.getText().createTextCursorByRange(found)
        cursor.setString("")
        found.getText().insertString(cursor, new, False)
    return fn


@native_test
@with_native_doc("writer")
def test_undo_refuses_the_users_reject_of_an_agent_change_uno(ctx, doc):
    reset_body(doc, ctx, "Alpha two three.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "two", "2"))
    reject_all_changes(doc, ctx)
    assert list_redlines(doc) == []

    res = Undo().execute(native_writer_tool_context(doc, ctx))

    assert res["status"] == "error" and res["code"] == "UNDO_USER_REVIEW", res
    assert list_redlines(doc) == [], "the rejected agent change must not come back"
    assert doc.getText().getString() == "Alpha two three."


@native_test
@with_native_doc("impress", hidden=False)
def test_document_undo_redo_in_slide_sorter_uno(ctx, doc):
    """document_undo and document_redo in Impress Slide Sorter do not abort when removing the last slide."""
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

        # Undoing a non-structural edit keeps the user's current slide selected.
        controller.setCurrentPage(pages.getByIndex(2))
        um = doc.getUndoManager()
        um.clear()
        renamed = exec_tool(doc, ctx, "slide_rename", {"page": 1, "name": "Beta"})
        assert renamed.get("status") == "ok", renamed
        undone = exec_tool(doc, ctx, "document_undo", {})
        assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
        assert pages.getByIndex(1).Name == "B"
        assert controller.getCurrentPage().Name == "C"

        # Undoing slide_add while the added last slide is current does not abort LibreOffice.
        um.clear()
        added = exec_tool(doc, ctx, "slide_add", {"layout": "blank", "activate": True})
        assert added.get("status") == "ok", added
        assert pages.getCount() == 4
        undone = exec_tool(doc, ctx, "document_undo", {})
        assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
        assert pages.getCount() == 3
        assert controller.getCurrentPage().Name == "A"

        # Redoing slide_delete while the last slide is current does not abort LibreOffice.
        um.clear()
        deleted = exec_tool(doc, ctx, "slide_delete", {"page": 2})
        assert deleted.get("status") == "ok", deleted
        undone = exec_tool(doc, ctx, "document_undo", {})
        assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
        assert pages.getCount() == 3
        controller.setCurrentPage(pages.getByIndex(2))
        redone = exec_tool(doc, ctx, "document_redo", {})
        assert redone.get("status") == "ok" and redone.get("redone") == 1, redone
        assert pages.getCount() == 2
        assert controller.getCurrentPage().Name == "A"
    finally:
        execute_dispatch(ctx, controller, ".uno:NormalMultiPaneGUI")
        _settle_view_switch(ctx, controller, want_sorter=False)
        process_events_to_idle(ctx, rounds=2, force=True)
