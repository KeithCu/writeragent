# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Run Python Script native dialog UI."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from plugin.chatbot.dialogs import ModelessWindowClosingListener

from plugin.framework import queue_executor as qe
from plugin.framework.send_cancellation import SendCancellation
from plugin.scripting import python_runner as pr
from plugin.scripting import python_runner_ui as ui
from plugin.scripting.document_scripts import (
    DocumentScriptError,
    DocumentScriptErrorCode,
    get_document_scripts,
    set_document_scripts,
)
from tests.doc.udprops_fakes import DocWithUserDefinedProperties, UserDefinedProperties
from plugin.tests.testing_utils import DisposedException


def test_report_run_outcome_sets_status_via_set_control_text():
    ctx = MagicMock()
    lbl = MagicMock()
    outcome = {"ok": True, "status_ok_text": "Script executed successfully. (took 0.1s)"}

    with patch.object(ui, "set_control_text") as mock_set_text:
        ui._report_run_outcome(ctx, lbl, outcome)

    mock_set_text.assert_called_once_with(lbl, "Script executed successfully. (took 0.1s)")


def test_report_script_dialog_error_shows_the_exception():
    dlg = MagicMock()
    lbl = MagicMock()
    dlg.getControl.return_value = lbl
    with patch.object(ui, "set_control_text") as mock_set_text:
        ui._report_script_dialog_error(dlg, RuntimeError("disk full"), "Save")
    mock_set_text.assert_called_once_with(lbl, "disk full")


def test_report_script_dialog_error_disposed_document():
    dlg = MagicMock()
    lbl = MagicMock()
    dlg.getControl.return_value = lbl

    with patch.object(ui, "set_control_text") as mock_set_text:
        ui._report_script_dialog_error(dlg, DisposedException("disposed"), "Delete")
    mock_set_text.assert_called_once()
    assert "no longer open" in mock_set_text.call_args.args[1]


def test_report_script_dialog_error_bare_runtime_exception_shows_its_text():
    dlg = MagicMock()
    lbl = MagicMock()
    dlg.getControl.return_value = lbl

    class MockRuntimeException(Exception):
        pass

    MockRuntimeException.__name__ = "RuntimeException"

    with patch.object(ui, "set_control_text") as mock_set_text:
        ui._report_script_dialog_error(dlg, MockRuntimeException("live error"), "Save")
    mock_set_text.assert_called_once_with(lbl, "live error")


@pytest.mark.parametrize(
    ("toolkit_teardown", "set_visible_raises", "expected_dispose_calls"),
    [
        (True, False, 0),
        (False, False, 1),
        (False, True, 1),
    ],
    ids=["toolkit_teardown", "close_button", "set_visible_disposed"],
)
def test_native_dialog_close(toolkit_teardown, set_visible_raises, expected_dispose_calls):
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._closed = False
    inst._current_scripts = {}
    dlg = MagicMock()
    dlg.getControl.return_value.getModel.return_value.Text = ""
    if set_visible_raises:
        dlg.setVisible.side_effect = DisposedException("Peer disposed")
    inst._dlg = dlg
    inst.close(toolkit_teardown=toolkit_teardown)
    assert dlg.dispose.call_count == expected_dispose_calls
    assert inst._closed is True
    assert inst._dlg is None
    inst.close(toolkit_teardown=toolkit_teardown)
    assert dlg.dispose.call_count == expected_dispose_calls


def test_start_native_script_run_returns_before_venv_wait():
    """The caller schedules work; the venv IPC wait is not on this thread."""
    ctx = MagicMock()
    doc = MagicMock()
    completed = []
    scheduled = {}

    def _capture(func, *args, **kwargs):
        scheduled["func"] = func
        return MagicMock()

    with (
        patch.object(pr, "run_in_background", side_effect=_capture),
        patch("plugin.scripting.python_runner._run_prepared_rps") as mock_run,
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=completed.append)
    mock_run.assert_not_called()
    assert completed == []
    assert callable(scheduled["func"])


@contextmanager
def _deliver_posted_native_run():
    """Run the main-thread turn that delivers ``on_complete``.

    These tests inline the native-run worker and then read the listener
    immediately, but completion posts queue when AsyncCallback is ready.
    Mark the callback service ready and drain the main-thread queue from poke
    so the harness delivers the same UI turn LibreOffice would run in CI.
    """
    executor = qe.main
    saved_init = executor._initialized
    saved_svc = executor._async_callback_service
    saved_cb = executor._callback_instance
    saved_poke = qe.MainThread.poke
    draining = False

    def _poke(ex: qe.MainThread) -> None:
        nonlocal draining
        # process_queue pokes again while items remain. The flag keeps that
        # re-poke from nesting; the loop drains the rest.
        if draining:
            return
        draining = True
        try:
            while ex.pending_work_count():
                ex.process_queue()
        finally:
            draining = False

    # CI's real service takes this branch. A MagicMock is enough: the poke
    # handler replaces addCallback, and call() still inlines on this thread.
    executor._initialized = True
    executor._async_callback_service = MagicMock()
    executor._callback_instance = MagicMock()
    qe.MainThread.poke = _poke
    try:
        yield
    finally:
        _poke(executor)
        qe.MainThread.poke = saved_poke
        executor._initialized = saved_init
        executor._async_callback_service = saved_svc
        executor._callback_instance = saved_cb


def test_start_native_script_run_worker_splits_main_and_venv():
    """Prep and insert run through the main-thread marshal; venv wait is in between."""
    ctx = MagicMock()
    doc = MagicMock()
    order = []
    seen = []

    def _prepare(passed_ctx, passed_doc, code, *, data_range=None, pin_token=None):
        order.append("prepare")
        assert passed_ctx is ctx
        assert passed_doc is doc
        assert data_range is None
        return pr.PreparedScript(
            ctx=passed_ctx,
            doc=passed_doc,
            code=code,
            t0=0.0,
            bindings=None,
            py_data=None,
            session_id="rps:doc",
            script_session_id=None,
        )

    def _run(prepared, *, cancel=None):
        order.append("venv")
        assert prepared.code == "result = 1" and prepared.bindings is None
        return {"status": "ok", "result": 1, "stdout": ""}

    def _finish(prepared, response):
        order.append("finish")
        assert response["result"] == 1
        return {"ok": True, "status_ok_text": "done"}

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner._prepare_rps_execution", side_effect=_prepare),
        patch("plugin.scripting.python_runner._run_prepared_rps", side_effect=_run),
        patch("plugin.scripting.python_runner._finish_rps_execution", side_effect=_finish),
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    assert order == ["prepare", "venv", "finish"]
    assert seen == [{"ok": True, "status_ok_text": "done"}]


def test_start_native_script_run_forwards_data_range():
    """Monaco's data-binding text is the range passed into prepare."""
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    def _prepare(passed_ctx, passed_doc, code, *, data_range=None, pin_token=None):
        assert passed_ctx is ctx
        assert passed_doc is doc
        assert code == "result = 1"
        assert data_range == "A1:B2"
        return pr.EarlyOutcome(outcome={"ok": True, "status_ok_text": "bound"})

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner._prepare_rps_execution", side_effect=_prepare),
        patch("plugin.scripting.python_runner._run_prepared_rps") as mock_run,
    ):
        pr.start_native_script_run(
            ctx, doc, "result = 1", on_complete=seen.append, data_range="A1:B2"
        )

    mock_run.assert_not_called()
    assert seen == [{"ok": True, "status_ok_text": "bound"}]


def test_start_native_script_run_reports_venv_failure():
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    def _prepare(passed_ctx, passed_doc, code, *, data_range=None, pin_token=None):
        return pr.PreparedScript(
            ctx=passed_ctx,
            doc=passed_doc,
            code=code,
            t0=0.0,
            bindings=None,
            py_data=None,
            session_id="",
            script_session_id=None,
        )

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner._prepare_rps_execution", side_effect=_prepare),
        patch("plugin.scripting.python_runner._run_prepared_rps", side_effect=RuntimeError("venv down")),
        patch("plugin.scripting.python_runner._finish_rps_execution") as mock_finish,
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    mock_finish.assert_not_called()
    assert seen and seen[0]["ok"] is False
    assert "venv down" in seen[0]["message"]


def test_start_native_script_run_scheduling_failure_raises_without_delivering():
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=RuntimeError("thread pool full")),
    ):
        with pytest.raises(RuntimeError, match="thread pool full"):
            pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    assert seen == []


def test_start_native_script_run_releases_pin_when_finish_is_not_run():
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    prepared = pr.PreparedScript(
        ctx=ctx,
        doc=doc,
        code="result = 1",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:leak",
        script_session_id="doc:leak",
    )

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner.pin_script_document", return_value="doc:leak"),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=[
                prepared,
                TimeoutError("Main-thread execution of _finish_rps_execution timed out after 30.0s"),
            ],
        ),
        patch("plugin.scripting.python_runner._run_prepared_rps", return_value={"status": "ok", "result": 1}),
        patch("plugin.scripting.python_runner.release_script_document") as mock_release,
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    mock_release.assert_called_once_with("doc:leak")
    assert seen and seen[0]["ok"] is False
    assert "timed out" in seen[0]["message"]


def test_start_native_script_run_finish_failure_carries_traceback():
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    prepared = pr.PreparedScript(
        ctx=ctx,
        doc=doc,
        code="result = 1",
        t0=0.0,
        bindings=None,
        py_data=None,
        session_id="rps:err",
        script_session_id=None,
    )

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch(
            "plugin.framework.queue_executor.main.call",
            side_effect=[
                prepared,
                RuntimeError("insert blew up"),
            ],
        ),
        patch("plugin.scripting.python_runner._run_prepared_rps", return_value={"status": "ok", "result": 1}),
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    assert seen and seen[0]["ok"] is False
    assert "insert blew up" in seen[0]["message"]
    assert "(took" not in seen[0]["message"]
    assert "traceback" in seen[0]


def test_start_native_script_run_prepare_timeout_releases_pin():
    ctx = MagicMock()
    doc = MagicMock()
    seen = []

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner.pin_script_document", return_value="doc:tok"),
        patch("plugin.framework.queue_executor.main.call", side_effect=TimeoutError("prepare")),
        patch("plugin.scripting.python_runner.release_script_document") as mock_release,
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=seen.append)

    mock_release.assert_called_once_with("doc:tok")
    assert seen and seen[0]["ok"] is False


def test_report_run_outcome_shows_stdout_alongside_result():
    """A returned value is inserted; printed text still belongs in the Output box."""
    ctx = MagicMock()
    lbl = MagicMock()
    outcome = {
        "ok": True,
        "status_ok_text": "Script executed successfully.",
        "result": 1,
        "stdout": "printed line",
    }

    with (
        patch.object(ui, "msgbox") as mock_msgbox,
        patch.object(ui, "set_control_text") as mock_set_text,
    ):
        ui._report_run_outcome(ctx, lbl, outcome)

    mock_msgbox.assert_called_once()
    assert mock_msgbox.call_args.args[0] is ctx
    assert mock_msgbox.call_args.args[2] == "printed line"
    mock_set_text.assert_called_once_with(lbl, "Script executed successfully.")


def test_native_dialog_open_warms_venv_on_shared_pool():
    """Warmup is finite. It must not take a dedicated thread."""
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._ctx = MagicMock()
    inst._doc = MagicMock()
    inst._modeless = False
    inst._closed = False
    inst._dlg = None
    dlg = MagicMock()
    calls: dict = {}

    def _capture(func, *args, **kwargs):
        calls["func"] = func
        calls["args"] = args
        calls["kwargs"] = kwargs
        return MagicMock()

    with (
        patch.object(ui, "load_writeragent_dialog_detail", return_value=(dlg, None)),
        patch.object(ui, "run_in_background", side_effect=_capture),
        patch.object(ui, "build_xdl_script_picker_state", return_value=([], {}, {})),
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(inst, "_refresh_script_dropdown"),
        patch.object(inst, "_wire_listeners"),
    ):
        assert inst._open() is None

    assert calls["func"] is ui.warm_venv_worker
    assert calls["args"] == ()
    assert calls["kwargs"].get("dedicated") is False


def test_report_run_outcome_error_skips_status_label():
    ctx = MagicMock()
    lbl = MagicMock()
    outcome = {"ok": False, "message": "boom"}

    with patch.object(ui, "msgbox") as mock_msgbox:
        with patch.object(ui, "set_control_text") as mock_set_text:
            ui._report_run_outcome(ctx, lbl, outcome)

    mock_msgbox.assert_called_once()
    mock_set_text.assert_not_called()

def test_save_current_script_readonly_document_fails():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    doc.isReadonly = MagicMock(return_value=False)
    assert set_document_scripts(doc, {"MyDocScript": "old"}) is None
    doc.isReadonly.return_value = True

    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = doc
    inst._current_scripts = {"[Doc] MyDocScript": "old"}
    inst._script_origin_map = {}

    with (
        patch.object(ui, "_picker_selected_name", return_value="[Doc] MyDocScript"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("MyDocScript", ui.SCRIPT_ORIGIN_DOCUMENT)),
        patch("plugin.framework.config.get_config", return_value={}),
        patch("plugin.framework.config.save") as mock_save,
        patch.object(inst, "_refresh_script_dropdown") as mock_refresh,
    ):
        res = inst._save_current_script("new code")

    assert res.text == "Document is read-only or properties cannot be written."
    assert res.channel == "modal"
    assert get_document_scripts(doc) == {"MyDocScript": "old"}
    user_writes = [c for c in mock_save.call_args_list if c.args and "saved_python_scripts" in c.args[0]]
    assert user_writes == []
    mock_refresh.assert_not_called()
    assert inst._current_scripts == {"[Doc] MyDocScript": "old"}


def test_save_current_script_document_success():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    doc.isReadonly = MagicMock(return_value=False)

    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = doc
    inst._current_scripts = {"[Doc] foo": "old"}
    inst._script_origin_map = {}

    with (
        patch.object(ui, "_picker_selected_name", return_value="[Doc] foo"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("foo", ui.SCRIPT_ORIGIN_DOCUMENT)),
    ):
        res = inst._save_current_script("new")

    assert res.text == "Script 'foo' saved to this document."
    assert res.channel is None
    assert get_document_scripts(doc)["foo"] == "new"
    assert inst._current_scripts["[Doc] foo"] == "new"


def test_save_current_script_builtin_does_not_enter_catalog():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = MagicMock()
    inst._current_scripts = {}
    inst._script_origin_map = {}

    with (
        patch.object(ui, "_picker_selected_name", return_value="[Vision] extract_text"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("extract_text", "vision")),
        patch.object(ui, "save_script_to_origin") as mock_save,
    ):
        res = inst._save_current_script("new code")

    assert res.channel == "builtin"
    assert res.text is not None
    assert "Save As" in res.text
    assert "Copy to My Scripts" not in res.text
    mock_save.assert_not_called()
    assert inst._current_scripts == {}


def test_save_current_script_only_if_changed_ignores_trailing_newline():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = MagicMock()
    inst._current_scripts = {"[Samples] LowPolySunset": "line1\n"}
    inst._script_origin_map = {"[Samples] LowPolySunset": "samples"}

    with (
        patch.object(ui, "_picker_selected_name", return_value="[Samples] LowPolySunset"),
        patch.object(ui, "save_script_to_origin") as mock_save,
    ):
        res = inst._save_current_script("line1", only_if_changed=True)

    assert res == ui._ScriptSaveResult(None, None)
    mock_save.assert_not_called()


def test_save_current_script_failure_leaves_catalog_unchanged():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = MagicMock()
    inst._current_scripts = {"[Doc] foo": "old"}
    inst._script_origin_map = {}

    err = DocumentScriptError("too big", DocumentScriptErrorCode.TOO_LARGE)
    with (
        patch.object(ui, "_picker_selected_name", return_value="[Doc] foo"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("foo", ui.SCRIPT_ORIGIN_DOCUMENT)),
        patch.object(ui, "save_script_to_origin", return_value=err) as mock_save,
    ):
        res = inst._save_current_script("rejected")

    assert res.channel == "modal"
    assert res.text == "too big"
    mock_save.assert_called_once()
    assert inst._current_scripts == {"[Doc] foo": "old"}


def test_save_current_script_user_success_updates_catalog():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = MagicMock()
    inst._current_scripts = {}
    inst._script_origin_map = {}

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save,
    ):
        res = inst._save_current_script("new code")

    assert res.channel is None
    assert res.text == "Script 'Mine' saved successfully."
    mock_save.assert_called_once()
    assert inst._current_scripts == {"Mine": "new code"}


def test_save_current_script_reports_user_script_error():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._select_ctrl = MagicMock()
    inst._doc = MagicMock()
    inst._current_scripts = {}
    inst._script_origin_map = {}

    err_msg = DocumentScriptError(
        "'[Doc] foo' starts with a reserved prefix.",
        DocumentScriptErrorCode.RESERVED_NAME,
    )
    with (
        patch.object(ui, "_picker_selected_name", return_value="[Doc] foo"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("[Doc] foo", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "save_script_to_origin", return_value=err_msg) as mock_save,
    ):
        res = inst._save_current_script("new code")

    assert res.channel == "modal"
    assert res.text == str(err_msg)
    mock_save.assert_called_once()


def test_store_script_reports_user_script_error():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._ctx = MagicMock()
    inst._doc = None
    lbl_ctrl = MagicMock()
    dlg = MagicMock()
    dlg.getControl.return_value = lbl_ctrl
    inst._dlg = dlg

    err_msg = DocumentScriptError(
        "'[Doc] foo' starts with a reserved prefix.",
        DocumentScriptErrorCode.RESERVED_NAME,
    )
    with (
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(ui, "save_user_script", return_value=err_msg),
        patch.object(ui, "set_control_text") as mock_set_text,
    ):
        ret = inst._store_script(
            "[Doc] foo",
            "x",
            attach_to_document=False,
            doc_success_msg="%s",
            user_success_msg="%s",
        )

    assert ret is False
    mock_set_text.assert_called_once_with(lbl_ctrl, err_msg)


def test_store_script_overwrite_no_saves_nothing():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._ctx = MagicMock()
    inst._doc = None
    inst._dlg = MagicMock()

    with (
        patch.object(ui, "get_user_scripts", return_value={"Mine": "x"}),
        patch.object(ui, "product_display_name", return_value="LibrePy"),
        patch.object(ui, "ask_yes_no", return_value=False) as mock_ask,
        patch.object(ui, "save_user_script") as mock_save,
    ):
        ret = inst._store_script(
            "Mine",
            "y",
            attach_to_document=False,
            doc_success_msg="%s",
            user_success_msg="%s",
        )

    assert ret is False
    mock_save.assert_not_called()
    mock_ask.assert_called_once()
    assert mock_ask.call_args.args[1] == "LibrePy"


def _setup_dialog_and_listeners(doc=None, code="result = 1"):
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._ctx = MagicMock()
    inst._doc = doc
    inst._modeless = False
    inst._name_config_key = "scripting.last_python_script_name"
    inst._current_scripts = {}
    inst._script_origin_map = {}
    inst._closed = False
    inst._active_script_name = ""
    inst._suppress_select = False
    inst._run_cancel = None

    dlg = MagicMock()
    code_ctrl = MagicMock()
    code_ctrl.getModel.return_value.Text = code
    lbl_ctrl = MagicMock()
    btn_run = MagicMock()
    btn_save = MagicMock()
    btn_new = MagicMock()
    btn_save_as = MagicMock()
    btn_delete = MagicMock()
    btn_cancel = MagicMock()
    script_select = MagicMock()

    controls = {
        "CodeEdit": code_ctrl,
        "InstructionLbl": lbl_ctrl,
        "BtnRun": btn_run,
        "BtnSave": btn_save,
        "BtnNew": btn_new,
        "BtnSaveAs": btn_save_as,
        "BtnDelete": btn_delete,
        "BtnCancel": btn_cancel,
        "ScriptSelect": script_select,
    }
    dlg.getControl.side_effect = lambda name: controls.get(name)
    inst._dlg = dlg
    inst._select_ctrl = script_select

    action_listeners: dict[str, Any] = {}
    for name in ("BtnRun", "BtnSave", "BtnNew", "BtnSaveAs", "BtnDelete", "BtnCancel"):
        mock_btn = controls[name]

        def _make_adder(btn_mock=mock_btn, button_name=name):
            def _add(listener):
                action_listeners[button_name] = listener
            btn_mock.addActionListener.side_effect = _add

        _make_adder()

    inst._wire_listeners(dlg, script_select)

    def _trigger_action(btn_name: str):
        for name, listener in action_listeners.items():
            if name == btn_name:
                listener.actionPerformed(MagicMock())
                return
        raise AssertionError(f"No action listener matching {btn_name}")

    return inst, controls, _trigger_action


def test_run_ok_save_shows_running_and_no_save_box():
    inst, controls, trigger = _setup_dialog_and_listeners()
    save_result = ui._ScriptSaveResult("Script 'Mine' saved successfully.", None)
    lbl = controls["InstructionLbl"]

    with (
        patch.object(inst, "_save_current_script", return_value=save_result),
        patch.object(pr, "start_native_script_run") as mock_start_run,
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnRun")

    mock_msgbox.assert_not_called()
    mock_start_run.assert_called_once()
    lbl.setText.assert_called_once_with("Running...")
    assert "Script 'Mine' saved successfully." not in [call.args[0] for call in lbl.setText.call_args_list]


def test_run_builtin_keeps_warning_on_the_label():
    warning_text = ui.read_only_helper_message()
    save_result = ui._ScriptSaveResult(warning_text, "builtin")

    # Case 1: success restores builtin warning
    inst, controls, trigger = _setup_dialog_and_listeners()
    lbl = controls["InstructionLbl"]
    captured_on_complete = {}

    def _capture_run(ctx, doc, code, *, on_complete, **kwargs):
        captured_on_complete["callback"] = on_complete

    def _fake_report_outcome(ctx, lbl_ctrl, outcome):
        lbl_ctrl.setText(outcome.get("status_ok_text"))

    with (
        patch.object(inst, "_save_current_script", return_value=save_result),
        patch.object(pr, "start_native_script_run", side_effect=_capture_run) as mock_start_run,
        patch.object(ui, "msgbox") as mock_msgbox,
        patch.object(ui, "_report_run_outcome", side_effect=_fake_report_outcome),
    ):
        trigger("BtnRun")
        mock_msgbox.assert_not_called()
        assert "Running..." not in [call.args[0] for call in lbl.setText.call_args_list]
        mock_start_run.assert_called_once()
        assert "callback" in captured_on_complete
        captured_on_complete["callback"]({"ok": True, "status_ok_text": "Script executed successfully."})

    assert lbl.setText.call_args.args[0] == warning_text

    # Case 2: failure leaves error on label
    inst2, controls2, trigger2 = _setup_dialog_and_listeners()
    lbl2 = controls2["InstructionLbl"]
    captured_on_complete2 = {}

    def _capture_run2(ctx, doc, code, *, on_complete, **kwargs):
        captured_on_complete2["callback"] = on_complete

    with (
        patch.object(inst2, "_save_current_script", return_value=save_result),
        patch.object(pr, "start_native_script_run", side_effect=_capture_run2),
        patch.object(ui, "msgbox") as mock_msgbox,
        patch.object(ui, "_report_run_outcome"),
    ):
        trigger2("BtnRun")
        captured_on_complete2["callback"]({"ok": False, "message": "boom"})

    assert lbl2.setText.call_args.args[0] == "boom"


def test_save_builtin_sample_clears_unsaved_edits_and_delete_is_blocked(tmp_path):
    inst, controls, trigger = _setup_dialog_and_listeners()
    inst._current_scripts = {
        "[Samples] LowPolySunset": "orig = 1",
        "[Samples] Penguin E-Bike": "ebike = 1",
    }
    inst._script_origin_map = {
        "[Samples] LowPolySunset": "samples",
        "[Samples] Penguin E-Bike": "samples",
    }
    inst._active_script_name = "[Samples] LowPolySunset"
    controls["ScriptSelect"].getSelectedItemPos.return_value = 0
    controls["ScriptSelect"].getItems.return_value = ["[Samples] LowPolySunset", "[Samples] Penguin E-Bike"]
    controls["CodeEdit"].getModel.return_value.Text = "edited = 2"
    controls["CodeEdit"].getText.return_value = "edited = 2"
    sample_file = tmp_path / "low_poly_sunset.py"
    sample_file.write_text("orig = 1", encoding="utf-8")

    with (
        patch("plugin.scripting.sample_scripts._SAMPLES_DIR", str(tmp_path)),
        patch.object(ui, "confirm_unsaved_script_edit") as mock_confirm,
    ):
        trigger("BtnSave")
        assert sample_file.read_text(encoding="utf-8") == "edited = 2"
        assert inst._has_unsaved_edits() is False
        assert inst._confirm_unsaved_before_replace() is True
        mock_confirm.assert_not_called()

        trigger("BtnDelete")
        assert "cannot be deleted" in controls["InstructionLbl"].setText.call_args.args[0].lower()


def test_run_modal_save_boxes_then_runs():
    inst, controls, trigger = _setup_dialog_and_listeners()
    lbl = controls["InstructionLbl"]
    modal_text = "Could not save to this document."
    save_result = ui._ScriptSaveResult(modal_text, "modal")
    order = []

    def _fake_msgbox(ctx, title, text):
        order.append(("msgbox", title, text))

    def _fake_start_run(ctx, doc, code, *, on_complete, **kwargs):
        order.append("start_run")

    with (
        patch.object(inst, "_save_current_script", return_value=save_result),
        patch.object(ui, "msgbox", side_effect=_fake_msgbox),
        patch.object(pr, "start_native_script_run", side_effect=_fake_start_run),
    ):
        trigger("BtnRun")

    assert order == [("msgbox", "Save", modal_text), "start_run"]
    lbl.setText.assert_called_with("Running...")


def test_run_readonly_document_boxes_then_runs():
    props = UserDefinedProperties()
    doc = DocWithUserDefinedProperties(props)
    doc.isReadonly = MagicMock(return_value=False)
    assert set_document_scripts(doc, {"MyDocScript": "old"}) is None
    doc.isReadonly.return_value = True

    inst, controls, trigger = _setup_dialog_and_listeners(doc=doc, code="result = 2")
    inst._current_scripts = {"[Doc] MyDocScript": "old"}

    order = []

    def _fake_msgbox(ctx, title, text):
        order.append(("msgbox", title, text))

    def _fake_start_run(ctx, doc_arg, code_arg, *, on_complete, **kwargs):
        order.append(("start_run", doc_arg, code_arg))

    with (
        patch.object(ui, "_picker_selected_name", return_value="[Doc] MyDocScript"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("MyDocScript", ui.SCRIPT_ORIGIN_DOCUMENT)),
        patch.object(ui, "msgbox", side_effect=_fake_msgbox),
        patch.object(pr, "start_native_script_run", side_effect=_fake_start_run),
        patch("plugin.framework.config.get_config", return_value={}),
        patch("plugin.framework.config.save") as mock_save,
    ):
        trigger("BtnRun")

    assert order == [
        ("msgbox", "Save", "Document is read-only or properties cannot be written."),
        ("start_run", doc, "result = 2"),
    ]
    assert get_document_scripts(doc) == {"MyDocScript": "old"}
    user_writes = [c for c in mock_save.call_args_list if c.args and "saved_python_scripts" in c.args[0]]
    assert user_writes == []


def test_run_completion_after_close_touches_nothing():
    inst, controls, trigger = _setup_dialog_and_listeners()
    captured_on_complete = {}

    def _capture_run(ctx, doc, code, *, on_complete, **kwargs):
        captured_on_complete["callback"] = on_complete

    with (
        patch.object(inst, "_save_current_script", return_value=ui._ScriptSaveResult(None, None)),
        patch.object(pr, "start_native_script_run", side_effect=_capture_run),
    ):
        trigger("BtnRun")

    inst._closed = True
    with (
        patch.object(ui, "msgbox") as mock_msgbox,
        patch.object(ui, "set_control_text") as mock_set_text,
    ):
        captured_on_complete["callback"]({"ok": False, "message": "boom"})

    mock_msgbox.assert_not_called()
    mock_set_text.assert_not_called()


def test_run_unchanged_text_skips_the_save():
    inst, controls, trigger = _setup_dialog_and_listeners(code="result = 1")
    inst._current_scripts = {"Mine": "result = 1"}
    lbl = controls["InstructionLbl"]

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "save_script_to_origin") as mock_save,
        patch.object(pr, "start_native_script_run") as mock_start_run,
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnRun")

    mock_save.assert_not_called()
    mock_msgbox.assert_not_called()
    mock_start_run.assert_called_once()
    lbl.setText.assert_called_with("Running...")


def test_run_changed_text_saves_once():
    inst, controls, trigger = _setup_dialog_and_listeners(code="result = 2")
    inst._current_scripts = {"Mine": "result = 1"}
    lbl = controls["InstructionLbl"]

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save,
        patch.object(pr, "start_native_script_run") as mock_start_run,
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnRun")

    mock_save.assert_called_once()
    # Pin edited text from the dialog rather than the stale cached script.
    assert mock_save.call_args.args[3] == "result = 2"
    mock_msgbox.assert_not_called()
    mock_start_run.assert_called_once()
    lbl.setText.assert_called_with("Running...")


def test_save_button_always_saves_unchanged_text():
    inst, controls, trigger = _setup_dialog_and_listeners(code="result = 1")
    inst._current_scripts = {"Mine": "result = 1"}

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save,
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnSave")

    mock_save.assert_called_once()
    mock_msgbox.assert_not_called()


def test_delete_user_script_failure_does_not_claim_success():
    inst, controls, trigger = _setup_dialog_and_listeners()
    inst._current_scripts = {"Mine": "result = 1"}
    inst._active_script_name = "Mine"
    lbl = controls["InstructionLbl"]
    del_err = DocumentScriptError(
        "Script 'Mine' does not exist in My Scripts.",
        DocumentScriptErrorCode.NOT_FOUND,
    )

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "ask_yes_no", return_value=True),
        patch.object(ui, "delete_script_from_origin", return_value=del_err) as mock_del,
        patch.object(inst, "_refresh_script_dropdown") as mock_refresh,
    ):
        trigger("BtnDelete")

    mock_del.assert_called_once()
    mock_refresh.assert_not_called()
    assert lbl.setText.call_args.args[0] == del_err
    assert "Script 'Mine' deleted." not in [call.args[0] for call in lbl.setText.call_args_list]


def test_delete_user_script_success_refreshes():
    inst, controls, trigger = _setup_dialog_and_listeners()
    inst._current_scripts = {"Mine": "result = 1"}
    inst._active_script_name = "Mine"
    lbl = controls["InstructionLbl"]

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "ask_yes_no", return_value=True),
        patch.object(ui, "delete_script_from_origin", return_value=None) as mock_del,
        patch.object(inst, "_refresh_script_dropdown") as mock_refresh,
    ):
        trigger("BtnDelete")

    mock_del.assert_called_once()
    mock_refresh.assert_called_once()
    assert lbl.setText.call_args.args[0] == "Script 'Mine' deleted."


@pytest.mark.parametrize("yes", [True, False])
def test_delete_asks_yes_no_with_product_title(yes: bool):
    inst, _controls, trigger = _setup_dialog_and_listeners()
    inst._current_scripts = {"Mine": "result = 1"}
    inst._active_script_name = "Mine"

    with (
        patch.object(ui, "_picker_selected_name", return_value="Mine"),
        patch.object(ui, "resolve_script_picker_entry", return_value=("Mine", ui.SCRIPT_ORIGIN_USER)),
        patch.object(ui, "product_display_name", return_value="LibrePy"),
        patch.object(ui, "ask_yes_no", return_value=yes) as mock_ask,
        patch.object(ui, "delete_script_from_origin", return_value=None) as mock_del,
        patch.object(inst, "_refresh_script_dropdown") as mock_refresh,
    ):
        trigger("BtnDelete")

    mock_ask.assert_called_once_with(inst._ctx, "LibrePy", "Delete the script Mine?")
    if yes:
        mock_del.assert_called_once_with(None, "Mine", ui.SCRIPT_ORIGIN_USER)
        mock_refresh.assert_called_once()
    else:
        mock_del.assert_not_called()
        mock_refresh.assert_not_called()


def test_native_dialog_open_survives_warm_schedule_failure():
    inst = ui.NativePythonScriptDialog.__new__(ui.NativePythonScriptDialog)
    inst._ctx = MagicMock()
    inst._doc = MagicMock()
    inst._modeless = False
    inst._closed = False
    inst._dlg = None
    dlg = MagicMock()

    with (
        patch.object(ui, "load_writeragent_dialog_detail", return_value=(dlg, None)),
        patch.object(ui, "run_in_background", side_effect=RuntimeError("pool shut down")),
        patch.object(ui, "build_xdl_script_picker_state", return_value=([], {}, {})),
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(inst, "_refresh_script_dropdown"),
        patch.object(inst, "_wire_listeners"),
    ):
        assert inst._open() is None

    dlg.execute.assert_called_once()


def test_start_native_script_run_uses_dedicated_worker():
    # Native script runs must use dedicated=True so long jobs do not occupy the shared pool.
    captured = {}

    def _capture_run(func, *args, **kwargs):
        captured["dedicated"] = kwargs.get("dedicated")
        return MagicMock()

    ctx = MagicMock()
    with patch.object(pr, "run_in_background", side_effect=_capture_run):
        pr.start_native_script_run(ctx, None, "print(1)", on_complete=lambda _o: None)

    assert captured.get("dedicated") is True


def test_isolated_rps_pins_document():
    from tests.scripting.python_runner_test_support import execute_and_insert_result

    with (
        patch("plugin.scripting.session_manager.pin_script_document", return_value="doc:token123") as m_pin,
        patch("plugin.scripting.session_manager.release_script_document") as m_rel,
        patch("plugin.scripting.session_manager.rps_session_id", return_value="sess_xyz"),
        patch("plugin.scripting.python_runner.run_code_in_user_venv", return_value={"status": "ok", "result": 42}) as m_run,
        patch("plugin.scripting.python_runner.is_calc", return_value=False),
        patch("plugin.scripting.python_runner.is_writer", return_value=True),
        patch("plugin.scripting.python_runner.format_result_for_writer", return_value=""),
        patch("plugin.scripting.python_runner.is_draw", return_value=False),
    ):
        ctx = MagicMock()
        doc = MagicMock()

        outcome = execute_and_insert_result(ctx, doc, "print(1)")
        m_pin.assert_called_once_with(doc)
        m_run.assert_called_once()
        assert m_run.call_args.kwargs.get("script_session_id") == "doc:token123"
        m_rel.assert_called_once_with("doc:token123")
        assert outcome.get("ok") is True


def test_prepare_rps_session_failure_releases_pin():
    from tests.scripting.python_runner_test_support import execute_and_insert_result

    ctx = MagicMock()
    doc = MagicMock()

    with (
        patch("plugin.scripting.session_manager.pin_script_document", return_value="doc:tok"),
        patch("plugin.scripting.session_manager.release_script_document") as mock_release,
        patch("plugin.scripting.python_runner.rps_session_id", side_effect=RuntimeError("session lookup failed")),
    ):
        outcome = execute_and_insert_result(ctx, doc, "x = 1")

    assert outcome.get("ok") is False
    mock_release.assert_called_once_with("doc:tok")


def test_execute_and_insert_result_releases_pin_when_venv_raises():
    from tests.scripting.python_runner_test_support import execute_and_insert_result
    from plugin.scripting.python_runner import PreparedScript

    ctx = MagicMock()
    doc = MagicMock()

    with (
        patch("plugin.scripting.session_manager.pin_script_document", return_value="doc:tok"),
        patch("plugin.scripting.session_manager.release_script_document") as mock_release,
        patch(
            "plugin.scripting.python_runner._prepare_rps_execution",
            return_value=PreparedScript(
                ctx=ctx,
                doc=MagicMock(),
                code="bad()",
                t0=0.0,
                bindings=None,
                py_data=None,
                session_id="rps:t",
                script_session_id=None,
            ),
        ),
        patch("plugin.scripting.python_runner._run_prepared_rps", side_effect=RuntimeError("boom")),
    ):
        outcome = execute_and_insert_result(ctx, doc, "x = 1")

    assert outcome.get("ok") is False
    assert "boom" in outcome.get("message", "")
    mock_release.assert_called_once_with("doc:tok")


def _setup_dirty_dialog(scripts: dict[str, str], active_name: str, edited_code: str):
    inst, controls, trigger = _setup_dialog_and_listeners(code=edited_code)
    inst._current_scripts = dict(scripts)
    inst._script_origin_map = {name: ui.SCRIPT_ORIGIN_USER for name in scripts}
    inst._active_script_name = active_name
    select_ctrl = controls["ScriptSelect"]
    names = list(scripts.keys())
    select_ctrl.getItems.return_value = tuple(names)
    select_ctrl.getSelectedItemPos.return_value = names.index(active_name)
    item_listener = select_ctrl.addItemListener.call_args.args[0]
    return inst, controls, trigger, item_listener


@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_native_dialog_switch_prompts_when_dirty(choice: str):
    inst, controls, _trigger, item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n", "Beta": "b = 2\n"},
        active_name="Alpha",
        edited_code="a = 99",
    )
    select_ctrl = controls["ScriptSelect"]
    code_ctrl = controls["CodeEdit"]
    # Simulate UNO updating selection before itemStateChanged fires.
    select_ctrl.getSelectedItemPos.return_value = 1

    with (
        patch.object(ui, "confirm_unsaved_script_edit", return_value=choice) as mock_ask,
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save_origin,
        patch.object(ui, "save") as mock_cfg_save,
    ):
        item_listener.itemStateChanged(MagicMock())

    mock_ask.assert_called_once()
    if choice == "cancel":
        mock_save_origin.assert_not_called()
        mock_cfg_save.assert_not_called()
        code_ctrl.setText.assert_not_called()
        select_ctrl.selectItemPos.assert_called_once_with(0, True)
        select_ctrl.setText.assert_called_once_with("Alpha")
        assert inst._active_script_name == "Alpha"
    elif choice == "discard":
        mock_save_origin.assert_not_called()
        mock_cfg_save.assert_called_once_with({inst._name_config_key: "Beta"})
        code_ctrl.setText.assert_called_once_with("b = 2\n")
        assert inst._active_script_name == "Beta"
    else:
        mock_save_origin.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER, "a = 99")
        mock_cfg_save.assert_called_once_with({inst._name_config_key: "Beta"})
        code_ctrl.setText.assert_called_once_with("b = 2\n")
        assert inst._active_script_name == "Beta"


@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_native_dialog_new_prompts_when_dirty(choice: str):
    inst, _controls, trigger, _item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n"},
        active_name="Alpha",
        edited_code="a = 99",
    )

    with (
        patch.object(ui, "confirm_unsaved_script_edit", return_value=choice) as mock_ask,
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save_origin,
        patch.object(ui, "show_new_script_dialog", return_value=None) as mock_new_dlg,
    ):
        trigger("BtnNew")

    mock_ask.assert_called_once()
    if choice == "cancel":
        mock_save_origin.assert_not_called()
        mock_new_dlg.assert_not_called()
    elif choice == "discard":
        mock_save_origin.assert_not_called()
        mock_new_dlg.assert_called_once()
    else:
        mock_save_origin.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER, "a = 99")
        mock_new_dlg.assert_called_once()


def test_native_dialog_clean_switch_and_new_do_not_prompt():
    inst, controls, trigger, item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n", "Beta": "b = 2\n"},
        active_name="Alpha",
        edited_code="a = 1",
    )
    select_ctrl = controls["ScriptSelect"]
    code_ctrl = controls["CodeEdit"]
    select_ctrl.getSelectedItemPos.return_value = 1

    with (
        patch.object(ui, "confirm_unsaved_script_edit") as mock_ask,
        patch.object(ui, "save") as mock_cfg_save,
        patch.object(ui, "show_new_script_dialog", return_value=None) as mock_new_dlg,
    ):
        item_listener.itemStateChanged(MagicMock())
        assert inst._active_script_name == "Beta"
        code_ctrl.setText.assert_called_once_with("b = 2\n")
        mock_cfg_save.assert_called_once_with({inst._name_config_key: "Beta"})

        code_ctrl.getModel.return_value.Text = "b = 2"
        trigger("BtnNew")
        mock_new_dlg.assert_called_once()

    mock_ask.assert_not_called()


@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_native_dialog_delete_prompts_when_dirty(choice: str):
    inst, _controls, trigger, _item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n"},
        active_name="Alpha",
        edited_code="a = 99",
    )

    with (
        patch.object(ui, "confirm_unsaved_script_edit", return_value=choice) as mock_ask,
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save_origin,
        patch.object(ui, "ask_yes_no", return_value=True) as mock_approve,
        patch.object(ui, "delete_script_from_origin", return_value=None) as mock_delete,
        patch.object(inst, "_refresh_script_dropdown") as mock_refresh,
    ):
        trigger("BtnDelete")

    mock_ask.assert_called_once()
    if choice == "cancel":
        mock_save_origin.assert_not_called()
        mock_approve.assert_not_called()
        mock_delete.assert_not_called()
        mock_refresh.assert_not_called()
    elif choice == "discard":
        mock_save_origin.assert_not_called()
        mock_approve.assert_called_once()
        mock_delete.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER)
        mock_refresh.assert_called_once()
    else:
        mock_save_origin.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER, "a = 99")
        mock_approve.assert_called_once()
        mock_delete.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER)
        mock_refresh.assert_called_once()


@pytest.mark.parametrize("modeless", [False, True])
@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_native_dialog_cancel_prompts_when_dirty(choice: str, modeless: bool):
    inst, _controls, trigger, _item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n"},
        active_name="Alpha",
        edited_code="a = 99",
    )
    inst._modeless = modeless
    dlg = inst._dlg
    assert dlg is not None

    with (
        patch.object(ui, "confirm_unsaved_script_edit", return_value=choice) as mock_ask,
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save_origin,
        patch.object(inst, "close") as mock_close,
    ):
        trigger("BtnCancel")

    mock_ask.assert_called_once()
    if choice == "cancel":
        mock_save_origin.assert_not_called()
        mock_close.assert_not_called()
        dlg.endDialog.assert_not_called()
    else:
        if choice == "save":
            mock_save_origin.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER, "a = 99")
        else:
            mock_save_origin.assert_not_called()
        if modeless:
            mock_close.assert_called_once_with()
        else:
            dlg.endDialog.assert_called_once_with(0)


def test_native_dialog_clean_delete_and_cancel_do_not_prompt():
    inst, _controls, trigger, _item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n"},
        active_name="Alpha",
        edited_code="a = 1",
    )
    dlg = inst._dlg
    assert dlg is not None

    with (
        patch.object(ui, "confirm_unsaved_script_edit") as mock_ask,
        patch.object(ui, "ask_yes_no", return_value=False),
    ):
        trigger("BtnDelete")
        trigger("BtnCancel")

    mock_ask.assert_not_called()
    dlg.endDialog.assert_called_once_with(0)


@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_native_dialog_window_closing_prompts_when_dirty(choice: str):
    inst, _controls, _trigger, _item_listener = _setup_dirty_dialog(
        {"Alpha": "a = 1\n"},
        active_name="Alpha",
        edited_code="a = 99",
    )
    inst._modeless = True
    dlg = inst._dlg
    assert dlg is not None
    listener = ModelessWindowClosingListener(inst)

    with (
        patch.object(ui, "confirm_unsaved_script_edit", return_value=choice) as mock_ask,
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save_origin,
    ):
        listener.on_window_closing(MagicMock())

    mock_ask.assert_called_once()
    if choice == "cancel":
        mock_save_origin.assert_not_called()
        assert call(False) not in dlg.setVisible.call_args_list
        dlg.dispose.assert_not_called()
        assert inst._closed is False
        assert inst._dlg is dlg
    else:
        if choice == "save":
            mock_save_origin.assert_called_once_with(None, "Alpha", ui.SCRIPT_ORIGIN_USER, "a = 99")
        else:
            mock_save_origin.assert_not_called()
        dlg.setVisible.assert_any_call(False)
        dlg.dispose.assert_not_called()
        assert inst._closed is True
        assert inst._dlg is None


@pytest.mark.parametrize(
    ("service_name", "saved_name", "expected"),
    [
        ("com.sun.star.text.TextDocument", "", "[Samples] Penguin E-Bike"),
        ("com.sun.star.sheet.SpreadsheetDocument", "", "[Samples] LowPolySunset"),
        ("com.sun.star.drawing.DrawingDocument", "Missing", "[Samples] LowPolySunset"),
        ("com.sun.star.text.TextDocument", "Alpha", "Alpha"),
    ],
)
def test_refresh_script_dropdown_uses_doc_type_default_or_saved(service_name: str, saved_name: str, expected: str):
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == service_name
    inst, _controls, _trigger = _setup_dialog_and_listeners(doc=doc)

    names = ["Alpha", "[Samples] LowPolySunset", "[Samples] Penguin E-Bike"]
    merged = {n: f"# {n}" for n in names}
    origin_map = {"Alpha": "user", "[Samples] LowPolySunset": "samples", "[Samples] Penguin E-Bike": "samples"}

    with (
        patch.object(ui, "get_user_scripts", return_value={"Alpha": "# Alpha"}),
        patch.object(ui, "build_xdl_script_picker_state", return_value=(names, merged, origin_map)),
        patch.object(ui, "get_config", return_value=saved_name),
        patch.object(ui, "save"),
    ):
        inst._refresh_script_dropdown()

    assert inst._active_script_name == expected


def test_run_button_becomes_stop_and_stop_cancels_the_run():
    inst, controls, trigger = _setup_dialog_and_listeners()
    lbl = controls["InstructionLbl"]
    btn_run = controls["BtnRun"]
    captured: dict[str, Any] = {}

    def _capture_run(ctx, doc, code, *, on_complete, cancel=None, **kwargs):
        captured["on_complete"] = on_complete
        captured["cancel"] = cancel

    with (
        patch.object(inst, "_save_current_script", return_value=ui._ScriptSaveResult(None, None)),
        patch.object(pr, "start_native_script_run", side_effect=_capture_run) as mock_start,
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnRun")
        btn_run.setText.assert_called_with("Stop")
        cancel = captured["cancel"]
        assert cancel is not None
        assert cancel.is_cancelled() is False

        trigger("BtnRun")
        assert cancel.is_cancelled() is True
        lbl.setText.assert_called_with("Stopping...")
        mock_start.assert_called_once()

        captured["on_complete"]({"ok": False, "stopped": True, "message": "Script stopped."})

    mock_msgbox.assert_not_called()
    assert lbl.setText.call_args.args[0] == "Script stopped."
    assert btn_run.setText.call_args.args[0] == "Run"
    assert inst._run_cancel is None


def test_run_start_failure_restores_run_button():
    inst, controls, trigger = _setup_dialog_and_listeners()
    btn_run = controls["BtnRun"]

    with (
        patch.object(inst, "_save_current_script", return_value=ui._ScriptSaveResult(None, None)),
        patch.object(pr, "start_native_script_run", side_effect=RuntimeError("pool dead")),
        patch.object(ui, "msgbox") as mock_msgbox,
    ):
        trigger("BtnRun")

    mock_msgbox.assert_called_once()
    assert btn_run.setText.call_args.args[0] == "Run"
    assert inst._run_cancel is None


def test_start_native_script_run_passes_cancel_to_venv_wait():
    ctx = MagicMock()
    doc = MagicMock()
    scope = SendCancellation()
    seen_cancel: list[Any] = []
    completed: list[dict[str, Any]] = []

    def _prepare(passed_ctx, passed_doc, code, *, data_range=None, pin_token=None):
        return pr.PreparedScript(
            ctx=passed_ctx,
            doc=passed_doc,
            code=code,
            t0=0.0,
            bindings=None,
            py_data=None,
            session_id="rps:doc",
            script_session_id=None,
        )

    def _run(prepared, *, cancel=None):
        seen_cancel.append(cancel)
        return {"status": "error", "code": "CANCELLED", "message": "Python worker stopped by user"}

    def _inline(func, *args, **kwargs):
        func()
        return MagicMock()

    with (
        _deliver_posted_native_run(),
        patch.object(pr, "run_in_background", side_effect=_inline),
        patch("plugin.scripting.python_runner._prepare_rps_execution", side_effect=_prepare),
        patch("plugin.scripting.python_runner._run_prepared_rps", side_effect=_run),
    ):
        pr.start_native_script_run(ctx, doc, "result = 1", on_complete=completed.append, cancel=scope)

    assert seen_cancel == [scope]
    assert len(completed) == 1
    assert completed[0]["ok"] is False
    assert completed[0]["stopped"] is True


def test_report_run_outcome_stopped_has_no_msgbox():
    ctx = MagicMock()
    lbl = MagicMock()
    outcome = {"ok": False, "stopped": True, "message": "Script stopped. (took 1.00s)"}

    with (
        patch.object(ui, "msgbox") as mock_msgbox,
        patch.object(ui, "set_control_text") as mock_set_text,
    ):
        ui._report_run_outcome(ctx, lbl, outcome)

    mock_msgbox.assert_not_called()
    mock_set_text.assert_not_called()


def test_close_and_cancel_and_modal_execute_exit_cancel_active_run():
    # 1. close() cancels active run.
    inst_close, _controls, trigger_close = _setup_dialog_and_listeners()
    with (
        patch.object(inst_close, "_save_current_script", return_value=ui._ScriptSaveResult(None, None)),
        patch.object(pr, "start_native_script_run"),
    ):
        trigger_close("BtnRun")
    cancel_close = inst_close._run_cancel
    assert cancel_close is not None and not cancel_close.is_cancelled()
    inst_close.close()
    assert cancel_close.is_cancelled() is True

    # 2. _on_cancel() in modeless mode routes through close() and cancels active run.
    inst_btn, _controls, trigger_btn = _setup_dialog_and_listeners()
    inst_btn._modeless = True
    with (
        patch.object(inst_btn, "_save_current_script", return_value=ui._ScriptSaveResult(None, None)),
        patch.object(pr, "start_native_script_run"),
        patch.object(inst_btn, "_confirm_unsaved_before_replace", return_value=True),
    ):
        trigger_btn("BtnRun")
        cancel_btn = inst_btn._run_cancel
        assert cancel_btn is not None and not cancel_btn.is_cancelled()
        trigger_btn("BtnCancel")
    assert cancel_btn.is_cancelled() is True

    # 3. Modal dlg.execute() return (e.g. Esc / title-bar X) cancels active run.
    ctx = MagicMock()
    dlg = MagicMock()
    dlg.getControl.return_value = MagicMock()
    inst_modal = ui.NativePythonScriptDialog(ctx, initial_doc=None, modeless=False)

    def _simulate_execute_with_active_run():
        inst_modal._run_cancel = SendCancellation()
        return 0

    dlg.execute.side_effect = _simulate_execute_with_active_run
    with (
        patch.object(ui, "load_writeragent_dialog_detail", return_value=(dlg, None)),
        patch.object(ui, "run_in_background"),
        patch.object(inst_modal, "_refresh_script_dropdown"),
        patch.object(inst_modal, "_wire_listeners"),
    ):
        assert inst_modal._open() is None
    assert inst_modal._run_cancel is not None
    assert inst_modal._run_cancel.is_cancelled() is True


def test_on_run_sets_cancel_before_modal_save_warning_preventing_reentry():
    inst, controls, trigger = _setup_dialog_and_listeners()
    lbl = controls["InstructionLbl"]

    def _msgbox_with_reentrant_run(*_args, **_kwargs):
        # A second Run click or close while the save-warning msgbox is open must cancel, not re-enter.
        assert inst._run_cancel is not None
        trigger("BtnRun")
        assert inst._run_cancel.is_cancelled() is True

    with (
        patch.object(inst, "_save_current_script", return_value=ui._ScriptSaveResult("Read-only doc", "modal")),
        patch.object(ui, "msgbox", side_effect=_msgbox_with_reentrant_run),
        patch.object(pr, "start_native_script_run") as mock_start,
    ):
        trigger("BtnRun")

    mock_start.assert_not_called()
    assert lbl.setText.call_args.args[0] == "Read-only doc"
    assert inst._run_cancel is None
