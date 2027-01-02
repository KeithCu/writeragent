"""ToolCallingMixin: core chat-with-tools engine for the sidebar.

Composed onto SendButtonListener in panel.py and contains the
multi-round tool-calling loop plus simple streaming fallback.

Concurrency: the model stream runs on a **dedicated** background thread
so typing in Writer stays live. Tokens are queued; the LibreOffice UI
thread drains them and updates the sidebar. Tools run one at a time in
order, except consecutive web research calls, which run together up to
``chatbot.deep_research_concurrency`` (always 1 on a local endpoint). Each
send creates its own ``LlmClient``; the grammar checker has a separate client.
Document edits and widget updates stay on the drain / main thread, not
on the LLM worker.
"""

from __future__ import annotations

import logging
import dataclasses
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, cast

if TYPE_CHECKING:
    from plugin.chatbot.chat_session import ChatSession

from plugin.framework.json_utils import safe_json_loads
from plugin.framework.stream_batch import BatchingStreamQueue, StreamQueueKind
from plugin.framework.async_stream import DrainOutcome, StreamQueue, defer_until_drain_done, run_stream_drain_loop
from plugin.framework.logging import agent_log, update_activity_state
from plugin.framework.errors import BlockingWaitStopped, best_effort, format_error_message, format_error_payload, is_disposal, resolve_exception_message, suppress_disposed, UnoObjectError
from plugin.framework.client.errors import (
    is_local_model_server_crash,
    local_model_overflow_message,
    is_400_input_validation,
    is_audio_unsupported_error,
    is_image_unsupported_error,
)
from plugin.framework.config import (
    fill_api_key,
    get_api_config,
    get_config,
    has_api_key_for_endpoint,
    validate_api_config,
    get_current_endpoint,
)
from plugin.framework.client.auth import (
    AuthError,
    provider_id_for_config,
    provider_requires_api_key,
    resolve_auth_for_config,
)
from plugin.framework.client import model_fetcher
from plugin.framework.client.model_fetcher import (
    resolve_context_window,
    set_image_model,
    get_stt_model,
    set_native_audio_support,
    get_text_model,
    set_native_vision_support,
)
from plugin.chatbot.config_ui_helpers import sync_sidebar_text_model
from plugin.chatbot.panel_voice import format_transcription_error
from plugin.framework.constants import CHAT_DOCUMENT_CONTEXT_MAX_CHARS
from plugin.framework.i18n import _
from plugin.framework.llm_lanes import llm_request_lane
from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.chatbot.send_state import spawn_scope
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.config_schema import as_bool
from plugin.doc.peer_message import log_peer_tool_on_wire

from plugin.framework.worker_pool import run_in_background
from plugin.framework.uno_context import get_toolkit
from plugin.chatbot.tool_loop_actions import (
    ToolLoopEffectInterpreter,
    TurnController,
    abort_turn,
    append_wav_as_input_audio,
    assign_send_outcome,
    build_tool_execute_fn,
    clear_pending_audio_wav,
    current_turn,
    finalize_sidebar_assistant_response,
    is_web_research_call,
    mark_untitled_document_modified,
    note_stop_partial,
    openai_tool_schemas,
    persist_assistant_on_turn,
    put_for_turn,
    research_group_cap,
    running_turn,
    session_for_turn,
    show_inline_approval,
    spawn_queue,
    take_stop_partial,
    typed_api_key,
    web_research_needs_approval,
)

from plugin.chatbot.tool_loop_state import (
    SendOutcome,
    ToolLoopState,
    ToolLoopEvent,
    EventKind,
    as_dict,
    next_state,
    object_dict_or_empty,
    pending_tool_call_fields,
)
from plugin.chatbot.compaction import (
    compact_session,
    is_context_overflow_error,
    should_retry_overflow,
)

log = logging.getLogger(__name__)


class _BoundSpawn(NamedTuple):
    turn: TurnController | None
    session: ChatSession | None
    scope: SendCancellation | None
    emit: Callable[[Any], None]
    stopped_for_this_send: Callable[[], bool]


class StreamErrorOutcome(Enum):
    SPAWNED = "spawned"
    NOT_HANDLED = "not_handled"
    END = "end"


class SttFallbackResult(NamedTuple):
    """Completed STT fallback payload queued as an ``ERROR`` item so the drain's ``on_error`` decides the turn."""

    transcript: str
    error: Exception | None


def stream_error_keeps_drain(outcome: StreamErrorOutcome) -> bool:
    return outcome is StreamErrorOutcome.SPAWNED


# Producer-side batch interval for streamed chat display text (CHUNK and THINKING items).
# The BatchingStreamQueue uses a hard deadline measured from the *first* fragment
# of each burst ("send data every N ms max, or when done" / flush on boundary).
# Change this one constant to experiment with different smoothing cadences.
# 0.25 = 250 ms (current recommended default for "leisurely but still alive" feel).
CHAT_STREAM_BATCH_INTERVAL = 0.25  # seconds


def _last_user_message_with_image(session: ChatSession) -> dict[str, Any] | None:
    """The session's last user message when it carries an image_url part."""
    for msg in reversed(session.messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                return msg
            return None
    return None


def _strip_user_image(session: ChatSession, msg: dict[str, Any], fallback_text: str) -> None:
    """Drop msg's image_url parts. Text-only leftovers collapse to a string.

    Other parts (input_audio appended in memory for this turn) stay.
    """
    rest = [p for p in msg["content"] if not (isinstance(p, dict) and p.get("type") == "image_url")]
    if all(isinstance(p, dict) and p.get("type") == "text" for p in rest):
        clean_text = "\n".join(t for t in (str(p.get("text", "")) for p in rest) if t).strip()
        msg["content"] = clean_text or fallback_text
    else:
        msg["content"] = rest
    session.save_last_user_content(msg["content"])


def _parsed_tool_call_args(tc: object) -> dict[str, Any]:
    """Arguments for one streamed tool call. Missing, non-dict, and bad JSON are {}."""
    func = tc.get("function") if isinstance(tc, dict) else None
    raw_args = func.get("arguments") if isinstance(func, dict) else None
    return as_dict(raw_args)


def _live_text(turn: TurnController | None, callback: Callable[[str], None]) -> Callable[[str], None]:
    """Ignore deltas after this turn has been aborted."""

    def wrapped(text: str) -> None:
        if turn is not None and not turn.alive:
            return
        callback(text)

    return wrapped


def _chunk_callbacks(
    turn: TurnController | None,
    batched: BatchingStreamQueue,
    emit: Callable[[Any], None],
    resume_status: str,
) -> tuple[Callable[[str], None], Callable[[str], None], Callable[[str], None]]:
    retry_shown = False

    def status_cb(t: str) -> None:
        nonlocal retry_shown
        retry_shown = True
        emit((StreamQueueKind.STATUS, t))

    raw_chunk = batched.content_cb()

    def on_chunk(t: str) -> None:
        nonlocal retry_shown
        if retry_shown:
            retry_shown = False
            emit((StreamQueueKind.STATUS, resume_status))
        raw_chunk(t)

    content_cb = _live_text(turn, on_chunk)
    thinking_cb = _live_text(turn, batched.thinking_cb())
    return status_cb, content_cb, thinking_cb


def _compact_bound_session(
    session: ChatSession,
    client: Any,
    turn: TurnController | None,
    *,
    tools: Any,
    max_tokens: int | None,
    cancel: SendCancellation | None,
    force: bool,
    status_cb: Callable[[str], None],
) -> bool:
    """True when the caller should stream. False when the turn was aborted.

    Disabled compaction returns True without writing the turn fields.
    """
    if not get_config("chat_compaction_enabled"):
        return True
    result = compact_session(
        session,
        client,
        window=resolve_context_window(client),
        tools=tools,
        max_tokens=max_tokens,
        cancel=cancel,
        force=force,
        status_callback=status_cb,
    )
    # bind_spawn's current_turn can be None (no live turn); only a real
    # TurnController carries the _last_compact_* fields.
    if turn is not None:
        turn.last_compact_reason = result.reason
        turn.last_compact_tokens_before = result.tokens_before
        turn.last_compact_tokens_after = result.tokens_after
    # The caller emits STOPPED through turn.put, which flushes.
    return result.reason != "aborted"


def try_native_audio_stt_fallback(host: Any, error: Any) -> StreamErrorOutcome:
    """Start STT on a worker after native ``input_audio`` rejection and keep the drain open.

    Runs inside ``_EventDrain._slice`` (a VCL callback holding SolarMutex), so
    this must never wait or pump VCL. The worker posts the result back onto this
    turn's queue as ``(ERROR, SttFallbackResult(...))`` so
    ``finish_native_audio_stt_fallback`` decides the turn in a later slice without
    re-entering ``_do_send_chat_with_tools`` or ``_start_tool_calling_async``,
    which would start a nested drain while this one still owns the pump.
    """
    from plugin.audio.stt_service import uses_local_stt

    if not host.audio_wav_path or not (is_400_input_validation(error) or is_audio_unsupported_error(error)):
        return StreamErrorOutcome.NOT_HANDLED

    turn = current_turn(host)
    # Read text_model and endpoint from the turn captured when the audio was
    # attached. Re-reading the combobox mid-turn would mark the newly chosen
    # model unsupported instead of the model the audio was sent to.
    turn_model = turn.text_model if turn is not None else None
    turn_endpoint = turn.endpoint if turn is not None else None
    if not turn_model:
        turn_model = get_text_model()
        turn_endpoint = get_current_endpoint()
    if turn_model:
        log.warning("Model %s failed native audio, caching and falling back to STT", turn_model)
        set_native_audio_support(turn_model, turn_endpoint, supported=False)

    stt_model = get_stt_model()
    # Local Whisper does not need an endpoint model id. Endpoint STT still does.
    local_stt = uses_local_stt()
    if turn is None or not turn.alive:
        return StreamErrorOutcome.NOT_HANDLED
    retry_q = spawn_queue(turn)
    if (stt_model or local_stt) and retry_q is not None and turn.active_client is not None:
        host._append_response("\n" + _("[Model does not support audio. Falling back to STT...]") + "\n")

        def _deliver(_scope: Any, transcript: str, err: Exception | None) -> None:
            put_for_turn(turn, (StreamQueueKind.ERROR, SttFallbackResult(transcript, err)))

        return (
            StreamErrorOutcome.SPAWNED
            if host._voice.start_stt_worker(host.audio_wav_path, stt_model, _deliver)
            else StreamErrorOutcome.END
        )
    return StreamErrorOutcome.NOT_HANDLED


def finish_native_audio_stt_fallback(host: Any, result: SttFallbackResult) -> StreamErrorOutcome:
    """Decide the turn after the STT fallback worker delivered its transcript or error.

    Runs in a later drain slice via ``_handle_stream_error``. ``PanelVoiceController``
    already cleaned up the temp WAV and ``_stt_inflight`` before enqueueing *result*.
    """
    turn = running_turn(host)
    if turn is None:
        return StreamErrorOutcome.END
    turn_session = turn.session
    assert turn_session is not None

    transcript = result.transcript
    if result.error is not None or not (transcript or "").strip():
        if result.error is not None:
            log.warning("STT fallback after native-audio error failed", exc_info=result.error)
            banner_text = format_transcription_error(result.error)
            outcome: SendOutcome | None = "error"
        else:
            # Empty STT must not spawn a blank chat POST.
            banner_text = _("[No speech detected.]")
            outcome = None
        partial = turn.take_open_text(host)
        host._append_response("\n" + banner_text + "\n")
        # The user row is already stored and needs an assistant reply; combine
        # any open-row text with this banner so session.messages and history_db
        # keep the fallback notice too.
        stored = "%s\n%s" % (partial, banner_text) if partial else banner_text
        persist_assistant_on_turn(host, content=stored)
        assign_send_outcome(host, outcome)
        # The drain keeps running only when on_error returns SPAWNED. Neither
        # empty speech nor a transcription error spawns a worker or posts
        # STREAM_DONE, so SPAWNED would leave the sidebar on Stop; END finishes
        # the turn without showing a second API error.
        return StreamErrorOutcome.END

    # Start half checked both; neither is cleared on a live turn.
    retry_q = spawn_queue(turn)
    assert retry_q is not None and turn.active_client is not None

    combined = (turn.active_query_text + "\n" + transcript).strip() if turn.active_query_text else transcript
    # try_native_audio_stt_fallback already appended an open assistant status row,
    # so the turn's user row is no longer messages[-1].
    user_row = next(m for m in reversed(turn_session.messages) if m.get("role") == "user")
    # Only the sound was refused, so any attached picture still belongs to the question.
    content = user_row["content"]
    image_parts = (
        [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
        if isinstance(content, list)
        else []
    )
    user_row["content"] = [{"type": "text", "text": combined}, *image_parts] if image_parts else combined
    turn_session.save_last_user_content(user_row["content"])
    turn.active_query_text = combined
    host._tool_calling.spawn_llm_worker(
        retry_q,
        turn.active_client,
        turn.active_max_tokens,
        turn.active_tools or [],
        host._tool_calling._sm_state.round_num,
    )
    return StreamErrorOutcome.SPAWNED


def _ensure_llm_client(panel: Any, api_config: dict[str, Any]) -> LlmClient:
    # Each send constructs its own LlmClient (transport, config dict, and stop
    # latch) so a previous stopped worker still unwinding cannot close the new
    # send's socket, mutate its config, or unregister against its cancellation
    # scope. LlmClient.__init__ registers on get_current_send_cancellation()
    # and stops immediately if that scope is already cancelled; spawned workers
    # also pass cancel= explicitly. Carry forward only a snapshot of Anthropic
    # diagnostics message IDs so multi-turn cache diagnostics stay continuous.
    prev_ids = panel.client.anthropic_message_ids() if panel.client is not None else None
    client = LlmClient(api_config, panel.ctx, anthropic_prev_message_ids=prev_ids)
    panel.client = client
    return client


def _append_user_message_for_send(
    turn_session: ChatSession,
    query_text: str,
    b64_image: str | None,
    panel: Any,
    *,
    user_transcript_text: str | None = None,
) -> None:
    display_line = user_transcript_text if user_transcript_text else query_text

    def _tag_transcript(msg: dict[str, Any]) -> None:
        if user_transcript_text:
            msg["_transcript_text"] = user_transcript_text

    if b64_image or panel.audio_wav_path:
        content_list: list[dict[str, Any]] = []
        if query_text:
            content_list.append({"type": "text", "text": query_text})

        attachments = []
        if b64_image:
            content_list.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64_image}"}
            })
            attachments.append("Image")

        audio_content: list[dict[str, Any]] | None = None
        if panel.audio_wav_path:
            audio_content = []
            if append_wav_as_input_audio(audio_content, panel.audio_wav_path):
                attachments.append("Audio")
            else:
                panel.audio_wav_path = None

        # Add only text (and images) to DB to avoid 404s when reading history
        if not content_list and attachments == ["Audio"]:
            from plugin.chatbot.history_db import AUDIO_ATTACHED_PLACEHOLDER

            turn_session.add_user_message(AUDIO_ATTACHED_PLACEHOLDER)
        else:
            turn_session.add_user_message(content_list)
            if user_transcript_text and turn_session.messages:
                _tag_transcript(turn_session.messages[-1])

        if audio_content and turn_session.messages:
            # Append audio to the in-memory message so it's sent this turn
            last_msg = turn_session.messages[-1]
            if isinstance(last_msg.get("content"), list):
                last_msg["content"].extend(audio_content)
            else:
                existing_text = last_msg.get("content", "")
                new_content = []
                if existing_text:
                    new_content.append({"type": "text", "text": existing_text})
                new_content.extend(audio_content)
                last_msg["content"] = new_content

        attach_str = " & ".join(attachments)
        if attach_str:
            display_text = f"{display_line} [{attach_str} Attached]" if display_line else f"[{attach_str} Message]"
        else:
            display_text = display_line
        panel._append_response(display_text, role="user")
    else:
        turn_session.add_user_message(query_text)
        if user_transcript_text and turn_session.messages:
            _tag_transcript(turn_session.messages[-1])
        panel._append_response(display_line, role="user")


class PanelDescriptor:
    """Descriptor that returns the parent panel host, or the instance itself when unset (e.g. in test subclasses)."""

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        if instance is None:
            return self
        return instance.__dict__.get("_panel_obj", instance)

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__["_panel_obj"] = value


class ToolCallingMixin:
    """Tool-loop control state lives only in ``sidebar_state.tool_loop`` (via ``_sm_state``).

    The only ``_active_*`` field on the host is ``_active_mode``, the sidebar mode.
    What a send needs (``active_client``, ``active_max_tokens``, ``active_tools``,
    ``active_execute_tool_fn``, ``active_query_text``) lives on its ``TurnController``,
    with the queue, stripper, and document model.
    """

    _panel: Any = PanelDescriptor()

    def __init__(self, panel: Any = None) -> None:
        if panel is not None:
            self._panel = panel

    # Defaults satisfy basedpyright reportUninitializedInstanceVariable; panel __init__ overwrites.
    client: LlmClient | None = None
    audio_wav_path: str | None = None
    sidebar_state: Any = None
    _turn: Any = None

    @property
    def _sm_state(self) -> ToolLoopState:
        tl = self._panel.sidebar_state.tool_loop
        if tl is None:
            raise RuntimeError("Tool loop state used without active session")
        return tl

    @_sm_state.setter
    def _sm_state(self, value: ToolLoopState | None) -> None:  # pyright: ignore[reportPropertyTypeMismatch]  # clear session with None
        self._panel.sidebar_state = dataclasses.replace(self._panel.sidebar_state, tool_loop=value)

    def _abort_before_user_row(self, text: str, *, skip_append_user: bool) -> None:
        # _read_and_clear_query emptied Ask before this ran, and no user row
        # was stored so _close_turn_ui's awaiting_reply() guard will not close
        # or re-label the turn. Peer sends (skip_append_user=True) never read
        # Ask and already wrote their user row; check skip_append_user rather
        # than turn.stored_user_row() because Clear replaces the message list,
        # making stored_user_row() return False and risking writing a peer body
        # into Ask. Restore merges in front of any newer typing.
        if not skip_append_user:
            self._panel._restore_query_text(text)
        if self._panel.stop_requested:
            assign_send_outcome(self._panel, "stopped")

    def _fail_before_user_row(self, message: str, text: str, *, skip_append_user: bool) -> None:
        # Mirror _abort_before_user_row: Ask was emptied before setup failed,
        # so restore it unless this is a peer send (skip_append_user=True).
        # Peer sends already stored their user row before entering
        # _do_send_chat_with_tools, so store the error as an assistant row
        # (matching _handle_stream_error) so the next request does not see an
        # unanswered peer turn.
        self._panel._fail_send(message, restore_query=None if skip_append_user else text)
        if skip_append_user:
            persist_assistant_on_turn(self._panel, content=message)

    def _do_send_chat_with_tools(
        self,
        query_text: str,
        model: Any,
        doc_type_str: str,
        skip_append_user: bool = False,
        *,
        user_transcript_text: str | None = None,
    ) -> None:
        # Send called begin_send_turn at click time, and this body runs later
        # from a posted drain. A Stop, Clear or mode click in between aborts
        # that turn (a mode click also swaps the session). Do not start another
        # turn here: a new turn would bind to the other chat and this reply
        # would be written there.
        if running_turn(self._panel) is None:
            self._abort_before_user_row(
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return
        execute_fn = build_tool_execute_fn(self._panel, doc_type_str)

        synced_model = sync_sidebar_text_model(self._panel.model_selector)
        if synced_model:
            log.debug("_do_send: text model updated to %s" % synced_model)
        if self._panel.image_model_selector:
            from plugin.framework.model_lru import sanitize_model_combobox_value

            selected_image_model = sanitize_model_combobox_value(str(self._panel.image_model_selector.getText() or ""))
            if selected_image_model:
                set_image_model(selected_image_model)
                log.debug("_do_send: image model updated to %s" % selected_image_model)

        max_tokens = get_config("chat_max_tokens")
        log.debug("_do_send: config loaded: max_tokens=%d, max_context=%d" % (max_tokens, CHAT_DOCUMENT_CONTEXT_MAX_CHARS))

        # Omit the key on the UI thread so a locked keyring never blocks
        # LibreOffice on an unlock prompt; the LLM worker fills it once.
        api_config = get_api_config(with_api_key=False)
        ok, err_msg = validate_api_config(api_config)
        if not ok:
            self._fail_before_user_row(
                "[%s]" % err_msg,
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return
        # Check key presence without reading the OS keystore: a locked keyring
        # unlock prompt must wait for the worker thread, not block LibreOffice.
        # A stored key that turns out locked, missing or blank still fails on
        # the worker, after the user row is stored.
        provider_id = provider_id_for_config(api_config)
        if provider_requires_api_key(provider_id) and not has_api_key_for_endpoint(
            str(api_config.get("endpoint") or "")
        ):
            self._fail_before_user_row(
                "[%s]" % format_error_message(
                    AuthError("No API key configured.", provider=provider_id, code="missing_api_key")
                ),
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return

        client = _ensure_llm_client(self._panel, api_config)

        started = running_turn(self._panel)
        if started is not None:
            # has_native_vision returns False on an empty model id, so the
            # round-0 image strip and drop_mcp_image_without_vision would drop
            # every image. Stamp the send-time chat model on every send, not
            # only after a WAV attaches. Audio cleanup reads the same fields,
            # so a mid-send combobox change marks this model, not the new one.
            started.text_model = str(api_config.get("model") or "") or None
            started.endpoint = client.endpoint()
        if started is None:
            # Clear replaced messages, or Stop aborted the turn, while this
            # send was still starting. The user row must not land on the wiped chat.
            self._abort_before_user_row(
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return
        if started.model is None:
            started.model = model
        self.refresh_active_tools_for_session()
        if started.active_tools is None:
            # Without this check, a failed initial fetch sends a tool-less
            # request and the user sees no error.
            self._fail_before_user_row(
                _("[Failed to load tools.]"),
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return

        self._panel._set_status(_("Reading document..."))
        # running_turn checked can_write, so session is non-None.
        assert started.session is not None
        turn_session = started.session
        try:
            # Capture the Writer selection on the UI thread at Send so a caret
            # moved mid-turn does not redirect target='selection'; sync tools
            # read it on the main thread, and disposal surfaces below.
            pin = None
            if doc_type_str == "writer":
                from plugin.doc.text_helpers import selection_cursor_snapshot
                from plugin.framework.tool import SelectionPin

                pin = SelectionPin(selection_cursor_snapshot(model), doc=model)
            started.selection_pin = pin
            turn_session.refresh_document_context(
                model, self._panel.ctx, selection=pin.range if pin is not None else None
            )
            doc_text = turn_session.document_context
            log.debug("_do_send: document context length=%d" % len(doc_text))
            agent_log("tool_loop.py:doc_context", "Document context for AI", data={"doc_length": len(doc_text), "doc_prefix_first_200": (doc_text or "")[:200], "max_context": CHAT_DOCUMENT_CONTEXT_MAX_CHARS})
        except UnoObjectError:
            log.exception("Document unavailable")
            self._fail_before_user_row(
                _("[Document closed or unavailable.]"),
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return
        except Exception as e:
            if is_disposal(e):
                log.debug("Document likely disposed while reading context: %s", e)
                msg = _("[Document closed or unavailable.]")
            else:
                log.exception("Unexpected document error")
                err_msg = resolve_exception_message(e)
                msg = _("[Error reading document: %s]") % err_msg
            self._fail_before_user_row(
                msg,
                user_transcript_text or query_text,
                skip_append_user=skip_append_user,
            )
            return

        # Peer extracted send already appended the envelope + body once.
        # Calling add_user_message again would double-post that turn.
        # The turn's session was pinned when the send began (begin_send_turn).
        # refresh_document_context edits that session's message list in place,
        # so the pin still names the list this user row is appended to.
        if not skip_append_user:
            # Check for vision capability and selected image base64.
            # `model` in this function is the UNO document, not the model id.
            # get_api_config stores the chat model as "model"; there is no
            # "text_model" key.
            # _do_send runs on the UI thread and the config has no key yet.
            # On the UI thread has_native_vision answers from memory and never
            # reads the keyring. Capture unless it is a known no; round 0 of
            # the LLM worker resolves it and drops the image unless True.
            b64_image = None
            text_model_id = str(api_config.get("model") or "")
            vision = model_fetcher.has_native_vision(text_model_id, client.endpoint())
            if vision is not False:
                doc = self._panel.get_document_model()
                if doc:
                    try:
                        from plugin.writer.images.image_tools import get_selected_image_base64
                        b64_image = get_selected_image_base64(doc, self._panel.ctx)
                    except Exception:
                        log.exception("Failed to get selected image base64")

            _append_user_message_for_send(
                turn_session,
                query_text,
                b64_image,
                self._panel,
                user_transcript_text=user_transcript_text,
            )
            mark_untitled_document_modified(model, turn_session)

        log.info("_do_send: using chat model")

        self._panel._set_status(_("Connecting to AI (tools=True)..."))
        log.debug("_do_send: calling AI, use_tools=True, messages=%d" % len(turn_session.messages))

        max_tool_rounds = cast("int", api_config["chat_max_tool_rounds"])
        self._start_tool_calling_async(
            client, model, max_tokens, execute_fn, max_tool_rounds, query_text=query_text
        )

        log.debug("=== _do_send END (async started, level=logging.INFO) ===")

    def refresh_active_tools_for_session(self) -> None:
        """Recompute this turn's OpenAI tool schemas before each LLM round.

        The list depends on the document, the registry and settings such as the
        chat model's vision support, so each round sends the current list.
        """
        turn = current_turn(self._panel)
        if turn is None:
            return
        if turn.slash_sidebar_only:
            # Local-only slash replies keep an empty tool list every round.
            turn.active_tools = []
            return
        try:
            refresh_doc = turn.model
            if refresh_doc is None:
                refresh_doc = self._panel.get_document_model()
            turn.active_tools = openai_tool_schemas(
                doc_type=self._panel.cached_doc_type,
                uno_services_supported=self._panel.cached_uno_services,
                ctx=self._panel.ctx,
                doc=refresh_doc,
            )
            log_peer_tool_on_wire(turn.active_tools)
        except Exception as e:
            log.warning("Failed to refresh active tools: %s", e, exc_info=True)

    def _bind_spawn(self, client: LlmClient) -> _BoundSpawn:
        turn = current_turn(self._panel)
        # Captured at spawn. session_for_turn at run time would be the next send.
        bound_session = turn.session if turn is not None else None
        bound_scope = spawn_scope(self._panel)

        def emit(item: Any) -> None:
            put_for_turn(turn, item)

        def stopped_for_this_send() -> bool:
            return is_cancelled(bound_scope) or client.stopped() is True

        return _BoundSpawn(turn, bound_session, bound_scope, emit, stopped_for_this_send)

    def _run_stream_worker(
        self,
        bound_spawn: _BoundSpawn,
        *,
        batched: BatchingStreamQueue,
        client: LlmClient,
        max_tokens: int,
        tools: list[dict[str, Any]] | None = None,
        force: bool = False,
        resume_status: str,
        stream_call: Callable[[ChatSession, Callable[[str], None], Callable[[str], None], Callable[[str], None], Any], Any],
        done_kind: StreamQueueKind,
        on_success: Callable[[], None] | None = None,
        error_log_msg: str,
        strip_round_0_image: bool = False,
    ) -> None:
        turn, session, bound_scope, emit, stopped_for_this_send = bound_spawn
        if turn is None or not turn.alive or session is None:
            emit((StreamQueueKind.STOPPED,))
            return
        try:
            # Stop before first SSE — do not acquire llm_request_lane.
            # The checker and scope were captured at spawn. Resolving here
            # would bind the next send after Stop cleared the panel field.
            if stopped_for_this_send():
                emit((StreamQueueKind.STOPPED,))
                return
            config = client.config
            if "api_key" not in config:
                # _do_send left the key out so a locked keyring's unlock prompt
                # waits on this worker instead of freezing LibreOffice on the UI
                # thread. Later rounds and the STT-fallback respawn find it filled.
                fill_api_key(config, bound_scope)
                if stopped_for_this_send():
                    # Stop clicked while the prompt was open ends the turn as
                    # stopped, not as a keyring error.
                    emit((StreamQueueKind.STOPPED,))
                    return
                # Raise keyring_locked / missing_api_key before vision lookup and
                # compaction re-read the key; except Exception emits ERROR.
                resolve_auth_for_config(config)
            status_cb, content_cb, thinking_cb = _chunk_callbacks(turn, batched, emit, resume_status)

            # The send attached the selection unless the UI-thread answer
            # was False. Resolve here, off the UI thread, so the first
            # request to a cold model is right; unknown does not attach.
            if strip_round_0_image:
                image_msg = _last_user_message_with_image(session)
                if image_msg is not None:
                    typed_key = typed_api_key(client)
                    if model_fetcher.has_native_vision(turn.text_model, turn.endpoint, api_key_override=typed_key) is not True:
                        _strip_user_image(session, image_msg, turn.active_query_text or "")

            with llm_request_lane(status_callback=status_cb, resume_status=resume_status):
                # Compact + stream share one lane hold. compaction.py must
                # not take the non-reentrant lock itself.
                if not _compact_bound_session(
                    session,
                    client,
                    turn,
                    tools=tools,
                    max_tokens=max_tokens,
                    cancel=bound_scope,
                    force=force,
                    status_cb=status_cb,
                ):
                    emit((StreamQueueKind.STOPPED,))
                    return
                response = stream_call(session, content_cb, thinking_cb, status_cb, bound_scope)
            # Stop during pre-send host-gap wait returns finish_reason "stop"
            # without raising. The captured scope and client stay cancelled after
            # the next send replaces panel._send_cancellation, so reading live
            # panel.stop_requested here would miss Stop.
            if stopped_for_this_send():
                note_stop_partial(turn, response)
                emit((StreamQueueKind.STOPPED,))
            else:
                if on_success is not None:
                    on_success()
                emit((done_kind, response))
        except BlockingWaitStopped:
            emit((StreamQueueKind.STOPPED,))
        except Exception as e:
            log.exception(error_log_msg)
            emit((StreamQueueKind.ERROR, format_error_payload(e)))

    def spawn_llm_worker(self, batched: BatchingStreamQueue, client: LlmClient, max_tokens: int, tools: list[dict[str, Any]], round_num: int, force_compact: bool = False) -> None:
        """Spawn a background thread that streams the LLM response into the batcher."""
        update_activity_state("tool_loop", round_num=round_num, status_control=self._panel.status_control, owner=id(self._panel))
        bound_spawn = self._bind_spawn(client)
        if bound_spawn.session is not None:
            log.debug("Tool loop round %d: sending %d messages to API...", round_num, len(bound_spawn.session.messages))
        else:
            log.debug("Tool loop round %d: no bound session", round_num)
        resume_status = _("Thinking...") if round_num == 0 else _("Thinking (round %d)...") % (round_num + 1)
        # Overflow retry already set "Compacting conversation..." on the drain
        # thread. Host Thinking here would flash over that ack before the
        # worker's status_callback can post Compacting again.
        if not force_compact:
            self._panel._set_status(resume_status)

        def stream_call(sess: ChatSession, content_cb: Any, thinking_cb: Any, status_cb: Any, scope: Any) -> Any:
            payload = sess.messages_for_request()
            return client.stream_request_with_tools(
                payload, max_tokens, tools=tools,
                append_callback=content_cb,
                append_thinking_callback=thinking_cb,
                cancel=scope,
                status_callback=status_cb,
                cache_session_id=sess.session_id,
            )

        def run() -> None:
            self._run_stream_worker(
                bound_spawn,
                batched=batched,
                client=client,
                max_tokens=max_tokens,
                tools=tools,
                force=force_compact,
                resume_status=resume_status,
                stream_call=stream_call,
                done_kind=StreamQueueKind.STREAM_DONE,
                on_success=lambda: update_activity_state("tool_loop", round_num=round_num, status_control=self._panel.status_control, owner=id(self._panel)),
                error_log_msg="Tool loop round %d: API ERROR" % round_num,
                strip_round_0_image=(round_num == 0),
            )

        run_in_background(run, name=f"llm-worker-{round_num}", dedicated=True)

    def spawn_final_stream(
        self,
        batched: BatchingStreamQueue,
        client: LlmClient,
        max_tokens: int,
        tools: list[dict[str, Any]] | None = None,
        force_compact: bool = False,
    ) -> None:
        """Spawn a background thread for a final stream into the batcher."""
        update_activity_state("exhausted_rounds", status_control=self._panel.status_control, owner=id(self._panel))
        finishing = _("Finishing...")
        # Overflow retry already set "Compacting conversation..." on the drain
        # thread. Host Finishing here would flash over that ack, and a second
        # "AI:" prefix would land on the wrap-up reply.
        if not force_compact:
            self._panel._set_status(finishing)
            self._panel._append_response("\nAI: ")

        bound_spawn = self._bind_spawn(client)

        def stream_call(sess: ChatSession, content_cb: Any, thinking_cb: Any, status_cb: Any, scope: Any) -> Any:
            last_streamed: list[str] = []

            def append_c(c: str) -> None:
                content_cb(c)
                last_streamed.append(c)

            client.stream_chat_response(
                sess.messages_for_request(),
                max_tokens,
                append_c,
                thinking_cb,
                tools=tools,
                tool_choice="none",
                cancel=scope,
                status_callback=status_cb,
                cache_session_id=sess.session_id,
            )
            return "".join(last_streamed)

        def run_final() -> None:
            self._run_stream_worker(
                bound_spawn,
                batched=batched,
                client=client,
                max_tokens=max_tokens,
                tools=tools,
                force=force_compact,
                resume_status=finishing,
                stream_call=stream_call,
                done_kind=StreamQueueKind.FINAL_DONE,
                error_log_msg="Final stream failed",
            )

        run_in_background(run_final, name="llm-worker-final", dedicated=True)

    def _create_event_from_stream_item(self, item: Any) -> ToolLoopEvent | None:
        """Factory method to convert a raw stream item tuple into a ToolLoopEvent."""
        raw_kind = item[0]
        data = item[1] if len(item) > 1 else None

        if raw_kind == StreamQueueKind.STREAM_DONE:
            response = data
            tool_calls = response.get("tool_calls") if isinstance(response, dict) else None
            calls = tool_calls if isinstance(tool_calls, list) else []
            parsed_tool_args = [_parsed_tool_call_args(tc) for tc in calls]
            concurrent_ok = [
                is_web_research_call(pending_tool_call_fields(tc)[0], args)
                for tc, args in zip(calls, parsed_tool_args)
            ]
            session = session_for_turn(self._panel)
            used_ids: frozenset[str] = frozenset()
            if session is not None:
                used_ids = frozenset(
                    row["tool_call_id"]
                    for row in session.messages
                    if row.get("role") == "tool" and row.get("tool_call_id")
                )
            return ToolLoopEvent(
                kind=EventKind.STREAM_DONE,
                data={
                    "response": response,
                    "parsed_tool_args": parsed_tool_args,
                    "concurrent_ok": concurrent_ok,
                    "has_audio": bool(self._panel.audio_wav_path),
                    "used_ids": used_ids,
                },
            )
        elif raw_kind == StreamQueueKind.NEXT_TOOL:
            return ToolLoopEvent(kind=EventKind.NEXT_TOOL)
        elif raw_kind == StreamQueueKind.TOOL_DONE:
            mutates = False
            with suppress_disposed("Tool loop event: mutates_document check", logger=log):
                # Lazy: plugin.app bootstrap boundary.
                from plugin.app import get_tools as _get_tools_registry

                tool = _get_tools_registry().get(item[2])
                # Pass the call's arguments so a delegate to a read-only domain
                # does not refresh the document context.
                if tool and tool.detects_mutation(item[3]):
                    mutates = True
            return ToolLoopEvent(
                kind=EventKind.TOOL_RESULT,
                data={
                    "call_id": item[1],
                    "func_name": item[2],
                    "func_args_str": item[3],
                    "func_args": object_dict_or_empty(safe_json_loads(item[3])),
                    "result": item[4],
                    "result_data": object_dict_or_empty(safe_json_loads(item[4])),
                    "mutates_document": mutates,
                },
            )
        elif raw_kind == StreamQueueKind.FINAL_DONE:
            return ToolLoopEvent(kind=EventKind.FINAL_DONE, data={"content": data})
        elif raw_kind == StreamQueueKind.ERROR:
            return ToolLoopEvent(kind=EventKind.ERROR, data={"error": data})
        return None

    def _apply(self, event: ToolLoopEvent) -> bool:
        tr = next_state(self._sm_state, event)
        self._sm_state = tr.state
        for effect in tr.effects:
            # Stop at the first exit: a failed document refresh must not run the
            # TriggerNextToolEffect that follows it.
            if self._panel._tool_loop_interpreter.execute(effect):
                return True
        return False

    def _handle_stream_completion(self, item: Any) -> bool:
        # A sentinel after abort is not another tool round.
        live = current_turn(self._panel)
        if live is not None and not live.alive:
            return True

        event = self._create_event_from_stream_item(item)
        if not event:
            return False

        if event.kind == EventKind.NEXT_TOOL:
            # Also latch a Stop the panel saw. Research workers read the
            # approval setting and the endpoint when they start, so size the
            # group from the same live settings just before it is spawned. The
            # sidebar shows one approval card at a time and a second card
            # rejects the first (panel_events.py:104-106), so approval forces a
            # group of 1; mcp delegations are never concurrent_ok and set
            # external_mcp_result_seen (tool_loop_actions.py:968-969) before
            # TOOL_DONE, so the next dispatch already sees approval as needed.
            self._sm_state = dataclasses.replace(
                self._sm_state,
                is_stopped=self._sm_state.is_stopped or bool(self._panel.stop_requested),
                group_cap=1 if web_research_needs_approval(live) else research_group_cap(get_current_endpoint()),
            )

        return self._apply(event)

    def _handle_stream_stopped(self) -> None:
        # The turn commits the open row, closes tool calls that have no
        # result, and writes the stop line. The FSM only latches Stopped.
        turn = current_turn(self._panel)
        partial = take_stop_partial(turn)
        if turn is not None:
            turn.close_stopped(self._panel, partial)
        # on_stopped ignores the exit flag from _apply.
        self._apply(ToolLoopEvent(kind=EventKind.STOP_REQUESTED, data={}))

    def _handle_stream_error(self, e: Any) -> StreamErrorOutcome:
        live = current_turn(self._panel)
        if live is not None and not live.alive:
            # Dead turn (e.g. after Stop): nothing will retry, so drop the WAV.
            # Not a try/finally: the overflow respawn below returns SPAWNED, and a
            # native-audio rejection on that retry still needs the WAV for STT.
            clear_pending_audio_wav(self._panel)
            return StreamErrorOutcome.END
        # Native-audio fallback runs STT on a worker and queues the result back
        # on this turn's drain as a SttFallbackResult error item. Handle that
        # completion first, then check whether a fresh API error should start one.
        if isinstance(e, SttFallbackResult):
            return finish_native_audio_stt_fallback(self._panel, e)
        fallback = try_native_audio_stt_fallback(self._panel, e)
        if fallback is not StreamErrorOutcome.NOT_HANDLED:
            return fallback

        # If we reached here, it's either not a modality error or STT is not configured.
        # Drain ERROR items are format_error_payload dicts (see spawn_llm_worker),
        # not BaseException.
        err_msg = str(e.get("message") or e.get("code") or e)
        crash_blob = "%s %s" % (err_msg, e)

        # A model that rejects images must not keep them in history, or
        # every later prompt fails too. Mark it text-only and strip the image.
        if is_image_unsupported_error(crash_blob):
            turn_model = getattr(live, "text_model", None)
            turn_endpoint = getattr(live, "endpoint", None)
            if not turn_model:
                turn_model = get_text_model()
            if not turn_endpoint:
                turn_endpoint = get_current_endpoint()
            if turn_model:
                set_native_vision_support(turn_model, turn_endpoint, supported=False)

            # Vision strip targets session_for_turn, not host.session, so mode switches do not
            # mutate the wrong transcript.
            turn_session = session_for_turn(self._panel)
            image_msg = _last_user_message_with_image(turn_session) if turn_session is not None else None
            if turn_session is not None and image_msg is not None:
                # live can be None when the turn ended before this drain; the fallback text is then empty.
                _strip_user_image(turn_session, image_msg, getattr(live, "active_query_text", "") or "")

        # Prompt-too-large: respawn the worker with force_compact. Never call
        # compact_session on this drain / UI thread (UNO + lane). Process death
        # is not overflow: a dead llama-server gets the plain crash sentence below,
        # not a compact-and-retry. chat_compaction_enabled=False turns this path off too.
        if get_config("chat_compaction_enabled"):
            stopped = bool(self._panel.stop_requested)
            live_turn = running_turn(self._panel)
            retry_q = spawn_queue(live_turn) if live_turn is not None else None
            if (
                not stopped
                and retry_q is not None
                and live_turn is not None
                and live_turn.active_client is not None
                and is_context_overflow_error(crash_blob)
                and should_retry_overflow(
                    live_turn.overflow_compact_attempts,
                    live_turn.last_compact_reason,
                    live_turn.last_compact_tokens_before,
                    live_turn.last_compact_tokens_after,
                )
            ):
                live_turn.overflow_compact_attempts += 1
                self._panel._set_status(_("Compacting conversation..."))
                retry_tools = live_turn.active_tools or []
                if self._sm_state.round_num >= self._sm_state.max_rounds:
                    # The wrap-up stream already ran with tool_choice="none".
                    # Respawning spawn_llm_worker would re-enable tools past
                    # max_tool_rounds.
                    self.spawn_final_stream(
                        retry_q,
                        live_turn.active_client,
                        live_turn.active_max_tokens,
                        tools=retry_tools,
                        force_compact=True,
                    )
                else:
                    self.spawn_llm_worker(
                        retry_q,
                        live_turn.active_client,
                        live_turn.active_max_tokens,
                        retry_tools,
                        self._sm_state.round_num,
                        force_compact=True,
                    )
                return StreamErrorOutcome.SPAWNED
        # Issue #570: llama-server died / prompt overflow. Plain sentence only —
        # never dump the format_error_payload dict into the sidebar.
        if is_local_model_server_crash(crash_blob):
            display = err_msg
            if (
                display.lstrip()[:1] in "{["
                or "HTTP Error" in display
                or not is_local_model_server_crash(display)
            ):
                display = local_model_overflow_message()
            banner = "\n%s\n" % display
        else:
            banner = "\n[API error: %s]\n" % err_msg
        turn = current_turn(self._panel)
        partial = turn.take_open_text(self._panel) if turn is not None and turn.can_write(self._panel) else ""
        self._panel._append_response(banner)
        banner_text = banner.strip()
        # The user row is already stored; without an assistant row a retry
        # leaves a user row with no reply. Overflow respawn and the audio STT
        # fallback return before this write. The committed row combines any
        # open-row text with this banner because messages_for_llm drops
        # _open_transcript and add_assistant_message replaces that row. The
        # banner stays on that row so the next request does not treat the
        # partial as a finished answer.
        stored = "%s\n%s" % (partial, banner_text) if partial else banner_text
        persist_assistant_on_turn(self._panel, content=stored)
        assign_send_outcome(self._panel, "error")
        self._panel._set_status(_("Error"))
        clear_pending_audio_wav(self._panel)
        return StreamErrorOutcome.END

    def _on_stream_error_keeps_drain(self, payload: Any) -> bool:
        """``async_stream`` ``on_error`` still takes a bool; ``True`` keeps the drain."""
        return stream_error_keeps_drain(self._handle_stream_error(payload))

    def _start_tool_calling_async(self, client: LlmClient, model: Any, max_tokens: int, execute_tool_fn: Callable[..., Any], max_tool_rounds: int, query_text: str | None = None) -> None:
        """Tool-calling event loop: single queue, main-thread drain.

        Background threads push messages onto q. The main thread drains via
        ``run_stream_drain_loop``: event-driven slices return to VCL between
        batches; the blocking fallback still pumps with ``pump_ui_idle``.
        """
        log.info("=== Tool-calling loop START (max %d rounds) ===" % max_tool_rounds)
        self._panel._append_response("\nAI: ")

        def _get_async_tools() -> frozenset[str]:
            # Lazy: plugin.app bootstrap boundary.
            from plugin.app import get_tools as _get_tools_registry

            registry = _get_tools_registry()
            return frozenset(
                tool.name
                for tool in registry.get_tools(filter_doc_type=False, exclude_tiers=())
                if tool.name is not None and tool.is_async()
            )

        async_tool_default = frozenset({"web_research", "image_generate"})
        async_tools = best_effort(_get_async_tools, "Failed to get async tools list, falling back to defaults", default=async_tool_default)

        turn = running_turn(self._panel)
        if turn is None:
            return

        self._sm_state = ToolLoopState(
            round_num=0,
            pending_tools=[],
            max_rounds=max_tool_rounds,
            async_tools=async_tools,
        )
        try:
            raw_q: StreamQueue = StreamQueue()
            batched = BatchingStreamQueue(raw_q, batch_interval=CHAT_STREAM_BATCH_INTERVAL)
            # The drain attaches the queue. Workers only enqueue on it.
            turn.queue = raw_q
            turn.batcher = batched
            if turn.model is None:
                turn.model = model

            turn.active_client = client
            turn.active_max_tokens = max_tokens
            turn.active_execute_tool_fn = execute_tool_fn
            turn.active_query_text = query_text
            self._panel._tool_loop_interpreter = ToolLoopEffectInterpreter(self._panel)

            # Read config once for web research thinking display
            show_search_thinking = as_bool(get_config("chatbot.show_search_thinking"))

            # toolkit may be None in tests; the drain still arms before the first LLM worker runs.
            toolkit = get_toolkit(self._panel.ctx)

            # run_stream_drain_loop must flush the batcher on Stop so one interval of text is not lost.
            run_stream_drain_loop(
                turn.queue,
                toolkit,
                DrainOutcome(),
                self._panel._append_response,
                on_stream_done=self._handle_stream_completion,
                on_stopped=self._handle_stream_stopped,
                on_error=self._on_stream_error_keeps_drain,
                on_status_fn=self._panel._set_status,
                cancel=self._panel._send_cancellation,
                show_search_thinking=show_search_thinking,
                on_approval_required=lambda item: show_inline_approval(self._panel, item),
                flush_pending=turn.batcher.flush,
                on_drain_started=lambda: self.spawn_llm_worker(
                    spawn_queue(turn),
                    client,
                    turn.active_max_tokens,
                    turn.active_tools or [],
                    self._sm_state.round_num,
                ),
            )

            # Blocking drain: this runs before we return. Event-driven
            # drain: the function already returned to VCL; this runs on
            # the terminal slice, still before abort_turn below.
            defer_until_drain_done(lambda: finalize_sidebar_assistant_response(self._panel, allow_rerender=not self._panel.stop_requested))
        finally:
            def _end_tool_drain() -> None:
                # The drain has finished. Abort so a timer or a late tool cannot
                # enqueue, and close this send's keep-alive connection so the
                # socket does not linger until cyclic GC. The outer send drain
                # still holds ``_turn`` for the spoken reply, then drops it.
                abort_turn(self._panel)
                client.close_connection()
                self._panel._tool_loop_interpreter = None
                self._sm_state = None

            defer_until_drain_done(_end_tool_drain)
