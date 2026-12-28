# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for plugin.contrib.smolagents.agents."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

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
    outputs = list(agent.process_tool_calls(msg, ActionStep(step_number=1, timing=MagicMock())))
    tool_outs = [item for item in outputs if isinstance(item, ToolOutput)]
    assert tool.seen == ["first", "second"]
    assert [item.output for item in tool_outs] == ["first", "second"]
    assert tool_outs[0].id != tool_outs[1].id


def test_provide_final_answer_error_is_plain_text() -> None:
    model = MagicMock()
    model.generate.side_effect = RuntimeError("boom")
    agent = ToolCallingAgent(tools=[], model=model, verbosity_level=LogLevel.OFF)
    message: Any = agent.provide_final_answer("task")
    assert isinstance(message.content, str)
    assert "Error in generating final LLM output" in message.content
