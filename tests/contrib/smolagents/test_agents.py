# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for plugin.contrib.smolagents.agents."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.contrib.smolagents.agents import ToolCallingAgent, ToolOutput
from plugin.contrib.smolagents.memory import ActionStep
from plugin.contrib.smolagents.models import (
    ChatMessage,
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
)
from plugin.contrib.smolagents.monitoring import LogLevel
from plugin.contrib.smolagents.tools import Tool


class _EchoTool(Tool):
    name = "echo"
    description = "Echo a value."
    inputs = {"text": {"type": "string", "description": "Text"}}
    output_type = "string"

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def forward(self, text: str) -> str:
        self.seen.append(text)
        return text


def test_duplicate_tool_call_ids_both_run() -> None:
    tool = _EchoTool()
    agent = ToolCallingAgent(tools=[tool], model=MagicMock(), verbosity_level=LogLevel.OFF)
    msg = ChatMessage(
        role=MessageRole.ASSISTANT,
        tool_calls=[
            ChatMessageToolCall(
                function=ChatMessageToolCallFunction(name="echo", arguments={"text": "first"}),
                id="same",
                type="function",
            ),
            ChatMessageToolCall(
                function=ChatMessageToolCallFunction(name="echo", arguments={"text": "second"}),
                id="same",
                type="function",
            ),
        ],
    )
    step = ActionStep(step_number=1, timing=MagicMock())
    outputs = list(agent.process_tool_calls(msg, step))
    tool_outs = [item for item in outputs if isinstance(item, ToolOutput)]
    assert tool.seen == ["first", "second"]
    assert [item.output for item in tool_outs] == ["first", "second"]
    assert tool_outs[0].id != tool_outs[1].id
    assert step.tool_calls is not None
    assert [call.arguments for call in step.tool_calls] == [{"text": "first"}, {"text": "second"}]
    assert step.observations is not None
    assert step.observations.index("first") < step.observations.index("second")


def test_none_tool_call_id_still_runs() -> None:
    tool = _EchoTool()
    agent = ToolCallingAgent(tools=[tool], model=MagicMock(), verbosity_level=LogLevel.OFF)
    msg = ChatMessage(
        role=MessageRole.ASSISTANT,
        tool_calls=[
            ChatMessageToolCall(
                function=ChatMessageToolCallFunction(name="echo", arguments={"text": "ok"}),
                id=None,  # type: ignore[arg-type]
                type="function",
            ),
        ],
    )
    outputs = list(agent.process_tool_calls(msg, ActionStep(step_number=1, timing=MagicMock())))
    tool_outs = [item for item in outputs if isinstance(item, ToolOutput)]
    assert tool.seen == ["ok"]
    assert [item.output for item in tool_outs] == ["ok"]
    assert isinstance(tool_outs[0].id, str) and tool_outs[0].id.strip()


@pytest.mark.parametrize("raw_args", ['{"text": "Hello wor', '\n{"text": "Hello wor'])
def test_execute_tool_call_refuses_leftover_json_arguments(raw_args: str) -> None:
    from plugin.contrib.smolagents.utils import AgentToolExecutionError

    tool = _EchoTool()
    agent = ToolCallingAgent(tools=[tool], model=MagicMock(), verbosity_level=LogLevel.OFF)
    with pytest.raises(AgentToolExecutionError) as exc_info:
        agent.execute_tool_call("echo", raw_args)
    assert str(exc_info.value) == "Tool 'echo' did not run because its arguments aren't valid JSON."
    assert tool.seen == []


def test_provide_final_answer_error_is_plain_text() -> None:
    model = MagicMock()
    model.generate.side_effect = RuntimeError("boom")
    agent = ToolCallingAgent(tools=[], model=model, verbosity_level=LogLevel.OFF)
    message: Any = agent.provide_final_answer("task")
    assert isinstance(message.content, str)
    assert "Error in generating final LLM output" in message.content
