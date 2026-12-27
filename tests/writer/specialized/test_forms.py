# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for Calc form text insertion and per-field error reporting.

No LibreOffice process. Cell types are stubs with the same ``.value`` name
PyUNO's ``CellContentType`` enum exposes.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.config import save
from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE
from plugin.framework.errors import ToolExecutionError


from plugin.writer.specialized.forms import (
    FormCreate,
    FormEditControl,
    FormDeleteControl,
    FormGenerate,
    FormListControls,
    _append_text_to_calc_active_area,
    _create_control,
    _resolve_form_page,
)
from plugin.tests.testing_utils import DisposedException


def _cell(kind, displayed=""):
    cell = MagicMock()
    if isinstance(kind, str):
        cell.getType.return_value = SimpleNamespace(value=kind)
    else:
        cell.getType.return_value = kind
    cell.getString.return_value = displayed
    return cell


def _doc_with_cell(cell, col=1, row=2):
    doc = MagicMock()
    controller = MagicMock()
    sheet = MagicMock()
    controller.ActiveSheet = sheet
    doc.getCurrentController.return_value = controller
    addr = SimpleNamespace(StartColumn=col, StartRow=row)
    selection = MagicMock()
    selection.getRangeAddress.return_value = addr
    controller.getSelection.return_value = selection
    sheet.getCellByPosition.return_value = cell
    return doc, sheet


def test_append_text_leaves_formula_and_value_cells():
    for kind in ("FORMULA", "VALUE"):
        cell = _cell(kind, "=A1+1" if kind == "FORMULA" else "42")
        doc, sheet = _doc_with_cell(cell, col=3, row=4)
        _append_text_to_calc_active_area(doc, " Name ")
        cell.setString.assert_not_called()
        sheet.getCellByPosition.assert_called_once_with(3, 4)


def test_append_text_leaves_enum_repr_formula():
    # Same shape as ``str(uno.Enum)`` when ``.value`` is not present.
    class EnumRepr:
        def __str__(self):
            return "<Enum instance com.sun.star.table.CellContentType ('FORMULA')>"

    cell = _cell(EnumRepr(), "=SUM(A1:A2)")
    doc, _sheet = _doc_with_cell(cell)
    _append_text_to_calc_active_area(doc, " ")
    cell.setString.assert_not_called()


def test_append_text_appends_to_text_and_writes_empty():
    text_cell = _cell("TEXT", "Hi")
    doc, _sheet = _doc_with_cell(text_cell)
    _append_text_to_calc_active_area(doc, " there")
    text_cell.setString.assert_called_once_with("Hi there")

    empty = _cell("EMPTY", "should-not-be-read")
    doc, _sheet = _doc_with_cell(empty)
    _append_text_to_calc_active_area(doc, "Label ")
    empty.setString.assert_called_once_with("Label ")
    empty.getString.assert_not_called()


def test_append_text_skips_unknown_cell_type():
    cell = MagicMock()
    cell.getString.return_value = "=A1"
    doc, _sheet = _doc_with_cell(cell)
    _append_text_to_calc_active_area(doc, " ")
    cell.setString.assert_not_called()


def test_append_text_without_selection_uses_a1():
    cell = _cell("EMPTY", "")
    doc = MagicMock()
    controller = MagicMock()
    sheet = MagicMock()
    controller.ActiveSheet = sheet
    controller.getSelection.return_value = SimpleNamespace()
    doc.getCurrentController.return_value = controller
    sheet.getCellByPosition.return_value = cell

    _append_text_to_calc_active_area(doc, "Label")

    sheet.getCellByPosition.assert_called_once_with(0, 0)
    cell.setString.assert_called_once_with("Label")


@pytest.mark.parametrize(("kind", "displayed"), [("EMPTY", ""), ("TEXT", "Item")])
def test_insert_space_leaves_calc_cells_unchanged(monkeypatch, kind, displayed):
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda doc: True)
    cell = _cell(kind, displayed)
    doc, _sheet = _doc_with_cell(cell)

    FormCreate()._insert_space(SimpleNamespace(doc=doc))

    doc.getCurrentController.assert_not_called()
    cell.setString.assert_not_called()


def test_insert_text_skips_formula_cells(monkeypatch):
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda doc: True)
    cell = _cell("FORMULA", "=B2")
    doc, _sheet = _doc_with_cell(cell)

    FormGenerate()._insert_text(SimpleNamespace(doc=doc), "<b>Name</b> extra", page_cursors=None)

    cell.setString.assert_not_called()


def test_insert_text_appends_plain_label_on_text_cell(monkeypatch):
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda doc: True)
    cell = _cell("TEXT", "Hi")
    doc, _sheet = _doc_with_cell(cell)
    FormGenerate()._insert_text(SimpleNamespace(doc=doc), "<p>Name</p>", page_cursors=None)
    cell.setString.assert_called_once_with("HiName ")


def _undo_mgr(doc, title="WriterAgent: Form Create"):
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    # Empty before the outer group opens, then that title while it is the newest step,
    # so the failed batch is the one undo() is asked to remove.
    mgr.getAllUndoActionTitles.side_effect = lambda: (title,) if mgr.enterUndoContext.called else ()
    doc.getUndoManager.return_value = mgr
    return mgr


def _mock_form_ctx(doc=None):
    if doc is None:
        doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.return_value = ["WriterAgent: Form Create", "WriterAgent: Form Generate"]
    doc.getUndoManager.return_value = mgr
    return SimpleNamespace(doc=doc, ctx=MagicMock())


def _patch_field_creator(monkeypatch, failing_name):
    def _execute(ctx, *, page_cursors=None, **kwargs):
        if kwargs.get("name") == failing_name:
            return {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "no draw page"}
        return {"status": "ok", "message": "created", "control_name": kwargs.get("name")}

    monkeypatch.setattr("plugin.writer.specialized.forms._create_control", _execute)


def test_form_create_reports_field_failures(monkeypatch):
    _patch_field_creator(monkeypatch, "bad")
    tool = FormCreate()
    monkeypatch.setattr(tool, "_insert_space", lambda ctx: None)

    res = tool.execute(_mock_form_ctx(), fields=[{"control": "text", "name": "ok1"}, {"control": "text", "name": "bad"}])

    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "bad: no draw page" in res["message"]
    assert "1 of 2" in res["message"]
    assert res["details"]["results"][0]["status"] == "ok"
    assert res["details"]["results"][1]["message"] == "no draw page"


def test_form_generate_reports_field_failures(monkeypatch):
    _patch_field_creator(monkeypatch, "bad")
    tool = FormGenerate()
    monkeypatch.setattr(tool, "_insert_text", lambda ctx, text, page_cursors=None: [])

    res = tool._process_form_content(_mock_form_ctx(), "Hello {FIELD:control='text',name='bad',label='X'} tail")

    assert res["status"] == "error"
    assert "bad: no draw page" in res["message"]
    assert res["details"]["results"][0]["status"] == "error"


def test_form_generate_reports_unparsed_field_tag():
    tool = FormGenerate()
    tool._insert_text = lambda ctx, text, page_cursors=None: []

    res = tool._process_form_content(_mock_form_ctx(), "Intro {FIELD:broken} end")

    assert res["status"] == "error"
    assert "Could not parse form field tag" in res["message"]


def test_form_generate_insert_text_typeerror_is_not_retried():
    tool = FormGenerate()
    calls = []

    def fake_insert(ctx, text, page_cursors=None):
        calls.append(text)
        raise TypeError("simulated error")

    tool._insert_text = fake_insert

    res = tool._process_form_content(_mock_form_ctx(), "plain text")

    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "the change was rolled back" in res["message"]
    assert "simulated error" in res["message"]
    assert calls == ["plain text"]


def test_form_generate_blocks_llm_wait_off_ui_thread(monkeypatch):
    tool = FormGenerate()
    assert tool.is_async() is True

    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)

    ctx = MagicMock()

    with patch("plugin.writer.specialized.forms.get_api_config"), \
         patch("plugin.framework.client.llm_client.LlmClient"):
        res = tool.execute(ctx, description="test form")

        assert res["status"] == "error"
        assert "FormGenerate LLM call must not run on the UI thread" in res["message"]


def test_resolve_form_page_reraises_disposed(monkeypatch):
    doc = MagicMock()
    monkeypatch.setattr("plugin.writer.specialized.forms.is_draw", lambda d: True)

    bridge_mock = MagicMock()
    bridge_mock.get_pages.return_value.getCount.return_value = 1
    bridge_mock.get_pages.return_value.getByIndex.side_effect = DisposedException("closed")
    monkeypatch.setattr("plugin.draw.bridge.DrawBridge", lambda d: bridge_mock)

    with pytest.raises(DisposedException):
        _resolve_form_page(doc, page=0)

    bridge_mock.get_pages.return_value.getByIndex.side_effect = IndexError("bad index")
    assert _resolve_form_page(doc, page=0) is None


def test_append_text_multi_range_selection_uses_first_range():
    cell = _cell("EMPTY", "")
    doc = MagicMock()
    controller = MagicMock()
    sheet = MagicMock()
    controller.ActiveSheet = sheet
    addr = SimpleNamespace(StartColumn=2, StartRow=3)
    selection = MagicMock(spec=["getRangeAddresses"])
    selection.getRangeAddresses.return_value = [addr]
    controller.getSelection.return_value = selection
    doc.getCurrentController.return_value = controller
    sheet.getCellByPosition.return_value = cell

    _append_text_to_calc_active_area(doc, "Label")

    sheet.getCellByPosition.assert_called_once_with(2, 3)
    cell.setString.assert_called_once_with("Label")


def test_forms_create_rejects_bad_date():
    doc = MagicMock()
    ctx = SimpleNamespace(doc=doc)
    res = _create_control(ctx, control="date", name="dt", default_value="32.13.2026")
    assert res["status"] == "error"
    assert "Invalid date format" in res["message"]
    doc.createInstance.assert_not_called()


def test_forms_edit_invalid_state_leaves_model_untouched():
    doc = MagicMock()
    dp = MagicMock()
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "target_ctrl"
    model = MagicMock(spec=["Name", "Label", "State"])
    model.Name = "target_ctrl"
    shape.Control = model
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape

    ctx = SimpleNamespace(doc=doc)
    with patch("plugin.writer.specialized.forms._resolve_form_page", return_value=dp):
        res = FormEditControl().execute(ctx, name="target_ctrl", state="not-a-state", new_name="new_ctrl", label="Should Not Change")
        assert res["status"] == "error"
        assert "Could not interpret" in res["message"]
        # Neither Name nor Label were updated
        assert model.Name == "target_ctrl"
        assert shape.Name == "target_ctrl"
        assert not hasattr(model, "Label") or model.Label != "Should Not Change"


def test_forms_coerce_items_string():
    from plugin.writer.specialized.forms import _coerce_items
    assert _coerce_items("a, b, c") == ["a", "b", "c"]
    assert _coerce_items(["x", "y"]) == ["x", "y"]
    assert _coerce_items(123) is None


def test_forms_parse_field_tag_requires_name_and_valid_control():
    tool = FormGenerate()
    # Missing name
    assert tool._parse_field_tag("{FIELD:control='text'}") is None
    # Missing control
    assert tool._parse_field_tag("{FIELD:name='my_name'}") is None
    # Invalid control
    assert tool._parse_field_tag("{FIELD:control='teleport',name='ctrl'}") is None
    # Valid
    parsed = tool._parse_field_tag("{FIELD:control='combobox',name='c1',items='one,two'}")
    assert parsed is not None
    assert parsed["control"] == "combobox"
    assert parsed["name"] == "c1"
    assert parsed["items"] == ["one", "two"]


def test_form_create_control_disposal_from_create_instance_propagates():
    from plugin.framework.errors import DocumentDisposedError

    doc = MagicMock()
    doc.createInstance.side_effect = DocumentDisposedError("closed")
    ctx = SimpleNamespace(doc=doc)
    with pytest.raises(DocumentDisposedError):
        _create_control(ctx, control="text", name="fld")


def test_commit_form_batch_rollback_failed_returns_owner_payload(monkeypatch):
    from plugin.writer.specialized import forms

    doc = MagicMock()
    mgr = _undo_mgr(doc)
    mgr.undo.side_effect = RuntimeError("undo failed")

    def mutate():
        raise ValueError("field failed")

    res = forms._commit_form_batch(
        SimpleNamespace(doc=doc, ctx=MagicMock()),
        "WriterAgent: Form Create",
        mutate,
        "this form creation",
        "Could not create the form fields; the change was rolled back",
        None,
    )
    assert res is not None
    assert res.get("code") == "ROLLBACK_FAILED"
    assert "undo failed" in res["message"]
    assert "field failed" in res["message"]


def test_form_create_raised_insert_is_rolled_back_and_reported(monkeypatch):
    tool = FormCreate()
    monkeypatch.setattr(
        "plugin.writer.specialized.forms._create_control",
        lambda *a, **k: {"status": "ok", "message": "created"},
    )

    def boom(self, ctx):
        raise RuntimeError("no cursor")

    monkeypatch.setattr(FormCreate, "_insert_space", boom)

    doc = MagicMock()
    mgr = _undo_mgr(doc)

    res = tool.execute(SimpleNamespace(doc=doc, ctx=MagicMock()), fields=[{"control": "text", "name": "ok1"}])

    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert "the change was rolled back" in res["message"]
    assert "no cursor" in res["message"]
    mgr.undo.assert_called_once()


def test_form_create_field_failure_reports_whole_batch_undone(monkeypatch):
    """The payload lists successful fields as ok even though the batch was undone, so the message must say they are gone."""
    tool = FormCreate()

    def fake_create(*_a, **k):
        name = k.get("name")
        if name == "ok1":
            return {"status": "ok", "message": "created"}
        if name == "bad":
            return {"status": "error", "message": "unknown control"}
        raise AssertionError(name)

    monkeypatch.setattr("plugin.writer.specialized.forms._create_control", fake_create)
    monkeypatch.setattr(FormCreate, "_insert_space", lambda self, ctx: None)

    doc = MagicMock()
    mgr = _undo_mgr(doc)

    res = tool.execute(
        SimpleNamespace(doc=doc, ctx=MagicMock()),
        fields=[{"control": "text", "name": "ok1"}, {"control": "text", "name": "bad"}],
    )

    assert res["status"] == "error"
    mgr.undo.assert_called_once()
    assert "whole batch was undone" in res["message"]


@pytest.mark.parametrize(
    ("action", "expected_clause", "unexpected_clause"),
    [
        (
            "form_generate",
            "call form_generate again or build the fields with form_create.",
            "send the full list again",
        ),
        (
            "form_create",
            "fix the failed entries and send the full list again.",
            "call form_generate again",
        ),
    ],
)
def test_field_failure_result_retry_clause_by_action(action, expected_clause, unexpected_clause):
    from plugin.writer.specialized.forms import _field_failure_result

    res = _field_failure_result(
        [{"status": "ok"}, {"status": "error", "message": "boom"}],
        action=action,
        names=["ok1", "bad"],
    )

    assert res is not None
    assert expected_clause in res["message"]
    assert unexpected_clause not in res["message"]


class _FakeDrawPage:
    def __init__(self) -> None:
        self.shapes: list[object] = []

    def getCount(self) -> int:
        return len(self.shapes)

    def getByIndex(self, index: int) -> object:
        return self.shapes[index]

    def add(self, shape: object) -> None:
        self.shapes.append(shape)

    def remove(self, shape: object) -> None:
        self.shapes.remove(shape)


def _make_draw_batch_setup():
    doc = MagicMock()
    doc.supportsService = lambda s: s == DRAW_DOCUMENT_SERVICE
    mgr = _undo_mgr(doc)
    doc.createInstance.side_effect = lambda _svc: MagicMock()
    page = _FakeDrawPage()
    return doc, mgr, page


def test_form_create_draw_field_failure_removes_the_batch(monkeypatch):
    tool = FormCreate()
    doc, mgr, page = _make_draw_batch_setup()
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda *_a, **_k: page)

    res = tool.execute(
        SimpleNamespace(doc=doc, ctx=MagicMock()),
        fields=[{"control": "text", "name": "ok1"}, {"control": "bogus", "name": "bad"}],
    )

    assert res["status"] == "error"
    assert page.shapes == []
    mgr.undo.assert_called_once()
    assert "whole batch was undone" in res["message"]


def test_form_create_draw_raised_insert_removes_added_controls(monkeypatch):
    tool = FormCreate()
    doc, mgr, page = _make_draw_batch_setup()
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda *_a, **_k: page)

    def boom(self, ctx):
        raise RuntimeError("no cursor")

    monkeypatch.setattr(FormCreate, "_insert_space", boom)

    res = tool.execute(
        SimpleNamespace(doc=doc, ctx=MagicMock()),
        fields=[{"control": "text", "name": "ok1"}],
    )

    assert res["status"] == "error"
    assert page.shapes == []
    mgr.undo.assert_called_once()
    assert "the change was rolled back" in res["message"]


def test_form_create_locked_undo_manager_rejects(monkeypatch):
    from plugin.doc.compound_undo import undo_unavailable_message

    tool = FormCreate()
    called = []
    monkeypatch.setattr("plugin.writer.specialized.forms._create_control", lambda *a, **k: called.append(True))

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = True
    doc.getUndoManager.return_value = mgr

    res = tool.execute(SimpleNamespace(doc=doc, ctx=MagicMock()), fields=[{"control": "text", "name": "ok1"}])

    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"] == undo_unavailable_message("this form creation")
    assert len(called) == 0
    mgr.enterUndoContext.assert_not_called()


def test_form_generate_passes_stop_checker_and_handles_user_stopped(monkeypatch):
    from plugin.framework.errors import WriterAgentException

    tool = FormGenerate()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)

    mock_client = MagicMock()
    scope = MagicMock()
    status_callback = MagicMock()

    stopped_exc = WriterAgentException("User cancelled", code="USER_STOPPED")
    mock_client.chat_completion_sync.side_effect = stopped_exc

    ctx = MagicMock()
    ctx.send_cancellation = scope
    ctx.status_callback = status_callback

    with patch("plugin.writer.specialized.forms.get_api_config"), \
         patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client):
        res = tool.execute(ctx, description="test form")

        assert res["status"] == "error"
        assert res["code"] == "USER_STOPPED"
        assert res["message"] == "User cancelled"
        mock_client.chat_completion_sync.assert_called_once()
        _, kwargs = mock_client.chat_completion_sync.call_args
        assert kwargs.get("cancel") is scope
        assert kwargs.get("status_callback") is status_callback


@pytest.mark.parametrize("reply", ["", " \n"])
def test_form_generate_empty_reply_is_an_error(monkeypatch, reply):
    tool = FormGenerate()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.run", lambda fn, *args, **kwargs: fn(*args, **kwargs))

    mock_client = MagicMock()
    mock_client.chat_completion_sync.return_value = reply

    ctx = _mock_form_ctx()
    ctx.send_cancellation = None
    ctx.status_callback = None

    with patch("plugin.writer.specialized.forms.get_api_config"), \
         patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client), \
         patch.object(tool, "_insert_text") as mock_insert:
        res = tool.execute(ctx, description="test form")

    assert res["status"] == "error"
    mock_insert.assert_not_called()


def test_form_generate_uses_chat_max_tokens(monkeypatch):
    save({"chat_max_tokens": 5000})
    tool = FormGenerate()
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: False)
    monkeypatch.setattr("plugin.framework.queue_executor.main.run", lambda fn, *args, **kwargs: {"status": "ok"})

    mock_client = MagicMock()
    mock_client.chat_completion_sync.return_value = "<p>Hi</p>"

    ctx = MagicMock()
    ctx.send_cancellation = None
    ctx.status_callback = None

    with patch("plugin.writer.specialized.forms.get_api_config"), \
         patch("plugin.framework.client.llm_client.LlmClient", return_value=mock_client):
        res = tool.execute(ctx, description="test form")

    assert res["status"] == "ok"
    assert mock_client.chat_completion_sync.call_args.kwargs["max_tokens"] == 5000


def test_form_create_control_listbox():
    doc = MagicMock()
    model = MagicMock()
    shape = MagicMock()
    instances = []

    def fake_create(service):
        instances.append(service)
        if "ListBox" in service:
            return model
        return shape

    doc.createInstance.side_effect = fake_create

    controller = MagicMock()
    doc.getCurrentController.return_value = controller
    selection = MagicMock()
    anchor = MagicMock()
    anchor.getText.return_value = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = anchor
    controller.getSelection.return_value = selection

    ctx = SimpleNamespace(doc=doc, selection_pin=None)
    res = _create_control(ctx, control="listbox", name="Choice", items=["a", "b"])

    assert res["status"] == "ok"
    assert any("ListBox" in s for s in instances)
    assert model.StringItemList == ("a", "b")


def test_draw_page_stacked_cursor_single_scan_and_y_positions(monkeypatch):
    from com.sun.star.awt import Point, Size

    dp = MagicMock()
    existing_shape = MagicMock()
    existing_shape.getPosition.return_value = Point(0, 0)
    existing_shape.getSize.return_value = Size(100, 500)
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = existing_shape

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    created_shapes = []

    def fake_create_instance(service):
        inst = MagicMock()
        if service == "com.sun.star.drawing.ControlShape":
            created_shapes.append(inst)
        return inst

    doc.createInstance.side_effect = fake_create_instance

    monkeypatch.setattr("plugin.writer.specialized.forms.is_draw", lambda d: True)
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda d: False)
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)

    tool = FormCreate()
    fields = [
        {"control": "text", "name": "t1", "height": 600},
        {"control": "text", "name": "t2", "height": 600},
        {"control": "text", "name": "t3", "height": 600},
    ]
    res = tool.execute(SimpleNamespace(doc=doc, ctx=MagicMock()), fields=fields)
    assert res["status"] == "ok"

    # getByIndex was called only once during initial page scan (for 1 existing shape)
    assert dp.getByIndex.call_count == 1

    # Check positions:
    # bottom = 800. first Y = 800 + 400 = 1200.
    # after h=600: next Y = 1200 + 600 + 400 = 2200.
    # after h=600: next Y = 2200 + 600 + 400 = 3200.
    assert created_shapes[0].setPosition.call_args[0][0].Y == 1200
    assert created_shapes[1].setPosition.call_args[0][0].Y == 2200
    assert created_shapes[2].setPosition.call_args[0][0].Y == 3200


def test_draw_form_create_stacks_per_page(monkeypatch):
    from com.sun.star.awt import Point, Size

    class _PlainPage:
        def __init__(self, existing_shape):
            self._shape = existing_shape
            self.added = []
            self.get_by_index_calls = 0

        def getCount(self):
            return 1

        def getByIndex(self, idx):
            self.get_by_index_calls += 1
            return self._shape

        def add(self, shape):
            self.added.append(shape)

    shape_a = MagicMock()
    shape_a.getPosition.return_value = Point(0, 0)
    shape_a.getSize.return_value = Size(100, 500)
    page_a = _PlainPage(shape_a)

    shape_b = MagicMock()
    shape_b.getPosition.return_value = Point(0, 200)
    shape_b.getSize.return_value = Size(100, 800)
    page_b = _PlainPage(shape_b)

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    created_shapes = []

    def fake_create_instance(service):
        inst = MagicMock()
        if service == "com.sun.star.drawing.ControlShape":
            created_shapes.append(inst)
        return inst

    doc.createInstance.side_effect = fake_create_instance

    def fake_resolve_form_page(d, p):
        if p is None or p == 0:
            return page_a
        if p == 1:
            return page_b
        return None

    monkeypatch.setattr("plugin.writer.specialized.forms.is_draw", lambda d: True)
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda d: False)
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", fake_resolve_form_page)

    tool = FormCreate()
    fields = [
        {"control": "text", "name": "f1", "height": 600},
        {"control": "text", "name": "f2", "page": 1, "height": 600},
        {"control": "text", "name": "f3", "page": 1, "height": 600},
        {"control": "text", "name": "f4", "page": 0, "height": 600},
    ]
    res = tool.execute(SimpleNamespace(doc=doc, ctx=MagicMock()), fields=fields)
    assert res["status"] == "ok"

    # Each page's getByIndex runs once
    assert page_a.get_by_index_calls == 1
    assert page_b.get_by_index_calls == 1

    # Page A bottom: max(800, 500) = 800. First Y = 800 + 400 = 1200.
    # Page B bottom: max(800, 1000) = 1000. First Y = 1000 + 400 = 1400.
    # Page B second field: 1400 + 600 + 400 = 2400.
    # Page A second field (field 4, page=0): 1200 + 600 + 400 = 2200.
    assert created_shapes[0].setPosition.call_args[0][0].Y == 1200
    assert created_shapes[1].setPosition.call_args[0][0].Y == 1400
    assert created_shapes[2].setPosition.call_args[0][0].Y == 2400
    assert created_shapes[3].setPosition.call_args[0][0].Y == 2200

    # Shapes added to respective pages
    assert page_a.added == [created_shapes[0], created_shapes[3]]
    assert page_b.added == [created_shapes[1], created_shapes[2]]


def test_draw_form_generate_interleaved_text_shares_cursor(monkeypatch):
    dp = MagicMock()
    dp.getCount.return_value = 0

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    control_shapes = []
    text_shapes = []

    def fake_create_instance(service):
        inst = MagicMock()
        if service == "com.sun.star.drawing.ControlShape":
            control_shapes.append(inst)
        return inst

    doc.createInstance.side_effect = fake_create_instance

    bridge = MagicMock()
    bridge.get_active_page.return_value = dp

    def fake_create_shape(doc, page, service, pos, sz, custom_shape_type=None, *, writer):
        sh = MagicMock()
        text_shapes.append((sh, pos.Y, sz.Height))
        return sh

    monkeypatch.setattr("plugin.draw.shapes.create_shape", fake_create_shape)

    monkeypatch.setattr("plugin.writer.specialized.forms.is_draw", lambda d: True)
    monkeypatch.setattr("plugin.writer.specialized.forms.is_calc", lambda d: False)
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)
    monkeypatch.setattr("plugin.draw.bridge.DrawBridge", lambda d: bridge)

    tool = FormGenerate()
    # Interleaved Draw text (h=1000) and control (h=600)
    content = "Label 1 {FIELD:control='text' name='c1'}"
    res = tool._process_form_content(SimpleNamespace(doc=doc, ctx=MagicMock()), content)
    assert res["status"] == "ok"

    # Label text placed first: Y = 1200 (h=1000)
    assert len(text_shapes) == 1
    assert text_shapes[0][1] == 1200
    # Next Y = 1200 + 1000 + 400 = 2600 for control shape
    assert len(control_shapes) == 1
    assert control_shapes[0].setPosition.call_args[0][0].Y == 2600


def test_calc_form_generate_records_shape_inserts_without_warning(monkeypatch):
    from plugin.writer.specialized import forms

    dp = MagicMock()
    dp.getCount.return_value = 0

    cell = MagicMock()
    cell.getType.return_value = SimpleNamespace(value="VALUE")
    sheet = MagicMock()
    sheet.getCellByPosition.return_value = cell
    controller = MagicMock()
    controller.ActiveSheet = sheet
    controller.getSelection.return_value = MagicMock(
        getRangeAddress=lambda: SimpleNamespace(StartColumn=0, StartRow=0)
    )

    doc = MagicMock()
    mgr = _undo_mgr(doc)
    doc.getCurrentController.return_value = controller
    doc.getDrawPages.return_value = MagicMock(getCount=lambda: 0)

    created_shapes = []

    def fake_create_instance(service):
        inst = MagicMock()
        if service == "com.sun.star.drawing.ControlShape":
            created_shapes.append(inst)
        return inst

    doc.createInstance.side_effect = fake_create_instance

    recorded_shapes = []
    monkeypatch.setattr(
        forms,
        "add_shape_insert_undo",
        lambda um, title, shape: recorded_shapes.append((um, title, shape)),
    )
    monkeypatch.setattr(forms, "is_calc", lambda d: True)
    monkeypatch.setattr(forms, "is_draw", lambda d: False)
    monkeypatch.setattr(forms, "_resolve_form_page", lambda d, p: dp)

    tool = FormGenerate()
    res = tool._process_form_content(
        SimpleNamespace(doc=doc, ctx=MagicMock()),
        "<p>Total</p>{FIELD:control='text',name='nm1'}",
    )
    assert res["status"] == "ok"
    assert "warnings" not in res
    assert len(created_shapes) == 1
    assert recorded_shapes == [(mgr, "WriterAgent: Form Generate", created_shapes[0])]
    cell.setString.assert_not_called()


def test_form_list_controls_handles_failing_shape(monkeypatch):
    from com.sun.star.awt import Point, Size

    bad_shape = MagicMock()
    bad_shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    bad_shape.getPosition.side_effect = RuntimeError("shape position corrupted")

    good_shape = MagicMock()
    good_shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    good_shape.Name = "good_control"
    model = MagicMock()
    model.Name = "good_control"
    model.supportsService.side_effect = lambda s: s == "com.sun.star.form.component.TextField"
    good_shape.Control = model
    good_shape.getPosition.return_value = Point(100, 200)
    good_shape.getSize.return_value = Size(300, 400)

    dp = MagicMock()
    dp.getCount.return_value = 2
    dp.getByIndex.side_effect = [bad_shape, good_shape]

    doc = MagicMock()
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)

    res = FormListControls().execute(SimpleNamespace(doc=doc))
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert res["controls"][0]["stale"] is True
    assert res["controls"][0]["index"] == 0
    assert "shape position corrupted" in res["controls"][0]["error"]
    assert res["controls"][1]["name"] == "good_control"
    assert res["controls"][1]["index"] == 1


def test_form_edit_and_delete_undo_atomic(monkeypatch):
    from com.sun.star.awt import Point, Size

    doc = MagicMock()
    dp = MagicMock()
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "ctrl1"
    shape.getPosition.return_value = Point(10, 20)
    shape.getSize.return_value = Size(100, 200)
    model = MagicMock(spec=["Name", "Label", "supportsService"])
    model.Name = "ctrl1"
    model.supportsService.return_value = False
    shape.Control = model
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)

    mgr = MagicMock()
    mgr.isLocked.return_value = True
    doc.getUndoManager.return_value = mgr
    ctx = SimpleNamespace(doc=doc)

    # Locked undo manager on edit -> UNDO_UNAVAILABLE
    edit_tool = FormEditControl()
    res = edit_tool.execute(ctx, name="ctrl1", label="New")
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"

    # Locked undo manager on delete -> UNDO_UNAVAILABLE
    del_tool = FormDeleteControl()
    res_del = del_tool.execute(ctx, name="ctrl1")
    assert res_del["status"] == "error"
    assert res_del["code"] == "UNDO_UNAVAILABLE"

    # Mid-edit exception calls rollback
    mgr.isLocked.return_value = False
    mgr.enterUndoContext.reset_mock()
    mgr.getAllUndoActionTitles.side_effect = lambda: ["WriterAgent: Edit form control"] if mgr.enterUndoContext.called else []
    shape.setPosition.side_effect = RuntimeError("drawing engine crashed")
    res_crash = edit_tool.execute(ctx, name="ctrl1", x=999)
    assert res_crash["status"] == "error"
    mgr.undo.assert_called()


def test_forms_edit_rejects_unsupported_properties(monkeypatch):
    doc = MagicMock()
    dp = MagicMock()
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "chk1"
    model = MagicMock(spec=["Name", "supportsService"])
    model.Name = "chk1"
    model.supportsService.side_effect = lambda s: "CheckBox" in s
    shape.Control = model
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)

    ctx = SimpleNamespace(doc=doc)
    tool = FormEditControl()

    # Model has no Label
    res = tool.execute(ctx, name="chk1", label="new label")
    assert res["status"] == "error"
    assert "checkbox control has no label." in res["message"]

    # Model has no Text
    res = tool.execute(ctx, name="chk1", text="some text")
    assert res["status"] == "error"
    assert "checkbox control has no text." in res["message"]

    # Model has no StringItemList
    res = tool.execute(ctx, name="chk1", items=["a", "b"])
    assert res["status"] == "error"
    assert "checkbox control has no items." in res["message"]


def test_forms_create_rejects_duplicate_name_on_page(monkeypatch):
    doc = MagicMock()
    dp = MagicMock()
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "ExistingField"
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape
    monkeypatch.setattr("plugin.writer.specialized.forms._resolve_form_page", lambda d, p: dp)

    ctx = SimpleNamespace(doc=doc)
    res = _create_control(ctx, control="text", name="ExistingField")
    assert res["status"] == "error"
    assert "already exists on this page" in res["message"]


def test_forms_generate_rejects_duplicate_name_in_batch(monkeypatch):
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    tool = FormGenerate()
    content = "{FIELD:control='text' name='same_name'} {FIELD:control='text' name='same_name'}"
    res = tool._process_form_content(SimpleNamespace(doc=doc, ctx=MagicMock(), selection_pin=None), content)
    assert res["status"] == "error"
    assert "Duplicate control name 'same_name' in batch." in res["message"]


def test_resolve_form_page_out_of_range(monkeypatch):
    doc = MagicMock()
    monkeypatch.setattr("plugin.writer.specialized.forms.is_draw", lambda d: True)
    bridge_mock = MagicMock()
    bridge_mock.get_pages.return_value.getCount.return_value = 2
    monkeypatch.setattr("plugin.draw.bridge.DrawBridge", lambda d: bridge_mock)

    with pytest.raises(ToolExecutionError) as exc_info:
        _resolve_form_page(doc, page=99)
    assert "Page index 99 is out of range (document has 2 pages)." in str(exc_info.value)


def test_parse_field_tag_quotes_and_empty_items():
    tool = FormGenerate()
    # Quotes containing other quote char
    p1 = tool._parse_field_tag('{FIELD:control="text" name="f1" label="It\'s"}')
    assert p1 is not None
    assert p1["label"] == "It's"

    p2 = tool._parse_field_tag('{FIELD:control=\'text\' name=\'f2\' label=\'say "hi"\'}')
    assert p2 is not None
    assert p2["label"] == 'say "hi"'

    # Empty items string
    p3 = tool._parse_field_tag('{FIELD:control="combobox" name="f3" items=""}')
    assert p3 is None

    p4 = tool._parse_field_tag("{FIELD:control='combobox' name='f4' items=''}")
    assert p4 is None


def test_form_tools_registered_for_all_doc_types():
    from plugin.app import get_tools

    registry = get_tools()
    form_tools = [
        "form_create",
        "form_create_control",
        "form_generate",
        "form_list_controls",
        "form_edit_control",
        "form_delete_control",
    ]

    for doc_type in ("writer", "calc", "draw", "impress"):
        tools = registry.get_tools(doc_type=doc_type, filter_doc_type=True, exclude_tiers=None)
        names = {t.name for t in tools}
        for ft in form_tools:
            assert ft in names, f"Form tool '{ft}' missing from registry for {doc_type}"


def test_form_create_control_items_comma_and_json_array():
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.specialized.forms import FormCreateControl, _items_or_error

    tool = FormCreateControl()
    ctx = SimpleNamespace(doc_type="writer", caller=None)
    for raw in ("a,b", '["a","b"]'):
        prep = prepare_tool_call(tool, ctx, "form_create_control", {"control": "combobox", "name": "cb", "items": raw})
        assert prep.error is None
        items, err = _items_or_error(prep.kwargs)
        assert err is None
        assert items == ["a", "b"]


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        ("HTML_IMPORT_FAILED", "LibreOffice could not import the content (x)."),
        ("MARKUP_IN_CONTROL", "Cannot insert HTML inside a form control."),
    ],
)
def test_form_generate_keeps_coded_import_error(code, detail):
    tool = FormGenerate()

    def fake_insert(ctx, text, page_cursors=None):
        raise ToolExecutionError(detail, code=code)

    tool._insert_text = fake_insert

    res = tool._process_form_content(_mock_form_ctx(), "plain text")

    assert res["status"] == "error"
    assert res["code"] == code
    assert "the change was rolled back" in res["message"]
    assert detail in res["message"]


@pytest.mark.parametrize(("state", "expected"), [("yes", 1), (True, 1), ("no", 0)])
def test_form_edit_control_state_accepts_string_and_bool(state, expected):
    from plugin.framework.tool import prepare_tool_call

    doc = MagicMock()
    doc.getUndoManager.return_value.isLocked.return_value = False
    dp = MagicMock()
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "target_ctrl"
    model = MagicMock(spec=["Name", "Label", "State"])
    model.Name = "target_ctrl"
    model.State = 1 - expected
    shape.Control = model
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape

    tool = FormEditControl()
    ctx = SimpleNamespace(doc=doc, doc_type="writer", caller=None)
    prep = prepare_tool_call(tool, ctx, "form_edit_control", {"name": "target_ctrl", "state": state})
    assert prep.error is None, prep.error

    with patch("plugin.writer.specialized.forms._resolve_form_page", return_value=dp):
        res = tool.execute(ctx, **prep.kwargs)
    assert res["status"] == "ok"
    assert model.State == expected


class _FakeControl:
    """Form model stub that supports exactly one component service."""

    def __init__(self, service, **props):
        self._service = f"com.sun.star.form.component.{service}"
        self.Name = "ctrl"
        for key, value in props.items():
            setattr(self, key, value)

    def supportsService(self, service):
        return service == self._service

    def setPropertyValue(self, name, value):
        setattr(self, name, value)


def _run_on_control(tool, model, **args):
    """Run *tool* on a page holding *model*, with arguments coerced and validated as in a real call."""
    from plugin.framework.tool import prepare_tool_call

    doc = MagicMock()
    doc.getUndoManager.return_value.isLocked.return_value = False
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.ControlShape"
    shape.Name = "ctrl"
    shape.Control = model
    dp = MagicMock()
    dp.getCount.return_value = 1
    dp.getByIndex.return_value = shape
    ctx = SimpleNamespace(doc=doc, doc_type="writer", caller=None)
    prep = prepare_tool_call(tool, ctx, tool.name, args)
    assert prep.error is None, prep.error
    with patch("plugin.writer.specialized.forms._resolve_form_page", return_value=dp):
        return tool.execute(ctx, **prep.kwargs)


def _listbox(items=("Low", "Medium", "High"), selected=(0,)):
    return _FakeControl("ListBox", StringItemList=items, SelectedItems=selected)


@pytest.mark.parametrize(
    ("items", "text", "selected"),
    [
        (("Low", "Medium", "High"), "Medium", (1,)),
        (("Low", "Medium", "High"), " mEDIUM ", (1,)),
        (("Low", "Medium", "High"), 2, (2,)),
        (("Low", "Medium", "High"), "2", (2,)),
        (("low", "Low"), "Low", (1,)),
        (("3", "2", "1"), "2", (1,)),
        (("Low", "Medium", "High"), "", ()),
        (("Low", "", "High"), "", (1,)),
    ],
)
def test_form_edit_control_selects_listbox_item(items, text, selected):
    model = _listbox(items)
    res = _run_on_control(FormEditControl(), model, name="ctrl", text=text)
    assert res["status"] == "ok", res
    assert model.SelectedItems == selected
    assert res["selected"] == list(selected)
    assert res["selected_labels"] == [items[i] for i in selected]


@pytest.mark.parametrize("text", ["Severe", 3, "3", -1, "²"])
def test_form_edit_control_bad_listbox_value_lists_items(text):
    model = _listbox()
    res = _run_on_control(FormEditControl(), model, name="ctrl", new_name="renamed", text=text)
    assert res["status"] == "error"
    assert "['Low', 'Medium', 'High']" in res["message"]
    assert model.SelectedItems == (0,)
    assert model.Name == "ctrl"


def test_form_edit_control_listbox_selection_past_end_of_items():
    """LibreOffice can hold a selected index beyond the item list; other edits must still succeed."""
    model = _listbox(items=("Yes", "No"), selected=(2,))
    res = _run_on_control(FormEditControl(), model, name="ctrl", new_name="renamed")
    assert res["status"] == "ok", res
    assert model.Name == "renamed"
    assert res["selected_labels"] == []


@pytest.mark.parametrize("text", ["2027-01-15", "15.01.2027"])
def test_form_edit_control_stores_date(text):
    model = _FakeControl("DateField", Date=None, Text="")
    with patch("plugin.writer.specialized.forms.uno.createUnoStruct", lambda _name: SimpleNamespace()):
        res = _run_on_control(FormEditControl(), model, name="ctrl", text=text)
    assert res["status"] == "ok", res
    assert (model.Date.Year, model.Date.Month, model.Date.Day) == (2027, 1, 15)
    assert model.Text == ""
    assert res["date"] == "2027-01-15"
    assert "text" not in res


@pytest.mark.parametrize("text", ["next Friday", "2027-02-30", 20270115])
def test_form_edit_control_invalid_date_keeps_stored_date(text):
    stored = SimpleNamespace(Year=2026, Month=8, Day=5)
    model = _FakeControl("DateField", Date=stored, Text="")
    res = _run_on_control(FormEditControl(), model, name="ctrl", new_name="renamed", text=text)
    assert res["status"] == "error"
    assert "as a date" in res["message"]
    assert model.Date is stored
    assert model.Text == ""
    assert model.Name == "ctrl"


def test_form_list_controls_reports_stored_date_not_view_text():
    model = _FakeControl("DateField", Date=SimpleNamespace(Year=2026, Month=8, Day=5), Text="view text")
    control = _run_on_control(FormListControls(), model)["controls"][0]
    assert control["date"] == "2026-08-05"
    assert "text" not in control

    # Unset, and the all-zero Date LibreOffice stores for invalid input.
    for empty in (None, SimpleNamespace(Year=0, Month=0, Day=0)):
        model.Date = empty
        control = _run_on_control(FormListControls(), model)["controls"][0]
        assert "date" not in control
        assert "text" not in control


@pytest.mark.parametrize(("text", "stored"), [("Acme", "Acme"), (42, "42")])
def test_form_edit_control_text_field_sets_text(text, stored):
    """The text parameter also accepts integers for list boxes; a text field still stores a string."""
    model = _FakeControl("TextField", Text="old")
    res = _run_on_control(FormEditControl(), model, name="ctrl", text=text)
    assert res["status"] == "ok", res
    assert model.Text == stored
    assert res["text"] == stored


def test_form_create_missing_control_key_names_key_and_allowed_values():
    from plugin.writer.specialized.forms import CONTROL_TYPE_MAP

    ctx = _mock_form_ctx()
    res = FormCreate().execute(ctx, fields=[{"name": "agree", "label": "Agree"}])
    assert res["status"] == "error"
    assert "Unknown control type ''" not in res["message"]
    assert "'control'" in res["message"]
    for allowed in CONTROL_TYPE_MAP:
        assert allowed in res["message"]


@pytest.mark.parametrize("control", ["slider", ""])
def test_form_create_bad_control_is_an_invalid_param(control):
    res = FormCreate().execute(_mock_form_ctx(), fields=[{"name": "agree", "control": control}])
    assert res["status"] == "error"
    entry = res["details"]["results"][0]
    assert entry["code"] == "INVALID_PARAM", res
    assert entry["details"]["parameter"] == "control", res
