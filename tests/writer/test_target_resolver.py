# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for resolve_target_cursor and insert_at_target."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.framework.errors import ToolExecutionError
from plugin.writer.edit_locks import open_edge_paragraph
from plugin.writer.target_resolver import insert_at_target, require_selection_range, resolve_target_cursor
from plugin.tests.testing_utils import DisposedException


def _ctx():
    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor
    doc = MagicMock()
    doc.getDrawPage.return_value = None
    doc.getText.return_value = text
    return SimpleNamespace(doc=doc, ctx=MagicMock(), services=MagicMock(), selection_pin=None), cursor


def test_resolve_target_cursor_unknown_target_raises():
    ctx, _ = _ctx()
    with pytest.raises(ValueError, match=r"Unknown target 'start'; use end, selection, beginning, full_document or search\."):
        resolve_target_cursor(ctx, "start", "some text")


def test_search_converts_markup_before_find(monkeypatch):
    ctx, _ = _ctx()
    captured = {}
    found = MagicMock()

    def fake_find(doc, search_string, **kw):
        captured["search_string"] = search_string
        return found

    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", fake_find)
    resolve_target_cursor(ctx, "search", "<b>needle</b>")
    assert captured.get("search_string") == "needle"


def test_search_oversized_old_content_raises_value_error(monkeypatch):
    ctx, _ = _ctx()
    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", lambda doc, s, **kw: None)
    monkeypatch.setattr("plugin.writer.target_resolver.search_miss.old_content_covers_most", lambda doc, n: True)
    with pytest.raises(ValueError, match="target='full_document'"):
        resolve_target_cursor(ctx, "search", "half or more of doc")


def test_search_whitespace_only_old_content_errors(monkeypatch):
    ctx, _ = _ctx()
    mock_find = MagicMock()
    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", mock_find)
    with pytest.raises(ValueError, match="old_content is empty after normalization"):
        resolve_target_cursor(ctx, "search", "\u00a0 \t ")
    mock_find.assert_not_called()


def test_search_none_old_content_errors(monkeypatch):
    ctx, _ = _ctx()
    mock_find = MagicMock()
    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", mock_find)
    with pytest.raises(ValueError, match="old_content is empty after normalization"):
        resolve_target_cursor(ctx, "search", None)
    mock_find.assert_not_called()


def test_search_span_failure_becomes_value_error(monkeypatch):
    ctx, _ = _ctx()
    found = MagicMock()
    found.getText.return_value.createTextCursorByRange.side_effect = RuntimeError("no span")
    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", lambda doc, s, **kw: found)
    with pytest.raises(ValueError, match="Could not span the search match"):
        resolve_target_cursor(ctx, "search", "needle")


def test_search_span_disposed_raises_document_disposed(monkeypatch):
    from plugin.framework.errors import DocumentDisposedError

    ctx, _ = _ctx()
    found = MagicMock()
    found.getText.return_value.createTextCursorByRange.side_effect = DisposedException("closed")
    monkeypatch.setattr("plugin.writer.target_resolver.search_find.find_first_range", lambda doc, s, **kw: found)
    with pytest.raises(DocumentDisposedError):
        resolve_target_cursor(ctx, "search", "needle")


def _plain_cursor():
    cursor = MagicMock()
    cursor.getText.return_value.createTextCursorByRange.return_value.getPropertyValue.return_value = None
    return cursor


def _insert_ctx():
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: False if name == "RecordChanges" else MagicMock()
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    entered: dict[str, str] = {}
    undo_mgr.enterUndoContext.side_effect = lambda title: entered.setdefault("title", title)
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: (entered.get("title"),) if "title" in entered else ()
    doc.getUndoManager.return_value = undo_mgr
    doc.getTextSections.return_value.hasElements.return_value = False
    ctx = SimpleNamespace(doc=doc, ctx=MagicMock(), services=MagicMock())
    return ctx, undo_mgr


def test_insert_at_target_resolver_error_is_the_tool_error(monkeypatch):
    ctx, undo_mgr = _insert_ctx()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", MagicMock(side_effect=ValueError("nope")))

    res, recorded = insert_at_target(ctx, {"target": "search", "old_content": "needle"}, lambda c: None, what="the thing")
    assert res == {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "nope"}
    assert recorded is False
    undo_mgr.enterUndoContext.assert_not_called()


def test_insert_at_target_insert_failure_rolls_back_with_code(monkeypatch):
    ctx, undo_mgr = _insert_ctx()
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)

    def bad_insert(c: Any) -> None:
        raise RuntimeError("boom")

    res, recorded = insert_at_target(ctx, {"target": "end"}, bad_insert, what="the thing", code="INSERT_FRAME_FAILED")
    assert res is not None
    assert recorded is False
    assert res["status"] == "error"
    assert res["code"] == "INSERT_FRAME_FAILED"
    assert res["message"] == "Failed to insert the thing; the change was rolled back (boom)."
    undo_mgr.undo.assert_called_once()


def test_insert_at_target_locked_undo_changes_nothing(monkeypatch):
    from plugin.doc.compound_undo import undo_unavailable_message

    ctx, undo_mgr = _insert_ctx()
    undo_mgr.isLocked.return_value = True
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)

    res, recorded = insert_at_target(ctx, {"target": "search", "old_content": "needle"}, lambda c: None, what="the thing")
    assert res is not None
    assert recorded is False
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"] == undo_unavailable_message("the insert of the thing")
    cursor.setString.assert_not_called()


def test_insert_at_target_insert_error_dict_is_returned_after_rollback(monkeypatch):
    ctx, undo_mgr = _insert_ctx()
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)

    err_dict = {"status": "error", "code": "INVALID_PARAM", "message": "already exists"}
    res, recorded = insert_at_target(ctx, {"target": "end"}, lambda c: err_dict, what="the thing")
    assert res == err_dict
    assert recorded is False
    undo_mgr.undo.assert_called_once()


def test_selection_uses_pinned_range_not_live_view():
    from plugin.framework.tool import SelectionPin

    ctx, _ = _ctx()
    controller = MagicMock()
    ctx.doc.getCurrentController.return_value = controller
    pinned_rng = MagicMock()
    pinned_cursor = MagicMock()
    pinned_rng.getText.return_value.createTextCursorByRange.return_value = pinned_cursor
    ctx.selection_pin = SelectionPin(pinned_rng, ctx.doc)

    res = resolve_target_cursor(ctx, "selection", None)
    assert res is pinned_cursor
    controller.getSelection.assert_not_called()


def test_selection_without_pin_reads_live_view():
    from plugin.framework.tool import SelectionPin

    ctx, _ = _ctx()
    for pin in (None, SelectionPin(None, ctx.doc)):
        ctx.selection_pin = pin
        controller = MagicMock()
        ctx.doc.getCurrentController.return_value = controller
        vc_cursor = MagicMock()
        controller.getSelection.return_value = None
        controller.getViewCursor.return_value.getText.return_value.createTextCursorByRange.return_value = vc_cursor

        res = resolve_target_cursor(ctx, "selection", None)
        assert res is vc_cursor
        controller.getSelection.assert_called_once()


def test_insert_at_target_error_dict_rolls_back_and_drops_session_changes(monkeypatch):
    from unittest.mock import patch

    ctx, undo_mgr = _insert_ctx()
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)

    err_dict = {"status": "error", "code": "INVALID_PARAM", "message": "already exists"}
    session = MagicMock()
    session.changes = []
    session.record_mutation.side_effect = lambda fn: fn()
    with patch("plugin.writer.recorded_edit.run_in_review_session", side_effect=lambda _d, _c, fn: (fn(session), True)) as run_rev:
        res_on, recorded = insert_at_target(ctx, {"target": "end"}, lambda c: err_dict, what="the thing")
    assert res_on == err_dict
    assert recorded is False
    run_rev.assert_called_once()
    session.discard_changes_since.assert_called_once_with(0)
    undo_mgr.undo.assert_called_once()


def test_require_selection_range_without_caret_raises():
    from plugin.framework.tool import SelectionPin

    ctx, _ = _ctx()
    ctx.doc.getCurrentController.return_value = None
    with pytest.raises(ToolExecutionError, match="No text cursor is available"):
        require_selection_range(ctx)

    ctx.doc.getCurrentController.reset_mock()
    pinned_rng = MagicMock()
    ctx.selection_pin = SelectionPin(pinned_rng, ctx.doc)
    assert require_selection_range(ctx) is pinned_rng
    ctx.doc.getCurrentController.assert_not_called()


def test_selection_pin_scoped_to_its_document():
    from plugin.framework.tool import SelectionPin
    from plugin.writer.target_resolver import request_selection_range, update_selection_pin

    ctx, _ = _ctx()
    other_doc = MagicMock()
    foreign_rng = MagicMock()
    ctx.selection_pin = SelectionPin(foreign_rng, doc=other_doc)

    controller = MagicMock()
    ctx.doc.getCurrentController.return_value = controller
    controller.getSelection.return_value = None
    live_rng = controller.getViewCursor.return_value

    assert request_selection_range(ctx) is live_rng
    update_selection_pin(ctx, MagicMock())
    assert ctx.selection_pin.range is foreign_rng


def test_request_insert_range_uses_pinned_range_without_reading_controller():
    from plugin.framework.tool import SelectionPin
    from plugin.writer.target_resolver import request_insert_range

    ctx, _ = _ctx()
    pinned_rng = MagicMock()
    ctx.selection_pin = SelectionPin(pinned_rng, ctx.doc)

    assert request_insert_range(ctx) == (pinned_rng, False)
    ctx.doc.getCurrentController.assert_not_called()


def test_insert_at_target_returns_lock_error_without_inserting(monkeypatch):
    from plugin.writer.edit_locks import EditLock

    ctx, undo_mgr = _insert_ctx()
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)
    monkeypatch.setattr(
        "plugin.writer.target_resolver.edit_lock",
        lambda *a, **k: EditLock("PROTECTED_SECTION", "Sec1", "Locked by Sec1"),
    )
    insert = MagicMock()

    res, recorded = insert_at_target(ctx, {"target": "end"}, insert, what="the thing")
    assert res is not None
    assert recorded is False
    assert res["status"] == "error"
    assert res["code"] == "PROTECTED_SECTION"
    assert res["message"] == "Locked by Sec1"
    insert.assert_not_called()
    undo_mgr.enterUndoContext.assert_not_called()


def test_insert_at_target_returns_recorded_state(monkeypatch):
    ctx, _ = _insert_ctx()
    cursor = _plain_cursor()
    monkeypatch.setattr("plugin.writer.target_resolver.resolve_target_cursor", lambda *a, **k: cursor)
    monkeypatch.setattr("plugin.writer.recorded_edit.is_recording_changes", lambda doc: True)
    monkeypatch.setattr("plugin.writer.edit_review.is_recording_changes", lambda doc: True)

    err, recorded = insert_at_target(ctx, {"target": "end"}, lambda c: None, what="the thing")
    assert err is None
    assert recorded is True

    err, recorded = insert_at_target(
        ctx,
        {"target": "end"},
        lambda c: {"status": "error", "code": "FAIL", "message": "nope"},
        what="the thing",
    )
    assert err == {"status": "error", "code": "FAIL", "message": "nope"}
    assert recorded is False


def test_covering_cursors_extends_cell_to_last_paragraph_but_not_body():
    from plugin.writer.target_resolver import covering_cursors
    from tests.testing_utils import FakeUnoEnum

    def _para(owner, end_marker):
        p = MagicMock()
        p.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        p.getText.return_value = owner
        p.getStart.return_value = f"start-{end_marker}"
        p.getEnd.return_value = end_marker
        return p

    # Cell with two paragraphs: extends cursor via gotoRange to the last paragraph's end.
    cell_cur = MagicMock()
    cell = MagicMock()
    cell.supportsService.side_effect = lambda s: s == "com.sun.star.text.CellProperties"
    cell.createTextCursorByRange.return_value = cell_cur
    p1 = _para(cell, "end-1")
    p2 = _para(cell, "end-2")
    cell.createEnumeration.side_effect = lambda: FakeUnoEnum([p1, p2])

    # Cell ending in a nested TextTable after a second paragraph: extends to the last paragraph,
    # then calls gotoEnd so the trailing table stays covered.
    tbl_cell_cur = MagicMock()
    tbl_cell = MagicMock()
    tbl_cell.supportsService.side_effect = lambda s: s == "com.sun.star.text.CellProperties"
    tbl_cell.createTextCursorByRange.return_value = tbl_cell_cur
    tp1 = _para(tbl_cell, "tend-1")
    tp2 = _para(tbl_cell, "tend-2")
    nested = MagicMock()
    nested.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    tbl_cell.createEnumeration.side_effect = lambda: FakeUnoEnum([tp1, tp2, nested])

    lead_table = MagicMock()
    lead_table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    lead_table.getCellNames.return_value = ("A1", "B1")
    lead_table.getCellByName.side_effect = lambda n: cell if n == "A1" else tbl_cell

    # Body text: stops after the first non-table paragraph without exhausting later paragraphs.
    body_cur = MagicMock()
    body = MagicMock()
    body.supportsService.side_effect = lambda s: s == "com.sun.star.text.Text"
    body.createTextCursorByRange.return_value = body_cur
    b1 = _para(body, "bend-1")
    b2 = _para(body, "bend-2")
    body_enum = FakeUnoEnum([lead_table, b1, b2])
    body.createEnumeration.return_value = body_enum

    cursors = list(covering_cursors(body))
    assert cursors == [cell_cur, tbl_cell_cur, body_cur]
    cell_cur.gotoRange.assert_any_call("end-2", True)
    tbl_cell_cur.gotoRange.assert_any_call("tend-2", True)
    tbl_cell_cur.gotoEnd.assert_called_once_with(True)
    body_cur.gotoRange.assert_called_once_with("bend-1", True)
    assert body_enum.hasMoreElements() is True


def _edge_doc(*, protected: bool, recording: bool = False):
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else MagicMock()
    doc.getTextSections.return_value.hasElements.return_value = True
    section = MagicMock()
    section.getParentSection.return_value = None
    section.getPropertyValue.side_effect = {"DocumentIndex": None, "IsProtected": protected}.get
    doc.getText.return_value.getEnd.return_value.getPropertyValue.return_value = section
    return doc, section


def test_open_edge_paragraph_after_protected_section():
    doc, section = _edge_doc(protected=True)

    assert open_edge_paragraph(doc, "end") is True
    doc.getText.return_value.insertTextContentAfter.assert_called_once_with(doc.createInstance.return_value, section)


@pytest.mark.parametrize("protected,recording", [(False, False), (True, True)])
def test_open_edge_paragraph_adds_nothing(protected, recording):
    doc, _section = _edge_doc(protected=protected, recording=recording)

    assert open_edge_paragraph(doc, "end") is False
    doc.getText.return_value.insertTextContentAfter.assert_not_called()
