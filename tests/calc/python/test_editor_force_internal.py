# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Calc cell editor when Monaco is unavailable."""

from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import plugin.calc.python.editor as pe
from plugin.tests.testing_utils import DisposedException


def _open_editor(*, monaco, native=(True, None), code=("print(1)", None, None)):
    doc = MagicMock()
    cell = MagicMock()
    with ExitStack() as stack:
        stack.enter_context(patch.object(pe, "_get_active_calc_cell", return_value=(doc, cell)))
        stack.enter_context(patch.object(pe, "_load_cell_editor_code", return_value=code))
        stack.enter_context(patch.object(pe, "monaco_editor_available", return_value=monaco))
        launch = stack.enter_context(patch.object(pe, "launch_monaco_editor", return_value=True))
        msgbox = stack.enter_context(patch.object(pe, "msgbox"))
        stack.enter_context(patch("plugin.calc.python.editor.install_calc_cell_context_menu"))
        native_mock = stack.enter_context(
            patch(
                "plugin.calc.python.cell_editor_ui.show_native_python_cell_editor",
                return_value=native,
            )
        )
        pe.open_python_cell_editor(MagicMock())
    return SimpleNamespace(native=native_mock, launch=launch, msgbox=msgbox)


@pytest.mark.parametrize(
    "monaco",
    [(None, False), ("/venv/bin/python", False)],
    ids=["no_exe", "no_webview"],
)
def test_open_python_cell_editor_falls_back_to_native(monaco):
    res = _open_editor(monaco=monaco)
    res.native.assert_called_once()
    res.launch.assert_not_called()
    assert res.native.call_args.kwargs["initial_code"] == "print(1)"
    res.msgbox.assert_not_called()


def test_open_python_cell_editor_native_failure_msgbox():
    res = _open_editor(monaco=(None, False), native=(False, "XDL missing"), code=("x", None, None))
    res.msgbox.assert_called_once()
    assert "XDL missing" in res.msgbox.call_args.args[2]


def test_open_python_cell_editor_launches_when_monaco_available():
    res = _open_editor(monaco=("/venv/bin/python", True))
    res.launch.assert_called_once()
    kwargs = res.launch.call_args.kwargs
    assert kwargs["exe"] == "/venv/bin/python"
    assert kwargs["on_save"] is not None
    load_msg = kwargs["load_message"]
    assert load_msg["type"] == "load"
    assert load_msg["code"] == "print(1)"
    assert load_msg.get("mode") == "calc_cell"
    assert load_msg.get("show_plain_text") is True
    assert load_msg.get("show_data_binding") is True
    assert load_msg.get("save_as_plain") is True


def test_failed_launch_opens_native_cell_editor():
    doc = MagicMock()
    cell = MagicMock()
    with ExitStack() as stack:
        stack.enter_context(patch.object(pe, "_get_active_calc_cell", return_value=(doc, cell)))
        stack.enter_context(patch.object(pe, "_load_cell_editor_code", return_value=("print(1)", None, None)))
        stack.enter_context(patch.object(pe, "monaco_editor_available", return_value=("/venv/bin/python", True)))
        launch = stack.enter_context(patch.object(pe, "launch_monaco_editor", return_value=False))
        native = stack.enter_context(
            patch("plugin.calc.python.cell_editor_ui.show_native_python_cell_editor", return_value=(True, None))
        )
        stack.enter_context(patch("plugin.calc.python.editor.install_calc_cell_context_menu"))
        pe.open_python_cell_editor(MagicMock())
    launch.assert_called_once()
    native.assert_called_once()


def test_failed_launch_rereads_cell_before_native_editor():
    doc = MagicMock()
    cell = MagicMock()
    loads = [("old_code()", None, None, None), ("typed_during_wait()", None, None, None)]
    with ExitStack() as stack:
        stack.enter_context(patch.object(pe, "_get_active_calc_cell", return_value=(doc, cell)))
        stack.enter_context(patch.object(pe, "load_python_cell_editor", side_effect=loads))
        stack.enter_context(patch.object(pe, "monaco_editor_available", return_value=("/venv/bin/python", True)))
        stack.enter_context(patch.object(pe, "launch_monaco_editor", return_value=False))
        native = stack.enter_context(
            patch("plugin.calc.python.cell_editor_ui.show_native_python_cell_editor", return_value=(True, None))
        )
        stack.enter_context(patch("plugin.calc.python.editor.install_calc_cell_context_menu"))
        pe.open_python_cell_editor(MagicMock())
    native.assert_called_once()
    assert native.call_args.kwargs["initial_code"] == "typed_during_wait()"


def test_failed_launch_closed_workbook_shows_one_box():
    doc = MagicMock()
    cell = MagicMock()
    doc.getURL.side_effect = DisposedException("gone")
    with ExitStack() as stack:
        stack.enter_context(patch.object(pe, "_get_active_calc_cell", return_value=(doc, cell)))
        stack.enter_context(patch.object(pe, "load_python_cell_editor", return_value=("print(1)", None, None, None)))
        stack.enter_context(patch.object(pe, "monaco_editor_available", return_value=("/venv/bin/python", True)))
        launch = stack.enter_context(patch.object(pe, "launch_monaco_editor", return_value=False))
        native = stack.enter_context(
            patch("plugin.calc.python.cell_editor_ui.show_native_python_cell_editor", return_value=(True, None))
        )
        msgbox = stack.enter_context(patch.object(pe, "msgbox"))
        report = stack.enter_context(patch.object(pe, "msgbox_with_report"))
        stack.enter_context(patch("plugin.calc.python.editor.install_calc_cell_context_menu"))
        pe.open_python_cell_editor(MagicMock())
    launch.assert_called_once()
    native.assert_not_called()
    msgbox.assert_called_once()
    report.assert_not_called()
    assert msgbox.call_args.args[2] == "The document was closed."


def test_second_cell_edit_after_failed_start_opens_native_without_retry():
    from plugin.scripting import editor_host as eh

    eh.clear_web_editor_start_failed()
    eh.terminate_persistent_editor()
    doc = MagicMock()
    cell = MagicMock()
    spawn = MagicMock(side_effect=OSError("no toolkit"))
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(pe, "_get_active_calc_cell", return_value=(doc, cell)))
            stack.enter_context(patch.object(pe, "_load_cell_editor_code", return_value=("print(1)", None, None)))
            stack.enter_context(patch.object(eh, "resolve_probeable_editor_python", return_value="/venv/bin/python"))
            stack.enter_context(patch.object(eh, "cached_webview_probe", return_value=(True, "ok")))
            stack.enter_context(patch.object(eh, "spawn_editor_process", spawn))
            stack.enter_context(patch.object(eh, "msgbox_with_report"))
            native = stack.enter_context(
                patch("plugin.calc.python.cell_editor_ui.show_native_python_cell_editor", return_value=(True, None))
            )
            stack.enter_context(patch("plugin.calc.python.editor.install_calc_cell_context_menu"))
            pe.open_python_cell_editor(MagicMock())
            pe.open_python_cell_editor(MagicMock())
        assert spawn.call_count == 1
        assert native.call_count == 2
    finally:
        eh.terminate_persistent_editor()
        eh.clear_web_editor_start_failed()
