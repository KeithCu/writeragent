# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Open the web editor or the built-in dialog for the Calc workbook initialization script (INIT)."""

from __future__ import annotations

import logging
from typing import Any

from plugin.chatbot.dialogs import get_control_text, load_writeragent_dialog, msgbox
from plugin.framework.errors import best_effort, is_disposal, resolve_exception_message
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
from plugin.scripting.editor_host import launch_monaco_editor, monaco_editor_available

log = logging.getLogger(__name__)


def _read_init_script(ctx: Any, doc: Any, title: str, closed_message: str) -> str | None:
    """Return the stored init script, or None after showing the closed-document message."""
    try:
        return get_calc_init_script(doc)
    except Exception as exc:
        if not is_disposal(exc):
            raise
        msgbox(ctx, title, closed_message, box_type=3)
        return None


def show_native_init_script_editor(ctx: Any, *, doc: Any, initial: str) -> None:
    """Modal built-in editor for the workbook initialization script."""
    title = _("Edit Initialization Script")
    dlg = load_writeragent_dialog("InitScriptDialog", ctx)
    if dlg is None:
        msgbox(ctx, title, _("Could not open the built-in initialization script editor."))
        return
    try:
        dlg.getControl("CodeEdit").setText(initial)

        def _save_error(message: str) -> None:
            # Save runs while execute() is modal. A box on the document frame
            # can open behind that dialog; the dialog peer keeps it in front.
            msgbox(ctx, title, message, box_type=3, parent_window=dlg.getPeer())

        class _SaveListener(BaseActionListener):
            def on_action_performed(self, rEvent: Any) -> None:
                # BaseActionListener only logs an ordinary exception, so a failed
                # write is caught here and the dialog stays open with the typed code.
                code = get_control_text(dlg.getControl("CodeEdit"))
                if code == initial:
                    dlg.endDialog(1)
                    return
                try:
                    err = set_calc_init_script(doc, code)
                except Exception as exc:
                    if is_disposal(exc):
                        _save_error(_("The spreadsheet is no longer open. Reopen it and try again."))
                        return
                    log.exception("show_native_init_script_editor save failed")
                    _save_error(
                        failure_message(
                            _("Could not save the initialization script."),
                            detail=resolve_exception_message(exc),
                        )
                    )
                    return
                if err is not None:
                    _save_error(err)
                    return
                dlg.endDialog(1)

        dlg.getControl("BtnSave").addActionListener(_SaveListener())
        # BtnCancel uses dlg:button-type="cancel" in InitScriptDialog.xdl, so Cancel
        # already closes the dialog without an action listener.
        dlg.getControl("CodeEdit").setFocus()
        dlg.execute()
    except Exception:
        log.exception("show_native_init_script_editor failed")
        msgbox(ctx, title, _("Could not open the built-in initialization script editor."))
    finally:
        best_effort(dlg.dispose, "Init script dialog: dispose failed")


@main_thread_only
def open_init_script_editor(ctx: Any) -> None:
    """Open the web editor, or the built-in dialog, for the active Calc workbook's initialization script."""
    title = _("Edit Initialization Script")
    doc = get_calc_document_from_ctx(ctx)
    if doc is None:
        msgbox(ctx, title, _("Open a Calc spreadsheet first."), box_type=1)
        return

    closed_message = _("The spreadsheet is no longer open. Reopen it and try again.")
    initial = _read_init_script(ctx, doc, title, closed_message)
    if initial is None:
        return

    exe, monaco_available = monaco_editor_available()
    if monaco_available and exe is not None:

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
        if launch_monaco_editor(ctx, exe=exe, load_message=load_msg, on_save=on_save):
            return
        log.info("init_script_editor: web editor failed to start; opening native dialog")
        # The wait and the error box can last a while, and the workbook stays editable.
        reread = _read_init_script(ctx, doc, title, closed_message)
        if reread is None:
            return
        initial = reread

    show_native_init_script_editor(ctx, doc=doc, initial=initial)
