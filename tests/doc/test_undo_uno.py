# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for the document_undo tool against LibreOffice's real undo titles."""

from plugin.calc.calc_utils import refuse_while_user_types
from plugin.doc.undo import Undo
from plugin.draw.bridge import _is_slide_sorter, _settle_view_switch
from plugin.framework.errors import CalcError
from plugin.framework.uno_context import create_property_value, enum_has_more, execute_dispatch
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, execute_calc_tool, native_writer_tool_context, with_native_doc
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

    res = Undo().execute(native_writer_tool_context(doc, ctx), include_user_edits=True)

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


def _end_calc_cell_entry(doc):
    """Select another cell so an open entry is committed and closed."""
    controller = doc.getCurrentController()
    sheet = controller.getActiveSheet()
    controller.select(sheet.getCellRangeByName("A1"))


def _calc_cursor(controller):
    """0-based (column, row) from getViewData (ScViewData::WriteUserData)."""
    sheet = controller.getActiveSheet()
    fields = str(controller.getViewData()).split(";")
    field = fields[3 + int(sheet.getRangeAddress().Sheet)]
    parts = field.replace("+", "/").split("/")
    return int(parts[0]), int(parts[1])


def _goto_cell(ctx, controller, address):
    execute_dispatch(ctx, controller, ".uno:GoToCell", (create_property_value("ToPoint", address),))


def _writer_paragraphs(doc):
    enum = doc.getText().createEnumeration()
    paragraphs = []
    while enum_has_more(enum):
        paragraphs.append(enum.nextElement())
    return paragraphs


@native_test
@with_native_doc("calc", hidden=False, reuse=False)
def test_document_undo_redo_refuse_while_user_types_uno(ctx, doc):
    """document_undo and document_redo leave an open cell entry alone."""
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("F9").setString("keep-f9")
    controller = doc.getCurrentController()
    controller.select(sheet.getCellRangeByName("A3"))
    try:
        execute_dispatch(ctx, controller, ".uno:SetInputMode")
        undone = execute_calc_tool(doc, ctx, "document_undo", {})
        redone = execute_calc_tool(doc, ctx, "document_redo", {})
        assert undone.get("status") == "error" and undone.get("code") == "USER_IS_TYPING", undone
        assert redone.get("status") == "error" and redone.get("code") == "USER_IS_TYPING", redone
        try:
            refuse_while_user_types(ctx, doc)
            raise AssertionError("refuse_while_user_types should raise while a cell entry is open")
        except CalcError as raised:
            assert raised.code == "USER_IS_TYPING"
        assert sheet.getCellRangeByName("F9").getString() == "keep-f9"
    finally:
        _end_calc_cell_entry(doc)

    sheet.getCellRangeByName("G1").setString("after-entry")
    undone = execute_calc_tool(doc, ctx, "document_undo", {"include_user_edits": True})
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    assert sheet.getCellRangeByName("G1").getString() == ""
    redone = execute_calc_tool(doc, ctx, "document_redo", {})
    assert redone.get("status") == "ok" and redone.get("redone") == 1, redone
    assert sheet.getCellRangeByName("G1").getString() == "after-entry"


@native_test
@with_native_doc("calc", hidden=False)
def test_document_undo_refuses_after_user_edit_uno(ctx, doc):
    """Agent write, then a user cell edit: document_undo refuses; include_user_edits undoes the user cell."""
    sheet = doc.getCurrentController().getActiveSheet()
    doc.getUndoManager().clear()
    written = execute_calc_tool(doc, ctx, "write_range", {"range": ["F9"], "values": [["agent"]]})
    assert written.get("status") == "ok", written
    sheet.getCellRangeByName("G1").setString("user")
    refused = execute_calc_tool(doc, ctx, "document_undo", {})
    assert refused.get("status") == "error" and refused.get("code") == "UNDO_USER_EDIT", refused
    assert sheet.getCellRangeByName("F9").getString() == "agent"
    assert sheet.getCellRangeByName("G1").getString() == "user"
    asked = execute_calc_tool(doc, ctx, "document_undo", {"include_user_edits": True})
    assert asked.get("status") == "ok" and asked.get("undone") == 1, asked
    assert sheet.getCellRangeByName("G1").getString() == ""
    assert sheet.getCellRangeByName("F9").getString() == "agent"


@native_test
@with_native_doc("calc", hidden=False)
def test_document_undo_keeps_calc_selection_uno(ctx, doc):
    """document_undo of a write to F9 leaves the user's B5 selection in place."""
    sheet = doc.getCurrentController().getActiveSheet()
    written = execute_calc_tool(doc, ctx, "write_range", {"range": ["F9"], "values": [["agent"]]})
    assert written.get("status") == "ok", written
    controller = doc.getCurrentController()
    _goto_cell(ctx, controller, "B5")
    undone = execute_calc_tool(doc, ctx, "document_undo", {})
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    assert sheet.getCellRangeByName("F9").getString() == ""
    addr = controller.getSelection().getRangeAddress()
    assert (addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow) == (1, 4, 1, 4)
    execute_dispatch(ctx, controller, ".uno:JumpToNextCell")
    assert _calc_cursor(controller) == (1, 5)


@native_test
@with_native_doc("calc", hidden=False)
def test_document_undo_keeps_calc_range_cursor_uno(ctx, doc):
    """document_undo leaves a B2:B6 fill cursor on B3, not the range start."""
    controller = doc.getCurrentController()
    _goto_cell(ctx, controller, "$B$2:$B$6")
    execute_dispatch(ctx, controller, ".uno:JumpToNextCell")
    written = execute_calc_tool(doc, ctx, "write_range", {"range": ["F9"], "values": [["agent"]]})
    assert written.get("status") == "ok", written
    undone = execute_calc_tool(doc, ctx, "document_undo", {})
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    addr = controller.getSelection().getRangeAddress()
    assert (addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow) == (1, 1, 1, 5)
    assert _calc_cursor(controller) == (1, 2)


@native_test
@with_native_doc("calc", hidden=False)
def test_document_undo_keeps_calc_cursor_after_row_insert_uno(ctx, doc):
    """Undo of a row insert leaves the user's B7 cursor and B5:B9 range in place."""
    controller = doc.getCurrentController()
    sheet = controller.getActiveSheet()

    _goto_cell(ctx, controller, "B7")
    sheet.getRows().insertByIndex(0, 1)
    undone = execute_calc_tool(doc, ctx, "document_undo", {"include_user_edits": True})
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    addr = controller.getSelection().getRangeAddress()
    assert (addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow) == (1, 6, 1, 6)
    assert _calc_cursor(controller) == (1, 6)

    _goto_cell(ctx, controller, "$B$5:$B$9")
    execute_dispatch(ctx, controller, ".uno:JumpToNextCell")
    execute_dispatch(ctx, controller, ".uno:JumpToNextCell")
    sheet.getRows().insertByIndex(0, 1)
    undone = execute_calc_tool(doc, ctx, "document_undo", {"include_user_edits": True})
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    addr = controller.getSelection().getRangeAddress()
    assert (addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow) == (1, 4, 1, 8)
    assert _calc_cursor(controller) == (1, 6)


@native_test
@with_native_doc("writer")
def test_document_undo_keeps_writer_cursor_uno(ctx, doc):
    """document_undo of an edit in the last paragraph leaves the caret in the first."""
    reset_body(doc, ctx, "First", "Last")
    doc.getUndoManager().clear()
    paragraphs = _writer_paragraphs(doc)
    paragraphs[-1].setString("Last edited")
    controller = doc.getCurrentController()
    controller.getViewCursor().gotoRange(paragraphs[0].getStart(), False)
    undone = TestingFactory.execute_tool(doc, ctx, "document_undo", {"include_user_edits": True}, doc_type="writer")
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    paragraphs = _writer_paragraphs(doc)
    assert paragraphs[-1].getString() == "Last"
    view = controller.getViewCursor()
    view.getText().insertString(view, "HERE", False)
    paragraphs = _writer_paragraphs(doc)
    assert "HERE" in paragraphs[0].getString()
    assert "HERE" not in paragraphs[-1].getString()
