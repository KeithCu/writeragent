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
"""Chat sidebar panel logic: send/tool loop and button listeners.

SendButtonListener drives the streaming tool-calling loop (composing SendHandlersMixin and
ToolCallingMixin). StopButtonListener and ClearButtonListener are wired by
panel_factory. ChatSession lives in chat_session.py. UNO UI element factory
and XDL wiring remain in panel_factory.py.
"""

from __future__ import annotations

import logging
import threading
import uno
from plugin.chatbot.chat_session import ChatSession, append_slash_local_message
from plugin.chatbot.dialogs import query_text as read_query_text, set_model_enabled
from plugin.chatbot.send_handlers import SendHandlersMixin, dispatch_sidebar_send
from plugin.chatbot.tool_loop import ToolCallingMixin
from plugin.chatbot.tool_loop_actions import (
    assign_send_outcome,
    abort_turn,
    running_turn,
    current_turn,
    begin_send_turn,
    clear_pending_audio_wav,
    drop_turn,
    finalize_sidebar_assistant_response,
    send_outcome_is_error,
    send_outcome_terminal_display,
)

from plugin.framework.errors import suppress_disposed, DocumentDisposedError
from plugin.framework.logging import update_activity_state, note_activity
from plugin.framework.queue_executor import MainThread, main
from plugin.framework.text_tokens import utf16_units
from plugin.framework.send_cancellation import (
    SendCancellation,
    agent_session,
    get_current_send_cancellation,
    is_cancelled,
    send_scope,
)
from plugin.chatbot.send_state import spawn_scope
from plugin.chatbot.record_gesture import (
    RecordGesture,
    gesture_action,
    gesture_lost_release,
    gesture_press,
    gesture_release,
    hands_free_status_text,
)

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable
    from plugin.framework.client.llm_client import LlmClient

# Recording shipped unless built with --no-recording (see scripts/build_oxt.py); only this import gates recording.
_AudioRecorderCls: type[Any] | None
try:
    from plugin.chatbot.audio_recorder import AudioRecorder as _AR

    _AudioRecorderCls = _AR
except ImportError:
    _AudioRecorderCls = None
HAS_RECORDING = _AudioRecorderCls is not None


from plugin.chatbot.grammar_status import (
    format_grammar_status,
    is_grammar_status,
)
from plugin.chatbot.chat_sidebar_mode import (
    SidebarModeController,
    SidebarModeFlags,
    mode_from_selector_with_flags,
    CHAT_MODE_CHAT,
)
from plugin.chatbot.panel_events import PanelEventsController, relabel_button
from plugin.chatbot.panel_voice import (
    PanelVoiceController,
    is_tts_speaking,
    join_voice_text,
    stop_tts,
    stop_playback_if_speaking,
    strip_audio_from_last_user_message,
)
from plugin.chatbot.slash_commands import (
    KEY_MODIFIER_SHIFT,
    KEY_RETURN,
    try_dispatch_slash_on_send_click,
    SlashRun,
    build_slash_answer_query,
    parse_slash_text,
    plan_slash,
    run_slash_command,
    run_slash_compact,
    slash_answer_is_local_only,
    slash_run_needs_send,
    SlashResult,
)


from plugin.framework.uno_listeners import (
    BaseActionListener,
    BaseKeyListener,
    BaseMouseListener,
    BaseTextListener,
)
from plugin.chatbot.send_state import (
    ButtonAction,
    CancelRecordingEffect,
    SendButtonState,
    SendEvent,
    SendEventKind,
    SendMode,
    StartCaptureEffect,
    StartSendEffect,
    StopCaptureEffect,
    StopSendEffect,
    UpdateUIEffect,
    next_state as send_next_state,
)
from plugin.chatbot.sidebar_state import SidebarCompositeState

log = logging.getLogger(__name__)


def _place_control_caret_at_end(control: Any) -> None:
    """Place the caret at the end of *control*'s text.

    LibreOffice Selection counts UTF-16 units (UnoEditControl::setSelection
    passes the offsets through, toolkit/source/controls/unocontrols.cxx:386;
    ImpVclMEdit::SetSelection walks the UTF-16 string,
    vcl/source/edit/vclmedit.cxx:496-532).
    """
    if not control:
        return
    model = control.getModel()
    if model and hasattr(control, "setSelection"):
        text = model.Text or ""
        length = utf16_units(text)
        control.setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", length, length))


_LABEL_ACTION_MAP = {
    "Send": ButtonAction.SEND,
    "Record": ButtonAction.RECORD,
    "Stop Rec": ButtonAction.STOP_REC,
}


_COMPATIBLE_DOC_TYPES = frozenset({"writer", "calc", "draw", "impress"})


# ---------------------------------------------------------------------------
# QueryTextListener - dynamic button toggling
# ---------------------------------------------------------------------------


class QueryTextListener(BaseTextListener):
    send_listener: Any

    def __init__(self, send_listener: Any) -> None:
        # The main SendButtonListener holds the send state this listener reads.
        self.send_listener = send_listener

    def on_text_changed(self, rEvent: Any) -> None:
        # Disposing must drop this listener from the Ask control, or a
        # late text event dispatches TEXT_UPDATED into a dead panel.
        if self.send_listener._panel_teardown:
            return
        # Missing source or model skips TEXT_UPDATED for that keystroke instead of raising.
        source = getattr(rEvent, "Source", None)
        model: Any = getattr(source, "Model", None) if source is not None else None
        if not model and source is not None:
            getter: Any = getattr(source, "getModel", None)
            model = getter() if callable(getter) else None
        if model is None:
            return
        raw = model.Text or ""
        text = raw.strip()

        popup = self.send_listener.slash_popup
        if popup is not None:
            try:
                if popup.on_query_text(raw) is True:
                    return
            except Exception:
                log.exception("[SLASH-OV] query_text on_query_text raised")
        self.send_listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=bool(text)))


def query_enter_triggers_primary_send(key_code: int, modifiers: int) -> bool:
    """True when this key event should run the same primary action as Send (Enter without Shift)."""
    return bool(key_code == KEY_RETURN and (modifiers & KEY_MODIFIER_SHIFT) == 0)


_CHAT_ENTER_SENDS = "chatbot.chat_enter_key_sends_message"


class QueryKeyListener(BaseKeyListener):
    """Enter in the query field triggers Send when enabled in Settings (Shift+Enter inserts a newline)."""

    send_listener: Any

    def __init__(self, send_listener: Any) -> None:
        self.send_listener = send_listener

    def on_key_pressed(self, e: Any) -> None:
        # Popup Enter must not also Send: when the popup handles the key, this listener stops here.
        popup = self.send_listener.slash_popup
        if popup is not None and popup.handle_key(e.KeyCode, e.Modifiers) is True:
            return
        if not query_enter_triggers_primary_send(e.KeyCode, e.Modifiers):
            return
        from plugin.framework.config import get_config

        if not get_config(_CHAT_ENTER_SENDS):
            return
        sc = self.send_listener.send_control
        if not sc or not sc.getModel():
            return
        if not sc.getModel().Enabled:
            try_dispatch_slash_on_send_click(self.send_listener)
            return
        # Enter in the query box sends only when the button label is
        # "Send". Enabled alone is not enough: an empty box reads "Record"
        # (Enter would start recording), "Stop Rec" while recording would
        # stop and send, and "Accept" is inline approval.
        if self.send_listener._button_action != ButtonAction.SEND:
            return
        self.send_listener.on_action_performed(e)


# ---------------------------------------------------------------------------
# SendButtonListener - handles Send button click with tool-calling loop
# ---------------------------------------------------------------------------


def _chunk_text(turn: Any, text: str, role: str, *, strip_non_assistant: bool, literal: bool = False) -> str:
    """Plain text for one sidebar chunk. The stripper lives on the turn.

    With ``literal=True``, any text held by the stripper is released first and
    *text* is returned unchanged so permission commands containing ``<`` or
    ``<style>`` are not stripped or swallowed.
    """
    from plugin.framework.html_stripper import strip_html_tags

    stripper = turn.stripper
    if literal:
        held = stripper.finalize() if role == "assistant" and stripper is not None else ""
        return held + text
    if role == "assistant" and stripper is not None:
        return stripper.feed(text)
    if role == "assistant" or strip_non_assistant:
        return strip_html_tags(text)
    return text


def skip_legacy_assistant_stream_chunk(text: str) -> bool:
    """True for plain-sidebar ``AI:`` lines that RichTextControl replaces with ``Assistant:``."""
    if not text:
        return False
    from plugin.chatbot.rich_text import strip_legacy_ai_label

    stripped = text.strip()
    # Only a label with nothing after it is skipped. panel._append_response
    # runs this on every 250 ms batch before fold_chunk, so skipping a bare
    # "AI" or any "AI:..." up to 12 chars drops model text from the screen
    # and the session.
    return not strip_legacy_ai_label(stripped).strip() and stripped.upper().startswith("AI:")


def _continue_do_send(
    host: Any,
    query_text: str,
    model: Any,
    doc_type_label: str,
    slash_transcript_line: str | None,
) -> None:
    """Dispatch a resolved query after any voice transcription completes."""
    if dispatch_sidebar_send(host, host._selector_mode(), query_text, model, doc_type_label):
        return

    # Agent backend: an external agent replaces the built-in LLM. There is no
    # builtin fallback: a failure here reports the error and ends the send, so
    # one Send never starts a second, builtin turn.
    try:
        from plugin.framework.config import get_config
        from plugin.acp.registry import normalize_backend_id

        agent_backend_id = normalize_backend_id(get_config("agent_backend.backend_id"))
        if agent_backend_id and agent_backend_id != "builtin":
            log.info("_do_send: using agent backend %s", agent_backend_id)
            host._send_handlers._do_send_via_agent_backend(
                query_text, model, doc_type_label, user_transcript_text=slash_transcript_line
            )
            return
    except Exception as exc:
        from plugin.framework.i18n import _

        log.exception("_do_send: agent backend check failed")
        host._fail_send(
            _("[Agent backend error: {0}]").format(exc),
            restore_query=slash_transcript_line or query_text,
        )
        return

    # Regular Chat with Tools or Streams
    host._tool_calling._do_send_chat_with_tools(
        query_text,
        model,
        doc_type_label,
        user_transcript_text=slash_transcript_line,
    )


class SendButtonListener(BaseActionListener):
    """Listener for the Send button - runs chat with document, supports tool-calling."""

    ctx: Any
    frame: Any
    frame_session: Any
    send_control: Any
    stop_control: Any
    clear_control: Any
    query_control: Any
    response_control: Any
    image_model_selector: Any
    model_selector: Any
    status_control: Any
    session: ChatSession
    chat_mode_selector: Any
    aspect_ratio_selector: Any
    base_size_input: Any
    sidebar_mode_flags: SidebarModeFlags
    apply_sidebar_mode: Callable[[str], None] | None
    ensure_path_fn: Any
    client: LlmClient | None
    initial_doc_type: str | None
    cached_doc_type: str | None
    cached_uno_services: frozenset[str] | None
    _stop_requested_fallback: bool
    _orphan_send_outcome: Any
    _stt_inflight: bool
    _stt_kill: Any
    _active_mode: str
    _mode_topic: str
    _librarian_suggested_user_name_fetched: bool
    _button_action: ButtonAction
    _stop_button_action: ButtonAction
    _clear_button_action: ButtonAction
    _subscriptions: list[tuple[Any, str, Any]]
    audio_wav_path: str | None
    _acp_backend: Any
    _acp_backend_id: str | None
    _acp_turn_session: Any
    _mcp_off_notice_shown: bool
    _approval_event: Any
    _approval_on_done: Any
    slash_popup: Any
    _skip_agent_undo_after: bool
    clear_listener: Any
    rich_text_widget: Any
    _rich_plain_fallback_warned: bool
    queue_executor: MainThread
    audio_recorder: Any
    sidebar_state: SidebarCompositeState
    _record_gesture: RecordGesture
    _panel_teardown: bool
    _wait_for_take: bool
    _turn: Any
    _tool_loop_interpreter: Any
    _last_mcp_turn: dict[str, Any]
    _mcp_turn_lock: threading.Lock
    _stop_mouse_listener: Any
    _record_mouse_listener: Any
    _voice: PanelVoiceController
    _events: PanelEventsController
    _sidebar_mode: SidebarModeController
    _send_handlers: Any
    _tool_calling: Any

    def __init__(
        self,
        ctx: Any,
        frame: Any,
        send_control: Any,
        stop_control: Any,
        query_control: Any,
        response_control: Any,
        image_model_selector: Any,
        model_selector: Any,
        status_control: Any,
        session: Any,
        chat_mode_selector: Any = None,
        aspect_ratio_selector: Any = None,
        base_size_input: Any = None,
        ensure_path_fn: Any = None,
        clear_control: Any = None,
    ) -> None:
        self.ctx = ctx
        self.frame = frame
        self.frame_session = None
        self.send_control = send_control
        self.stop_control = stop_control
        self.clear_control = clear_control
        self.query_control = query_control
        self.response_control = response_control
        self.image_model_selector = image_model_selector
        self.model_selector = model_selector
        self.status_control = status_control
        self.session = session
        self.chat_mode_selector = chat_mode_selector
        self.aspect_ratio_selector = aspect_ratio_selector
        self.base_size_input = base_size_input

        self.sidebar_mode_flags = SidebarModeFlags()
        self.apply_sidebar_mode = None
        self.ensure_path_fn = ensure_path_fn
        self.initial_doc_type = None  # Set by wire_chatpanel_controls
        self.cached_doc_type = None
        self.cached_uno_services = None
        self._stop_requested_fallback = False
        self._orphan_send_outcome = None
        self._send_cancellation: SendCancellation | None = None
        self._stt_inflight = False
        self._stt_kill = None
        self._stt_defer_close: bool = False
        self._stt_pending_close: Callable[[BaseException | None], None] | None = None
        self._active_mode = ""
        self._mode_topic = ""
        self._librarian_suggested_user_name_fetched = False
        self._button_action = ButtonAction.RECORD
        self._stop_button_action = ButtonAction.IGNORE
        self._clear_button_action = ButtonAction.IGNORE
        self._subscriptions = []
        self._sidebar_mode = SidebarModeController(self)
        self.client = None
        self.audio_wav_path = None
        # The CLI for this sidebar. Stop uses the cancel scope.
        self._acp_backend = None
        self._acp_backend_id = None
        self._acp_turn_session = None
        self._mcp_off_notice_shown = False
        self._button_mnemonics: dict[str, str] = {}
        # Session I/O handles for the tool-loop interpreter (not FSM control state).
        # The queue, stripper, and document model live on ``_turn``.
        self._turn = None
        self._tool_loop_interpreter = None
        self._last_mcp_turn = {}
        self._mcp_turn_lock = threading.Lock()
        self._approval_event = None
        self._approval_on_done = None
        self._approval_ui_backup: dict[str, Any] | None = None
        self._approval_query_for_engine: str | None = None
        self._dispatch_reenter: list[SendEvent] | None = None
        self._stop_mouse_listener = None
        self._record_mouse_listener = None
        self.slash_popup = None
        self._skip_agent_undo_after = False
        self.clear_listener = None
        self.rich_text_widget = None
        self._rich_plain_fallback_warned = False
        self.queue_executor = main
        self._voice = PanelVoiceController(self)
        if HAS_RECORDING:
            assert _AudioRecorderCls is not None
            self.audio_recorder = _AudioRecorderCls()
            self.audio_recorder.set_auto_stop_callbacks(
                on_auto_stop=lambda: self.queue_executor.post(self._voice.on_audio_auto_stop),
                on_silence_progress=lambda ms: self.queue_executor.post(self._voice.on_audio_silence_progress, ms),
                on_error=lambda msg: self.queue_executor.post(self._voice.on_audio_recorder_error, msg),
                on_device_ready=lambda: self.queue_executor.post(self.audio_recorder.apply_device_ready),
                on_capture_stopped=lambda path: self.queue_executor.post(self._voice.on_capture_stopped, path),
            )
        else:
            self.audio_recorder = None
        audio_supported = self.audio_recorder is not None and self.audio_recorder.is_supported()

        send_initial = SendButtonState(mode=SendMode.IDLE, has_text=False, has_audio=False, audio_supported=audio_supported)
        self.sidebar_state = SidebarCompositeState(send=send_initial, tool_loop=None)
        # Hands-free Record is a panel flag. The send FSM stays timer-free.
        self._record_gesture = RecordGesture()
        self._wait_for_take = False
        # Set at the start of disposing so a drain still on the stack skips
        # status, TTS, and a sticky re-record after ctx is cleared.
        self._panel_teardown = False
        self._events = PanelEventsController(self)

        # Subscribe to MCP/tool bus events
        try:
            from plugin.framework.event_bus import get_event_bus

            # get_tools() may have to bootstrap, and bootstrap only runs on the
            # Python main thread. A Chat deck opened by an outside URP dispatch
            # builds this listener on a PyUNO Dummy thread before bootstrap has
            # run, and get_tools() raised BOOTSTRAP_OFF_THREAD here. Defer the
            # MCP subscription to the main thread in that case.
            if self._events.mcp_subscribe_must_defer():
                self._events.post_to_main(self._events.subscribe_mcp_events)
            else:
                self._events.subscribe_mcp_events()
            self._subscribe(get_event_bus(), "grammar:status", self._on_grammar_status)
        except Exception:
            log.exception("SendButtonListener event subscribe error")

        self._send_handlers = SendHandlersMixin(self)
        self._tool_calling = ToolCallingMixin(self)

    def _subscribe(self, bus: Any, event: str, handler: Any) -> None:
        """Track subscriptions for clean teardown in disposing.

        Keep the bus object: ``services.events`` can differ from ``get_event_bus()``,
        and unsubscribing the wrong one leaves a closed panel subscribed.
        """
        if bus is None:
            return
        self._subscriptions.append((bus, event, handler))
        bus.subscribe(event, handler, weak=True)

    def set_rich_text_widget(self, widget: Any) -> None:
        """Enable RichTextControl sidebar rendering via hidden-doc formatted copy."""
        self.rich_text_widget = widget
        log.info("[RICH-CONTROL] SendButtonListener.set_rich_text_widget called")

    def rerender_rich_text_session(self) -> bool:
        """Paint the control from the session message list.

        Called after streaming completes so the hidden Writer shows the
        committed messages, not the plain chunks that were painted while the
        open row was growing.

        True only when that paint ran. False leaves the control as it is so a
        held stripper leftover can still be appended.
        """
        widget = self.rich_text_widget
        if widget is None:
            return False
        try:
            return bool(widget.rerender_last_assistant_if_html(self.session))
        except Exception:
            log.exception("rerender_rich_text_session (rich control) failed")
            return False

    @property
    def stop_requested(self) -> bool:
        # Stop writes cancel on _send_cancellation and sets _stop_requested_fallback;
        # assigning stop_requested is not the cancel API.
        scope = self._send_cancellation
        if is_cancelled(scope):
            return True
        return self._stop_requested_fallback

    def set_session(self, session: Any) -> None:
        """Swap the visible session after the in-flight turn has been aborted.

        Mode changes call abort_turn before swapping session so in-flight replies land on the old transcript.
        """
        abort_turn(self)
        self.session = session
        self.client = None  # Force client recreation if needed, though they usually share same config

    def hide_popup(self) -> None:
        popup = self.slash_popup
        hide = getattr(popup, "hide", None)
        if callable(hide):
            hide()

    def clear_ask(self) -> None:
        from plugin.chatbot.dialogs import set_control_text

        set_control_text(self.query_control, "")
        self.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=False))

    def append_output(self, text: str) -> None:
        """Show slash /help and similar lines in the transcript (not an LLM turn).

        Persists a closed assistant row on ``session.messages`` so repaints and the
        next chat turn keep the text. Local rows use ``_slash_local`` and are
        omitted from ``messages_for_llm``.
        """
        session = self.session
        if session is None:
            log.warning("append_output with no session; falling back to response control")
            response = self.response_control
            if response is None:
                return
            from plugin.chatbot.dialogs import get_control_text, set_control_text

            current = get_control_text(response)
            set_control_text(response, current + text)
            self._scroll_response_to_bottom()
            return
        if not append_slash_local_message(session, text):
            return

        def _paint() -> None:
            widget = self.rich_text_widget
            if widget is not None:
                turn = running_turn(self)
                if turn is not None and turn.session is session:
                    widget.stream_session(session)
                else:
                    widget.paint_session(session)
                return
            response = self.response_control
            if response is None:
                return
            from plugin.chatbot.dialogs import set_control_text
            from plugin.chatbot.rich_text_paste import plain_transcript_text

            set_control_text(response, plain_transcript_text(session))
            self._scroll_response_to_bottom()

        self._run_rich_ui(_paint)

    def clear_chat(self) -> None:
        if self.clear_listener is not None:
            self.clear_listener.on_action_performed(None)
        elif self.session is not None:
            self.session.clear()

    def stop_in_flight(self) -> None:
        StopButtonListener(self).on_action_performed(None)

    def slash_document_model(self) -> Any:
        return self.get_document_model(log_failure=False)

    def slash_run_rewrite(self, instruction: str) -> None:
        """Edit Selection with a preset instruction (sidebar frame document)."""
        from plugin.chatbot.selection import do_selection_action_for_document
        from plugin.framework.i18n import _

        model = self.get_document_model(log_failure=True)
        if not model:
            self.append_output("\n" + _("[No compatible LibreOffice document found.]") + "\n")
            return
        do_selection_action_for_document(
            self.ctx,
            model,
            True,
            preset_instruction=instruction,
            allow_whole_document=True,
            sidebar_notify=lambda msg: self.append_output("\n" + msg + "\n"),
            host=self,
        )

    def slash_agent_edit_in_flight(self) -> bool:
        from plugin.framework.async_drain_guard import get_drain_owner

        return self.sidebar_state.send.is_busy or get_drain_owner() is not None

    def run_slash_formula(self, description: str) -> None:
        from plugin.chatbot.slash_undo_formula import run_slash_formula_worker
        from plugin.framework.doc_type import DocumentType, get_document_type
        from plugin.framework.i18n import _

        model = self.get_document_model(log_failure=True)
        if not model:
            self.append_output("\n" + _("[No compatible LibreOffice document found.]") + "\n")
            return
        if get_document_type(model) != DocumentType.CALC:
            self.append_output("\n" + _("Only in Calc") + "\n")
            return
        run_slash_formula_worker(self, ctx=self.ctx, model=model, description=description)

    def _set_status(self, text: str) -> None:
        """Update the status field in the sidebar (read-only TextField).
        Uses setText() (XTextComponent) to write directly to the control/peer,
        bypassing model→view notifications which can desync after document edits."""
        with suppress_disposed(f"_set_status({text})", logger=log):
            if self.status_control:
                self.status_control.setText(text)
            else:
                log.debug("_set_status: NO CONTROL for '%s'" % text)

    def _clear_grammar_status(self) -> None:
        """Clear the status field only when it still shows a grammar or language line."""
        with suppress_disposed("_clear_grammar_status", logger=log):
            if self.status_control and is_grammar_status(self.status_control.getText()):
                self._set_status("")

    def _on_grammar_status(self, **data: Any) -> None:
        """Show native grammar proofreader progress in the sidebar status field."""
        if self._panel_teardown or self.ctx is None:
            return
        # grammar:status is process-global. Without this doc-type gate a Writer
        # proofreader pass would paint "Grammar: …" on every open sidebar,
        # including Calc and Draw.
        if self.cached_doc_type != "writer":
            return

        def _write() -> None:
            if self._panel_teardown or self.ctx is None:
                return
            if data.get("phase") == "cleared":
                self._clear_grammar_status()
                return
            if self._send_busy or self._approval_event is not None:
                return
            # A check that started before grammar was turned off still reports; importing
            # grammar_settings at module top loads the whole Writer package with the panel.
            from plugin.writer.locale import grammar_settings

            if not grammar_settings.is_grammar_enabled():
                self._clear_grammar_status()
                return
            self._set_status(format_grammar_status(data))

        try:
            self.queue_executor.post_or_run(_write)
        except Exception as e:
            log.debug("_on_grammar_status failed: %s", e)

    def _scroll_response_to_bottom(self) -> None:
        """Scroll the response area to show the bottom (newest content).
        Uses XTextComponent.setSelection to place caret at end, which scrolls the view."""
        with suppress_disposed("_scroll_response_to_bottom", logger=log):
            _place_control_caret_at_end(self.response_control)

    def _run_rich_ui(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Run rich-control UI work inline on the main thread; post from workers."""
        return self.queue_executor.post_or_run(fn, *args, **kwargs)

    def render_session_messages(self, session: Any, greeting: str | None = None) -> None:
        """Draw the sidebar from ``session.messages``.

        A *greeting* that is not None becomes the greeting shown above the
        transcript (first paint, mode switch, Clear); None keeps the one the rich
        widget already shows. When the rich paint raises, the plain transcript is
        written into the rich control so it is not left stale or blank.
        """
        def _paint() -> None:
            from plugin.chatbot.dialogs import set_control_text
            from plugin.chatbot.rich_text_paste import plain_transcript_text

            widget = self.rich_text_widget
            if widget is not None:
                try:
                    widget.paint_session(session, greeting)
                except Exception:
                    log.exception("render_session_messages: rich paint failed [greeting=%s]", greeting)
                    set_control_text(widget.control, plain_transcript_text(session, greeting or ""))
                return
            control = self.response_control
            if control is None or not control.getModel():
                return
            set_control_text(control, plain_transcript_text(session, greeting or ""))
            self._scroll_response_to_bottom()

        self._run_rich_ui(_paint)

    def _project_closing_line(self, text: str, owner: Any) -> None:
        """Write a closing line onto this turn's session after ``abort``.

        The drain aborts before the send ``finally`` can report an exception,
        so ``_append_response`` would treat the line as a late chunk. The
        ``owner`` argument is the turn captured from the ``except``; a later
        ``begin_send_turn`` on the same list must not receive it.
        """
        cur = current_turn(self)
        if owner is not None:
            if cur is not None and cur is owner and owner.same_messages():
                if owner.fold_chunk(self, text, "assistant"):
                    if self.session is owner.session and owner.session is not None:
                        self.render_session_messages(owner.session)
            return
        if cur is not None:
            return
        self._start_local_error_turn(text)

    def _start_local_error_turn(self, text: str) -> None:
        # A live send owns the response area: append to it rather than abort it.
        if running_turn(self) is not None:
            self._append_response(text)
            return
        begin_send_turn(self)
        self._append_response(text)
        assign_send_outcome(self, "error")
        drop_turn(self)

    def _append_response(self, text: str, is_thinking: bool = False, role: str = "assistant", *, literal: bool = False) -> None:
        """Project ``text`` onto the session, then draw that list.

        Chunks land only while this turn is alive. Stop writes its line
        through the turn, so a stop string after abort is not a special
        paint. A message list with no live turn is not written.
        """
        turn = running_turn(self)
        if turn is None or turn.session is not self.session:
            return
        with suppress_disposed("_append_response", logger=log):
            widget = self.rich_text_widget

            def _filter_chunk() -> str | None:
                if not literal and role != "user" and skip_legacy_assistant_stream_chunk(text):
                    return None
                clean = _chunk_text(turn, text, role, strip_non_assistant=(widget is None), literal=literal)
                note_activity()
                if role == "assistant" and not clean:
                    return None
                return clean

            if widget:
                log.debug("_append_response: rich-control len=%d role=%s", len(text) if text else 0, role)
                # "AI:" is a plain-sidebar label. The paint writes Assistant: from
                # the message list, so it is not a row.
                clean_text = _filter_chunk()
                if clean_text is None:
                    return

                def _paint_from_list() -> None:
                    # Captured at send time. A post that runs after Stop or a
                    # new send dropped this turn must not fold into the next one.
                    if running_turn(self) is not turn:
                        return
                    assert clean_text is not None
                    if not turn.fold_chunk(self, clean_text, role):
                        return
                    # Append, do not repaint. paint_session on every
                    # streamed batch (about 3 a second) builds a hidden Writer
                    # doc, clears the control, and refills the whole transcript.
                    # VCL then draws from a stale layout: a blank transcript, or
                    # a gap below the last line that grows with the session.
                    # stream_session appends only the new text. The full
                    # repaint stays for load/switch, Stop, and Clear.
                    widget.stream_session(turn.session)

                self._run_rich_ui(_paint_from_list)
                return

            if not self._rich_plain_fallback_warned:
                from plugin.framework.config import get_config

                if get_config("chatbot.rich_text_control_sidebar"):
                    log.warning(
                        "[RICH-CONTROL] _append_response plain fallback while rich_text_control_sidebar enabled",
                    )
                    self._rich_plain_fallback_warned = True

            if self.response_control and self.response_control.getModel():
                from plugin.chatbot.dialogs import get_control_text, set_control_text

                clean_text = _filter_chunk()
                if clean_text is None:
                    return
                turn.fold_chunk(self, clean_text, role)
                current = get_control_text(self.response_control)
                set_control_text(self.response_control, current + clean_text)
                self._scroll_response_to_bottom()

    def get_document_model(self, *, log_failure: bool = False) -> Any | None:
        """Get the document model strictly from the frame.

        Always prefers the document bound to this sidebar's frame (same window as the user)
        instead of ``Desktop.getCurrentComponent()``, which can point at the wrong
        document if focus changes.
        """
        from plugin.framework.uno_context import get_document_from_frame

        model = get_document_from_frame(self.frame)

        cached_doc_type = self.cached_doc_type

        if model and cached_doc_type in _COMPATIBLE_DOC_TYPES:
            return model

        # Document miss logging is gated by log_failure so harmless probes stay quiet.
        if log_failure:
            if model is None:
                probe = "None"
            else:
                impl = "?"
                try:
                    impl = model.getImplementationName()
                except Exception:  # noqa: S110 - disposed UNO model probe during error log formatting
                    pass
                probe = "impl=%s doc_type=%s" % (impl, cached_doc_type) if cached_doc_type else "impl=%s" % impl
            detail_parts = [
                "has_frame=%s" % bool(self.frame),
                "cached_doc_type=%s" % cached_doc_type,
                "model_probe=%s" % probe,
            ]
            if model is not None:
                detail_parts.append("reject_reason=unsupported_or_uncached_doc_type probe=%s" % probe)
            log.error("SendButtonListener: no compatible document model for chat (%s)", "; ".join(detail_parts))
        return None

    def _mnemonic_cache(self) -> dict[str, str]:
        """Plain label -> label with the mnemonic VCL gave it (see relabel_button)."""
        return self._button_mnemonics

    def _set_button_states(self, send_enabled: bool, stop_enabled: bool) -> None:
        """Set Send/Stop enabled flags (per-control try/except so one UNO failure cannot strand the other)."""
        set_model_enabled(self.send_control, send_enabled, "set send_control enabled state")
        set_model_enabled(self.stop_control, stop_enabled, "set stop_control enabled state")
        # VCL drops mouse-up on a grey button. Clear a Record hold so the next
        # keyboard Record or Send is not swallowed and speech can stop.
        if not send_enabled:
            self._voice.apply_record_gesture(gesture_lost_release(self._record_gesture))

    @property
    def _send_busy(self) -> bool:
        return self.sidebar_state.send.is_busy

    def dispatch(self, event: SendEvent) -> None:
        """Advance the Send/Record state machine and run resulting UI effects."""
        kind = event.kind
        # Stop and aborting errors must drop sticky before SEND_COMPLETED, or
        # the turn-end hook would arm the mic again.
        if kind in (SendEventKind.STOP_CLICKED, SendEventKind.CANCEL_REC_CLICKED, SendEventKind.ERROR_OCCURRED):
            self._voice.exit_hands_free_record()
        was_busy = self.sidebar_state.send.is_busy
        tr = send_next_state(self.sidebar_state.send, event)
        self.sidebar_state = SidebarCompositeState(send=tr.state, tool_loop=self.sidebar_state.tool_loop)

        # A dispatch made from inside an effect (for example a Record start failure)
        # is queued and runs after the current effect batch finishes.
        is_reenter = self._dispatch_reenter is not None
        if not is_reenter:
            self._dispatch_reenter = []

        effect_exc: BaseException | None = None
        for effect in tr.effects:
            try:
                self._interpret_effect(effect)
            except BaseException as exc:
                log.exception("SendButtonListener._interpret_effect failed for %s", type(effect).__name__)
                effect_exc = exc
                break

        if not is_reenter:
            reenter = self._dispatch_reenter or []
            self._dispatch_reenter = None
            for nested in reenter:
                self.dispatch(nested)
        if effect_exc is not None:
            raise effect_exc

        if kind == SendEventKind.SEND_COMPLETED:
            self._voice.note_send_completed(was_busy)

    def _interpret_effect(self, effect: Any) -> None:
        """Interpret a state machine effect and apply side-effects."""
        from plugin.framework.i18n import _

        match effect:
            case UpdateUIEffect():
                # Preserve button states and labels while approval is
                # pending. Inline approval replaces Send/Clear (and Stop for
                # web search) with Accept/Reject (and Change); a late
                # UpdateUIEffect writes Accept back to Send (disabled).
                if self._approval_event is None:
                    self._button_action = _LABEL_ACTION_MAP[effect.send_label]
                    # Keep Stop enabled while this panel's TTS reads aloud so
                    # typing in Ask does not drop the playback-only Stop button
                    # (TTS is not part of SendButtonState).
                    stop_enabled = effect.stop_enabled or (self._voice.speaking and is_tts_speaking())
                    self._set_button_states(effect.send_enabled, stop_enabled)

                    if self.send_control and self.send_control.getModel():
                        with suppress_disposed("relabel send_control", logger=log):
                            relabel_button(self.send_control, _(effect.send_label), self._mnemonic_cache())

                if effect.status_text:
                    # Sticky takes share the Record transition; only the status line differs.
                    if effect.recording_status and self._record_gesture.sticky:
                        self._set_status(hands_free_status_text())
                    else:
                        self._set_status(_(effect.status_text))

            case StartCaptureEffect():
                stop_tts()
                if not self.audio_recorder:
                    return
                try:
                    self.audio_recorder.start_recording()
                except Exception as exc:
                    # Synchronous start failures (for example stub initialize) raise here and
                    # recover via ERROR_OCCURRED; background failures arrive via on_error.
                    if not isinstance(exc, RuntimeError):
                        log.exception("start_recording failed")
                    self._start_local_error_turn("\n[Audio error: %s]\n" % str(exc))
                    assert self._dispatch_reenter is not None
                    self._dispatch_reenter.append(SendEvent(SendEventKind.ERROR_OCCURRED))

            case StopCaptureEffect():
                if not self.audio_recorder:
                    return
                try:
                    path = self.audio_recorder.stop_recording()
                    if path:
                        self.audio_wav_path = path
                    elif self.audio_recorder.stop_deferred:
                        self._wait_for_take = True
                except Exception:
                    log.exception("Error stopping recording")

            case CancelRecordingEffect():
                # cleanup() stops capture and deletes the temp WAV; a stopped
                # take's path (if any) goes too, so no later send attaches it.
                self._wait_for_take = False
                if self.audio_recorder:
                    try:
                        self.audio_recorder.cleanup()
                    except Exception:
                        log.debug("audio recorder cleanup on cancel failed", exc_info=True)
                clear_pending_audio_wav(self)

            case StartSendEffect():
                # Leave the first scope in place until that child exits.
                # STT runs inside run_blocking_in_thread, which pumps the UI.
                # A second Send replaces _send_cancellation and clears the
                # stop fallback while the first Whisper child is still alive,
                # so Stop for the first send does not kill it.
                if self._stt_inflight:
                    log.info("StartSend ignored while speech-to-text is running")
                    return

                stop_tts()

                self._stop_requested_fallback = False
                assign_send_outcome(self, "ready")
                # Create the scope before posting so a Stop click between Send
                # returning and the AsyncCallback drain still latches cancel.
                # Do not bind_executor yet: cancel() would cancel_pending_work
                # and drop this posted drain, so SEND_COMPLETED never runs and
                # the button stays Stop. Bind inside _run_send_drain instead.
                scope: Any = SendCancellation()
                self._send_cancellation = scope
                if self._wait_for_take:
                    return
                # Post _run_send_drain to the next VCL tick so GTK can deliver Stop while streaming.
                self.queue_executor.post(self._run_send_drain)

            case StopSendEffect():
                log.info("Stop clicked (cancel in-flight send)")
                session = self.frame_session
                if session is not None:
                    session.note_user_wants_query()
                    session.restore_focus()

                # Mark Stop before dismissing any inline approval card so an ACP
                # card's on_done handler drops queued requests instead of opening
                # another card or submitting a stale answer.
                self._stop_requested_fallback = True
                abort_turn(self)
                stop_tts()
                scope = self._send_cancellation
                if scope is not None:
                    scope.cancel()

                # Clear any pending inline approval card and global
                # waiting_for_user flag before the following UpdateUIEffect
                # updates Send/Stop (matches disposing()).
                self._events.finish_inline_web_approval(False)

                # AI/DEV INVARIANT: Do NOT clear audio_wav_path or kill in-flight STT here.
                # If Stop is clicked while recording or transcribing, we want speech-to-text to finish
                # and populate the query box so the user's spoken words are preserved and not discarded.
                # The STT client is not registered with the send scope, so this Stop
                # does not abort transcription HTTP requests.

                from plugin.doc.peer_message import drop_listener_queue

                drop_listener_queue(self)

            case _:
                log.debug("SendButtonListener: unhandled effect type %s", type(effect).__name__)

    def on_action_performed(self, rEvent: Any) -> None:
        if not self.send_control or not self.send_control.getModel():
            return

        if self._button_action == ButtonAction.ACCEPT:
            self._events.finish_inline_web_approval(True)
            return

        # Mouse press/hold/release owns Record. ActionEvent still runs, and by
        # then the label may already say Stop Rec — handling it here would send
        # the take that the long-press just started.
        action_step = gesture_action(self._record_gesture)
        self._record_gesture = action_step.gesture
        if action_step.swallowed_action:
            return

        if self._button_action in (ButtonAction.RECORD, ButtonAction.SEND):
            stop_tts()
        if self._button_action == ButtonAction.RECORD:
            self.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
        elif self._button_action == ButtonAction.STOP_REC:
            self.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))
        elif self._button_action == ButtonAction.SEND:
            if try_dispatch_slash_on_send_click(self):
                return
            self.dispatch(SendEvent(SendEventKind.SEND_CLICKED))

    def sync_has_text_from_query(self) -> None:
        """Ask is the source of truth after SEND_COMPLETED forces has_text False.

        Completion always clears has_text, so text typed while a reply streamed,
        and the extracted-peer path that never clears Ask, then look empty. With
        recording support the button becomes Record. ERROR_OCCURRED keeps
        has_text, so an emptied Ask box would otherwise leave the button on
        Send. The FSM still forces False on completion so a missed text
        listener cannot leave has_text true on an empty box. This event
        corrects it from the control.
        """
        if self.query_control is None:
            return
        self.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=bool(read_query_text(self.query_control))))

    def _run_turn_drain(
        self,
        *,
        body: Callable[[], None],
        on_close: Callable[[], None],
        stop_before_body: bool = False,
    ) -> None:
        """Run turn drain on the UI thread, managing agent_session and deferred completion."""
        from plugin.framework.async_stream import clear_drain_capture, defer_until_drain_done

        clear_drain_capture()
        self._stt_defer_close = False
        self._stt_pending_close = None
        cm = agent_session(self._send_cancellation)
        entered = False
        exit_error: BaseException | None = None
        failed_turn: Any = None
        # Restore the caller's send when returning before the deferred
        # cm.__exit__ runs, including direct calls outside process_queue
        # (peer starts, inline posts without AsyncCallback, and tests).
        with send_scope(get_current_send_cancellation()):
            try:
                cancel_scope = cm.__enter__()
                entered = True
                cancel_scope.bind_executor(self.queue_executor)
                self._send_cancellation = cancel_scope
                stopped = self.stop_requested
                # Safe now: this callback is already running, not a pending post.
                if stop_before_body and stopped:
                    log.info("Send drain skipped (Stop before drain started)")
                    # Terminal status is "Stopped" so completion and TTS skip
                    # this turn. Leaving it at "Ready" replays the previous
                    # answer when Stop is pressed before the drain begins.
                    assign_send_outcome(self, "stopped")
                    # Drop the take. STT never starts on this path, so it
                    # cannot be kept as text. Stop Rec stores it on
                    # audio_wav_path; if Stop lands before this drain runs,
                    # nothing consumes the WAV and the next typed Send
                    # transcribes or attaches it.
                    clear_pending_audio_wav(self)
                    return
                if not stopped:
                    body()
            except Exception as e:
                exit_error = e
                failed_turn = current_turn(self)
                doc_type_for_log = self.initial_doc_type or "unknown"
                log.exception("Turn drain unhandled exception [doc: %s]", doc_type_for_log)
            finally:
                def _close_turn_drain(late_err: BaseException | None = None) -> None:
                    # Clear the scope only once the drain has finished. Doing it
                    # when the event-driven call returns would drop Stop for the
                    # rest of the turn.
                    # Drop _send_cancellation only while the panel is still alive.
                    # An inner finally that clears it after disposing cancelled that
                    # scope leaves a late reader with None on a dead panel.
                    if entered and not self._panel_teardown:
                        self._send_cancellation = None
                    err = late_err if late_err is not None else exit_error
                    turn_for_err = current_turn(self) if late_err is not None else failed_turn
                    if entered:
                        try:
                            if err is None:
                                cm.__exit__(None, None, None)
                            else:
                                cm.__exit__(type(err), err, err.__traceback__)
                        except Exception:
                            log.exception("turn drain agent_session close failed")
                    if err is not None and not self._panel_teardown:
                        # The tool-loop epilogue already aborted the turn, so
                        # _append_response would treat this as a late chunk.
                        # After dispose the turn is aborted and nothing reads the
                        # outcome or renders the line.
                        self._project_closing_line("\n\n[Error: %s]\n" % str(err), turn_for_err)
                        assign_send_outcome(self, "error")
                    on_close()

                if self._stt_defer_close and exit_error is None:
                    self._stt_pending_close = _close_turn_drain
                else:
                    def _close_unless_stt_inflight() -> None:
                        # Stop can end the drain while native-audio fallback STT
                        # still owns _stt_inflight. StartSendEffect refuses every
                        # send until that clears, so closing now would show Ready
                        # and strand the next Send on Busy. Park the close;
                        # start_stt_worker's main-thread finish runs it.
                        if self._stt_inflight and exit_error is None:
                            self._stt_pending_close = _close_turn_drain
                        else:
                            _close_turn_drain()

                    defer_until_drain_done(_close_unless_stt_inflight)

    def _run_send_drain(self) -> None:
        """Run ``_do_send`` on a VCL tick after Send ``actionPerformed`` returns."""
        # A drain posted before StartSend learned STT was in flight must not
        # clear the first send's scope or dispatch SEND_COMPLETED under it.
        if self._stt_inflight:
            log.info("Nested send drain ignored during speech-to-text")
            return
        self._run_turn_drain(body=self._do_send, on_close=lambda: self._close_turn_ui(speak=True), stop_before_body=True)

    def _close_turn_ui(self, *, speak: bool) -> None:
        """SEND_COMPLETED or ERROR_OCCURRED, optional TTS, and drop_turn after stream drain."""
        from plugin.framework.i18n import _
        from plugin.doc.peer_message import kick_pending_peer_starts

        update_activity_state("")
        try:
            # Dispose runs inside this drain, then sets ctx to None. The
            # completion dispatch writes the status line, and the rest starts
            # TTS or arms the mic on a dead panel.
            if not self._panel_teardown:
                # Stop during set-up returns before any stream starts, so
                # on_stopped never runs. Close and paint the stop row here;
                # close_stopped and finalize_sidebar_assistant_response are
                # no-ops when a stream Stop already ran them.
                turn = current_turn(self)
                if (
                    self.stop_requested
                    and turn is not None
                    and turn.awaiting_reply()
                    and not send_outcome_is_error(self)
                ):
                    turn.close_stopped(self)
                    assign_send_outcome(self, "stopped")
                    finalize_sidebar_assistant_response(self, allow_rerender=False)
                terminal = send_outcome_terminal_display(self)
                if speak:
                    clear_pending_audio_wav(self)
                if terminal == "Error":
                    self.dispatch(SendEvent(SendEventKind.ERROR_OCCURRED))
                    # ERROR_OCCURRED keeps has_text, so an emptied Ask box would
                    # otherwise leave the button on Send.
                    self.sync_has_text_from_query()
                else:
                    self.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
                    self.sync_has_text_from_query()
                    if speak:
                        self._voice.speak_reply()
                    elif terminal:
                        self._set_status(_(terminal))
                    self._voice.flush_sticky_restart()
        finally:
            # drop_turn and kick_pending_peer_starts run under finally.
            # An early return when content_to_speak is empty (or a TTS
            # exception) skips them and leaks the turn, including Stop
            # with TTS enabled.
            strip_audio_from_last_user_message(self, speak=speak)
            from plugin.doc.agent_undo import record_agent_turn_after

            turn = current_turn(self)
            if turn is not None and turn.model is not None and not self._skip_agent_undo_after:
                record_agent_turn_after(turn.model)
            self._skip_agent_undo_after = False
            # Spoken text was copied above. Later callbacks must not find this turn.
            drop_turn(self)
            kick_pending_peer_starts()

    def close_selection_run(self) -> None:
        """Close an armed selection run: clear cancellation, SEND_COMPLETED, and kick peer turns.

        Selection is not a chat turn, so this does not run ``_close_turn_ui`` (drop turn, TTS,
        agent undo); the edit path records undo itself. SEND_COMPLETED forces has_text False;
        sync_has_text_from_query restores typed Ask text. The peer kick is required because
        Calc and Draw finish after the idle hook has already skipped.
        """
        self._send_cancellation = None
        self._stop_requested_fallback = False
        if not self._panel_teardown and self.sidebar_state.send.is_busy:
            self.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
            self.sync_has_text_from_query()
            self._voice.flush_sticky_restart()
        from plugin.doc.peer_message import kick_pending_peer_starts

        kick_pending_peer_starts()

    def _set_query(self, text: str) -> None:
        if self.query_control and self.query_control.getModel():
            from plugin.chatbot.dialogs import set_control_text

            set_control_text(self.query_control, text)

    def _place_query_caret_at_end(self) -> None:
        """Put the Ask caret at the end after a programmatic rewrite.

        setText leaves the caret at the start (ImpVclMEdit::SetText ends with
        SetSelection(TextSelection()), vcl/source/edit/vclmedit.cxx:415-422),
        so the next keys would land in front of the restored draft.
        """
        with suppress_disposed("_place_query_caret_at_end", logger=log):
            _place_control_caret_at_end(self.query_control)

    def _restore_query_text(self, text: str) -> None:
        """Put text back in the Ask box after a send returns early (Stop, STT error).

        _do_send clears the Ask box before transcription, so restored text goes
        in front of anything typed since. Nothing to restore, or the same
        string already in the box, is left alone so a failed transcription
        does not rewrite a draft the user is typing, and a second restore
        does not duplicate it.
        """
        current = read_query_text(self.query_control)
        if not text or current == text:
            return
        self._set_query(join_voice_text(text, current))
        self._place_query_caret_at_end()

    def _append_query_text(self, text: str) -> None:
        """Append text to whatever is in Ask now. Used when Ask was never emptied."""
        if not text:
            return
        current = read_query_text(self.query_control)
        joined = join_voice_text(current, text)
        if joined == current:
            return
        self._set_query(joined)
        self._place_query_caret_at_end()

    def _fail_send(
        self,
        message: str = "",
        *,
        set_status_text: bool = True,
        restore_query: str | None = None,
    ) -> None:
        """Helper for error returns during send: appends error text, updates terminal status, optionally sets status control and restores query."""
        from plugin.framework.i18n import _

        if message:
            self._append_response("\n" + message + "\n")
        assign_send_outcome(self, "error")
        if set_status_text:
            self._set_status(_("Error"))
        if restore_query is not None:
            self._restore_query_text(restore_query)

    def _require_send_document(self) -> tuple[Any, str] | None:
        """Resolve compatible document model and cached document type for send.

        Returns (model, doc_type_label) on success, or None on failure (logging and failing send).
        """
        from plugin.framework.i18n import _

        self._set_status(_("Getting document..."))
        log.debug("_require_send_document: getting document model...")
        # 1. Get document model
        model = self.get_document_model(log_failure=True)
        if not model:
            self._fail_send(
                _("[No compatible LibreOffice document (Writer, Calc, or Draw) found in the active window.]"),
                set_status_text=False,
            )
            return None
        log.debug("_require_send_document: got document model OK")

        doc_type_label = self.cached_doc_type
        log.debug("_require_send_document: document type (cached): %s", doc_type_label)
        assert doc_type_label is not None
        return model, doc_type_label

    def _read_and_clear_query(self) -> str | None:
        """Read query from Ask box and clear it if non-empty or has audio.

        Returns stripped query string, or None if send should return early.
        """
        from plugin.framework.i18n import _

        # Get user query and clear field (before loading tools, so direct-image path can return early)
        query_text = read_query_text(self.query_control)

        # Audio implies we have input even if text is empty.
        # Stop Rec sets has_audio and always starts a send; fail explicitly
        # when the WAV path is missing so the click does not silently no-op.
        if not query_text and not self.audio_wav_path:
            if self.sidebar_state.send.has_audio:
                log.warning("_do_send: Stop Rec finished without a WAV path")
                self._fail_send(
                    _("[Audio error: recording stopped without a sound file.]"),
                    set_status_text=True,
                )
                return None
            # Mark outcome ready so the UI updates, and rely on message-count
            # tracking to suppress TTS when no new message was added. An
            # empty-query return that leaves outcome None displays as "" and
            # skips _set_status in _close_turn_ui (status stays "Getting
            # document…") and speaks the prior turn's reply.
            assign_send_outcome(self, "ready")
            return None

        self._set_query("")
        session = self.frame_session
        if session is not None:
            session.note_user_wants_query()
        # Send button click leaves focus on Send; keep the query field
        # ready for the next question (reveal/scroll must not win later).
        if hasattr(self.query_control, "setFocus"):
            self.query_control.setFocus()
        return query_text

    def _selector_mode(self) -> str:
        return mode_from_selector_with_flags(self.chat_mode_selector, self.sidebar_mode_flags)

    def _begin_send(self) -> tuple[Any, str] | None:
        from plugin.framework.i18n import _

        begin_send_turn(self)
        self._set_status(_("Starting..."))
        update_activity_state("do_send", status_control=self.status_control)
        if self.ensure_path_fn:
            self.ensure_path_fn(self.ctx)
        doc_info = self._require_send_document()
        if doc_info is not None:
            if (started := current_turn(self)) is not None:
                started.model = doc_info[0]
                from plugin.doc.agent_undo import record_agent_turn_before

                record_agent_turn_before(doc_info[0])
        return doc_info

    def _do_send(self) -> None:

        # A pump re-entry during Whisper must not abort the turn in flight or clear the WAV.
        if self._stt_inflight:
            log.info("_do_send re-entered during speech-to-text; the first Stop still applies")
            return

        log.info("=== _do_send START ===")

        peek_text = read_query_text(self.query_control)

        parsed = parse_slash_text(peek_text)
        slash_cmd = None
        slash_arg = ""
        planned = None
        if parsed is not None:
            slash_cmd, slash_arg = parsed
            planned = plan_slash(slash_cmd, self)
            if not slash_run_needs_send(planned):
                if run_slash_command(slash_cmd, self, slash_arg, from_popup=False) is SlashResult.HANDLED:
                    assign_send_outcome(self, "ready")
                    return

        doc_info = self._begin_send()
        if not doc_info:
            return
        model, doc_type_label = doc_info

        query_text = self._read_and_clear_query()
        if query_text is None:
            return

        if slash_cmd is not None and planned is not None:
            if planned is SlashRun.COMPACT:
                run_slash_compact(self, slash_arg, cancel=spawn_scope(self))
                return
            if planned is SlashRun.FORMULA:
                from plugin.doc.agent_undo import cancel_pending_agent_turn

                cancel_pending_agent_turn(model)
                self._skip_agent_undo_after = True
                self.run_slash_formula(slash_arg)
                return

        try:
            from plugin.chatbot.config_ui_helpers import sync_sidebar_text_model

            sync_sidebar_text_model(self.model_selector)

            slash_prompt: str | None = None
            if slash_cmd is not None and planned is SlashRun.ANSWER:
                # Read the selection at Send: the user can click elsewhere during transcription.
                slash_prompt = build_slash_answer_query(slash_cmd, slash_arg, model)
                if slash_answer_is_local_only(slash_cmd, model):
                    turn = running_turn(self)
                    if turn is not None:
                        turn.slash_sidebar_only = True

            def _continue(typed: str) -> None:
                # typed is the Ask text plus any transcript; every restore site puts it back as is.
                prompt, transcript_line = typed, None
                if slash_prompt is not None:
                    transcript_line = typed
                    prompt = join_voice_text(slash_prompt, typed.removeprefix(peek_text).strip())
                _continue_do_send(self, prompt, model, doc_type_label, transcript_line)

            if self._voice.try_start_async_stt(query_text, on_resolved=_continue):
                return

            query_text, should_exit = self._voice.resolve_voice_query(query_text)
            if should_exit:
                return

            _continue(query_text)

        except Exception:
            # Restore Ask text only when the turn did not already store the user row.

            turn = current_turn(self)
            if turn is None or not turn.stored_user_row():
                self._restore_query_text(query_text)
            raise

    # PeerListener (plugin/doc/peer_message.py)

    def is_busy(self) -> bool:
        """True while a send, a live stream drain, or a Stop scope holds this panel.

        peer_message queues a peer turn instead of starting it while this is True.
        The FSM flag alone misses the window after SEND_COMPLETED where the stream
        drain or the cancellation scope is still live, and a turn started then would
        run two drains on one panel.
        """
        if self.sidebar_state.send.is_busy:
            return True
        turn = self._turn
        if turn is not None and turn.queue is not None and turn.alive:
            return True
        return self._send_cancellation is not None

    def in_chat_mode(self) -> bool:
        """Peer turns land only in Chat mode (not Librarian, Image, or a sub-agent)."""
        return self._selector_mode() == CHAT_MODE_CHAT

    def start_extracted_peer_send(self, query_text: str) -> bool:
        """Start a queued peer turn. Caller must not hold a drain owner.

        Does not read/clear Ask, setFocus, or route librarian/image.
        """
        from plugin.framework.async_drain_guard import get_drain_owner

        if get_drain_owner() is not None:
            return False
        if self.sidebar_state.send.is_busy:
            return False
        try:
            self.dispatch(SendEvent(SendEventKind.EXTRACTED_SEND))
        except Exception:
            if self.sidebar_state.send.is_busy and self._send_cancellation is None:
                try:
                    self.dispatch(SendEvent(SendEventKind.ERROR_OCCURRED))
                except Exception:
                    log.exception("SendButtonListener.start_extracted_peer_send: rollback dispatch failed")
            raise
        if not self.sidebar_state.send.is_busy:
            return False

        self._stop_requested_fallback = False
        assign_send_outcome(self, "ready")
        self._send_cancellation = SendCancellation()

        self._run_turn_drain(
            body=lambda: self._do_send_extracted_peer(query_text),
            on_close=lambda: self._close_turn_ui(speak=False),
            stop_before_body=False,
        )
        return True

    def _show_unrun_peer_text(self, text: str) -> None:
        """Show a peer message whose turn did not run.

        Not a user row: the next turn would send it to the model as an unanswered
        request. Finish the stream stripper first: nothing flushes it on this exit,
        and it would hold back everything after a "<" as in "A1<B1".
        """
        turn = current_turn(self)
        if turn is not None:
            turn.take_stripper_tail()
        self._append_response(text)

    def _do_send_extracted_peer(self, query_text: str) -> None:
        """Append the peer turn and force chat-with-tools. No Ask read/clear, no setFocus, no librarian/image."""
        from plugin.framework.i18n import _

        doc_info = self._begin_send()
        if not doc_info:
            self._show_unrun_peer_text(query_text + "\n")
            return
        model, doc_type_label = doc_info
        sidebar_mode = self._selector_mode()
        if sidebar_mode != CHAT_MODE_CHAT:
            self._show_unrun_peer_text(
                "\n" + _("[Peer send requires Chat mode on this sidebar.]") + "\n" + query_text + "\n"
            )
            assign_send_outcome(self, "error")
            return
        self.session.add_user_message(query_text)
        self._append_response(query_text, role="user")
        self._tool_calling._do_send_chat_with_tools(
            query_text, model, doc_type_label, skip_append_user=True
        )

    def disposing(self, Source: Any = None) -> None:
        stop_tts()
        popup = self.slash_popup
        if popup is not None:
            popup.dispose()
        # Detach both mouse listeners on dispose. attach_stop_mouse_listener
        # and attach_record_mouse_listener add listeners that strongly hold
        # send_listener; leaving them attached leaks the listener.
        for ctrl, attr, what in (
            (self.stop_control, "_stop_mouse_listener", "stop"),
            (self.send_control, "_record_mouse_listener", "record"),
        ):
            mouse = getattr(self, attr)
            if mouse is not None and ctrl is not None:
                setattr(self, attr, None)
                if hasattr(ctrl, "removeMouseListener"):
                    with suppress_disposed(f"remove {what} mouse listener on dispose", logger=log):
                        ctrl.removeMouseListener(mouse)

        # Dispose can run on a later VCL turn while an event-driven drain
        # session is still open. Set the flag first so _close_turn_ui
        # does not write status or start TTS after ctx is cleared. Cancel the
        # send scope (same object read on the send thread before the worker starts) so
        # the drain stop checker fires instead of streaming into a dead panel.
        # Match StopSendEffect: cancel the scope and latch the fallback.
        self._panel_teardown = True
        # Clear the approval card state and the global waiting_for_user flag;
        # scope.cancel below only unblocks the worker.
        self._events.finish_inline_web_approval(False)
        with self._mcp_turn_lock:
            self._last_mcp_turn.clear()
        # Drop silence auto-stop lambdas before cleanup. They stay on the
        # recorder and post UI work after this listener is gone, and stop
        # then re-enters the panel.
        recorder = self.audio_recorder
        if recorder is not None:
            try:
                recorder.set_auto_stop_callbacks(
                    on_auto_stop=None,
                    on_silence_progress=None,
                    on_error=None,
                    on_device_ready=None,
                    on_capture_stopped=None,
                )
            except Exception:
                log.debug("SendButtonListener.disposing: clear audio callbacks failed", exc_info=True)

        abort_turn(self)
        scope = self._send_cancellation
        if scope is not None:
            scope.cancel()
        # Stop above cancels an in-flight prompt. Dispose also drops the CLI
        # this sidebar was keeping. A missing slot is the normal chat path.
        acp_backend = self._acp_backend
        self._acp_backend = None
        self._acp_backend_id = None
        if acp_backend is not None:
            try:
                acp_backend.shutdown()
            except Exception:
                log.exception("ACP shutdown on panel dispose failed")
        self._stop_requested_fallback = True
        self._voice.kill_inflight_stt()
        self._voice.release_open_microphone()
        self._voice.exit_hands_free_record()
        clear_pending_audio_wav(self)
        try:
            from plugin.doc.peer_message import drop_listener_queue

            drop_listener_queue(self)
        except Exception as e:
            log.debug("SendButtonListener.disposing: drop peer queue: %s", e)
        try:
            # Unsubscribe each handler from the bus saved at subscribe time.
            for bus, event, handler in self._subscriptions:
                try:
                    bus.unsubscribe(event, handler)
                except Exception as e:
                    log.debug("SendButtonListener.disposing: error unsubscribing %s: %s", event, e)
            self._subscriptions.clear()
        finally:
            self.ctx = None



# ---------------------------------------------------------------------------
# StopButtonListener - allows user to cancel the AI request
# ---------------------------------------------------------------------------


def notify_stop_mouse_entered(send_listener: Any = None) -> None:
    """Hovering Stop: do not restore this frame's Ask field on the next stream chunk."""
    session = send_listener.frame_session if send_listener is not None else None
    if session is not None:
        session.note_user_left_query()


def notify_stop_mouse_pressed(send_listener: Any) -> None:
    """Stop mousePressed: drop query restore and cancel if a send is in flight.

    Stream append must not refocus the Ask box (GTK drops Stop ActionEvent). Latch cancel on
    mousePressed. Change during web-search approval stays on ActionEvent only.
    """
    if send_listener is None:
        return
    session = send_listener.frame_session
    if session is not None:
        session.note_user_left_query()
    if send_listener._stop_button_action == ButtonAction.CHANGE:
        return

    send = send_listener.sidebar_state.send
    # During a take the ActionEvent owns the whole click, including stopping
    # speech. Handling playback here would leave Stop enabled, so the same
    # click would also deliver ActionEvent and step the take down.
    if send.is_recording:
        return
    if stop_playback_if_speaking(send_listener):
        return
    # Not busy: StopButtonListener's ActionEvent owns any remaining work.
    if not send.is_busy:
        return
    log.info("StopButtonListener: STOP_CLICKED (mousePressed)")
    send_listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))


def _swap_mouse_listener(control: Any, send_listener: Any, attr: str, listener: Any, what: str) -> None:
    if control is None or not hasattr(control, "addMouseListener"):
        return
    prior = getattr(send_listener, attr, None)
    if prior is not None and hasattr(control, "removeMouseListener"):
        with suppress_disposed(f"remove prior {what} mouse listener", logger=log):
            control.removeMouseListener(prior)

    try:
        control.addMouseListener(listener)
        if send_listener is not None:
            setattr(send_listener, attr, listener)
    except Exception:
        log.exception(f"{what.capitalize()} mouse listener attach failed")


def attach_stop_mouse_listener(stop_control: Any, send_listener: Any) -> None:
    """Deliver Stop during stream even when ActionEvent is swallowed."""
    class _StopMouse(BaseMouseListener):
        def mousePressed(self, e: Any) -> None:  # noqa: N802 -- UNO signature
            notify_stop_mouse_pressed(send_listener)

        def mouseEntered(self, e: Any) -> None:  # noqa: N802 -- UNO signature
            notify_stop_mouse_entered(send_listener)

    _swap_mouse_listener(stop_control, send_listener, "_stop_mouse_listener", _StopMouse(), "stop")


def notify_record_mouse_pressed(send_listener: Any) -> None:
    """Record mousePressed: arm the 2s hold timer. Do not start capture yet."""
    label_is_record = send_listener._button_action == ButtonAction.RECORD
    send_listener._voice.apply_record_gesture(gesture_press(send_listener._record_gesture, label_is_record=label_is_record))


def _release_inside(control: Any, event: Any) -> bool:
    """True when mouseReleased landed inside the button's output area.

    Matches PushButton::ImplHitTestPushButton (vcl/source/control/button.cxx):
    tools::Rectangle(Point(), GetOutputSizePixel()).Contains(rPos).
    """
    if event is None or control is None:
        return True
    size = control.getOutputSize()
    return 0 <= event.X < size.Width and 0 <= event.Y < size.Height


def notify_record_mouse_released(send_listener: Any, event: Any = None) -> None:
    """Record mouseReleased: short click records once; long press already did."""
    inside = not send_listener._record_gesture.holding or _release_inside(send_listener.send_control, event)
    send_listener._voice.apply_record_gesture(gesture_release(send_listener._record_gesture, inside=inside))


def attach_record_mouse_listener(send_control: Any, send_listener: Any) -> None:
    """Own Record press/hold/release so ActionEvent cannot double-start or instant-send."""
    class _RecordMouse(BaseMouseListener):
        def mousePressed(self, e: Any) -> None:  # noqa: N802 -- UNO signature
            notify_record_mouse_pressed(send_listener)

        def mouseReleased(self, e: Any) -> None:  # noqa: N802 -- UNO signature
            notify_record_mouse_released(send_listener, e)

    _swap_mouse_listener(send_control, send_listener, "_record_mouse_listener", _RecordMouse(), "record")


class StopButtonListener(BaseActionListener):
    """Stop button: Change during web-search approval, stop TTS, step down during a take, else dispatch STOP_CLICKED."""

    send_listener: Any

    def __init__(self, send_listener: Any) -> None:
        self.send_listener = send_listener

    def on_action_performed(self, rEvent: Any) -> None:
        if not self.send_listener:
            return
        if self.send_listener._stop_button_action == ButtonAction.CHANGE:
            self.send_listener._events.open_web_search_change_dialog()
            return
        # During a take the first click while speech plays only stops the
        # speech. A later click steps down (leave hands-free, then cancel).
        # mousePressed returns during a take, so one click is one step.
        if stop_playback_if_speaking(self.send_listener):
            return
        if self.send_listener._voice.stop_during_take():
            return
        log.info("StopButtonListener: STOP_CLICKED")
        self.send_listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))


# ---------------------------------------------------------------------------
# ClearButtonListener - resets the conversation
# ---------------------------------------------------------------------------


class ClearButtonListener(BaseActionListener):
    """Listener for the Clear button - resets conversation history."""

    send_listener: SendButtonListener
    session: Any
    status_control: Any
    greeting: str

    def __init__(self, session: Any, status_control: Any, send_listener: SendButtonListener, greeting: str = "") -> None:
        self.send_listener = send_listener
        self.session = session
        self.status_control = status_control
        self.greeting = greeting

    def set_session(self, session: Any, greeting: str | None = None) -> None:
        """Update the active session and optionally the greeting used for clear."""
        self.session = session
        if greeting is not None:
            self.greeting = greeting

    def on_action_performed(self, rEvent: Any) -> None:
        stop_tts()
        sl = self.send_listener
        sl._voice.exit_hands_free_record()
        sl._voice.release_open_microphone()
        if sl._clear_button_action == ButtonAction.REJECT or sl._approval_event is not None:
            sl._events.finish_inline_web_approval(False)
            return
        # Latch Stop before wiping messages. Clear on the UI thread while
        # a send drain is still active leaves the in-flight reply to append
        # onto that wiped chat.
        if sl.sidebar_state.send.is_busy:
            sl.dispatch(SendEvent(SendEventKind.STOP_CLICKED))

        # Abort before the list is replaced. Stop already aborted a busy
        # send; abort again when it was idle so a worker that outlived
        # the button cannot paint onto the new list.
        abort_turn(sl)
        # Reset mode topic so the next prompt sets a fresh one. Clear
        # wipes session history; leaving _mode_topic lets _do_send reuse
        # the stale topic with an empty history.
        sl._mode_topic = ""
        self.session.clear()
        # Web Research and Librarian Clear a different transcript; Image still
        # shows the Chat session, so identity is the check, not the mode name.
        if sl._acp_backend is not None and self.session is sl._acp_turn_session:
            sl._acp_backend.forget_session()
        if self.session is sl.session:
            sl._mcp_off_notice_shown = False

        greeting = self.greeting
        if not greeting:
            model = sl.get_document_model()
            from plugin.framework.prompts import get_greeting_for_document

            try:
                greeting = get_greeting_for_document(model)
            except DocumentDisposedError:
                # Disposed document on Clear: get_greeting_for_document(None) keeps localized Writer greeting.
                greeting = get_greeting_for_document(None)

        sl.render_session_messages(self.session, greeting=greeting)

        with suppress_disposed("ClearButtonListener status", logger=log):
            if self.status_control:
                self.status_control.setText("")


# ---------------------------------------------------------------------------
# SettingsButtonListener - opens Settings dialog from sidebar
# ---------------------------------------------------------------------------


class SettingsButtonListener(BaseActionListener):
    """Listener for the Settings button in the Chat sidebar."""

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.framework.main_shared import get_action_handler, open_dialog_safely
        from plugin.librepy.sidebar_menus import invoke_action_handler

        handler = get_action_handler("main.settings")
        if handler:
            invoke_action_handler(handler, command="main.settings")
            return
        from plugin.chatbot.dialog_views import settings_box

        open_dialog_safely(settings_box, "Failed to open settings")


class ActionHandlerButtonListener(BaseActionListener):
    """Generic listener that delegates to an action handler registered in get_action_handler."""

    handler_id: str

    def __init__(self, handler_id: str) -> None:
        self.handler_id = handler_id

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.framework.main_shared import get_action_handler
        from plugin.librepy.sidebar_menus import invoke_action_handler

        handler = get_action_handler(self.handler_id)
        if handler:
            invoke_action_handler(handler, command=self.handler_id)


class HamburgerButtonListener(BaseActionListener):
    """Listener for the Hamburger menu button in the Chat sidebar."""

    ctx: Any
    _frame: Any

    def __init__(self, ctx: Any = None, frame: Any = None) -> None:
        self.ctx = ctx
        self._frame = frame

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.chatbot.hamburger_menu import show_hamburger_menu

        button_ctrl = rEvent.Source
        show_hamburger_menu(self.ctx, self._frame, button_ctrl)
