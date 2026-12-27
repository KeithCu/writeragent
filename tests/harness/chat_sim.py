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
import gc
import json
import logging
import os
import threading
from typing import Any
from unittest.mock import patch

from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, STOP_BANNER, ChatSession
from plugin.chatbot.panel import ClearButtonListener, SendButtonListener, StopButtonListener
from plugin.chatbot.panel_events import PanelEventsController
from plugin.chatbot.send_state import SendEvent, SendEventKind
from plugin.framework import async_drain_guard, async_stream, llm_lanes, queue_executor, send_cancellation, stream_batch, thread_guard, tool as tool_mod
from plugin.framework.async_stream import set_drain_scheduler_override
from plugin.framework.queue_executor import MainThread, Policy, main
from plugin.framework.send_cancellation import SendCancellation, get_current_send_cancellation
from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry
from plugin.chatbot import panel as panel_mod
from plugin.chatbot import panel_voice
from plugin.chatbot import send_handlers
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
_STOP_DELAY_SEC = (0.0, 0.050, 0.200, 0.500, 1.000, 1.700)
_PERSON_WAIT_SEC = (0.0, 0.020, 0.080, 0.200)
_SEND_LIMIT_SEC = 60.0
_IDLE_POLL_SEC = 0.020
_PATCH_MODULES = (panel_mod, send_handlers, tool_loop, tool_loop_actions, panel_voice, async_stream, stream_batch, async_drain_guard, queue_executor, send_cancellation, llm_lanes, tool_mod)
_TOOL_NAMES = ("doc_edit", "fetch_insert", "web_research")
# Hold every batcher for the run. Refcount can call BatchingStreamQueue.__del__
# even with GC off, and that stop() takes a scheduler lock mid-callback.
_HELD_BATCHERS: list[Any] = []
_ORIG_BATCH_INIT = stream_batch.BatchingStreamQueue.__init__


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


class FakeDocument:
    """Document that records each edit with virtual time and the send that made it."""

    def __init__(self, chat: Chat) -> None:
        self.chat = chat
        self.edits: list[dict[str, Any]] = []

    def note_edit(self, text: str, *, started_at: float | None = None, started_seq: int | None = None) -> None:
        world = self.chat.world
        assert MainThread.on_python_main_thread(), "document edit ran off the main thread"
        scope = get_current_send_cancellation()
        send = world.send_for_scope(scope)
        started = world.sched.now if started_at is None else started_at
        seq = world.next_seq() if started_seq is None else started_seq
        self.edits.append({"t": world.sched.now, "started_at": started, "started_seq": seq, "text": text, "chat": self.chat.letter, "send_id": None if send is None else send.send_id, "scope": scope})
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

    def pump(self) -> None:
        MainThread.designated = threading.current_thread()
        while True:
            with self._cond:
                while not self.callbacks and not self.clicks and not self._closed:
                    self._cond.wait()
                if not self.callbacks and not self.clicks:
                    return
                take_click = False
                if self.callbacks and self.clicks:
                    take_click = self.world.sched.choose(2, "vcl_kind") == 1
                elif self.clicks:
                    take_click = True
                if take_click:
                    click = self.clicks.popleft()
                    callback = None
                    data = None
                else:
                    callback, data = self.callbacks.popleft()
                    click = None
            try:
                if self.world.fresh_context:
                    contextvars.Context().run(click if click is not None else (lambda: callback.notify(data)))
                elif click is not None:
                    click()
                else:
                    callback.notify(data)
            except BaseException as exc:
                self.errors.append(exc)
                self.world.record(f"t={self.world.sched.now:.3f} vcl exception {type(exc).__name__}: {exc}")
                raise


class _FakeServiceManager:
    """Fake UNO ServiceManager returning the pretend AsyncCallback service."""

    def __init__(self, vcl: FakeVclLoop) -> None:
        self._vcl = vcl

    def createInstanceWithContext(self, name: str, ctx: Any) -> Any:
        del ctx
        if name == "com.sun.star.awt.AsyncCallback":
            return self._vcl
        if name == "com.sun.star.awt.Toolkit":
            return _FakeToolkit()
        raise RuntimeError(f"unexpected service {name!r}")


class _FakeToolkit:
    def processEventsToIdle(self) -> None:
        return None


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

    def __init__(self, send_id: int, chat: Chat, question: str, started_at: float) -> None:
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


class Chat:
    """One sidebar on one document."""

    def __init__(self, world: ChatWorld, letter: str) -> None:
        self.world = world
        self.letter = letter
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

    def idle(self) -> bool:
        listener = self.listener
        if listener is None:
            return True
        if listener.is_busy():
            return False
        if listener._approval_event is not None:
            return False
        if listener.sidebar_state.tool_loop is not None:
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

    def stream_request_with_tools(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["stream"] = True
        return self.request_with_tools(*args, **kwargs)

    def request_with_tools(self, messages: list[Any], max_tokens: int = 512, tools: Any = None, append_callback: Any = None, append_thinking_callback: Any = None, cancel: SendCancellation | None = None, status_callback: Any = None, **kwargs: Any) -> dict[str, Any]:
        del max_tokens, tools, status_callback, kwargs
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
        if self.world.scenario == "approval":
            want_tools = True
        tool_calls = None
        if want_tools:
            n_tools = 1 + self.world.sched.choose(3, "n_tools")
            tool_calls = []
            for t_idx in range(n_tools):
                if self.world.scenario == "approval":
                    name = "web_research"
                else:
                    name = _TOOL_NAMES[self.world.sched.choose(len(_TOOL_NAMES), "tool_name")]
                args = {"text": f"{self.chat.letter}{req}t{t_idx}"} if name != "web_research" else {"query": f"{self.chat.letter}{req}q{t_idx}"}
                tool_calls.append({"id": f"call_{self.chat.letter}_{req}_{t_idx}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}})
        return {"role": "assistant", "content": "".join(content_parts), "tool_calls": tool_calls, "finish_reason": "tool_calls" if tool_calls else "stop", "images": [], "usage": {}}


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
        started_at = ctx.doc.chat.world.sched.now
        started_seq = ctx.doc.chat.world.next_seq()
        main.call(lambda: ctx.doc.note_edit(text + ".1", started_at=started_at, started_seq=started_seq))
        started_at = ctx.doc.chat.world.sched.now
        started_seq = ctx.doc.chat.world.next_seq()
        main.call(lambda: ctx.doc.note_edit(text + ".2", started_at=started_at, started_seq=started_seq))
        return {"status": "ok", "message": "inserted"}


class _WebResearchTool(ToolBase):
    name = "web_research"
    description = "Worker that asks for approval, then returns a pretend search."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    is_mutation = False
    tier = "unlisted"

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        query = str(kwargs.get("query") or "")
        if ctx.approval_callback is not None:
            proceed, override = ctx.approval_callback(query, "web_search", {"query": query})
            if not proceed:
                return {"status": "error", "message": "stopped", "code": "USER_STOPPED"}
            if override:
                query = str(override)
        return {"status": "ok", "message": f"found {query}"}


def _sim_registry() -> ToolRegistry:
    registry = ToolRegistry(services=_FakeServices())
    registry.register(_DocEditTool())
    registry.register(_FetchInsertTool())
    registry.register(_WebResearchTool())
    return registry


class _FakeServices:
    def __init__(self) -> None:
        self.events = _FakeBus()


class _FakeBus:
    def subscribe(self, event: str, handler: Any, weak: bool = True) -> None:
        del event, handler, weak

    def unsubscribe(self, event: str, handler: Any) -> None:
        del event, handler


def _openai_schemas(**kwargs: Any) -> list[dict[str, Any]]:
    del kwargs
    schemas = []
    for name in _TOOL_NAMES:
        schemas.append({"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}, "required": []}}})
    return schemas


class ChatWorld:
    """One seeded chat-sidebar run: VCL loop, chats, model, and recorded trace."""

    def __init__(self, seed: int, run: OrderRun, *, scenario: str, line_trace: bool, fresh_context: bool, approval: bool) -> None:
        self.seed = seed
        self.run = run
        self.scenario = scenario
        self.line_trace = line_trace
        self.fresh_context = fresh_context
        self.approval = approval
        self.sched: Scheduler = run.scheduler  # type: ignore[assignment]
        self.vcl: FakeVclLoop | None = None
        self.chats: dict[str, Chat] = {}
        self.sends: list[SendRecord] = []
        self.next_send_id = 1
        self.seq = 0
        self.mcp_results: list[Any] = []
        self.clicks: list[str] = []
        self.registry = _sim_registry()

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
        clicks = "\n".join(f"  {line}" for line in self.clicks) or "  (none)"
        requests = []
        edits = []
        rows = []
        for chat in self.chats.values():
            for send in chat.sends:
                requests.append(f"  {chat.letter} send={send.send_id} q={send.question!r} pieces={send.text_pieces} stopped={send.stopped_at}")
                for req in send.requests:
                    roles = [m.get("role") if isinstance(m, dict) else type(m).__name__ for m in req]
                    requests.append(f"    roles={roles}")
            for edit in chat.doc.edits:
                edits.append(f"  t={edit['t']:.3f} start={edit['started_at']:.3f} {edit['chat']} {edit['text']} send={edit['send_id']}")
            for msg in chat.session.messages:
                rows.append(f"  {chat.letter} {msg}")
        return f"Clicks:\n{clicks}\nRequests:\n" + ("\n".join(requests) if requests else "  (none)") + "\nEdits:\n" + ("\n".join(edits) if edits else "  (none)") + "\nStored rows:\n" + ("\n".join(rows) if rows else "  (none)")


def _reset_chat_state() -> None:
    async_stream._open_drains.clear()
    async_stream._event_drain = None
    send_cancellation._AGENT_OPEN_SCOPES.clear()
    async_drain_guard.reset_sentry_state()


def _config_table(approval: bool) -> dict[str, Any]:
    return {
        "chat_max_tokens": 512,
        "chat_compaction_enabled": False,
        "chatbot.prompt_for_web_research": approval,
        "chatbot.show_search_thinking": False,
        "chatbot.max_tool_rounds": 15,
        "chatbot.deep_research_concurrency": 1,
        "request_timeout": 120,
        "agent_backend.backend_id": "",
        "additional_instructions": "",
        "chatbot.rich_text_control_sidebar": False,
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


def _patch_imports(approval: bool) -> list[Any]:
    table = _config_table(approval)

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

    patches = [
        patch("plugin.framework.config.get_config", fake_get_config),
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
        patch.object(panel_voice, "get_config", fake_get_config),
        patch.object(panel_voice, "get_current_endpoint", lambda: "http://sim.invalid"),
        patch.object(panel_voice, "get_api_config", fake_get_api_config),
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


def _build_chat(world: ChatWorld, letter: str, ctx: FakeContext) -> Chat:
    chat = Chat(world, letter)
    listener = SendButtonListener(ctx, chat.frame, chat.send_btn, chat.stop_btn, chat.query, chat.response, None, chat.model_selector, chat.status, chat.session, clear_control=chat.clear_btn)
    listener.cached_doc_type = "calc"
    listener.client = FakeLlmClient(world, chat)
    chat.listener = listener
    chat.stop_listener = StopButtonListener(listener)
    chat.clear_listener = ClearButtonListener(chat.session, chat.status, listener, greeting="")
    world.chats[letter] = chat
    return chat


def _click_send(chat: Chat, question: str) -> None:
    listener = chat.listener
    assert listener is not None
    chat.query.setText(question)
    listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
    send = SendRecord(chat.world.next_send_id, chat, question, chat.world.sched.now)
    chat.world.next_send_id += 1
    chat.current_send = send
    chat.sends.append(send)
    chat.world.sends.append(send)
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Send {question!r}")
    chat.world.record(chat.world.clicks[-1])
    listener.on_action_performed(None)
    send.scope = listener._send_cancellation


def _click_stop(chat: Chat) -> None:
    listener = chat.listener
    assert listener is not None and chat.stop_listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Stop")
    chat.world.record(chat.world.clicks[-1])
    send = chat.current_send
    if send is not None and send.stopped_at is None and not chat.idle():
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    chat.stop_listener.on_action_performed(None)


def _click_clear(chat: Chat) -> None:
    assert chat.clear_listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Clear")
    chat.world.record(chat.world.clicks[-1])
    send = chat.current_send
    if send is not None and send.stopped_at is None and chat.listener is not None and chat.listener.is_busy():
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    # Clear wipes the whole transcript, including earlier sends on this chat.
    for prior in chat.sends:
        prior.cleared = True
    chat.clear_listener.on_action_performed(None)


def _click_accept(chat: Chat) -> None:
    listener = chat.listener
    assert listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Accept")
    chat.world.record(chat.world.clicks[-1])
    listener.on_action_performed(None)


def _click_reject(chat: Chat) -> None:
    assert chat.clear_listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Reject")
    chat.world.record(chat.world.clicks[-1])
    send = chat.current_send
    if send is not None and send.stopped_at is None:
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    chat.clear_listener.on_action_performed(None)


def _click_change(chat: Chat) -> None:
    assert chat.stop_listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Change")
    chat.world.record(chat.world.clicks[-1])
    chat.stop_listener.on_action_performed(None)


def _click_stop_during_approval(chat: Chat) -> None:
    """Cancel the send while the approval card is up.

    The Stop button is relabelled Change for the card, so the person
    cancels through the same STOP_CLICKED path the send FSM already uses.
    """
    listener = chat.listener
    assert listener is not None
    chat.world.clicks.append(f"t={chat.world.sched.now:.3f} {chat.letter} Stop")
    chat.world.record(chat.world.clicks[-1])
    send = chat.current_send
    if send is not None and send.stopped_at is None and not chat.idle():
        send.stopped_at = chat.world.sched.now
        send.stopped_seq = chat.world.next_seq()
    listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))


def _wait_idle(chat: Chat) -> None:
    world = chat.world
    deadline = world.sched.now + _SEND_LIMIT_SEC
    while not chat.idle():
        listener = chat.listener
        if listener is not None and not listener.is_busy() and listener._approval_event is not None:
            raise AssertionError(f"chat {chat.letter} still has an approval card after the send ended\n{world.diagnostics()}")
        if world.sched.now >= deadline:
            extra = ""
            if listener is not None:
                extra = f" busy={listener.is_busy()} fsm={listener.sidebar_state.send.is_busy} turn={listener._turn!r} scope={listener._send_cancellation!r} approval={listener._approval_event!r} tool_loop={listener.sidebar_state.tool_loop!r}"
            raise AssertionError(f"chat {chat.letter} still busy after {_SEND_LIMIT_SEC}s{extra}\n{world.diagnostics()}")
        world.sched.sleep(_IDLE_POLL_SEC)
    send = chat.current_send
    if send is not None and send.ended_at is None:
        send.ended_at = world.sched.now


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


def _person(chat: Chat, *, allow_stop: bool, approval: bool) -> None:
    world = chat.world
    n_questions = 2 + world.sched.choose(2, f"{chat.letter}_n_questions")
    for q_idx in range(n_questions):
        pause = _PERSON_WAIT_SEC[world.sched.choose(len(_PERSON_WAIT_SEC), "person_pause")]
        if pause > 0.0:
            world.sched.sleep(pause)
        question = f"{chat.letter}-q{q_idx}"
        done = world.sched.threading_facade(passthrough=True).Event()

        def _send(q: str = question, flag: Any = done) -> None:
            _click_send(chat, q)
            flag.set()

        world.vcl.post_click(_send)  # type: ignore[union-attr]
        done.wait()
        if approval:
            while True:
                state = _wait_approval_or_idle(chat)
                if state == "idle":
                    break
                choice = world.sched.choose(4, "approval_choice")
                click_done = world.sched.threading_facade(passthrough=True).Event()

                def _approve(kind: int = choice, flag: Any = click_done) -> None:
                    if kind == 0:
                        _click_accept(chat)
                    elif kind == 1:
                        _click_reject(chat)
                    elif kind == 2:
                        _click_change(chat)
                    else:
                        _click_stop_during_approval(chat)
                    flag.set()

                world.vcl.post_click(_approve)  # type: ignore[union-attr]
                click_done.wait()
                if choice == 3:
                    break
        elif allow_stop:
            delay = _STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay")]
            action = world.sched.choose(6, "person_action")
            if action <= 2:
                world.sched.sleep(delay)
                click_done = world.sched.threading_facade(passthrough=True).Event()

                def _stop(flag: Any = click_done) -> None:
                    _click_stop(chat)
                    flag.set()

                world.vcl.post_click(_stop)  # type: ignore[union-attr]
                click_done.wait()
                if world.sched.choose(5, "stop_twice") == 0:
                    world.sched.sleep(_STOP_DELAY_SEC[world.sched.choose(len(_STOP_DELAY_SEC), "stop_delay2")])
                    click_done2 = world.sched.threading_facade(passthrough=True).Event()

                    def _stop2(flag: Any = click_done2) -> None:
                        _click_stop(chat)
                        flag.set()

                    world.vcl.post_click(_stop2)  # type: ignore[union-attr]
                    click_done2.wait()
            elif action == 3:
                world.sched.sleep(delay)
                click_done = world.sched.threading_facade(passthrough=True).Event()

                def _clear(flag: Any = click_done) -> None:
                    _click_clear(chat)
                    flag.set()

                world.vcl.post_click(_clear)  # type: ignore[union-attr]
                click_done.wait()
        _wait_idle(chat)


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


def _painted_text(chat: Chat) -> str:
    return chat.response.getText()


def check_world(world: ChatWorld) -> None:
    """Run the seven quiet-state checks. Failures include clicks, requests, edits, and rows."""

    def fail(msg: str) -> None:
        raise AssertionError(f"{msg}\n{world.diagnostics()}")

    if world.vcl is not None and world.vcl.errors:
        fail(f"exception reached LibreOffice: {world.vcl.errors[0]!r}")

    for send in world.sends:
        if send.ended_at is None:
            fail(f"send {send.send_id} on {send.chat.letter} never ended")
        if send.ended_at - send.started_at > _SEND_LIMIT_SEC + 1e-6:
            fail(f"send {send.send_id} on {send.chat.letter} took {send.ended_at - send.started_at:.3f}s")

    for chat in world.chats.values():
        listener = chat.listener
        assert listener is not None
        if not chat.idle():
            fail(f"chat {chat.letter} is not idle")
        send_model = listener.send_control.getModel()
        stop_model = listener.stop_control.getModel()
        clear_model = listener.clear_control.getModel()
        if stop_model.Enabled:
            fail(f"chat {chat.letter} Stop is still on")
        if send_model.Label in ("Accept", "Change", "Reject") or stop_model.Label in ("Accept", "Change", "Reject") or clear_model.Label in ("Accept", "Change", "Reject"):
            fail(f"chat {chat.letter} buttons still read {send_model.Label!r}/{stop_model.Label!r}/{clear_model.Label!r}")
        if listener._turn is not None:
            fail(f"chat {chat.letter} still has a turn")
        if listener._send_cancellation is not None:
            fail(f"chat {chat.letter} still has a send scope")
        if listener.sidebar_state.tool_loop is not None:
            fail(f"chat {chat.letter} still has tool loop state")
        if listener._approval_event is not None:
            fail(f"chat {chat.letter} still has an approval card")

        stored = _stored_text(chat)
        painted = _painted_text(chat)
        for send in chat.sends:
            if send.cleared:
                continue
            pieces = send.text_pieces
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
                missing = False
                for piece in pieces:
                    found = _find_piece(stored, piece) >= 0
                    if not found:
                        missing = True
                    elif missing:
                        fail(f"stopped send {send.send_id} stored {piece!r} after a dropped piece")
                    elif _count_piece(stored, piece) != 1:
                        fail(f"stopped send {send.send_id} stored piece {piece!r} more than once")
            for piece in pieces + send.thinking_pieces:
                if _count_piece(painted, piece) > 1:
                    fail(f"piece {piece!r} painted twice")

        questions = [msg for msg in chat.session.messages if isinstance(msg, dict) and msg.get("role") == "user"]
        asked = [send.question for send in chat.sends if not send.cleared]
        # Clear wipes history, so only questions after the last Clear remain.
        last_clear = -1
        for idx, send in enumerate(chat.sends):
            if send.cleared:
                last_clear = idx
        asked = [send.question for send in chat.sends[last_clear + 1 :] if not send.cleared]
        stored_qs = []
        for msg in questions:
            content = msg.get("content")
            if isinstance(content, str):
                stored_qs.append(content)
            elif isinstance(content, list):
                stored_qs.append("".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in content))
        if stored_qs != asked and not (not asked and not stored_qs):
            # Stop before the drain starts can end the send before the user row is stored.
            asked_kept = []
            stored_iter = iter(stored_qs)
            next_stored = next(stored_iter, None)
            for send in chat.sends[last_clear + 1 :]:
                if send.cleared:
                    continue
                if next_stored == send.question:
                    asked_kept.append(send.question)
                    next_stored = next(stored_iter, None)
                elif send.stopped_at is not None and not send.requests:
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
                later = messages[idx + 1 :]
                if not any(m.get("role") == "assistant" and not m.get(OPEN_TRANSCRIPT) for m in later):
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
            # open row means the turn never closed.
            if msg.get(OPEN_TRANSCRIPT) and idx == len(messages) - 1:
                fail("open transcript row still last at the end")

        for send in chat.sends:
            cancelled = send.stopped_at is not None or (send.scope is not None and send.scope.is_cancelled())
            if cancelled:
                continue
            for req in send.requests:
                roles = [m.get("role") for m in req if isinstance(m, dict)]
                for a, b in zip(roles, roles[1:]):
                    if a == "user" and b == "user":
                        fail("request has two user messages in a row")
                if roles and roles[-1] == "assistant":
                    fail("request ends with the assistant's own answer")

        stopped_ids = {send.send_id for send in chat.sends if send.stopped_at is not None}
        for edit in chat.doc.edits:
            send_id = edit["send_id"]
            if send_id is None:
                fail(f"edit {edit['text']!r} was not attributed to a send")
            if send_id in stopped_ids:
                send = next(s for s in chat.sends if s.send_id == send_id)
                if send.stopped_seq is not None and edit["started_seq"] > send.stopped_seq:
                    fail(f"edit {edit['text']!r} started after Stop for send {send_id}")

        others_stopped = False
        for other in world.chats.values():
            if other is chat:
                continue
            if any(send.stopped_at is not None for send in other.sends):
                others_stopped = True
        if others_stopped or any(send.stopped_at is None for send in chat.sends):
            if STOP_BANNER in stored and not any(send.stopped_at is not None for send in chat.sends):
                fail(f"chat {chat.letter} shows {STOP_BANNER!r} without being stopped")

    if world.scenario == "one_mcp":
        expected = [("mcp", idx) for idx in range(5)]
        if world.mcp_results != expected:
            fail(f"MCP calls returned {world.mcp_results!r}")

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
    if world.vcl is not None and (world.vcl.callbacks or world.vcl.clicks):
        fail("VCL still has callbacks or clicks")
    live = [thread.name for thread in world.sched._threads if not thread.done]
    if live:
        fail("worker still running: " + ", ".join(live))


@contextmanager
def world(seed: int, run: OrderRun, *, scenario: str = "one", line_trace: bool | None = None, fresh_context: bool | None = None) -> Generator[ChatWorld, None, None]:
    """Put the real sidebar on the scheduler with pretend LO, controls, document, and model."""
    use_line = (seed % 2 == 1) if line_trace is None else line_trace
    use_fresh = (seed % 4 == 0) if fresh_context is None else fresh_context
    approval = scenario == "approval"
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
    gc_was_enabled = gc.isenabled()
    drain_prev = set_drain_scheduler_override(None)
    patches = _patch_imports(approval)
    started = []

    _reset_chat_state()
    _HELD_BATCHERS.clear()
    # Collect cyclic leftovers from the previous run. Holding batchers keeps
    # their __del__ from running on a later callback of this run.
    gc.collect()
    gc.disable()
    log_disable = logging.root.manager.disable
    logging.disable(logging.ERROR)
    try:
        with Scheduler(choose, max_steps=80_000, max_virtual_sec=600.0, line_files=line_files, line_share=line_share, line_seed=seed) as sched:
            run.scheduler = sched
            _tag_background(sched)
            chat_world = ChatWorld(seed, run, scenario=scenario, line_trace=use_line, fresh_context=use_fresh, approval=approval)
            chat_world.sched = sched
            _ACTIVE_REGISTRY[0] = chat_world.registry
            run.record(f"config: scenario={scenario} line_trace={use_line} fresh_context={use_fresh} approval={approval}")

            with patched(sched, _PATCH_MODULES, passthrough_threading=True, patch_queue=True):
                tf = sched.threading_facade(passthrough=True)
                send_cancellation._AGENT_ACTIVE_LOCK = tf.Lock()
                async_drain_guard._drain_lock = tf.Lock()
                llm_lanes._LLM_REQUEST_LOCK = tf.Lock()
                llm_lanes._GRAMMAR_INFLIGHT_CV = tf.Condition(tf.Lock())
                main.__init__(None)
                MainThread.install(Policy.production, designated=None, poke=None)

                for item in patches:
                    started.append(item.start())
                try:
                    vcl = FakeVclLoop(chat_world)
                    chat_world.vcl = vcl
                    ctx = FakeContext(vcl)
                    main.set_context(ctx)

                    letters = ("A", "B") if scenario in ("two", "two_calm") else ("A",)
                    for letter in letters:
                        _build_chat(chat_world, letter, ctx)

                    def driver() -> None:
                        vcl_handle = sched.spawn(vcl.pump, "vcl")
                        people = []
                        if scenario == "two":
                            people.append(sched.spawn(lambda: _person(chat_world.chats["A"], allow_stop=True, approval=False), "person-A"))
                            people.append(sched.spawn(lambda: _person(chat_world.chats["B"], allow_stop=True, approval=False), "person-B"))
                        elif scenario == "two_calm":
                            people.append(sched.spawn(lambda: _person(chat_world.chats["A"], allow_stop=False, approval=False), "person-A"))
                            people.append(sched.spawn(lambda: _person(chat_world.chats["B"], allow_stop=True, approval=False), "person-B"))
                        elif scenario == "approval":
                            people.append(sched.spawn(lambda: _person(chat_world.chats["A"], allow_stop=True, approval=True), "person-A"))
                        else:
                            people.append(sched.spawn(lambda: _person(chat_world.chats["A"], allow_stop=True, approval=False), "person-A"))
                        mcp_handle = sched.spawn(lambda: _mcp_worker(chat_world), "mcp") if scenario == "one_mcp" else None
                        for handle in people:
                            handle.join()
                        if mcp_handle is not None:
                            mcp_handle.join()
                        vcl.close()
                        vcl_handle.join()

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


def run_chat_order(run: OrderRun, scenario: str) -> list[tuple[float, str, str]]:
    """Run one scenario for *run.seed* and check the quiet state."""
    with world(run.seed, run, scenario=scenario) as chat_world:
        check_world(chat_world)
        return list(chat_world.sched.trace)
