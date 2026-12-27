# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Run Python Script Monaco integration."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from plugin.framework import config as cfg
from plugin.framework.doc_type import DocumentType
from plugin.scripting import document_scripts as ds
from plugin.scripting import editor_host as eh
from plugin.scripting import python_runner as pr
from plugin.scripting import python_runner_ui as ui
from plugin.scripting.document_scripts import stale_document_message
from plugin.scripting.editor_host import DeferredEditorResult
from plugin.scripting.editor_ipc import target_from_load, target_identity_key
from tests.scripting.test_document_scripts import DocWithUserDefinedProperties, UserDefinedProperties
import pytest


@pytest.fixture(autouse=True)
def _isolate_monaco_run_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test its own _monaco_run_in_flight set so MagicMock documents, which have no RuntimeUID, cannot collide across tests."""
    monkeypatch.setattr(pr, "_monaco_run_in_flight", set())


def _patch_modal_native():
    return patch.object(ui, "native_run_script_modeless_enabled", return_value=False)


def _patch_modeless_native():
    return patch.object(ui, "native_run_script_modeless_enabled", return_value=True)


def test_run_python_dialog_uses_monaco_when_available():
    ctx = MagicMock()
    doc = MagicMock()

    with patch.object(pr, "get_ctx", return_value=ctx):
        with patch.object(pr, "get_desktop") as mock_desktop:
            mock_desktop.return_value.getCurrentComponent.return_value = doc
            with patch.object(pr, "is_writer", return_value=True):
                with patch.object(pr, "is_calc", return_value=False):
                    with patch.object(pr, "is_draw", return_value=False):
                        with patch.object(pr, "get_config", return_value="print('hi')"):
                            with patch.object(pr, "monaco_editor_available", return_value=("/venv/bin/python", True)):
                                with patch.object(pr, "_run_python_monaco", return_value=True) as mock_monaco:
                                    with patch.object(pr, "show_python_input_dialog") as mock_native:
                                        pr.run_python_dialog()

    mock_monaco.assert_called_once()
    assert "import writeragent as wa" in mock_monaco.call_args.kwargs["initial_code"]
    mock_native.assert_not_called()


def test_run_python_dialog_falls_back_to_native_dialog():
    ctx = MagicMock()
    doc = MagicMock()

    with patch.object(pr, "get_ctx", return_value=ctx):
        with patch.object(pr, "get_desktop") as mock_desktop:
            mock_desktop.return_value.getCurrentComponent.return_value = doc
            with patch.object(pr, "is_writer", return_value=True):
                with patch.object(pr, "is_calc", return_value=False):
                    with patch.object(pr, "is_draw", return_value=False):
                        with patch.object(pr, "get_config", return_value="x = 1"):
                            with patch.object(pr, "monaco_editor_available", return_value=(None, False)):
                                with patch.object(pr, "_run_python_monaco") as mock_monaco:
                                    with patch.object(pr, "show_python_input_dialog") as mock_native:
                                        with patch("plugin.scripting.document_scripts.save_user_script") as mock_save:
                                            with patch.object(pr, "start_native_script_run") as mock_execute:
                                                pr.run_python_dialog()

    mock_monaco.assert_not_called()
    mock_native.assert_called_once()
    mock_save.assert_not_called()
    mock_execute.assert_not_called()


@pytest.mark.parametrize(
    ("monaco", "native_result", "expect_report", "expect_native"),
    [
        pytest.param(True, (True, None), False, False, id="monaco_succeeds"),
        pytest.param(False, (False, None), False, True, id="monaco_false_and_native_fails_no_duplicate_msgbox"),
        pytest.param(None, (False, "Traceback (most recent call last):\n  XDL load failed"), True, True, id="native_only_fails_reports_detail"),
        pytest.param(None, (True, None), False, True, id="native_only_opens_no_msgbox"),
        pytest.param(ImportError("No module named 'plugin.framework.prompts'"), (False, None), True, True, id="monaco_raises_and_native_fails_reports_exc"),
        pytest.param(ImportError("broken monaco path"), (True, None), True, True, id="monaco_raises_then_native_opens_reports_first"),
    ],
)
def test_run_python_dialog_open_and_error_routing(
    monaco,
    native_result,
    expect_report,
    expect_native,
):
    ctx = MagicMock()
    doc = MagicMock()
    call_order: list[str] = []

    def _report(*_args, **_kwargs):
        call_order.append("report")

    def _native(*_args, **_kwargs):
        call_order.append("native")
        return native_result

    monaco_avail = (None, False) if monaco is None else ("/venv/bin/python", True)
    monaco_kwargs = {"side_effect": monaco} if isinstance(monaco, Exception) else {"return_value": bool(monaco)}

    with (
        patch.object(pr, "get_ctx", return_value=ctx),
        patch.object(pr, "get_desktop") as mock_desktop,
        patch("plugin.scripting.python_runner.resolve_run_script_selection", return_value=("script", "x=1")),
        patch("plugin.scripting.document_scripts.build_xdl_script_picker_state", return_value=([], {}, {})),
        patch("plugin.scripting.python_runner.build_xdl_script_picker_state", return_value=([], {}, {})),
        patch.object(pr, "monaco_editor_available", return_value=monaco_avail),
        patch.object(pr, "_run_python_monaco", **monaco_kwargs) as mock_monaco,
        patch.object(pr, "show_python_input_dialog", side_effect=_native) as mock_native,
        patch.object(pr, "_report_run_python_open_failed", side_effect=_report) as mock_report,
    ):
        mock_desktop.return_value.getCurrentComponent.return_value = doc
        pr.run_python_dialog()

    assert mock_monaco.called is (monaco is not None)
    assert mock_native.called is expect_native
    assert mock_report.called is expect_report
    if expect_report:
        mock_report.assert_called_once()
        if isinstance(monaco, Exception):
            assert mock_report.call_args.kwargs.get("exc") is monaco
            if native_result[0]:
                assert call_order == ["report", "native"]
        else:
            assert mock_report.call_args.kwargs.get("detail") == native_result[1]


def test_run_python_dialog_cancel_keeps_dirty_cell_and_skips_native():
    """A dirty cell plus Cancel must not open the native script dialog."""
    from plugin.scripting import editor_host as launch_mod

    ctx = MagicMock()
    doc = MagicMock()
    pe = launch_mod._PERSISTENT_EDITOR
    pe.sessions.clear()
    pe.focused_id = None
    pe._proc = None
    pe.run_script_doc = None
    proc = MagicMock()
    proc.poll.return_value = None
    pe._proc = proc
    state = launch_mod.EditorSessionState(
        "sid-cell",
        "calc_cell",
        {"cell_address": "C3"},
        on_save=MagicMock(),
    )
    state.dirty = True
    pe.register_session(state)
    try:
        with patch.object(pr, "get_ctx", return_value=ctx):
            with patch.object(pr, "get_desktop") as mock_desktop:
                mock_desktop.return_value.getCurrentComponent.return_value = doc
                with patch.object(pr, "is_calc", return_value=False):
                    with patch.object(pr, "monaco_editor_available", return_value=("/venv/bin/python", True)):
                        with (
                            patch(
                                "plugin.scripting.python_runner.resolve_run_script_selection",
                                return_value=("Demo", "print(1)"),
                            ),
                            patch(
                                "plugin.scripting.document_scripts.build_xdl_script_picker_state",
                                return_value=([], {}, {}),
                            ),
                            patch(
                                "plugin.scripting.python_runner.build_xdl_script_picker_state",
                                return_value=([], {}, {}),
                            ),
                        ):
                            with patch.object(launch_mod, "confirm_unsaved_monaco_edit", return_value="cancel") as confirm:
                                with patch.object(pr, "show_python_input_dialog") as mock_native:
                                    pr.run_python_dialog()
        confirm.assert_called_once()
        assert "C3" in confirm.call_args.args[1]
        mock_native.assert_not_called()
        assert pe.focused() is state
        assert state.dirty is True
    finally:
        pe.sessions.clear()
        pe.focused_id = None
        pe._proc = None
        pe.run_script_doc = None
        if "send" in pe.__dict__:
            del pe.send


def test_run_python_dialog_reports_setup_error_when_monaco_not_expected():
    ctx = MagicMock()
    err = RuntimeError("no desktop")

    with patch.object(pr, "get_ctx", return_value=ctx):
        with patch.object(pr, "monaco_editor_available", return_value=(None, False)):
            with patch.object(pr, "get_desktop", side_effect=err):
                with patch.object(pr, "show_python_input_dialog") as mock_native:
                    with patch.object(pr, "_report_run_python_open_failed") as mock_report:
                        pr.run_python_dialog()

    mock_report.assert_called_once()
    assert mock_report.call_args.kwargs.get("exc") is err
    mock_native.assert_not_called()


def test_show_python_input_dialog_returns_false_when_xdl_missing():
    ctx = MagicMock()

    with patch.object(ui, "native_run_script_modeless_enabled", return_value=False):
        with patch.object(ui, "load_writeragent_dialog_detail", return_value=(None, "PythonScriptDialog could not be loaded from the extension.")):
            assert ui.show_python_input_dialog(ctx) == (
                False,
                "PythonScriptDialog could not be loaded from the extension.",
            )


def test_run_python_monaco_writer_skips_calc_selection():
    ctx = MagicMock()
    doc = MagicMock()

    with patch.object(pr, "is_calc", return_value=False):
        with patch.object(pr, "calc_selection_to_a1") as mock_sel:
            with patch.object(pr, "launch_monaco_editor", return_value=True):
                ok = pr._run_python_monaco(
                    ctx,
                    doc,
                    initial_code="# wa_vision extract_text",
                    selected_script_name="[Vision] extract_text",
                    exe="/venv/bin/python",
                )

    assert ok is True
    mock_sel.assert_not_called()


def _complete_monaco_run(result, outcome):
    """Start a deferred Monaco Run and return the frame delivered to the host."""
    from plugin.scripting.editor_host import DeferredEditorResult

    assert isinstance(result, DeferredEditorResult)
    delivered: list[dict] = []

    def _side(*_args, **kwargs):
        kwargs["on_complete"](outcome)

    with patch("plugin.scripting.python_runner.start_native_script_run", side_effect=_side) as mock_run:
        result.start(delivered.append)
    assert delivered
    return delivered[0], mock_run


def test_run_python_monaco_on_save_persists_and_executes():
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["exe"] = exe
        captured["load_message"] = load_message
        captured["on_save"] = on_save
        return True

    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch):
        with patch("plugin.scripting.document_scripts.save_user_script", return_value=None) as mock_save:
            with patch.object(pr, "start_native_script_run") as mock_execute:
                with patch.object(pr, "get_config", return_value="Prime Numbers"):
                    with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"Prime Numbers": "print(1)"}):
                        ok = pr._run_python_monaco(
                            ctx,
                            doc,
                            initial_code="result = 1",
                            selected_script_name="Prime Numbers",
                            exe="/venv/bin/python",
                        )

                        assert ok is True
                        load = captured["load_message"]
                        assert load["mode"] == "run_script"
                        assert load["selected_script_name"] == "Prime Numbers"
                        assert load["run_label"] is not None
                        assert load["save_label"] is not None
                        assert load["close_label"] is not None
                        assert load["show_plain_text"] is False
                        assert load["show_data_binding"] is False
                        from plugin.scripting.editor_ui_strings import enrich_monaco_load_message

                        enriched = enrich_monaco_load_message(load)
                        assert enriched["save_as_plain"] is False
                        assert enriched["ui"]["script_label"]

                        response = captured["on_save"]("result = 2", False, "A1:B2", "run")
                        assert response.stored_name == "Prime Numbers"
                        mock_save.assert_called_with("Prime Numbers", "result = 2")
                        mock_execute.assert_not_called()
                        busy = captured["on_save"]("result = 9", False, None, "run")
                        assert busy["type"] == "error"
                        assert "already running" in busy["message"]
                        # The refused Run must not write the library or start another venv.
                        mock_save.assert_called_once_with("Prime Numbers", "result = 2")

                        save_response = captured["on_save"]("result = 3", False, None, "save")
                        assert save_response == {"type": "saved", "ok": True, "status_ok_text": "Script saved."}
                        mock_save.assert_called_with("Prime Numbers", "result = 3")

                        payload, mock_run = _complete_monaco_run(
                            response, {"ok": True, "status_ok_text": "done"}
                        )
                        assert payload == {"type": "saved", "ok": True, "status_ok_text": "done", "markers": []}
                        assert mock_run.call_args.args[2] == "result = 2"
                        assert mock_run.call_args.kwargs["data_range"] == "A1:B2"
                        mock_execute.assert_not_called()


def test_run_python_monaco_reopen_refuses_second_run():
    from plugin.scripting.editor_host import DeferredEditorResult

    ctx = MagicMock()
    doc = MagicMock()
    captured1: dict = {}
    captured2: dict = {}

    def fake_launch1(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured1["on_save"] = on_save
        captured1["load_message"] = load_message
        return True

    def fake_launch2(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured2["on_save"] = on_save
        return True

    with patch("plugin.framework.uno_context.get_runtime_uid", return_value="doc-1"), patch.object(
        pr, "get_runtime_uid", return_value="doc-1"
    ):
        with patch("plugin.scripting.document_scripts.save_user_script", return_value=None):
            with patch.object(pr, "start_native_script_run") as mock_execute:
                with patch.object(pr, "get_config", return_value="Prime Numbers"):
                    with patch(
                        "plugin.scripting.document_scripts.get_user_scripts",
                        return_value={"Prime Numbers": "print(1)"},
                    ):
                        with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch1):
                            ok1 = pr._run_python_monaco(
                                ctx,
                                doc,
                                initial_code="result = 1",
                                selected_script_name="Prime Numbers",
                                exe="/venv/bin/python",
                            )
                        assert ok1 is True
                        on_save1 = captured1["on_save"]

                        with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch2):
                            ok2 = pr._run_python_monaco(
                                ctx,
                                doc,
                                initial_code="result = 1",
                                selected_script_name="Prime Numbers",
                                exe="/venv/bin/python",
                            )
                        assert ok2 is True
                        on_save2 = captured2["on_save"]

                        # First closure, action "run", returns a DeferredEditorResult and must not call execute_and_insert_result
                        res1 = on_save1("result = 2", False, None, "run")
                        assert isinstance(res1, DeferredEditorResult)
                        mock_execute.assert_not_called()
                        # The run flag and the editor session's target hold the same document key.
                        assert pr._monaco_run_in_flight == {captured1["load_message"]["doc_uid"]}

                        # Second closure, action "run", returns error frame and must not call start_native_script_run again
                        with patch.object(pr, "start_native_script_run") as mock_run:
                            busy = on_save2("result = 3", False, None, "run")
                            assert busy["type"] == "error"
                            assert "already running" in busy["message"]
                            mock_run.assert_not_called()

                        # Second closure, action "save", still returns the saved frame
                        save_response = on_save2("result = 4", False, None, "save")
                        assert save_response == {"type": "saved", "ok": True, "status_ok_text": "Script saved."}

                        # Complete the first deferred result via _complete_monaco_run helper
                        payload, _ = _complete_monaco_run(res1, {"ok": True, "status_ok_text": "done"})
                        assert payload == {"type": "saved", "ok": True, "status_ok_text": "done", "markers": []}

                        # Then the second closure's "run" returns a DeferredEditorResult again
                        res2 = on_save2("result = 5", False, None, "run")
                        assert isinstance(res2, DeferredEditorResult)


def test_same_script_in_two_untitled_documents_gets_different_target_keys(monkeypatch):
    monkeypatch.setattr(pr, "is_calc", lambda _doc: False)
    keys = []
    for uid in ("1", "2", "1"):
        doc = MagicMock(RuntimeUID=uid, **{"getURL.return_value": ""})
        with patch.object(pr, "launch_monaco_editor", return_value=True) as launch:
            pr._run_python_monaco(
                MagicMock(), doc, initial_code="result = 1", selected_script_name="Prime Numbers", exe="/venv/bin/python"
            )
        keys.append(target_identity_key("run_script", target_from_load(launch.call_args.kwargs["load_message"])))
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]


def test_run_python_monaco_other_document_can_run():
    from plugin.scripting.editor_host import DeferredEditorResult

    ctx = MagicMock()
    doc_a = MagicMock()
    doc_b = MagicMock()
    captured_a: dict = {}
    captured_b: dict = {}

    def _get_uid(d):
        if d is doc_a:
            return "doc-a"
        if d is doc_b:
            return "doc-b"
        return ""

    def fake_launch_a(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured_a["on_save"] = on_save
        return True

    def fake_launch_b(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured_b["on_save"] = on_save
        return True

    with patch("plugin.framework.uno_context.get_runtime_uid", side_effect=_get_uid), patch.object(
        pr, "get_runtime_uid", side_effect=_get_uid
    ):
        with patch("plugin.scripting.document_scripts.save_user_script", return_value=None):
            with patch.object(pr, "get_config", return_value="Prime Numbers"):
                with patch(
                    "plugin.scripting.document_scripts.get_user_scripts",
                    return_value={"Prime Numbers": "print(1)"},
                ):
                    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch_a):
                        pr._run_python_monaco(
                            ctx,
                            doc_a,
                            initial_code="result = 1",
                            selected_script_name="Prime Numbers",
                            exe="/venv/bin/python",
                        )
                    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch_b):
                        pr._run_python_monaco(
                            ctx,
                            doc_b,
                            initial_code="result = 1",
                            selected_script_name="Prime Numbers",
                            exe="/venv/bin/python",
                        )

                    # Start a Run on doc A (do not complete it)
                    res_a = captured_a["on_save"]("result = 2", False, None, "run")
                    assert isinstance(res_a, DeferredEditorResult)

                    # Doc B's on_save(..., "run") returns a DeferredEditorResult, not the already-running error
                    res_b = captured_b["on_save"]("result = 3", False, None, "run")
                    assert isinstance(res_b, DeferredEditorResult)


@pytest.mark.parametrize("empty_name", ["", "   "])
def test_run_python_monaco_empty_name_save_errors_run_still_starts(empty_name):
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["exe"] = exe
        captured["load_message"] = load_message
        captured["on_save"] = on_save
        return True

    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch):
        with patch("plugin.scripting.python_runner.save_selected_script") as mock_save_selected:
            with patch.object(pr, "get_config", return_value=empty_name):
                ok = pr._run_python_monaco(
                    ctx,
                    doc,
                    initial_code="result = 1",
                    selected_script_name="",
                    exe="/venv/bin/python",
                )
                assert ok is True

                save_res = captured["on_save"]("result = 2", False, None, "save")
                assert save_res == {
                    "type": "error",
                    "message": "No script is selected. Use New or Save As to keep this code.",
                }
                mock_save_selected.assert_not_called()

                run_res = captured["on_save"]("result = 3", False, None, "run")
                payload, mock_run = _complete_monaco_run(
                    run_res, {"ok": True, "status_ok_text": "done"}
                )
                assert payload == {"type": "saved", "ok": True, "persisted": False, "status_ok_text": "done", "markers": []}
                assert mock_run.call_args.args[2] == "result = 3"
                mock_save_selected.assert_not_called()


@pytest.mark.parametrize(
    "return_value, selected_script_name, value, value_2",
    [
        # Document/domain picker names must not be written into My Scripts.
        pytest.param("Regional", "Regional", "new", "new", id="test_run_python_monaco_on_save_does_not_upsert_unknown_user_name"),
        # Document scripts prefixed with [Doc] in config must be stripped and saved to document.
        pytest.param("[Doc] Regional", "[Doc] Regional", "new_code", "new_code", id="test_run_python_monaco_on_save_persists_doc_script_with_prefix"),
    ],
)
def test_run_python_monaco_on_save_does_not_upsert_unknown_user_name(return_value, selected_script_name, value, value_2):
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch):
        with patch("plugin.scripting.document_scripts.save_user_script") as mock_save:
            with patch("plugin.scripting.document_scripts.save_document_script") as mock_doc_save:
                with patch.object(pr, "start_native_script_run", return_value={"ok": True}):
                    with patch.object(pr, "get_config", return_value=return_value):
                        with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}):
                            with patch("plugin.scripting.document_scripts._load_document_script_map", return_value=({"Regional": "old"}, None)):
                                pr._run_python_monaco(
                                    ctx,
                                    doc,
                                    initial_code="old",
                                    selected_script_name=selected_script_name,
                                    exe="/venv/bin/python",
                                )
                                captured["on_save"](value, False, None, "save")

    mock_save.assert_not_called()
    mock_doc_save.assert_called_once_with(doc, "Regional", value_2)

def test_run_python_monaco_on_save_errors_when_script_was_deleted():
    """A library name in neither store must not report Save as success."""
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch):
        with patch("plugin.scripting.document_scripts.save_user_script") as mock_save:
            with patch("plugin.scripting.document_scripts.save_document_script") as mock_doc_save:
                with patch.object(pr, "get_config", return_value="Gone"):
                    with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}):
                        with patch("plugin.scripting.document_scripts._load_document_script_map", return_value=({}, None)):
                            pr._run_python_monaco(
                                ctx,
                                doc,
                                initial_code="old",
                                selected_script_name="Gone",
                                exe="/venv/bin/python",
                            )
                            response = captured["on_save"]("new", False, None, "save")

    mock_save.assert_not_called()
    mock_doc_save.assert_not_called()
    assert response["type"] == "error"
    assert "Gone" in response["message"]
    assert "not saved" in response["message"]


def test_run_python_monaco_on_save_builtin_still_runs():
    """Built-in templates are not library scripts; Run still executes the buffer."""
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with patch.object(pr, "launch_monaco_editor", side_effect=fake_launch):
        with patch("plugin.scripting.document_scripts.save_user_script") as mock_save:
            with patch.object(pr, "start_native_script_run") as mock_execute:
                with patch.object(pr, "get_config", return_value="[Vision] extract_text"):
                    with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}):
                        with patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}):
                            pr._run_python_monaco(
                                ctx,
                                doc,
                                initial_code="# wa_vision extract_text",
                                selected_script_name="[Vision] extract_text",
                                exe="/venv/bin/python",
                            )
                            response = captured["on_save"]("print(1)", False, None, "run")

    mock_save.assert_not_called()
    mock_execute.assert_not_called()
    payload, mock_run = _complete_monaco_run(response, {"ok": True, "status_ok_text": "done"})
    assert payload == {"type": "saved", "ok": True, "persisted": False, "status_ok_text": "done", "markers": []}
    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["data_range"] is None


def test_execute_and_insert_result_returns_error_on_failure():
    from tests.scripting.python_runner_test_support import execute_and_insert_result

    ctx = MagicMock()
    with patch(
        "plugin.scripting.python_runner._prepare_rps_execution",
        return_value=pr.PreparedScript(
            ctx=ctx,
            doc=MagicMock(),
            code="bad()",
            t0=0.0,
            bindings=None,
            py_data=None,
            session_id="rps:t",
            script_session_id=None,
        ),
    ):
        with patch.object(pr, "_run_prepared_rps", return_value={"status": "error", "message": "boom"}):
            outcome = execute_and_insert_result(ctx, MagicMock(), "bad()")
    assert outcome["ok"] is False
    assert outcome["message"].startswith("boom")


def _build_native_dialog(*, code_text: str = "", button_name: str | None = None):
    ctx = MagicMock()
    desktop = MagicMock()
    frame = MagicMock()
    parent_window = MagicMock()
    desktop.getCurrentFrame.return_value = frame
    frame.getContainerWindow.return_value = parent_window

    smgr = MagicMock()
    dlg_model = MagicMock()
    dlg = MagicMock()
    toolkit = MagicMock()
    ctx.getServiceManager.return_value = smgr

    def fake_create(service, _ctx):
        if "UnoControlDialogModel" in service:
            return dlg_model
        if "UnoControlDialog" in service:
            return dlg
        if "DialogProvider" in service:
            dp = MagicMock()
            dp.createDialog.return_value = dlg
            return dp
        if "Toolkit" in service:
            return toolkit
        return MagicMock()

    smgr.createInstanceWithContext.side_effect = fake_create

    code_edit_model = MagicMock()
    code_edit_model.Text = code_text
    code_edit = MagicMock()
    code_edit.getModel.return_value = code_edit_model

    instruction_lbl = MagicMock()
    instruction_lbl.getModel.return_value = MagicMock()

    script_select = MagicMock()
    script_select.getSelectedItemPos.return_value = 0
    script_select.getItems.return_value = ["Universal Sample"]

    btn = MagicMock()
    listeners: list = []
    btn.addActionListener.side_effect = lambda listener: listeners.append(listener)

    def fake_get_control(name):
        if button_name and name == button_name:
            return btn
        if name == "ScriptSelect":
            return script_select
        if name == "InstructionLbl":
            return instruction_lbl
        return code_edit

    dlg.getControl.side_effect = fake_get_control
    return ctx, desktop, dlg, code_edit, btn, instruction_lbl, listeners


def test_show_python_input_dialog_run_button_keeps_dialog_open():
    ctx, desktop, dlg, code_edit, btn_run, instruction_lbl, listeners = _build_native_dialog(
        code_text="result = 42", button_name="BtnRun"
    )

    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=desktop),
        _patch_modal_native(),
        patch.object(ui, "save") as mock_set,
        patch.object(ui, "get_user_scripts", return_value={"Universal Sample": "result = 0"}),
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save,
        patch.object(ui, "get_config", return_value=""),
        patch.object(pr, "start_native_script_run") as mock_start,
    ):
        def fake_execute_dialog():
            assert code_edit.setFocus.called
            listeners[0].actionPerformed(MagicMock())

        dlg.execute.side_effect = fake_execute_dialog
        ui.show_python_input_dialog(ctx)

    dlg.endDialog.assert_not_called()
    dlg.setVisible.assert_not_called()
    mock_set.assert_any_call({"last_python_script_name_writer": "Universal Sample"})
    mock_save.assert_called_with(None, "Universal Sample", ui.SCRIPT_ORIGIN_USER, "result = 42")
    # Run hands off to start_native_script_run so the dialog thread never waits on the venv
    # (see test_python_runner_ui::test_start_native_script_run_returns_before_venv_wait).
    mock_start.assert_called_once()
    assert mock_start.call_args.args[2] == "result = 42"
    btn_run.setText.assert_any_call("Stop")
    instruction_lbl.setText.assert_any_call("Running...")


def test_show_python_input_dialog_save_button():
    ctx, desktop, dlg, _code_edit, _btn, _lbl, listeners = _build_native_dialog(
        code_text="print('hello world')", button_name="BtnSave"
    )

    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=desktop),
        _patch_modal_native(),
        patch.object(ui, "save"),
        patch.object(ui, "get_user_scripts", return_value={"Universal Sample": "print('hello')"}),
        patch.object(ui, "save_script_to_origin", return_value=None) as mock_save,
        patch.object(ui, "get_config", return_value=""),
    ):
        dlg.execute.side_effect = lambda: listeners[0].actionPerformed(MagicMock())
        ui.show_python_input_dialog(ctx)

    mock_save.assert_called_with(None, "Universal Sample", ui.SCRIPT_ORIGIN_USER, "print('hello world')")


def test_persistent_editor_dispatches_script_actions():
    from plugin.scripting.editor_host import PersistentEditor
    from plugin.framework.constants import SCRIPT_ORIGIN_DOCUMENT, SCRIPT_ORIGIN_USER

    pe = PersistentEditor()
    pe.ctx = MagicMock()
    pe.send = MagicMock()
    doc = MagicMock()

    user_scripts = {"MyScript": "print(123)"}

    def _get_config(key):
        if key == "saved_python_scripts":
            return dict(user_scripts)
        if key == "last_python_script_name_writer":
            return "MyScript"
        return None

    def _save(patch):
        if "saved_python_scripts" in patch:
            user_scripts.clear()
            user_scripts.update(patch["saved_python_scripts"])

    with patch("plugin.framework.config.get_config", side_effect=_get_config) as mock_get:
        with patch("plugin.framework.config.save", side_effect=_save) as mock_set:
            pe._dispatch_incoming({"type": "request_scripts"})
            mock_get.assert_any_call("saved_python_scripts")
            sent = pe.send.call_args[0][0]
            assert sent["type"] == "scripts_list"
            assert sent["sections"][0]["scripts"] == {"MyScript": "print(123)"}
            assert sent["selected_script_name"] == "MyScript"

            pe._dispatch_incoming({"type": "select_script", "name": "MyScript"})
            mock_set.assert_called_with({"last_python_script_name_writer": "MyScript"})

            pe._dispatch_incoming({"type": "save_script", "name": "NewScript", "code": "x = 1", "origin": SCRIPT_ORIGIN_USER})
            assert user_scripts == {"MyScript": "print(123)", "NewScript": "x = 1"}

            pe._dispatch_incoming({"type": "delete_script", "name": "MyScript", "origin": SCRIPT_ORIGIN_USER})
            assert user_scripts == {"NewScript": "x = 1"}

    with patch("plugin.scripting.document_scripts.save_document_script", return_value=None) as mock_save_doc:
        pe.set_run_script_document(doc)
        pe._dispatch_incoming({"type": "save_script", "name": "DocScript", "code": "y=2", "origin": SCRIPT_ORIGIN_DOCUMENT})
        mock_save_doc.assert_called_once_with(doc, "DocScript", "y=2")

    pe.send.reset_mock()
    with patch("plugin.scripting.document_scripts.save_document_script") as mock_save_doc:
        pe._dispatch_incoming({"type": "attach_script", "name": "Attached", "code": "z=3", "overwrite": True})
        pe.send.assert_not_called()
        mock_save_doc.assert_not_called()


def test_show_python_input_dialog_save_as_button():
    ctx, desktop, dlg, _code_edit, _btn, _lbl, listeners = _build_native_dialog(
        code_text="print('hello world')", button_name="BtnSaveAs"
    )

    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=desktop),
        _patch_modal_native(),
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(ui, "get_config", return_value=""),
        patch.object(ui, "save"),
        patch.object(ui, "save_user_script") as mock_save,
        patch.object(ui, "show_new_script_dialog", return_value=("scriptk", False)) as mock_input,
    ):
        dlg.execute.side_effect = lambda: listeners[0].actionPerformed(MagicMock())
        ui.show_python_input_dialog(ctx)

    mock_input.assert_called_once()
    mock_save.assert_called_with("scriptk", "print('hello world')")


def test_native_dialog_btn_new_action_creates_script():
    ctx, desktop, dlg, _code_edit, _btn, _lbl, listeners = _build_native_dialog(
        code_text="", button_name="BtnNew"
    )

    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=desktop),
        _patch_modal_native(),
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(ui, "get_config", return_value=""),
        patch.object(ui, "save"),
        patch.object(ui, "save_user_script") as mock_save,
        patch.object(ui, "show_new_script_dialog", return_value=("BrandNewScript", False)) as mock_new_dlg,
    ):
        dlg.execute.side_effect = lambda: listeners[0].actionPerformed(MagicMock())
        ui.show_python_input_dialog(ctx)

    mock_new_dlg.assert_called_once()
    mock_save.assert_called_once()
    assert mock_save.call_args.args[0] == "BrandNewScript"
    assert mock_save.call_args.args[1].strip()


def test_show_python_input_dialog_modeless_uses_set_visible():
    ctx, desktop, dlg, code_edit, _btn, _lbl, _listeners = _build_native_dialog()

    order = []
    dlg.setVisible.side_effect = lambda visible: order.append(("visible", visible))
    code_edit.setFocus.side_effect = lambda: order.append("focus")

    with (
        patch("plugin.framework.uno_context.get_desktop", return_value=desktop),
        _patch_modeless_native(),
        patch.object(ui, "get_user_scripts", return_value={}),
        patch.object(ui, "get_config", return_value=""),
        patch.object(ui, "save"),
    ):
        ui.show_python_input_dialog(ctx)

    dlg.execute.assert_not_called()
    dlg.setVisible.assert_called_once_with(True)
    dlg.addTopWindowListener.assert_called_once()
    assert ("visible", True) in order
    assert "focus" in order
    assert order.index(("visible", True)) < order.index("focus")


def test_picker_select_name():
    combo = MagicMock(spec=[])
    combo.setText = MagicMock()
    ui._picker_select_name(combo, "MyScript", ["ScriptA", "MyScript"])
    combo.setText.assert_called_once_with("MyScript")

    listbox = MagicMock()
    ui._picker_select_name(listbox, "B", ["A", "B"])
    listbox.selectItemPos.assert_called_once_with(1, True)
    listbox.setText.assert_called_once_with("B")

    unknown = MagicMock()
    ui._picker_select_name(unknown, "Missing", ["A", "B"])
    unknown.selectItemPos.assert_not_called()
    unknown.setText.assert_called_once_with("Missing")


def test_picker_selected_name():
    combo = MagicMock(spec=[])
    combo.getText = MagicMock(return_value="  Prime Numbers  ")
    assert ui._picker_selected_name(combo) == "Prime Numbers"

    listbox = MagicMock()
    listbox.getItems.return_value = ["A", "B"]
    listbox.getSelectedItemPos.return_value = 1
    assert ui._picker_selected_name(listbox) == "B"


def test_monaco_editor_available_respects_force_internal():
    from plugin.scripting.editor_host import _PROBE_CACHE, monaco_editor_available

    with patch("plugin.scripting.editor_host.get_config", return_value=True) as mock_get:
        exe, ok = monaco_editor_available()
        assert exe is None
        assert ok is False
        mock_get.assert_called_with("scripting.force_internal_script_editor")

    with patch("plugin.scripting.editor_host.get_config", return_value=False):
        with patch("plugin.scripting.editor_host.resolve_editor_python", return_value=("/fake/python", None)):
            _PROBE_CACHE["/fake/python"] = (True, "")
            try:
                exe, ok = monaco_editor_available()
                assert exe == "/fake/python"
                assert ok is True
            finally:
                _PROBE_CACHE.pop("/fake/python", None)

def test_save_script_on_builtin_template():
    ctx = MagicMock()
    doc = MagicMock()

    with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}):
        with patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}):
            with patch("plugin.scripting.document_scripts.is_picker_template_name", return_value=True):
                with patch("plugin.scripting.python_runner.launch_monaco_editor") as mock_launch:
                    with patch("plugin.framework.config.get_config", return_value="[Vision] extract_text"):
                        pr._run_python_monaco(
                            ctx=ctx,
                            doc=doc,
                            initial_code="print(1)",
                            selected_script_name="[Vision] extract_text",
                            exe="/venv/bin/python",
                        )

                        on_save = mock_launch.call_args.kwargs["on_save"]
                        res = on_save(code="print(1)", _save_as_plain=False, action="save")

    assert res["type"] == "error"
    assert res["message"]


def test_save_sample_in_place_monaco(tmp_path):
    ctx = MagicMock()
    doc = MagicMock()
    sample_file = tmp_path / "low_poly_sunset.py"
    sample_file.write_text("orig = 1", encoding="utf-8")

    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}),
        patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}),
        patch("plugin.scripting.sample_scripts._SAMPLES_DIR", str(tmp_path)),
        patch("plugin.scripting.python_runner.launch_monaco_editor") as mock_launch,
        patch.object(pr, "get_config", return_value="[Samples] LowPolySunset"),
    ):
        pr._run_python_monaco(
            ctx=ctx,
            doc=doc,
            initial_code="orig = 1",
            selected_script_name="[Samples] LowPolySunset",
            exe="/venv/bin/python",
        )
        on_save = mock_launch.call_args.kwargs["on_save"]
        res = on_save(code="edited = 2", _save_as_plain=False, action="save")

    assert res["type"] == "saved"
    assert res["ok"] is True
    assert sample_file.read_text(encoding="utf-8") == "edited = 2"


def test_run_python_monaco_unchanged_sample_runs_on_readonly_install():
    from plugin.scripting.sample_scripts import get_sample_script_templates

    ctx = MagicMock()
    doc = MagicMock()
    sunset_code = get_sample_script_templates()["LowPolySunset"]

    with (
        patch("plugin.scripting.document_scripts.get_user_scripts", return_value={}),
        patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}),
        patch("plugin.scripting.python_runner.launch_monaco_editor") as mock_launch,
        patch.object(pr, "get_config", return_value="[Samples] LowPolySunset"),
        patch("plugin.framework.config.atomic_write_text", side_effect=PermissionError("read-only")),
    ):
        pr._run_python_monaco(
            ctx=ctx,
            doc=doc,
            initial_code=sunset_code,
            selected_script_name="[Samples] LowPolySunset",
            exe="/venv/bin/python",
        )
        on_save = mock_launch.call_args.kwargs["on_save"]
        response = on_save(code=sunset_code.rstrip(), _save_as_plain=False, action="run")

    payload, mock_run = _complete_monaco_run(response, {"ok": True, "status_ok_text": "done"})
    assert payload == {"type": "saved", "ok": True, "status_ok_text": "done", "markers": []}
    mock_run.assert_called_once()


def test_run_python_monaco_on_save_reports_save_user_script_failure():
    ctx = MagicMock()
    doc = MagicMock()

    with patch("plugin.scripting.document_scripts.get_user_scripts", return_value={"My Script": "old"}):
        with patch("plugin.scripting.document_scripts.get_document_scripts", return_value={}):
            with patch("plugin.scripting.document_scripts.save_user_script", return_value="Permission denied"):
                with patch("plugin.scripting.python_runner.launch_monaco_editor") as mock_launch:
                    with patch.object(pr, "get_config", return_value="My Script"):
                        pr._run_python_monaco(
                            ctx=ctx,
                            doc=doc,
                            initial_code="print(1)",
                            selected_script_name="My Script",
                            exe="/venv/bin/python",
                        )

                        on_save = mock_launch.call_args.kwargs["on_save"]
                        res = on_save(code="print(2)", _save_as_plain=False, action="save")

    assert res["type"] == "error"
    assert "Permission denied" in res["message"]


def test_monaco_editor_run_payload_reports_printed_lines():
    payload = pr._monaco_editor_run_payload({"ok": True, "status_ok_text": "done", "stdout": "a\nb\n"}, "ok")
    assert payload["type"] == "saved" and payload["ok"] is True
    assert "2 line(s) printed" in payload["status_ok_text"]


def test_monaco_editor_run_payload_markers_on_failure_and_success():
    code = "x = 1\ny = 2\n"
    msg = "Code parsing failed on line 2 due to: SyntaxError: bad"
    tb = "Traceback (most recent call last):\n  ...\n"
    outcome_fail = {
        "ok": False,
        "message": msg,
        "traceback": tb,
    }
    payload_fail = pr._monaco_editor_run_payload(outcome_fail, "ok", code=code)
    assert payload_fail["type"] == "error"
    assert payload_fail["message"] == msg
    assert payload_fail["traceback"] == tb
    assert payload_fail["markers"] == [
        {
            "line": 2,
            "message": msg,
            "severity": "error",
        }
    ]

    outcome_ok = {
        "ok": True,
        "status_ok_text": "Script executed successfully.",
    }
    payload_ok = pr._monaco_editor_run_payload(outcome_ok, "ok", code=code)
    assert payload_ok["type"] == "saved"
    assert payload_ok["ok"] is True
    assert payload_ok["status_ok_text"] == "Script executed successfully."
    assert payload_ok["markers"] == []


def test_run_python_monaco_run_result_has_stop_that_cancels_the_scope():
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with (
        patch.object(pr, "launch_monaco_editor", side_effect=fake_launch),
        patch.object(pr, "get_config", return_value=""),
    ):
        assert pr._run_python_monaco(
            ctx, doc, initial_code="x = 1", selected_script_name="", exe="/venv/bin/python"
        ) is True

        result = captured["on_save"]("x = 1", False, None, "run")
        assert isinstance(result, DeferredEditorResult)
        assert callable(result.stop)

        seen_cancel = []
        captured_on_complete = []

        def _fake_start(_ctx, _doc, _code, *, on_complete, data_range=None, cancel=None):
            del data_range
            seen_cancel.append(cancel)
            captured_on_complete.append(on_complete)

        with patch.object(pr, "start_native_script_run", side_effect=_fake_start):
            delivered = []
            result.start(delivered.append)
            assert len(seen_cancel) == 1 and seen_cancel[0] is not None
            assert seen_cancel[0].is_cancelled() is False
            result.stop()
            assert seen_cancel[0].is_cancelled() is True
            captured_on_complete[0]({"ok": False, "stopped": True, "message": "Script stopped. (took 1.20s)"})

    assert delivered == [{"type": "error", "message": "Script stopped. (took 1.20s)", "markers": []}]


def test_monaco_editor_run_payload_stopped_has_no_markers():
    payload = pr._monaco_editor_run_payload(
        {"ok": False, "stopped": True, "message": "Script stopped. (took 1.20s)"},
        "ok",
        code="x = 1\n",
    )
    assert payload == {"type": "error", "message": "Script stopped. (took 1.20s)", "markers": []}


def test_run_python_monaco_refuses_stale_doc_script_save_after_save_as():
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.return_value = "file:///tmp/original.ods"
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with (
        patch.object(pr, "launch_monaco_editor", side_effect=fake_launch),
        patch.object(pr, "get_config", side_effect=lambda k: "[Doc] Report" if "last_python_script_name" in k else {}),
        patch("plugin.scripting.document_scripts.get_document_property", return_value='{"version": 1, "scripts": {"Report": "old = 1"}}'),
        patch("plugin.scripting.document_scripts.set_document_property") as mock_set_prop,
    ):
        assert pr._run_python_monaco(
            ctx, doc, initial_code="old = 1", selected_script_name="[Doc] Report", exe="/venv/bin/python"
        ) is True

        # Simulate File -> Save As changing the document URL.
        doc.getURL.return_value = "file:///tmp/renamed.ods"
        # Unchanged Run skips writing and still starts execution.
        run_res = captured["on_save"]("old = 1", False, None, "run")
        assert isinstance(run_res, DeferredEditorResult)
        mock_set_prop.assert_not_called()
        _complete_monaco_run(run_res, {"ok": True, "status_ok_text": "done"})

        # Editing the code (save or run) refuses to write to the new URL.
        save_res = captured["on_save"]("new = 2", False, None, "save")
        assert save_res == {"type": "error", "message": stale_document_message()}
        mock_set_prop.assert_not_called()


def test_run_python_monaco_missing_sample_keeps_buffer_dirty(tmp_path):
    ctx = MagicMock()
    doc = MagicMock()
    captured: dict = {}

    def fake_launch(_ctx, *, exe, load_message, on_save, on_closed=None):
        captured["on_save"] = on_save
        return True

    with (
        patch.object(pr, "launch_monaco_editor", side_effect=fake_launch),
        patch.object(pr, "get_config", side_effect=lambda k: "[Samples] Penguin E-Bike" if "last_python_script_name" in k else {}),
        patch("plugin.scripting.sample_scripts._SAMPLES_DIR", tmp_path / "gone"),
    ):
        assert pr._run_python_monaco(
            ctx, doc, initial_code="x = 1", selected_script_name="[Samples] Penguin E-Bike", exe="/venv/bin/python"
        ) is True

        res = captured["on_save"]("edited = 2", False, None, "run")
        assert isinstance(res, DeferredEditorResult)
        assert res.stored_name == ""
        payload, _ = _complete_monaco_run(res, {"ok": True, "status_ok_text": "done"})
        assert payload == {
            "type": "saved",
            "ok": True,
            "persisted": False,
            "status_ok_text": "done",
            "markers": [],
        }


def test_run_python_monaco_stale_doc_run_keeps_config_and_user_scripts() -> None:
    """Running an unchanged [Doc] script after Save As must not rewrite config or My Scripts."""
    doc = DocWithUserDefinedProperties(UserDefinedProperties())
    doc.RuntimeUID = "u-stale"
    doc.getURL = MagicMock(return_value="file:///tmp/contract.odt")
    store: dict[str, object] = {
        "saved_python_scripts": {"mine": "MINE - precious"},
        "last_python_script_name_writer": "[Doc] a",
    }
    captured: dict = {}

    def _get(k: str, *_a: object) -> object:
        return store.get(k, "")

    with (
        patch.object(cfg, "get_config", _get),
        patch.object(cfg, "save", lambda d, *_a, **_k: store.update(d)),
        patch.object(pr, "get_config", _get),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.scripting.sample_scripts.get_document_type", side_effect=lambda d: DocumentType.WRITER if d is not None else None),
        patch.object(pr, "launch_monaco_editor", side_effect=lambda _c, **k: captured.update(k) or True),
    ):
        assert ds.save_document_script(doc, "a", "A CODE") is None
        assert pr._run_python_monaco(
            MagicMock(), doc, initial_code="A CODE", selected_script_name="[Doc] a", exe="/venv/bin/python"
        ) is True

        pe = eh.PersistentEditor()
        pe.executor = MagicMock()
        pe.executor.call.side_effect = lambda fn, *_a, **_k: fn()
        pe.set_run_script_document(doc)
        sent: list[dict[str, object]] = []
        pe.send = lambda msg, session=None: sent.append(dict(msg))  # type: ignore[method-assign]
        pe.register_session(eh.EditorSessionState("s", "run_script", {"resource": "run_script"}, on_save=captured["on_save"]))

        doc.getURL = MagicMock(return_value="file:///tmp/contract-v2.odt")
        with patch.object(
            pr,
            "start_native_script_run",
            side_effect=lambda *_a, **k: k["on_complete"]({"ok": True, "status_ok_text": "done"}),
        ):
            for _idx in (1, 2):
                sent.clear()
                pe._dispatch_incoming({"type": "save", "session_id": "s", "code": "A CODE", "action": "run"})
                assert [m["type"] for m in sent] == ["script_stored", "saved"]
                assert store["last_python_script_name_writer"] == "[Doc] a"
                assert store["saved_python_scripts"] == {"mine": "MINE - precious"}


def test_run_python_monaco_uses_message_script_name_over_config() -> None:
    """A Run carrying script_name stores that script or skips storing when empty."""
    doc = MagicMock()
    doc.RuntimeUID = "u-msg-name"
    store: dict[str, object] = {
        "saved_python_scripts": {"a": "a0", "c": "c0"},
        "last_python_script_name_writer": "c",
    }
    captured: dict = {}

    def _get(k: str, *_a: object) -> object:
        return store.get(k, "")

    with (
        patch.object(cfg, "get_config", _get),
        patch.object(cfg, "save", lambda d, *_a, **_k: store.update(d)),
        patch.object(pr, "get_config", _get),
        patch("plugin.framework.doc_type.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.scripting.sample_scripts.get_document_type", side_effect=lambda d: DocumentType.WRITER if d is not None else None),
        patch.object(pr, "launch_monaco_editor", side_effect=lambda _c, **k: captured.update(k) or True),
        patch.object(
            pr,
            "start_native_script_run",
            side_effect=lambda *_a, **k: k["on_complete"]({"ok": True, "status_ok_text": "done"}),
        ),
    ):
        assert pr._run_python_monaco(
            MagicMock(), doc, initial_code="a0", selected_script_name="a", exe="/venv/bin/python"
        ) is True

        pe = eh.PersistentEditor()
        pe.executor = MagicMock()
        pe.executor.call.side_effect = lambda fn, *_a, **_k: fn()
        sent: list[dict[str, object]] = []
        pe.send = lambda msg, session=None: sent.append(dict(msg))  # type: ignore[method-assign]
        pe.register_session(eh.EditorSessionState("s", "run_script", {"script_name": "a"}, on_save=captured["on_save"]))

        pe._dispatch_incoming({"type": "save", "session_id": "s", "code": "a1", "action": "run", "script_name": "a"})
        assert store["saved_python_scripts"] == {"a": "a1", "c": "c0"}
        assert sent[0]["type"] == "script_stored"
        assert sent[0]["name"] == "a"
        assert sent[1]["type"] == "saved"
        assert sent[1].get("persisted") is not False

        sent.clear()
        pe._dispatch_incoming({"type": "save", "session_id": "s", "code": "scratch", "action": "run", "script_name": ""})
        assert store["saved_python_scripts"] == {"a": "a1", "c": "c0"}
        assert [m["type"] for m in sent] == ["saved"]
        assert sent[0]["persisted"] is False
