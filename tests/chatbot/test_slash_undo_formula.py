# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for /undo and /formula slash handlers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.slash_undo_formula import (
    FORMULA_UNDO_TITLE,
    SlashFormulaPromptError,
    build_slash_formula_prompt,
    clean_formula_model_reply,
    insert_slash_formula_on_main,
)
from plugin.doc import agent_undo as au


def test_clean_formula_model_reply():
    assert clean_formula_model_reply("```\n=SUM(A1:A5)\n```") == "=SUM(A1:A5)"
    assert clean_formula_model_reply("  =A1+B1  ") == "=A1+B1"
    assert clean_formula_model_reply("not a formula") == "not a formula"


def test_build_slash_formula_prompt_uses_data_array_and_range_top_left():
    header_range = MagicMock()
    header_range.getDataArray.return_value = (("Name", "Qty"),)
    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    sheet.getCellByPosition.side_effect = lambda col, row: MagicMock(
        name=f"cell_{col}_{row}",
        getCellAddress=MagicMock(return_value=SimpleNamespace(Column=col, Row=row)),
        getSpreadsheet=MagicMock(return_value=SimpleNamespace(isProtected=lambda: False)),
    )
    sheet.getCellRangeByPosition.return_value = header_range
    cursor = MagicMock()
    used = SimpleNamespace(StartColumn=0, StartRow=0, EndColumn=1, EndRow=5)
    cursor.getRangeAddress.return_value = used
    sheet.createCursor.return_value = cursor

    selection = MagicMock()
    selection.getRangeAddress.return_value = SimpleNamespace(StartColumn=2, StartRow=3, EndColumn=4, EndRow=6)
    view = SimpleNamespace(ActiveSheet=sheet, getSelection=lambda: selection)
    model = SimpleNamespace(CurrentController=view, isReadonly=lambda: False)

    prompt, target, _cell = build_slash_formula_prompt(model, "total qty")
    assert target == "C4"
    sheet.getCellByPosition.assert_called_with(2, 3)
    assert "Name | Qty" in prompt
    assert "C4" in prompt


def test_build_slash_formula_prompt_non_cell_selection():
    view = SimpleNamespace(ActiveSheet=MagicMock(), getSelection=lambda: None)
    model = SimpleNamespace(CurrentController=view)
    with pytest.raises(SlashFormulaPromptError):
        build_slash_formula_prompt(model, "x")


def test_insert_slash_formula_on_main_uses_undo_context():
    cell = MagicMock()
    cell.getError.return_value = 0
    cell.getSpreadsheet.return_value.isProtected.return_value = False
    model = MagicMock()
    model.isReadonly.return_value = False
    host = MagicMock()
    formula = "=SUM(A1:A2)"
    recorded: list[str] = []

    def fake_commit(
        doc: object,
        title: str,
        fn: object,
        *,
        what: object | None = None,
        session: object | None = None,
    ):
        from plugin.doc.compound_undo import UndoOutcome
        from plugin.framework.i18n import _

        assert doc is model
        assert title == _(FORMULA_UNDO_TITLE)
        assert session is None
        fn()
        return UndoOutcome()

    with (
        patch("plugin.doc.compound_undo.commit_or_rollback", side_effect=fake_commit),
        patch("plugin.doc.agent_undo.record_agent_turn_before", side_effect=lambda d: recorded.append("before")),
        patch("plugin.doc.agent_undo.record_agent_turn_after", side_effect=lambda d: recorded.append("after")),
    ):
        insert_slash_formula_on_main(
            host,
            model=model,
            cell=cell,
            target_addr="B2",
            chunks=[formula],
        )

    cell.setFormula.assert_called_once_with(formula)
    assert recorded == ["before", "after"]
    host.append_output.assert_called_once()
    assert formula in host.append_output.call_args[0][0]


def test_insert_slash_formula_reports_cell_error():
    cell = MagicMock()
    cell.getError.return_value = 508
    cell.getSpreadsheet.return_value.isProtected.return_value = False
    model = MagicMock()
    model.isReadonly.return_value = False
    host = MagicMock()
    with patch("plugin.doc.compound_undo.commit_or_rollback") as mock_commit:
        from plugin.doc.compound_undo import UndoOutcome

        mock_commit.return_value = UndoOutcome()
        with patch("plugin.doc.agent_undo.record_agent_turn_before"):
            with patch("plugin.doc.agent_undo.record_agent_turn_after"):
                insert_slash_formula_on_main(
                    host,
                    model=model,
                    cell=cell,
                    target_addr="A1",
                    chunks=["=SUM(A1;A2)"],
                )
    assert "error" in host.append_output.call_args[0][0].lower()


class _InsertUndoManager:
    def __init__(self) -> None:
        self._titles: list[str] = []
        self.undo_calls = 0

    def getAllUndoActionTitles(self) -> list[str]:
        return list(self._titles)

    def isLocked(self) -> bool:
        return False

    def enterUndoContext(self, title: str) -> None:
        self._titles.insert(0, title)

    def leaveUndoContext(self) -> None:
        return None

    def undo(self) -> None:
        self.undo_calls += 1
        if self._titles:
            self._titles.pop(0)

    def clearRedo(self) -> None:
        return None


def test_insert_slash_formula_records_undo_and_undo_reverts():
    um = _InsertUndoManager()
    doc = MagicMock()
    doc.isReadonly.return_value = False
    doc.getUndoManager.return_value = um
    cell = MagicMock()
    cell.getError.return_value = 0
    cell.getSpreadsheet.return_value.isProtected.return_value = False
    host = MagicMock()
    formula = "=SUM(A1;A2)"

    with patch("plugin.doc.agent_undo.compute_doc_key", return_value="uid:formula-test"):
        au.clear_agent_undo_record(doc)
        insert_slash_formula_on_main(
            host,
            model=doc,
            cell=cell,
            target_addr="A1",
            chunks=[formula],
        )
        cell.setFormula.assert_called_once_with(formula)
        msg = au.undo_last_agent_edit(doc)
        assert "1 steps" in msg
        assert um.undo_calls == 1


def test_insert_slash_formula_locked_undo_shows_user_message():
    doc = MagicMock()
    doc.isReadonly.return_value = False
    doc.getUndoManager.return_value.isLocked.return_value = True
    cell = MagicMock()
    cell.getSpreadsheet.return_value.isProtected.return_value = False
    host = MagicMock()

    with patch("plugin.doc.agent_undo.compute_doc_key", return_value="uid:formula-locked"):
        au.clear_agent_undo_record(doc)
        insert_slash_formula_on_main(
            host,
            model=doc,
            cell=cell,
            target_addr="A1",
            chunks=["=SUM(A1;A2)"],
        )

    cell.setFormula.assert_not_called()
    output = host.append_output.call_args[0][0]
    assert "not recording undo" in output
    assert "Tell the user" not in output
    assert "Do not repeat the call" not in output


def test_run_slash_formula_worker_dict_error_payload_and_outcome():
    from plugin.chatbot.slash_undo_formula import run_slash_formula_worker
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error

    host = SimpleNamespace(
        append_output=MagicMock(),
        _send_cancellation=None,
        _stop_requested_fallback=False,
        _orphan_send_outcome="ready",
    )
    cell = MagicMock()
    model = MagicMock()

    def fake_stream(_ctx, _client, _prompt, _sys, _max, _apply, _on_done, on_error, **_kw):
        on_error({"status": "error", "code": "RATE_LIMIT", "message": "Rate limit exceeded"})

    with (
        patch("plugin.chatbot.selection.create_validated_client", return_value=MagicMock()),
        patch("plugin.chatbot.slash_undo_formula.build_slash_formula_prompt", return_value=("p", "A1", cell)),
        patch("plugin.chatbot.selection.stream_completion", side_effect=fake_stream),
    ):
        run_slash_formula_worker(host, ctx=object(), model=model, description="sum")

    assert send_outcome_is_error(host)
    output = host.append_output.call_args[0][0]
    assert "Rate limit exceeded" in output


def test_run_slash_formula_worker_early_error_records_error_outcome():
    from plugin.chatbot.slash_undo_formula import run_slash_formula_worker
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error

    host = SimpleNamespace(
        append_output=MagicMock(),
        _send_cancellation=None,
        _stop_requested_fallback=False,
        _orphan_send_outcome="ready",
    )
    with patch("plugin.chatbot.selection.create_validated_client", return_value=None):
        run_slash_formula_worker(host, ctx=object(), model=MagicMock(), description="sum")
    assert send_outcome_is_error(host)

    host._orphan_send_outcome = "ready"
    with (
        patch("plugin.chatbot.selection.create_validated_client", return_value=MagicMock()),
        patch("plugin.chatbot.slash_undo_formula.build_slash_formula_prompt", side_effect=SlashFormulaPromptError("Select a cell first.")),
    ):
        run_slash_formula_worker(host, ctx=object(), model=MagicMock(), description="sum")
    assert send_outcome_is_error(host)


def test_run_slash_formula_worker_stopped_records_stopped_outcome():
    from plugin.chatbot.slash_undo_formula import run_slash_formula_worker
    from plugin.chatbot.tool_loop_actions import send_outcome_is_stopped

    host = SimpleNamespace(
        append_output=MagicMock(),
        _send_cancellation=None,
        _stop_requested_fallback=False,
        _orphan_send_outcome="ready",
    )

    def fake_stream(_ctx, _client, _prompt, _sys, _max, _apply, _on_done, _on_error, **kw):
        kw["on_stopped_fn"]()

    with (
        patch("plugin.chatbot.selection.create_validated_client", return_value=MagicMock()),
        patch("plugin.chatbot.slash_undo_formula.build_slash_formula_prompt", return_value=("p", "A1", MagicMock())),
        patch("plugin.chatbot.selection.stream_completion", side_effect=fake_stream),
    ):
        run_slash_formula_worker(host, ctx=object(), model=MagicMock(), description="sum")

    assert send_outcome_is_stopped(host)


def test_insert_slash_formula_on_main_non_formula_reply_records_error_outcome():
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error

    host = SimpleNamespace(append_output=MagicMock(), _orphan_send_outcome="ready")
    insert_slash_formula_on_main(
        host,
        model=MagicMock(),
        cell=MagicMock(),
        target_addr="A1",
        chunks=["I cannot write that formula."],
    )
    assert send_outcome_is_error(host)
    assert "I cannot write that formula." in host.append_output.call_args[0][0]


def test_insert_slash_formula_on_main_reraises_disposed_without_touching_model():
    from plugin.framework.errors import DocumentDisposedError

    cell = MagicMock()
    cell.getSpreadsheet.return_value.isProtected.return_value = False
    model = MagicMock()
    model.isReadonly.return_value = False
    host = MagicMock()
    after_calls: list[object] = []

    with (
        patch("plugin.doc.agent_undo.record_agent_turn_before"),
        patch("plugin.doc.agent_undo.record_agent_turn_after", side_effect=after_calls.append),
        patch("plugin.doc.compound_undo.commit_or_rollback", side_effect=DocumentDisposedError("closed")),
    ):
        with pytest.raises(DocumentDisposedError):
            insert_slash_formula_on_main(
                host,
                model=model,
                cell=cell,
                target_addr="A1",
                chunks=["=SUM(A1:A2)"],
            )

    assert after_calls == []


def test_build_slash_formula_prompt_refuses_protected_locked_cell():
    from tests.doc_stubs import CalcDocStub, set_stub_locked

    doc = CalcDocStub(data=[["Name", "Qty"], ["a", 1]], selection="A2")
    sheet = doc.getSheets().getByIndex(0)
    sheet.isProtected = lambda: True
    cell = sheet.getCellByPosition(0, 1)
    set_stub_locked(cell, True)

    with pytest.raises(SlashFormulaPromptError, match="protected"):
        build_slash_formula_prompt(doc, "sum")


def test_insert_slash_formula_on_main_refuses_protected_locked_cell():
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error
    from tests.doc_stubs import CalcDocStub, set_stub_locked

    doc = CalcDocStub(data=[["Name", "Qty"], ["a", 1]])
    sheet = doc.getSheets().getByIndex(0)
    sheet.isProtected = lambda: True
    cell = sheet.getCellByPosition(1, 1)
    set_stub_locked(cell, True)
    host = SimpleNamespace(append_output=MagicMock(), _orphan_send_outcome="ready")

    with (
        patch("plugin.doc.agent_undo.record_agent_turn_before") as before,
        patch("plugin.doc.compound_undo.commit_or_rollback") as commit,
    ):
        insert_slash_formula_on_main(
            host,
            model=doc,
            cell=cell,
            target_addr="B2",
            chunks=["=SUM(B2:B2)"],
        )

    before.assert_not_called()
    commit.assert_not_called()
    assert cell.getFormula() == ""
    assert send_outcome_is_error(host)
    output = host.append_output.call_args[0][0]
    assert "protected" in output.lower()
    assert "sheet_protect" not in output


def test_insert_slash_formula_on_main_refuses_readonly_workbook():
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error
    from tests.doc_stubs import CalcDocStub

    doc = CalcDocStub(data=[["Name", "Qty"], ["a", 1]])
    doc.isReadonly = lambda: True
    cell = doc.getSheets().getByIndex(0).getCellByPosition(1, 1)
    host = SimpleNamespace(append_output=MagicMock(), _orphan_send_outcome="ready")

    with (
        patch("plugin.doc.agent_undo.record_agent_turn_before") as before,
        patch("plugin.doc.compound_undo.commit_or_rollback") as commit,
    ):
        insert_slash_formula_on_main(
            host,
            model=doc,
            cell=cell,
            target_addr="B2",
            chunks=["=SUM(B2:B2)"],
        )

    before.assert_not_called()
    commit.assert_not_called()
    assert cell.getFormula() == ""
    assert send_outcome_is_error(host)
    assert "read-only" in host.append_output.call_args[0][0].lower()


def test_slash_formula_allows_unlocked_cell_on_protected_sheet():
    from plugin.chatbot.tool_loop_actions import send_outcome_is_error
    from plugin.doc.compound_undo import UndoOutcome
    from tests.doc_stubs import CalcDocStub, set_stub_locked

    doc = CalcDocStub(data=[["Name", "Qty"], ["a", 1]], selection="B2")
    sheet = doc.getSheets().getByIndex(0)
    sheet.isProtected = lambda: True
    cell = sheet.getCellByPosition(1, 1)
    set_stub_locked(cell, False)
    host = SimpleNamespace(append_output=MagicMock(), _orphan_send_outcome="ready")

    prompt, target, returned_cell = build_slash_formula_prompt(doc, "sum")
    assert target == "B2"
    assert returned_cell is cell
    assert "B2" in prompt

    def fake_commit(_doc, _title, fn, **_kw):
        fn()
        return UndoOutcome()

    with (
        patch("plugin.doc.compound_undo.commit_or_rollback", side_effect=fake_commit),
        patch("plugin.doc.agent_undo.record_agent_turn_before"),
        patch("plugin.doc.agent_undo.record_agent_turn_after"),
    ):
        insert_slash_formula_on_main(
            host,
            model=doc,
            cell=cell,
            target_addr="B2",
            chunks=["=SUM(B2;B2)"],
        )

    assert not send_outcome_is_error(host)
    assert cell.getFormula() == "=SUM(B2;B2)"


def test_insert_slash_formula_on_main_reraises_disposed_from_editability_check():
    from plugin.framework.errors import DocumentDisposedError

    class DisposedException(Exception):
        pass

    model = MagicMock()
    model.isReadonly.side_effect = DisposedException("SfxBaseModel disposed")
    cell = MagicMock()
    host = MagicMock()
    after_calls: list[object] = []

    with (
        patch("plugin.doc.agent_undo.record_agent_turn_before") as before,
        patch("plugin.doc.agent_undo.record_agent_turn_after", side_effect=after_calls.append),
    ):
        with pytest.raises(DocumentDisposedError):
            insert_slash_formula_on_main(
                host,
                model=model,
                cell=cell,
                target_addr="A1",
                chunks=["=SUM(A1:A2)"],
            )

    before.assert_not_called()
    assert after_calls == []
    cell.setFormula.assert_not_called()
