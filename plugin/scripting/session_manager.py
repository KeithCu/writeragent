# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Shared-kernel session ids for Calc =PY(), Writer notebooks, and menubar reset."""

from __future__ import annotations

import logging
import threading
import uuid
from typing import Any, Callable, final

from plugin.doc.text_helpers import get_document_directory
from plugin.doc.udprops import get_document_property, remove_document_property, set_document_property
from plugin.framework.config import get_config
from plugin.framework.doc_type import is_calc, is_draw, is_writer
from plugin.framework.errors import reraise_if_disposed
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.thread_guard import guard_uno, unwrap_uno
from plugin.framework.uno_context import get_desktop, iter_open_models, product_display_name
from plugin.notebook.cell_registry import has_notebook_registry, load_registry, save_registry
from plugin.scripting.session_key import (
    DOCUMENT_KINDS,
    SessionKey,
    SessionKind,
    is_unsaved_document_key,
    new_unsaved_document_key,
)

log = logging.getLogger(__name__)


def _msgbox(ctx: Any, message: str) -> None:
    """Lazy so first ``=PY()`` does not load the dialog stack."""
    from plugin.chatbot.dialogs import msgbox

    msgbox(ctx, product_display_name(ctx), message)


def _msgbox_reset_failure(ctx: Any, res: dict[str, Any], default: str) -> bool:
    """Show the shared reset error dialog. Return True when the caller must stop.

    *default* is already translated. Empty message is treated as missing.
    """
    if res.get("status") == "ok":
        return False
    msg = res.get("message") or default
    _msgbox(ctx, _("Error: {0}").format(msg))
    return True


def _call_reset_python_session(session_id: str) -> dict[str, Any]:
    """Lazy: LibrePy sidebar and document_scripts import this module for ids only."""
    from plugin.scripting.venv_worker import reset_python_session

    return reset_python_session(session_id)


def _reset_notebook_exec_count(target: Any) -> None:
    try:
        state = load_registry(target)
        if state is not None:
            state.next_execution_count = 1
            save_registry(target, state)
    except Exception:
        log.debug("notebook reset: could not reset execution counter", exc_info=True)


PYTHON_WORKBOOK_SESSION_PROP = "WriterAgentPythonSessionId"
_SESSION_MODE_KEY = "scripting.python_session_mode"


@final
class _keep_unmodified:
    """Restore ``isModified()`` after a session-property write or remove, only when it started clean.

    Adding or removing ``WriterAgentPythonSessionId`` marks the document modified.
    A file the user already edited stays dirty. A failed ``isModified()`` read counts as modified.
    Implemented as a class rather than ``@contextmanager`` so any pyuno exception unwinding
    through the ``with`` body is not rewritten by generator ``__exit__``.
    """

    _raw_doc: Any
    _was_unmodified: bool

    def __init__(self, raw_doc: Any) -> None:
        self._raw_doc = raw_doc
        self._was_unmodified = False

    def __enter__(self) -> _keep_unmodified:
        try:
            self._was_unmodified = not bool(self._raw_doc.isModified())
        except Exception:
            log.debug("session_manager: isModified failed", exc_info=True)
            self._was_unmodified = False
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        if not self._was_unmodified:
            return
        try:
            self._raw_doc.setModified(False)
        except Exception:
            log.debug("session_manager: setModified(False) failed", exc_info=True)


def python_session_mode() -> str:
    """Return ``isolated`` or ``shared`` from config (default ``isolated``)."""
    raw = str(get_config(_SESSION_MODE_KEY) or "isolated").strip().lower()
    return "shared" if raw == "shared" else "isolated"


def _doc_url(raw_doc: Any) -> str:
    """Return the stripped URL string of *raw_doc*, or empty string."""
    return (raw_doc.getURL() or "").strip()


def _enumerated_matching_models(ctx: Any, predicate: Callable[[Any], bool], *, label: str = "session_manager") -> list[Any]:
    """Open models matching *predicate*.

    Registered scratch documents (hidden helpers and research copies) never match: the user did not
    open them, so they must not be reset or make the only open document ambiguous.
    """
    # get_desktop runs before iter_open_models' own guard; a desktop that is going
    # away (createInstanceWithContext raising) means no document matches.
    try:
        desktop = get_desktop(ctx)
    except Exception:
        log.debug("session_manager: desktop unavailable", exc_info=True)
        return []
    matches: list[Any] = []
    for model in iter_open_models(desktop, strict=False, label=label):
        try:
            if predicate(model):
                matches.append(guard_uno(model))
        except Exception:
            log.debug("session_manager: predicate failed; skipping model", exc_info=True)
    return matches


def only_open_calc_document(ctx: Any) -> Any | None:
    """The only open workbook; None when none or several are open, because enumeration order is not focus."""
    matches = _enumerated_matching_models(ctx, is_calc)
    return matches[0] if len(matches) == 1 else None


def focused_calc_document(ctx: Any) -> Any | None:
    """Focused Calc document, else the only open Calc document; None when none or several are open.

    The geometric-recalc Settings listener uses it to pick the workbook to reconcile when the flag
    turns on. =PY() never comes here: it gets its document from the add-in caller argument.
    """
    # getCurrentComponent() is None headless or while focus is outside a document frame (e.g. the Settings dialog), so fall back to the only open Calc model.
    desktop = get_desktop(ctx)
    doc = desktop.getCurrentComponent() if desktop else None
    if doc is not None:
        try:
            # getCurrentComponent() returns the frame's controller or component
            # window when the frame has no model (Start Center;
            # framework/source/services/desktop.cxx Desktop::impl_getFrameComponent).
            # Neither has getCurrentController, so read it as None.
            ctrl = getattr(doc, "getCurrentController", lambda: None)()
            # Headless soffice returns None from getCurrentController(), so a
            # missing controller still counts: requiring one would skip the open
            # model.
            # A controller with no frame is an unfocused window; keep searching.
            if ctrl is None or ctrl.getFrame() is not None:
                if is_calc(doc):
                    return guard_uno(doc)
        except Exception as e:
            # A closing focused document must not fall through to the desktop
            # enumeration: that could act on a different open workbook.
            reraise_if_disposed(e, "Focused document was closed", object_type="document")
            log.debug("session_manager: focused component unusable", exc_info=True)

    return only_open_calc_document(ctx)


# Chat python_run_script pins ctx.doc for one execute. PyUNO models
# often reject weakref, so this is a strong reference and must be released
# when the call returns. The token is not a worker namespace id.
_SCRIPT_DOC_PINS: dict[str, Any] = {}
_SCRIPT_DOC_PIN_LOCK = threading.Lock()


def existing_calc_session_id(doc: Any) -> str | None:
    """``calc:`` id from a URL or stored prop. Does not mint a new prop."""
    key = document_key(doc)
    if not key:
        return None
    return SessionKey.of(SessionKind.CALC, key).wire()


def _stored_session_prop(raw_doc: Any) -> str | None:
    try:
        prop = get_document_property(raw_doc, PYTHON_WORKBOOK_SESSION_PROP)
        if prop:
            return str(prop)
    except Exception:
        log.debug("session_manager: reading session property failed", exc_info=True)
    return None


def _retire_orphaned_unsaved_session(raw_doc: Any, url: str, existing: str | None) -> None:
    if not url or not existing:
        return
    with _keep_unmodified(raw_doc):
        try:
            # Remove the property so next Save As continues to follow URL
            remove_document_property(raw_doc, PYTHON_WORKBOOK_SESSION_PROP)
            # If the session property is still present after a failed remove, skip worker reset until
            # removal actually succeeds and avoid triple resets on every lookup.
            still_present = get_document_property(raw_doc, PYTHON_WORKBOOK_SESSION_PROP)
        except Exception:
            log.debug("session_manager: removing session property failed", exc_info=True)
            return
    if still_present:
        log.debug("session_manager: session property still present after remove; skipping reset")
        return
    if not is_unsaved_document_key(existing):
        return
    try:
        for kind in DOCUMENT_KINDS:
            _call_reset_python_session(SessionKey.of(kind, existing).wire())
    except Exception:
        log.debug("session_manager: cleanup of unsaved session failed", exc_info=True)


def document_key(doc: Any) -> str | None:
    """URL or already-stored session prop. Does not create a prop."""
    raw_doc = unwrap_uno(doc)
    url = _doc_url(raw_doc)
    if url:
        return url
    return _stored_session_prop(raw_doc)


def document_key_for_reset(doc: Any) -> str | None:
    raw_doc = unwrap_uno(doc)
    url = _doc_url(raw_doc)
    existing = _stored_session_prop(raw_doc)
    _retire_orphaned_unsaved_session(raw_doc, url, existing)
    return url or existing


def mint_document_key(doc: Any) -> str:
    key = document_key_for_reset(doc)
    if key:
        return key
    raw_doc = unwrap_uno(doc)
    new_id = new_unsaved_document_key()
    with _keep_unmodified(raw_doc):
        try:
            set_document_property(raw_doc, PYTHON_WORKBOOK_SESSION_PROP, new_id)
        except Exception:
            log.debug("session_manager: writing session property failed", exc_info=True)
    # A document with no UserDefinedProperties bag keeps no key, so each call
    # mints a new one. Do not use id(raw_doc): CPython recycles ids after GC,
    # so two unsaved documents opened in sequence could share a stale worker session.
    return new_id


def calc_workbook_base_session_id(doc: Any) -> str:
    """Worker session id for shared-kernel ``=PY()`` (not the ``:init`` session)."""
    return SessionKey.of(SessionKind.CALC, mint_document_key(doc)).wire()


def calc_init_session_id(doc: Any) -> str:
    """Persistent worker session that runs the workbook init script once."""
    return SessionKey.parse(calc_workbook_base_session_id(doc)).with_init_suffix().wire()


def workbook_session_id(doc: Any | None) -> str | None:
    """Return ``calc:…`` session id when shared mode and *doc* is Calc, else ``None``.

    *doc* is the caller's document (for ``=PY()``, the add-in caller argument).
    With no doc there is no session: never guess from the front window.
    """
    if python_session_mode() != "shared" or doc is None:
        return None

    try:
        if not is_calc(doc):
            return None
        return calc_workbook_base_session_id(guard_uno(doc))
    except Exception:
        # Do not retry on the raw doc: that would read getURL off the main thread.
        log.debug("workbook_session_id: guarded calc session id lookup failed", exc_info=True)
        return None


def rps_session_id(doc: Any | None) -> str | None:
    """Document-keyed shared kernel for Run Python Script (library cache + user globals).

    Calc uses the same ``calc:…`` id as ``=PY()``. Writer/Draw use ``rps:…`` from
    the same UDProp so two Writer files do not share a namespace. Isolated mode
    returns ``None`` (in-run library cache only).
    """
    if python_session_mode() != "shared" or doc is None:
        return None
    if is_calc(doc):
        return workbook_session_id(doc)
    return SessionKey.of(SessionKind.RPS, mint_document_key(doc)).wire()


def pin_script_document(doc: Any) -> str | None:
    """Return a host-only id that :func:`document_for_script_session` resolves to *doc*.

    Chat ``python_run_script`` forwards this so ``wa.draw`` / ``wa.shape``
    bind to ``ctx.doc`` instead of the focused window. The id is not the
    worker namespace (Isolated mode still starts a fresh kernel). Call
    :func:`release_script_document` when the execute returns.
    """
    if doc is None:
        return None
    token = SessionKey.of(SessionKind.DOC, str(uuid.uuid4())).wire()
    with _SCRIPT_DOC_PIN_LOCK:
        _SCRIPT_DOC_PINS[token] = doc
    return token


def release_script_document(session_id: str | None) -> None:
    """Drop a pin from :func:`pin_script_document`. Other session ids are ignored."""
    if session_id is None:
        return
    parsed = SessionKey.parse(session_id)
    if parsed.kind is not SessionKind.DOC:
        return
    with _SCRIPT_DOC_PIN_LOCK:
        _SCRIPT_DOC_PINS.pop(session_id, None)


def document_for_script_session(ctx: Any, session_id: str | None) -> Any | None:
    """Open document whose workbook key matches *session_id*.

    ``wa.doc`` resolves the in-flight script session document, not whichever window is focused, so two open files cannot cross-wire library eval.

    ``ppt_master:{url}`` uses that same URL key. A long PPT-Master turn then
    exports into the sidebar frame's deck. ``ppt_master:active`` (no URL)
    does not match and the caller falls back to the focused document.

    ``doc:{uuid}`` is a host pin from :func:`pin_script_document` (chat
    ``python_run_script``). It returns that object and does not walk
    the desktop. A pin that was already released does not match.
    """
    if session_id is None:
        return None
    parsed = SessionKey.parse(session_id)
    if parsed.kind is SessionKind.DOC:
        with _SCRIPT_DOC_PIN_LOCK:
            pinned = _SCRIPT_DOC_PINS.get(session_id)
        if pinned is None:
            return None
        # Same main-thread wrap as the desktop enumeration path below.
        return guard_uno(pinned)

    lookup_key = parsed.document_lookup_key()
    if not lookup_key:
        return None
    # Read-only key: mint_document_key would mint a UDProp on docs
    # that have never run Python. The enumerator applies guard_uno.
    matches = _enumerated_matching_models(
        ctx,
        lambda model: document_key(model) == lookup_key,
        label="document_for_script_session",
    )
    return matches[0] if matches else None


def notebook_session_id(doc: Any | None) -> str | None:
    """Return ``notebook:…`` for a Writer document (always shared when interactive notebook is used)."""
    if doc is None or not is_writer(doc):
        return None
    return SessionKey.of(SessionKind.NOTEBOOK, mint_document_key(doc)).wire()


def ppt_master_session_id(doc: Any) -> str:
    """Return ``ppt_master:…`` session ID for an Impress presentation."""
    return SessionKey.of(SessionKind.PPT_MASTER, mint_document_key(doc)).wire()


def reset_notebook_python_session(ctx: Any, doc: Any) -> None:
    """Menubar path: reset shared Python namespace for the active Writer notebook document."""
    if not has_notebook_registry(doc):
        _msgbox(ctx, _("This Writer document has no imported notebook registry. File → Open a Jupyter notebook (.ipynb) first."))
        return

    key = document_key_for_reset(doc)
    if key is None:
        _reset_notebook_exec_count(doc)
        _msgbox(ctx, _("This notebook has no Python worker session yet. The execution counter was reset."))
        return

    res = _call_reset_python_session(SessionKey.of(SessionKind.NOTEBOOK, key).wire())
    # Restart Kernel: next In count is 1 even if the worker reset fails (timeout).
    _reset_notebook_exec_count(doc)
    if _msgbox_reset_failure(ctx, res, _("Could not reset Python session.")):
        return
    _msgbox(ctx, _("Notebook Python session reset for this document."))


def _reset_calc_python_sessions(ctx: Any, doc: Any) -> None:
    key = document_key_for_reset(doc)
    if not key:
        _msgbox(ctx, _("This spreadsheet has no Python worker session yet."))
        return

    # Lazy: document_scripts imports this module at load (cycle).
    from plugin.scripting.document_scripts import build_python_eval_init_kwargs

    # Lazy: workbook_state imports this module at load (cycle). The document's settings block is
    # read again here, on the UI thread, so a changed setting takes effect after a reset, off-main
    # cells get the new block without UNO, and the init script below re-runs under it.
    from plugin.calc.python.doc_settings import read_calc_settings
    from plugin.calc.python.workbook_state import WorkbookState

    calc_settings = read_calc_settings(ctx, doc)
    state = WorkbookState.known(doc)
    if state is not None:
        state.calc_settings = calc_settings

    base_key = SessionKey.of(SessionKind.CALC, key)
    session_id = base_key.wire()
    res = _call_reset_python_session(session_id)
    # Also reset the persistent :init session so worker state from previous init script is cleared
    res_init = _call_reset_python_session(base_key.with_init_suffix().wire())
    # Treat either the main reset or :init reset failure as failure so a broken :init does not show success or reseed stale init state.
    failed = next((r for r in (res, res_init) if r.get("status") != "ok"), None)
    if failed is not None and _msgbox_reset_failure(ctx, failed, _("Could not reset Python session.")):
        return

    # Re-seed init script immediately after reset so helper functions (e.g. def double(x): ...)
    # and init variables are re-populated in the worker for both shared and isolated sessions.
    init_kwargs = build_python_eval_init_kwargs(doc)
    if init_kwargs:
        # Lazy like _call_reset_python_session: the worker stack is heavy and ids-only importers skip it.
        from plugin.scripting.venv_worker import run_code_in_user_venv

        seed = run_code_in_user_venv(
            "None",
            session_id=session_id if python_session_mode() == "shared" else None,
            # Match =PY() recalc so workbook init code cannot invoke document tools or read stored scripts on reset.
            python_tool_domain="",
            bindings={"scoped_dir": get_document_directory(doc)},
            calc_settings=calc_settings,
            **init_kwargs,
        )
        if _msgbox_reset_failure(ctx, seed, _("Could not restore the initialization script.")):
            return

    has_init = bool(init_kwargs)
    if python_session_mode() == "shared":
        _msgbox(ctx, _("Python session reset for this workbook."))
    elif has_init:
        _msgbox(ctx, _("Initialization script and any in-memory init state were reset for this workbook. Cell variables were already isolated per cell."))
    else:
        _msgbox(ctx, _("Python session mode is Isolated (each =PY() cell uses its own variables). There is no shared cell session to reset. Add an initialization script if you need to clear expensive one-time workbook setup."))


def _reset_rps_python_session(ctx: Any, doc: Any, *, notify: bool = True) -> None:
    """Drop the Run Python Script shared executor (``rps:`` / Writer-Draw library cache)."""
    key = document_key_for_reset(doc)
    if not key:
        if notify:
            _msgbox(ctx, _("This document has no Python worker session yet."))
        return
    sid = SessionKey.of(SessionKind.RPS, key).wire()
    res = _call_reset_python_session(sid)
    if not notify:
        return
    if _msgbox_reset_failure(ctx, res, _("Could not reset Python session.")):
        return
    _msgbox(ctx, _("Python session reset for this document."))


def _reset_writer_sessions(ctx: Any, doc: Any) -> None:
    """Reset notebook session (if notebook registry present) and rps session for Writer doc."""
    if has_notebook_registry(doc):
        reset_notebook_python_session(ctx, doc)
        _reset_rps_python_session(ctx, doc, notify=False)
    else:
        _reset_rps_python_session(ctx, doc)


def reset_workbook_python_session(ctx: Any, doc: Any | None = None) -> None:
    """Menubar handler: reset notebook kernel (Writer) or shared Calc workbook session."""
    if not main.is_current():
        main.call(_reset_on_main, ctx, doc)
        return
    _reset_on_main(ctx, doc)


def _reset_on_main(ctx: Any, doc: Any | None) -> None:
    # Resetting a session on an unsaved/clean document must not mint a key
    # (WriterAgentPythonSessionId); the inner functions tell the user when
    # there is no session to reset. A focused Base, Math, or Start Center
    # window is not Writer, Draw, or Calc; falling through to desktop
    # enumeration would clear a background Calc document. Tell the user and return.
    resets = (
        (is_calc, _reset_calc_python_sessions),
        (is_writer, _reset_writer_sessions),
        (is_draw, _reset_rps_python_session),
    )
    several_open = {
        is_calc: _("Several Calc spreadsheets are open and none is focused. Switch to the spreadsheet to reset and try again."),
        is_writer: _("Several Writer documents are open and none is focused. Switch to the document to reset and try again."),
        is_draw: _("Several Draw documents are open and none is focused. Switch to the document to reset and try again."),
    }
    if doc is None:
        desktop = get_desktop(ctx)
        doc = desktop.getCurrentComponent() if desktop else None
    if doc is not None:
        for predicate, reset in resets:
            if predicate(doc):
                reset(ctx, doc)
                return
        _msgbox(ctx, _("Reset Python Session applies to Writer, Calc, and Draw documents."))
        return

    # No current component (headless): keep the open-document search.
    for predicate, reset in resets:
        matches = _enumerated_matching_models(ctx, predicate)
        if len(matches) > 1:
            _msgbox(ctx, several_open[predicate])
            return
        if len(matches) == 1:
            reset(ctx, matches[0])
            return

    _msgbox(ctx, _("Open a Writer, Calc, or Draw document and try again."))
