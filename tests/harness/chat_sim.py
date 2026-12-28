# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend LibreOffice host for chat-sidebar thread-order runs.

Send, Stop, Clear, the tool loop, stream drain, main-thread queue, and
cancellation stay real. LibreOffice's event loop, the sidebar controls, the
document, and the model client are pretend and run on
:class:`tests.harness.thread_scheduler.Scheduler`.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
import gc
import json
import logging
import os
import sqlite3
import threading
from typing import Any
from unittest.mock import patch

from plugin.audio import stt_service
from plugin.chatbot import compaction
from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, SLASH_LOCAL, STOP_BANNER, ChatSession
from plugin.framework.client.auth import AuthError
from plugin.framework.errors import NetworkError, ToolExecutionError
from plugin.chatbot.compaction import CompactResult, estimate_tokens, tool_schema_tokens
from plugin.chatbot.panel import ClearButtonListener, SendButtonListener, StopButtonListener
from plugin.chatbot.panel_events import PanelEventsController
from plugin.chatbot.selection import StreamCompletionTask, bind_selection_cancel, end_selection_cancel, stream_completion_tasks
from plugin.chatbot.send_state import SendEvent, SendEventKind
from plugin.doc.peer_message import PeerPendingTurn, peer_queue, schedule_peer_turn
from plugin.framework import async_drain_guard, async_stream, blocking_wait, config as config_mod, llm_lanes, queue_executor, send_cancellation, stream_batch, thread_guard, tool as tool_mod, vcl_pumping
from plugin.framework.async_stream import set_drain_scheduler_override
from plugin.framework.client import model_fetcher
from plugin.framework.queue_executor import MainThread, Policy, main
from plugin.framework.send_cancellation import SendCancellation, get_current_send_cancellation
from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.chatbot import panel as panel_mod
from plugin.chatbot import panel_voice
from plugin.chatbot import rich_text_paste
from plugin.chatbot import send_handlers
from plugin.chatbot import slash_commands
from plugin.chatbot import tool_loop
from plugin.chatbot import tool_loop_actions
from tests.harness.order_runs import OrderRun
from tests.harness.thread_scheduler import Scheduler, patched, random_chooser

_LINE_FILES = (
    os.path.realpath(async_stream.__file__),
    os.path.realpath(stream_batch.__file__),
    os.path.realpath(async_drain_guard.__file__),
    os.path.realpath(queue_executor.__file__),
    os.path.realpath(send_cancellation.__file__),
    os.path.realpath(llm_lanes.__file__),
    os.path.realpath(tool_loop.__file__),
)
_PAUSE_SEC = (0.0, 0.010, 0.060, 0.150, 0.300)
_EDIT_SEC = (0.0, 0.050, 0.150, 0.400)
_STT_SEC = (0.0, 0.050, 0.150, 0.300, 0.600)
_COMPACT_SEC = (0.0, 0.100, 0.400, 1.000, 2.000)
_SUMMARY_SEC = (0.0, 0.200, 0.600, 1.200, 2.000, 3.000)
_STOP_DELAY_SEC = (0.0, 0.050, 0.200, 0.500, 1.000, 1.700)
_PERSON_WAIT_SEC = (0.0, 0.020, 0.080, 0.200)
_WINDOW_CHOICES = (2600, 3500, 4096)
_SERVER_LIMIT_PCTS = (100, 80, 60)
_FILLER = "pad"
_SEND_LIMIT_SEC = 60.0
_IDLE_POLL_SEC = 0.020
_PATCH_MODULES = (panel_mod, send_handlers, tool_loop, tool_loop_actions, panel_voice, async_stream, stream_batch, async_drain_guard, blocking_wait, vcl_pumping, queue_executor, send_cancellation, llm_lanes, tool_mod)
_TOOL_NAMES = ("doc_edit", "fetch_insert", "web_research")
_HIST_WRITE_ERRORS = (
    "attempt to write a readonly database",
    "database is locked",
    "database or disk is full",
)
_HIST_FAIL_FROM = (1, 2, 3, 4, 6)
_FAILING_TOOL_NAMES = frozenset({"doc_edit", "fetch_insert"})
# Hold every batcher for the run. Refcount can call BatchingStreamQueue.__del__
# even with GC off, and that stop() takes a scheduler lock mid-callback.
_HELD_BATCHERS: list[Any] = []
_ORIG_BATCH_INIT = stream_batch.BatchingStreamQueue.__init__


class CompactionOrderCheck(Exception):
    """Live compaction-order failure.

    Stored in ``world.live_error`` and raised by ``run_chat_order`` after the run.
    """


class _ControlModel:
    """UNO control model stand-in with Label, Enabled, and Text."""

    def __init__(self, *, label: str = "", text: str = "", enabled: bool = True) -> None:
        self.Label = label
        self.Enabled = enabled
        self.Text = text


class FakeControl:
    """Sidebar control with text, label, and enabled."""

    def __init__(self, *, label: str = "", text: str = "", enabled: bool = True) -> None:
        self._model = _ControlModel(label=label, text=text, enabled=enabled)
        self._text = text

    def getModel(self) -> _ControlModel:
        return self._model

    def getText(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        self._text = text
        self._model.Text = text

    def setFocus(self) -> None:
        return None

    def getPosSize(self) -> Any:
        return type("Rect", (), {"X": 0, "Y": 0, "Width": 0, "Height": 0})()

    def getPeer(self) -> None:
        return None


class FakeRichTextWidget:
    """Transcript control double that pumps VCL on paint when no drain is open."""

    def __init__(self, ctx: FakeContext, control: FakeControl) -> None:
        self.ctx = ctx
        self.control = control
        self._greeting = ""

    def _pump(self) -> None:
        process_events_to_idle(self.ctx)

    def paint_session(self, session: ChatSession, greeting: str | None = None) -> None:
        if greeting is not None:
            self._greeting = greeting
        self.control.setText(rich_text_paste.plain_transcript_text(session, self._greeting))
        self._pump()

    def stream_session(self, session: ChatSession) -> None:
        self.control.setText(rich_text_paste.plain_transcript_text(session, self._greeting))
        self._pump()

    def append_chunk(self, text: str) -> None:
        self.control.setText(self.control.getText() + text)
        self._pump()

    def rerender_last_assistant_if_html(self, session: ChatSession) -> bool:
        self.control.setText(rich_text_paste.plain_transcript_text(session, self._greeting))
        self._pump()
        return True


class FakeDocument:
    """Document that records each edit with virtual time and the send that made it."""

    def __init__(self, chat: Chat) -> None:
        self.chat = chat
        self.edits: list[dict[str, Any]] = []
        self._doc_listeners: list[Any] = []

    def addDocumentEventListener(self, listener: Any) -> None:
        self._doc_listeners.append(listener)

    def removeDocumentEventListener(self, listener: Any) -> None:
        if listener in self._doc_listeners:
            self._doc_listeners.remove(listener)

    def notify_disposing(self) -> None:
        for listener in list(self._doc_listeners):
            listener.disposing(None)
        self._doc_listeners.clear()

    def note_edit(self, text: str, *, started_at: float | None = None, started_seq: int | None = None) -> None:
        world = self.chat.world
        assert MainThread.on_python_main_thread(), "document edit ran off the main thread"
        scope = get_current_send_cancellation()
        send = world.send_for_scope(scope)
        started = world.sched.now if started_at is None else started_at
        seq = world.next_seq() if started_seq is None else started_seq
        self.edits.append({"t": world.sched.now, "started_at": started, "started_seq": seq, "text": text, "chat": self.chat.letter, "send_id": None if send is None else send.send_id})
        world.record(f"t={world.sched.now:.3f} edit {self.chat.letter} {text} send={None if send is None else send.send_id}")


class _FakeCallback:
    """Minimal stand-in for UNO ``XCallback``."""

    def __init__(self, fn: Callable[[], None]) -> None:
        self._fn = fn

    def notify(self, aData: Any = None) -> None:
        del aData
        self._fn()


class FakeVclLoop:
    """One LibreOffice event-loop thread with AsyncCallback events and clicks."""

    def __init__(self, world: ChatWorld) -> None:
        self.world = world
        tf = world.sched.threading_facade(passthrough=True)
        self._cond = tf.Condition(tf.Lock())
        self.callbacks: deque[tuple[Any, Any]] = deque()
        self.clicks: deque[Callable[[], None]] = deque()
        self._closed = False
        self.errors: list[BaseException] = []

    def addCallback(self, callback: Any, data: Any) -> None:
        with self._cond:
            self.callbacks.append((callback, data))
            self._cond.notify()

    def post_click(self, fn: Callable[[], None]) -> None:
        with self._cond:
            self.clicks.append(fn)
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _pop_event(self, *, wait: bool) -> tuple[Callable[[], None] | None, Any, Any] | None:
        with self._cond:
            if wait:
                while not self.callbacks and not self.clicks and not self._closed:
                    self._cond.wait()
            if not self.callbacks and not self.clicks:
                return None
            take_click = False
            if self.callbacks and self.clicks:
                take_click = self.world.sched.choose(2, "vcl_kind") == 1
            elif self.clicks:
                take_click = True
            if take_click:
                return (self.clicks.popleft(), None, None)
            callback, data = self.callbacks.popleft()
            return (None, callback, data)

    def _run_event(self, click: Callable[[], None] | None, callback: Any, data: Any, *, nested: bool) -> None:
        try:
            if not nested and self.world.fresh_context:
                contextvars.Context().run(click if click is not None else (lambda: callback.notify(data)))
            elif click is not None:
                click()
            else:
                callback.notify(data)
        except BaseException as exc:
            self.errors.append(exc)
            self.world.record(f"t={self.world.sched.now:.3f} vcl exception {type(exc).__name__}: {exc}")
            raise

    def pump(self) -> None:
        MainThread.designated = threading.current_thread()
        while True:
            item = self._pop_event(wait=True)
            if item is None:
                return
            click, callback, data = item
            self._run_event(click, callback, data, nested=False)

    def pump_to_idle(self) -> None:
        """Drain queued events synchronously on the caller's stack, like VCLXToolkit::processEventsToIdle."""
        while True:
            item = self._pop_event(wait=False)
            if item is None:
                return
            click, callback, data = item
            self._run_event(click, callback, data, nested=True)


class _FakeServiceManager:
    """Fake UNO ServiceManager returning the pretend AsyncCallback service."""

    def __init__(self, vcl: FakeVclLoop) -> None:
        self._vcl = vcl

    def createInstanceWithContext(self, name: str, ctx: Any) -> Any:
        del ctx
        if name == "com.sun.star.awt.AsyncCallback":
            return self._vcl
        if name == "com.sun.star.awt.Toolkit":
            return _FakeToolkit(self._vcl)
        raise RuntimeError(f"unexpected service {name!r}")


class _FakeToolkit:
    def __init__(self, vcl: FakeVclLoop) -> None:
        self._vcl = vcl

    def processEventsToIdle(self) -> None:
        self._vcl.pump_to_idle()


class FakeContext:
    """Component context whose ServiceManager is the pretend VCL host."""

    def __init__(self, vcl: FakeVclLoop) -> None:
        self.ServiceManager = _FakeServiceManager(vcl)

    def getServiceManager(self) -> _FakeServiceManager:
        return self.ServiceManager


class FakeFrame:
    """Frame whose controller returns one pretend document."""

    def __init__(self, doc: FakeDocument) -> None:
        self._doc = doc

    def getController(self) -> Any:
        doc = self._doc

        class _Controller:
            def getModel(self_inner) -> FakeDocument:
                del self_inner
                return doc

        return _Controller()


class SendRecord:
    """One Send click and the pieces, requests, and stop time that belong to it."""

    def __init__(self, send_id: int, chat: Chat, question: str, started_at: float, *, is_voice: bool = False, is_slash_local: bool = False, is_peer: bool = False) -> None:
        self.send_id = send_id
        self.chat = chat
        self.question = question
        self.started_at = started_at
        self.ended_at: float | None = None
        self.stopped_at: float | None = None
        self.stopped_seq: int | None = None
        self.scope: SendCancellation | None = None
        self.text_pieces: list[str] = []
        self.thinking_pieces: list[str] = []
        self.requests: list[list[dict[str, Any]]] = []
        self.cleared = False
        self.expected_answer: str | None = None
        self.tool_failed = False
        self.is_voice = is_voice
        self.voice_failed = False
        self.voice_transcribed = False
        self.is_slash_local = is_slash_local
        self.compacted = False
        self.is_peer = is_peer
        self.other_chat_busy = False


class SelectionTaskRecord:
    """One piece of text streamed through Edit Selection."""

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt
        self.sent: list[tuple[str, int]] = []
        self.applied = ""
        self.error_text: str | None = None


class SelectionRunRecord:
    """One Edit Selection run over one to three tasks."""

    def __init__(self, run_id: int, chat: Chat, tasks: list[SelectionTaskRecord]) -> None:
        self.run_id = run_id
        self.chat = chat
        self.tasks = tasks
        self.finish_count = 0
        self.stopped_seq: int | None = None
        self.other_chat_busy = False


class Chat:
    """One sidebar on one document."""

    def __init__(self, world: ChatWorld, letter: str, *, mode: str = "chat") -> None:
        self.world = world
        self.letter = letter
        self.mode = mode
        self.doc = FakeDocument(self)
        self.frame = FakeFrame(self.doc)
        self.query = FakeControl()
        self.response = FakeControl()
        self.send_btn = FakeControl(label="Send")
        self.stop_btn = FakeControl(label="Stop", enabled=False)
        self.clear_btn = FakeControl(label="Clear")
        self.status = FakeControl()
        self.model_selector = FakeControl()
        self.session = ChatSession(system_prompt="sim")
        self.listener: SendButtonListener | None = None
        self.stop_listener: StopButtonListener | None = None
        self.clear_listener: ClearButtonListener | None = None
        self.request_n = 0
        self.sends: list[SendRecord] = []
        self.current_send: SendRecord | None = None
        self.closed = False
        self.closed_seq: int | None = None
        self.active_selection: SelectionRunRecord | None = None
        self.compact_ok = False
        self.cleared_words: set[str] = set()

    def idle(self) -> bool:
        listener = self.listener
        if listener is None:
            return True
        if self.closed:
            if listener._turn is not None:
                return False
            if listener._approval_event is not None:
                return False
            if listener.sidebar_state.tool_loop is not None:
                return False
            if self.current_send is not None and self.current_send.ended_at is None:
                return False
            return True
        if listener.is_busy():
            return False
        if listener._approval_event is not None:
            return False
        if listener.sidebar_state.tool_loop is not None:
            return False
        if self.active_selection is not None and self.active_selection.finish_count == 0:
            return False
        return True


class FakeLlmClient:
    """Model client that streams a scheduler-chosen plan and stops with its send."""

    def __init__(self, world: ChatWorld, chat: Chat) -> None:
        self.world = world
        self.chat = chat
        self.config: dict[str, Any] = {"endpoint": "http://sim.invalid", "model": "sim-model", "api_key": "k"}
        self._owned = SendCancellation()

    def endpoint(self) -> str:
        return "http://sim.invalid"

    def stopped(self) -> bool:
        return self._owned.is_cancelled()

    def stop(self) -> None:
        self._owned.cancel()

    def clear_stop(self) -> None:
        self._owned = SendCancellation()

    def stream_chat_response(self, messages: list[Any], max_tokens: int, append_callback: Any, append_thinking: Any = None, **kwargs: Any) -> str:
        del max_tokens
        result = self.request_with_tools(messages, append_callback=append_callback, append_thinking_callback=append_thinking, cancel=kwargs.get("cancel"), stream=True, tools=None)
        return str(result.get("content") or "")

    def stream_completion(
        self,
        prompt: str,
        system_prompt: str,
        max_tokens: int,
        *,
        append_callback: Any = None,
        append_thinking_callback: Any = None,
        status_callback: Any = None,
        cancel: SendCancellation | None = None,
    ) -> str:
        del system_prompt, max_tokens, status_callback
        if (cancel is not None and cancel.is_cancelled()) or self.stopped():
            return "stop"
        task_rec = self.world.selection_tasks[prompt]
        n_pieces = 1 + self.world.sched.choose(5, "sel_n_pieces")
        for idx in range(n_pieces):
            pause = _PAUSE_SEC[self.world.sched.choose(len(_PAUSE_SEC), "sel_piece_pause")]
            if pause > 0.0:
                self.world.sched.sleep(pause)
            if (cancel is not None and cancel.is_cancelled()) or self.stopped():
                return "stop"
            if self.world.sched.choose(4, "sel_piece_kind") == 0:
                if append_thinking_callback is not None:
                    append_thinking_callback(f"think-{idx} ")
                continue
            piece = f"{prompt}.{idx} "
            if append_callback is not None:
                append_callback(piece)
            task_rec.sent.append((piece, self.world.next_seq()))
        return "stop"

    def stream_request_with_tools(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["stream"] = True
        return self.request_with_tools(*args, **kwargs)

    def request_with_tools(self, messages: list[Any], max_tokens: int = 512, tools: Any = None, append_callback: Any = None, append_thinking_callback: Any = None, cancel: SendCancellation | None = None, status_callback: Any = None, **kwargs: Any) -> dict[str, Any]:
        del status_callback
        if self.world.spec.real_compaction:
            return self._compaction_request(messages, max_tokens, tools, append_callback, append_thinking_callback, cancel, kwargs)
        del max_tokens, tools, kwargs
        stopped = {"role": "assistant", "content": "", "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}}
        if (cancel is not None and cancel.is_cancelled()) or self.stopped():
            return stopped
        send = self.chat.current_send
        if send is not None:
            send.scope = cancel if cancel is not None else send.scope
            send.requests.append([dict(m) if isinstance(m, dict) else m for m in messages])
            self.world.record(f"t={self.world.sched.now:.3f} request {self.chat.letter} send={send.send_id} n={len(messages)}")
        self.chat.request_n += 1
        req = self.chat.request_n
        if self.world.spec.failing_model and self.world.sched.choose(8, "fail_model") == 0:
            return self._failing_model_reply(req, append_callback)
        n_pieces = self.world.sched.choose(6, "n_pieces")
        error_halfway = n_pieces > 0 and self.world.sched.choose(8, "error_halfway") == 0
        content_parts: list[str] = []
        for idx in range(n_pieces):
            pause = _PAUSE_SEC[self.world.sched.choose(len(_PAUSE_SEC), "piece_pause")]
            if pause > 0.0:
                self.world.sched.sleep(pause)
            if (cancel is not None and cancel.is_cancelled()) or self.stopped():
                return stopped
            thinking = self.world.sched.choose(4, "piece_kind") == 0
            piece = f"{self.chat.letter}{req}.{idx}{'~' if thinking else ''} "
            if send is not None:
                if thinking:
                    send.thinking_pieces.append(piece)
                else:
                    send.text_pieces.append(piece)
            if thinking:
                if append_thinking_callback is not None:
                    append_thinking_callback(piece)
            else:
                content_parts.append(piece)
                if append_callback is not None:
                    append_callback(piece)
            if error_halfway and idx == n_pieces // 2:
                raise RuntimeError("model error halfway")
        if (cancel is not None and cancel.is_cancelled()) or self.stopped():
            return stopped
        want_tools = self.world.sched.choose(3, "want_tools") != 0
        if self.world.spec.force_web_tool:
            want_tools = True
        tool_calls = None
        if want_tools:
            n_tools = 1 + self.world.sched.choose(3, "n_tools")
            tool_calls = []
            for t_idx in range(n_tools):
                if self.world.spec.force_web_tool:
                    name = "web_research"
                else:
                    name = _TOOL_NAMES[self.world.sched.choose(len(_TOOL_NAMES), "tool_name")]
                args = {"text": f"{self.chat.letter}{req}t{t_idx}"} if name != "web_research" else {"query": f"{self.chat.letter}{req}q{t_idx}"}
                tool_calls.append({"id": f"call_{self.chat.letter}_{req}_{t_idx}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}})
            if self.world.spec.odd_calls:
                tool_calls = _odd_tool_calls(self.world, tool_calls)
        return {"role": "assistant", "content": "".join(content_parts), "tool_calls": tool_calls, "finish_reason": "tool_calls" if tool_calls else "stop", "images": [], "usage": {}}

    def _failing_model_reply(self, req: int, append_callback: Any) -> dict[str, Any]:
        """One scheduler-chosen model fault: HTTP error, timeout, auth, empty, or length."""
        kind = self.world.sched.choose(6, "fail_model_kind")
        if kind == 0:
            raise NetworkError("HTTP Error 400: bad request")
        if kind == 1:
            raise NetworkError("HTTP Error 500: server error")
        if kind == 2:
            raise TimeoutError("model timed out")
        if kind == 3:
            raise AuthError("invalid api key", provider="sim")
        if kind == 4:
            return {"role": "assistant", "content": "", "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}}
        piece = f"{self.chat.letter}{req}.0 "
        send = self.chat.current_send
        if send is not None:
            send.text_pieces.append(piece)
        if append_callback is not None:
            append_callback(piece)
        return {"role": "assistant", "content": piece, "tool_calls": None, "finish_reason": "length", "images": [], "usage": {}}

    # Separate from request_with_tools: no thinking pieces, no mid-reply error, long tracked text, and a server token limit.
    def _compaction_request(
        self,
        messages: list[Any],
        max_tokens: int,
        tools: Any,
        append_callback: Any,
        append_thinking_callback: Any,
        cancel: SendCancellation | None,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        del append_thinking_callback
        world = self.world
        stopped = {"role": "assistant", "content": "", "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}}
        try:
            world.begin_request()
        except CompactionOrderCheck as exc:
            world.note_live_error(exc)
            return stopped
        try:
            if world.live_error is not None:
                return stopped
            if (cancel is not None and cancel.is_cancelled()) or self.stopped():
                return stopped
            snapshot = [dict(m) if isinstance(m, dict) else m for m in messages]
            is_summary = not kwargs.get("stream")
            send = self.chat.current_send
            if send is not None:
                send.scope = cancel if cancel is not None else send.scope
            blob = _request_blob(snapshot)
            try:
                world.check_request_live(self.chat, snapshot, blob, summary=is_summary, max_tokens=max_tokens, tools=tools)
            except CompactionOrderCheck as exc:
                world.note_live_error(exc)
                return stopped
            prompt_tokens = estimate_tokens([m for m in snapshot if isinstance(m, dict)])
            if is_summary:
                world.record(f"t={world.sched.now:.3f} summary {self.chat.letter} tokens={prompt_tokens} max_out={max_tokens}")
                world.summarizing.add(self.chat.letter)
                try:
                    delay = _SUMMARY_SEC[world.sched.choose(len(_SUMMARY_SEC), "summary_delay")]
                    if not _wait_cancel(world, cancel, delay):
                        return stopped
                    if self.stopped():
                        return stopped
                    if prompt_tokens > world.server_limit:
                        raise RuntimeError(f"HTTP Error 400: This model's maximum context length is {world.server_limit} tokens")
                    roll = world.sched.choose(20, "summary_fate")
                    if roll == 0:
                        raise RuntimeError("summarizer failed")
                    if roll == 1:
                        return {"role": "assistant", "content": "", "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}}
                    found = _tracked_words(blob)
                    return {"role": "assistant", "content": " ".join(found), "tool_calls": None, "finish_reason": "stop", "images": [], "usage": {}}
                finally:
                    world.summarizing.discard(self.chat.letter)
            if send is not None:
                send.requests.append(snapshot)
            world.record(f"t={world.sched.now:.3f} request {self.chat.letter} send={None if send is None else send.send_id} n={len(snapshot)} tokens={prompt_tokens}")
            chat_tokens = prompt_tokens + tool_schema_tokens(tools)
            if chat_tokens > world.server_limit:
                raise RuntimeError(f"HTTP Error 400: This model's maximum context length is {world.server_limit} tokens")
            self.chat.request_n += 1
            req = self.chat.request_n
            n_pieces = world.sched.choose(4, "n_pieces")  # 0..3 pieces
            content_parts: list[str] = []
            for idx in range(n_pieces):
                pause = _PAUSE_SEC[world.sched.choose(len(_PAUSE_SEC), "piece_pause")]
                if pause > 0.0:
                    world.sched.sleep(pause)
                if (cancel is not None and cancel.is_cancelled()) or self.stopped():
                    return stopped
                n_words = 1 + world.sched.choose(400, "piece_words")
                piece = _answer_piece(self.chat.letter, req, idx, n_words)
                if send is not None:
                    send.text_pieces.append(piece)
                content_parts.append(piece)
                if append_callback is not None:
                    append_callback(piece)
            if (cancel is not None and cancel.is_cancelled()) or self.stopped():
                return stopped
            want_tools = world.sched.choose(3, "want_tools") == 0
            tool_calls = None
            if want_tools:
                n_tools = 1 + world.sched.choose(3, "n_tools")
                tool_calls = []
                for t_idx in range(n_tools):
                    name = _TOOL_NAMES[world.sched.choose(len(_TOOL_NAMES), "tool_name")]
                    n_chars = world.sched.choose(901, "tool_arg_chars")
                    payload = _tool_arg_payload(self.chat.letter, req, t_idx, n_chars)
                    args = {"text": payload} if name != "web_research" else {"query": payload}
                    raw = json.dumps(args)
                    tool_calls.append({"id": f"call_{self.chat.letter}_{req}_{t_idx}", "type": "function", "function": {"name": name, "arguments": raw}})
            return {"role": "assistant", "content": "".join(content_parts), "tool_calls": tool_calls, "finish_reason": "tool_calls" if tool_calls else "stop", "images": [], "usage": {}}
        finally:
            world.end_request()


class _DocEditTool(ToolBase):
    name = "doc_edit"
    description = "Edit the pretend document on the main thread."
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    is_mutation = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        started_at = ctx.doc.chat.world.sched.now
        started_seq = ctx.doc.chat.world.next_seq()
        delay = _EDIT_SEC[ctx.doc.chat.world.sched.choose(len(_EDIT_SEC), "edit_delay")]
        if delay > 0.0:
            ctx.doc.chat.world.sched.sleep(delay)
        ctx.doc.note_edit(str(kwargs.get("text") or "doc_edit"), started_at=started_at, started_seq=started_seq)
        return {"status": "ok", "message": "edited"}


class _FetchInsertTool(ToolBase):
    name = "fetch_insert"
    description = "Worker that asks the main thread for two edits."
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    is_mutation = True

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        text = str(kwargs.get("text") or "fetch")
        # Stamp when the edit runs on the main thread, so a queued insert that
        # starts after Stop fails check 4 the same way doc_edit does.
        main.call(lambda: ctx.doc.note_edit(text + ".1"))
        main.call(lambda: ctx.doc.note_edit(text + ".2"))
        return {"status": "ok", "message": "inserted"}


class _WebResearchTool(ToolBase):
    name = "web_research"
    description = "Worker that asks for approval, then returns a pretend search."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}, "history_text": {"type": "string"}}, "required": ["query"]}
    is_mutation = False
    tier = "unlisted"

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        query = str(kwargs.get("query") or "")
        world = ctx.doc.chat.world
        if ctx.doc.chat.mode == "web_research":
            send = world.send_for_scope(ctx.send_cancellation) or ctx.doc.chat.current_send
            pause = _PAUSE_SEC[world.sched.choose(len(_PAUSE_SEC), "web_pause")]
            if pause > 0.0:
                world.sched.sleep(pause)
            if ctx.approval_callback is not None:
                proceed, override = ctx.approval_callback(query, "web_search", {"query": query})
                if not proceed:
                    return {"status": "error", "message": "stopped", "code": "USER_STOPPED"}
                if override:
                    query = str(override)
            if ctx.status_callback is not None:
                ctx.status_callback("Searching...")
            if ctx.append_thinking_callback is not None:
                ctx.append_thinking_callback("searching ")
            pause2 = _PAUSE_SEC[world.sched.choose(len(_PAUSE_SEC), "web_pause2")]
            if pause2 > 0.0:
                world.sched.sleep(pause2)
            if world.sched.choose(5, "web_error") == 0:
                if send is not None:
                    send.tool_failed = True
                raise RuntimeError("web search failed")
            answer = f"web-{0 if send is None else send.send_id} {query}"
            if send is not None:
                send.expected_answer = answer
            return {"status": "ok", "message": f"found {query}", "result": answer}
        if ctx.approval_callback is not None:
            proceed, override = ctx.approval_callback(query, "web_search", {"query": query})
            if not proceed:
                return {"status": "error", "message": "stopped", "code": "USER_STOPPED"}
            if override:
                query = str(override)
        return {"status": "ok", "message": f"found {query}"}


class _ImageGenerateTool(ToolBase):
    name = "image_generate"
    description = "Worker that inserts a pretend image on the main thread."
    parameters = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "aspect_ratio": {"type": "string"},
            "base_size": {"type": "integer"},
            "image_model": {"type": "string"},
            "source_image": {"type": "string"},
        },
        "required": ["prompt"],
    }
    is_mutation = True
    tier = "unlisted"

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        world = ctx.doc.chat.world
        prompt = str(kwargs.get("prompt") or "")
        send = world.send_for_scope(ctx.send_cancellation) or ctx.doc.chat.current_send
        pause = _EDIT_SEC[world.sched.choose(len(_EDIT_SEC), "image_delay")]
        if pause > 0.0:
            world.sched.sleep(pause)
        if ctx.status_callback is not None:
            ctx.status_callback("Generating image...")
        if world.sched.choose(5, "image_error") == 0:
            if send is not None:
                send.tool_failed = True
            raise RuntimeError("image generation failed")
        main.call(lambda: ctx.doc.note_edit(f"img:{prompt}"))
        note = f"img-{0 if send is None else send.send_id} {prompt}"
        if send is not None:
            send.expected_answer = f"[image_generate: {note}]"
        return {"status": "ok", "message": note}


def _sim_registry() -> ToolRegistry:
    registry = ToolRegistry(services=_FakeServices())
    registry.register(_DocEditTool())
    registry.register(_FetchInsertTool())
    registry.register(_WebResearchTool())
    registry.register(_ImageGenerateTool())
    return registry


class _FailingHistory:
    """In-memory history backend that raises ``sqlite3.OperationalError`` on chosen writes."""

    def __init__(self, world: ChatWorld) -> None:
        self.world = world
        self.rows: list[dict[str, Any]] = []
        self.writes = 0

    def _before_write(self) -> None:
        self.writes += 1
        if self.writes < self.world.history_fail_from:
            return
        if self.world.history_fail_once and self.writes > self.world.history_fail_from:
            return
        raise sqlite3.OperationalError(self.world.history_fail_msg)

    def add_message(self, role: str, content: Any) -> None:
        self._before_write()
        self.rows.append({"role": role, "content": content})

    def update_last_user_content(self, content: Any) -> None:
        self._before_write()
        for idx in range(len(self.rows) - 1, -1, -1):
            if self.rows[idx].get("role") == "user":
                self.rows[idx] = {"role": "user", "content": content}
                return
        self.rows.append({"role": "user", "content": content})

    def get_messages(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.rows]

    def replace_messages(self, messages: list[dict[str, Any]]) -> None:
        self._before_write()
        self.rows = [dict(msg) for msg in messages]


def _odd_tool_calls(world: ChatWorld, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite 3 in 10 calls into a malformed shape the loop has to survive."""
    out: list[dict[str, Any]] = []
    prev_id: str | None = None
    for call in tool_calls:
        mutated = dict(call)
        func = dict(mutated.get("function") or {})
        mutated["function"] = func
        if world.sched.choose(10, "odd_call") < 3:
            kind = world.sched.choose(10, "odd_call_kind")
            if kind == 0:
                func["name"] = "no_such_tool"
            elif kind == 1:
                func["name"] = ""
            elif kind == 2:
                mutated.pop("id", None)
            elif kind == 3:
                mutated["id"] = prev_id if prev_id is not None else ""
            elif kind == 4:
                func["arguments"] = '{"text": "cut'
            elif kind == 5:
                func["arguments"] = ""
            elif kind == 6:
                func["arguments"] = ["text"] if world.sched.choose(2, "odd_args_shape") == 0 else 12
            elif kind == 7:
                raw = func.get("arguments")
                parsed = json.loads(raw) if isinstance(raw, str) and raw else {}
                if not isinstance(parsed, dict):
                    parsed = {}
                parsed["extra"] = "x"
                func["arguments"] = json.dumps(parsed)
            else:
                mutated.pop("type", None)
        out.append(mutated)
        call_id = mutated.get("id")
        prev_id = call_id if isinstance(call_id, str) else prev_id
    return out


def _install_failing_tools(world: ChatWorld) -> None:
    """Make a third of ``doc_edit`` and ``fetch_insert`` calls raise or return a bad result."""
    for name in _FAILING_TOOL_NAMES:
        tool = world.registry.get(name)
        assert tool is not None
        orig = tool.execute

        def execute(ctx: ToolContext, *, _orig: Any = orig, **kwargs: Any) -> Any:
            if world.sched.choose(3, "fail_tool") != 0:
                return _orig(ctx, **kwargs)
            kind = world.sched.choose(9, "fail_tool_kind")
            if kind == 0:
                raise RuntimeError("tool failed before edit")
            if kind == 1:
                _orig(ctx, **kwargs)
                raise RuntimeError("tool failed after edit")
            if kind == 2:
                raise ToolExecutionError("tool refused the edit", details={"reason": "sim"})
            if kind == 3:
                raise MemoryError("tool ran out of memory")
            _orig(ctx, **kwargs)
            if kind == 4:
                return None
            if kind == 5:
                return "edited"
            if kind == 6:
                return {"message": "edited"}
            if kind == 7:
                return {"status": "ok", "blob": b"edited"}
            return {"status": "error", "message": "tool said no"}

        tool.execute = execute  # type: ignore[method-assign]


class _FakeServices:
    def __init__(self) -> None:
        self.events = _FakeBus()


class _FakeBus:
    def subscribe(self, event: str, handler: Any, weak: bool = True) -> None:
        del event, handler, weak

    def unsubscribe(self, event: str, handler: Any) -> None:
        del event, handler


def _question_text(letter: str, q_idx: int, n_words: int) -> str:
    head = f"Q{letter}{q_idx}"
    if n_words <= 1:
        return head
    return head + " " + " ".join([_FILLER] * (n_words - 1))


def _answer_piece(letter: str, req: int, idx: int, n_words: int) -> str:
    head = f"{letter}{req}.{idx}"
    if n_words <= 1:
        return head + " "
    return head + " " + " ".join([_FILLER] * (n_words - 1)) + " "


def _tool_arg_payload(letter: str, req: int, t_idx: int, n_chars: int) -> str:
    """Tool arguments of at most *n_chars*, leaving room for JSON wrapping under 900."""
    budget = max(1, min(n_chars, 860))
    raw = f"{letter}{req}t{t_idx} " + (_FILLER + " ") * 300
    return raw[:budget]


def _is_tracked_word(word: str) -> bool:
    """Question heads ``QA7`` and answer-piece heads ``A5.0``."""
    if len(word) >= 3 and word[0] == "Q" and word[1] in "AB" and word[2:].isdigit():
        return True
    if len(word) >= 4 and word[0] in "AB" and "." in word:
        left, _, right = word.partition(".")
        return len(left) >= 2 and left[1:].isdigit() and right.isdigit()
    return False


def _tracked_words(text: str) -> list[str]:
    """Unique question and answer heads.

    Compaction may truncate filler inside a summary or a long turn
    (``_cap_running_summary``, ``_next_summary_chunk``). The heads sit at
    the start of each question and piece, so a correct compact still keeps them.
    """
    found: list[str] = []
    seen: set[str] = set()
    for raw in text.replace("\n", " ").split():
        word = raw.strip(".,;:()[]{}\"'")
        if not word or word in seen or not _is_tracked_word(word):
            continue
        seen.add(word)
        found.append(word)
    return found


def _msg_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return str(msg)
    parts: list[str] = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            parts.append(str(fn.get("arguments") or ""))
    return "\n".join(parts)


def _request_blob(messages: list[Any]) -> str:
    return "\n".join(_msg_text(m) for m in messages)


def _stored_qa_words(chat: Chat) -> list[str]:
    words: list[str] = []
    for msg in chat.session.messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") not in ("user", "assistant"):
            continue
        if msg.get(OPEN_TRANSCRIPT) or msg.get(SLASH_LOCAL):
            continue
        words.extend(_tracked_words(_msg_text(msg)))
    return words


def _wait_cancel(world: ChatWorld, cancel: SendCancellation | None, delay: float) -> bool:
    """Sleep *delay*, waking early on cancel. False when the send stopped."""
    if delay > 0.0:
        if cancel is not None:
            waiter = world.sched.threading_facade(passthrough=True).Event()
            cancel.register_on_cancel(waiter.set)
            try:
                waiter.wait(delay)
            finally:
                cancel.unregister_on_cancel(waiter.set)
        else:
            world.sched.sleep(delay)
    return not (cancel is not None and cancel.is_cancelled())


def _openai_schemas(**kwargs: Any) -> list[dict[str, Any]]:
    del kwargs
    schemas = []
    for name in _TOOL_NAMES:
        schemas.append({"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}, "required": []}}})
    return schemas


class ChatWorld:
    """One seeded chat-sidebar run: VCL loop, chats, model, and recorded trace."""

    def __init__(self, run: OrderRun, sched: Scheduler, *, spec: _ScenarioSpec, fresh_context: bool) -> None:
        self.run = run
        self.spec = spec
        self.fresh_context = fresh_context
        self.sched = sched
        self.chats: dict[str, Chat] = {}
        self.sends: list[SendRecord] = []
        self.next_send_id = 1
        self.next_sel_id = 1
        self.seq = 0
        self.mcp_results: list[Any] = []
        self.clicks: list[str] = []
        self.selection_runs: list[SelectionRunRecord] = []
        self.selection_tasks: dict[str, SelectionTaskRecord] = {}
        self.peer_messages: list[str] = []
        self.voice_takes: dict[str, tuple[SendRecord, str]] = {}
        self.registry = _sim_registry()
        self.history_fail_from = 0
        self.history_fail_once = False
        self.history_fail_msg = ""
        if spec.failing_history:
            self.history_fail_from = _HIST_FAIL_FROM[sched.choose(len(_HIST_FAIL_FROM), "hist_from")]
            self.history_fail_once = sched.choose(10, "hist_once") < 4
            self.history_fail_msg = _HIST_WRITE_ERRORS[sched.choose(len(_HIST_WRITE_ERRORS), "hist_err")]
        if spec.failing_tools:
            _install_failing_tools(self)
        self.window = 32_768
        self.server_limit = 32_768
        self.slash_quarters = False
        self.summarizing: set[str] = set()
        self._inflight = 0
        self.live_error: CompactionOrderCheck | None = None
        self.idle_poll = _IDLE_POLL_SEC
        if spec.real_compaction:
            self.window = _WINDOW_CHOICES[sched.choose(len(_WINDOW_CHOICES), "window")]
            pct = _SERVER_LIMIT_PCTS[sched.choose(len(_SERVER_LIMIT_PCTS), "server_pct")]
            self.server_limit = max(1, self.window * pct // 100)
            self.slash_quarters = sched.choose(2, "slash_half") == 0
            # Coarser idle polls keep seven-question two-document runs inside the file's time budget.
            self.idle_poll = 0.080
        # The loop needs this world, so it is built here rather than passed in.
        # It uses the scheduler facade, not the later module patches.
        self.vcl = FakeVclLoop(self)

    def begin_request(self) -> None:
        if self._inflight:
            raise CompactionOrderCheck(f"two requests at once\n{self.diagnostics()}")
        self._inflight += 1

    def note_live_error(self, exc: CompactionOrderCheck) -> None:
        if self.live_error is None:
            self.live_error = exc

    def end_request(self) -> None:
        self._inflight -= 1

    def check_request_live(self, chat: Chat, messages: list[Any], blob: str, *, summary: bool, max_tokens: int, tools: Any) -> None:
        """Compaction-order checks that must run while the request is in flight."""
        if not self.spec.real_compaction:
            return

        def fail(msg: str) -> None:
            raise CompactionOrderCheck(f"{msg}\n{self.diagnostics()}")

        present = set(_tracked_words(blob))
        send = chat.current_send
        for word in sorted(chat.cleared_words):
            if word in present:
                fail(f"request on {chat.letter} still holds cleared word {word!r}")
        for other in self.chats.values():
            if other is chat:
                continue
            for word in _stored_qa_words(other):
                if word in present:
                    fail(f"request on {chat.letter} holds {other.letter}'s word {word!r}")
            for word in sorted(other.cleared_words):
                if word in present:
                    fail(f"request on {chat.letter} holds {other.letter}'s cleared word {word!r}")
        if summary:
            prompt_tokens = estimate_tokens([m for m in messages if isinstance(m, dict)])
            if prompt_tokens + max_tokens > self.window:
                fail(f"summary request on {chat.letter} asks {prompt_tokens}+{max_tokens} over window {self.window}")
            return
        stored = _stored_qa_words(chat)
        for word in stored:
            if word not in present:
                fail(f"request on {chat.letter} lost stored word {word!r}")
        last_user = ""
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                last_user = _msg_text(msg)
                break
        if send is not None and send.question and not send.is_slash_local and send.question not in last_user:
            fail(f"last user message does not hold question {send.question!r}")
        if chat.compact_ok:
            prompt_tokens = estimate_tokens([m for m in messages if isinstance(m, dict)]) + tool_schema_tokens(tools)
            if prompt_tokens > self.window:
                fail(f"request after compact ok on {chat.letter} is {prompt_tokens} over window {self.window}")

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def record(self, entry: str) -> None:
        self.run.record(entry)

    def send_for_scope(self, scope: SendCancellation | None) -> SendRecord | None:
        if scope is None:
            return None
        for send in self.sends:
            if send.scope is scope:
                return send
        return None

    def diagnostics(self) -> str:
        short = self.spec.real_compaction

        def clip(text: str, n: int = 72) -> str:
            return text if not short or len(text) <= n else text[:n] + "..."

        clicks = "\n".join(f"  {clip(line, 96)}" for line in self.clicks) or "  (none)"
        requests = []
        edits = []
        rows = []

        for chat in self.chats.values():
            for send in chat.sends:
                pieces = [clip(p, 24) for p in send.text_pieces] if short else send.text_pieces
                requests.append(f"  {chat.letter} send={send.send_id} q={clip(send.question)!r} pieces={pieces} stopped={send.stopped_at}")
                for req in send.requests:
                    roles = [m.get("role") if isinstance(m, dict) else type(m).__name__ for m in req]
                    requests.append(f"    roles={roles}")
            for edit in chat.doc.edits:
                edits.append(f"  t={edit['t']:.3f} start={edit['started_at']:.3f} {edit['chat']} {clip(str(edit['text']))} send={edit['send_id']}")
            for msg in chat.session.messages:
                rows.append(f"  {chat.letter} {clip(str(msg), 120)}")
        sel_lines = []
        for sel in self.selection_runs:
            sel_lines.append(f"  sel={sel.run_id} chat={sel.chat.letter} finishes={sel.finish_count} stopped_seq={sel.stopped_seq}")
            for task in sel.tasks:
                sel_lines.append(f"    {task.prompt!r} sent={''.join(p for p, _ in task.sent)!r} applied={task.applied!r}")
        extra = ("\nSelection:\n" + "\n".join(sel_lines)) if sel_lines else ""
        return f"Clicks:\n{clicks}\nRequests:\n" + ("\n".join(requests) if requests else "  (none)") + "\nEdits:\n" + ("\n".join(edits) if edits else "  (none)") + "\nStored rows:\n" + ("\n".join(rows) if rows else "  (none)") + extra


def _reset_chat_state() -> None:
    async_stream._open_drains.clear()
    async_stream._event_drain = None
    send_cancellation._AGENT_OPEN_SCOPES.clear()
    async_drain_guard.reset_sentry_state()
    while peer_queue.pop_oldest() is not None:
        pass
    vcl_pumping._vcl_pump_depth = 0
    vcl_pumping._secondary_idle_in_flight = False
    blocking_wait._gc_suspend_depth = 0


def _config_table(approval: bool, *, rich_text: bool = False, compaction_enabled: bool = False) -> dict[str, Any]:
    return {
        "chat_max_tokens": 512,
        "chat_compaction_enabled": compaction_enabled,
        "chatbot.prompt_for_web_research": approval,
        "chatbot.show_search_thinking": False,
        "chatbot.max_tool_rounds": 15,
        "chatbot.deep_research_concurrency": 1,
        "request_timeout": 120,
        "agent_backend.backend_id": "",
        "additional_instructions": "",
        "chatbot.rich_text_control_sidebar": rich_text,
        "chatbot.librarian_invoked": True,
        "chatbot.chat_enter_key_sends_message": True,
        "audio.tts_enabled": False,
        "audio.tts_short_answers": False,
        "agent_backend.prompt_for_permission": True,
        "mcp.mcp_enabled": False,
        "mcp.mcp_port": 18765,
        "enable_agent_log": False,
        "core.log_level": "WARNING",
        "endpoint": "http://sim.invalid",
    }


def _patch_imports(approval: bool, *, chat_world: ChatWorld, rich_text: bool = False) -> list[Any]:
    real_compaction = chat_world.spec.real_compaction
    table = _config_table(approval, rich_text=rich_text, compaction_enabled=real_compaction)

    def fake_get_config(key: str) -> Any:
        # Real get_config loads the file on first use and calls main.is_current().
        # Pytest has already loaded config; an in-process run has not, so a
        # fallthrough would take a different traced path in each environment.
        if key not in table:
            raise KeyError(f"chat sim has no fake for config key {key!r}")
        return table[key]

    def fake_get_api_config(*, with_api_key: bool = True) -> dict[str, Any]:
        cfg = {"endpoint": "http://sim.invalid", "model": "sim-model", "is_openwebui": False, "is_openrouter": False, "seed": 0, "request_timeout": 120, "chat_max_tool_rounds": 15, "parallel_tool_calls": False}
        if with_api_key:
            cfg["api_key"] = "k"
        return cfg

    def fake_validate(cfg: dict[str, Any]) -> tuple[bool, str]:
        del cfg
        return (True, "")

    def fake_fill(api_config: dict[str, Any], cancel: Any = None) -> None:
        del cancel
        api_config.setdefault("api_key", "k")

    def fake_refresh(session: ChatSession, model: Any, ctx: Any, *, selection: Any | None = None) -> None:
        del model, ctx, selection
        session.set_system_context(session.base_system_prompt or "sim", "doc")

    def fake_transcribe(
        wav_path: str,
        *,
        client: Any = None,
        model: str = "",
        on_status: Any = None,
        on_spawn: Any = None,
        **kwargs: Any,
    ) -> str:
        del client, model, on_spawn, kwargs
        send, spoken = chat_world.voice_takes[wav_path]
        delay = _STT_SEC[chat_world.sched.choose(len(_STT_SEC), "stt_delay")]
        half = delay / 2.0
        if half > 0.0:
            chat_world.sched.sleep(half)
        if on_status is not None:
            on_status("Transcribing...")
        if half > 0.0:
            chat_world.sched.sleep(half)
        if chat_world.sched.choose(6, "stt_error") == 0:
            send.voice_failed = True
            raise RuntimeError("stt failed")
        send.voice_transcribed = True
        return spoken

    def fake_global_get_config(key: str) -> Any:
        # run_slash_compact_sync reads chat_compaction_enabled via plugin.framework.config.get_config;
        # tool_loop keeps False through its own patched get_config so automatic compaction stays off.
        if key == "chat_compaction_enabled":
            return True
        return fake_get_config(key)

    def fake_prepare_compact(host: Any, ctx: Any) -> tuple[Any, list[Any]]:
        del ctx
        return (host.client, [])

    def fake_compact_session(
        session: Any,
        client: Any,
        *,
        window: int | None,
        tools: Any = None,
        max_tokens: int | None = None,
        cancel: SendCancellation | None = None,
        force: bool = False,
        status_callback: Any = None,
        focus: str | None = None,
    ) -> CompactResult:
        del session, window, tools, max_tokens, force, status_callback, focus
        world_ref = client.world
        delay = _COMPACT_SEC[world_ref.sched.choose(len(_COMPACT_SEC), "compact_delay")]
        if not _wait_cancel(world_ref, cancel, delay):
            return CompactResult(compacted=False, reason="aborted")
        send = client.chat.current_send
        if send is not None:
            send.compacted = True
        return CompactResult(compacted=True, reason="ok")

    real_compact = compaction.compact_session

    def tracking_compact(
        session: Any,
        client: Any,
        *,
        window: int | None,
        tools: Any = None,
        max_tokens: int | None = None,
        cancel: SendCancellation | None = None,
        force: bool = False,
        status_callback: Any = None,
        focus: str | None = None,
    ) -> CompactResult:
        chat = client.chat
        chat.compact_ok = False
        result = real_compact(
            session,
            client,
            window=window,
            tools=tools,
            max_tokens=max_tokens,
            cancel=cancel,
            force=force,
            status_callback=status_callback,
            focus=focus,
        )
        send = chat.current_send
        if send is not None and send.is_slash_local and result.reason != "aborted":
            # Slash compact ran; nothing_to_compact and failed still finish the send.
            send.compacted = True
        if result.reason == "ok":
            chat.compact_ok = True
        chat_world.record(
            f"t={chat_world.sched.now:.3f} compact {chat.letter} reason={result.reason} force={force} window={window}"
        )
        return result

    def fake_window(_client: Any) -> int:
        return chat_world.window

    compact_fn = tracking_compact if real_compaction else fake_compact_session

    patches = [
        patch("plugin.framework.config.get_config", fake_global_get_config),
        patch.object(config_mod, "fill_api_key", fake_fill),
        patch.object(tool_loop, "get_config", fake_get_config),
        patch.object(tool_loop, "get_api_config", fake_get_api_config),
        patch.object(tool_loop, "get_current_endpoint", lambda: "http://sim.invalid"),
        patch.object(tool_loop, "validate_api_config", fake_validate),
        patch.object(tool_loop, "fill_api_key", fake_fill),
        patch.object(tool_loop, "resolve_auth_for_config", lambda cfg: {}),
        patch.object(tool_loop_actions, "get_config", fake_get_config),
        patch.object(tool_loop_actions, "openai_tool_schemas", _openai_schemas),
        patch.object(tool_loop, "openai_tool_schemas", _openai_schemas),
        patch.object(tool_loop_actions, "update_activity_state", lambda *a, **k: None),
        patch.object(send_handlers, "get_config", fake_get_config),
        patch.object(send_handlers, "update_lru_history", lambda *a, **k: None),
        patch.object(send_handlers, "selected_graphic_object", lambda _m: None),
        patch.object(panel_voice, "get_config", fake_get_config),
        patch.object(panel_voice, "get_current_endpoint", lambda: "http://sim.invalid"),
        patch.object(panel_voice, "get_api_config", fake_get_api_config),
        patch.object(stt_service, "uses_local_stt", lambda: True),
        patch.object(stt_service, "status_for_transcription", lambda: "Transcribing"),
        patch.object(stt_service, "transcribe", fake_transcribe),
        patch.object(model_fetcher, "get_text_model", lambda: "sim-model"),
        patch.object(model_fetcher, "get_stt_model", lambda: ""),
        patch.object(model_fetcher, "has_native_audio", lambda *a, **k: False),
        patch.object(model_fetcher, "resolve_context_window", fake_window),
        patch.object(tool_loop, "resolve_context_window", fake_window),
        patch.object(slash_commands, "prepare_slash_compact_on_ui_thread", fake_prepare_compact),
        patch.object(compaction, "compact_session", compact_fn),
        patch.object(tool_loop, "compact_session", compact_fn),
        patch.object(compaction, "auth_line_for_client", lambda _client: None),
        patch.object(panel_mod, "update_activity_state", lambda *a, **k: None),
        patch.object(tool_loop, "update_activity_state", lambda *a, **k: None),
        patch.object(llm_lanes, "config", type("Cfg", (), {"get_config": staticmethod(fake_get_config)})()),
        patch.object(ChatSession, "refresh_document_context", fake_refresh),
        patch("plugin.doc.agent_undo.record_agent_turn_before", lambda doc: None),
        patch("plugin.doc.agent_undo.record_agent_turn_after", lambda doc: None),
        patch("plugin.chatbot.audio_recorder.AudioRecorder.is_supported", return_value=False),
        patch.object(PanelEventsController, "subscribe_mcp_events", lambda self: None),
        patch("plugin.app.get_tools", lambda: _ACTIVE_REGISTRY[0]),
        patch.object(tool_loop.model_fetcher, "has_native_vision", lambda *a, **k: False),
        patch("plugin.chatbot.dialogs.show_web_search_query_edit_dialog", lambda ctx, initial: initial + " edited"),
        patch("plugin.framework.client.model_fetcher.has_native_vision", lambda *a, **k: False),
        patch.object(queue_executor, "make_xcallback", _FakeCallback),
        # async_stream binds make_xcallback at import, so the drain would
        # otherwise build the real UNO callback class on the first run only.
        patch.object(async_stream, "make_xcallback", _FakeCallback),
        patch.object(stream_batch.BatchingStreamQueue, "__init__", _hold_batch_init),
    ]
    return patches


def _hold_batch_init(self: Any, *args: Any, **kwargs: Any) -> None:
    """Keep *self* alive until the run ends so ``__del__`` cannot run mid-callback."""
    _ORIG_BATCH_INIT(self, *args, **kwargs)
    _HELD_BATCHERS.append(self)


_ACTIVE_REGISTRY: list[Any] = [None]


def _tag_background(sched: Scheduler) -> None:
    orig = sched.run_in_background

    def tagged(func: Callable[..., Any], *args: Any, name: str | None = None, error_callback: Callable[[Any], None] | None = None, dedicated: bool = False, **kwargs: Any) -> Any:
        task_name = name or getattr(func, "__name__", "anon")

        def _inner() -> Any:
            thread_guard.set_background_task(task_name)
            try:
                return func(*args, **kwargs)
            finally:
                thread_guard.set_background_task(None)

        return orig(_inner, name=task_name, error_callback=error_callback, dedicated=dedicated)

    sched.run_in_background = tagged  # type: ignore[method-assign]


def _start_send_record(
    chat: Chat,
    question: str,
    *,
    scope: SendCancellation | None = None,
    is_voice: bool = False,
    is_slash_local: bool = False,
    is_peer: bool = False,
) -> SendRecord:
    """Register a send before calling the code that spawns its worker."""
    send = SendRecord(
        chat.world.next_send_id,
        chat,
        question,
        chat.world.sched.now,
        is_voice=is_voice,
        is_slash_local=is_slash_local,
        is_peer=is_peer,
    )
    send.scope = scope
    chat.world.next_send_id += 1
    chat.current_send = send
    chat.sends.append(send)
    chat.world.sends.append(send)
    return send


def _other_chat_busy(chat: Chat) -> bool:
    """True when another chat is mid-send, so it may own the UI pump and refuse this chat's drain."""
    return any(not other.idle() for other in chat.world.chats.values() if other is not chat)


def _build_chat(world: ChatWorld, letter: str, ctx: FakeContext, *, mode: str = "chat", rich_text: bool = False) -> Chat:
    chat = Chat(world, letter, mode=mode)
    if world.spec.failing_history:
        chat.session.db = _FailingHistory(world)
    listener = SendButtonListener(ctx, chat.frame, chat.send_btn, chat.stop_btn, chat.query, chat.response, None, chat.model_selector, chat.status, chat.session, clear_control=chat.clear_btn)
    listener.cached_doc_type = "calc"
    listener.client = FakeLlmClient(world, chat)
    if mode != "chat":
        listener._selector_mode = lambda m=mode: m  # type: ignore[method-assign]
    if rich_text:
        listener.set_rich_text_widget(FakeRichTextWidget(ctx, chat.response))

    orig_peer = listener._do_send_extracted_peer

    def _tracked_peer(query_text: str) -> None:
        # Peer turns spawn their worker synchronously inside _do_send_extracted_peer,
        # so the SendRecord and scope must exist before the call runs.
        send = _start_send_record(chat, query_text, scope=listener._send_cancellation, is_peer=True)
        world.record(f"t={world.sched.now:.3f} {chat.letter} PeerStart {query_text!r} send={send.send_id}")
        orig_peer(query_text)

    listener._do_send_extracted_peer = _tracked_peer  # type: ignore[method-assign]

    orig_do_send = listener._do_send

    def _tracked_do_send() -> None:
        # The drain attempt runs inside _do_send, a VCL event after the click, so
        # only a chat busy at this point can be the owner that refuses it.
        assert chat.current_send is not None
        chat.current_send.other_chat_busy = _other_chat_busy(chat)
        orig_do_send()

    listener._do_send = _tracked_do_send  # type: ignore[method-assign]

    orig_close = listener._close_turn_ui

    def _tracked_close(*, speak: bool) -> None:
        # A closed panel or peer turn has no later click calling _wait_idle,
        # so ended_at must be stamped here or Chat.idle() never turns true for it.
        closing = chat.current_send
        try:
            orig_close(speak=speak)
        finally:
            if closing is not None and closing.ended_at is None:
                closing.ended_at = world.sched.now

    listener._close_turn_ui = _tracked_close  # type: ignore[method-assign]

    chat.listener = listener
    chat.stop_listener = StopButtonListener(listener)
    chat.clear_listener = ClearButtonListener(chat.session, chat.status, listener, greeting="")
    world.chats[letter] = chat
    return chat


def _note_click(chat: Chat, name: str) -> None:
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} {name}")
    chat.world.record(chat.world.clicks[-1])


def _post_and_wait(world: ChatWorld, fn: Callable[[], None]) -> None:
    """Post *fn* on the VCL thread and wait until that click has run."""
    done = world.sched.threading_facade(passthrough=True).Event()

    def _run() -> None:
        fn()
        done.set()

    world.vcl.post_click(_run)
    done.wait()


def _click_send(chat: Chat, question: str, *, is_voice: bool = False) -> bool:
    if chat.closed:
        return True
    listener = chat.listener
    assert listener is not None
    # A real person cannot click Send while a peer turn holds this panel busy.
    if listener.is_busy():
        return False
    send = _start_send_record(chat, question, is_voice=is_voice, is_slash_local=(question == "/compact"))
    if is_voice:
        wav_path = f"/tmp/sim-{chat.letter}-{send.send_id}.wav"
        chat.world.voice_takes[wav_path] = (send, question)
        chat.query.setText("")
        listener.audio_wav_path = wav_path
    else:
        chat.query.setText(question)
    listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
    _note_click(chat, f"Send {question!r}" + (" (voice)" if is_voice else ""))
    listener.on_action_performed(None)
    send.scope = listener._send_cancellation
    return True


def _click_stop(chat: Chat) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None and chat.stop_listener is not None
    _note_click(chat, "Stop")
    send = chat.current_send
    # With the card up, StopButtonListener treats this press as Change
    # (plugin/chatbot/panel.py: StopButtonListener.on_action_performed).
    if send is not None and send.stopped_at is None and not chat.idle() and listener._approval_event is None:
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    sel = chat.active_selection
    if sel is not None and sel.stopped_seq is None and sel.finish_count == 0:
        sel.stopped_seq = chat.world.next_seq()
    chat.stop_listener.on_action_performed(None)


def _click_clear(chat: Chat) -> None:
    if chat.closed:
        return
    assert chat.clear_listener is not None
    _note_click(chat, "Clear")
    send = chat.current_send
    if send is not None and send.stopped_at is None and chat.listener is not None and chat.listener.is_busy():
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    # Clear wipes the whole transcript, including earlier sends on this chat.
    # Collect the words first: the handler wipes session.messages, and a worker
    # can still send the old transcript until the handler latches Stop.
    words: set[str] = set()
    for prior in chat.sends:
        prior.cleared = True
        if prior.question and not prior.is_slash_local:
            words.update(_tracked_words(prior.question))
        for piece in prior.text_pieces:
            words.update(_tracked_words(piece))
    words.update(_stored_qa_words(chat))
    chat.compact_ok = False
    chat.clear_listener.on_action_performed(None)
    chat.cleared_words.update(words)


def _click_accept(chat: Chat) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None
    _note_click(chat, "Accept")
    listener.on_action_performed(None)


def _click_reject(chat: Chat) -> None:
    if chat.closed:
        return
    assert chat.clear_listener is not None
    _note_click(chat, "Reject")
    send = chat.current_send
    if send is not None and send.stopped_at is None:
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    chat.clear_listener.on_action_performed(None)


def _click_change(chat: Chat) -> None:
    if chat.closed:
        return
    assert chat.stop_listener is not None
    _note_click(chat, "Change")
    chat.stop_listener.on_action_performed(None)


def _close_panel(chat: Chat) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None
    chat.closed = True
    chat.closed_seq = chat.world.next_seq()
    _note_click(chat, "Disposing")
    chat.doc.notify_disposing()
    listener.disposing(None)


def _start_selection(chat: Chat, sel_run: SelectionRunRecord, ctx: FakeContext) -> None:
    if chat.closed:
        return
    listener = chat.listener
    assert listener is not None
    chat.active_selection = sel_run
    _note_click(chat, f"EditSelection {sel_run.run_id} ({len(sel_run.tasks)} tasks)")
    arm = bind_selection_cancel(listener, chat.doc)
    client = FakeLlmClient(chat.world, chat)
    tasks = [StreamCompletionTask(prompt=t.prompt, system_prompt="sim", max_tokens=256) for t in sel_run.tasks]

    def prepare_task(task: StreamCompletionTask) -> tuple[Callable[[str, bool], None], Callable[[Exception], None]]:
        task_rec = chat.world.selection_tasks[task.prompt]

        def apply_chunk(chunk: str, is_thinking: bool) -> None:
            assert MainThread.on_python_main_thread(), "selection apply ran off the main thread"
            if not is_thinking:
                task_rec.applied += chunk

        def on_error(exc: Exception) -> None:
            task_rec.error_text = str(exc)

        return apply_chunk, on_error

    def on_finished() -> None:
        assert MainThread.on_python_main_thread(), "selection on_finished ran off the main thread"
        sel_run.finish_count += 1
        end_selection_cancel(arm)

    sel_run.other_chat_busy = _other_chat_busy(chat)
    try:
        stream_completion_tasks(ctx, client, tasks, prepare_task, on_finished, cancel=arm.scope)
    except BaseException:
        end_selection_cancel(arm)
        raise


def _send_peer(target: Chat, message: str) -> None:
    listener = target.listener
    assert listener is not None
    _note_click(target, f"PeerQueue {message!r}")
    err = schedule_peer_turn(listener, PeerPendingTurn(wrapped_text=message))
    assert err is None, f"schedule_peer_turn rejected {message!r}: {err}"


def _wait_idle(chat: Chat) -> None:
    world = chat.world
    deadline = world.sched.now + _SEND_LIMIT_SEC
    while not chat.idle():
        listener = chat.listener
        if listener is not None and not chat.closed and not listener.is_busy() and listener._approval_event is not None:
            raise AssertionError(f"chat {chat.letter} still has an approval card after the send ended\n{world.diagnostics()}")
        if world.sched.now >= deadline:
            extra = ""
            if listener is not None:
                extra = f" busy={listener.is_busy()} fsm={listener.sidebar_state.send.is_busy} turn={listener._turn!r} scope={listener._send_cancellation!r} approval={listener._approval_event!r} tool_loop={listener.sidebar_state.tool_loop!r}"
            raise AssertionError(f"chat {chat.letter} still busy after {_SEND_LIMIT_SEC}s{extra}\n{world.diagnostics()}")
        world.sched.sleep(world.idle_poll)
    send = chat.current_send
    if send is not None and send.ended_at is None:
        send.ended_at = world.sched.now


def _wait_all_settled(world: ChatWorld) -> None:
    deadline = world.sched.now + _SEND_LIMIT_SEC
    while True:
        if len(peer_queue) == 0 and all(c.idle() for c in world.chats.values()) and not world.vcl.callbacks and not world.vcl.clicks:
            return
        if world.sched.now >= deadline:
            raise AssertionError(f"world did not settle after {_SEND_LIMIT_SEC}s\n{world.diagnostics()}")
        world.sched.sleep(_IDLE_POLL_SEC)


def _wait_approval_or_idle(chat: Chat) -> str:
    world = chat.world
    deadline = world.sched.now + _SEND_LIMIT_SEC
    listener = chat.listener
    assert listener is not None
    while True:
        if listener._approval_event is not None:
            return "approval"
        if chat.idle():
            return "idle"
        if world.sched.now >= deadline:
            raise AssertionError(f"chat {chat.letter} neither idle nor waiting for approval\n{world.diagnostics()}")
        world.sched.sleep(_IDLE_POLL_SEC)


def _person(chat: Chat, *, allow_stop: bool, approval: bool, voice: bool = False, compact: bool = False) -> None:
    world = chat.world
    n_questions = 2 + world.sched.choose(2, f"{chat.letter}_n_questions")
    for q_idx in range(n_questions):
        if chat.closed:
            return
        pause = _PERSON_WAIT_SEC[world.sched.choose(len(_PERSON_WAIT_SEC), "person_pause")]
        if pause > 0.0:
            world.sched.sleep(pause)
        if chat.closed:
            return
        is_voice = voice and world.sched.choose(3, "voice_spoken") != 0
        if compact and world.sched.choose(2, "is_compact") == 0:
            question = "/compact"
        else:
            question = f"{chat.letter}-q{q_idx}"
        while True:
            sent = [False]

            def _try_send(q: str = question, v: bool = is_voice, out: list[bool] = sent) -> None:
                out[0] = _click_send(chat, q, is_voice=v)

            _post_and_wait(world, _try_send)
            if sent[0] or chat.closed:
                break
            _wait_idle(chat)
        if chat.closed:
            return
        if approval:
            # Half the sends press the real Stop button at a random time.
            # With the card up that press is Change, and the send continues.
            if world.sched.choose(2, "approval_stop") == 0:
                world.sched.sleep(_STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay")])
                _post_and_wait(world, lambda: _click_stop(chat))
            while _wait_approval_or_idle(chat) == "approval":
                if chat.closed:
                    return
                kind = world.sched.choose(3, "approval_choice")
                fn = (_click_accept, _click_reject, _click_change)[kind]
                _post_and_wait(world, lambda f=fn: f(chat))
        elif allow_stop:
            delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay")]
            action = world.sched.choose(6, "person_action")
            if action <= 2:
                world.sched.sleep(delay)
                _post_and_wait(world, lambda: _click_stop(chat))
                if world.sched.choose(5, "stop_twice") == 0:
                    world.sched.sleep(_STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay2")])
                    _post_and_wait(world, lambda: _click_stop(chat))
            elif action == 3:
                world.sched.sleep(delay)
                _post_and_wait(world, lambda: _click_clear(chat))
        _wait_idle(chat)


def _wait_summary_or_idle(chat: Chat) -> str:
    world = chat.world
    deadline = world.sched.now + _SEND_LIMIT_SEC
    while True:
        if chat.letter in world.summarizing:
            return "summary"
        if chat.idle():
            return "idle"
        if world.sched.now >= deadline:
            raise AssertionError(f"chat {chat.letter} neither idle nor summarizing\n{world.diagnostics()}")
        world.sched.sleep(world.idle_poll)


def _compaction_person(chat: Chat) -> None:
    """Ask seven questions; Stop or Clear sometimes, including as soon as a summary starts."""
    world = chat.world
    for q_idx in range(7):
        if chat.closed:
            return
        pause = _PERSON_WAIT_SEC[world.sched.choose(len(_PERSON_WAIT_SEC), "person_pause")]
        if pause > 0.0:
            world.sched.sleep(pause)
        if chat.closed:
            return
        if world.slash_quarters and world.sched.choose(4, "is_compact") == 0:
            question = "/compact"
        else:
            n_words = 1 + world.sched.choose(500, "q_words")
            question = _question_text(chat.letter, q_idx, n_words)
        while True:
            sent = [False]

            def _try_send(q: str = question, out: list[bool] = sent) -> None:
                out[0] = _click_send(chat, q)

            _post_and_wait(world, _try_send)
            if sent[0] or chat.closed:
                break
            _wait_idle(chat)
        if chat.closed:
            return
        action = world.sched.choose(8, "person_action")
        if action <= 2:
            delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay")]
            world.sched.sleep(delay)
            _post_and_wait(world, lambda: _click_stop(chat))
        elif action == 3:
            delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay")]
            world.sched.sleep(delay)
            _post_and_wait(world, lambda: _click_clear(chat))
        elif action == 4:
            if _wait_summary_or_idle(chat) == "summary":
                if world.sched.choose(2, "summary_stop_or_clear") == 0:
                    _post_and_wait(world, lambda: _click_stop(chat))
                else:
                    _post_and_wait(world, lambda: _click_clear(chat))
        _wait_idle(chat)


def _selection_person(chat: Chat, ctx: FakeContext) -> None:
    world = chat.world
    n_runs = 1 + world.sched.choose(2, f"{chat.letter}_sel_runs")
    for _idx in range(n_runs):
        pause = _PERSON_WAIT_SEC[world.sched.choose(len(_PERSON_WAIT_SEC), "sel_pause")]
        if pause > 0.0:
            world.sched.sleep(pause)
        n_tasks = 1 + world.sched.choose(3, "sel_n_tasks")
        run_id = world.next_sel_id
        world.next_sel_id += 1
        task_recs = [SelectionTaskRecord(f"{chat.letter}s{run_id}t{t_idx}") for t_idx in range(n_tasks)]
        for rec in task_recs:
            world.selection_tasks[rec.prompt] = rec
        sel_run = SelectionRunRecord(run_id, chat, task_recs)
        world.selection_runs.append(sel_run)
        _post_and_wait(world, lambda sr=sel_run: _start_selection(chat, sr, ctx))
        if world.sched.choose(2, "sel_stop") == 0:
            world.sched.sleep(_STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "sel_stop_delay")])
            _post_and_wait(world, lambda: _click_stop(chat))
        _wait_idle(chat)


def _peer_sender(world: ChatWorld) -> None:
    target = world.chats["B"]
    n_msgs = 1 + world.sched.choose(2, "peer_n_msgs")
    for idx in range(n_msgs):
        delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "peer_delay")]
        if delay > 0.0:
            world.sched.sleep(delay)
        msg = f"peer-A-to-B-{idx}"
        world.peer_messages.append(msg)
        _post_and_wait(world, lambda m=msg: _send_peer(target, m))


def _closer(chat: Chat) -> None:
    world = chat.world
    delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "close_delay")]
    if delay > 0.0:
        world.sched.sleep(delay)
    _post_and_wait(world, lambda: _close_panel(chat))


def _mcp_worker(world: ChatWorld) -> None:
    thread_guard.set_background_task("mcp")
    try:
        for idx in range(5):
            pause = _PERSON_WAIT_SEC[world.sched.choose(len(_PERSON_WAIT_SEC), "mcp_pause")]
            if pause > 0.0:
                world.sched.sleep(pause)
            value = ("mcp", idx)
            got = main.call(lambda v=value: v)
            world.mcp_results.append(got)
            world.record(f"t={world.sched.now:.3f} mcp {idx} -> {got}")
    finally:
        thread_guard.set_background_task(None)


def _stored_text(chat: Chat) -> str:
    parts: list[str] = []
    for msg in chat.session.messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
    return "\n".join(parts)


def _piece_token(piece: str) -> str:
    """Return the unique piece id. Persist paths may drop the trailing space."""
    return piece.rstrip()


def _find_piece(haystack: str, piece: str, start: int = 0) -> int:
    token = _piece_token(piece)
    pos = start
    while True:
        found = haystack.find(token, pos)
        if found < 0:
            return -1
        end = found + len(token)
        before_ok = found == 0 or not haystack[found - 1].isalnum()
        after_ok = end >= len(haystack) or not haystack[end].isalnum()
        if before_ok and after_ok:
            return found
        pos = found + 1


def _count_piece(haystack: str, piece: str) -> int:
    token = _piece_token(piece)
    count = 0
    pos = 0
    while True:
        found = _find_piece(haystack, token, pos)
        if found < 0:
            return count
        count += 1
        pos = found + len(token)


def check_world(world: ChatWorld) -> None:
    """Run the quiet-state checks. Failures include clicks, requests, edits, and rows."""

    def fail(msg: str) -> None:
        raise AssertionError(f"{msg}\n{world.diagnostics()}")

    if world.vcl.errors:
        fail(f"exception reached LibreOffice: {world.vcl.errors[0]!r}")

    for send in world.sends:
        if send.ended_at is None:
            fail(f"send {send.send_id} on {send.chat.letter} never ended")
        if send.ended_at - send.started_at > _SEND_LIMIT_SEC + 1e-6:
            fail(f"send {send.send_id} on {send.chat.letter} took {send.ended_at - send.started_at:.3f}s")
        if send.is_slash_local and send.stopped_at is None and not send.compacted:
            fail(f"/compact send {send.send_id} on {send.chat.letter} did not compact")

    for chat in world.chats.values():
        listener = chat.listener
        assert listener is not None
        if not chat.idle():
            fail(f"chat {chat.letter} is not idle")
        if listener._turn is not None:
            fail(f"chat {chat.letter} still has a turn")
        if listener.sidebar_state.tool_loop is not None:
            fail(f"chat {chat.letter} still has tool loop state")
        if listener._approval_event is not None:
            fail(f"chat {chat.letter} still has an approval card")
        if listener._stt_inflight:
            fail(f"chat {chat.letter} still has STT in flight")
        for edit in chat.doc.edits:
            send_id = edit["send_id"]
            if send_id is None:
                fail(f"edit {edit['text']!r} was not attributed to a send")
            send = next((s for s in chat.sends if s.send_id == send_id), None)
            if send is None:
                fail(f"edit {edit['text']!r} on {chat.letter} ran under another chat's send {send_id}")
            if chat.closed and chat.closed_seq is not None and edit["started_seq"] > chat.closed_seq:
                fail(f"edit {edit['text']!r} started after panel {chat.letter} closed")
            if send.stopped_seq is not None and edit["started_seq"] > send.stopped_seq:
                fail(f"edit {edit['text']!r} started after Stop for send {send_id}")
        if chat.closed:
            continue
        send_model = listener.send_control.getModel()
        stop_model = listener.stop_control.getModel()
        clear_model = listener.clear_control.getModel()
        if stop_model.Enabled:
            fail(f"chat {chat.letter} Stop is still on")
        if (send_model.Label, stop_model.Label, clear_model.Label) != ("Send", "Stop", "Clear"):
            fail(f"chat {chat.letter} buttons still read {send_model.Label!r}/{stop_model.Label!r}/{clear_model.Label!r}")
        if listener._send_cancellation is not None:
            fail(f"chat {chat.letter} still has a send scope")

        stored = _stored_text(chat)
        painted = chat.response.getText()
        for send in chat.sends:
            pieces = send.text_pieces
            if send.cleared:
                # Request numbers never repeat, so a hit here is a late write from before Clear.
                for piece in pieces + send.thinking_pieces:
                    if _find_piece(stored, piece) >= 0 or _find_piece(painted, piece) >= 0:
                        fail(f"cleared send {send.send_id} piece {piece!r} is still in the chat")
                continue
            if send.stopped_at is None:
                # Pieces may be split across rows; require each piece once and in order.
                pos = 0
                for piece in pieces:
                    found = _find_piece(stored, piece, pos)
                    if found < 0:
                        fail(f"unstopped send {send.send_id} missing piece {piece!r}")
                    if _count_piece(stored, piece) != 1:
                        fail(f"unstopped send {send.send_id} stored piece {piece!r} {_count_piece(stored, piece)} times")
                    pos = found + len(_piece_token(piece))
            else:
                # Stop drops text still in the batcher, so stored text is a start of what was sent.
                # Search the whole stored text, so a swapped piece is reported as out of order.
                missing = False
                pos = 0
                for piece in pieces:
                    found = _find_piece(stored, piece)
                    if found < 0:
                        missing = True
                    elif missing:
                        fail(f"stopped send {send.send_id} stored {piece!r} after a dropped piece")
                    elif _count_piece(stored, piece) != 1:
                        fail(f"stopped send {send.send_id} stored piece {piece!r} more than once")
                    elif found < pos:
                        fail(f"stopped send {send.send_id} stored piece {piece!r} out of order")
                    else:
                        pos = found
            for piece in pieces + send.thinking_pieces:
                if _count_piece(painted, piece) > 1:
                    fail(f"piece {piece!r} painted twice")

        questions = [msg for msg in chat.session.messages if isinstance(msg, dict) and msg.get("role") == "user"]
        # Clear wipes history, so only questions after the last Clear remain.
        last_clear = -1
        for idx, send in enumerate(chat.sends):
            if send.cleared:
                last_clear = idx
        live_sends = chat.sends[last_clear + 1 :]
        asked = [send.question for send in live_sends if not send.is_slash_local]
        stored_qs = []
        for msg in questions:
            content = msg.get("content")
            if isinstance(content, str):
                stored_qs.append(content)
            elif isinstance(content, list):
                stored_qs.append("".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in content))
        if stored_qs != asked:
            # Stop before the drain starts (or a stopped/failed voice take) can end before the user row is stored.
            asked_kept = []
            stored_iter = iter(stored_qs)
            next_stored = next(stored_iter, None)
            for send in live_sends:
                if send.is_slash_local:
                    continue
                if next_stored == send.question:
                    asked_kept.append(send.question)
                    next_stored = next(stored_iter, None)
                elif send.stopped_at is not None and not send.requests:
                    continue
                elif send.is_voice and (send.stopped_at is not None or send.voice_failed):
                    continue
                else:
                    fail(f"chat {chat.letter} questions stored {stored_qs!r} asked {asked!r}")
            if next_stored is not None or asked_kept != stored_qs:
                fail(f"chat {chat.letter} questions stored {stored_qs!r} asked {asked!r}")
        for q in stored_qs:
            if stored_qs.count(q) != 1:
                fail(f"question {q!r} stored {stored_qs.count(q)} times")

        messages = [m for m in chat.session.messages if isinstance(m, dict)]
        for idx, msg in enumerate(messages):
            if msg.get("role") == "user":
                later = []
                for nxt in messages[idx + 1 :]:
                    if nxt.get("role") == "user":
                        break
                    later.append(nxt)
                answers = [m for m in later if m.get("role") == "assistant" and not m.get(OPEN_TRANSCRIPT)]
                if not answers:
                    fail(f"question {msg.get('content')!r} has no answer row")
            calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
            if isinstance(calls, list):
                for call in calls:
                    call_id = call.get("id") if isinstance(call, dict) else None
                    results = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == call_id]
                    if len(results) != 1:
                        fail(f"tool call {call_id!r} has {len(results)} results")
                    content = results[0].get("content")
                    if isinstance(content, str) and "SendCancelled" in content:
                        fail(f"tool {call_id!r} failed with SendCancelled")
            # Tool lines stay as open rows in history. Only a leftover last
            # open row means the turn never closed (except when the latest voice take stopped or failed).
            if msg.get(OPEN_TRANSCRIPT) and idx == len(messages) - 1:
                content = str(msg.get("content") or "")
                last_voice = next((s for s in reversed(live_sends) if s.is_voice), None)
                voice_ok = last_voice is not None and (last_voice.stopped_at is not None or last_voice.voice_failed)
                if not (voice_ok and "[Transcribing]" in content):
                    fail("open transcript row still last at the end")

        if chat.mode in ("web_research", "image"):
            for send in live_sends:
                if send.stopped_at is not None:
                    continue
                q_idx = next((i for i, m in enumerate(messages) if m.get("role") == "user" and m.get("content") == send.question), -1)
                if q_idx < 0:
                    fail(f"{chat.mode} send {send.send_id} missing user row {send.question!r}")
                later = []
                for nxt in messages[q_idx + 1 :]:
                    if nxt.get("role") == "user":
                        break
                    later.append(nxt)
                answers = [m for m in later if m.get("role") == "assistant" and not m.get(OPEN_TRANSCRIPT)]
                if len(answers) != 1:
                    fail(f"{chat.mode} send {send.send_id} has {len(answers)} answer rows")
                answer_text = str(answers[0].get("content") or "")
                if send.expected_answer is not None:
                    if stored.count(send.expected_answer) != 1:
                        fail(f"{chat.mode} send {send.send_id} answer {send.expected_answer!r} stored {stored.count(send.expected_answer)} times")
                    if send.expected_answer not in answer_text:
                        fail(f"{chat.mode} send {send.send_id} answer row does not hold {send.expected_answer!r}")
                elif send.tool_failed:
                    continue
                else:
                    # run_async_worker_with_drain (plugin/framework/async_stream.py)
                    # refuses a nested drain while another chat already owns the UI pump.
                    refused = "Another request is already running" in answer_text and send.other_chat_busy
                    if not refused:
                        fail(f"{chat.mode} send {send.send_id} produced neither an answer nor a chosen tool failure (got {answer_text!r})")

        for send in chat.sends:
            for req in send.requests:
                roles = [m.get("role") for m in req if isinstance(m, dict)]
                for a, b in zip(roles, roles[1:]):
                    if a == "user" and b == "user":
                        fail("request has two user messages in a row")
                if roles and roles[-1] == "assistant":
                    fail("request ends with the assistant's own answer")

        if chat.sends:
            last_send = chat.sends[-1]
            if (
                last_send.is_voice
                and last_send.stopped_at is not None
                and last_send.voice_transcribed
                and not last_send.cleared
                and last_send.question not in stored_qs
                and last_send.question not in chat.query.getText()
            ):
                fail(f"stopped voice take {last_send.question!r} did not return to Ask box (got {chat.query.getText()!r})")

        n_banners = stored.count(STOP_BANNER)
        n_stopped = sum(1 for send in chat.sends if send.stopped_at is not None and not send.cleared)
        if n_banners > n_stopped:
            fail(f"chat {chat.letter} shows {n_banners} {STOP_BANNER!r} line(s) for {n_stopped} stopped send(s)")

    for sel in world.selection_runs:
        if sel.finish_count != 1:
            fail(f"Edit Selection {sel.run_id} finished {sel.finish_count} times")
        for task_idx, task in enumerate(sel.tasks):
            if task.error_text is not None:
                # run_async_worker_with_drain (plugin/framework/async_stream.py)
                # refuses a nested drain while another chat already owns the UI pump.
                # Only task 0 can hit that; later tasks wait for drain idle in
                # run_next_task inside stream_completion_tasks (plugin/chatbot/selection.py)
                # and must never error.
                if task_idx != 0 or not sel.other_chat_busy or "Another request is already running" not in task.error_text:
                    fail(
                        f"Edit Selection {sel.run_id} task {task.prompt!r} errored unexpectedly "
                        f"(idx={task_idx}, other_chat_busy={sel.other_chat_busy}, error={task.error_text!r})"
                    )
                continue
            sent = "".join(piece for piece, _seq in task.sent)
            if sel.stopped_seq is None:
                if task.applied != sent:
                    fail(f"Edit Selection {sel.run_id} task {task.prompt!r} applied {task.applied!r} != sent {sent!r}")
            else:
                if not sent.startswith(task.applied):
                    fail(f"Edit Selection {sel.run_id} task {task.prompt!r} applied {task.applied!r} is not a prefix of {sent!r}")
                arrived = "".join(piece for piece, seq in task.sent if seq < sel.stopped_seq)
                if not task.applied.startswith(arrived):
                    fail(f"Edit Selection {sel.run_id} task {task.prompt!r} applied {task.applied!r} dropped arrived text {arrived!r}")

    if world.peer_messages:
        peer_chat = world.chats["B"]
        peer_msgs = [m for m in peer_chat.session.messages if isinstance(m, dict)]
        for peer_text in world.peer_messages:
            hits = [i for i, m in enumerate(peer_msgs) if m.get("role") == "user" and m.get("content") == peer_text]
            if len(hits) != 1:
                fail(f"peer message {peer_text!r} stored {len(hits)} times")
            later = []
            for nxt in peer_msgs[hits[0] + 1 :]:
                if nxt.get("role") == "user":
                    break
                later.append(nxt)
            if not any(m.get("role") == "assistant" and not m.get(OPEN_TRANSCRIPT) for m in later):
                fail(f"peer message {peer_text!r} has no answer row")
            later_text = "\n".join(str(m.get("content") or "") for m in later if m.get("role") == "assistant")
            peer_send = next((s for s in peer_chat.sends if s.is_peer and s.question == peer_text), None)
            if peer_send is None:
                fail(f"peer message {peer_text!r} has no peer send record")
            for piece in peer_send.text_pieces:
                if _find_piece(later_text, piece) < 0:
                    fail(f"peer message {peer_text!r} answer row is missing its own piece {piece!r}")

    if world.spec.check_mcp:
        expected = [("mcp", idx) for idx in range(5)]
        if world.mcp_results != expected:
            fail(f"MCP calls returned {world.mcp_results!r}")

    if len(peer_queue) != 0:
        fail(f"{len(peer_queue)} peer turn(s) still queued")
    if async_stream._open_drains or async_stream._event_drain is not None:
        fail("drain still open")
    if async_drain_guard.get_drain_owner() is not None:
        fail("drain owner still set")
    if send_cancellation._AGENT_OPEN_SCOPES:
        fail("agent session still open")
    if main.pending_work_count() != 0:
        fail(f"{main.pending_work_count()} queue item(s) still waiting")
    if llm_lanes._LLM_REQUEST_LOCK.locked():
        fail("model lane still held")
    if world.vcl.callbacks or world.vcl.clicks:
        fail("VCL still has callbacks or clicks")


@dataclass(frozen=True)
class _ScenarioSpec:
    actors: tuple[tuple[str, Callable[[ChatWorld, FakeContext], None]], ...]
    letters: tuple[str, ...] = ("A",)
    mode_a: str = "chat"
    approval: bool = False
    rich_text: bool = False
    settle: bool = False
    discard_batchers: bool = False
    check_mcp: bool = False
    force_web_tool: bool = False
    real_compaction: bool = False
    failing_history: bool = False
    failing_tools: bool = False
    odd_calls: bool = False
    failing_model: bool = False


def _person_actor(
    letter: str,
    *,
    allow_stop: bool = True,
    approval: bool = False,
    voice: bool = False,
    compact: bool = False,
) -> tuple[str, Callable[[ChatWorld, FakeContext], None]]:
    def _run(chat_world: ChatWorld, _ctx: FakeContext) -> None:
        _person(chat_world.chats[letter], allow_stop=allow_stop, approval=approval, voice=voice, compact=compact)

    return (f"person-{letter}", _run)


def _compaction_actor(letter: str) -> tuple[str, Callable[[ChatWorld, FakeContext], None]]:
    return (f"compact-person-{letter}", lambda chat_world, _ctx: _compaction_person(chat_world.chats[letter]))


def _selection_actor(letter: str) -> tuple[str, Callable[[ChatWorld, FakeContext], None]]:
    return (f"sel-{letter}", lambda chat_world, ctx: _selection_person(chat_world.chats[letter], ctx))


def _closer_actor(letter: str) -> tuple[str, Callable[[ChatWorld, FakeContext], None]]:
    return (f"closer-{letter}", lambda chat_world, _ctx: _closer(chat_world.chats[letter]))


_MCP_ACTOR: tuple[str, Callable[[ChatWorld, FakeContext], None]] = ("mcp", lambda chat_world, _ctx: _mcp_worker(chat_world))
_PEER_ACTOR: tuple[str, Callable[[ChatWorld, FakeContext], None]] = ("peer-A-to-B", lambda chat_world, _ctx: _peer_sender(chat_world))

SCENARIOS: dict[str, _ScenarioSpec] = {
    "one": _ScenarioSpec(actors=(_person_actor("A"),)),
    "one_mcp": _ScenarioSpec(actors=(_person_actor("A"), _MCP_ACTOR), check_mcp=True),
    "two": _ScenarioSpec(letters=("A", "B"), actors=(_person_actor("A"), _person_actor("B"))),
    "two_calm": _ScenarioSpec(letters=("A", "B"), actors=(_person_actor("A", allow_stop=False), _person_actor("B"))),
    "approval": _ScenarioSpec(approval=True, force_web_tool=True, actors=(_person_actor("A", approval=True),)),
    "web": _ScenarioSpec(mode_a="web_research", actors=(_person_actor("A"),)),
    "web_approval": _ScenarioSpec(mode_a="web_research", approval=True, actors=(_person_actor("A", approval=True),)),
    "image": _ScenarioSpec(mode_a="image", actors=(_person_actor("A"),)),
    "image_and_chat": _ScenarioSpec(letters=("A", "B"), mode_a="image", actors=(_person_actor("A"), _person_actor("B"))),
    "voice": _ScenarioSpec(actors=(_person_actor("A", voice=True),)),
    "voice_two": _ScenarioSpec(letters=("A", "B"), actors=(_person_actor("A", voice=True), _person_actor("B"))),
    "compact": _ScenarioSpec(actors=(_person_actor("A", compact=True),)),
    "compact_two": _ScenarioSpec(letters=("A", "B"), actors=(_person_actor("A", compact=True), _person_actor("B", compact=True))),
    "selection": _ScenarioSpec(discard_batchers=True, actors=(_selection_actor("A"),)),
    "selection_and_chat": _ScenarioSpec(letters=("A", "B"), discard_batchers=True, actors=(_selection_actor("A"), _person_actor("B"))),
    "peer_both": _ScenarioSpec(letters=("A", "B"), settle=True, actors=(_person_actor("A"), _person_actor("B", allow_stop=False), _PEER_ACTOR)),
    "peer_a_only": _ScenarioSpec(letters=("A", "B"), settle=True, actors=(_person_actor("A"), _PEER_ACTOR)),
    "close": _ScenarioSpec(settle=True, actors=(_person_actor("A"), _closer_actor("A"))),
    "close_with_chat": _ScenarioSpec(letters=("A", "B"), settle=True, actors=(_person_actor("A"), _person_actor("B"), _closer_actor("A"))),
    "repaint": _ScenarioSpec(rich_text=True, actors=(_person_actor("A"),)),
    "repaint_two": _ScenarioSpec(letters=("A", "B"), rich_text=True, actors=(_person_actor("A"), _person_actor("B"))),
    "auto": _ScenarioSpec(real_compaction=True, actors=(_compaction_actor("A"),)),
    "auto_two": _ScenarioSpec(real_compaction=True, letters=("A", "B"), actors=(_compaction_actor("A"), _compaction_actor("B"))),
    "fail_one": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, actors=(_person_actor("A"),)),
    "fail_two": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, letters=("A", "B"), actors=(_person_actor("A"), _person_actor("B"))),
    "fail_web": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, mode_a="web_research", actors=(_person_actor("A"),)),
    "fail_voice": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, actors=(_person_actor("A", voice=True),)),
    "fail_compact": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, actors=(_person_actor("A", compact=True),)),
    "fail_approval": _ScenarioSpec(failing_history=True, failing_tools=True, odd_calls=True, failing_model=True, approval=True, force_web_tool=True, actors=(_person_actor("A", approval=True),)),
}


@contextmanager
def world(seed: int, run: OrderRun, *, scenario: str = "one", line_trace: bool | None = None, fresh_context: bool | None = None, early_jump: float = 0.0) -> Generator[ChatWorld, None, None]:
    """Put the real sidebar on the scheduler with pretend LO, controls, document, and model."""
    spec = SCENARIOS[scenario]
    use_line = (seed % 2 == 1) if line_trace is None else line_trace
    use_fresh = (seed % 8 in (0, 1)) if fresh_context is None else fresh_context
    choose = random_chooser(seed)
    line_files = _LINE_FILES if use_line else ()
    line_share = 0.03 if use_line else 0.0

    orig_policy = MainThread._policy
    orig_designated = MainThread.designated
    orig_poke = MainThread.poke
    orig_main_dict = dict(main.__dict__)
    orig_agent_lock = send_cancellation._AGENT_ACTIVE_LOCK
    orig_drain_lock = async_drain_guard._drain_lock
    orig_lane_lock = llm_lanes._LLM_REQUEST_LOCK
    orig_grammar_cv = llm_lanes._GRAMMAR_INFLIGHT_CV
    orig_gc_lock = blocking_wait._gc_suspend_lock
    orig_vcl_lock = vcl_pumping._vcl_pump_lock
    orig_sec_lock = vcl_pumping._secondary_idle_lock
    gc_was_enabled = gc.isenabled()
    drain_prev = set_drain_scheduler_override(None)

    _reset_chat_state()
    _HELD_BATCHERS.clear()
    # Collect cyclic leftovers from the previous run. Holding batchers keeps
    # their __del__ from running on a later callback of this run.
    gc.collect()
    gc.disable()
    log_disable = logging.root.manager.disable
    logging.disable(logging.ERROR)
    try:
        with Scheduler(choose, max_steps=80_000, max_virtual_sec=600.0, line_files=line_files, line_share=line_share, line_seed=seed, early_jump=early_jump) as sched:
            run.scheduler = sched
            _tag_background(sched)
            chat_world = ChatWorld(run, sched, spec=spec, fresh_context=use_fresh)
            _ACTIVE_REGISTRY[0] = chat_world.registry
            patches = _patch_imports(spec.approval, chat_world=chat_world, rich_text=spec.rich_text)
            run.record(
                f"config: scenario={scenario} line_trace={use_line} fresh_context={use_fresh} approval={spec.approval}"
                f" window={chat_world.window} server_limit={chat_world.server_limit} slash_quarters={chat_world.slash_quarters}"
            )

            with patched(sched, _PATCH_MODULES, passthrough_threading=True, patch_queue=True):
                tf = sched.threading_facade(passthrough=True)
                send_cancellation._AGENT_ACTIVE_LOCK = tf.Lock()
                async_drain_guard._drain_lock = tf.Lock()
                llm_lanes._LLM_REQUEST_LOCK = tf.Lock()
                llm_lanes._GRAMMAR_INFLIGHT_CV = tf.Condition(tf.Lock())
                blocking_wait._gc_suspend_lock = tf.Lock()
                vcl_pumping._vcl_pump_lock = tf.Lock()
                vcl_pumping._secondary_idle_lock = tf.Lock()
                main.__init__(None)
                MainThread.install(Policy.production, designated=None, poke=None)

                for item in patches:
                    item.start()
                try:
                    ctx = FakeContext(chat_world.vcl)
                    main.set_context(ctx)

                    for letter in spec.letters:
                        mode = spec.mode_a if letter == "A" else "chat"
                        _build_chat(chat_world, letter, ctx, mode=mode, rich_text=spec.rich_text)

                    def driver() -> None:
                        vcl_handle = sched.spawn(chat_world.vcl.pump, "vcl")
                        handles = [sched.spawn(lambda fn=fn: fn(chat_world, ctx), name) for name, fn in spec.actors]
                        for handle in handles:
                            handle.join()
                        if spec.settle:
                            _wait_all_settled(chat_world)
                        chat_world.vcl.close()
                        vcl_handle.join()
                        if spec.discard_batchers:
                            # run_stream_completion_async lets GC stop its batcher timer;
                            # _HELD_BATCHERS keeps them alive until here, so stop them now.
                            for batcher in _HELD_BATCHERS:
                                batcher.discard()

                    sched.spawn(driver, "driver")
                    sched.run()
                    yield chat_world
                finally:
                    for item in reversed(patches):
                        item.stop()
    finally:
        set_drain_scheduler_override(drain_prev)
        send_cancellation._AGENT_ACTIVE_LOCK = orig_agent_lock
        async_drain_guard._drain_lock = orig_drain_lock
        llm_lanes._LLM_REQUEST_LOCK = orig_lane_lock
        llm_lanes._GRAMMAR_INFLIGHT_CV = orig_grammar_cv
        blocking_wait._gc_suspend_lock = orig_gc_lock
        vcl_pumping._vcl_pump_lock = orig_vcl_lock
        vcl_pumping._secondary_idle_lock = orig_sec_lock
        main.__dict__.clear()
        main.__dict__.update(orig_main_dict)
        MainThread.install(orig_policy, designated=orig_designated, poke=orig_poke)
        _reset_chat_state()
        _ACTIVE_REGISTRY[0] = None
        logging.disable(log_disable)
        _HELD_BATCHERS.clear()
        if gc_was_enabled:
            gc.enable()
        gc.collect()


def run_chat_order(run: OrderRun, scenario: str, *, line_trace: bool | None = None, early_jump: float = 0.0) -> list[tuple[float, str, str]]:
    """Run one scenario for *run.seed* and check the quiet state."""
    with world(run.seed, run, scenario=scenario, line_trace=line_trace, early_jump=early_jump) as chat_world:
        if chat_world.live_error is not None:
            raise AssertionError(str(chat_world.live_error))
        check_world(chat_world)
        return list(chat_world.sched.trace)
