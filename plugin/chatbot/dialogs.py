# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Dialog utilities for LibreOffice UNO.

Provides helpers for message boxes, clipboard operations, rich dialogs
(with buttons, etc.), and XDL dialog loading.

LibrePy Settings, Run Python Script, and message boxes use this module as a
shared XDL kit — it is not the chat panel.

XDL loading rules (sidebar / extension dialogs):
- Use ``DialogProvider`` (``DialogProvider2`` fallback) + extension ``base_url`` from
  ``PackageInformationProvider`` (see ``load_writeragent_dialog``). **Never** ``vnd.sun.star.script:…?location=application``
  with sidebar components — that path deadlocks.
- Multi-page dialogs: ``dlg:page`` on controls + ``dlg.getModel().Step``;
  ``tabpagecontainer`` / ``tabpage`` fail silently.
- ListBox/ComboBox: set ``StringItemList``, not only ``.Text``.
- Tab listeners: subclass ``BaseActionListener`` (see
  ``TabListener`` in this module). Use AppFont for geometry; explicit layout.

Usage from modules::

    from plugin.chatbot.dialogs import msgbox, copy_to_clipboard
    from plugin.framework.i18n import _
    from plugin.framework.uno_context import get_ctx

    msgbox(get_ctx(), _("Title"), _("Hello world"))

Callers translate catalog titles and messages with ``_()`` before calling a
helper here; the helpers show both strings as given. Runtime text (exception
text, tracebacks, file names) and brand names such as "WriterAgent" never go
through ``_()``.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Callable, Sequence
import uno
import unohelper
from com.sun.star.datatransfer import DataFlavor, XTransferable
from plugin.framework.uno_listeners import BaseActionListener, BaseTopWindowListener

if TYPE_CHECKING:
    from com.sun.star.awt import ActionEvent
from plugin.framework.errors import best_effort, is_disposal, suppress_disposed
from plugin.framework.log_redaction import redact_urls_in_text
from plugin.framework.logging import set_waiting_for_user
from plugin.framework.uno_context import (
    get_ctx,
    get_desktop,
    get_extension_url,
    get_extension_path,
    product_display_name,
    resolve_package_extension_id,
)
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.framework.i18n import _

log = logging.getLogger(__name__)


# ── Simple message box ──────────────────────────────────────────────

# com.sun.star.awt.MessageBoxType / MessageBoxButtons / MessageBoxResults values.
_BOX_QUERYBOX = 4
_BOX_BUTTONS_YES_NO = 3
_BOX_BUTTONS_YES_NO_CANCEL = 4
_BOX_RESULT_OK = 1
_BOX_RESULT_YES = 2
_BOX_RESULT_NO = 3


def _frame_container(ctx: Any, frame: Any = None) -> tuple[Any, Any]:
    if frame is None:
        frame = get_desktop(ctx).getCurrentFrame()
    if frame is None:
        return None, None
    return frame, frame.getContainerWindow()


def _execute_message_box(
    ctx: Any,
    window: Any,
    box_type: int,
    buttons: int,
    title: str,
    message: str,
) -> int:
    smgr = ctx.getServiceManager()
    toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", ctx)
    box = toolkit.createMessageBox(window, box_type, buttons, title, message)
    try:
        return box.execute()
    finally:
        best_effort(box.dispose, "message box dispose failed")


def msgbox(
    ctx: Any,
    title: str,
    message: str,
    *,
    box_type: int = 1,
    parent_window: Any | None = None,
) -> None:
    """Show a message box.

    Args:
        box_type: LO message box type (1=INFO, 2=WARNING, 3=ERROR, 4=QUERY).
        parent_window: When not None, that object is the createMessageBox parent
            and get_desktop is not called; None keeps the current frame lookup.

    *title* and *message* are shown as given: callers translate catalog strings.
    Runtime text (tracebacks, exception text) through ``_()`` breaks the
    DEAL_MAX_MSGID contract.
    """
    # Status and Test Tunnel messages hold the public MCP URL, which is a credential.
    logged = redact_urls_in_text(message)
    if not ctx:
        log.info("MSGBOX (no ctx) - %s: %s", title, logged)
        return
    try:
        # A dialog inside execute() passes its peer. The frame container
        # window sits under that modal dialog, so a validation box parented
        # there can open behind it. None keeps the frame lookup.
        window = parent_window
        if window is None:
            frame, window = _frame_container(ctx)
            if frame is None:
                log.info("MSGBOX (no frame) - %s: %s", title, logged)
                return
        log.debug("msgbox execute start title=%s", title)
        _execute_message_box(ctx, window, box_type, 1, title, message)
        process_events_to_idle(ctx)
        log.debug("msgbox execute done title=%s", title)
    except Exception:
        log.exception("MSGBOX fallback - %s: %s", title, logged)


def show_approval_dialog(ctx: Any, description: str, tool_name: str = "", parent_frame: Any = None) -> bool:
    """Show HITL approval dialog: description + Approve (Yes) / Reject (No). Runs on main thread.
    Returns True if user chose Approve, False if Reject or on error.

    If ``parent_frame`` is set (e.g. sidebar ``XFrame``), it is used as the dialog parent so the
    box is anchored correctly when ``getCurrentFrame()`` is wrong (e.g. focus in sidebar).
    """
    if not ctx:
        log.warning("show_approval_dialog: no ctx")
        return False
    try:
        frame, window = _frame_container(ctx, parent_frame)
        if frame is None:
            log.warning("show_approval_dialog: no frame (parent_frame=%r, getCurrentFrame=None)", parent_frame)
            return False
        if window is None:
            log.warning("show_approval_dialog: frame has no container window")
            return False
        title = _("Agent requests approval")
        message = (description or _("Proceed with this action?")) + ("\n\n" + _("Tool: %s") % tool_name if tool_name else "")
        log.debug("show_approval_dialog: tool_name=%s parent_frame=%s", tool_name, parent_frame is not None)
        # Yes approves and No rejects. The agent-backend modal also parks the turn waiting on the user.
        set_waiting_for_user(True)
        try:
            result = _execute_message_box(ctx, window, _BOX_QUERYBOX, _BOX_BUTTONS_YES_NO, title, message)
        finally:
            set_waiting_for_user(False)
        return result in (_BOX_RESULT_OK, _BOX_RESULT_YES)
    except Exception:
        log.exception("Approval dialog failed")
        return False


def ask_yes_no(ctx: Any, title: str, message: str) -> bool:
    """Show a Yes/No query box. Returns True only when the user chooses Yes.

    With no current frame window, or when the box fails, the answer is False
    so the caller leaves the current state as it is.
    """
    if not ctx:
        return False
    try:
        _frame, window = _frame_container(ctx)
        if window is None:
            return False
        result = _execute_message_box(ctx, window, _BOX_QUERYBOX, _BOX_BUTTONS_YES_NO, title, message)
        return result in (_BOX_RESULT_OK, _BOX_RESULT_YES)
    except Exception:
        log.exception("Yes/No dialog failed")
        return False


def ask_save_discard_cancel(ctx: Any, *, title: str, message: str, log_label: str) -> str:
    """Ask Save / Don't save / Cancel. Returns ``save``, ``discard``, or ``cancel``.

    Yes means save and No means discard. With no current frame window, or when
    the box fails, the answer is ``cancel`` so the caller keeps its buffer.
    """
    try:
        _frame, window = _frame_container(ctx)
        if window is None:
            return "cancel"
        result = _execute_message_box(ctx, window, _BOX_QUERYBOX, _BOX_BUTTONS_YES_NO_CANCEL, title, message)
        if result == _BOX_RESULT_YES:
            return "save"
        if result == _BOX_RESULT_NO:
            return "discard"
        # Cancel (MessageBoxResults CANCEL = 0), closing the box, or any other result keeps the buffer as it is.
        return "cancel"
    except Exception:
        log.exception("%s failed", log_label)
        return "cancel"


def confirm_unsaved_script_edit(
    ctx: Any,
    label: str,
    *,
    log_label: str = "confirm_unsaved_script_edit",
) -> str:
    """Ask Save / Don't save / Cancel for an unsaved script or editor buffer."""
    title = product_display_name(ctx)
    where = label.strip() or _("this editor")
    message = _(
        "Save changes to {0}?\n\nYes saves them before switching. No discards them. Cancel keeps the current editor."
    ).format(where)
    return ask_save_discard_cancel(ctx, title=title, message=message, log_label=log_label)


def run_dialog_with_listeners(dlg: Any, ok_listener: Any, cancel_listener: Any) -> None:
    dlg.getControl("BtnOK").addActionListener(ok_listener)
    dlg.getControl("BtnCancel").addActionListener(cancel_listener)

    dlg.execute()
    dlg.dispose()


def _run_text_dialog(
    ctx: Any,
    xdl_name: str,
    edit_name: str,
    *,
    prepare: Callable[[Any], None],
    log_label: str,
) -> str | None:
    if not ctx:
        log.warning("%s: no ctx", log_label)
        return None
    try:
        dlg = load_writeragent_dialog(xdl_name, ctx)
        if dlg is None:
            return None

        try:
            prepare(dlg)
        except Exception:
            best_effort(dlg.dispose, "dispose after prepare failed")
            raise

        _outcome: str | None = None

        class _OkListener(BaseActionListener):
            def actionPerformed(self, rEvent: ActionEvent) -> None:
                nonlocal _outcome
                _outcome = (dlg.getControl(edit_name).getModel().Text or "").strip()
                dlg.endDialog(1)

        run_dialog_with_listeners(dlg, _OkListener(), DismissDialogListener(dlg, 0))
        return _outcome
    except Exception:
        log.exception("%s failed", log_label)
        return None


def show_web_search_query_edit_dialog(ctx: Any, initial_text: str) -> str | None:
    """Modal multiline edit for a web-search query before DuckDuckGo runs.

    Returns the edited text (stripped) if the user clicks OK, or ``None`` if Cancel/close/error.
    """
    def _prepare(dlg: Any) -> None:
        dlg.getControl("QueryEdit").setText(initial_text or "")

    return _run_text_dialog(
        ctx,
        "WebSearchQueryEditDialog",
        "QueryEdit",
        prepare=_prepare,
        log_label="show_web_search_query_edit_dialog",
    )


def show_text_input_dialog(ctx: Any, message: str, title: str = "", default: str = "") -> str | None:
    """Modal single-line text input (no LLM / prompt controls).

    Used for short names (e.g. Save Script As). Returns stripped text on OK, ``None`` on Cancel.
    *message* and *title* are shown as given: callers translate catalog strings.
    """
    def _prepare(dlg: Any) -> None:
        if title:
            dlg.getModel().Title = title
        dlg.getControl("PromptLbl").getModel().Label = message
        edit = dlg.getControl("TextEdit")
        edit.setText(default or "")
        edit.setFocus()

    return _run_text_dialog(
        ctx,
        "ShortTextInputDialog",
        "TextEdit",
        prepare=_prepare,
        log_label="show_text_input_dialog",
    )


# ── Clipboard ────────────────────────────────────────────────────────


class _TextTransferable(unohelper.Base, XTransferable):
    """UNO ``XTransferable`` carrying a plain UTF-16 string on the instance."""

    _text: str

    def __init__(self, txt: str) -> None:
        super().__init__()
        self._text = txt

    def getTransferData(self, aFlavor: DataFlavor) -> Any:
        del aFlavor
        return self._text

    def getTransferDataFlavors(self) -> tuple[Any, ...]:
        f = DataFlavor()
        f.MimeType = "text/plain;charset=utf-16"
        f.HumanPresentableName = "Unicode Text"
        f.DataType = uno.getTypeByName("string")
        return (f,)

    def isDataFlavorSupported(self, aFlavor: DataFlavor) -> bool:
        return "text/plain" in aFlavor.MimeType


def copy_to_clipboard(ctx: Any, text: str) -> bool:
    """Copy text to system clipboard via LO API. Returns True on success."""
    if not ctx:
        return False
    try:
        smgr = ctx.ServiceManager
        clip = smgr.createInstanceWithContext("com.sun.star.datatransfer.clipboard.SystemClipboard", ctx)
        clip.setContents(_TextTransferable(text), None)
        log.info("Copied to clipboard (%d chars)", len(text))
        return True
    except Exception:
        log.exception("Clipboard copy failed")
        return False


class CopyListener(BaseActionListener):
    """Copy button shared by msgbox_with_report and the MCP URL dialog.

    actionPerformed is already wrapped by BaseActionListener._catch_and_log,
    so a missing CopyBtn is logged at the listener boundary.
    """

    _dlg: Any
    _ctx: Any
    _text: str

    def __init__(self, dialog: Any, context: Any, text: str) -> None:
        self._dlg = dialog
        self._ctx = context
        self._text = text

    def on_action_performed(self, rEvent: Any) -> None:
        if copy_to_clipboard(self._ctx, self._text):
            self._dlg.getModel().getByName("CopyBtn").Label = _("Copied!")


class DismissDialogListener(BaseActionListener):
    """Dismiss a dialog with a status code."""

    _dlg: Any
    _status: int

    def __init__(self, dialog: Any, status: int = 1) -> None:
        super().__init__()
        self._dlg = dialog
        self._status = status

    def actionPerformed(self, rEvent: ActionEvent) -> None:
        self._dlg.endDialog(self._status)


class ModelessWindowClosingListener(BaseTopWindowListener):
    """Route ``windowClosing`` on a modeless dialog to ``owner.close(toolkit_teardown=True)``."""

    _owner: Any

    def __init__(self, owner: Any) -> None:
        super().__init__()
        self._owner = owner

    def on_window_closing(self, rEvent: Any) -> None:
        self._owner.close(toolkit_teardown=True)


def close_modeless_dialog(dlg: Any | None, *, toolkit_teardown: bool = False, log_label: str = "dialog") -> None:
    """Hide a modeless UNO dialog, and dispose it unless closing from ``windowClosing``.

    ``Dialog::Close`` (``vcl/source/window/dialog.cxx:Dialog::Close``) notifies
    ``windowClosing`` and leaves a toolkit-created modeless dialog alive.
    Disposing it inside that callback crashes soffice, and so does a dispose
    posted from it through ``AsyncCallback``. So the ``windowClosing`` path only
    hides; the explicit Close/OK path hides and disposes once.

    Callers null their own dialog reference first so a re-entrant ``close()``
    sees ``None``.
    """
    if dlg is None:
        return
    with suppress_disposed(f"{log_label}: hide", logger=log):
        dlg.setVisible(False)
    if toolkit_teardown:
        return
    with suppress_disposed(f"{log_label}: dispose", logger=log):
        dlg.dispose()


def msgbox_with_report(ctx: Any, title: str, message: str, *, reportable: bool = False, report_title: str = "", report_extra: str = "") -> None:
    """Show a message box; when ``reportable``, offer Copy URL and Report bug buttons.

    *title* and *message* are shown as given: callers translate catalog strings.
    """
    if not reportable:
        msgbox(ctx, title, message, box_type=3)
        return
    if not ctx:
        log.info("MSGBOX_REPORT (no ctx) - %s: %s", title, redact_urls_in_text(message))
        return
    try:
        # Lazy: LibreHarper bundle boundary (bug_report is omitted in LibreHarper).
        from plugin.chatbot.bug_report import build_github_issue_url, open_url_in_browser

        dlg = load_writeragent_dialog("ErrorReportDialog", ctx)
        if dlg is None:
            msgbox(ctx, title, message, box_type=3)
            return

        issue_title = (report_title or title or "").strip()
        msg = (message or "").strip()
        rep = (report_extra or "").strip()
        extra = "\n\n".join(dict.fromkeys(filter(None, (msg, rep))))
        report_url = build_github_issue_url(title=issue_title, extra_body=extra, ctx=ctx)

        if title:
            dlg.getModel().Title = title

        msg_ctrl = dlg.getControl("Msg")
        msg_ctrl.getModel().Label = message

        copy_btn = dlg.getControl("CopyBtn")
        copy_btn.getModel().Label = _("Copy URL")
        copy_btn.addActionListener(CopyListener(dlg, ctx, report_url))

        class _ReportListener(BaseActionListener):
            _ctx: Any
            _url: str

            def __init__(self, context: Any, url: str) -> None:
                self._ctx = context
                self._url = url

            def on_action_performed(self, rEvent: Any) -> None:
                open_url_in_browser(self._ctx, self._url)

        report_btn = dlg.getControl("ReportBtn")
        report_btn.getModel().Label = _("Report bug...")
        report_btn.addActionListener(_ReportListener(ctx, report_url))

        ok_btn = dlg.getControl("OKBtn")
        ok_btn.addActionListener(DismissDialogListener(dlg))

        dlg.execute()
        dlg.dispose()
    except Exception:
        log.exception("Report dialog error")
        msgbox(ctx, title, message, box_type=3)


# ── XDL dialog loading ──────────────────────────────────────────────


_TRANSLATE_CONTROL_TYPES: dict[str, tuple[str, ...]] = {
    "Dialog": ("Title",),
    "FixedText": ("Text", "Label"),
    "Button": ("Label",),
    "CheckBox": ("Label",),
    "RadioButton": ("Label",),
    "ListBox": ("StringItemList",),
    "ComboBox": ("StringItemList",),
    "GroupBox": ("Label",),
    "FixedLine": ("Label",),
}


def _xcc(ctrl: Any) -> Any:
    """Return ``XControlContainer`` for ``ctrl``, or None.

    Passing the imported ``XControlContainer`` class raises "Couldn't convert
    ... to a UNO type", so the type comes from ``uno.getTypeByName``. A missing
    interface returns None and does not raise.
    """
    return ctrl.queryInterface(uno.getTypeByName("com.sun.star.awt.XControlContainer"))


def _uno_impl_to_control_type(impl_name: str) -> str:
    """Map ``stardiv.Toolkit.UnoButtonControl``-style names to ``control_types`` keys.

    VCL uses ``Uno`` + ``FixedText``/``Button``/… + ``Control``, not ``UnoControl``
    + ``Button``, so a strip that matched only a ``UnoControl`` prefix would miss them.
    """
    seg = impl_name.split(".")[-1]
    if seg.startswith("Uno") and seg.endswith("Control") and len(seg) > 10:
        return seg[3:-7]
    if seg.startswith("UnoControl"):
        return seg[10:]
    return seg


def dialog_model_element_names(dlg: Any) -> tuple[str, ...]:
    """Return control name strings from the dialog model (``ElementNames``), or ``()``."""
    return tuple(getattr(dlg.getModel(), "ElementNames", None) or ())


def translate_dialog(dlg: Any) -> None:
    """Translate all controls in a dialog at runtime.

    Walks the full control tree. XDL dialogs typically wrap fields in a
    bulletinboard child; only iterating top-level ``getControls()`` misses
    every label inside the container. ``HelpText`` is translated on every
    control model, not only types that have a caption property.
    """
    _xcc_root = _xcc(dlg)
    root_child_count = len(_xcc_root.getControls()) if _xcc_root is not None else 0

    def translate_one(ctrl: Any) -> None:
        try:
            impl_name = ctrl.getImplementationName()
            short_type = _uno_impl_to_control_type(impl_name)
            model = ctrl.getModel() if hasattr(ctrl, "getModel") else None

            for prop in _TRANSLATE_CONTROL_TYPES.get(short_type, ()) + ("HelpText",):
                if prop == "StringItemList":
                    # ListBox often exposes getStringItemList on the view; ComboBox
                    # typically only has StringItemList on the model.
                    if hasattr(ctrl, "getStringItemList"):
                        getter, setter = ctrl.getStringItemList, ctrl.setStringItemList
                    elif model is not None:
                        getter, setter = (lambda: getattr(model, "StringItemList", None)), (lambda val: setattr(model, "StringItemList", val))
                    else:
                        getter = setter = None
                    if getter and setter:
                        items = getter()
                        if items:
                            setter(tuple(_(item) if item else "" for item in items))
                else:
                    if hasattr(model, prop):
                        current = getattr(model, prop)
                        if current:
                            setattr(model, prop, _(current))

            xcc = _xcc(ctrl)
            if xcc:
                for child in xcc.getControls():
                    translate_one(child)
        except Exception as e:
            log.debug("Failed to inspect control for translation: %s", e)

    translate_one(dlg)

    # ContainerWindow + XDL: root is often ``UnoDialogControl``, which does not
    # implement ``XControlContainer``, so ``getControls()`` is never reached.
    # Fall back to dialog model ``ElementNames`` + ``getControl(name)``.
    if root_child_count == 0 and hasattr(dlg, "getControl") and hasattr(dlg, "getModel"):
        names = dialog_model_element_names(dlg)
        for nm in names:
            c = dlg.getControl(nm)
            if c:
                translate_one(c)


def format_exception_detail(exc: BaseException, *, _depth: int = 0) -> str:
    """Best-effort printable detail for Python and UNO exceptions (incl. nested Target/Context)."""
    if _depth > 4:
        return f"{type(exc).__name__}: (nested detail truncated)"

    name = getattr(exc, "uno_type_name", None) or type(exc).__name__
    text = str(exc).strip()
    head = f"{name}: {text}" if text else name
    lines = [head]

    for attr in ("Message", "Name", "ArgumentName", "ArgumentPosition", "SQLError"):
        if not hasattr(exc, attr):
            continue
        try:
            val = getattr(exc, attr)
        except Exception as attr_exc:
            log.debug("format_exception_detail: %s unreadable (%s)", attr, type(attr_exc).__name__)
            continue
        if val is None or val == "":
            continue
        lines.append(f"  {attr}={val!r}")

    nested_context = _nested_exception_object(getattr(exc, "Context", None))
    nested_target = _nested_exception_object(getattr(exc, "Target", None))
    if nested_target is nested_context:
        nested_target = None

    if nested_context is not None:
        lines.append("  Context:")
        for nested_line in format_exception_detail(nested_context, _depth=_depth + 1).splitlines():
            lines.append(f"    {nested_line}")
    if nested_target is not None:
        lines.append("  Target:")
        for nested_line in format_exception_detail(nested_target, _depth=_depth + 1).splitlines():
            lines.append(f"    {nested_line}")

    return "\n".join(lines)


def _nested_exception_object(val: Any) -> BaseException | None:
    """Return a value suitable for recursive format_exception_detail (Python or pyuno UNO exceptions)."""
    if val is None:
        return None
    if isinstance(val, BaseException):
        return val
    text = str(val).strip()
    if text:
        return RuntimeError(text)
    return None


def _collect_xdl_load_diagnostics(ctx: Any, dialog_url: str, dialog_name: str) -> str:
    """Gather extension URL/path and on-disk XDL probes for failure reports."""
    lines = [
        f"dialog: {dialog_name}",
        f"url: {dialog_url}",
    ]
    try:
        ext_id = resolve_package_extension_id(ctx)
        lines.append(f"extension_id: {ext_id}")
        lines.append(f"extension_base_url: {get_extension_url(ctx, ext_id)}")
        ext_path = get_extension_path(ctx, ext_id)
        lines.append(f"extension_path: {ext_path or '(empty)'}")
    except Exception as exc:
        lines.append(f"extension_probe: {format_exception_detail(exc)}")

    if dialog_url.startswith("file://"):
        try:
            sys_path = uno.fileUrlToSystemPath(dialog_url)
            lines.append(f"xdl_system_path: {sys_path}")
            if os.path.isfile(sys_path):
                lines.append(f"xdl_file_exists: yes ({os.path.getsize(sys_path)} bytes)")
            else:
                lines.append("xdl_file_exists: no")
                parent = os.path.dirname(sys_path)
                if os.path.isdir(parent):
                    try:
                        siblings = sorted(os.listdir(parent))
                        preview = ", ".join(siblings[:25])
                        if len(siblings) > 25:
                            preview += f", ... (+{len(siblings) - 25} more)"
                        lines.append(f"xdl_dir_listing: {preview}")
                    except OSError as list_exc:
                        lines.append(f"xdl_dir_listing_error: {format_exception_detail(list_exc)}")
        except Exception as exc:
            lines.append(f"xdl_path_probe: {format_exception_detail(exc)}")

    return "\n".join(lines)


def _create_xdl_dialog(smgr: Any, ctx: Any, dialog_url: str) -> tuple[Any | None, str | None]:
    """Load an XDL dialog URL; prefer DialogProvider (Linux), fall back to DialogProvider2."""
    attempt_lines: list[str] = []
    for service in ("com.sun.star.awt.DialogProvider", "com.sun.star.awt.DialogProvider2"):
        try:
            dp = smgr.createInstanceWithContext(service, ctx)
            if dp is None:
                attempt_lines.append(f"{service}: createInstanceWithContext returned None")
                continue
            dlg = dp.createDialog(dialog_url)
            if dlg is not None:
                return dlg, None
            attempt_lines.append(f"{service}: createDialog returned None")
        except Exception as exc:
            detail = format_exception_detail(exc)
            attempt_lines.append(f"{service}: {detail}")
            log.warning("createDialog via %s failed for %s:\n%s", service, dialog_url, detail)

    provider_failure = "\n".join(attempt_lines)
    log.warning("Failed to load XDL dialog %s:\n%s", dialog_url, provider_failure)
    return None, provider_failure


def load_writeragent_dialog_detail(dialog_name: str, ctx: Any | None = None) -> tuple[Any | None, str | None]:
    """Load an XDL dialog from Dialogs/; return (dialog, failure_detail)."""
    if ctx is None:
        ctx = get_ctx()
    assert ctx is not None
    smgr = ctx.getServiceManager()
    assert smgr is not None

    base = get_extension_url(ctx)
    url = base + "/Dialogs/" + dialog_name + ".xdl"
    dlg, provider_failure = _create_xdl_dialog(smgr, ctx, url)
    if dlg:
        translate_dialog(dlg)
        return dlg, None

    diagnostics = _collect_xdl_load_diagnostics(ctx, url, dialog_name)
    combined = f"{diagnostics}\n\n--- DialogProvider ---\n{provider_failure}"
    return None, combined


def load_writeragent_dialog(dialog_name: str, ctx: Any = None) -> Any:
    """Load an XDL dialog from the Dialogs/ directory."""
    dlg, _detail = load_writeragent_dialog_detail(dialog_name, ctx=ctx)
    return dlg


def get_optional(root_window: Any, name: str) -> Any:
    """Return control by name or None if missing. Use for optional XDL controls.

    Useful for backward-compatible dialogs where controls may not exist in all versions.
    """
    try:
        return root_window.getControl(name)
    except Exception as e:
        # Expected exception from UNO when an element is not found,
        # but catch Exception broadly since LibreOffice Python bridges
        # raise varying error types across platforms when missing names.
        # A disposed window is not a missing control name. Callers that must
        # ignore teardown already use suppress_disposed. A bare RuntimeException
        # stays "missing": some bridges use that for an unknown control id.
        if is_disposal(e):
            log.warning("get_optional %s error: control disposed %s", name, e)
            raise
        log.debug("get_optional %s error: %s", name, e)
        return None


def is_checkbox_control(ctrl: Any) -> bool:
    """Return True if the control is a checkbox (UnoControlCheckBox or has State/setState).

    Handles LibreOffice checkbox quirks: checks service type, control methods, and model properties.
    """
    if not ctrl:
        return False
    def _check() -> bool:
        if ctrl.supportsService("com.sun.star.awt.UnoControlCheckBox"):
            return True
        if hasattr(ctrl, "setState") or hasattr(ctrl, "getState"):
            return True
        return hasattr(ctrl.getModel(), "State")
    return bool(best_effort(_check, "is_checkbox_control exception", default=False))


def set_prop(obj: Any, name: str, value: Any) -> bool:
    """Safely set a property on a UNO object or model via setattr or setPropertyValue."""
    if obj is None:
        return False
    try:
        setattr(obj, name, value)
        return True
    except Exception:  # noqa: S110 - setattr failed; probe setPropertyValue
        pass
    if hasattr(obj, "setPropertyValue"):
        try:
            obj.setPropertyValue(name, value)
            return True
        except Exception:  # noqa: S110 - setPropertyValue failed on UNO object
            pass
    return False


def set_combo_items(ctrl: Any, items: Sequence[str], selected: str = "") -> None:
    """Populate a UNO ComboBox or ListBox with items and optionally set selected text."""
    if not ctrl:
        return
    labels = tuple(items)
    # Real UNO ComboBox and ListBox controls expose removeItems and addItems via XComboBox / XListBox.
    count = ctrl.getItemCount()
    if count:
        ctrl.removeItems(0, count)
    if labels:
        ctrl.addItems(labels, 0)

    if selected:
        set_control_text(ctrl, selected)
    elif ctrl.getItemCount() == 0 and hasattr(ctrl, "setText"):
        ctrl.setText("")


def _set_control_prop(ctrl: Any, value: bool | int, method_name: str, prop_name: str, log_label: str) -> None:
    if not ctrl:
        return
    def _apply() -> None:
        if hasattr(ctrl, method_name):
            getattr(ctrl, method_name)(value)
        elif hasattr(ctrl, "getModel") and hasattr(ctrl.getModel(), prop_name):
            setattr(ctrl.getModel(), prop_name, value)
    best_effort(_apply, f"{log_label} exception")


def set_control_enabled(ctrl: Any, enabled: bool) -> None:
    """Safely set the enabled state of a control or its model.
    Logs instead of crashing if the capability is missing."""
    _set_control_prop(ctrl, enabled, "setEnable", "Enabled", "set_control_enabled")


def set_model_enabled(control: Any, enabled: bool, why: str) -> None:
    """Set ``Enabled`` on the control's model; a disposed control is logged under *why*.

    Unlike ``set_control_enabled`` this writes only the model property and skips a
    control with no model.
    """
    if not control:
        return
    with suppress_disposed(why, logger=log):
        model = control.getModel()
        if model:
            model.Enabled = enabled


def set_control_visible(ctrl: Any, visible: bool) -> None:
    """Safely set the visibility state of a control or its model.
    Logs instead of crashing if the capability is missing."""
    _set_control_prop(ctrl, visible, "setVisible", "Visible", "set_control_visible")


def get_control_text(ctrl: Any, default: str = "") -> str:
    """Safely get the text of a control.
    Returns default if missing or on error."""
    if not ctrl:
        return default
    def _get() -> str:
        if hasattr(ctrl, "getText"):
            return str(ctrl.getText())
        if hasattr(ctrl, "getModel") and hasattr(ctrl.getModel(), "Text"):
            return str(ctrl.getModel().Text)
        return default
    return best_effort(_get, "get_control_text exception", default=default)


def query_text(ctrl: Any) -> str:
    """Return trimmed text of a chat query control."""
    return get_control_text(ctrl).strip()


def set_control_text(ctrl: Any, text: str) -> None:
    """Safely set the text of a control.
    Logs instead of crashing if the capability is missing.

    For FixedText, some LibreOffice builds render ``model.Text`` and others ``model.Label``;
    set both when present so labels (e.g. chat ``backend_indicator``) update visibly.
    """
    if not ctrl:
        return
    def _set() -> None:
        if hasattr(ctrl, "setText"):
            ctrl.setText(text)
        model = ctrl.getModel() if hasattr(ctrl, "getModel") else None
        if model is not None:
            if hasattr(model, "Text"):
                model.Text = text
            if hasattr(model, "Label"):
                model.Label = text
    best_effort(_set, "set_control_text exception")


def get_checkbox_state(ctrl: Any) -> int:
    """Return checkbox state 0 or 1. Prefer control getState(), else model.State.

    Handles both control-level getState() and model-level State property.
    """
    if not ctrl:
        return 0
    def _get() -> int:
        if hasattr(ctrl, "getState"):
            return int(ctrl.getState())
        if hasattr(ctrl.getModel(), "State"):
            return int(ctrl.getModel().State)
        return 0
    return best_effort(_get, "get_checkbox_state exception", default=0)


def set_checkbox_state(ctrl: Any, value: int) -> None:
    """Set checkbox state to 0 or 1. Prefer control setState(), else model.State.

    Handles both control-level setState() and model-level State property.
    """
    _set_control_prop(ctrl, value, "setState", "State", "set_checkbox_state")


class TabListener(BaseActionListener):
    """Listener for tab buttons in multi-page XDL dialogs.

    Usage: dlg.getControl("btn_tab_name").addActionListener(TabListener(dlg, page_number))

    The XDL dialog must use dlg:page attributes on controls, and the dialog's Step
    property controls which page is visible.
    """

    _dlg: Any
    _page: int

    def __init__(self, dialog: Any, page: int) -> None:
        self._dlg = dialog
        self._page = page

    def on_action_performed(self, rEvent: Any) -> None:
        """Switch to the specified page when button is clicked."""
        self._dlg.getModel().Step = self._page
