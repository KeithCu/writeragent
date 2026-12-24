# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.menu_handlers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch


def test_reset_python_session_action_in_background() -> None:
    from plugin.menu_handlers import register_common_handlers

    ctx = MagicMock()
    registered = {}
    with (
        patch("plugin.framework.uno_context.get_ctx", return_value=ctx),
        patch("plugin.framework.worker_pool.run_in_background") as m_run,
        patch("plugin.scripting.session_manager.reset_workbook_python_session") as m_reset,
        patch(
            "plugin.menu_handlers.register_action_handler",
            side_effect=lambda mod, act, fn: registered.__setitem__((mod, act), fn),
        ),
    ):
        register_common_handlers()
        reset_func = registered[("scripting", "reset_python_session")]
        reset_func()

        m_run.assert_called_once()
        args, kwargs = m_run.call_args
        assert kwargs["name"] == "reset-python-session"
        assert callable(args[0])
        args[0]()
        m_reset.assert_called_once_with(ctx)


def test_register_common_handlers_registers_calc_converters() -> None:
    from plugin.calc.spreadsheet_import.import_dialog import show_import_dialog
    from plugin.calc.vba_import.dialog import show_vba_dialog
    from plugin.menu_handlers import register_common_handlers

    registered = {}
    frame = object()
    with (
        patch("plugin.framework.uno_context.get_ctx", return_value=MagicMock()),
        patch("plugin.menu_handlers.install_office_hooks"),
        patch("plugin.menu_handlers.open_dialog_safely") as m_open,
        patch(
            "plugin.menu_handlers.register_action_handler",
            side_effect=lambda mod, act, fn: registered.__setitem__((mod, act), fn),
        ),
    ):
        register_common_handlers()

        sheet_handler = registered[("calc", "convert_spreadsheet_to_python")]
        vba_handler = registered[("calc", "convert_vba_functions")]

        sheet_handler(frame)
        vba_handler(frame)

        assert m_open.call_count == 2
        assert m_open.call_args_list[0].args == (
            show_import_dialog,
            "Failed to open Convert Sheet to Python dialog",
            frame,
        )
        assert m_open.call_args_list[1].args == (
            show_vba_dialog,
            "Failed to open Convert VBA Functions to Python dialog",
            frame,
        )
