from __future__ import annotations

import logging
import time
from typing import Any, Callable

from plugin.chatbot.panel_resize import set_pos_size_if_changed
from plugin.chatbot.send_state import ButtonAction
from plugin.framework.errors import suppress_disposed
from plugin.framework.logging import (
    is_hung_status,
    set_waiting_for_user,
    format_tool_call_for_display,
    format_tool_result_for_display,
)

log = logging.getLogger(__name__)

# Ignore mouse clicks on Accept briefly after any inline approval card opens
# so a double-click cannot approve the next queued request unread.
APPROVAL_CLICK_GUARD_SEC = 0.5


def relabel_button(ctrl: Any, label: str, mnemonics: dict[str, str]) -> None:
    """Change a sidebar button's label without moving it or losing its mnemonic.

    Keep the rect the layout gave the button, and put back the mnemonic
    VCL chose for that label the last time the button showed it. A
    Send/Record relabel that also set a fixed send width measured from the
    XDL (before the panel layout shares the button row) would shrink Record
    (1x) or grow it over Stop (2x) until the next relayout. Setting the label also drops the mnemonic VCL
    added (``~Record``), so the R underline goes away. The model keeps the
    plain label that the click handlers compare.
    """
    model = ctrl.getModel()
    if model is None or model.Label == label:
        return
    rect = ctrl.getPosSize()
    peer = ctrl.getPeer()
    if peer is not None:
        shown = peer.getProperty("Label")
        if isinstance(shown, str) and "~" in shown:
            mnemonics[shown.replace("~", "")] = shown
    model.Label = label
    if peer is not None and label in mnemonics:
        peer.setProperty("Label", mnemonics[label])
    if rect.Width > 0:
        set_pos_size_if_changed(ctrl, rect.X, rect.Y, rect.Width, rect.Height)


class PanelEventsController:
    """Events controller for MCP, HTTP server events, and inline approval cards."""

    _panel: Any
    _last_mcp_trouble: str
    _approval_opened_at: float
    _approval_mouse_at: float

    def __init__(self, panel: Any) -> None:
        self._panel = panel
        # Last MCP trouble line this controller wrote, so recovery can restore
        # Ready only when that line is still showing.
        self._last_mcp_trouble = ""
        self._approval_opened_at = float("-inf")
        self._approval_mouse_at = float("-inf")

    def _torn_down(self) -> bool:
        return bool(self._panel._panel_teardown or self._panel.ctx is None)

    @staticmethod
    def mcp_subscribe_must_defer() -> bool:
        """True when get_tools() could need bootstrap and this is not the Python main thread."""
        # Lazy: UNO-free boundary / bootstrap check.
        from plugin.bootstrap import bootstrap_must_defer

        return bootstrap_must_defer()

    @staticmethod
    def post_to_main(fn: Any) -> None:
        # Lazy: UNO-free boundary (queue_executor).
        from plugin.framework.queue_executor import main

        main.post(fn)

    def subscribe_mcp_events(self) -> None:
        """Join services.events for mcp:request / mcp:result (may bootstrap; main thread)."""
        if self._panel._panel_teardown:
            return
        # Lazy: plugin.app bootstrap boundary.
        from plugin.app import get_tools

        event_bus = getattr(get_tools().services, "events", None)
        if event_bus:
            self._panel._subscribe(event_bus, "mcp:request", self._on_mcp_request)
            self._panel._subscribe(event_bus, "mcp:result", self._on_mcp_result)
            self._panel._subscribe(event_bus, "http:server_started", self._on_http_server_started)
            self._panel._subscribe(event_bus, "http:server_stopped", self._on_http_server_stopped)
            self._panel._subscribe(event_bus, "http:server_failed", self._on_mcp_trouble)
            self._panel._subscribe(event_bus, "mcp:tunnel_failed", self._on_mcp_trouble)
            self._panel._subscribe(event_bus, "mcp:tunnel_synced", self._on_mcp_trouble)
            # The server and tunnel start with LibreOffice, usually before a sidebar exists.
            self._on_mcp_trouble()
            log.debug(f"*** SendButtonListener subscribed to MCP events on services.events (id={id(event_bus)}) ***")

    def begin_inline_web_approval(
        self,
        query: str,
        event: Any,
        *,
        allow_change: bool = True,
        on_done: Callable[[bool], None] | None = None,
    ) -> None:
        """Replace Send/Clear (and Stop when *allow_change*) with Accept/Reject (and Change).

        Unblocks ``event`` when the user chooses; when *on_done* is given,
        calls ``on_done(approved)`` after restoring the panel.

        Approval mode only mutates UNO control labels/enabled flags here and restores them from
        ``_approval_ui_backup`` in ``finish_inline_web_approval``. It does **not** update
        ``sidebar_state.send`` or go through :meth:`dispatch` for those temporary labels—by design.
        Do not "fix" this by routing approval chrome through the send FSM; keep backup/restore
        as the source of truth for this overlay.
        """
        from plugin.framework.i18n import _

        if event is None:
            log.warning("begin_inline_web_approval: no event")
            return
        if self._panel._approval_event is not None:
            log.warning("begin_inline_web_approval: superseding pending approval")
            self.finish_inline_web_approval(False)
        self._panel._approval_event = event
        self._panel._approval_on_done = on_done
        self._approval_opened_at = time.monotonic()
        # Every inline approval card (ACP and web research) passes through begin/finish here.
        set_waiting_for_user(True, owner=id(self._panel))
        self._panel._approval_query_for_engine = query
        controls: dict[str, tuple[str, bool]] = {}
        backup: dict[str, Any] = {
            "actions": (
                self._panel._button_action,
                self._panel._stop_button_action,
                self._panel._clear_button_action,
            ),
            "controls": controls,
        }
        self._panel._approval_ui_backup = backup
        self._panel._button_action = ButtonAction.ACCEPT
        if allow_change:
            self._panel._stop_button_action = ButtonAction.CHANGE
        self._panel._clear_button_action = ButtonAction.REJECT

        buttons: list[tuple[str, Any, str]] = [
            ("send", self._panel.send_control, _("Accept")),
            ("clear", self._panel.clear_control, _("Reject")),
        ]
        if allow_change:
            buttons.append(("stop", self._panel.stop_control, _("Change")))

        cache = self._panel._mnemonic_cache()
        with suppress_disposed("begin_inline_web_approval", logger=log):
            for key, ctrl, label in buttons:
                m = ctrl.getModel() if ctrl else None
                if not m:
                    continue
                controls[key] = (m.Label, m.Enabled)
                relabel_button(ctrl, label, cache)
                m.Enabled = True
            if self._panel.status_control:
                status_text = self._panel.status_control.getText()
                # A stall label describes the time before the card; restoring it would show a stall that is over.
                backup["status_text"] = "" if is_hung_status(status_text) else status_text

        self._panel._set_status(_("Waiting for approval…"))
        log.info("Inline approval: waiting for %s", "Accept, Change, or Reject" if allow_change else "Accept or Reject")

    def open_web_search_change_dialog(self) -> None:
        """Open edit dialog for the pending web_search query; OK continues with optional override."""
        from plugin.chatbot.dialogs import show_web_search_query_edit_dialog

        initial = self._panel._approval_query_for_engine or ""
        text = show_web_search_query_edit_dialog(self._panel.ctx, initial)
        if text is None or self._torn_down():
            return
        log.debug("open_web_search_change_dialog: applying edited query len=%d", len(text))
        self.finish_inline_web_approval(True, query_override=text)

    def note_accept_mouse_event(self) -> None:
        """Record a mouse press on Accept so keyboard activation stays immediate."""
        self._approval_mouse_at = time.monotonic()

    def accept_click_ignored(self) -> bool:
        """True when a mouse click on Accept lands inside the post-open guard window.

        ActionEvent does not say whether a mouse or a key caused it, so a recent
        mouse press marks a mouse click. Keyboard activation is not part of a
        double-click and is let through.
        """
        now = time.monotonic()
        if (
            now - self._approval_opened_at < APPROVAL_CLICK_GUARD_SEC
            and now - self._approval_mouse_at < APPROVAL_CLICK_GUARD_SEC
        ):
            log.debug(
                "Ignoring Accept click %.0f ms after approval card opened",
                (now - self._approval_opened_at) * 1000,
            )
            return True
        return False

    def finish_inline_web_approval(self, approved: bool, query_override: str | None = None) -> None:
        from plugin.framework.i18n import _

        ev = self._panel._approval_event
        if ev is None:
            return
        on_done = self._panel._approval_on_done
        self._panel._approval_event = None
        self._panel._approval_on_done = None
        set_waiting_for_user(False, owner=id(self._panel))
        self._panel._approval_query_for_engine = None
        b = self._panel._approval_ui_backup
        self._panel._approval_ui_backup = None
        (
            self._panel._button_action,
            self._panel._stop_button_action,
            self._panel._clear_button_action,
        ) = b["actions"]
        with suppress_disposed("finish_inline_web_approval restore", logger=log):
            cache = self._panel._mnemonic_cache()
            controls = b["controls"]
            for key, ctrl in (
                ("send", self._panel.send_control),
                ("stop", self._panel.stop_control),
                ("clear", self._panel.clear_control),
            ):
                if key in controls:
                    model = ctrl.getModel() if ctrl else None
                    if not model:
                        continue
                    label, enabled = controls[key]
                    relabel_button(ctrl, label, cache)
                    model.Enabled = enabled
            if self._panel.status_control and "status_text" in b and self._panel.status_control.getText() == _("Waiting for approval…"):
                self._panel.status_control.setText(b["status_text"])
        ev.approved = approved
        ev.query_override = query_override
        if approved and query_override is not None:
            log.debug("finish_inline_web_approval: approved with query_override len=%d", len(query_override))
        ev.set()
        if on_done is not None:
            on_done(approved)

    def _on_http_server_started(self, url: str = "", **kwargs: Any) -> None:
        from plugin.framework.i18n import _

        self._post_server_status((_("MCP server started") + " " + url).strip())

    def _on_http_server_stopped(self, **kwargs: Any) -> None:
        from plugin.framework.i18n import _

        self._post_server_status(_("MCP server stopped"))

    def _on_mcp_trouble(self, **kwargs: Any) -> None:
        # Weight: a top-level import would pull the HTTP server and tunnel modules
        # into the panel import.
        from plugin.framework.i18n import _
        from plugin.mcp_server import mcp_trouble

        if self._torn_down():
            return

        def _write() -> None:
            if self._torn_down():
                return
            # Tip: don't overwrite the status of a running send or approval.
            if self._panel._send_busy or self._panel._approval_event is not None:
                return
            # Read here, not when the event is emitted: the tunnel can change
            # state on a worker before this runs on the main thread.
            text = mcp_trouble()
            if text:
                self._last_mcp_trouble = text
                self._panel._set_status(text)
            elif self._last_mcp_trouble and self._panel.status_control and self._panel.status_control.getText() == self._last_mcp_trouble:
                # Leave a later write (send, start toast, …) in place.
                self._last_mcp_trouble = ""
                self._panel._set_status(_("Ready"))

        self.post_to_main(_write)

    def _post_server_status(self, text: str) -> None:
        """MCP start/stop goes to the status line; a modal box would eat typed prompts."""
        if self._torn_down():
            return

        def _write() -> None:
            if self._torn_down():
                return
            # Tip: don't overwrite the status of a running send or approval.
            if self._panel._send_busy or self._panel._approval_event is not None:
                return
            self._panel._set_status(text)

        self.post_to_main(_write)

    def _on_mcp_request(self, tool: str = "", args: Any = None, method: Any = None, **kwargs: Any) -> None:
        """Handle MCP request events from the bus (background thread)."""
        if self._torn_down():
            return

        from plugin.chatbot.tool_loop_actions import current_turn

        # MCP events run on HTTP workers; _mcp_turn_lock guards _last_mcp_turn against UI teardown.
        rid = str(kwargs.get("req_id", ""))
        turn = current_turn(self._panel)
        with self._panel._mcp_turn_lock:
            if self._torn_down():
                return
            kept = {k: v for k, v in self._panel._last_mcp_turn.items() if getattr(v, "alive", False)}
            kept[rid] = turn
            self._panel._last_mcp_turn = kept

        fmt_str = format_tool_call_for_display(tool, args, method)
        log.debug(f"MCP Request (hidden from UI, level=logging.DEBUG): {fmt_str}")

    def _on_mcp_result(self, tool: str = "", result_snippet: str = "", **kwargs: Any) -> None:
        """Handle MCP result events from the bus (background thread)."""
        # Drop the result once teardown has started or ctx is cleared.
        # The bus callback and the queued UI hop are different turns, so a
        # result posted before disposing still runs _append_response after
        # the panel is gone.
        if self._torn_down():
            return

        # Each request is stored on _last_mcp_turn[rid]; one shared last id
        # would drop the earlier of two concurrent MCP requests.
        from plugin.chatbot.tool_loop_actions import TurnController, current_turn

        rid = str(kwargs.get("req_id", ""))
        with self._panel._mcp_turn_lock:
            last_turn = self._panel._last_mcp_turn.pop(rid, None)

        def _live() -> bool:
            return isinstance(last_turn, TurnController) and current_turn(self._panel) is last_turn and last_turn.alive

        if not _live():
            return

        def _update_ui() -> None:
            if self._torn_down():
                return
            if not _live():
                return
            try:
                from plugin.framework.i18n import _

                fmt_str = format_tool_result_for_display(tool, result_snippet, args=kwargs.get("args"))
                self._panel._append_response(_("[MCP Result]") + f" {fmt_str}\n")
            except Exception:
                log.exception("_on_mcp_result UI update error")

        try:
            # The send drain pumps main only. A post on an unpumped
            # queue sits until the drain ends, so an MCP result during Send
            # never reaches the sidebar until the turn is over.
            from plugin.framework.queue_executor import main

            main.post_or_run(_update_ui)
        except Exception:
            log.exception("_on_mcp_result post error")
