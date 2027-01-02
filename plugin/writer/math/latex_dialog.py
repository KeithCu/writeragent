# WriterAgent - LaTeX Math Insertion Dialog
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Provides a modal dialog for inserting LaTeX equations converted locally to StarMath."""

from __future__ import annotations

import logging
from typing import Any, Callable, cast
import uno

from plugin.framework.uno_listeners import BaseActionListener
from plugin.framework.uno_context import get_active_document, get_runtime_uid
from plugin.doc.compound_undo import undo_unavailable_user_text
from plugin.framework.config import get_config, save
from plugin.framework.errors import ToolExecutionError, best_effort, resolve_exception_message
from plugin.chatbot.dialogs import (
    get_checkbox_state,
    get_control_text,
    load_writeragent_dialog,
    msgbox,
    msgbox_with_report,
)
from plugin.framework.i18n import _
from plugin.framework.doc_type import is_writer
from plugin.writer.html_import import run_writer_mutation_with_optional_review
from plugin.writer.math.math_mml_convert import (
    convert_latex_to_starmath,
    insert_writer_math_formula,
    replace_writer_math_formula,
)
# math_mml_export is imported as a module so tests and runtime patch helper attributes
# on that namespace; direct function imports would bind unpatched references at load time.
from plugin.writer.math import math_mml_export
from plugin.scripting.editor_host import launch_monaco_editor, monaco_editor_available

log = logging.getLogger("writeragent.writer")


class _ClickListener(BaseActionListener):
    _callback: Callable[[], None]

    def __init__(self, callback: Callable[[], None]) -> None:
        super().__init__()
        self._callback = callback

    def actionPerformed(self, rEvent: Any) -> None:
        self._callback()


def show_latex_input_dialog(
    ctx: Any,
    initial_text: str = "",
    initial_display: bool = False,
    *,
    update: bool = False,
) -> tuple[str, bool] | None:
    """Show a modal multiline dialog for entering LaTeX code and checkbox choice.

    Returns tuple (latex_string, display_block) if Insert/Update is clicked, else None.
    """
    # Dispose on every path; a load/runtime failure is reported, not returned as a silent cancel.
    dlg: Any = None
    try:
        dlg = load_writeragent_dialog("LatexInputDialog", ctx)

        edit = dlg.getControl("LatexEdit")
        edit.setText(initial_text)
        fd = cast("Any", uno.createUnoStruct("com.sun.star.awt.FontDescriptor"))
        fd.Name = "Courier New"
        edit.getModel().FontDescriptor = fd

        cbc = dlg.getControl("DisplayBlockCheck")
        cbc.getModel().State = 1 if initial_display else 0
        if update:
            cbc.getModel().Enabled = False
            best_effort(lambda: cbc.setEnable(False), "Latex dialog: DisplayBlockCheck.setEnable(False) failed")

        outcome: tuple[str, bool] | None = None

        def on_insert() -> None:
            nonlocal outcome
            t = get_control_text(dlg.getControl("LatexEdit")).strip()
            db = get_checkbox_state(dlg.getControl("DisplayBlockCheck")) == 1
            outcome = (t, db)
            dlg.endDialog(1)

        btn_insert = dlg.getControl("BtnInsert")
        btn_insert.getModel().Label = _("Update") if update else _("Insert")
        btn_insert.addActionListener(_ClickListener(on_insert))
        btn_cancel = dlg.getControl("BtnCancel")
        btn_cancel.addActionListener(_ClickListener(lambda: dlg.endDialog(0)))

        edit.setFocus()

        dlg.execute()

        return outcome
    except Exception:
        log.exception("show_latex_input_dialog failed")
        msgbox(ctx, _("Error"), _("Could not open the LaTeX input dialog."))
        return None
    finally:
        if dlg is not None:
            best_effort(dlg.dispose, "LaTeX dialog: dispose failed")


def _selection_latex_prefill(
    ctx: Any, doc: Any, last_latex: str
) -> tuple[str | None, str] | None:
    """Inspect selection: abort on multiple Math objects; prefill TeX for one.

    Returns ``(embed_name_or_none, latex)`` or None on abort.
    """
    hits = math_mml_export.selected_math_embeds(doc)

    if len(hits) > 1:
        msgbox(
            ctx,
            _("Edit LaTeX Math"),
            _("Select a single formula to update. Multiple formulas are selected."),
        )
        return None

    if len(hits) != 1:
        return (None, last_latex)

    embed = hits[0]
    name = math_mml_export.resolve_math_embed_name(doc, embed)
    if not name:
        msgbox(
            ctx,
            _("Edit LaTeX Math"),
            _("Could not identify the selected formula. Click in the text, then insert a new formula."),
        )
        return None
    try:
        starmath = math_mml_export.read_starmath(embed)
        if starmath:
            exported = math_mml_export.convert_starmath_to_latex(ctx, starmath)
            if exported.ok and exported.latex:
                return (name, exported.latex)
    except Exception:
        log.debug("latex dialog: selection Math → LaTeX prefill failed", exc_info=True)
    msgbox(
        ctx,
        _("Edit LaTeX Math"),
        _("Could not convert formula to LaTeX. Enter formula manually."),
    )
    return (name, "")


def _apply_latex_to_writer(
    ctx: Any, doc: Any, latex: str, display_block: bool, target_name: str | None
) -> tuple[bool, str]:
    """Convert LaTeX and either replace the named embed or insert a new one."""
    conv_res = convert_latex_to_starmath(ctx, latex, display_block=display_block)
    if not conv_res.ok:
        error_msg = conv_res.error_message or _("Unknown conversion error")
        return False, _("Failed to convert LaTeX to StarMath:\n\n{0}").format(error_msg)

    starmath = conv_res.starmath or ""

    if target_name:
        embed = math_mml_export.lookup_math_embed(doc, target_name)
        if embed is None:
            return False, _("The selected formula is no longer in the document.")
        try:
            replace_writer_math_formula(embed, starmath)
        except Exception as exc:
            log.exception("replace_writer_math_formula failed")
            # str() of a PyUNO exception is often empty; the detail is in .Message.
            return False, resolve_exception_message(exc)
        msg = _("Formula updated.")
        save({"last_latex_input": latex})
    else:
        controller = doc.getCurrentController()
        view_cursor = controller.getViewCursor()
        # Recorded and tagged in Record/Wait like the symbolic-math insert, so Reject removes it.
        try:
            run_writer_mutation_with_optional_review(
                doc, ctx, lambda: insert_writer_math_formula(doc, view_cursor, starmath, display_block=display_block)
            )
        except ToolExecutionError as exc:
            msg = undo_unavailable_user_text(exc)
            if msg is not None:
                return False, msg
            raise
        except Exception as exc:
            log.exception("insert_writer_math_formula failed")
            # Same reporting as replace: the caller shows this and can reopen the dialog.
            return False, resolve_exception_message(exc)
        save({"last_latex_input": latex, "last_latex_display_block": display_block})
        msg = _("Formula inserted.")
    return True, msg


def insert_latex_math_dialog(ctx: Any) -> None:
    """Entry point for inserting LaTeX Math into Writer via a dialog."""
    try:
        doc = get_active_document(ctx)
        if doc is None or not is_writer(doc):
            msgbox(ctx, _("Error"), _("This command is only available in Writer documents."))
            return

        last_latex = get_config("last_latex_input")
        last_display = bool(get_config("last_latex_display_block"))
        prefill = _selection_latex_prefill(ctx, doc, last_latex)
        if prefill is None:
            return
        target_name, last_latex = prefill

        exe, available = monaco_editor_available()
        if available and exe:
            log.info("insert_latex_math_dialog: using Monaco editor")

            def on_save(code: str, display_block: bool, data_binding: str | None = None, _action: str = "cell_save") -> dict[str, Any]:
                if not code:
                    return {"type": "saved", "ok": True}

                ok, status = _apply_latex_to_writer(ctx, doc, code, display_block, target_name)
                if not ok:
                    return {"type": "error", "message": status}
                return {"type": "saved", "ok": True, "status_ok_text": status}

            load_msg: dict[str, Any] = {
                "type": "load",
                "mode": "latex",
                "language": "latex",
                "code": last_latex,
                "title": _("LaTeX Math Editor"),
                "plain_text_label": _("Insert as display block (centered paragraph)"),
                "save_as_plain": last_display,
                "save_label": _("Update") if target_name else _("Insert"),
                "close_label": _("Close"),
                "show_plain_text": not bool(target_name),
                "show_data_binding": False,
                "resource": target_name or "insert",
                "doc_uid": get_runtime_uid(doc),
            }
            if launch_monaco_editor(
                ctx,
                exe=exe,
                load_message=load_msg,
                on_save=on_save,
            ):
                return
            log.info("insert_latex_math_dialog: web editor failed to start; opening native dialog")

        # Native dialog closes before convert/insert. Reopen it with the typed
        # formula and display-block choice when that step fails, so the text is
        # still there to edit. Cancel still returns without inserting.
        while True:
            res = show_latex_input_dialog(
                ctx, initial_text=last_latex, initial_display=last_display, update=bool(target_name)
            )
            if res is None:
                return  # Cancelled

            latex, display_block = res
            if not latex:
                return  # Empty, do nothing

            ok, status = _apply_latex_to_writer(ctx, doc, latex, display_block, target_name)
            if ok:
                return
            msgbox(ctx, _("LaTeX Conversion Error"), status)
            last_latex = latex
            last_display = display_block

    except Exception:
        log.exception("insert_latex_math_dialog failed")
        msgbox_with_report(
            ctx,
            _("Error"),
            _("An unexpected error occurred during LaTeX insertion."),
            reportable=True,
            report_title="LaTeX insertion failed",
        )
