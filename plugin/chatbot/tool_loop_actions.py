"""Effect interpreter for the sidebar tool-calling loop.

``tool_loop_state.next_state`` stays pure: it returns effect descriptions.
This module is the command boundary where those descriptions touch UI,
session history, workers, tools, and document context.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Protocol

if TYPE_CHECKING:
    from plugin.chatbot.chat_session import ChatSession
    from plugin.framework.client.llm_client import LlmClient
    from plugin.framework.tool import SelectionPin

from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, STOP_BANNER, fold_transcript_chunk
from plugin.chatbot.chat_sidebar_mode import LIBRARIAN_HISTORY_SESSION_ID
from plugin.chatbot.compaction import tool_rows_after
from plugin.chatbot.memory import format_upsert_memory_chat_line
from plugin.chatbot.tool_loop_state import (
    AddMessageEffect,
    CleanupAudioEffect,
    ExitLoopEffect,
    LogAgentEffect,
    MessageRole,
    NO_TEXT_FROM_MODEL_BANNER,
    OUTCOME_STATUS_TEXT,
    SpawnFinalStreamEffect,
    SpawnLLMWorkerEffect,
    SpawnToolWorkerEffect,
    SendOutcome,
    TOOL_CALL_CUT_OFF_CODE,
    TOOL_CALL_CUT_OFF_MESSAGE,
    ToolLoopUIEffect,
    TriggerNextToolEffect,
    UIEffectKind,
    UpdateActivityStateEffect,
    UpdateDocumentContextEffect,
    format_running_tool_line,
)
from plugin.chatbot.web_research_chat import web_research_cache_chat_text
from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.client.model_fetcher import has_native_vision, set_native_audio_support
from plugin.framework.client.provider_detection import is_local_host
from plugin.framework.html_stripper import StreamingHTMLStripper
from plugin.framework.i18n import _
from plugin.framework.json_utils import safe_json_loads
from plugin.framework.config import get_config
from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL
from plugin.framework.url_utils import get_url_hostname
from plugin.framework.errors import (
    DocumentDisposedError,
    ToolExecutionError,
    best_effort,
    format_error_payload,
    is_disposal,
    resolve_exception_message,
    suppress_disposed,
)
from plugin.framework.logging import agent_log, update_activity_state
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import ApprovalCallback, SendCancellation, is_cancelled, wait_for_approval
from plugin.chatbot.send_state import spawn_scope
from plugin.framework.tool import ToolContext
from plugin.framework.worker_pool import run_in_background

log = logging.getLogger(__name__)

DELEGATE_TASK_CHAT_MAX = 120
_EMPTY_MODEL_DEBUG_CONTENT_PREVIEW_MAX = 120


def _describe_empty_response_content(content: Any) -> str:
    # crosshair: off
    if content is None:
        return "None"
    if content == "":
        return "empty"
    if not isinstance(content, str):
        content = str(content)
    if len(content) <= _EMPTY_MODEL_DEBUG_CONTENT_PREVIEW_MAX:
        return f"{len(content)} chars: {content!r}"
    preview = content[: _EMPTY_MODEL_DEBUG_CONTENT_PREVIEW_MAX - 3]
    return f"{len(content)} chars: {preview!r}..."


def _describe_empty_response_tool_calls(tool_calls: Any) -> str:
    # crosshair: off
    if tool_calls is None:
        return "none"
    if isinstance(tool_calls, list):
        return str(len(tool_calls))
    return "present"


def _empty_model_debug_line(round_num: int, response: Mapping[str, Any]) -> str:
    return "[Debug: %s]" % format_empty_model_response_debug(round_num, response)


def format_empty_model_response_debug(round_num: int, response: Mapping[str, Any]) -> str:
    """Compact API summary for sidebar when STREAM_DONE has no content and no tools."""
    # crosshair: off
    calls_note = _describe_empty_response_tool_calls(response.get("tool_calls"))
    parts = [
        f"round={round_num}",
        f"finish_reason={response.get('finish_reason')!r}",
        f"content={_describe_empty_response_content(response.get('content'))}",
        f"tool_calls={calls_note}",
    ]
    usage = response.get("usage")
    if isinstance(usage, dict) and usage:
        parts.append(f"usage={json.dumps(usage, separators=(',', ':'), default=str)}")
    images = response.get("images")
    if isinstance(images, list) and images:
        parts.append(f"images={len(images)}")
    return ", ".join(parts)


def domain_from_delegate_args(func_args: Mapping[str, Any]) -> str:
    # crosshair: off
    domain = func_args.get("domain")
    if isinstance(domain, str) and domain.strip():
        return domain.strip()
    return "?"


def is_web_research_call(name: str, args: Mapping[str, Any]) -> bool:
    """A delegation to the web_research domain, or a by-name call to the hidden web_research tool."""
    # Delegate gateways forward domain=web_research to WebResearchTool, and the
    # name == "web_research" arm covers a by-name call to the hidden tool so it
    # goes through the same approval and concurrency rules.
    return name == "web_research" or (name == DELEGATE_SUBAGENT_TOOL and args.get("domain") == "web_research")


def web_research_needs_approval(turn: TurnController | None) -> bool:
    """Web research asks Accept/Change/Reject when the setting is on or remote MCP text was seen this turn."""
    return bool(get_config("chatbot.prompt_for_web_research")) or (turn is not None and turn.external_mcp_result_seen)


# Suffixes for local-network hostnames that is_local_host intentionally excludes
# (it also gates redirects and TLS handling).
_LOCAL_NETWORK_SUFFIXES: tuple[str, ...] = (
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".localdomain",
)


def research_group_cap(endpoint: str) -> int:
    """Most web researches one tool group runs at once.

    A local server gets 1: a request queued behind another research's reply can pass
    request_timeout, and the turn waits for the whole group anyway.
    """
    host = get_url_hostname(endpoint).rstrip(".")
    # Exclude IPv6 literals (contain ":") so a global IPv6 address is not treated as a bare hostname.
    if is_local_host(host) or (
        host and (("." not in host and ":" not in host) or host.endswith(_LOCAL_NETWORK_SUFFIXES))
    ):
        return 1
    return int(get_config("chatbot.deep_research_concurrency"))


def _truncate_delegate_task(task: str, max_len: int = DELEGATE_TASK_CHAT_MAX) -> str:
    # crosshair: off
    # Display-only helper. Chat may show 120 chars; specialize still gets
    # kwargs["task"] intact (specialized_base.execute).
    one_line = task.replace("\n", " ").replace("\r", " ").strip()
    if len(one_line) <= max_len:
        return one_line
    return one_line[: max_len - 3] + "..."


def format_delegate_running_chat_line(func_args: Mapping[str, Any]) -> str:
    """One-line chat preview when a delegate gateway tool starts."""
    # crosshair: off
    domain = domain_from_delegate_args(func_args)
    raw_task = func_args.get("task")
    task_preview = "" if raw_task is None else _truncate_delegate_task(str(raw_task))
    if task_preview:
        return _("[Running delegate (%(domain)s): %(task)s]") % {"domain": domain, "task": task_preview} + "\n"
    return _("[Running delegate (%s)...]") % domain + "\n"


def _result_note(result_data: Mapping[str, Any]) -> str:
    """Chat label for a tool result.

    One label. ``dict.get("message", fallback)`` returns None when the
    key is present and null. A null or empty message falls through to
    Unknown error, status, or done.
    """
    # crosshair: off
    status = result_data.get("status")
    return result_data.get("message") or (_("Unknown error") if status == "error" else status or "done")


def format_delegate_result_chat_line(func_args: Mapping[str, Any], result_data: Mapping[str, Any]) -> str:
    # crosshair: off
    """Completion line for delegate gateway tools (domain shown; success is short)."""
    domain = domain_from_delegate_args(func_args)
    label = domain
    # Researches in one group finish in any order, so the task preview tells their result lines apart.
    if domain == "web_research":
        raw_task = func_args.get("task")
        task_preview = "" if raw_task is None else _truncate_delegate_task(str(raw_task), 60)
        if task_preview:
            label = f"{domain}: {task_preview}"
    status = result_data.get("status")
    if status == "error":
        return _("[delegate (%(label)s) failed: %(note)s]") % {"label": label, "note": _result_note(result_data)} + "\n"
    if status == "incomplete":
        return _("[delegate (%(label)s) incomplete: %(note)s]") % {"label": label, "note": _result_note(result_data)} + "\n"
    cache_block = web_research_cache_chat_text(result_data) if domain == "web_research" else ""
    # Vision gateway shortcut (local OCR) surfaces a user-facing message; other
    # delegate domains carry long internal workflow text that must stay off chat.
    msg = result_data.get("message")
    if domain == "vision" and isinstance(msg, str) and msg.strip():
        return cache_block + _("[delegate (%(label)s): %(note)s]") % {"label": label, "note": msg.strip()} + "\n"
    return cache_block + _("[delegate (%s): done]") % label + "\n"


def format_tool_running_ui(func_name: str, func_args: Mapping[str, Any]) -> tuple[str, str]:
    """Status bar text and chat run-line when a tool starts executing."""
    # crosshair: off
    if func_name == DELEGATE_SUBAGENT_TOOL:
        return _("Running: delegate (%s)") % domain_from_delegate_args(func_args), format_delegate_running_chat_line(func_args)
    if func_name == "memory_upsert":
        return _("Running: %s") % func_name, format_upsert_memory_chat_line(func_args)
    return _("Running: %s") % func_name, format_running_tool_line(func_name)


def format_tool_result_chat_text(func_name: str, func_args: Mapping[str, Any], result_data: Mapping[str, Any]) -> str:
    """Chat append body for a tool result (error or success); does not mutate *result_data*."""
    # crosshair: off
    status = result_data.get("status")
    if func_name == DELEGATE_SUBAGENT_TOOL:
        detailed_text = format_delegate_result_chat_line(func_args, result_data)
    else:
        note = _result_note(result_data)
        if status == "error":
            detailed_text = f"[{func_name} failed: {note}]\n"
        elif func_name == "web_research":
            detailed_text = web_research_cache_chat_text(result_data) + f"[{func_name}: {note}]\n"
        else:
            detailed_text = f"[{func_name}: {note}]\n"

    if status == "error":
        raw_details = result_data.get("details", {})
        # Copy before popping traceback so callers' result_data is not mutated.
        details = dict(raw_details) if isinstance(raw_details, dict) else {}
        if details:
            tb = details.pop("traceback", None)
            if details:
                detailed_text += f"Details: {json.dumps(details, indent=2)}\n"
            if isinstance(tb, str) and tb.strip() and tb.strip() != "NoneType: None":
                detailed_text += f"Traceback:\n{tb}\n"
    return detailed_text


def format_replaced_zero_debug_line(func_args_str: str) -> str:
    """Preview parameters when apply_content finds 0 occurrences."""
    # crosshair: off
    params_display = func_args_str if len(func_args_str) <= 800 else func_args_str[:800] + "..."
    return f"[Debug: params {params_display}]\n"


def is_replaced_zero_result(result_data: Mapping[str, Any]) -> bool:
    """True when apply_content reported a failed replacement (replaced_count == 0, status != 'ok')."""
    # crosshair: off
    # Plain dict/str only — isinstance(str) is true for CrossHair LazyIntSymbolicStr.
    # Only a real int zero counts. ``replaced_count == 0`` is also true
    # for False, which would append the debug params line.
    return (
        type(result_data) is dict
        and result_data.get("status") != "ok"
        and type(result_data.get("replaced_count")) is int
        and result_data.get("replaced_count") == 0
    )


# Stop writes this as an ordinary assistant row. It is not matched by text
# to decide whether a dead turn may still paint.
STOP_LINE = f"\n{STOP_BANNER}\n"
# One row per tool call that never received a result. Not a second controller.
_CANCELLED_TOOL = "Cancelled by user. The call may have completed."


class TurnController:
    """One sidebar send. Stop or the next send aborts it and drops the reference.

    This object is the turn. A generation counter, a pinned ``_apply_turn``,
    and a separate worker queue would be three copies of "which send is
    this": Stop and a newer send would leave the old object alive so the
    banner could still paint, and callbacks would keep enqueueing onto
    those queues. The queue, the HTML stripper, and the document
    model captured at spawn live here. The host does not keep a second copy.
    Workers enqueue on this object and do not append to ``session.messages``.
    ``abort`` makes later ``put`` calls no-ops and seals the batcher so
    Stop can still flush the 250 ms tail once. The host holds at most one
    (``_turn``). The sidebar paints ``session.messages``; streamed tokens
    are the open row on that list.
    """

    session: ChatSession | None
    messages: list[dict[str, Any]]
    queue: Any
    batcher: Any
    model: Any
    text_model: str | None
    endpoint: str | None
    stripper: StreamingHTMLStripper | None
    alive: bool
    _stop_banner_appended: bool
    _stop_committed: bool
    _stop_partial_text: str | None
    closed_by_document: bool
    send_start_msg_count: int
    overflow_compact_attempts: int
    last_compact_reason: str | None
    last_compact_tokens_before: int | None
    last_compact_tokens_after: int | None
    active_client: "LlmClient | None"
    active_max_tokens: int
    active_tools: list[dict[str, Any]] | None
    active_execute_tool_fn: Callable[..., Any] | None
    active_query_text: str | None
    slash_sidebar_only: bool
    outcome: SendOutcome | None
    external_mcp_result_seen: bool
    selection_pin: SelectionPin | None

    def __init__(
        self,
        session: ChatSession | None,
        model: Any = None,
    ) -> None:
        self.session = session
        self.messages = session.messages if session is not None else []
        self.send_start_msg_count = len(self.messages)
        self.queue = None
        self.batcher = None
        self.model = model
        self.text_model = None
        self.endpoint = None
        self.stripper = StreamingHTMLStripper()
        self.alive = True
        self._stop_banner_appended = False
        self._stop_committed = False
        self._stop_partial_text = None
        self.closed_by_document = False
        self.selection_pin = None
        self.overflow_compact_attempts = 0
        self.last_compact_reason = None
        self.last_compact_tokens_before = None
        self.last_compact_tokens_after = None
        self.active_client = None
        self.active_max_tokens = 0
        self.active_tools = None
        self.active_execute_tool_fn = None
        self.active_query_text = None
        self.slash_sidebar_only = False
        self.outcome = None
        self.external_mcp_result_seen = False

    def same_messages(self) -> bool:
        """Clear replaces the list. A write against the old list must not land."""
        return self.session is None or self.session.messages is self.messages

    def stored_user_row(self) -> bool:
        """True when this turn appended a user row after the snapshot taken in __init__.

        Rows already on the list at begin_send_turn do not count.
        """
        if not self.same_messages():
            return False
        return any(
            msg.get("role") == "user"
            for msg in self.messages[self.send_start_msg_count :]
        )

    def awaiting_reply(self) -> bool:
        """True when this turn's last non-open row since begin_send_turn is a user row.

        Open transcript rows (such as set-up status lines painted by a handler)
        are skipped so a Stop after them still closes the turn; a committed
        assistant or tool row means a reply has already landed.
        """
        if not self.same_messages():
            return False
        for msg in reversed(self.messages[self.send_start_msg_count :]):
            if msg.get(OPEN_TRANSCRIPT):
                continue
            return msg.get("role") == "user"
        return False

    def abort(self) -> None:
        """Refuse later callbacks. Idempotent."""
        self.alive = False
        # Keep the 250 ms buffer so Stop's flush_pending can emit it once.
        # seal() stops the timer and rejects later puts.
        if self.batcher is not None:
            self.batcher.seal()

    def end(self) -> None:
        """Refuse later callbacks and drop any pending batcher tail.

        ``discard()`` sets the dropped flag, clears the buffer, and stops the
        timer in one lock hold. Stop uses ``abort`` instead so ``flush_pending``
        can still emit the sealed buffer.
        """
        self.alive = False
        if self.batcher is not None:
            self.batcher.discard()

    def can_paint_stream(self, host: Any) -> bool:
        """True when the drain may still fold a chunk onto this turn.

        Stop latches, then aborts, then ``flush_pending`` runs, so that tail
        still paints until ``close_stopped``. A non-Stop abort refuses further
        chunks.
        """
        if not self.can_write(host):
            return False
        return self.alive or (host.stop_requested and not self._stop_committed)

    def open_text(self) -> str:
        """Assistant bytes already folded into this turn's message list."""
        if not self.messages or not self.same_messages():
            return ""
        last = self.messages[-1]
        if not last.get(OPEN_TRANSCRIPT):
            return ""
        return last["content"].strip()

    def put(self, item: Any) -> bool:
        """Enqueue only while this turn is alive.

        After abort the item is dropped, not parked for a later drain. Aborted turns must
        not leave control items that bypass the live batcher.
        """
        if not self.alive:
            return False
        target = spawn_queue(self)
        if target is None:
            return False
        target.put(item)
        return True

    def can_write(self, host: Any) -> bool:
        """A transcript write is allowed only for the host's current turn when open and not closed by document.

        Stop has already aborted the turn. The close still stores here until
        a newer send replaces ``_turn`` or Clear replaces the list. A dead
        turn that is no longer current, or whose list identity changed, refuses.
        """
        if self.closed_by_document or self.session is None:
            return False
        if current_turn(host) is not self:
            return False
        return self.same_messages()

    def fold_chunk(self, host: Any, text: str, role: str = "assistant") -> bool:
        """Append *text* to this turn's list. Workers must not call this."""
        if not text or not self.can_write(host):
            return False
        assert self.session is not None
        return fold_transcript_chunk(self.session, text, role)

    def take_stripper_tail(self) -> str:
        """Finish the HTML stripper and return any held fragment.

        Stop aborts the turn before the drain's finalize runs, so this flushes
        any unclosed-tag tail still held in the stripper before the answer is stored.
        """
        stripper = self.stripper
        self.stripper = None
        if stripper is None:
            return ""
        return best_effort(stripper.finalize, "stripper finalize on stop failed", default="")

    def take_open_text(self, host: Any) -> str:
        """Finish the stripper, fold any leftover tail into the open row, and return the open text.

        The open row is not sent to the model and is replaced when the committed assistant
        message is added, so any terminal path that closes a turn must read the open text first.
        """
        tail = self.take_stripper_tail()
        if tail:
            self.fold_chunk(host, tail)
        return self.open_text()

    def close_stopped(self, host: Any, partial: str | None = None, *, replace_open: bool = False) -> None:
        """Finalise this turn after Stop.

        A running tool cannot be killed. Enqueue is already a no-op, so its
        later result is discarded. Document side effects may still land.
        Rows already written stay. The open assistant row is committed, each
        tool call with no tool row gets one cancelled row, and the stop line
        is an ordinary assistant message. ``tool_calls`` are not removed.
        ``replace_open`` is for an agent turn: the open row also holds tool
        lines and thinking, so the stored answer is ``partial`` instead.
        """
        if not self.can_write(host):
            return
        assert self.session is not None
        # Both send_handlers.on_stopped and tool_loop._handle_stream_stopped call this.
        # A second call would find a finished stripper and no open row, and would store
        # another "No response." and another STOP_LINE. _stop_committed guards the
        # stored rows; _stop_banner_appended guards the painted line.
        if self._stop_committed:
            return
        self._stop_committed = True
        emitted = self.take_open_text(host)
        fallback = partial.strip() if isinstance(partial, str) else ""
        chosen = ("" if replace_open else emitted) or (fallback if fallback != "No response." else "")
        if chosen:
            persist_assistant_on_turn(host, content=chosen)
        closed = _append_cancelled_tool_rows(self.messages)
        if not chosen and closed == 0:
            persist_assistant_on_turn(host, content="No response.")
        persist_assistant_on_turn(host, content=STOP_LINE)


def note_stop_partial(turn: TurnController, response: Any) -> None:
    """Remember assistant text from a stopped round that had no tool calls.

    The drain's stop callback takes no queue payload, so the text rides
    on the turn. Partial ``tool_calls`` must not be executed, so a response
    that includes them is not stored as the assistant message. Dropping the
    worker text on ``STOPPED`` stores ``No response.`` after the sidebar
    has already shown the tokens.
    """
    if isinstance(response, dict):
        calls = response.get("tool_calls")
        if isinstance(calls, list) and calls:
            return
        raw = response.get("content")
        text = raw if isinstance(raw, str) else ""
    elif isinstance(response, str):
        text = response
    else:
        return
    turn._stop_partial_text = text.strip()


def take_stop_partial(turn: TurnController | None) -> str | None:
    if turn is None:
        return None
    text = turn._stop_partial_text
    turn._stop_partial_text = None
    return text


# current_turn: host._turn while it is a TurnController, including after
# abort, until drop_turn. Not a liveness check.
# running_turn: that turn when it is still alive and can write.
# Spawn and in-flight work. None after Stop, Clear, or a newer send.
# session_for_turn: the session when this turn is still current and can write,
# including an aborted turn. Close, TTS, and other transcript reads. None after
# Clear or a newer send.
def current_turn(host: Any) -> TurnController | None:
    turn = getattr(host, "_turn", None)
    if isinstance(turn, TurnController):
        return turn
    return None


def finalize_sidebar_assistant_response(listener: ToolLoopActionHost, *, allow_rerender: bool = True) -> None:
    """Re-import the last assistant message as HTML when rich sidebar is active.

    Skip HTML rerender after an API error. Drain ERROR appends ``[API error: …]``;
    rerender looks up the previous HTML assistant message and
    ``rollback_rich_insert`` would delete that error line.

    Skip rerender after Stop. The Stop path already stored the partial answer
    and the ``[Stopped by user]`` row, then painted that list. A second paint
    is not required, and a splice here would truncate the tail and paste the
    answer without the marker.

    Empty / truncated STREAM_DONE must AddMessageEffect the banner (see
    ``tool_loop_state``) so this path does not paste the previous HTML assistant
    over ``[Response truncated]`` / ``[No text from model]``.
    """
    # Append a leftover unclosed tag on success when rerender did not replace
    # the control (a successful rerender already replaced it from the session).
    # Stop and terminal error paths finish the stripper earlier in take_open_text,
    # folding the tail into the committed assistant message.
    replaced = False
    if not send_outcome_is_error(listener) and allow_rerender:
        replaced = listener.rerender_rich_text_session()

    turn = current_turn(listener)
    if turn is not None and not turn.same_messages():
        return
    leftover = turn.take_stripper_tail() if turn is not None else ""
    if leftover and not replaced:
        listener._append_response(leftover, role="assistant")

    # Append STOP_LINE to the control for this stopped turn. Skipping rerender
    # keeps the ramble from painting over the banner, and close_stopped only
    # persists the line on session.messages, so the control draws it here.
    stop_requested = listener.stop_requested or not allow_rerender
    if stop_requested and not send_outcome_is_error(listener):
        if turn is not None:
            if turn._stop_banner_appended:
                return
            turn._stop_banner_appended = True
        # Lazy: UNO-free boundary (dialogs imports UNO helpers).
        from plugin.chatbot.dialogs import get_control_text, set_control_text

        action = "finalize_sidebar_assistant_response: append STOP_LINE"
        widget = listener.rich_text_widget
        if widget is not None:
            def _append_stop_line() -> None:
                with suppress_disposed(action, logger=log):
                    widget.append_chunk(STOP_LINE)

            listener._run_rich_ui(_append_stop_line)
        else:
            control = listener.response_control
            if control is not None:
                with suppress_disposed(action, logger=log):
                    if control.getModel():
                        cur = get_control_text(control)
                        set_control_text(control, cur + STOP_LINE)


def assign_send_outcome(host: Any, outcome: SendOutcome | None) -> None:
    """Record how this send ended. None means an earlier path already explained itself."""
    turn = current_turn(host)
    if turn is not None:
        turn.outcome = outcome
    else:
        host._orphan_send_outcome = outcome


def _send_outcome(host: Any) -> SendOutcome | None:
    turn = current_turn(host)
    return turn.outcome if turn is not None else host._orphan_send_outcome


def send_outcome_terminal_display(host: Any) -> str:
    """Map the turn outcome to the status-line literals ``_close_turn_ui`` expects."""
    oc = _send_outcome(host)
    return "" if oc is None else OUTCOME_STATUS_TEXT[oc]


def send_outcome_is_error(host: Any) -> bool:
    return _send_outcome(host) == "error"


def send_outcome_is_stopped(host: Any) -> bool:
    return _send_outcome(host) == "stopped"


def abort_turn(host: Any) -> None:
    """Stop, a mode change, or dispose. The host still names this turn until ``drop_turn``."""
    turn = current_turn(host)
    if turn is not None:
        turn.abort()


def drop_turn(host: Any) -> None:
    """The drain has finished. Forget the turn so a late callback cannot find it."""
    turn = current_turn(host)
    if turn is None:
        return
    if turn.outcome is not None:
        host._orphan_send_outcome = turn.outcome
    turn.end()
    host._turn = None


def begin_send_turn(host: Any) -> TurnController:
    """Start a send. The previous turn, if any, is aborted and replaced.

    Called before any worker spawns. There is no later rebind: Clear and a
    mode change abort this turn, then replace the list or the session.
    """
    previous = current_turn(host)
    if previous is not None:
        previous.end()
    turn = TurnController(host.session)
    orphan = host._orphan_send_outcome
    if orphan is not None:
        turn.outcome = orphan
        host._orphan_send_outcome = None
    host._turn = turn
    return turn


def running_turn(host: Any) -> TurnController | None:
    """The live turn, or None once Stop, Clear, or a new send has ended it."""
    turn = current_turn(host)
    if turn is not None and turn.alive and turn.can_write(host):
        return turn
    return None


def session_for_turn(host: Any) -> ChatSession | None:
    """The session this send bound. None when the turn is gone or the list changed."""
    turn = current_turn(host)
    if turn is not None and turn.can_write(host):
        return turn.session
    return None


def turn_session_or_stop(host: Any) -> ChatSession | None:
    """The session for this send. None when the turn is already over.

    ``_do_send`` starts the turn before this runs. A direct call with no
    turn yet starts one. An aborted turn is not replaced: that rebind wrote
    the reply onto a session the turn did not start with.
    """
    if current_turn(host) is None:
        begin_send_turn(host)
    turn = running_turn(host)
    if turn is None:
        return None
    return turn.session


def mark_untitled_document_modified(model: Any, session: ChatSession) -> None:
    """Mark an untitled document modified once a message enters its chat.

    Opening the sidebar restores ``isModified()`` to False (``keep_unmodified``),
    so an untitled document with a chat would otherwise close without prompting
    and be replaced when opening another file
    (``framework/source/loadenv/loadenv.cxx:1522-1566``). Librarian history is
    profile-global and does not belong to the document.
    """
    if model is None or session.session_id == LIBRARIAN_HISTORY_SESSION_ID:
        return
    with suppress_disposed("mark untitled document modified", logger=log):
        if model.getURL():
            return
        # Writer resets modified when Undo returns to its save mark
        # (UndoManager::impl_DoUndoRedo, sw/source/core/undo/docundo.cxx:732-742),
        # and SwDocShell::SetModified drops that mark only on an
        # unmodified-to-modified change (sw/source/uibase/app/docsh2.cxx:1454-1461).
        if model.isModified():
            model.setModified(False)
        model.setModified(True)


def spawn_queue(turn: TurnController) -> Any:
    """The queue the drain attached. The batcher wraps it when batching is on."""
    return turn.batcher or turn.queue


def _append_cancelled_tool_rows(messages: list[Any]) -> int:
    """Append one cancelled tool row for each call that has none.

    The row is inserted with that assistant message's other tool rows so
    the pair stays adjacent. ``tool_calls`` on the assistant message stay.

    ``answered`` is scoped to one assistant message. A global set treats a
    reused tool-call id (providers emit ``call_0`` again on the next turn)
    as already answered, skips the synthetic cancelled row, and the next
    request comes back 400. The walk is ``tool_rows_after``, the same walk
    ``sanitize_tool_pairs`` uses, so the tool-line open rows the sidebar folds
    between the assistant message and its results are skipped and an answered
    call gets no second row; a filler lands after the existing results of that
    block.
    """
    added = 0
    index = 0
    while index < len(messages):
        msg = messages[index]
        calls = msg.get("tool_calls") if isinstance(msg, dict) and msg.get("role") == "assistant" else None
        if not isinstance(calls, list) or not calls:
            index += 1
            continue

        tools, insert_at = tool_rows_after(messages, index + 1)
        answered = {
            t.get("tool_call_id")
            for t in tools
            if isinstance(t.get("tool_call_id"), str) and t.get("tool_call_id")
        }
        for call in calls:
            call_id = call.get("id") if isinstance(call, dict) else None
            if not isinstance(call_id, str) or not call_id or call_id in answered:
                continue
            messages.insert(
                insert_at,
                {"role": "tool", "tool_call_id": call_id, "content": _CANCELLED_TOOL},
            )
            answered.add(call_id)
            insert_at += 1
            added += 1
        index = insert_at
    return added


def put_for_turn(turn: TurnController | None, item: Any) -> bool:
    """Workers enqueue on the controller they captured. They do not touch the transcript.

    Callers enqueue on the turn they captured. There is no ``host`` or
    ``q`` parameter to write through.
    A worker must not assign ``turn.queue``; the drain attached the queue before spawn.
    After abort, ``put`` is a no-op.
    """
    if turn is None:
        return False
    return turn.put(item)


def inline_approval_callback(turn: TurnController | None, cancel: SendCancellation | None) -> ApprovalCallback:
    """Worker side of inline Accept/Change/Reject approval.

    A dead turn returns ``(False, None)`` without waiting, so the worker never
    parks on a card that no drain will show. Reject, Stop, or an event the
    drain set without a decision (``_set_approval_event``) enqueues ``STOPPED``.
    Reject ends the turn as Stop does, so the model does not carry on without
    the data it asked for. The card's state lives in
    ``panel_events.begin_inline_web_approval`` and
    ``finish_inline_web_approval``.
    """

    def _approve(query_for_engine: str, tool_name: str, args: Any) -> tuple[bool, str | None]:
        event = threading.Event()
        if not put_for_turn(turn, (StreamQueueKind.APPROVAL_REQUIRED, query_for_engine, tool_name, event)):
            return (False, None)
        # wait_for_approval also wakes when the scope is cancelled: Stop can
        # land before the drain shows the card, and then there is no card to close.
        if not wait_for_approval(event, cancel) or not getattr(event, "approved", False):
            put_for_turn(turn, (StreamQueueKind.STOPPED,))
            return (False, None)
        return (True, getattr(event, "query_override", None))

    return _approve


def show_inline_approval(host: Any, item: Any) -> None:
    """Main-thread drain handler for ``APPROVAL_REQUIRED``: show the inline card for *item*'s event.

    ``inline_approval_callback`` is the sole producer of this 4-tuple and always
    supplies an ``Event`` (ACP's 5-tuple goes to its own handler). The card's
    state lives in ``panel_events.begin_inline_web_approval`` and
    ``finish_inline_web_approval``.
    """
    host._events.begin_inline_web_approval(item[1], item[3])
    log.info("inline approval required: tool=%s (Accept/Change/Reject)", item[2])


def persist_assistant_on_turn(
    host: Any,
    content: Any = None,
    tool_calls: Any = None,
    reasoning_replay: Any = None,
) -> None:
    session = session_for_turn(host)
    if session is not None:
        session.add_assistant_message(content=content, tool_calls=tool_calls, reasoning_replay=reasoning_replay)


def _queue_tool_failure(call_id: str, func_name: str, func_args_str: str, exc: BaseException, turn: TurnController) -> None:
    """Queue a tool failure. A disposed document ends the loop.

    A closed document is not a normal tool error. Turning every exception
    into a JSON payload and queuing ``TOOL_DONE`` lets the loop continue.
    ``is_disposal`` is the tool-boundary check; a bare ``RuntimeException``
    from a live document is not disposal.
    """
    formatted = format_error_payload(exc)
    if is_disposal(exc):
        put_for_turn(turn, (StreamQueueKind.ERROR, formatted))
        return
    put_for_turn(turn, (StreamQueueKind.TOOL_DONE, call_id, func_name, func_args_str, json.dumps(formatted, default=str)))


def typed_api_key(client: LlmClient | None) -> str | None:
    """Return the trimmed API key from ``client.config``, or ``None`` if absent or blank."""
    if client is None:
        return None
    key = str(client.config.get("api_key") or "").strip()
    return key or None


def drop_mcp_image_without_vision(res: dict[str, Any], turn: TurnController | None) -> dict[str, Any]:
    """Keep image_get's ``_mcp_image`` only when the turn's chat model is known to have vision.

    Discussion #2268: the sidebar sent the base64 as tool text (about 300k
    chars), and Ollama returned HTTP 500. Runs on the tool worker, so
    has_native_vision may fetch inline: Ollama ``/api/show`` capabilities and the
    OpenRouter/Together ``input_modalities`` catalog, each cached per process.
    Keeps ``_mcp_image`` only when vision is explicitly True.
    """
    vision = False
    if turn is not None and turn.text_model:
        model_id = turn.text_model
        typed_key = typed_api_key(turn.active_client)
        vision = has_native_vision(model_id, turn.endpoint, api_key_override=typed_key) is True
    if vision:
        return res
    stripped = {key: value for key, value in res.items() if key != "_mcp_image"}
    stripped["image"] = "[image omitted: model has no vision]"
    return stripped


def tool_message_content(content: Any) -> Any:
    """Tool row content. A kept ``_mcp_image`` becomes an ``image_url`` part.

    The text keeps a short marker in place of the base64.
    normalize_multimodal_messages then moves the part to the preceding user
    message, except where the wire format accepts images in tool results
    (Anthropic, OpenAI Responses).
    """
    if not isinstance(content, str) or '"_mcp_image"' not in content:
        return content
    data = safe_json_loads(content)
    image = data.get("_mcp_image") if isinstance(data, dict) else None
    if not isinstance(image, dict):
        return content
    assert isinstance(data, dict)
    b64 = image.get("data")
    mime = image.get("mimeType")
    assert isinstance(b64, str) and isinstance(mime, str), "image_get always sets data and mimeType"
    text = {key: value for key, value in data.items() if key != "_mcp_image"}
    text["image"] = "[image: %s, %d KB attached]" % (mime, (len(b64) * 3 // 4 + 1023) // 1024)
    return [{"type": "text", "text": json.dumps(text, default=str)}, {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]


class ToolLoopActionHost(Protocol):
    ctx: Any
    image_model_selector: Any
    audio_wav_path: str | None
    _send_cancellation: SendCancellation | None
    _tool_calling: Any
    _tool_loop_interpreter: Any
    rich_text_widget: Any
    response_control: Any
    status_control: Any
    cached_doc_type: str | None
    cached_uno_services: frozenset[str] | None

    # Read-only so a host whose session is never None satisfies the protocol.
    @property
    def session(self) -> ChatSession | None: ...
    @property
    def stop_requested(self) -> bool: ...
    def rerender_rich_text_session(self) -> bool: ...
    def _run_rich_ui(self, fn: Any, *args: Any, **kwargs: Any) -> Any: ...
    def _append_response(self, text: str, is_thinking: bool = False, role: str = "assistant", *, literal: bool = False) -> None: ...
    def _set_status(self, text: str) -> None: ...
    def get_document_model(self) -> Any: ...


def openai_tool_schemas(
    *,
    doc_type: str | None,
    uno_services_supported: frozenset[str] | None,
    ctx: Any,
    doc: Any,
) -> list[dict[str, Any]]:
    """Return OpenAI-format tool schemas for the sidebar tool loop and slash commands."""
    # Lazy: bootstrap boundary (plugin.app.get_tools).
    from plugin.app import get_tools

    return get_tools().get_schemas(
        "openai",
        doc_type=doc_type,
        uno_services_supported=uno_services_supported,
        ctx=ctx,
        doc=doc,
    )


def build_tool_execute_fn(
    host: ToolLoopActionHost,
    doc_type_str: str,
) -> Callable[..., str]:
    """Build the tool executor used by SpawnToolWorkerEffect.

    The returned callable is intentionally independent from the send setup code
    so tests can verify ToolContext wiring and error serialization without
    starting a full sidebar send.
    """

    def execute_fn(
        name: str,
        args: Any,
        doc: Any,
        ctx: Any,
        status_callback: Callable[[str], None] | None = None,
        append_thinking_callback: Callable[[str], None] | None = None,
        *,
        captured_turn: TurnController | None = None,
        # Caller passes the spawn-time scope; never read host._send_cancellation here (drain clears it).
        send_cancellation: SendCancellation | None = None,
    ) -> str:
        # Lazy: bootstrap boundary (plugin.app.get_tools).
        from plugin.app import get_tools as _get_tools

        approval_cb: Any = None
        chat_append_cb: Any = None
        if not isinstance(args, dict) and args is not None:
            err = ToolExecutionError("Tool arguments must be a dictionary", code="TOOL_ARGS_INVALID")
            return json.dumps(format_error_payload(err), default=str)
        safe_args = args if isinstance(args, dict) else {}

        delegate_domain = str(safe_args.get("domain") or "") if name == DELEGATE_SUBAGENT_TOOL else ""
        needs_web_research_ui = is_web_research_call(name, safe_args)
        needs_document_research_ui = delegate_domain == "document_research"
        needs_mcp_ui = delegate_domain == "mcp"
        if needs_web_research_ui or needs_document_research_ui or needs_mcp_ui:
            chat_append_cb = lambda text: put_for_turn(captured_turn, (StreamQueueKind.CHUNK, text))  # noqa: E731

        prompt_for_web = False
        if needs_web_research_ui:
            try:
                prompt_for_web = web_research_needs_approval(captured_turn)
            except Exception as ex:
                # Fail closed. Leaving approval_cb as None after a config
                # error skips Accept/Change/Reject: web_research prompts when
                # the callback is set, so the search would run without approval.
                log.warning("tool_loop: web_research approval setup failed: %s", ex)
                err = ToolExecutionError(
                    "Web research approval could not be shown. The search was not started.",
                    code="WEB_RESEARCH_APPROVAL_UNAVAILABLE",
                )
                return json.dumps(format_error_payload(err), default=str)

        # Remote MCP tools decide from server trust and readOnlyHint whether to ask,
        # and refuse to run when they must ask but have no callback (plugin/mcp_client/client.py).
        if prompt_for_web or needs_mcp_ui:
            approval_cb = inline_approval_callback(captured_turn, send_cancellation)

        active_page_idx = None
        if doc_type_str in ("draw", "impress"):
            # Lazy: UNO-free boundary / Draw-only bridge.
            from plugin.draw.bridge import DrawBridge

            # Async gateways (delegate_to_subagent) run
            # execute_fn on the worker; hasattr(doc, "getDrawPages") is UNO.
            active_page_idx = best_effort(
                lambda: main.call(lambda: DrawBridge(doc).get_active_page_index()),
                f"execute_fn: failed to get active page index for {doc_type_str}",
            )

        tctx = ToolContext(
            doc=doc,
            ctx=ctx,
            doc_type=doc_type_str,
            services=_get_tools().services,
            caller="chat",
            active_page_index=active_page_idx,
            status_callback=status_callback,
            append_thinking_callback=append_thinking_callback,
            approval_callback=approval_cb,
            chat_append_callback=chat_append_cb,
            send_cancellation=send_cancellation,
            uno_services_supported=host.cached_uno_services,
            selection_pin=captured_turn.selection_pin if captured_turn is not None else None,
        )
        # ToolRegistry.execute binds keyword-only bypass_thread_guard (and
        # ctx/tool_name) from **safe_args, so a model argument can skip
        # execute_safe or collide with those parameters. Copy so the stored
        # tool-call dict stays intact, drop the keys, and pass False. A
        # chat argument must not set the eval-harness switch.
        call_args = {key: value for key, value in safe_args.items() if key not in ("bypass_thread_guard", "ctx", "tool_name")}
        res = _get_tools().execute(name, tctx, bypass_thread_guard=False, **call_args)
        # Remote MCP text from an mcp delegation is untrusted and can steer the model into
        # exfiltrating data via search queries, so web research asks for approval for the rest of the turn.
        if needs_mcp_ui and captured_turn is not None:
            captured_turn.external_mcp_result_seen = True
        # ToolRegistry.execute returns DOCUMENT_DISPOSED as a dict; returning that
        # JSON would queue TOOL_DONE and the loop would keep going on a
        # dead document. Raising DocumentDisposedError lets
        # ``_queue_tool_failure``'s ``is_disposal`` end the loop.
        if isinstance(res, dict) and res.get("code") == "DOCUMENT_DISPOSED":
            message = res.get("message")
            text = message.strip() if isinstance(message, str) and message.strip() else "Document was closed or disposed by LibreOffice"
            raise DocumentDisposedError(text)
        if isinstance(res, dict) and isinstance(res.get("_mcp_image"), dict):
            res = drop_mcp_image_without_vision(res, captured_turn)
        return json.dumps(res, default=str) if isinstance(res, dict) else str(res)

    return execute_fn


class ToolLoopEffectInterpreter:
    """Execute tool-loop effects against a concrete sidebar host."""

    host: ToolLoopActionHost

    def __init__(self, host: ToolLoopActionHost) -> None:
        self.host = host

    def _live_spawn_target(self) -> tuple[TurnController, Any] | None:
        turn = running_turn(self.host)
        if turn is None or turn.active_client is None:
            return None
        q = spawn_queue(turn)
        if q is None:
            return None
        return turn, q

    def execute(self, effect: Any) -> bool:
        """Run one effect and return True when the drain loop should exit."""

        host = self.host
        if isinstance(effect, ExitLoopEffect):
            return True
        if isinstance(effect, TriggerNextToolEffect):
            put_for_turn(current_turn(host), (StreamQueueKind.NEXT_TOOL,))
        elif isinstance(effect, SpawnFinalStreamEffect):
            target = self._live_spawn_target()
            if target is None:
                return True
            turn, q = target
            host._tool_calling.spawn_final_stream(
                q, turn.active_client, turn.active_max_tokens, tools=turn.active_tools
            )
        elif isinstance(effect, UpdateDocumentContextEffect):
            return self._refresh_document_context()
        elif isinstance(effect, ToolLoopUIEffect):
            self._execute_ui_effect(effect)
        elif isinstance(effect, LogAgentEffect):
            agent_log(effect.location, effect.message, data=effect.data)
        elif isinstance(effect, AddMessageEffect):
            self._add_message(effect)
        elif isinstance(effect, SpawnLLMWorkerEffect):
            target = self._live_spawn_target()
            if target is None:
                return True
            turn, q = target
            host._tool_calling.refresh_active_tools_for_session()
            host._tool_calling.spawn_llm_worker(q, turn.active_client, turn.active_max_tokens, turn.active_tools or [], effect.round_num)
        elif isinstance(effect, UpdateActivityStateEffect):
            update_activity_state(effect.phase, round_num=effect.round_num, tool_name=effect.tool_name, status_control=host.status_control, owner=id(host))
        elif isinstance(effect, CleanupAudioEffect):
            self._cleanup_audio()
        elif isinstance(effect, SpawnToolWorkerEffect):
            return self._spawn_tool_worker(effect)
        return False

    def _refresh_document_context(self) -> bool:
        """Refresh the document snapshot. Return True when the drain should stop.

        A missing or disposed document stops the drain, matching _do_send. Do not keep
        streaming with a stale snapshot.
        """
        host = self.host
        turn = running_turn(host)
        if turn is None:
            # Clear replaced the message list, or the turn was aborted.
            # Do not write [DOCUMENT CONTENT] onto the wiped chat.
            return True
        # running_turn goes through can_write, which refuses a turn with no session.
        assert turn.session is not None

        def _fail(message: str) -> bool:
            host._append_response(message)
            assign_send_outcome(host, "error")
            host._set_status(_("Error"))
            return True

        try:
            # The frame document is the live snapshot. The model captured on
            # the turn is what tool workers run against. Every action host has
            # the method; falling back to turn.model would refresh from the spawn
            # capture.
            doc = host.get_document_model()
            if not doc:
                log.debug("Tool loop: document disposed during context refresh")
                return _fail("\n" + _("[Document closed or unavailable.]") + "\n")
            pin = turn.selection_pin
            turn.session.refresh_document_context(
                doc, host.ctx, selection=pin.range if pin is not None and pin.applies_to(doc) else None
            )
            return False
        except Exception as exc:
            if is_disposal(exc):
                log.debug("Tool loop: document disposed during context refresh", exc_info=True)
                return _fail("\n" + _("[Document closed or unavailable.]") + "\n")
            log.exception("Tool loop: failed to refresh document context after mutating tool")
            return _fail("\n" + _("[Error reading document: %s]") % resolve_exception_message(exc) + "\n")

    def _execute_ui_effect(self, effect: ToolLoopUIEffect) -> None:
        host = self.host
        if effect.kind == UIEffectKind.APPEND:
            host._append_response(effect.text)
        elif effect.kind == UIEffectKind.STATUS:
            if effect.outcome is not None:
                host._set_status(_(OUTCOME_STATUS_TEXT[effect.outcome]))
                assign_send_outcome(host, effect.outcome)
            else:
                host._set_status(effect.text)
        elif effect.kind == UIEffectKind.TOOL_RUNNING:
            status_text, run_line = format_tool_running_ui(effect.func_name, effect.func_args or {})
            host._set_status(status_text)
            host._append_response(run_line)
        elif effect.kind == UIEffectKind.TOOL_RESULT:
            func_args = effect.func_args or {}
            result_data = effect.result_data or {}
            chat_text = format_tool_result_chat_text(effect.func_name, func_args, result_data)
            host._append_response(chat_text)
            if effect.func_name == "apply_content" and is_replaced_zero_result(result_data):
                host._append_response(format_replaced_zero_debug_line(effect.func_args_str))
        elif effect.kind == UIEffectKind.EMPTY_MODEL_DEBUG:
            debug = _empty_model_debug_line(effect.round_num, effect.response or {})
            host._append_response("\n" + debug + "\n")
            log.warning("Tool loop: no assistant text from model: %s", debug.strip())
        elif effect.kind == UIEffectKind.DEBUG:
            log.debug(effect.text)

    def _add_message(self, effect: AddMessageEffect) -> None:
        content = effect.content
        if effect.role == MessageRole.ASSISTANT and content is None and effect.response is not None:
            debug = _empty_model_debug_line(effect.round_num, effect.response)
            content = NO_TEXT_FROM_MODEL_BANNER + "\n" + debug

        if effect.role == MessageRole.ASSISTANT:
            persist_assistant_on_turn(
                self.host,
                content=content,
                tool_calls=effect.tool_calls,
                reasoning_replay=effect.reasoning_replay,
            )
        elif effect.role == MessageRole.TOOL:
            session = session_for_turn(self.host)
            if session is not None:
                # next_state builds every TOOL row with the result's call_id (a str).
                assert effect.call_id is not None
                session.add_tool_result(effect.call_id, tool_message_content(content))

    def _cleanup_audio(self) -> None:
        """Clean up recording file and record audio support for the captured model.

        current_turn, not running_turn: Stop has already aborted the turn when
        this effect runs, and the model that streamed audio is still that turn
        until drop_turn.

        Read model and endpoint from the turn captured at spawn.
        ``get_text_model()`` and ``get_current_endpoint()`` at cleanup time
        follow the combobox, so a mid-send model change marks the new model
        as supporting native audio.
        """
        host = self.host
        turn = current_turn(host)
        if turn is not None and turn.text_model:
            set_native_audio_support(turn.text_model, turn.endpoint, supported=True)

        clear_pending_audio_wav(host)

    def _spawn_tool_worker(self, effect: SpawnToolWorkerEffect) -> bool:
        host = self.host
        func_args = effect.func_args
        # The drain attached the queue and the document before this spawn.
        # A later send replaces the host's turn. This worker keeps the one
        # it captured and must not assign that turn's queue.
        turn = running_turn(host)
        if turn is None:
            return True

        if effect.cut_off:
            # Reuse the normal TOOL_DONE failure path so in_flight, the sidebar
            # result line, and the tool message behave like any failed tool.
            _queue_tool_failure(
                effect.call_id,
                effect.func_name,
                effect.func_args_str,
                ToolExecutionError(
                    TOOL_CALL_CUT_OFF_MESSAGE,
                    code=TOOL_CALL_CUT_OFF_CODE,
                ),
                turn,
            )
            return False

        # Close over the execute function and the document this spawn
        # already had. Reading them when the thread runs lets a new send
        # replace both while this tool is still in flight, so the old call
        # runs against the new send. The failure path closes over the same
        # values.
        execute_tool_fn = turn.active_execute_tool_fn
        if execute_tool_fn is None:
            return True
        # Same object execute_fn receives as ``doc``. It was captured on the
        # turn at spawn. A later send must not retarget this call.
        spawn_doc = turn.model
        # Scope from this send. execute_fn must not read the
        # panel field when the tool later runs.
        bound_scope = spawn_scope(host)

        # image_generate alone reads the image model combobox; getText failures must not
        # abort unrelated tool workers or become stream errors.
        if effect.func_name == "image_generate" and host.image_model_selector:
            image_model_override = best_effort(
                lambda: main.call(lambda: host.image_model_selector.getText()),
                "image model selector unusable; image_generate keeps its arguments",
            )
            if image_model_override:
                # Execution uses the sidebar override; func_args_str stays the
                # model arguments so TOOL_DONE and history do not record the UI
                # override.
                func_args = dict(func_args)
                func_args["image_model"] = image_model_override

        def tool_status_callback(msg: str) -> None:
            turn.put((StreamQueueKind.STATUS, msg))

        def run_tool() -> None:
            t0 = time.perf_counter()
            if not effect.is_async:
                log.debug("sync tool start name=%s", effect.func_name)
            try:
                # Stop can land after spawn and before this body. Do not start
                # the tool; the drain's on_stopped path closes the turn.
                if is_cancelled(bound_scope) or not turn.alive:
                    turn.put((StreamQueueKind.STOPPED,))
                    return

                call_kwargs: dict[str, Any] = {
                    "send_cancellation": bound_scope,
                    "captured_turn": turn,
                }
                call_kwargs["status_callback"] = tool_status_callback
                if effect.stream_thinking:

                    def tool_thinking_callback(msg: str) -> None:
                        turn.put((StreamQueueKind.TOOL_THINKING, msg))

                    call_kwargs["append_thinking_callback"] = tool_thinking_callback
                res = execute_tool_fn(effect.func_name, func_args, spawn_doc, host.ctx, **call_kwargs)
                if not effect.is_async:
                    log.debug("sync tool done name=%s elapsed_ms=%.1f", effect.func_name, (time.perf_counter() - t0) * 1000.0)
                turn.put((StreamQueueKind.TOOL_DONE, effect.call_id, effect.func_name, effect.func_args_str, res))
            except Exception as e:
                if not effect.is_async:
                    log.debug("sync tool failed name=%s elapsed_ms=%.1f", effect.func_name, (time.perf_counter() - t0) * 1000.0)
                _queue_tool_failure(effect.call_id, effect.func_name, effect.func_args_str, e, turn)

        # Use the same dedicated worker as async tools. Calling the tool
        # on the drain thread skips pump_ui_idle, so Stop is not delivered
        # until the tool returns and the next round can start. Sync UNO
        # still runs on the main thread: ToolRegistry.execute marshals it,
        # and the drain pumps that queue.
        worker_name = f"tool-{'async' if effect.is_async else 'sync'}-{effect.func_name}"
        run_in_background(run_tool, name=worker_name, dedicated=True)
        return False


def append_wav_as_input_audio(content_list: list[dict[str, Any]], wav_path: str) -> bool:
    """Read a WAV and append an OpenAI ``input_audio`` content part.

    Returns False when the file cannot be read. The caller clears
    ``audio_wav_path`` and still posts the text or image message.
    """
    try:
        with open(wav_path, "rb") as f:
            wav_data = f.read()
        b64_audio = base64.b64encode(wav_data).decode("utf-8")
        content_list.append({"type": "input_audio", "input_audio": {"data": b64_audio, "format": "wav"}})
        return True
    except OSError:
        log.exception("Audio file error")
        log.debug("Audio file preserved at: %s", wav_path)
        return False
    except Exception:
        log.exception("Unexpected audio error")
        return False


def clear_pending_audio_wav(host: Any) -> None:
    """Clear and delete any un-sent audio recording."""
    if host.audio_wav_path:
        try:
            os.remove(host.audio_wav_path)
        except OSError as exc:
            # Log OSError on WAV delete (common on Windows when the child still holds the file) but clear the pending path reference.
            log.debug("clear_pending_audio_wav: failed to remove %s: %s", host.audio_wav_path, exc)
        host.audio_wav_path = None
