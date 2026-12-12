# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Plain-text Run Python Script dialog (Writer, Calc, and Draw/Impress)."""

# =========================================================================================
# WARNING: PARITY INVARIANT WITH MONACO JAVASCRIPT FRONTEND
# If you modify script actions, dropdown listeners, dialog layouts, or templates here,
# you MUST also update the corresponding JavaScript / HTML implementations:
#   - JS Script Manager:        plugin/contrib/scripting/assets/editor/scripts_manager.js
#   - Monaco HTML / Toolbar:    plugin/contrib/scripting/assets/editor/index.html
#   - UI Strings Catalog:       plugin/scripting/editor_ui_strings.py
#   - Document Scripts Data:    plugin/scripting/document_scripts.py
#   - Native Dialog Layout:     extension/Dialogs/PythonScriptDialog.xdl
#   - Native New Script Dialog: extension/Dialogs/NewScriptDialog.xdl
# =========================================================================================

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal
from plugin.framework.config import get_config, save
from plugin.framework.errors import is_disposal, resolve_exception_message
from plugin.framework.i18n import _
from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.uno_listeners import BaseTopWindowListener, CallbackListener
from plugin.framework.worker_pool import run_in_background
from plugin.chatbot.dialogs import (
    confirm_unsaved_script_edit,
    load_writeragent_dialog_detail,
    msgbox,
    set_control_text,
    show_approval_dialog,
)
from plugin.scripting.document_scripts import (
    build_xdl_script_picker_state,
    builtin_delete_message,
    delete_script_from_origin,
    document_script_display_name,
    get_document_scripts,
    get_user_scripts,
    read_only_helper_message,
    resolve_run_script_name_config_key,
    resolve_script_picker_entry,
    save_document_script,
    save_script_to_origin,
    save_user_script,
    script_code_is_unchanged,
    script_origin_is_writable,
    script_saved_message,
)
from plugin.scripting.domain_registry import SCRIPT_ORIGIN_DOCUMENT, SCRIPT_ORIGIN_SAMPLES, SCRIPT_ORIGIN_USER
from plugin.scripting.editor_errors import exception_traceback
from plugin.scripting.sample_scripts import default_sample_script_name
from plugin.scripting.script_dialogs import show_new_script_dialog
from plugin.scripting.venv_worker import warm_venv_worker

log = logging.getLogger("writeragent.scripting")


class ModelessWindowClosingListener(BaseTopWindowListener):
    _owner: Any

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    def on_window_closing(self, rEvent: Any) -> None:
        self._owner.close(toolkit_teardown=True)


def close_modeless_dialog(dlg: Any, *, toolkit_teardown: bool = False, log_label: str = "dialog") -> None:
    if dlg is None:
        return
    log.debug("%s: windowClosing (no dispose)" if toolkit_teardown else "%s: close dispose", log_label)
    try:
        dlg.setVisible(False)
    except Exception:
        log.debug("%s: hide after windowClosing failed" if toolkit_teardown else "%s: hide before dispose failed", log_label, exc_info=True)
    if toolkit_teardown:
        return
    try:
        dlg.dispose()
    except Exception:
        log.debug("%s: dispose failed", log_label, exc_info=True)


@dataclass(frozen=True)
class _ScriptSaveResult:
    text: str | None
    channel: Literal["builtin", "modal"] | None


def _report_script_dialog_error(dlg: Any, exc: BaseException, where: str) -> None:
    """Show Save / Save As / Delete / New failures in the dialog label, not only in the log."""
    log.exception("%s failed in dialog", where)
    text = _("The document is no longer open.") if is_disposal(exc) else resolve_exception_message(exc)
    set_control_text(dlg.getControl("InstructionLbl"), text)


def native_run_script_modeless_enabled() -> bool:
    """When True, the plain-text Run Python Script dialog floats (document stays editable)."""
    return bool(get_config("scripting.native_run_script_modeless"))


def _picker_selected_name(select_ctrl: Any) -> str:
    """Return the selected script name from ScriptSelect (listbox or combobox)."""
    if hasattr(select_ctrl, "getSelectedItemPos"):
        pos = select_ctrl.getSelectedItemPos()
        items = select_ctrl.getItems()
        if pos >= 0 and pos < len(items):
            return str(items[pos])
    if hasattr(select_ctrl, "getText"):
        return str(select_ctrl.getText() or "").strip()
    return ""


def _picker_select_name(select_ctrl: Any, name: str, names: list[str]) -> None:
    """Select *name* in ScriptSelect (listbox or combobox)."""
    if not name:
        return
    if hasattr(select_ctrl, "selectItemPos"):
        for idx, nm in enumerate(names):
            if nm == name:
                # selectItemPos and setText both run so the spin combobox text matches the script name the editor loaded.
                select_ctrl.selectItemPos(idx, True)
                break
    if hasattr(select_ctrl, "setText"):
        select_ctrl.setText(name)


def _editor_code(dlg: Any) -> str:
    ec = dlg.getControl("CodeEdit")
    return (ec.getModel().Text or "").rstrip()


class NativePythonScriptDialog:
    """Plain-text Run Python Script dialog (modal or optional modeless).

    Each menu open creates its own instance, bound to the document that was active
    at open time. Multiple modeless dialogs may be open at once (one per document/window).

    Future: re-resolve the target document on each action when the user switches
    focus between LO windows (getCurrentComponent() did not track that in manual testing).
    """

    _ctx: Any
    _doc: Any | None
    _modeless: bool
    _closed: bool
    _name_config_key: str
    _active_script_name: str = ""
    _suppress_select: bool = False
    _run_cancel: SendCancellation | None = None

    def __init__(
        self,
        ctx: Any,
        *,
        initial_doc: Any | None,
        modeless: bool,
    ) -> None:
        self._ctx = ctx
        self._doc = initial_doc
        self._modeless = modeless
        self._dlg: Any | None = None
        # ScriptSelect is looked up in _open before the picker is filled or any listener is wired.
        self._select_ctrl: Any = None
        self._current_scripts: dict[str, str] = {}
        self._script_origin_map: dict[str, str] = {}
        self._closed = False
        self._top_listener: Any | None = None
        self._name_config_key = resolve_run_script_name_config_key(initial_doc)
        self._active_script_name = ""
        self._suppress_select = False
        self._run_cancel = None

    def _cancel_active_run(self) -> None:
        if self._run_cancel is not None:
            self._run_cancel.cancel()

    def close(self, *, toolkit_teardown: bool = False) -> None:
        """Hide/dispose the dialog.

        On a closeable modeless XDL, ``Dialog::Close`` (``vcl/source/window/dialog.cxx:828-833``)
        sends ``windowClosing`` and returns ``false`` without hiding or disposing the window,
        so ``windowClosing`` is the veto point for Esc / title-bar X; it must not ``dispose()``
        (native crash, no Python traceback) and only hides via ``close_modeless_dialog``.
        Close-button uses the default path and disposes once.
        """
        if self._closed:
            return
        if toolkit_teardown and not self._confirm_unsaved_before_replace():
            return
        self._closed = True
        self._cancel_active_run()
        dlg = self._dlg
        self._dlg = None
        close_modeless_dialog(dlg, toolkit_teardown=toolkit_teardown, log_label="native script dialog")

    def _refresh_script_dropdown(self, select_display: str | None = None) -> None:
        select_ctrl = self._select_ctrl
        names, merged, origin_map = build_xdl_script_picker_state(self._doc, get_user_scripts())
        self._current_scripts = merged
        self._script_origin_map = origin_map
        config_key = self._name_config_key

        picked = select_display if select_display and select_display in names else get_config(config_key)
        # Missing or stale saved names land on the doc-type sample before names[0] so users see a working script.
        selected_name = picked if picked and picked in names else default_sample_script_name(self._doc, names)

        # Programmatic item updates can fire itemStateChanged; keep _on_select from treating them as a user switch.
        self._suppress_select = True
        try:
            select_ctrl.removeItems(0, select_ctrl.getItemCount())
            select_ctrl.addItems(tuple(names), 0)
            if selected_name:
                _picker_select_name(select_ctrl, selected_name, names)
                save({config_key: selected_name})
        finally:
            self._suppress_select = False

        self._active_script_name = selected_name
        dlg = self._dlg
        if dlg is not None:
            dlg.getControl("CodeEdit").setText(merged.get(selected_name, "") if selected_name else "")

    def _open(self) -> str | None:
        ctx = self._ctx
        try:
            dlg, load_detail = load_writeragent_dialog_detail("PythonScriptDialog", ctx)
            if dlg is None:
                log.error(
                    "NativePythonScriptDialog: PythonScriptDialog XDL load failed:\n%s",
                    load_detail or "(no load detail captured)",
                )
                self.close()
                return load_detail or _("PythonScriptDialog could not be loaded from the extension.")
            self._dlg = dlg

            # Finite pre-warm. The shared daemon pool is for this. dedicated=True
            # is for servers, pipe drains, and jobs another thread joins.
            # Pre-warm scheduling failures are logged only so a bad background submit cannot dispose an open dialog.
            try:
                run_in_background(warm_venv_worker, name="warm-venv-worker", dedicated=False)
            except Exception:
                log.exception("native script dialog: venv warm-up was not scheduled")

            select_ctrl = dlg.getControl("ScriptSelect")
            self._select_ctrl = select_ctrl

            # Fill the picker and select the last-used script.
            self._refresh_script_dropdown()
            self._wire_listeners(dlg, select_ctrl)

            code_ctrl = dlg.getControl("CodeEdit")
            if not self._modeless:
                code_ctrl.setFocus()

            if self._modeless:
                self._top_listener = ModelessWindowClosingListener(self)
                dlg.addTopWindowListener(self._top_listener)
                dlg.setVisible(True)
                # Focus CodeEdit after setVisible(True) so the modeless script dialog accepts keyboard input.
                code_ctrl.setFocus()
                return None
            dlg.execute()
            self._closed = True
            self._cancel_active_run()
            self._dlg = None
            dlg.dispose()
            return None
        except Exception as exc:
            log.exception("NativePythonScriptDialog._open failed")
            self.close()
            return exception_traceback(exc)

    def _save_script(self, display_name: str, t: str, *, only_if_changed: bool = False) -> _ScriptSaveResult:
        if not display_name:
            return _ScriptSaveResult(None, None)
        real_name, origin = resolve_script_picker_entry(display_name, self._script_origin_map)
        if only_if_changed and script_origin_is_writable(origin) and script_code_is_unchanged(self._current_scripts.get(display_name), t):
            return _ScriptSaveResult(None, None)
        if not script_origin_is_writable(origin):
            # Monaco and the native dialog share this sentence. Save As, with Attach
            # unchecked, copies a helper into My Scripts. Do not add a Copy button and
            # do not edit the XDL.
            return _ScriptSaveResult(read_only_helper_message(), "builtin")
        # A read-only document returns its error here; nothing is written to My Scripts.
        err = save_script_to_origin(self._doc, real_name, origin, t)
        if err:
            return _ScriptSaveResult(str(err), "modal")
        self._current_scripts[display_name] = t
        return _ScriptSaveResult(script_saved_message(real_name, origin), None)

    def _save_current_script(self, t: str, *, only_if_changed: bool = False) -> _ScriptSaveResult:
        return self._save_script(_picker_selected_name(self._select_ctrl), t, only_if_changed=only_if_changed)

    def _has_unsaved_edits(self) -> bool:
        if self._dlg is None:
            return False
        return not script_code_is_unchanged(
            self._current_scripts.get(self._active_script_name),
            _editor_code(self._dlg),
        )

    def _confirm_unsaved_before_replace(self) -> bool:
        """Prompt Save / Don't save / Cancel when the editor has unsaved changes.

        Returns True when the caller may proceed (clean, discarded, or saved).
        """
        if not self._has_unsaved_edits() or self._dlg is None:
            return True
        choice = confirm_unsaved_script_edit(
            self._ctx,
            self._active_script_name,
            log_label="confirm_unsaved_native_script_edit",
        )
        if choice == "cancel":
            return False
        if choice == "discard":
            return True
        lbl = self._dlg.getControl("InstructionLbl")
        if not self._active_script_name:
            set_control_text(lbl, _("No script is selected to save. Use Save As or choose Don't save."))
            return False
        res = self._save_script(self._active_script_name, _editor_code(self._dlg))
        if res.channel == "builtin":
            if res.text:
                set_control_text(lbl, res.text)
            return False
        if res.channel == "modal":
            if res.text:
                msgbox(self._ctx, _("Save"), res.text)
            return False
        if res.text:
            set_control_text(lbl, res.text)
        return True

    def _store_script(
        self,
        name: str,
        code: str,
        *,
        attach_to_document: bool,
        dialog_title: str,
        doc_success_msg: str,
        user_success_msg: str,
    ) -> bool:
        """Shared storage and UI refresh helper for New and Save As."""
        ctx = self._ctx
        doc = self._doc
        dlg = self._dlg
        lbl = dlg.getControl("InstructionLbl") if dlg is not None else None

        if attach_to_document and doc is not None:
            exists = name in get_document_scripts(doc)
            prompt = _("A script named '{0}' already exists in this document. Overwrite?").format(name)
            display = document_script_display_name(name)
            success = doc_success_msg % name
        else:
            exists = name in get_user_scripts()
            prompt = _("A script named '{0}' already exists in My Scripts. Overwrite?").format(name)
            display = name
            success = user_success_msg % name
        if exists and not show_approval_dialog(ctx, prompt, dialog_title):
            return False
        if attach_to_document and doc is not None:
            err = save_document_script(doc, name, code)
        else:
            err = save_user_script(name, code)
        if err:
            set_control_text(lbl, err)
            return False
        self._refresh_script_dropdown(display)
        set_control_text(lbl, success)
        return True

    def _wire_listeners(self, dlg: Any, select_ctrl: Any) -> None:
        ctx = self._ctx
        doc = self._doc

        def _on_select() -> None:
            if self._suppress_select:
                return
            try:
                name = _picker_selected_name(select_ctrl)
                if not name or name == self._active_script_name:
                    # Same script: nothing to replace, keep the edits.
                    return
                if not self._confirm_unsaved_before_replace():
                    self._suppress_select = True
                    try:
                        items = (
                            list(select_ctrl.getItems())
                            if hasattr(select_ctrl, "getItems")
                            else list(self._current_scripts.keys())
                        )
                        _picker_select_name(select_ctrl, self._active_script_name, items)
                    finally:
                        self._suppress_select = False
                    return
                code_ctrl = dlg.getControl("CodeEdit")
                save({self._name_config_key: name})
                t = self._current_scripts.get(name, "")
                code_ctrl.setText(t)
                self._active_script_name = name
            except Exception:
                log.exception("Failed to change script selection")

        def _on_run() -> None:
            if self._run_cancel is not None:
                self._run_cancel.cancel()
                set_control_text(dlg.getControl("InstructionLbl"), _("Stopping..."))
                return
            btn_run = None
            lbl = None
            # Stop and completion both run on the UI thread, so _run_cancel has one owner.
            # Set before the modal save warning so a second Run (Stop) or a close during that msgbox cancels this run instead of starting another.
            cancel = SendCancellation()
            self._run_cancel = cancel
            try:
                t = _editor_code(dlg)
                lbl = dlg.getControl("InstructionLbl")
                # Builtin save messages stay on InstructionLbl through the run; modal save warnings use a msgbox so Running... does not erase them.
                save_res = self._save_current_script(t, only_if_changed=True)

                if save_res.channel == "builtin":
                    if save_res.text:
                        set_control_text(lbl, save_res.text)
                elif save_res.channel == "modal":
                    if save_res.text:
                        msgbox(ctx, _("Save"), save_res.text)

                # Bail if the dialog was closed or cancelled while the save warning msgbox was up.
                if self._closed or cancel.is_cancelled():
                    self._run_cancel = None
                    if not self._closed:
                        set_control_text(lbl, save_res.text if save_res.channel == "modal" and save_res.text else "")
                    return

                btn_run = dlg.getControl("BtnRun")
                set_control_text(btn_run, _("Stop"))

                if save_res.channel != "builtin":
                    set_control_text(lbl, _("Running..."))

                def _on_complete(outcome: dict[str, Any]) -> None:
                    self._run_cancel = None
                    if self._closed:
                        log.debug("native script dialog: run finished after close: %s", outcome)
                        return
                    try:
                        _report_run_outcome(ctx, lbl, outcome)
                        if not outcome.get("ok"):
                            set_control_text(lbl, str(outcome.get("message") or _("Unknown error")))
                        elif save_res.channel == "builtin" and save_res.text:
                            set_control_text(lbl, save_res.text)
                    finally:
                        set_control_text(btn_run, _("Run"))

                # Cycle: python_runner imports this module at its top.
                from plugin.scripting.python_runner import start_native_script_run

                start_native_script_run(ctx, doc, t, on_complete=_on_complete, cancel=cancel)
            except Exception as e:
                self._run_cancel = None
                if btn_run is not None:
                    set_control_text(btn_run, _("Run"))
                log.exception("Run failed in dialog")
                msgbox(ctx, _("Error"), str(e))
                if lbl is not None:
                    set_control_text(lbl, str(e))

        def _on_save() -> None:
            try:
                t = _editor_code(dlg)
                lbl = dlg.getControl("InstructionLbl")
                res = self._save_current_script(t)
                if res.text:
                    set_control_text(lbl, res.text)
            except Exception as exc:
                _report_script_dialog_error(dlg, exc, "Save")

        def _on_save_as() -> None:
            try:
                t = _editor_code(dlg)

                curr_display = _picker_selected_name(select_ctrl)
                real_curr, curr_origin = (
                    resolve_script_picker_entry(curr_display, self._script_origin_map)
                    if curr_display
                    else ("", SCRIPT_ORIGIN_USER)
                )

                prompted = show_new_script_dialog(
                    ctx,
                    doc=doc,
                    default_name=real_curr,
                    title=_("Save Script As"),
                    default_attach=(curr_origin == SCRIPT_ORIGIN_DOCUMENT),
                )
                if prompted is None:
                    return
                name, attach_to_document = prompted

                self._store_script(
                    name,
                    t,
                    attach_to_document=attach_to_document,
                    dialog_title=_("Save Script As"),
                    doc_success_msg=_("Script '%s' saved to this document."),
                    user_success_msg=_("Script '%s' saved to My Scripts."),
                )
            except Exception as exc:
                _report_script_dialog_error(dlg, exc, "Save As")

        def _on_delete() -> None:
            try:
                display_name = _picker_selected_name(select_ctrl)
                if not display_name:
                    return

                lbl = dlg.getControl("InstructionLbl")
                real_name, origin = resolve_script_picker_entry(display_name, self._script_origin_map)
                if not script_origin_is_writable(origin):
                    set_control_text(lbl, read_only_helper_message())
                    return
                if origin == SCRIPT_ORIGIN_SAMPLES:
                    # Reject built-in samples before the delete confirmation prompt.
                    set_control_text(lbl, builtin_delete_message())
                    return
                if not self._confirm_unsaved_before_replace():
                    return
                if show_approval_dialog(
                    ctx,
                    _("Are you sure you want to delete script '%s'?") % real_name,
                    _("Delete Script"),
                ):
                    # Origin-specific delete checks (missing row in My Scripts or
                    # closed/missing document) return an error so the dialog does
                    # not claim success when nothing was deleted.
                    err = delete_script_from_origin(doc, real_name, origin)
                    if err:
                        set_control_text(lbl, err)
                        return
                    self._refresh_script_dropdown()
                    set_control_text(lbl, _("Script '%s' deleted.") % real_name)
            except Exception as exc:
                _report_script_dialog_error(dlg, exc, "Delete")

        def _on_new() -> None:
            try:
                if not self._confirm_unsaved_before_replace():
                    return
                prompted = show_new_script_dialog(ctx, doc=doc)
                if prompted is None:
                    return
                name, attach_to_document = prompted

                starter_code = '# A simple script\nresult = "Hello from Python!"\n'
                if self._store_script(
                    name,
                    starter_code,
                    attach_to_document=attach_to_document,
                    dialog_title=_("New Script"),
                    doc_success_msg=_("Script '%s' created in this document."),
                    user_success_msg=_("Script '%s' created in My Scripts."),
                ):
                    set_control_text(dlg.getControl("CodeEdit"), starter_code)
            except Exception as exc:
                _report_script_dialog_error(dlg, exc, "New script")

        def _on_cancel() -> None:
            # BtnCancel has no dlg:button-type="cancel" so VCL fires ButtonClick -> actionPerformed
            # in both modal and modeless modes. In modal mode, Esc / title-bar X still call
            # Dialog::Close -> EndDialog without firing this listener.
            log.debug("native script dialog: BtnCancel")
            if not self._confirm_unsaved_before_replace():
                return
            if self._modeless:
                self.close()
            else:
                dlg.endDialog(0)

        select_ctrl.addItemListener(CallbackListener(_on_select))
        for btn_name, handler in (
            ("BtnRun", _on_run),
            ("BtnSave", _on_save),
            ("BtnNew", _on_new),
            ("BtnSaveAs", _on_save_as),
            ("BtnDelete", _on_delete),
            ("BtnCancel", _on_cancel),
        ):
            dlg.getControl(btn_name).addActionListener(CallbackListener(handler))


def show_python_input_dialog(
    ctx: Any,
    doc: Any | None = None,
) -> tuple[bool, str | None]:
    """Show the plain-text Run Python Script dialog (modeless when configured).

    Returns (opened, failure_detail). failure_detail is set when opened is False.
    Selection and editor text come from ``last_python_script_name_*`` and the picker.
    """
    try:
        modeless = native_run_script_modeless_enabled()
        inst = NativePythonScriptDialog(
            ctx,
            initial_doc=doc,
            modeless=modeless,
        )
        detail = inst._open()
        return detail is None, detail
    except Exception as exc:
        log.exception("show_python_input_dialog failed")
        return False, exception_traceback(exc)


def _report_run_outcome(ctx: Any, lbl: Any, outcome: dict[str, Any]) -> None:
    """Update native dialog status / msgboxes after Run."""
    if not outcome.get("ok"):
        if not outcome.get("stopped"):
            msgbox(ctx, _("Execution Error"), outcome.get("message") or _("Unknown error"))
        return
    status_text = outcome.get("status_ok_text", _("Script executed successfully."))
    if outcome.get("no_output"):
        msgbox(ctx, _("Success"), status_text)
    elif outcome.get("stdout"):
        # Printed text is shown here even when the script also returned a value;
        # the value goes into the document.
        msgbox(ctx, _("Output"), outcome["stdout"])
    set_control_text(lbl, status_text)
