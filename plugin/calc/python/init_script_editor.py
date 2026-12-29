# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Open Monaco to edit the Calc workbook initialization script (INIT)."""

from __future__ import annotations

import logging
from typing import Any

from plugin.chatbot.dialogs import (
    DismissDialogListener,
    get_control_text,
    load_writeragent_dialog,
    msgbox,
    msgbox_with_report,
)
from plugin.framework.config import get_config
from plugin.framework.errors import best_effort, is_disposal
from plugin.framework.i18n import _
from plugin.framework.thread_guard import main_thread_only
from plugin.framework.uno_context import get_runtime_uid
from plugin.framework.uno_listeners import BaseActionListener
from plugin.scripting.document_scripts import (
    document_scripts_identity,
    get_calc_document_from_ctx,
    get_calc_init_script,
    set_calc_init_script,
)
from plugin.scripting.editor_errors import failure_message
from plugin.scripting.editor_host import (
    cached_webview_probe,
    launch_monaco_editor,
    monaco_editor_available,
    resolve_editor_python,
    web_editor_start_failed,
)

log = logging.getLogger(__name__)


def show_native_init_script_editor(ctx: Any, *, doc: Any, initial: str) -> None:
    """Modal built-in editor for the workbook initialization script."""
    title = _("Edit Initialization Script")
    dlg = load_writeragent_dialog("InitScriptDialog", ctx)
    if dlg is None:
        msgbox(ctx, title, _("Could not open the built-in initialization script editor."))
        return
    try:
        dlg.getControl("CodeEdit").setText(initial)
        saved: list[str] = []

        class _SaveListener(BaseActionListener):
            def on_action_performed(self, rEvent: Any) -> None:
                saved.append(get_control_text(dlg.getControl("CodeEdit")))
                dlg.endDialog(1)

        dlg.getControl("BtnSave").addActionListener(_SaveListener())
        dlg.getControl("BtnCancel").addActionListener(DismissDialogListener(dlg, 0))
        dlg.getControl("CodeEdit").setFocus()
        dlg.execute()
        if not saved:
            return
        code = saved[0]
        if code == initial:
            return
        try:
            err = set_calc_init_script(doc, code)
        except Exception as exc:
            if not is_disposal(exc):
                raise
            msgbox(ctx, title, _("The spreadsheet is no longer open. Reopen it and try again."), box_type=3)
            return
        if err is not None:
            msgbox(ctx, title, err, box_type=3)
    except Exception:
        log.exception("show_native_init_script_editor failed")
        msgbox(ctx, title, _("Could not open the built-in initialization script editor."))
    finally:
        best_effort(dlg.dispose, "Init script dialog: dispose failed")


def _open_native_init_script_editor(ctx: Any, doc: Any) -> None:
    title = _("Edit Initialization Script")
    try:
        initial = get_calc_init_script(doc)
    except Exception as exc:
        if not is_disposal(exc):
            raise
        msgbox(ctx, title, _("The spreadsheet is no longer open. Reopen it and try again."), box_type=3)
        return
    show_native_init_script_editor(ctx, doc=doc, initial=initial)


@main_thread_only
def open_init_script_editor(ctx: Any) -> None:
    """Open Monaco for the active Calc workbook's initialization script."""
    title = _("Edit Initialization Script")
    doc = get_calc_document_from_ctx(ctx)
    if doc is None:
        msgbox(ctx, title, _("Open a Calc spreadsheet first."), box_type=1)
        return

    exe, monaco_available = monaco_editor_available()
    if not monaco_available or exe is None:
        if web_editor_start_failed():
            _open_native_init_script_editor(ctx, doc)
            return
        if get_config("scripting.force_internal_script_editor"):
            msgbox(ctx, title, _('The Python editor window is disabled by "scripting.force_internal_script_editor" in writeragent.json.'), box_type=3)
            return
        if not exe:
            _unused, err = resolve_editor_python()
            msgbox(ctx, title, err or _("Configure a Python venv path in Settings → Python."), box_type=3)
            return
        probe_row = cached_webview_probe(exe)
        if probe_row is None:
            msgbox(ctx, title, _("The Python editor check is still running. Open this again in a moment."), box_type=1)
            return
        if not probe_row[0]:
            msg = failure_message(_("Cannot import webview (pywebview) in the configured venv."), detail=probe_row[1])
            msgbox_with_report(ctx, title, msg, reportable=True)
            return

    closed_message = _("The spreadsheet is no longer open. Reopen it and try again.")
    try:
        initial = get_calc_init_script(doc)
    except Exception as exc:
        if not is_disposal(exc):
            raise
        msgbox(ctx, title, closed_message, box_type=3)
        return

    def on_save(code: str, _save_as_plain: bool, _data_binding: str | None, action: str) -> dict[str, Any]:
        nonlocal initial
        if code != initial:
            try:
                err = set_calc_init_script(doc, code)
            except Exception as exc:
                if not is_disposal(exc):
                    raise
                return {"type": "error", "message": closed_message}
            if err is not None:
                return {"type": "error", "message": err}
            initial = code
        return {"type": "saved", "ok": True, "status_ok_text": _("Initialization script saved.")}

    load_msg: dict[str, Any] = {
        "type": "load",
        "mode": "init_script",
        "language": "python",
        "code": initial,
        "title": title,
        "save_as_plain": True,
        "plain_text_label": _("Save initialization script"),
        "resource": "init",
        "doc_url": document_scripts_identity(doc),
        "doc_uid": get_runtime_uid(doc),
        "show_data_binding": False,
    }
    if exe is not None and launch_monaco_editor(ctx, exe=exe, load_message=load_msg, on_save=on_save):
        return
    log.info("init_script_editor: web editor failed to start; opening native dialog")
    show_native_init_script_editor(ctx, doc=doc, initial=initial)
