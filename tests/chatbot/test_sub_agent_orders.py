# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random model-and-tool orders of ``run_smol_side_turn``.

Each seed runs one real sub-agent turn with a pretend ``LlmClient`` and three
``ToolBase`` tools that succeed or misbehave. Stop lands inside a model or
tool call on half of the orders.
"""

from __future__ import annotations

import json
import logging
import random
from typing import Any
from unittest.mock import patch

import pytest

from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_BRAINSTORMING, CHAT_MODE_LIBRARIAN, CHAT_MODE_PPT_MASTER, CHAT_MODE_WRITING_PLAN, SidebarMode, require_sidebar_mode
from plugin.chatbot import smol_agent
from plugin.chatbot.smol_agent import SmolAgentExecutor, StepConsoleLogger
from plugin.contrib.smolagents.monitoring import LogLevel
from plugin.framework.errors import NetworkError
from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.tool import ToolBase, ToolContext
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders

_DEFAULT_ORDERS = 100
_MAX_TOOL_ROUNDS = 6
_TOOL_NAMES = ("look", "edit", "fetch")
_SIDE_MODES: tuple[SidebarMode | None, ...] = (None, require_sidebar_mode(CHAT_MODE_BRAINSTORMING), require_sidebar_mode(CHAT_MODE_WRITING_PLAN), require_sidebar_mode(CHAT_MODE_PPT_MASTER), require_sidebar_mode(CHAT_MODE_LIBRARIAN))
_EXAMPLES_FOR_MODE = {None: "deep_research", CHAT_MODE_BRAINSTORMING: "brainstorming", CHAT_MODE_WRITING_PLAN: "writing_plan", CHAT_MODE_PPT_MASTER: "ppt-master", CHAT_MODE_LIBRARIAN: "librarian"}
_MODEL_KINDS = ("one_tool", "two_tools", "reply", "reply_leave", "plain", "nothing", "network", "unknown_tool", "no_name", "cutoff_json", "empty_args", "list_args", "dup_id", "json_block", "length")
_LAST_KINDS = ("text", "nothing", "error")
_TOOL_FAILS = ("raise", "error_dict", "none", "string", "odd_dict")


class _QuietLogger(StepConsoleLogger):
    """Drop the per-step console dump so 100 orders stay inside the time budget."""

    def __init__(self) -> None:
        super().__init__()
        self.level = LogLevel.OFF


class _Doc:
    """Stand-in document that ``edit`` writes into."""

    def __init__(self) -> None:
        self.edits: list[str] = []


class _OrderState:
    """Shared counters for one seeded turn: model asks, tool runs, and Stop."""

    def __init__(self, rng: random.Random, cancel: SendCancellation, stop_at: int | None) -> None:
        self.rng = rng
        self.cancel = cancel
        self.stop_at = stop_at
        self.call_n = 0
        self.stopped_at: int | None = None
        self.model_asks = 0
        self.model_asks_after_stop = 0
        self.tool_runs_after_stop = 0
        self.last_kind: str | None = None
        self.last_reply: str | None = None
        self.doc = _Doc()

    def begin_call(self) -> None:
        self.call_n += 1
        if self.stop_at is not None and self.call_n == self.stop_at and self.stopped_at is None:
            self.cancel.cancel()
            self.stopped_at = self.call_n

    def note_tool(self) -> None:
        if self.stopped_at is not None and self.call_n > self.stopped_at:
            self.tool_runs_after_stop += 1


class _LookTool(ToolBase):
    name = "look"
    description = "Read a short note."
    parameters = {"type": "object", "properties": {"q": {"type": "string"}}}
    is_mutation = False

    def __init__(self, state: _OrderState) -> None:
        self._state = state

    def execute(self, ctx: ToolContext, **kwargs: Any) -> Any:
        del ctx
        return _tool_outcome(self._state, "look", kwargs.get("q", ""))


class _EditTool(ToolBase):
    name = "edit"
    description = "Change the document."
    parameters = {"type": "object", "properties": {"text": {"type": "string"}}}
    is_mutation = True

    def __init__(self, state: _OrderState) -> None:
        self._state = state

    def execute(self, ctx: ToolContext, **kwargs: Any) -> Any:
        del ctx
        text = str(kwargs.get("text", "edit"))
        self._state.doc.edits.append(text)
        return _tool_outcome(self._state, "edit", text)


class _FetchTool(ToolBase):
    name = "fetch"
    description = "Fetch a remote note."
    parameters = {"type": "object", "properties": {"url": {"type": "string"}}}
    is_mutation = False

    def __init__(self, state: _OrderState) -> None:
        self._state = state

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> Any:
        del ctx
        return _tool_outcome(self._state, "fetch", kwargs.get("url", ""))


def _tool_outcome(state: _OrderState, name: str, detail: Any) -> Any:
    state.begin_call()
    state.note_tool()
    if state.rng.random() < 0.5:
        return {"status": "ok", "result": f"{name}:{detail}"}
    kind = state.rng.choice(_TOOL_FAILS)
    if kind == "raise":
        raise RuntimeError(f"{name} failed")
    if kind == "error_dict":
        return {"status": "error", "message": f"{name} refused"}
    if kind == "none":
        return None
    if kind == "string":
        return f"{name} as text"
    return {"status": "ok", "blob": b"bytes", "tags": {"a", "b"}}


def _tool_call(call_id: str, name: str | None, arguments: Any) -> dict[str, Any]:
    function: dict[str, Any] = {"arguments": arguments}
    if name is not None:
        function["name"] = name
    return {"id": call_id, "type": "function", "function": function}


def _reply_args(mode: SidebarMode | None, rng: random.Random, *, leave: bool) -> tuple[str, dict[str, Any]]:
    answer = f"answer-{rng.randrange(1000)}"
    args: dict[str, Any] = {"answer": answer}
    if leave and mode is not None and mode.leave_flag:
        args[mode.leave_flag] = True
    return answer, args


class _FakeLlmClient:
    """Stand-in for ``LlmClient``: each request is one seeded misbehaviour."""

    def __init__(self, config: dict[str, Any], ctx: Any, cancel: SendCancellation | None = None, **_kwargs: Any) -> None:
        del ctx
        self.config = config
        self._cancel = cancel
        self.state: _OrderState | None = None
        self.mode: SidebarMode | None = None

    def request_with_tools(self, messages: list[Any], max_tokens: int = 512, tools: Any = None, **_kwargs: Any) -> dict[str, Any]:
        del messages, max_tokens
        state = self.state
        assert state is not None
        state.begin_call()
        state.model_asks += 1
        if state.stopped_at is not None and state.call_n > state.stopped_at:
            state.model_asks_after_stop += 1
        if not tools:
            return _last_answer(state)
        return _model_turn(state, self.mode)


def _last_answer(state: _OrderState) -> dict[str, Any]:
    kind = state.rng.choice(_LAST_KINDS)
    state.last_kind = kind
    state.last_reply = None
    if kind == "error":
        raise NetworkError("last answer failed")
    if kind == "nothing":
        return {"content": "", "tool_calls": None, "finish_reason": "stop", "usage": {}}
    text = f"final-{state.rng.randrange(1000)}"
    return {"content": text, "tool_calls": None, "finish_reason": "stop", "usage": {}}


def _model_turn(state: _OrderState, mode: SidebarMode | None) -> dict[str, Any]:
    kind = state.rng.choice(_MODEL_KINDS)
    state.last_kind = kind
    state.last_reply = None
    rng = state.rng
    call_id = f"c{state.model_asks}"
    if kind == "network":
        raise NetworkError("model failed")
    if kind == "nothing":
        return {"content": "", "tool_calls": None, "finish_reason": "stop", "usage": {}}
    if kind == "plain":
        return {"content": f"plain-{rng.randrange(1000)}", "tool_calls": None, "finish_reason": "stop", "usage": {}}
    if kind == "length":
        return {"content": f"cut-{rng.randrange(1000)}", "tool_calls": None, "finish_reason": "length", "usage": {}}
    if kind == "json_block":
        name = rng.choice(_TOOL_NAMES)
        blob = json.dumps({"name": name, "arguments": {"q": "from-text", "text": "from-text", "url": "from-text"}})
        return {"content": f"```json\n{blob}\n```", "tool_calls": None, "finish_reason": "stop", "usage": {}}
    if kind == "reply" or kind == "reply_leave":
        answer, args = _reply_args(mode, rng, leave=(kind == "reply_leave"))
        state.last_reply = answer
        return {"content": "", "tool_calls": [_tool_call(call_id, "reply_to_user", json.dumps(args))], "finish_reason": "tool_calls", "usage": {}}
    if kind == "one_tool":
        name = rng.choice(_TOOL_NAMES)
        return {"content": "", "tool_calls": [_tool_call(call_id, name, json.dumps(_args_for(name, rng)))], "finish_reason": "tool_calls", "usage": {}}
    if kind == "two_tools":
        first = rng.choice(_TOOL_NAMES)
        second = rng.choice(_TOOL_NAMES)
        return {"content": "", "tool_calls": [_tool_call(f"{call_id}a", first, json.dumps(_args_for(first, rng))), _tool_call(f"{call_id}b", second, json.dumps(_args_for(second, rng)))], "finish_reason": "tool_calls", "usage": {}}
    if kind == "unknown_tool":
        return {"content": "", "tool_calls": [_tool_call(call_id, "not_a_tool", "{}")], "finish_reason": "tool_calls", "usage": {}}
    if kind == "no_name":
        return {"content": "", "tool_calls": [_tool_call(call_id, None, "{}")], "finish_reason": "tool_calls", "usage": {}}
    if kind == "cutoff_json":
        name = rng.choice(_TOOL_NAMES)
        return {"content": "", "tool_calls": [_tool_call(call_id, name, '{"q": "cut')], "finish_reason": "tool_calls", "usage": {}}
    if kind == "empty_args":
        name = rng.choice(_TOOL_NAMES)
        return {"content": "", "tool_calls": [_tool_call(call_id, name, "")], "finish_reason": "tool_calls", "usage": {}}
    if kind == "list_args":
        name = rng.choice(_TOOL_NAMES)
        return {"content": "", "tool_calls": [_tool_call(call_id, name, json.dumps(["x"]))], "finish_reason": "tool_calls", "usage": {}}
    # two calls with one id
    first = rng.choice(_TOOL_NAMES)
    second = rng.choice(_TOOL_NAMES)
    return {"content": "", "tool_calls": [_tool_call(call_id, first, json.dumps(_args_for(first, rng))), _tool_call(call_id, second, json.dumps(_args_for(second, rng)))], "finish_reason": "tool_calls", "usage": {}}


def _args_for(name: str, rng: random.Random) -> dict[str, str]:
    token = f"v{rng.randrange(100)}"
    if name == "look":
        return {"q": token}
    if name == "edit":
        return {"text": token}
    return {"url": token}


def _examples_key(mode: SidebarMode | None) -> str:
    if mode is None:
        return _EXAMPLES_FOR_MODE[None]
    return _EXAMPLES_FOR_MODE[mode.key]


def run_sub_agent_order(run: OrderRun) -> dict[str, Any]:
    """Run one seeded ``run_smol_side_turn`` and apply the five checks."""
    rng = random.Random(run.seed)
    mode = rng.choice(_SIDE_MODES)
    cancel = SendCancellation()
    stop_at = rng.randint(1, 7) if rng.random() < 0.5 else None
    state = _OrderState(rng, cancel, stop_at)
    ctx = ToolContext(doc=state.doc, ctx=None, doc_type="writer", services=None, caller="chatbot", send_cancellation=cancel)
    tools: list[ToolBase] = [_LookTool(state), _EditTool(state), _FetchTool(state)]

    run.record(f"mode={None if mode is None else mode.key} stop_at={stop_at}")
    logging.disable(logging.CRITICAL)
    try:
        out = _run_turn(ctx, tools, mode, state)
    finally:
        logging.disable(logging.NOTSET)

    run.record(f"status={out.get('status') if isinstance(out, dict) else type(out).__name__} asks={state.model_asks} last={state.last_kind}")
    _check_order(out, state)
    return out


def _run_turn(ctx: ToolContext, tools: list[ToolBase], mode: SidebarMode | None, state: _OrderState) -> Any:
    librarian = mode is not None and mode.key == CHAT_MODE_LIBRARIAN

    def _client(config: dict[str, Any], uno_ctx: Any, cancel: SendCancellation | None = None, **kwargs: Any) -> _FakeLlmClient:
        client = _FakeLlmClient(config, uno_ctx, cancel=cancel, **kwargs)
        client.state = state
        client.mode = mode
        return client

    def _config(key: str) -> Any:
        if key == "chatbot.max_tool_rounds":
            return _MAX_TOOL_ROUNDS
        if key == "chat_max_tokens":
            return 256
        raise AssertionError(key)

    with patch("plugin.chatbot.smol_agent.LlmClient", side_effect=_client), patch("plugin.chatbot.smol_agent.get_api_config", return_value={"model": "test/local"}), patch("plugin.chatbot.smol_agent.get_config", side_effect=_config), patch("plugin.chatbot.smol_agent.StepConsoleLogger", _QuietLogger):
        try:
            out = smol_agent.run_smol_side_turn(
                ctx,
                query="do the task",
                history_text="earlier",
                tools=tools,
                instructions="Use the tools, then reply.",
                examples_key=_examples_key(mode),
                mode=mode,
                status_message="Working...",
                stop_message="Stopped by user.",
                error_prefix="Sub-agent failed",
                collector_safe=not librarian,
                inputs_style="librarian" if librarian else "specialized",
            )
        except Exception as exc:
            raise AssertionError(f"turn raised {type(exc).__name__}: {exc}") from exc
    return out


def _check_order(out: Any, state: _OrderState) -> None:
    # 1. The turn comes back, never raises, and gives a dict with a status.
    assert isinstance(out, dict), f"turn returned {type(out).__name__}"
    assert "status" in out, f"turn dict has no status: {out!r}"

    stopped = state.stopped_at is not None
    answer_already = stopped and state.last_reply is not None and out.get("status") != "error" and str(out.get("result") or "") == state.last_reply

    # 2. After Stop no tool runs, the model isn't asked again, and the code is USER_STOPPED,
    # unless the answer was already there.
    if stopped:
        assert state.tool_runs_after_stop == 0, "tool ran after Stop"
        assert state.model_asks_after_stop == 0, "model was asked again after Stop"
        if not answer_already:
            assert out.get("code") == "USER_STOPPED", f"Stop returned {out!r}"

    # 3. When the last model message was reply_to_user, its answer is the result, unchanged.
    if state.last_reply is not None and out.get("status") != "error":
        if state.last_reply.strip():
            assert out.get("result") == state.last_reply, f"reply {state.last_reply!r} became {out!r}"
        else:
            assert isinstance(out.get("result"), str) and str(out.get("result")).strip()

    # 4. An error has a message, and a result that isn't an error has text.
    if out.get("status") == "error":
        assert isinstance(out.get("message"), str) and out["message"].strip(), f"error has no message: {out!r}"
    else:
        text = out.get("result")
        assert isinstance(text, str) and text.strip(), f"non-error has no text: {out!r}"

    # 5. The model is asked at most 8 times.
    assert state.model_asks <= 8, f"model asked {state.model_asks} times"


def _run_orders(orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(run_sub_agent_order, orders, respect_env=respect_env, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, replay=".venv/bin/python -m pytest tests/chatbot/test_sub_agent_orders.py::test_sub_agent_orders")


def test_sub_agent_orders() -> None:
    _run_orders(_DEFAULT_ORDERS, respect_env=True)


def test_planted_abort_if_stopped_never_stops() -> None:
    with planted(SmolAgentExecutor, "_abort_if_stopped", '    if is_cancelled(self.ctx.send_cancellation):\n        agent.interrupt()\n        raise ToolExecutionError("Task stopped by user.", code="USER_STOPPED")', "    return"):
        with pytest.raises(OrderFailure, match="after Stop|USER_STOPPED|asked again|Stop returned"):
            _run_orders(10)


def test_planted_empty_last_answer_passed_as_ok() -> None:
    with planted(smol_agent, "run_smol_side_turn", "        return make_tool_error(no_answer)", '        return {"status": "ok", "result": "" if res is None else str(res)}'):
        with pytest.raises(OrderFailure, match="no text"):
            # Empty last answers first fail at seed 249.
            _run_orders((249,))
