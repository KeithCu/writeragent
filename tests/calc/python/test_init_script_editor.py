# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the Calc initialization script editor launcher."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.python.init_script_editor import open_init_script_editor, show_native_init_script_editor
from plugin.scripting.editor_ipc import target_from_load, target_identity_key
from plugin.tests.testing_utils import DisposedException


@pytest.fixture(autouse=True)
def _clear_failed_web_editor_start():
    from plugin.scripting import editor_host as eh

    eh.clear_web_editor_start_failed()
    yield
    eh.clear_web_editor_start_failed()


def test_open_init_script_editor_no_calc_doc():
    ctx = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=None),
        patch("plugin.calc.python.init_script_editor.msgbox") as mock_box,
    ):
        open_init_script_editor(ctx)
        mock_box.assert_called_once()


def test_open_init_script_editor_force_internal():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=(None, False)),
        patch("plugin.calc.python.init_script_editor.get_config", side_effect=lambda k: k == "scripting.force_internal_script_editor"),
        patch("plugin.calc.python.init_script_editor.msgbox") as mock_box,
    ):
        open_init_script_editor(ctx)
        mock_box.assert_called_once()


def test_open_init_script_editor_no_venv():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=(None, False)),
        patch("plugin.calc.python.init_script_editor.get_config", return_value=False),
        patch("plugin.calc.python.init_script_editor.resolve_editor_python", return_value=(None, "No python")),
        patch("plugin.calc.python.init_script_editor.msgbox") as mock_box,
    ):
        open_init_script_editor(ctx)
        mock_box.assert_called_once()
        assert mock_box.call_args[0][2] == "No python"


def test_open_init_script_editor_webview_failure():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", False)),
        patch("plugin.calc.python.init_script_editor.get_config", return_value=False),
        patch("plugin.calc.python.init_script_editor.cached_webview_probe", return_value=(False, "No webview module")),
        patch("plugin.calc.python.init_script_editor.msgbox_with_report") as mock_report,
    ):
        open_init_script_editor(ctx)
        mock_report.assert_called_once()


def test_open_init_script_editor_probe_pending():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", False)),
        patch("plugin.calc.python.init_script_editor.get_config", return_value=False),
        patch("plugin.calc.python.init_script_editor.cached_webview_probe", return_value=None),
        patch("plugin.scripting.editor_host.probe_webview_import", side_effect=AssertionError("probe_webview_import must not run")),
        patch("plugin.calc.python.init_script_editor.msgbox") as mock_box,
        patch("plugin.calc.python.init_script_editor.launch_monaco_editor") as mock_launch,
    ):
        open_init_script_editor(ctx)
        mock_box.assert_called_once()
        mock_launch.assert_not_called()


def test_open_init_script_editor_success_and_on_save():
    ctx = MagicMock()
    doc = MagicMock()
    saved_cb = None

    def capture_launch(uno_ctx, *, exe, load_message, on_save):
        nonlocal saved_cb
        saved_cb = on_save
        return True

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", True)),
        patch("plugin.calc.python.init_script_editor.get_calc_init_script", return_value="# init script"),
        patch("plugin.calc.python.init_script_editor.document_scripts_identity", return_value="doc_1"),
        patch("plugin.calc.python.init_script_editor.launch_monaco_editor", side_effect=capture_launch),
        patch("plugin.calc.python.init_script_editor.set_calc_init_script") as mock_set,
    ):
        open_init_script_editor(ctx)
        assert saved_cb is not None

        # Test on_save error branch
        mock_set.return_value = "write error"
        res_err = saved_cb("bad code", True, None, "save")
        assert res_err == {"type": "error", "message": "write error"}

        # Test on_save success branch with changed code
        mock_set.reset_mock()
        mock_set.return_value = None
        res_ok = saved_cb("good code", True, None, "save")
        assert res_ok.get("type") == "saved"
        assert res_ok.get("ok") is True
        mock_set.assert_called_once_with(doc, "good code")

        # Save "good code" again (unchanged write)
        mock_set.reset_mock()
        res_unchanged = saved_cb("good code", True, None, "save")
        assert res_unchanged.get("type") == "saved"
        assert res_unchanged.get("ok") is True
        mock_set.assert_not_called()

        # Save "# init script" (back to original)
        res_back = saved_cb("# init script", True, None, "save")
        assert res_back.get("type") == "saved"
        assert res_back.get("ok") is True
        mock_set.assert_called_once_with(doc, "# init script")


def test_open_init_script_editor_disposed_save_returns_error_frame():
    ctx = MagicMock()
    doc = MagicMock()
    saved_cb = None

    def capture_launch(uno_ctx, *, exe, load_message, on_save):
        nonlocal saved_cb
        saved_cb = on_save
        return True

    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", True)),
        patch("plugin.calc.python.init_script_editor.get_calc_init_script", return_value="# init script"),
        patch("plugin.calc.python.init_script_editor.document_scripts_identity", return_value="doc_1"),
        patch("plugin.calc.python.init_script_editor.launch_monaco_editor", side_effect=capture_launch),
        patch("plugin.calc.python.init_script_editor.set_calc_init_script", side_effect=DisposedException("gone")),
    ):
        open_init_script_editor(ctx)
        assert saved_cb is not None

        res = saved_cb("changed code", True, None, "save")
        assert res.get("type") == "error"
        assert res.get("message")


def test_open_init_script_editor_disposed_at_open_shows_message():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", True)),
        patch("plugin.calc.python.init_script_editor.get_calc_init_script", side_effect=DisposedException("gone")),
        patch("plugin.calc.python.init_script_editor.msgbox") as mock_box,
        patch("plugin.calc.python.init_script_editor.launch_monaco_editor") as mock_launch,
    ):
        open_init_script_editor(ctx)
        mock_box.assert_called_once()
        mock_launch.assert_not_called()


def test_init_script_in_two_untitled_documents_gets_different_target_keys():
    keys = []
    for uid in ("1", "2", "1"):
        doc = MagicMock(RuntimeUID=uid)
        doc.getURL.return_value = ""
        with (
            patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
            patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", True)),
            patch("plugin.calc.python.init_script_editor.get_calc_init_script", return_value=""),
            patch("plugin.calc.python.init_script_editor.launch_monaco_editor") as launch,
        ):
            open_init_script_editor(MagicMock())
        keys.append(target_identity_key("init_script", target_from_load(launch.call_args.kwargs["load_message"])))
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]


def test_failed_launch_opens_native_init_script_editor():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
        patch("plugin.calc.python.init_script_editor.monaco_editor_available", return_value=("/bin/python", True)),
        patch("plugin.calc.python.init_script_editor.get_calc_init_script", return_value="# init"),
        patch("plugin.calc.python.init_script_editor.document_scripts_identity", return_value="doc_1"),
        patch("plugin.calc.python.init_script_editor.launch_monaco_editor", return_value=False),
        patch("plugin.calc.python.init_script_editor.show_native_init_script_editor") as native,
    ):
        open_init_script_editor(ctx)
    native.assert_called_once_with(ctx, doc=doc, initial="# init")


def test_second_init_edit_after_failed_start_opens_native_editor():
    from plugin.scripting import editor_host as eh

    eh.clear_web_editor_start_failed()
    eh.terminate_persistent_editor()
    ctx = MagicMock()
    doc = MagicMock()
    spawn = MagicMock(side_effect=OSError("no toolkit"))
    try:
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=True),
            patch("plugin.calc.python.init_script_editor.get_calc_document_from_ctx", return_value=doc),
            patch.object(eh, "resolve_probeable_editor_python", return_value="/bin/python"),
            patch.object(eh, "cached_webview_probe", return_value=(True, "ok")),
            patch.object(eh, "spawn_editor_process", spawn),
            patch.object(eh, "msgbox_with_report"),
            patch("plugin.calc.python.init_script_editor.get_calc_init_script", return_value="# init"),
            patch("plugin.calc.python.init_script_editor.document_scripts_identity", return_value="doc_1"),
            patch("plugin.calc.python.init_script_editor.show_native_init_script_editor") as native,
        ):
            open_init_script_editor(ctx)
            open_init_script_editor(ctx)
        assert spawn.call_count == 1
        assert native.call_count == 2
        native.assert_called_with(ctx, doc=doc, initial="# init")
    finally:
        eh.terminate_persistent_editor()
        eh.clear_web_editor_start_failed()


def test_native_init_script_editor_save_writes_changed_code():
    ctx = MagicMock()
    doc = MagicMock()
    dlg = MagicMock()
    code_edit = MagicMock()
    code_edit.getText.return_value = "changed init"
    listeners: dict[str, object] = {}

    def _control(name: str):
        if name == "CodeEdit":
            return code_edit
        ctrl = MagicMock()
        ctrl.addActionListener.side_effect = lambda listener, n=name: listeners.__setitem__(n, listener)
        return ctrl

    dlg.getControl.side_effect = _control

    def _execute():
        listeners["BtnSave"].actionPerformed(MagicMock())

    dlg.execute.side_effect = _execute
    with (
        patch("plugin.calc.python.init_script_editor.load_writeragent_dialog", return_value=dlg),
        patch("plugin.calc.python.init_script_editor.set_calc_init_script", return_value=None) as mock_set,
    ):
        show_native_init_script_editor(ctx, doc=doc, initial="# init")
    mock_set.assert_called_once_with(doc, "changed init")
    dlg.dispose.assert_called_once()
