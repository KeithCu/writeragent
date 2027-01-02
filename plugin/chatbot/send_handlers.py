"""SendHandlersMixin: specialized send paths for the chat sidebar.

Composed onto SendButtonListener in panel.py and contains
alternate send flows that would otherwise bloat that class:

- Direct image generation / img2img (sidebar Image mode)
- External agent backends
- Web research sub-agent
"""

from __future__ import annotations

from collections import deque
import logging
import threading
from typing import Any, Callable

from plugin.framework.i18n import _
from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.async_stream import StreamQueue, defer_until_drain_done, run_async_worker_with_drain
from plugin.framework.errors import (
    AgentParsingError,
    BlockingWaitStopped,
    best_effort,
    format_error_for_display,
    format_error_payload,
    is_disposal,
    suppress_disposed,
)
from plugin.framework.config import get_config
from plugin.framework.config_schema import DEFAULT_IMAGE_BASE_SIZE, as_bool
from plugin.framework.prompts import get_core_directives_for_type
from plugin.chatbot.agent_manual import full_manual
from plugin.framework.llm_lanes import LlmRequestLaneHold
from plugin.framework.worker_pool import run_in_background
from plugin.framework.send_cancellation import is_cancelled, send_scope
from plugin.chatbot.send_state import spawn_scope
from plugin.acp import get_backend
from plugin.acp.registry import normalize_backend_id
from plugin.chatbot.tool_loop import PanelDescriptor
from plugin.chatbot.tool_loop_state import NO_TEXT_FROM_MODEL_BANNER, OUTCOME_STATUS_TEXT
from plugin.chatbot.tool_loop_actions import (
    TurnController,
    turn_session_or_stop,
    abort_turn,
    current_turn,
    inline_approval_callback,
    persist_assistant_on_turn,
    assign_send_outcome,
    send_outcome_is_error,
    send_outcome_is_stopped,
    begin_send_turn,
    finalize_sidebar_assistant_response,
    mark_untitled_document_modified,
    show_inline_approval,
)
from plugin.chatbot.chat_sidebar_mode import (
    CHAT_MODE_WEB_RESEARCH,
    require_sidebar_mode,
    sidebar_mode,
)
from plugin.framework.model_lru import update_lru_history
from plugin.framework.tool import ToolContext
from plugin.doc.visual_helpers import selected_graphic_object

log = logging.getLogger(__name__)


def _mcp_server_running() -> bool:
    """True when the shared HTTP/MCP server is up.

    Lazy: plugin.mcp_server owns the HTTP host and is not needed until an agent send.
    """
    from plugin.mcp_server import is_mcp_server_running

    return is_mcp_server_running()


def _direct_image_source_arg(model: Any) -> str | None:
    """Return ``'selection'`` when a document graphic is selected, else ``None``.

    Sidebar Image mode calls ``image_generate`` with no LLM. The tool only
    runs img2img and replaces in place when ``source_image='selection'``.
    Without that arg, an edit prompt with a selected image would run
    text-to-image and insert a new graphic.
    """
    return "selection" if selected_graphic_object(model) is not None else None


def _tool_result_dict(res: Any, tool_label: str = "web search", doc_type: str = "unknown") -> dict[str, Any]:
    from plugin.chatbot.tool_loop_state import as_dict

    data = as_dict(res)
    if data or (isinstance(res, (dict, str, bytes)) and res in ({}, "{}", b"{}")):
        return data
    log.error("Failed to parse %s result [doc: %s]", tool_label, doc_type)
    parsed_err = AgentParsingError(f"Invalid JSON from {tool_label} tool.", details={"raw_result": str(res)})
    return format_error_payload(parsed_err)


def dispatch_sidebar_send(
    panel: Any,
    sidebar_mode_key: str,
    query_text: str,
    model: Any,
    doc_type_label: str,
) -> bool:
    mode = sidebar_mode(sidebar_mode_key)
    if mode is None or mode.kind == "chat":
        return False
    if mode.kind == "image":
        log.debug("_do_send: image mode, direct image_generate")
        panel._send_handlers._do_send_direct_image(query_text, model)
        return True

    if mode.allowed_docs is not None and doc_type_label not in mode.allowed_docs:
        return False
    if mode.topic_policy == "switch":
        if panel._active_mode != sidebar_mode_key or not panel._mode_topic:
            panel._mode_topic = query_text
    elif mode.topic_policy == "fill":
        if not panel._mode_topic:
            panel._mode_topic = query_text
    if mode.dispatch_log:
        log.info(mode.dispatch_log)
    panel._send_handlers._run_specialized(query_text, model, mode=sidebar_mode_key)
    return True


def _send_worker_queues(host: Any) -> tuple[StreamQueue, TurnController]:
    # ``_do_send`` starts the turn. A direct handler call with no turn yet
    # starts one before the worker. An aborted turn is not replaced.
    turn = current_turn(host) or begin_send_turn(host)
    raw: StreamQueue = StreamQueue()
    if turn.alive:
        turn.queue = raw
        turn.batcher = None
    return raw, turn


def _ui_lines_for_handler_error(handler_type: str, err_msg: str) -> str:
    """Append chat line for a send-handler error (string message, not Exception)."""
    if handler_type == "web":
        return f"\n[Research Chat error: {err_msg}]\n"
    return f"\n[Operation failed: {err_msg}]\n"


def _fail_handler(panel: Any, handler_type: str, exc: Exception) -> str:
    panel._set_status(_("Error"))
    assign_send_outcome(panel, "error")
    err_msg = format_error_for_display(exc)
    append_text = _ui_lines_for_handler_error(handler_type, err_msg)
    panel._append_response(append_text)
    return append_text


class SendHandlersMixin:
    _panel: Any = PanelDescriptor()

    def __init__(self, panel: Any = None) -> None:
        if panel is not None:
            self._panel = panel

    def _run_unified_worker_drain_loop(
        self,
        q: StreamQueue,
        worker_fn: Callable[[], None],
        handler_type: str,
        show_thinking: bool = True,
        on_approval_callback: Callable[[Any], None] | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        status = "starting"
        agent_parts: list[str] = []

        def ended() -> bool:
            # Once done/stopped/error, later worker/drain/Stop events are ignored (incl. chunk-after-error).
            return status in ("done", "stopped", "error")

        def apply_chunk(chunk_text: str, is_thinking: bool = False) -> None:
            if is_thinking and not show_thinking:
                return
            if ended():
                return
            # External-agent text is persisted once on STREAM_DONE / stop;
            # writing each chunk from the worker would race the UI drain.
            if handler_type == "agent" and chunk_text:
                if not is_thinking:
                    agent_parts.append(chunk_text)
                elif agent_parts and not agent_parts[-1].endswith("\n"):
                    # A tool line or thinking came between two pieces of the answer.
                    agent_parts.append("\n\n")
            self._panel._append_response(chunk_text, is_thinking=is_thinking)

        def _finish_specialized_session(payload: dict[str, Any]) -> None:
            key = payload.get("mode_finished")
            if isinstance(key, str):
                self._panel._sidebar_mode.on_mode_finished(key, payload)

        def on_stream_done(item: Any) -> None:
            nonlocal status
            # Stop or a new send already aborted this turn. The worker
            # wrapper may still post STREAM_DONE so the drain unblocks.
            # That sentinel is not a successful answer.
            live = current_turn(self._panel)
            if live is not None and not live.alive:
                return
            payload = item[1] if isinstance(item, tuple) and len(item) > 1 else item
            if isinstance(payload, dict):
                # Store the answer here, on the UI thread, before a mode handoff
                # aborts this turn. A worker-side write races Clear.
                if handler_type != "agent":
                    answer = payload.get("assistant_content")
                    if isinstance(answer, str) and answer:
                        persist_assistant_on_turn(self._panel, content=answer)
                _finish_specialized_session(payload)
            if handler_type == "agent":
                text = "".join(agent_parts).strip()
                if not text:
                    text = NO_TEXT_FROM_MODEL_BANNER
                    self._panel._append_response("\n" + text + "\n")
                # Without a row here, the next Built-in request has two user messages in a row.
                persist_assistant_on_turn(self._panel, content=text)
            if not ended():
                status = "done"
                assign_send_outcome(self._panel, "ready")
                self._panel._set_status(_(OUTCOME_STATUS_TEXT["ready"]))

        def on_stopped() -> None:
            nonlocal status
            # Web and image commit the open assistant row, then the stop line.
            # An agent turn's open row also holds tool lines and thinking, so
            # close_stopped stores the accumulated answer text instead.
            turn = current_turn(self._panel)
            partial = "".join(agent_parts).strip() if handler_type == "agent" else None
            if turn is not None:
                turn.close_stopped(self._panel, partial, replace_open=handler_type == "agent")
            if ended():
                return
            status = "stopped"
            self._panel._set_status(_(OUTCOME_STATUS_TEXT["stopped"]))
            assign_send_outcome(self._panel, "stopped")

        def on_error(e: Exception) -> None:
            nonlocal status
            live = current_turn(self._panel)
            if live is not None and not live.alive:
                return
            if ended():
                return
            status = "error"
            append_text = _fail_handler(self._panel, handler_type, e)
            # Same write for web, agent, and image, using the lines
            # _fail_handler already shows. The tool loop stores that banner
            # with persist_assistant_on_turn. Painting the banner and storing
            # the user row without this write leaves the next send a hole
            # where the assistant row should be. An agent's text so far is
            # kept: storing the banner alone replaces the open row that holds
            # it, and the answer vanishes from the chat.
            persist_assistant_on_turn(self._panel, "".join(agent_parts).strip() + append_text)

        try:
            # worker_fn closes over StreamQueue. Putting on a different object
            # would miss terminal items and drain would queue a second STREAM_DONE.
            run_async_worker_with_drain(
                self._panel.ctx,
                lambda _q: worker_fn(),
                apply_chunk,
                on_stream_done,
                on_error,
                on_status_fn=self._panel._set_status,
                cancel=self._panel._send_cancellation,
                on_stopped_fn=on_stopped,
                name="chatbot-send-handler",
                q=q,
                on_approval_required=on_approval_callback,
            )
        finally:
            def _drain_epilogue() -> None:
                # Workers that outlive the drain must not enqueue. The send
                # drain drops ``_turn`` after it has read the reply to speak.
                # Event-driven drains return before the stream ends; aborting
                # here on the way out would drop the turn while chunks are
                # still landing.
                abort_turn(self._panel)
                # A paint error ends the drain while the agent can still ask
                # for permission. Cancelling this send answers that request
                # and later ones, so the worker does not hold the LLM lane.
                if handler_type == "agent":
                    if status == "error":
                        scope = self._panel._send_cancellation
                        if scope is not None:
                            scope.cancel()
                    if self._panel._approval_event is not None:
                        self._panel._events.finish_inline_web_approval(False)
                if on_finished is not None:
                    on_finished()

            defer_until_drain_done(_drain_epilogue)

    def _do_send_direct_image(self, query_text: str, model: Any) -> None:
        turn_session = turn_session_or_stop(self._panel)
        # Store the user row once here, before the append, like web
        # research; the fold then sees it and only paints. An aborted
        # turn (None) must not spawn the image worker.
        if turn_session is None:
            return
        turn_session.add_user_message(query_text)
        mark_untitled_document_modified(model, turn_session)
        self._panel._append_response(query_text, role="user")
        self._panel._append_response("\n" + _("[Using image model (direct).]") + "\n")
        self._panel._append_response(_("AI: Creating image...") + "\n")
        self._panel._set_status(_("Creating image..."))
        self._execute_direct_image_effect(query_text, model)

    def _execute_direct_image_effect(self, query_text: str, model: Any) -> None:
        turn_session = turn_session_or_stop(self._panel)
        if turn_session is None:
            return
        # The user row was stored by _do_send_direct_image before execution.
        drain_q, turn = _send_worker_queues(self._panel)
        # Probe on the UI thread. The tool re-reads the selection when it
        # executes; this flag only decides whether to request img2img.
        source_image = _direct_image_source_arg(model)
        # Read aspect ratio and image model on the UI thread; getText and LRU refresh are UNO/VCL.
        aspect_ratio_str = "Square"
        if self._panel.aspect_ratio_selector:
            aspect_ratio_str = self._panel.aspect_ratio_selector.getText()
        from plugin.chatbot.settings_dialog import IMAGE_ASPECT_RATIO_ENUMS, canonical_aspect_label

        aspect_ratio_str = canonical_aspect_label(str(aspect_ratio_str or ""))
        mapped_aspect = IMAGE_ASPECT_RATIO_ENUMS.get(aspect_ratio_str, "square")
        image_model_text = ""
        if self._panel.image_model_selector:
            image_model_text = self._panel.image_model_selector.getText()
        base_size_val: int | str = DEFAULT_IMAGE_BASE_SIZE
        if self._panel.base_size_input:
            base_size_val = self._panel.base_size_input.getText()
        try:
            base_size_int = int(base_size_val)
        except (ValueError, TypeError):
            base_size_int = DEFAULT_IMAGE_BASE_SIZE
        with suppress_disposed("LRU update", logger=log, exc_info=True):
            update_lru_history(base_size_int, "image_base_size_lru", "")

        cancel_scope = spawn_scope(self._panel)

        def run_direct_image() -> None:
            doc_type = self._panel.cached_doc_type or "writer"
            try:
                # Lazy: plugin.app bootstrap boundary.
                from plugin.app import get_tools

                tctx = ToolContext(doc=model, ctx=self._panel.ctx, doc_type=doc_type, services=get_tools().services, caller="chat", status_callback=lambda t: turn.put((StreamQueueKind.STATUS, t)), send_cancellation=cancel_scope, uno_services_supported=self._panel.cached_uno_services)

                # image_generate is async; UNO is marshalled inside the tool (worker runs HTTP).
                image_args: dict[str, Any] = {"prompt": query_text, "aspect_ratio": mapped_aspect, "base_size": base_size_int, "image_model": image_model_text}
                if source_image:
                    image_args["source_image"] = source_image
                res = get_tools().execute("image_generate", tctx, bypass_thread_guard=False, **image_args)
                if isinstance(res, dict) and res.get("status") == "error":
                    # An ordinary user Stop is not a failure; keep it out of ERROR.
                    if is_cancelled(cancel_scope):
                        log.debug("image_generate (direct) stopped by user: %s", res.get("message"))
                    else:
                        log.error("image_generate (direct) failed: %s details=%s", res.get("message"), res.get("details"))
                data = _tool_result_dict(res, "image_generate", doc_type)
                note = data.get("message", data.get("status", "done"))
                # This note is the assistant message. Success (and a tool
                # status=error) that puts STREAM_DONE {} never reaches
                # history: on_stream_done stores a non-agent row only when
                # assistant_content is set. Stop and raised errors already
                # store a row.
                note_line = "[image_generate: %s]\n" % note
                turn.put((StreamQueueKind.CHUNK, note_line))
                turn.put((StreamQueueKind.STREAM_DONE, {"assistant_content": note_line.strip()}))
            except Exception as e:
                if is_cancelled(cancel_scope):
                    log.debug("Direct image path cancelled by Stop [doc: %s]: %s", doc_type, e)
                else:
                    log.exception("Direct image path failed [doc: %s]", doc_type)

                turn.put((StreamQueueKind.ERROR, format_error_payload(e)))

        def _image_ready() -> None:
            # Runs when the drain is really done. The event-driven drain returns
            # to the VCL loop at once, so code placed after the drain call would
            # run before the queued text and terminal slice are flushed.
            #
            # The stop line must follow the final flush, so finalize runs
            # inside this deferred callback. Chat and web call finalize after
            # their drain, which draws the stop line; the image path has to
            # do the same or Image-mode Stop shows no '[Stopped by user]'
            # until a later repaint.
            # Deck close already disposed the controls; nothing to paint and no status to set.
            if self._panel._panel_teardown:
                return
            if self._panel.stop_requested:
                finalize_sidebar_assistant_response(self._panel, allow_rerender=False)
            self._finalize_terminal_ready()

        self._run_unified_worker_drain_loop(drain_q, run_direct_image, "image", on_finished=_image_ready)

    def _finalize_terminal_ready(self) -> None:
        if not send_outcome_is_error(self._panel) and not send_outcome_is_stopped(self._panel):
            assign_send_outcome(self._panel, "ready")

    def _do_send_via_agent_backend(
        self,
        query_text: str,
        model: Any,
        doc_type_str: str,
        *,
        user_transcript_text: str | None = None,
    ) -> None:
        """Send via external agent backend. No fallback to built-in on failure."""
        # User row is stored after the backend exists; writing it earlier
        # leaves a user turn with no assistant row when the adapter is missing.
        self._panel._append_response("\n" + _("[Using external agent backend.]") + "\n")
        mcp_running = _mcp_server_running()
        if mcp_running:
            # A later off period in this chat should tell the user again.
            self._panel._mcp_off_notice_shown = False
        elif not self._panel._mcp_off_notice_shown:
            # MCP off on purpose is a session fact; repeating it on every send hides the reply.
            self._panel._mcp_off_notice_shown = True
            self._panel._append_response(
                _("[The MCP server is off, so this agent can't edit the document. Turn it on in Settings → MCP → Enable MCP Server.]") + "\n"
            )
        self._panel._append_response("AI: ")
        self._panel._set_status(_("Starting agent..."))
        self._execute_agent_backend_effect(
            query_text, model, doc_type_str, user_transcript_text=user_transcript_text
        )

    def _retained_agent_backend(self, backend_id: str) -> Any:
        """Keep one CLI on this sidebar until the backend id changes.

        ``get_backend`` always constructs. The slot is this panel so two
        documents do not share one stdio stream. The rules are the
        process-worker slot policy: one live child, drop a dead child,
        shutdown is explicit. This is not a ``BaseProcessWorker``.
        """
        held = self._panel._acp_backend
        held_id = self._panel._acp_backend_id
        if held is not None and held_id == backend_id:
            return held
        if held is not None:
            best_effort(held.shutdown, "ACP shutdown on backend switch")
            self._panel._acp_backend = None
            self._panel._acp_backend_id = None
        adapter = get_backend(backend_id)
        self._panel._acp_backend = adapter
        self._panel._acp_backend_id = backend_id
        return adapter

    def _execute_agent_backend_effect(
        self,
        query_text: str,
        model: Any,
        doc_type_str: str,
        *,
        user_transcript_text: str | None = None,
    ) -> None:
        doc_type_str = doc_type_str or "writer"
        document_url = ""
        with suppress_disposed("get document URL for agent backend", logger=log):
            if model is not None:
                document_url = str(model.getURL() or "")

        # Slash sends expand the command into query_text; Ask must get back
        # what the user typed, the same choice the tool loop makes.
        restore_text = user_transcript_text or query_text
        turn_session = turn_session_or_stop(self._panel)
        if turn_session is None:
            # Ask was emptied at Send, and no user row is stored on this exit.
            self._panel._restore_query_text(restore_text)
            if self._panel.stop_requested:
                assign_send_outcome(self._panel, "stopped")
            return

        def _handle_early_error(exception_instance: Exception) -> None:
            _fail_handler(self._panel, "agent", exception_instance)
            # Ask was emptied at Send, and the user row is stored only after
            # the backend is available. Put the typed text back on this early
            # exit so a missing adapter or a document-context error does not
            # drop the question.
            self._panel._restore_query_text(restore_text)
            # No drain runs on this early exit, so abort the turn here (the drain epilogue does it on the normal path).
            defer_until_drain_done(lambda: abort_turn(self._panel))

        try:
            turn_session.refresh_document_context(model, self._panel.ctx)
            doc_context = turn_session.document_context
        except Exception as e:
            if is_disposal(e):
                log.debug("Failed to build document context for agent backend (likely disposed): %s", e)
            else:
                log.exception("Failed to build document context for agent backend")
            _handle_early_error(Exception(_("[Document context error: {0}]").format(str(e))))
            return

        backend_id = normalize_backend_id(get_config("agent_backend.backend_id"))
        # normalize_backend_id always yields a known id; adapters are missing only when not installed.
        adapter = self._retained_agent_backend(backend_id)
        # Clear compares this object with the transcript it wipes, so a Clear
        # on Web Research or Librarian does not drop the Chat agent's session.
        self._panel._acp_turn_session = turn_session
        if not adapter.is_available(self._panel.ctx):
            label = adapter.display_name or backend_id
            _handle_early_error(ValueError(_("[Agent backend '{0}' is not available. Check Settings (path, install).]").format(label)))
            return

        turn_session.add_user_message(query_text)
        mark_untitled_document_modified(model, turn_session)
        self._panel._append_response(query_text, role="user")

        drain_q, turn = _send_worker_queues(self._panel)
        cancel_scope = spawn_scope(self._panel)

        # String-only: classifying the live model hits get_document_type (UNO).
        # run_agent is chatbot-send-handler; do not classify the document here.
        core_dirs = get_core_directives_for_type(doc_type_str)

        def status_cb(t: str) -> None:
            turn.put((StreamQueueKind.STATUS, t))

        # Held for the ACP turn. The approval callback pauses it while an
        # inline approval card is open so another document can use the lane
        # and the shared UI drain stays free.
        lane_hold = LlmRequestLaneHold(status_callback=status_cb, resume_status=_("Thinking..."))
        pending_approvals: deque[tuple[int, str, str, Any]] = deque()

        def run_agent() -> None:
            try:
                # Pass mcp_url only when the MCP server is running; a dead server omits MCP from the prompt.
                mcp_running = _mcp_server_running()
                mcp_url = self._get_mcp_url() if mcp_running else None

                mcp_instructions = ""
                if mcp_url:
                    mcp_instructions = (
                        f"\n\n[MCP SERVER AVAILABLE]\nA Model Context Protocol (MCP) server is running at: {mcp_url}\n"
                        f"You can discover and use all LibreOffice tools (Writer, Calc, Draw) via this server.\n"
                        f"Target the current document by passing document_url (a url or uid from document_list_open): {document_url}\n"
                    )

                # Inject the FULL shared manual: the same prompt pieces (constants) that feed the
                # sidebar's hybrid prompt and manual_read's topics, concatenated by agent_manual
                # WITH the MCP extras (this backend talks to the HTTP server, so e.g. the 429
                # concurrency contract applies here, unlike the in-process sidebar).
                # full_manual(doc_type_str) is string-only — do not classify the document here.
                lean_system_prompt = f"{core_dirs}\n\n{full_manual(doc_type_str)}\n\nYou are currently interacting with a LibreOffice document.\n{mcp_instructions}\nPlease proceed with the user's request."

                # Add optional instructions from settings
                extra = str(get_config("additional_instructions") or "").strip()
                if extra:
                    lean_system_prompt += "\n\n" + extra

                with lane_hold:
                    adapter.send(queue=turn, user_message=query_text, document_context=doc_context, document_url=document_url, system_prompt=lean_system_prompt, mcp_url=mcp_url, cancel=cancel_scope)
            except BlockingWaitStopped:
                turn.put((StreamQueueKind.STOPPED,))
            except Exception as e:
                log.exception("Agent backend ERROR [backend: %s, doc: %s]", backend_id, doc_type_str)
                turn.put((StreamQueueKind.ERROR, format_error_payload(e)))

        def turn_over() -> bool:
            return bool(self._panel._panel_teardown or not turn.alive)

        def submit(request_id: Any, approved: bool) -> None:
            if request_id is not None:
                best_effort(lambda: adapter.submit_approval(request_id, approved), "submitting agent backend approval")

        def resume_and_submit(this_pause: int, request_id: Any, approved: bool) -> None:
            # Retake off the UI thread: resume can wait for another document's
            # chat. Every callback that opened a card retakes, including after
            # an earlier retake timed out and left this hold without the lane.
            def resume_then_submit() -> None:
                try:
                    lane_hold.resume(this_pause)
                except BlockingWaitStopped:
                    # Stop already answered this request with cancelled.
                    return
                except TimeoutError:
                    # Another document held the lane past request_timeout.
                    # Submit anyway so an approved turn is not dropped;
                    # the acquire helper already logged the timeout.
                    status_cb(_("Thinking..."))
                submit(request_id, approved)

            # Accept/Reject clicks run outside the send's ContextVar scope;
            # rebind it so Stop cancels the retake wait.
            with send_scope(cancel_scope):
                run_in_background(resume_then_submit, name="acp-permission-lane", dedicated=True)

        def show_next_approval() -> None:
            while pending_approvals:
                if turn_over():
                    pending_approvals.clear()
                    return
                this_pause, desc, tool, req_id = pending_approvals.popleft()
                prompt = desc or _("Proceed with this action?")
                if tool:
                    prompt += "\n" + _("Tool: %s") % tool
                ev = threading.Event()

                def on_done(approved: bool, p: int = this_pause, r: Any = req_id) -> None:
                    if turn_over():
                        pending_approvals.clear()
                        return
                    if pending_approvals:
                        show_next_approval()
                    resume_and_submit(p, r, approved)

                try:
                    # Two literal appends: the header creates the assistant row so the
                    # rich control appends the command as raw text instead of stripping tags.
                    self._panel._append_response("\n" + _("Agent requests approval:") + "\n", is_thinking=True, literal=True)
                    self._panel._append_response(prompt + "\n", is_thinking=True, literal=True)
                    self._panel._events.begin_inline_web_approval(prompt, ev, allow_change=False, on_done=on_done)
                    return
                except Exception as e:
                    log.error("Error showing approval card: %s", e)
                    if self._panel._approval_event is ev:
                        self._panel._events.finish_inline_web_approval(False)
                    else:
                        on_done(False)
                    return

        def on_approval_required(item: Any) -> None:
            # item = ("approval_required", description, tool_name, args, request_id)
            description = item[1] if len(item) > 1 else ""
            tool_name = item[2] if len(item) > 2 else ""
            request_id = item[4] if len(item) > 4 else None

            # Option to auto-approve tools from external agents
            prompt_for_permission = as_bool(get_config("agent_backend.prompt_for_permission"))
            if self._panel.stop_requested or is_cancelled(cancel_scope):
                submit(request_id, False)
                return
            if not prompt_for_permission:
                submit(request_id, True)
                return

            # Pause on this drain thread before showing the inline card so
            # another document can chat while the user decides without holding
            # the shared UI drain. Pausing for a queued request also bumps the
            # pause number so the earlier answer submits without waiting for the lane.
            pause_no = lane_hold.pause()
            pending_approvals.append((pause_no, description, tool_name, request_id))
            if self._panel._approval_event is None:
                show_next_approval()

        self._run_unified_worker_drain_loop(drain_q, run_agent, "agent", on_approval_callback=on_approval_required, on_finished=self._finalize_terminal_ready)

    def _run_specialized(self, query_text: str, model: Any, mode: str = "") -> None:
        """Run a specialized mode (or web research) and stream its result into the response area."""
        spec = sidebar_mode(mode)
        if spec and spec.prefetch_suggested_name:
            if not self._panel._librarian_suggested_user_name_fetched:
                from plugin.chatbot.librarian import get_suggested_user_name

                # Resolve on the UI thread so UNO UserProfile reads stay on the main thread.
                self._panel._librarian_suggested_user_name = get_suggested_user_name(self._panel.ctx)
                self._panel._librarian_suggested_user_name_fetched = True

        turn_session = turn_session_or_stop(self._panel)
        if turn_session is None:
            return

        if mode and spec and spec.set_active_mode:
            self._panel._active_mode = mode

        turn_session.add_user_message(query_text)
        mark_untitled_document_modified(model, turn_session)
        self._panel._append_response(query_text, role="user")
        self._panel._set_status(_("Starting research..."))
        self._execute_web_research_effect(query_text, model, mode=mode)

    def _execute_web_research_effect(self, query_text: str, model: Any, mode: str = "") -> None:
        # Lazy: plugin.app bootstrap boundary.
        from plugin.app import get_tools

        spec = sidebar_mode(mode) or require_sidebar_mode(CHAT_MODE_WEB_RESEARCH)

        drain_q, turn = _send_worker_queues(self._panel)
        # Read show_thinking before spawning the thread so apply_chunk can use it
        show_thinking = as_bool(get_config("chatbot.show_search_thinking"))

        from plugin.chatbot.web_research_chat import format_sub_agent_conversation_history

        assert turn.session is not None
        history_text = format_sub_agent_conversation_history(turn.session, current_query=query_text)
        cancel_scope = spawn_scope(self._panel)

        doc_type = self._panel.cached_doc_type or "writer"

        def run_search() -> None:
            try:
                def status_cb(msg: str) -> None:
                    turn.put((StreamQueueKind.STATUS, msg))

                # Always push thinking to the queue so the drain stays fed.
                # Display is controlled by show_thinking in apply_chunk below.
                def thinking_cb(msg: str) -> None:
                    turn.put((StreamQueueKind.THINKING, msg))

                def chat_append_cb(text: str) -> None:
                    turn.put((StreamQueueKind.CHUNK, text))

                # run_search runs on the chatbot-send-handler worker;
                # get_ctx() is main-thread-only. Panel bootstrap ctx matches
                # tool_loop.execute_fn (async tools marshal UNO reads themselves).
                tctx = ToolContext(doc=model, ctx=self._panel.ctx, doc_type=doc_type, services=get_tools().services, caller="chat", status_callback=status_cb, append_thinking_callback=thinking_cb, approval_callback=inline_approval_callback(turn, cancel_scope) if as_bool(get_config("chatbot.prompt_for_web_research")) else None, chat_append_callback=chat_append_cb, send_cancellation=cancel_scope, uno_services_supported=self._panel.cached_uno_services)

                extra_args: dict[str, Any] = {}
                if spec.extra_kwarg and spec.extra_attr:
                    val = getattr(self._panel, spec.extra_attr, None)
                    extra_args[spec.extra_kwarg] = (val or "") if spec.extra_attr == "_mode_topic" else val

                res = get_tools().execute(
                    spec.tool_name,
                    tctx,
                    bypass_thread_guard=False,
                    query=query_text,
                    history_text=history_text,
                    **extra_args,
                )

                data = _tool_result_dict(res, spec.tool_label, doc_type)

                if data.get("status") == "ok":
                    answer = data.get("result") or ""
                    if not isinstance(answer, str):
                        answer = str(answer)
                    if spec.prepend_web_cache:
                        from plugin.chatbot.web_research_chat import web_research_cache_chat_text

                        cache_block = web_research_cache_chat_text(data)
                        answer = cache_block + answer
                    turn.put((StreamQueueKind.CHUNK, answer + "\n"))
                    turn.put((StreamQueueKind.STREAM_DONE, {"assistant_content": answer}))
                elif data.get("status") in ("finished", "switch_mode") and spec.leave_status is not None:
                    assert spec.finish_msgid is not None
                    raw = data.get("result") or _(spec.finish_msgid)
                    if not isinstance(raw, str):
                        raw = str(raw)
                    done_payload: dict[str, Any] = {
                        "mode_finished": spec.key,
                        "spec_saved": bool(data.get("spec_saved", False)) if spec.tracks_spec_saved else False,
                        "assistant_content": raw,
                    }
                    turn.put((StreamQueueKind.CHUNK, raw + "\n"))
                    turn.put((StreamQueueKind.STREAM_DONE, done_payload))
                else:
                    msg = data.get("message") or data.get("result") or spec.default_error
                    note = "\n" + _("[{0} error: {1}]").format(spec.error_tag, msg) + "\n"
                    turn.put((StreamQueueKind.CHUNK, note))
                    # The painted note is the assistant message, same as a stream error.
                    done_payload = {"assistant_content": note.strip()}
                    if spec.leave_status is not None:
                        done_payload["mode_finished"] = spec.key
                        done_payload["spec_saved"] = False
                    turn.put((StreamQueueKind.STREAM_DONE, done_payload))
            except Exception as e:
                log.exception("Web/Librarian path ERROR [doc: %s]", doc_type)

                turn.put((StreamQueueKind.ERROR, format_error_payload(e)))

        def _finalize_research() -> None:
            finalize_sidebar_assistant_response(self._panel, allow_rerender=not self._panel.stop_requested)

        self._run_unified_worker_drain_loop(drain_q, run_search, "web", show_thinking=show_thinking, on_approval_callback=lambda item: show_inline_approval(self._panel, item), on_finished=_finalize_research)

    def _get_mcp_url(self) -> str | None:
        """Construct the local MCP streamable-HTTP endpoint URL from config."""
        if not as_bool(get_config("mcp.mcp_enabled")):
            return None
        from plugin.mcp_server.server import mcp_endpoint_url

        port = get_config("mcp.mcp_port")
        # MCP binds localhost only (mcp/module.yaml); host/ssl are not user settings.
        return mcp_endpoint_url("localhost", port, False)
