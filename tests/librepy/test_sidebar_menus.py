# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for LibrePy sidebar header and hamburger (no embeddings/MCP)."""

import sys
from unittest.mock import MagicMock, patch

from plugin.framework.constants import EXTENSION_ID_LIBREPY
from plugin.librepy.sidebar_menus import (
    execute_popup_under_button,
    invoke_action_handler,
    librepy_hamburger_actions,
    show_librepy_hamburger_menu,
    show_python_sidebar_hamburger,
    wire_sidebar_header_buttons,
)
from plugin.notebook.cell_registry import NotebookDocState, new_code_cell_entry

_CORE_ACTIONS = {
    "scripting.run_python_dialog",
    "scripting.edit_python_cell",
    "calc.convert_spreadsheet_to_python",
    "calc.convert_vba_functions",
    "scripting.reset_python_session",
    "notebook.run_all",
    "notebook.run_from_here",
    "notebook.stop",
    "main.settings",
    "vision.open_settings",
    "main.report_bug",
}


def _lookup(action: str):
    if action in _CORE_ACTIONS:
        return lambda: None
    return None


def test_calc_hamburger_includes_python_and_cell_not_search():
    with patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup):
        rows = librepy_hamburger_actions(
            is_calc_doc=True,
            is_writer_doc=False,
        )
    actions = [a for _label, a, _icon in rows]
    assert "scripting.run_python_dialog" in actions
    assert "scripting.edit_python_cell" in actions
    assert "scripting.reset_python_session" in actions
    assert "main.settings" in actions
    by_action = {a: icon for _label, a, icon in rows}
    assert by_action["main.settings"] is not None
    assert by_action["main.settings"].startswith("private:graphicrepository/")
    assert by_action["scripting.run_python_dialog"] is not None
    assert by_action["scripting.run_python_dialog"].endswith(".png")
    assert "vision.open_settings" in actions
    assert "main.report_bug" in actions
    assert "notebook.run_all" not in actions
    assert "notebook.stop" not in actions


def test_converter_actions_show_for_calc_not_writer():
    with patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup):
        calc_actions = [
            a for _label, a, _icon in librepy_hamburger_actions(is_calc_doc=True, is_writer_doc=False)
        ]
        writer_actions = [
            a for _label, a, _icon in librepy_hamburger_actions(is_calc_doc=False, is_writer_doc=True)
        ]
    for action in ("calc.convert_spreadsheet_to_python", "calc.convert_vba_functions"):
        assert action in calc_actions
        assert action not in writer_actions


def test_writer_hamburger_without_notebook_registry_omits_run_actions():
    with patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup):
        rows = librepy_hamburger_actions(
            is_calc_doc=False,
            is_writer_doc=True,
            doc=object(),
        )
    actions = [a for _label, a, _icon in rows]
    assert "notebook.run_all" not in actions
    assert "notebook.run_from_here" not in actions
    assert "notebook.stop" not in actions
    assert "scripting.reset_python_session" in actions


def test_writer_hamburger_includes_notebook_run_actions():
    state = NotebookDocState(code_cells=[new_code_cell_entry(0, None, "nb_cell_0_code")])
    with (
        patch("plugin.notebook.cell_registry.load_registry", return_value=state),
        patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup),
    ):
        rows = librepy_hamburger_actions(
            is_calc_doc=False,
            is_writer_doc=True,
            doc=object(),
        )
    actions = [a for _label, a, _icon in rows]
    assert "notebook.run_all" in actions
    assert "notebook.run_from_here" in actions
    assert "notebook.stop" in actions
    assert actions.index("scripting.reset_python_session") < actions.index("notebook.run_all")


def test_writer_hamburger_omits_run_actions_when_registry_has_no_code_cells():
    with (
        patch("plugin.notebook.cell_registry.load_registry", return_value=NotebookDocState(code_cells=[])),
        patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup),
    ):
        rows = librepy_hamburger_actions(
            is_calc_doc=False,
            is_writer_doc=True,
            doc=object(),
        )
    actions = [a for _label, a, _icon in rows]
    assert "notebook.run_all" not in actions
    assert "notebook.run_from_here" not in actions
    assert "notebook.stop" not in actions


def test_calc_hamburger_omits_notebook_even_with_registry():
    state = NotebookDocState(code_cells=[new_code_cell_entry(0, None, "nb_cell_0_code")])
    with (
        patch("plugin.notebook.cell_registry.load_registry", return_value=state),
        patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup),
    ):
        rows = librepy_hamburger_actions(
            is_calc_doc=True,
            is_writer_doc=False,
            doc=object(),
        )
    actions = [a for _label, a, _icon in rows]
    assert "notebook.run_all" not in actions
    assert "notebook.run_from_here" not in actions
    assert "notebook.stop" not in actions


def test_skips_unregistered_handlers():
    with patch("plugin.librepy.sidebar_menus.get_action_handler", return_value=None):
        rows = librepy_hamburger_actions(
            is_calc_doc=True,
            is_writer_doc=False,
        )
    assert rows == []


def test_invoke_zero_arg_handler_is_reported(monkeypatch):
    """A zero-arg handler raises TypeError and is reported as a failed action."""
    reported = []

    def fake_report(cmd, exc):
        reported.append((cmd, exc))

    monkeypatch.setattr("plugin.framework.main_shared.report_action_failure", fake_report)

    def handler():
        raise RuntimeError("should not run")

    invoke_action_handler(handler, frame=object(), command="test.action")
    assert len(reported) == 1
    assert reported[0][0] == "test.action"
    assert isinstance(reported[0][1], TypeError)


def test_invoke_frame_handler():
    called = []

    def handler(frame):
        called.append(frame)

    frame = object()
    invoke_action_handler(handler, frame, command="test")
    assert called == [frame]


def test_invoke_optional_frame_parameter():
    """A defaulted ``frame`` argument still receives the sidebar frame."""
    called = []

    def handler(frame=None):
        called.append(frame)

    frame = object()
    invoke_action_handler(handler, frame, command="test")
    assert called == [frame]


def test_invoke_raising_handler_reported(monkeypatch):
    """A raising handler is reported with the command string and does not propagate."""
    reported = []

    def fake_report(cmd, exc):
        reported.append((cmd, exc))

    monkeypatch.setattr("plugin.framework.main_shared.report_action_failure", fake_report)

    def bad_handler(frame=None):
        raise RuntimeError("boom")

    invoke_action_handler(bad_handler, command="test.action")
    assert len(reported) == 1
    assert reported[0][0] == "test.action"
    assert isinstance(reported[0][1], RuntimeError)


def test_show_hamburger_uses_librepy_command_prefix():
    ctx = MagicMock()
    smgr = MagicMock()
    popup = MagicMock()
    ctx.getServiceManager.return_value = smgr
    smgr.createInstanceWithContext.return_value = popup
    popup.execute.return_value = 0
    button_ctrl = MagicMock()
    button_ctrl.getPosSize.return_value = MagicMock(X=58, Y=2, Width=16, Height=12)
    button_ctrl.getPeer.return_value = MagicMock()
    frame = MagicMock()

    with (
        patch("plugin.librepy.sidebar_menus.is_calc", return_value=True),
        patch("plugin.librepy.sidebar_menus.is_writer", return_value=False),
        patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup),
        patch(
            "plugin.framework.uno_context.resolve_package_extension_id",
            return_value=EXTENSION_ID_LIBREPY,
        ),
    ):
        show_librepy_hamburger_menu(ctx, frame, button_ctrl)

    commands = [c.args[1] for c in popup.setCommand.call_args_list]
    assert commands
    assert all(c.startswith(EXTENSION_ID_LIBREPY + ":") for c in commands)


def test_writeragent_python_hamburger_uses_chat_menu():
    ctx = MagicMock()
    frame = MagicMock()
    button = MagicMock()
    with (
        patch(
            "plugin.framework.uno_context.resolve_package_extension_id",
            return_value="org.extension.writeragent",
        ),
        patch("plugin.chatbot.hamburger_menu.show_hamburger_menu") as chat_menu,
        patch("plugin.librepy.sidebar_menus.show_librepy_hamburger_menu") as core_menu,
    ):
        show_python_sidebar_hamburger(ctx, frame, button)
    chat_menu.assert_called_once_with(ctx, frame, button)
    core_menu.assert_not_called()


def test_librepy_python_hamburger_stays_subset():
    ctx = MagicMock()
    frame = MagicMock()
    button = MagicMock()
    with (
        patch(
            "plugin.framework.uno_context.resolve_package_extension_id",
            return_value="org.extension.librepy",
        ),
        patch("plugin.librepy.sidebar_menus.show_librepy_hamburger_menu") as core_menu,
    ):
        show_python_sidebar_hamburger(ctx, frame, button)
    core_menu.assert_called_once_with(ctx, frame, button)


def test_wire_header_no_search_control():
    ctx = MagicMock()
    frame = MagicMock()
    controls = {
        "btn_hdr_settings": MagicMock(),
        "btn_python": MagicMock(),
        "btn_latex": MagicMock(),
        "btn_hamburger": MagicMock(),
    }
    for ctrl in controls.values():
        ctrl.getModel.return_value = MagicMock()

    with patch("plugin.framework.uno_context.get_extension_url", return_value="file:///ext"):
        wire_sidebar_header_buttons(ctx, frame, controls, calc_doc=True)

    assert "btn_search" not in controls
    controls["btn_python"].addActionListener.assert_called()
    controls["btn_hamburger"].addActionListener.assert_called()
    latex_url = controls["btn_latex"].getModel.return_value.ImageURL
    assert "/assets/python_cell_" in latex_url
    assert latex_url.endswith(".png")
    settings_url = controls["btn_hdr_settings"].getModel.return_value.ImageURL
    assert settings_url.startswith("private:graphicrepository/")


def test_execute_popup_under_button_uses_peer_and_position():
    popup = MagicMock()
    popup.execute.return_value = 7
    peer = MagicMock()
    button_ctrl = MagicMock()
    button_ctrl.getPeer.return_value = peer
    button_ctrl.getPosSize.return_value = MagicMock(X=10, Y=20, Width=30, Height=12)

    res = execute_popup_under_button(popup, button_ctrl)
    assert res == 7
    assert popup.execute.call_args.args[0] is peer
    rect = popup.execute.call_args.args[1]
    assert (rect.X, rect.Y, rect.Width, rect.Height) == (10, 32, 30, 0)


def test_execute_popup_under_button_without_peer_is_a_noop():
    popup = MagicMock()
    button_ctrl = MagicMock()
    button_ctrl.getPeer.return_value = None

    res = execute_popup_under_button(popup, button_ctrl)

    assert res == 0
    popup.execute.assert_not_called()


def test_missing_handler_keeps_other_rows():
    def lookup(action: str):
        if action == "main.settings":
            return None
        return _lookup(action)

    with patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=lookup):
        rows = librepy_hamburger_actions(
            is_calc_doc=True,
            is_writer_doc=False,
        )
    actions = [a for _label, a, _icon in rows]
    assert "main.settings" not in actions
    assert "scripting.run_python_dialog" in actions


def test_notebook_registry_failure_keeps_other_items():
    with (
        patch("plugin.notebook.cell_registry.load_registry", side_effect=RuntimeError("bad registry")),
        patch("plugin.librepy.sidebar_menus.get_action_handler", side_effect=_lookup),
    ):
        rows = librepy_hamburger_actions(
            is_calc_doc=False,
            is_writer_doc=True,
            doc=object(),
        )
    actions = [a for _label, a, _icon in rows]
    assert "scripting.run_python_dialog" in actions
    assert "notebook.run_all" not in actions


def test_writeragent_chat_import_failure_falls_back_to_core_menu():
    ctx = MagicMock()
    frame = MagicMock()
    button = MagicMock()
    with (
        patch(
            "plugin.framework.uno_context.resolve_package_extension_id",
            return_value="org.extension.writeragent",
        ),
        patch.dict(sys.modules, {"plugin.chatbot.hamburger_menu": None}),
        patch("plugin.librepy.sidebar_menus.show_librepy_hamburger_menu") as core_menu,
    ):
        show_python_sidebar_hamburger(ctx, frame, button)
    core_menu.assert_called_once_with(ctx, frame, button)


def test_librepy_hamburger_and_header_tooltips_use_manifest_and_fallback(monkeypatch):
    from plugin.librepy.sidebar_menus import _librepy_hamburger_specs

    class _FakeTranslation:
        def gettext(self, msg: str) -> str:
            return {
                "OCR settings...": "OCR 設定...",
                "Settings": "設定",
                "Run Python Script...": "Python スクリプトを実行...",
                "Edit Python in Cell...": "セルの Python を編集...",
                "Insert LaTeX Math...": "LaTeX 数式を挿入...",
                "More actions...": "その他の操作...",
            }.get(msg, msg)

    monkeypatch.setattr("plugin.framework.i18n._translation", _FakeTranslation())
    labels_by_action = {action: label for label, action, _icon, _when in _librepy_hamburger_specs()}
    assert labels_by_action["vision.open_settings"] == "OCR 設定..."
    assert labels_by_action["main.settings"] == "設定"
    assert labels_by_action["scripting.run_python_dialog"] == "Python スクリプトを実行..."

    ctx = MagicMock()
    frame = MagicMock()
    controls = {
        "btn_hdr_settings": MagicMock(),
        "btn_python": MagicMock(),
        "btn_latex": MagicMock(),
        "btn_hamburger": MagicMock(),
    }
    for ctrl in controls.values():
        ctrl.getModel.return_value = MagicMock()

    with patch("plugin.framework.uno_context.get_extension_url", return_value="file:///ext"):
        wire_sidebar_header_buttons(ctx, frame, controls, calc_doc=True)
    assert controls["btn_hdr_settings"].getModel.return_value.HelpText == "設定"
    assert controls["btn_python"].getModel.return_value.HelpText == "Python スクリプトを実行..."
    assert controls["btn_latex"].getModel.return_value.HelpText == "セルの Python を編集..."
    assert controls["btn_hamburger"].getModel.return_value.HelpText == "その他の操作..."

    with patch("plugin.framework.uno_context.get_extension_url", return_value="file:///ext"):
        wire_sidebar_header_buttons(ctx, frame, controls, calc_doc=False)
    assert controls["btn_latex"].getModel.return_value.HelpText == "LaTeX 数式を挿入..."

    # Fallback when static lookup fails returns the command id so popups still render.
    with patch("plugin.framework.main_shared.get_static_menu_text", return_value=None):
        fallback_specs = _librepy_hamburger_specs()
    assert fallback_specs
    assert all(label == action for label, action, _i, _w in fallback_specs)
