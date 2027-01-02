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
# Chat with Document - Sidebar Panel implementation
# Follows the working pattern from LibreOffice's Python ToolPanel example:
# XUIElement wrapper creates panel in getRealInterface() via ContainerWindowProvider + XDL.
# This module owns UNO/XDL wiring only. Chat document context is built on ChatSession
# (mode switch) and send_handlers / tool_loop (each send) — not here.

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from weakref import WeakSet
import hashlib
import re
import uuid
import uno
import unohelper

from com.sun.star.lang import IllegalArgumentException
from com.sun.star.container import NoSuchElementException

# Ensure the extension's install directory is on sys.path so that normal
# "import plugin.xxx" statements work when LibreOffice loads this module.
# See plugin/framework/uno_bootstrap.py for the centralized implementation
# and rationale (centralized here; do not duplicate path bootstrap).

# Minimal stdlib-only bootstrap (must run before the "from plugin..." import below)
# because unopkg writeRegistryInfo loads this file before the OXT root is on sys.path.
_this = os.path.abspath(__file__)
for __ in range(3):  # plugin/chatbot/panel_factory.py → plugin/chatbot/ → plugin/ → extension root
    _this = os.path.dirname(_this)
if _this not in sys.path:
    sys.path.insert(0, _this)

from plugin.framework.uno_bootstrap import ensure_plugin_on_path

ensure_plugin_on_path(__file__, levels_up=3, also_add_contrib=True)

from plugin.framework.logging import start_watchdog_thread, init_logging
from plugin.framework.menu_icon_dpi import (
    apply_deck_icons,
    STOCK_ICON_PLAY,
    STOCK_ICON_SEARCH,
    STOCK_ICON_SETTINGS,
    menu_icon_asset_url,
    menu_icon_filename,
)
from plugin.chatbot.dialogs import get_optional as get_optional_control, set_control_text, set_control_enabled, set_control_visible
from plugin.framework.queue_executor import main
from plugin.framework.uno_context import (
    get_extension_path,
    get_extension_url,
    property_arg,
    get_document_from_frame,
    get_runtime_uid,
    document_id_for_frame,
)
from plugin.chatbot.panel_wiring import wire_chatpanel_controls
from plugin.chatbot.rich_text_control import debug_env_active, log_rich_scroll
from plugin.framework.url_utils import normalize_endpoint_url

# debug-only: omitted in release.
_LIVE_CHAT_PANELS: WeakSet[Any] = WeakSet()


def register_debug_live_panel(element: Any) -> None:
    """debug-only: omitted in release. Track a wired ChatPanelElement for mock-LLM tests."""
    _LIVE_CHAT_PANELS.add(element)


def _bind_close_hook(session: Any, panel: Any, send_listener: Any, query_control: Any) -> None:
    """Closing the document window tears down this sidebar's turn.

    FrameSession.dispose only removes listeners. This hook also stops the
    in-flight stream, so it neither paints into the dead window nor saves the
    reply, and releases the LLM lane so other documents can send.
    """

    def on_frame_close() -> None:
        if getattr(session, "panel", None) is panel:
            from plugin.chatbot.tool_loop_actions import current_turn

            turn = current_turn(send_listener)
            if turn is not None:
                turn.closed_by_document = True
            release_live_sidebar(panel, query_control)

    # Kept on the panel so FrameSession.release_panel can drop it (no leaked
    # closures holding old panels across sidebar rebuilds).
    old_hook = getattr(panel, "_frame_close_hook", None)
    if old_hook is not None:
        session.remove_close_hook(old_hook)
    panel._frame_close_hook = on_frame_close
    session.add_close_hook(on_frame_close)


def unregister_debug_live_panel(element: Any) -> None:
    """debug-only: omitted in release."""
    _LIVE_CHAT_PANELS.discard(element)


def release_live_sidebar(panel: Any, query_control: Any = None) -> None:
    """Drop this sidebar from the uid map and the focus pin, then cancel send.

    The uid stored at register time is the slot this panel owns. Looking
    the document up on the frame again and popping that uid unconditionally
    drops the other window of the same model. Clearing the focus pin also
    drops it when another sidebar owns it.
    """
    if panel._released:
        return
    panel._released = True
    unregister_debug_live_panel(panel)
    try:
        from plugin.doc.live_panels import unregister_live_panel

        uid = panel._live_panel_uid
        if uid:
            unregister_live_panel(uid, panel)
    except Exception as exc:
        log.debug("live panel unregister on dispose: %s", exc)
    try:
        listener = panel.send_listener
        if listener:
            listener.disposing(None)
    except Exception as exc:
        log.info("send_listener.disposing raised from sidebar release: %s", exc)
    with suppress_disposed("frame session release on dispose", logger=log):
        session = panel.frame_session
        if session is not None:
            session.release_panel(panel, query_control)


def iter_debug_live_chat_panels() -> list[Any]:
    """debug-only: omitted in release."""
    if not debug_env_active():
        return []
    return list(_LIVE_CHAT_PANELS)

if TYPE_CHECKING:
    from collections.abc import Callable
    from com.sun.star.uno import XInterface
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

from com.sun.star.ui import XUIElementFactory, XUIElement, XToolPanel, XSidebarPanel
from com.sun.star.ui.UIElementType import TOOLPANEL  # ty: ignore[unresolved-import]

from plugin.framework.uno_listeners import BaseDocumentEventListener, BaseFocusListener, BaseItemListener
from plugin.framework.config import get_config, get_current_endpoint, save
from plugin.framework.client.model_fetcher import (
    get_image_model,
    get_text_model,
    memo_image_models_or_fetch,
    memo_text_models_or_fetch,
    set_image_model,
    set_text_model,
)
from plugin.framework.i18n import _
from plugin.framework.model_lru import sanitize_model_combobox_value
from plugin.framework.errors import UnoObjectError, best_effort, suppress_disposed
from plugin.framework.prompts import get_chat_system_prompt_for_document
from plugin.doc.udprops import get_document_property, keep_unmodified, set_document_property

# Explicit name: LibreOffice loads this file as a UNO component, so __name__
# is not under plugin.* and records would miss the debug log handler.
log = logging.getLogger("plugin.chatbot.panel_factory")

# XDL path inside the .oxt
XDL_PATH = "Dialogs/ChatPanelDialog.xdl"
_PRE_NEGOTIATION_PANEL_WIDTH = 320
_POSSIZE = 15


_paths_initialized = False


def initialize_extension_paths(ctx: Any) -> None:
    """Initialize extension paths once per session."""
    global _paths_initialized
    if _paths_initialized:
        return

    def _impl() -> None:
        global _paths_initialized
        if _paths_initialized:
            return
        try:
            ext_path = get_extension_path(ctx)
            if not ext_path:
                log.warning("initialize_extension_paths: get_extension_path returned falsy value, skipping path setup")
                return

            if ext_path not in sys.path:
                sys.path.insert(0, ext_path)

            contrib_dir = os.path.join(ext_path, "contrib")
            if contrib_dir not in sys.path:
                sys.path.insert(0, contrib_dir)

            init_logging(ctx)
            log.info("Initialized extension paths for session: %s" % ext_path)
            try:
                from plugin.writer.locale.ai_grammar_proofreader import ensure_writeragent_proofreader_configured

                ensure_writeragent_proofreader_configured(ctx)
            except Exception as e:
                log.warning("[grammar] sidebar init: could not load or run grammar proofreader bootstrap: %s", e, exc_info=True)
            # Only after success: a falsy path or an exception retries on the next sidebar.
            _paths_initialized = True
        except Exception:
            best_effort(lambda: init_logging(ctx), "init_logging failed during extension path setup")
            log.exception("initialize_extension_paths failed")

    # Hop the body, not this function: test_inline inlines
    # main.call on Dummy-N, and a self-call would recurse.
    # get_extension_path → get_extension_url (PIP) is @main_thread_only.
    main.run(_impl)


# ---------------------------------------------------------------------------
# ChatToolPanel, ChatPanelElement, ChatPanelFactory (sidebar plumbing)
# ---------------------------------------------------------------------------


class ChatToolPanel(unohelper.Base, XToolPanel, XSidebarPanel):
    """Holds the panel window; implements XToolPanel and XSidebarPanel."""

    PanelWindow: Any
    Window: Any
    parent_window: Any
    resize_listener: Any
    _in_hfw: bool

    def __init__(self, panel_window: Any, parent_window: Any) -> None:
        self.PanelWindow = panel_window
        self.Window = panel_window
        self.parent_window = parent_window
        # Set by panel wiring after PanelResizeListener is created.
        self.resize_listener = None
        self._in_hfw = False

    def getWindow(self) -> Any:
        return self.Window

    def createAccessible(self, ParentAccessible: Any) -> Any:
        return self.PanelWindow

    def getHeightForWidth(self, nWidth: int) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        """Return LayoutSize and fill the deck viewport.

        nWidth is rContentBox.GetWidth(). The GTK ChildFrame size-request can
        stick at a larger width than the deck hint, so sync width-only.
        """
        width = nWidth
        if not self.parent_window or not self.PanelWindow or width <= 0 or self._in_hfw:
            return uno.createUnoStruct("com.sun.star.ui.LayoutSize", 100, -1, 400)
        self._in_hfw = True
        try:
            return self._hfw_body(width)
        finally:
            self._in_hfw = False

    def _hfw_body(self, width: int) -> Any:
        from plugin.framework.sidebar_column import apply_sidebar_height_for_width

        (eff_w, _current_h), layout = apply_sidebar_height_for_width(
            self.PanelWindow,
            self.parent_window,
            width,
            min_w=self.getMinimalWidth(),
        )

        with suppress_disposed("getHeightForWidth log", logger=log):
            after = self.PanelWindow.getPosSize() if self.PanelWindow else None
            parent_after = self.parent_window.getPosSize() if self.parent_window else None
            log.debug(
                "getHeightForWidth root_after=%sx%s parent_after=%sx%s",
                after.Width if after else None,
                after.Height if after else None,
                parent_after.Width if parent_after else None,
                parent_after.Height if parent_after else None,
            )

        rl = self.resize_listener
        if rl is not None:
            with suppress_disposed("getHeightForWidth relayout_now", logger=log):
                log_rich_scroll("getHeightForWidth_before", eff_w=eff_w)
                rl.relayout_now(self.PanelWindow, viewport_w=eff_w)
                log_rich_scroll("getHeightForWidth_after", eff_w=eff_w)

        return layout

    def getMinimalWidth(self) -> int:
        # XDL dlg:width=180 is AppFont (~300px at 1x).
        # Same constant as the pre-negotiation cap so the two cannot drift.
        return _PRE_NEGOTIATION_PANEL_WIDTH


def _is_sha256_hex(value: str) -> bool:
    """True for a lowercase SHA-256 hex digest (url-derived chat session id)."""
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


# NamedTuple, not @dataclass: pythonloader execs this component module without a
# sys.modules entry, and dataclass() looks the module up there (unopkg add fails).
class SessionIdPlan(NamedTuple):
    session_id: str
    fork_from: str | None
    stamp_url: bool


def plan_session_id(
    stored_id: Any,
    stored_url: Any,
    url: str,
    new_uuid: str,
) -> SessionIdPlan:
    stored_id_str = str(stored_id) if stored_id else ""
    stored_url_str = str(stored_url) if stored_url else ""
    url_id = hashlib.sha256(url.encode("utf-8")).hexdigest() if url else ""

    if not stored_id_str:
        if url:
            return SessionIdPlan(session_id=url_id, fork_from=None, stamp_url=True)
        return SessionIdPlan(session_id=new_uuid, fork_from=None, stamp_url=False)

    if not url:
        return SessionIdPlan(session_id=stored_id_str, fork_from=None, stamp_url=False)

    # Fork only when the id has to change. When the id already names this file,
    # update the stored URL and leave the rows alone. A 64-hex stored id with
    # no stored URL belongs to a copied file and forks; a UUID from an untitled
    # document's first save keeps its history.
    if stored_url_str == url:
        return SessionIdPlan(stored_id_str, None, False)
    fork = (url_id != stored_id_str) if stored_url_str else (_is_sha256_hex(stored_id_str) and stored_id_str != url_id)
    return SessionIdPlan(url_id, stored_id_str, True) if fork else SessionIdPlan(stored_id_str, None, True)


def _model_url(model: Any) -> str:
    if model is None:
        return ""
    raw_url = model.getURL()
    return raw_url if isinstance(raw_url, str) else ""


def apply_session_id_plan(model: Any, stored_id: Any, stored_url: Any, url: str, plan: SessionIdPlan) -> str:
    """Write ``WriterAgentSessionID`` / ``WriterAgentSessionURL`` for *plan* and return the session id.

    Fork copies chat and web history onto the new id before the document is
    restamped. A failed fork keeps the old id so the next open retries.
    """
    if plan.fork_from is not None:
        old_session_id = plan.fork_from
        fork_to = plan.session_id
        session_id = old_session_id
        log.info("Document URL changed from %s to %s. Regenerating session ID for copy isolation.", stored_url, url)
        try:
            from plugin.chatbot.history_db import fork_doc_chat_history

            fork_doc_chat_history(old_session_id, fork_to)
            fork_doc_chat_history(old_session_id + "_web", fork_to + "_web")
            if model:
                set_document_property(model, "WriterAgentSessionID", fork_to)
            # Id write succeeded, or there is no model to stamp.
            # Memory matches the document from here on. A URL write
            # failure is an exception inside this try: the new id is
            # already assigned and URL write does not finish. If the
            # document was saved, the next open hits fork_to ==
            # session_id and writes WriterAgentSessionURL. A failure
            # before this line keeps the old id and retries the fork.
            session_id = fork_to
            if model and url:
                set_document_property(model, "WriterAgentSessionURL", url)
        except Exception:
            log.exception("Failed to copy chat history from %s to %s", old_session_id, fork_to)
        return session_id

    session_id = plan.session_id
    if model:
        if not stored_id:
            set_document_property(model, "WriterAgentSessionID", session_id)
        if plan.stamp_url and url:
            set_document_property(model, "WriterAgentSessionURL", url)
    return session_id


def _session_listener_key(model: Any) -> str:
    uid = get_runtime_uid(model)
    return uid if uid else f"model:{id(model)}"


# One listener per open document so Save / Save As still stamps the session
# URL after the sidebar deck is hidden. Panels register while they are wired.
_SESSION_SAVE_LISTENERS: dict[str, Any] = {}


class _ChatSessionSaveListener(BaseDocumentEventListener):
    """Keep chat history bound to the saved document URL.

    ``OnSave`` can stamp ``WriterAgentSessionURL`` before the file is written
    because ``getURL()`` is already the destination. ``OnSaveAs`` still reports
    the previous URL, so Save As stamps on ``OnSaveAsDone`` and writes the file
    again with ``storeSelf`` (sfx2/source/doc/sfxbasemodel.cxx: ``storeAsURL``
    notifies Save As before ``attachResource`` updates the location).
    """

    _model: Any
    _panels: WeakSet[Any]
    _persisting: bool

    def __init__(self, model: Any) -> None:
        super().__init__()
        self._model = model
        self._panels = WeakSet()
        self._persisting = False

    def add_panel(self, panel: Any) -> None:
        self._panels.add(panel)

    def discard_panel(self, panel: Any) -> None:
        self._panels.discard(panel)

    def on_document_event(self, Event: Any) -> None:
        name = Event.EventName
        if name == "OnUnload":
            _teardown_session_save_listener(self._model, Event.Source)
            return
        if self._persisting:
            return
        if name == "OnSave":
            self._sync_after_url(persist=False)
        elif name in ("OnSaveDone", "OnSaveAsDone"):
            self._sync_after_url(persist=True)

    def on_disposing(self, Source: Any) -> None:
        _teardown_session_save_listener(self._model, Source)

    def _sync_after_url(self, *, persist: bool) -> None:
        model = self._model
        url = _model_url(model)
        if not url:
            return
        stored_id = get_document_property(model, "WriterAgentSessionID")
        stored_url = get_document_property(model, "WriterAgentSessionURL")
        plan = plan_session_id(stored_id, stored_url, url, str(uuid.uuid4()))
        before_id = str(stored_id) if stored_id else ""
        before_url = str(stored_url) if stored_url else ""
        session_id = apply_session_id_plan(model, stored_id, stored_url, url, plan)
        after_id = str(get_document_property(model, "WriterAgentSessionID") or "")
        after_url = str(get_document_property(model, "WriterAgentSessionURL") or "")
        changed = after_id != before_id or after_url != before_url or session_id != before_id
        for panel in list(self._panels):
            panel._rebind_sessions_if_needed(model, session_id)
        if persist and changed:
            self._persist_session_props(model)

    def _persist_session_props(self, model: Any) -> None:
        # *Done runs after the package is written, so a stamp made here is
        # only in memory until storeSelf. Guard re-entry: storeSelf fires
        # OnSave / OnSaveDone on this same listener.
        self._persisting = True
        try:
            model.storeSelf(())
        except Exception:
            log.exception("Failed to persist chat session URL after save")
        finally:
            self._persisting = False


def _attach_session_save_listener(model: Any, panel: Any) -> None:
    if model is None:
        return
    key = _session_listener_key(model)
    listener = _SESSION_SAVE_LISTENERS.get(key)
    if listener is None:
        listener = _ChatSessionSaveListener(model)
        try:
            model.addDocumentEventListener(listener)
        except Exception:
            log.exception("Failed to attach chat session save listener")
            return
        _SESSION_SAVE_LISTENERS[key] = listener
    listener.add_panel(panel)


def _teardown_session_save_listener(model: Any, source: Any = None) -> None:
    if model is None:
        return
    key = _session_listener_key(model)
    listener = _SESSION_SAVE_LISTENERS.pop(key, None)
    if listener is None:
        return
    target = source if source is not None else model
    try:
        target.removeDocumentEventListener(listener)
    except Exception:
        log.debug("chat session save listener remove failed", exc_info=True)


def header_third_button_kind(model: Any) -> str:
    """Shared btn_latex slot: ``python_cell``, ``latex``, or ``""`` (hide).

    Only Writer and Calc get a third header button; Draw/Impress hide the LaTeX slot.
    Calc uses python_cell; Writer uses latex.
    """
    from plugin.framework.doc_type import is_calc, is_writer

    if is_calc(model):
        return "python_cell"
    if is_writer(model):
        return "latex"
    return ""


class _SelectorItemSyncListener(BaseItemListener):
    panel: Any
    _sync_fn: Any

    def __init__(self, panel: Any, sync_fn: Any) -> None:
        self.panel = panel
        self._sync_fn = sync_fn

    def on_item_state_changed(self, rEvent: Any) -> None:
        if not self.panel._released and not self.panel._in_refresh_controls:
            self._sync_fn()


class _SelectorFocusCommitListener(BaseFocusListener):
    # Commit on focus lost rather than text change: per-keystroke saves write
    # partial LRU entries and emit config:changed, repainting the combo mid-typing.
    # Opening the dropdown is not focus lost (VCL AllowGrabFocus is only set when
    # there is no float window), so half-typed text stays uncommitted while picking;
    # /formula returns before the Send sync (SendButtonListener._do_send, SlashRun.FORMULA branch) and relies on this.
    panel: Any
    _sync_fn: Any

    def __init__(self, panel: Any, sync_fn: Any) -> None:
        self.panel = panel
        self._sync_fn = sync_fn

    def on_focus_lost(self, e: Any) -> None:
        if not self.panel._released and not self.panel._in_refresh_controls:
            self._sync_fn()


def _wire_selector_sync_listeners(
    panel: Any,
    selector: Any,
    on_sync: Any,
    *,
    commit_on_focus_lost: bool = False,
) -> None:
    if hasattr(selector, "addItemListener"):
        selector.addItemListener(_SelectorItemSyncListener(panel, on_sync))
    if commit_on_focus_lost and hasattr(selector, "addFocusListener"):
        selector.addFocusListener(_SelectorFocusCommitListener(panel, on_sync))


def _holds_typed_text(
    ctrl: Any,
    painted: tuple[str, str] | None,
    endpoint: str,
    stored: str,
) -> bool:
    """True when *ctrl* holds uncommitted text the user typed for *endpoint*.

    Focus loss already commits the text, so differing text can only be
    uncommitted. ``hasFocus`` is not used because a dropdown combo is a compound
    control (``ComboBox::ImplInit`` calls ``SetCompoundControl``, ``vcl/source/control/combobox.cxx:220``)
    and reports ``False``.
    """
    typed = sanitize_model_combobox_value(ctrl.getText())
    return painted is not None and painted[0] == endpoint and typed not in ("", painted[1], stored)


class ChatPanelElement(unohelper.Base, XUIElement):
    """XUIElement wrapper; creates panel window in getRealInterface() via ContainerWindowProvider."""

    ctx: Any
    xFrame: Any
    xParentWindow: Any
    ResourceURL: Any
    Frame: Any
    Type: Any
    toolpanel: ChatToolPanel | None
    m_panelRootWindow: Any
    rich_text_widget: Any
    _in_refresh_controls: bool
    _released: bool
    _current_mode: str
    doc_session: Any
    web_session: Any
    librarian_session: Any
    send_listener: Any
    _live_panel_uid: str
    frame_session: Any
    _frame_close_hook: Callable[[], None] | None
    _rich_control_listener: Any
    _last_mode_labels: tuple[str, ...] | None
    _doc_type_label: str
    _doc_type_title: str
    _doc_uno_services: frozenset[str]
    _painted_models: dict[str, tuple[str, str]]
    _session_model: Any

    def __init__(self, ctx: Any, frame: Any, parent_window: Any, resource_url: str, frame_session: Any = None) -> None:
        self.ctx = ctx
        self.xFrame = frame
        self.xParentWindow = parent_window
        self.ResourceURL = resource_url
        self.Frame = frame
        self.Type = TOOLPANEL
        self.toolpanel = None
        self.m_panelRootWindow = None
        self._frame_close_hook = None
        self.session: Any = None  # Created in wire_chatpanel_controls
        self.doc_session = None
        self.web_session = None
        self.librarian_session = None
        self.send_listener = None
        self._rich_control_listener = None
        self._last_mode_labels = None
        self._released = False
        self._current_mode = ""
        self._in_refresh_controls = False
        self._doc_type_label = "unknown"
        self._doc_type_title = "Unknown"
        self._doc_uno_services = frozenset()
        self._painted_models = {}
        self._session_model = None
        # Document id from the frame session, not from whichever component is current.
        self.frame_session = frame_session
        self._live_panel_uid = ""
        if frame_session is not None:
            frame_session.bind_panel(self)
            self._live_panel_uid = str(getattr(frame_session, "doc_uid", "") or "")
        self.rich_text_widget = None
        log.debug("[RICH-LIFECYCLE] ChatPanelElement.__init__ resource_url=%s parent_window=%s",
                  resource_url, id(parent_window) if parent_window else None)

    def _on_keystore_unlocked(self, **_kwargs: Any) -> None:
        """Post a sidebar refresh after a locked keyring item is unlocked later.

        Always posts rather than running inline: ``get_secret`` can run inside
        ``config.save()`` with ``_secret_write_lock`` held, so an inline
        refresh could contend on that lock or run off the UI thread.
        ``bound_scope=None`` keeps a later Stop of the send from dropping the repaint.
        """
        if self._released:
            return
        main.post(self._refresh_controls_from_config, bound_scope=None)

    def getRealInterface(self) -> XInterface:  # pyright: ignore[reportIncompatibleMethodOverride]
        log.debug("[RICH-LIFECYCLE] ChatPanelElement.getRealInterface called (toolpanel already exists=%s)", bool(self.toolpanel))
        if not self.toolpanel:
            try:
                def _create_panel() -> None:
                    # Two off-thread getRealInterface calls can both pass the
                    # outer check. This body runs on the main-thread queue, so
                    # a second body observes the panel the first body stored.
                    if self.toolpanel is not None:
                        return
                    # Reset _released so a retry after release_live_sidebar
                    # still disposes listeners. The flag is set only when this
                    # body is the one building.
                    self._released = False
                    try:
                        initialize_extension_paths(self.ctx)
                        apply_deck_icons(self.ctx)
                        root_window = self._getOrCreatePanelRootWindow()
                        log.info("[RICH-LIFECYCLE] root_window created: %s", bool(root_window))
                        # Wiring reads self.toolpanel. On failure the except
                        # below clears it before this function returns, so the
                        # next queued create does not keep the half-built window
                        # and the caller's except cannot clear a later success.
                        self.toolpanel = ChatToolPanel(root_window, self.xParentWindow)
                        wire_chatpanel_controls(self, root_window)
                        log.info("[RICH-LIFECYCLE] getRealInterface completed successfully (rich_text wiring done)")
                    except Exception:
                        with suppress_disposed("frame session release on getRealInterface fail", logger=log):
                            release_live_sidebar(self)
                            root = self.m_panelRootWindow
                            rl = self.toolpanel.resize_listener if self.toolpanel else None
                            if rl and root and hasattr(root, "removeWindowListener"):
                                root.removeWindowListener(rl)
                        self.toolpanel = None
                        raise

                main.run(_create_panel)
            except Exception as e:
                log.exception("getRealInterface failed [resource_url=%s]", self.ResourceURL)
                raise UnoObjectError("Failed to create ChatPanel UI element", details={"resource": self.ResourceURL}) from e
        # Panel is a Python UNO component; stubs do not overlap XInterface.
        return cast("XInterface", cast("object", self.toolpanel))

    def _getOrCreatePanelRootWindow(self) -> Any:
        log.debug("[RICH-LIFECYCLE] _getOrCreatePanelRootWindow entered (xParentWindow=%s)",
                  id(self.xParentWindow) if self.xParentWindow else None)
        base_url = get_extension_url(self.ctx)
        dialog_url = base_url + "/" + XDL_PATH
        # Logged before the load so a later "no window" error has the URL next to it.
        log.info("[RICH-LIFECYCLE] dialog_url=%s", dialog_url)
        # The extension context, not a fresh bootstrap context. get_ctx() can
        # be a different component context and the dialog URL lookup misses.
        ctx = self.ctx
        provider = ctx.getServiceManager().createInstanceWithContext("com.sun.star.awt.ContainerWindowProvider", ctx)
        log.info("[RICH-LIFECYCLE] calling createContainerWindow for chat sidebar...")
        self.m_panelRootWindow = provider.createContainerWindow(dialog_url, "", self.xParentWindow, None)
        log.info("[RICH-LIFECYCLE] createContainerWindow returned root_window=%s", bool(self.m_panelRootWindow))
        if not self.m_panelRootWindow:
            # Empty white sidebar: ContainerWindowProvider returns null when the XDL
            # URL cannot be loaded (e.g. Dialogs/ wiped by Windows dialogs/ case collision).
            ext_path = best_effort(lambda: get_extension_path(self.ctx), "resolve XDL filesystem path")
            xdl_fs_path = os.path.join(ext_path, *XDL_PATH.split("/")) if ext_path else ""
            xdl_exists = os.path.isfile(xdl_fs_path) if xdl_fs_path else False
            log.error(
                "[RICH-LIFECYCLE] createContainerWindow returned no window url=%s xdl_path=%s exists=%s",
                dialog_url,
                xdl_fs_path or "(unknown)",
                xdl_exists,
            )
            raise UnoObjectError(
                "ChatPanel createContainerWindow returned no window",
                details={"dialog_url": dialog_url, "xdl_path": xdl_fs_path, "xdl_exists": xdl_exists},
            )
        # Sidebar does not show the panel content without this (framework does not make it visible).
        if hasattr(self.m_panelRootWindow, "setVisible"):
            with suppress_disposed("set panel root window visible", logger=log):
                self.m_panelRootWindow.setVisible(True)
        # On restored-wide startup, createContainerWindow can leave the root
        # at a stale frame-sized width before DeckLayouter calls getHeightForWidth.
        # Briefly cap that pre-negotiation size so sfx2 does not seed an H-scroll
        # range from the temporary root; getHeightForWidth expands to deck width.
        with suppress_disposed("constrain panel window", logger=log):
            parent_rect = self.xParentWindow.getPosSize()
            current_rect = self.m_panelRootWindow.getPosSize()
            # Cap to 320, not parent. sidebar_column_width(0, 1115) would fill
            # the HiDPI ChildFrame request and seed the default H-bar.
            target_w = _PRE_NEGOTIATION_PANEL_WIDTH
            target_h = current_rect.Height if current_rect.Height > 0 else (
                parent_rect.Height if parent_rect.Height > 0 else 400
            )
            self.m_panelRootWindow.setPosSize(0, 0, target_w, target_h, _POSSIZE)
            log.debug("panel pre-negotiation constrained to W=%s H=%s" % (target_w, target_h))
        return self.m_panelRootWindow

    def disposing(self, Source: Any = None) -> None:
        """Best-effort lifecycle hook for sidebar resources (and future use).

        The LO sidebar framework does not automatically call this on XUIElement
        teardown for tool panels, but having it (and calling the SendButtonListener
        path) documents the intent and provides an explicit cleanup entry point.
        """
        log.info("[RICH-LIFECYCLE] ChatPanelElement.disposing called Source=%s has_send_listener=%s",
                 id(Source) if Source else None,
                 bool(self.send_listener))
        listener = self.send_listener
        query = getattr(listener, "query_control", None) if listener is not None else None
        release_live_sidebar(self, query)
        model = self._session_model
        if model is not None:
            key = _session_listener_key(model)
            save_listener = _SESSION_SAVE_LISTENERS.get(key)
            if save_listener is not None:
                save_listener.discard_panel(self)
            self._session_model = None

        from plugin.framework.event_bus import get_event_bus

        bus = get_event_bus()
        bus.unsubscribe("config:changed", self._refresh_controls_from_config)
        bus.unsubscribe("keystore:unlocked", self._on_keystore_unlocked)

        # Clean up the always-present resize listener.
        # This listener is attached unconditionally in panel_wiring. Failing to
        # remove it during late VCL/sidebar teardown can contribute to crashes.
        with suppress_disposed("removeWindowListener on dispose", logger=log):
            tp = self.toolpanel
            rl = tp.resize_listener if tp else None
            root = self.m_panelRootWindow
            if rl and root and hasattr(root, "removeWindowListener"):
                root.removeWindowListener(rl)
            if tp:
                tp.resize_listener = None
            rich_l = self._rich_control_listener
            if rich_l and root and hasattr(root, "removeWindowListener"):
                root.removeWindowListener(rich_l)
            self._rich_control_listener = None

        self.rich_text_widget = None

    def _refresh_controls_from_config(self, **_kwargs: Any) -> None:
        """Reload sidebar controls from config (e.g. after user changes Settings).

        Refreshes model, image, and mode selectors, Voice (TTS) checkbox, and backend indicator.
        Model combos preserve uncommitted typed text while the endpoint is unchanged.
        Does not re-run ``translate_dialog`` — sidebar strings are translated once at wire/load.

        Re-entrancy Guard:
        Populating combobox controls below (via populate_combobox_with_lru -> ctrl.setText,
        removeItems, addItems) synchronously fires UNO listeners (_SelectorItemSyncListener,
        _SelectorFocusCommitListener). Without ``_in_refresh_controls``,
        those listeners treat programmatic UI updates as user edits, calling
        sync_sidebar_text_model -> save -> event_bus
        emit('config:changed') -> _refresh_controls_from_config in an infinite synchronous
        recursion loop on the main UI thread that freezes LibreOffice.
        """
        # No-op once released: a config:changed posted from a background save
        # can run after teardown and touch disposed controls.
        if self._released:
            return
        if self._in_refresh_controls:
            return
        self._in_refresh_controls = True
        try:
            root = self.m_panelRootWindow
            if not root or not hasattr(root, "getControl"):
                return

            model_selector = get_optional_control(root, "model_selector")
            image_model_selector = get_optional_control(root, "image_model_selector")

            # Model combobox refresh failures must log and not skip the rest of _refresh_controls_from_config.
            try:
                self._populate_model_combos(model_selector, image_model_selector)
            except Exception:
                log.exception("_refresh_controls_from_config model/prompt refresh failed")

            effort_selector = get_optional_control(root, "reasoning_effort_selector")
            if effort_selector:
                try:
                    from plugin.chatbot.config_ui_helpers import populate_reasoning_effort_selector
                    populate_reasoning_effort_selector(effort_selector)
                except Exception:
                    log.exception("_refresh_controls_from_config reasoning effort refresh failed")

            chat_mode_selector = get_optional_control(root, "chat_mode_selector")
            if chat_mode_selector:
                with suppress_disposed("refresh chat_mode_selector from config", logger=log):
                    from plugin.chatbot.chat_sidebar_mode import (
                        get_mode_labels,
                        mode_from_selector_with_flags,
                        populate_mode_selector_with_flags,
                        set_selector_mode_with_flags,
                    )

                    flags = self._sidebar_mode_flags()
                    labels = get_mode_labels(flags)
                    # removeItems/addItems resets the combo to index 0 (Chat) and
                    # fires ChatModeListener. Capturing first, then restoring after
                    # populate, keeps Librarian/Web selected. The listener also
                    # bails out while _in_refresh_controls is set; both are required
                    # because a guarded listener still leaves the combo on Chat.
                    prior_mode = mode_from_selector_with_flags(chat_mode_selector, flags)
                    if labels != self._last_mode_labels:
                        populate_mode_selector_with_flags(chat_mode_selector, flags)
                        set_selector_mode_with_flags(chat_mode_selector, prior_mode, flags)
                        self._last_mode_labels = labels
            # Keep sidebar Voice checkbox in sync with Settings → Speech (audio.tts_enabled).
            # Settings apply emits config:changed; without this, chk_voice stays at wire-time state.
            chk_voice = get_optional_control(root, "chk_voice")
            if chk_voice is not None:
                with suppress_disposed("refresh chk_voice from audio.tts_enabled", logger=log):
                    want = 1 if get_config("audio.tts_enabled") else 0
                    if int(chk_voice.getState()) != want:
                        chk_voice.setState(want)

            # Backend indicator: show backend name when external agent backend is enabled
            self._update_backend_indicator(root)
        finally:
            self._in_refresh_controls = False

    def _update_backend_indicator(self, root_window: Any = None) -> None:
        """Set backend indicator label from config (visible when external backend enabled) and gray out controls."""
        try:
            from plugin.acp.registry import AGENT_BACKEND_REGISTRY, normalize_backend_id

            root = root_window or self.m_panelRootWindow
            if not root or not hasattr(root, "getControl"):
                return

            backend_id = normalize_backend_id(get_config("agent_backend.backend_id"))
            is_external = bool(backend_id and backend_id != "builtin")

            ctrl = get_optional_control(root, "backend_indicator")
            if ctrl:
                text = ""
                if is_external:
                    cls = AGENT_BACKEND_REGISTRY.get(backend_id)
                    display_en = cls.display_name if cls is not None else backend_id.capitalize()
                    text = _(display_en)
                set_control_text(ctrl, text)
                if hasattr(ctrl, "setVisible"):
                    ctrl.setVisible(is_external)

            # Enable/disable the LLM model selector based on the agent backend
            for name in ("model_selector", "reasoning_effort_selector", "chat_mode_selector"):
                sel = get_optional_control(root, name)
                if sel and hasattr(sel, "getModel"):
                    set_control_enabled(sel, not is_external)

        except Exception:
            log.exception("_update_backend_indicator failed")

    def get_document_model(self) -> Any | None:
        """Helper to get the current document model strictly from the frame."""
        return get_document_from_frame(self.xFrame)

    def _populate_model_combos(self, model_selector: Any, image_model_selector: Any) -> None:
        """Populate model and image model selectors and persist if values changed."""
        endpoint = get_current_endpoint()
        if model_selector:
            self._populate_model_combo(
                model_selector,
                endpoint,
                control_name="model_selector",
                lru_key="model_lru",
                get_model=get_text_model,
                set_model=set_text_model,
                memo_fetch=memo_text_models_or_fetch,
                task_name="sidebar-models",
                log_label="paint fetched sidebar models",
            )
        if image_model_selector:
            self._populate_model_combo(
                image_model_selector,
                endpoint,
                control_name="image_model_selector",
                lru_key="image_model_lru",
                get_model=get_image_model,
                set_model=set_image_model,
                memo_fetch=memo_image_models_or_fetch,
                task_name="sidebar-image-models",
                log_label="paint fetched sidebar image models",
            )

    def _populate_model_combo(
        self,
        ctrl: Any,
        endpoint: str,
        *,
        control_name: str,
        lru_key: str,
        get_model: Callable[[], str],
        set_model: Callable[..., None],
        memo_fetch: Callable[..., list[str] | None],
        task_name: str,
        log_label: str,
    ) -> None:
        """Fill one model combo from its LRU and the memoized catalog, and store the shown value.

        A warm memo paints now; a cold memo fetches on a background worker and
        repaints through ``_paint_fetched_models`` (never HTTP on the UI thread).
        """
        from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

        current = get_model()

        def _on_fetched(ids: list[str]) -> None:
            self._paint_fetched_models(endpoint, ids, control_name=control_name, lru_key=lru_key, get_model=get_model, log_label=log_label)

        catalog = memo_fetch(endpoint, _on_fetched, task_name=task_name)
        keep = _holds_typed_text(ctrl, self._painted_models.get(lru_key), endpoint, current)
        shown = populate_combobox_with_lru(ctrl, current, lru_key, endpoint, remote_models=catalog, keep_text=keep)
        if not keep:
            self._painted_models[lru_key] = (endpoint, sanitize_model_combobox_value(shown))
        if shown != current:
            set_model(shown, update_lru=False)

    def _paint_fetched_models(
        self,
        endpoint: str,
        ids: list[str],
        *,
        control_name: str,
        lru_key: str,
        get_model: Callable[[], str],
        log_label: str,
    ) -> None:
        """Repaint a sidebar model combo after an off-thread catalog fetch.

        When the box holds uncommitted typed text for *endpoint*, only the list
        items are replaced, so the text and caret stay as they were. Otherwise
        the stored model (or endpoint placeholder) is shown and recorded as the
        last painted value. It runs between commit points (item select, focus
        lost, Send), so it writes nothing to config.
        """
        if self._released or normalize_endpoint_url(endpoint) != normalize_endpoint_url(get_current_endpoint()):
            return
        sel = get_optional_control(self.m_panelRootWindow, control_name)
        if not sel:
            return
        from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

        prior = self._in_refresh_controls
        self._in_refresh_controls = True
        try:
            with suppress_disposed(log_label, logger=log):
                stored = get_model()
                keep = _holds_typed_text(sel, self._painted_models.get(lru_key), endpoint, stored)
                shown = populate_combobox_with_lru(sel, stored, lru_key, endpoint, remote_models=ids, keep_text=keep)
                if not keep:
                    self._painted_models[lru_key] = (endpoint, sanitize_model_combobox_value(shown))
        finally:
            self._in_refresh_controls = prior

    def _wire_model_selectors(self, controls: dict[str, Any]) -> None:
        """Initializes model selectors and their sync listeners."""
        model_selector = controls.get("model_selector")
        image_model_selector = controls.get("image_model_selector")
        effort_selector = controls.get("reasoning_effort_selector")
        self._populate_model_combos(model_selector, image_model_selector)

        if model_selector:
            from plugin.chatbot.config_ui_helpers import sync_sidebar_text_model

            _wire_selector_sync_listeners(
                self,
                model_selector,
                lambda: sync_sidebar_text_model(model_selector),
                commit_on_focus_lost=True,
            )

        if image_model_selector:
            from plugin.chatbot.config_ui_helpers import sync_sidebar_image_model

            _wire_selector_sync_listeners(
                self,
                image_model_selector,
                lambda: sync_sidebar_image_model(image_model_selector),
                commit_on_focus_lost=True,
            )

        if effort_selector:
            from plugin.chatbot.config_ui_helpers import populate_reasoning_effort_selector, sync_sidebar_reasoning_effort

            populate_reasoning_effort_selector(effort_selector)
            _wire_selector_sync_listeners(
                self,
                effort_selector,
                lambda: sync_sidebar_reasoning_effort(effort_selector),
            )

    def _sidebar_mode_flags(self) -> SidebarModeFlags:
        from plugin.chatbot.chat_sidebar_mode import sidebar_mode_flags_for_doc_type

        return sidebar_mode_flags_for_doc_type(self._doc_type_label)

    def _toggle_image_ui(self, is_image: bool) -> None:
        root = self.m_panelRootWindow
        for name, visible in (
            ("model_label", not is_image),
            ("model_selector", not is_image),
            ("reasoning_effort_selector", not is_image),
            ("image_model_selector", is_image),
            ("aspect_ratio_selector", is_image),
            ("base_size_input", is_image),
            ("base_size_label", is_image),
        ):
            set_control_visible(get_optional_control(root, name), visible)
        tp = self.toolpanel
        rl = tp.resize_listener if tp else None
        if rl and root:
            with suppress_disposed("relayout after toggling image UI", logger=log):
                rl.invalidate_measurements()
                rl.relayout_now(root)

    def _wire_chat_mode_ui(self, controls: dict[str, Any]) -> tuple[str, SidebarModeFlags]:
        """Initializes sidebar mode dropdown and image-related controls; returns (initial_mode, mode_flags)."""
        from plugin.chatbot.chat_sidebar_mode import is_image_mode, librarian_default_mode, populate_mode_selector_with_flags, set_selector_mode_with_flags

        aspect_ratio_selector = controls.get("aspect_ratio_selector")
        base_size_input = controls.get("base_size_input")
        base_size_label = controls.get("base_size_label")
        chat_mode_selector = controls.get("chat_mode_selector")

        if aspect_ratio_selector:
            from plugin.chatbot.settings_dialog import IMAGE_ASPECT_RATIO_LABELS, aspect_label_gettext, canonical_aspect_label

            # This runs after translate_dialog. Refilling the combo with
            # the English tuple leaves Square in English when the catalog
            # has 正方形 / Cuadrado. Use the translated labels.
            aspect_ratio_selector.addItems(
                tuple(aspect_label_gettext(label) for label in IMAGE_ASPECT_RATIO_LABELS),
                0,
            )
            stored_aspect = canonical_aspect_label(str(get_config("image_default_aspect") or "Square"))
            aspect_ratio_selector.setText(aspect_label_gettext(stored_aspect))

        if base_size_input:
            from plugin.chatbot.config_ui_helpers import populate_combobox_with_lru

            populate_combobox_with_lru(base_size_input, str(get_config("image_base_size")), "image_base_size_lru", "")

        def update_base_size_label(aspect_str: str) -> None:

            if not base_size_label:
                return
            # Combo text may be translated; Height/Width still key off the English label.
            from plugin.chatbot.settings_dialog import canonical_aspect_label

            canonical = canonical_aspect_label(aspect_str)
            txt = _("Size:")
            if "Landscape" in canonical:
                txt = _("Height:")
            elif "Portrait" in canonical:
                txt = _("Width:")
            if hasattr(base_size_label, "setText"):
                base_size_label.setText(txt)
            elif hasattr(base_size_label.getModel(), "Label"):
                base_size_label.getModel().Label = txt

        if aspect_ratio_selector:
            update_base_size_label(aspect_ratio_selector.getText())
            if hasattr(aspect_ratio_selector, "addItemListener"):
                class AspectListener(BaseItemListener):
                    def on_item_state_changed(self, rEvent: Any) -> None:
                        idx = rEvent.Selected
                        if idx >= 0 and aspect_ratio_selector is not None:
                            update_base_size_label(aspect_ratio_selector.getItem(idx))

                aspect_ratio_selector.addItemListener(AspectListener())

        mode_flags = self._sidebar_mode_flags()
        initial_mode = librarian_default_mode()

        if chat_mode_selector:
            with suppress_disposed("chat_mode_selector wire", logger=log, exc_info=True):
                populate_mode_selector_with_flags(chat_mode_selector, mode_flags)
                from plugin.chatbot.chat_sidebar_mode import get_mode_labels

                self._last_mode_labels = get_mode_labels(mode_flags)
                set_selector_mode_with_flags(chat_mode_selector, initial_mode, mode_flags)
                self._toggle_image_ui(is_image_mode(initial_mode))

        return initial_mode, mode_flags

    def _apply_sidebar_mode(self, mode: str, model: Any, send_listener: Any, clear_listener: Any) -> None:
        from plugin.chatbot.chat_sidebar_mode import (
            CHAT_MODE_CHAT,
            CHAT_MODE_DEEP_RESEARCH,
            CHAT_MODE_LIBRARIAN,
            CHAT_MODE_WEB_RESEARCH,
            greeting_for_sidebar_mode,
            is_image_mode,
            release_sticky_session,
        )

        from plugin.chatbot.tool_loop_actions import abort_turn

        # The in-flight turn keeps the session it started with. Later
        # chunks must not paint onto the transcript this switch shows.
        abort_turn(send_listener)
        release_sticky_session(send_listener, mode)
        self._current_mode = mode
        if mode == CHAT_MODE_LIBRARIAN:
            self.session = self.librarian_session
        elif mode in (CHAT_MODE_WEB_RESEARCH, CHAT_MODE_DEEP_RESEARCH):
            self.session = self.web_session
        else:
            self.session = self.doc_session
        if mode == CHAT_MODE_CHAT:
            # Session owns the builder; factory only asks for a fresh snapshot.
            session = self.doc_session
            if session is not None and model is not None:
                best_effort(lambda: session.refresh_document_context(model, self.ctx), "refresh_document_context failed")
        self._toggle_image_ui(is_image_mode(mode))
        greeting = greeting_for_sidebar_mode(mode, model)
        send_listener.set_session(self.session)
        if clear_listener:
            clear_listener.set_session(self.session, greeting=greeting)
        send_listener.render_session_messages(self.session, greeting=greeting)

    def _wire_chat_mode_listener(self, chat_mode_selector: Any, model: Any, send_listener: Any, clear_listener: Any, mode_flags: SidebarModeFlags) -> None:
        from plugin.chatbot.chat_sidebar_mode import mode_from_selector_with_flags

        def apply_mode(mode: str) -> None:
            self._apply_sidebar_mode(mode, model, send_listener, clear_listener)

        # Librarian switch_to_document_mode must apply Chat even if ComboBox
        # selectItemPos does not fire the item listener (UNO is inconsistent).
        send_listener.apply_sidebar_mode = apply_mode

        if not chat_mode_selector or not hasattr(chat_mode_selector, "addItemListener"):
            return

        panel = self

        class ChatModeListener(BaseItemListener):
            _in_revert: bool = False

            def on_item_state_changed(self, rEvent: Any) -> None:
                if self._in_revert:
                    return
                # Settings refresh rebuilds this combo. Model/image listeners
                # already ignore that; without the same guard, removeItems
                # applies Chat and paint_session clears the transcript.
                if panel._in_refresh_controls:
                    return
                # Ignore mode combo changes while send is busy so idle pumping cannot rebind host.session.
                if send_listener.sidebar_state.send.is_busy:
                    # Revert the selector to the applied mode under a
                    # re-entrancy guard. The combobox has already updated, so
                    # returning here leaves the dropdown on the new mode while
                    # self.session and the UI stay on the old one.
                    applied_mode = panel._current_mode
                    if applied_mode:
                        self._in_revert = True
                        try:
                            from plugin.chatbot.chat_sidebar_mode import set_selector_mode_with_flags

                            set_selector_mode_with_flags(chat_mode_selector, applied_mode, mode_flags)
                        finally:
                            self._in_revert = False
                    return
                mode = mode_from_selector_with_flags(chat_mode_selector, mode_flags)
                apply_mode(mode)

        chat_mode_selector.addItemListener(ChatModeListener())

    def _rebind_sessions_if_needed(self, model: Any, session_id: str) -> None:
        """Point this panel's document chats at *session_id* after Save As.

        Librarian stays on its global id. The visible transcript is reloaded
        from the rebound session so later writes do not land in the previous
        file's history.
        """
        doc_session = self.doc_session
        if doc_session is None or doc_session.session_id == session_id:
            return
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.chat_sidebar_mode import (
            CHAT_MODE_WEB_RESEARCH,
            CHAT_MODE_DEEP_RESEARCH,
        )
        from plugin.chatbot.tool_loop_actions import abort_turn

        send_listener = self.send_listener
        if send_listener is not None:
            abort_turn(send_listener)
        was_web = self.session is self.web_session
        was_librarian = self.session is self.librarian_session
        doc_prompt = doc_session.base_system_prompt
        web_session = self.web_session
        web_prompt = (
            web_session.base_system_prompt
            if web_session is not None
            else "Observe: Always use the web_search tool to answer questions."
        )
        self.doc_session = ChatSession(doc_prompt, session_id=session_id)
        self.web_session = ChatSession(web_prompt, session_id=session_id + "_web")
        if was_librarian:
            active = self.librarian_session
        elif was_web or self._current_mode in (CHAT_MODE_WEB_RESEARCH, CHAT_MODE_DEEP_RESEARCH):
            active = self.web_session
        else:
            active = self.doc_session
        self.session = active
        if send_listener is not None:
            send_listener.set_session(active)
            clear_listener = send_listener.clear_listener
            if clear_listener is not None:
                from plugin.chatbot.chat_sidebar_mode import greeting_for_sidebar_mode

                clear_listener.set_session(active, greeting=greeting_for_sidebar_mode(self._current_mode or "chat", model))
            send_listener.render_session_messages(active)

    def _setup_sessions(self, model: Any, extra_instructions: Any) -> None:
        """Creates the document and web research chat sessions."""
        # Deferred: importing chat_session.py at module load breaks unopkg (writeRegistryInfo) — heavy stack.
        from plugin.chatbot.chat_session import ChatSession

        # Pass the panel ctx. refresh_document_context does; omitting it
        # here skips vision, peer, and memory/humanizer in the seeded prompt.
        # ChatPanelElement already holds that context.
        system_prompt = get_chat_system_prompt_for_document(model, extra_instructions or "", ctx=self.ctx)

        stored_id = get_document_property(model, "WriterAgentSessionID")
        stored_url = get_document_property(model, "WriterAgentSessionURL")
        url = _model_url(model)

        plan = plan_session_id(stored_id, stored_url, url, str(uuid.uuid4()))

        # Session-id and URL writes mark a clean document modified. Restore
        # isModified when the file started clean, matching Calc open. Opening
        # does not persist the stamps; OnSave / OnSaveAsDone writes them with
        # the file. A saved file with no stored id gets the same id on the
        # next open because the id is the hash of its URL.
        with keep_unmodified(model):
            session_id = apply_session_id_plan(model, stored_id, stored_url, url, plan)

        self.doc_session = ChatSession(system_prompt, session_id=session_id)
        self.web_session = ChatSession("Observe: Always use the web_search tool to answer questions.", session_id=session_id + "_web")
        from plugin.chatbot.chat_sidebar_mode import (
            CHAT_MODE_LIBRARIAN,
            LIBRARIAN_HISTORY_SESSION_ID,
            greeting_for_sidebar_mode,
        )

        self.librarian_session = ChatSession(
            greeting_for_sidebar_mode(CHAT_MODE_LIBRARIAN, model),
            session_id=LIBRARIAN_HISTORY_SESSION_ID,
        )
        self.session = self.doc_session
        self._session_model = model
        _attach_session_save_listener(model, self)

    def _wire_buttons(self, controls: dict[str, Any], model: Any, initial_mode: str, mode_flags: SidebarModeFlags) -> Any:
        """Wires up the Send, Stop, Clear, Settings, Python, LaTeX, Search, and chat mode selector."""
        from plugin.chatbot.panel import (
            ActionHandlerButtonListener,
            ClearButtonListener,
            HamburgerButtonListener,
            SendButtonListener,
            SettingsButtonListener,
            StopButtonListener,
            attach_record_mouse_listener,
            attach_stop_mouse_listener,
        )

        ext_url = get_extension_url(self.ctx)

        third_kind = header_third_button_kind(model)
        third_btn: list[tuple[str, Any, Any, Any, Any]] = []
        if third_kind == "python_cell":
            third_btn = [
                (
                    "btn_latex",
                    ActionHandlerButtonListener("scripting.edit_python_cell"),
                    _("Edit Python in Cell..."),
                    menu_icon_filename("python_cell", ctx=self.ctx),
                    "",
                )
            ]
        elif third_kind == "latex":
            # Keep √x glyph; PNG toolbar icons use the DPI resolver.
            third_btn = [
                ("btn_latex", ActionHandlerButtonListener("writer.insert_latex_dialog"), _("Insert LaTeX Math..."), None, "√x")
            ]
        else:
            latex_ctrl = controls.get("btn_latex")
            if latex_ctrl is not None and hasattr(latex_ctrl, "setVisible"):
                latex_ctrl.setVisible(False)

        header_buttons: list[tuple[str, Any, Any, Any, Any]] = [
            ("btn_settings", SettingsButtonListener(), _("Settings"), STOCK_ICON_SETTINGS, ""),
            ("btn_python", ActionHandlerButtonListener("scripting.run_python_dialog"), _("Run Python Script..."), menu_icon_filename("python", ctx=self.ctx), ""),
            *third_btn,
            ("btn_search", ActionHandlerButtonListener("embeddings.search_dialog"), _("Search Nearby Files..."), STOCK_ICON_SEARCH, ""),
            # Hamburger stays ☰ — no shipped hamburger PNG yet.
            ("btn_hamburger", HamburgerButtonListener(self.ctx, self.xFrame), _("More actions..."), None, None),
        ]
        for btn_id, listener_obj, tooltip_text, icon, label_text in header_buttons:
            btn_ctrl = controls.get(btn_id)
            if btn_ctrl:
                btn_m = btn_ctrl.getModel()
                if btn_m:
                    btn_m.HelpText = tooltip_text
                    if label_text is not None:
                        btn_m.Label = label_text
                    if icon and ext_url:
                        btn_m.ImageURL = menu_icon_asset_url(ext_url, icon)
                btn_ctrl.addActionListener(listener_obj)

        send_listener = None
        self.send_listener = None
        try:
            # A constructor raise is caught below and wiring continues.
            # Query listeners bind to self.send_listener, so a previous
            # attempt's listener must not stay attached to the new query box.
            send_listener = SendButtonListener(
                self.ctx,
                self.xFrame,
                controls["send"],
                controls["stop"],
                controls["query"],
                controls["response"],
                controls["image_model_selector"],
                controls["model_selector"],
                controls["status"],
                self.session,
                chat_mode_selector=controls["chat_mode_selector"],
                aspect_ratio_selector=controls["aspect_ratio_selector"],
                base_size_input=controls["base_size_input"],
                ensure_path_fn=initialize_extension_paths,
                clear_control=controls.get("clear"),
            )

            # Save it to the instance so panel_wiring can use it for QueryTextListener
            self.send_listener = send_listener

            send_listener.cached_doc_type = self._doc_type_label
            send_listener.initial_doc_type = self._doc_type_title
            send_listener.cached_uno_services = self._doc_uno_services
            send_listener.sidebar_mode_flags = mode_flags

            if controls.get("send"):
                controls["send"].addActionListener(send_listener)
                attach_record_mouse_listener(controls["send"], send_listener)

            if controls.get("stop"):
                controls["stop"].addActionListener(StopButtonListener(send_listener))
                attach_stop_mouse_listener(controls["stop"], send_listener)

            register_debug_live_panel(self)
            from plugin.doc.live_panels import register_live_panel

            # The id was stored when the frame session opened. Fill it from
            # this frame's model only when construction could not read it
            # (off the main thread). Do not ask Desktop which component is current.
            session = self.frame_session
            uid = self._live_panel_uid
            if not uid and model is not None:
                uid = get_runtime_uid(model)
            self._live_panel_uid = uid
            if session is not None:
                if uid and not session.doc_uid:
                    session.doc_uid = uid
                send_listener.frame_session = session
                _bind_close_hook(session, self, send_listener, controls.get("query"))

            register_live_panel(self._live_panel_uid, self)

        except Exception:
            if send_listener is not None:
                with suppress_disposed("disposing failed send_listener", logger=log):
                    send_listener.disposing(None)
            release_live_sidebar(self)
            self.send_listener = None
            raise

        try:
            start_watchdog_thread(controls.get("status"))
            send_listener._set_button_states(send_enabled=True, stop_enabled=False)
            # Stop Rec (send) and Stop (leave hands-free / cancel) look alike;
            # tooltips explain them without longer labels at 1x.
            for btn_id, tip in (
                ("send", _("Send. Record: click to record one message, hold 2 seconds for hands-free. Stop Rec: send the recording (hands-free keeps listening).")),
                ("stop", _("Stop the reply or speech (also ends hands-free). While recording: the first click leaves hands-free, the next click cancels the recording.")),
            ):
                ctrl = controls.get(btn_id)
                btn_model = ctrl.getModel() if ctrl and hasattr(ctrl, "getModel") else None
                if btn_model is not None and hasattr(btn_model, "HelpText"):
                    btn_model.HelpText = tip
        except Exception:
            log.exception("Button tooltips or watchdog init failed")

        clear_listener = None
        from plugin.chatbot.chat_sidebar_mode import greeting_for_sidebar_mode

        active_greeting = greeting_for_sidebar_mode(initial_mode, model)
        if controls["clear"]:
            clear_listener = ClearButtonListener(self.session, controls["status"], send_listener, greeting=active_greeting)
            controls["clear"].addActionListener(clear_listener)
            send_listener.clear_listener = clear_listener

        if controls.get("chk_voice"):
            chk_ctrl = controls["chk_voice"]

            is_voice = get_config("audio.tts_enabled")
            chk_ctrl.setState(1 if is_voice else 0)
            chk_m = chk_ctrl.getModel()
            if chk_m:
                tip = _("Speak responses aloud (TTS)")
                chk_m.HelpText = tip
                # Stock play graphic renders reliably across OSes (avoiding macOS
                # CoreText/Skia color-emoji fallback artifacts) and follows the
                # active icon theme and HiDPI scale.
                chk_m.ImageURL = menu_icon_asset_url(ext_url, STOCK_ICON_PLAY)
                # VCL checkboxes take their accessible name only from their text
                # (Window::getDefaultAccessibleName in vcl/source/window/accessibility.cxx),
                # unlike buttons which fall back to the tooltip. UnoControlCheckBoxModel
                # has no AccessibleName property, so set it on the peer.
                chk_ctrl.getPeer().setProperty("AccessibleName", tip)

            def _sync_voice() -> None:
                val = chk_ctrl.getState() == 1
                save({"audio.tts_enabled": val})
                log.info("Voice checkbox toggled: tts_enabled=%s", val)

            chk_ctrl.addItemListener(_SelectorItemSyncListener(self, _sync_voice))

        self._apply_sidebar_mode(initial_mode, model, send_listener, clear_listener)
        self._wire_chat_mode_listener(
            controls["chat_mode_selector"],
            model,
            send_listener,
            clear_listener,
            mode_flags,
        )
        return send_listener


class ChatPanelFactory(unohelper.Base, XUIElementFactory):
    """Factory that creates ChatPanelElement instances for the sidebar."""

    ctx: Any

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    # Called externally by LibreOffice UNO framework; do not remove.
    def createUIElement(self, ResourceURL: str, Args: Any) -> XUIElement:
        log.debug("createUIElement: %s" % ResourceURL)
        if "ChatPanel" not in ResourceURL:
            raise NoSuchElementException("Unknown resource: " + ResourceURL, self)
        frame = property_arg(Args, "Frame")
        parent_window = property_arg(Args, "ParentWindow")
        log.debug("ParentWindow: %s" % (parent_window is not None))
        if not parent_window:
            # pyuno refuses a partial positional initialiser (pyuno_module.cxx fillStruct) and raises RuntimeException instead, so pass every member.
            # The last argument is the zero-based position of Args.
            raise IllegalArgumentException("ParentWindow is required", self, 1)

        from plugin.framework.frame_session import open_frame_session

        # One session per frame, opened with the document id of that frame.
        session = open_frame_session(frame, document_id_for_frame(frame))
        return ChatPanelElement(self.ctx, frame, parent_window, ResourceURL, session)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(ChatPanelFactory, "org.extension.writeragent.ChatPanelFactory", ("com.sun.star.ui.UIElementFactory",))
