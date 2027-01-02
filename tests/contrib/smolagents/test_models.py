# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for plugin.contrib.smolagents.models."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest


def test_get_tool_json_schema_normalizes_nullable_scalars():
    """Verify smolagents get_tool_json_schema normalizes optional parameters to ['type', 'null']."""
    from plugin.contrib.smolagents.models import get_tool_json_schema
    from plugin.contrib.smolagents.tools import Tool

    class DummyImageTool(Tool):
        name = "image_generate"
        description = "Generate an image"
        inputs = {
            "prompt": {"type": "string", "description": "The prompt", "nullable": False},
            "source_image": {"type": "string", "description": "Optional image", "nullable": True},
        }
        output_type = "string"
        skip_forward_signature_validation = True

        def forward(self, prompt: str, source_image: str | None = None) -> str:
            return "done"

    schema = get_tool_json_schema(DummyImageTool())
    fn = schema["function"]
    params = fn["parameters"]
    assert params["type"] == "object"
    assert params["required"] == ["prompt"]
    assert params["properties"]["prompt"]["type"] == "string"
    assert params["properties"]["source_image"]["type"] == ["string", "null"]
    assert "nullable" not in params["properties"]["source_image"]


def test_from_dict_tool_call_without_id_does_not_raise():
    from plugin.contrib.smolagents.models import ChatMessage

    msg = ChatMessage.from_dict(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"type": "function", "function": {"name": "echo", "arguments": "{}"}}],
        }
    )
    assert msg.tool_calls is not None
    assert len(msg.tool_calls) == 1
    assert msg.tool_calls[0].function.name == "echo"
    assert msg.tool_calls[0].id == ""


def test_tool_call_observation_json_for_dict_and_list():
    from plugin.contrib.smolagents.agents import ToolCallingAgent, ToolOutput
    from plugin.contrib.smolagents.memory import ActionStep
    from plugin.contrib.smolagents.models import (
        ChatMessage,
        ChatMessageToolCall,
        ChatMessageToolCallFunction,
        MessageRole,
    )
    from plugin.contrib.smolagents.tools import Tool

    results: dict[str, Any] = {}

    class CustomTool(Tool):
        name = "custom_tool"
        description = "custom"
        inputs = {"key": {"type": "string", "description": "k", "nullable": False}}
        output_type = "any"
        skip_forward_signature_validation = True

        def forward(self, key: str) -> Any:
            return results.get(key)

    tool = CustomTool()
    agent = ToolCallingAgent(tools=[tool], model=MagicMock(), final_answer_tool_name="final_answer")

    def run_call(call_id: str, key_arg: str) -> ToolOutput:
        tc = ChatMessageToolCall(
            function=ChatMessageToolCallFunction(name="custom_tool", arguments={"key": key_arg}),
            id=call_id,
            type="function",
        )
        msg = ChatMessage(role=MessageRole.ASSISTANT, tool_calls=[tc])
        outputs = list(agent.process_tool_calls(msg, ActionStep(step_number=1, timing=MagicMock())))
        tool_outs = [o for o in outputs if isinstance(o, ToolOutput)]
        return tool_outs[0]

    # Dict -> JSON
    dict_val = {"status": "ok", "items": [1, 2]}
    results["d"] = dict_val
    out_dict = run_call("c1", "d")
    assert out_dict.observation == '{"status": "ok", "items": [1, 2]}'
    assert out_dict.output == dict_val

    # List -> JSON
    list_val = ["apple", "banana"]
    results["l"] = list_val
    out_list = run_call("c2", "l")
    assert out_list.observation == '["apple", "banana"]'
    assert out_list.output == list_val

    # bool True -> str "True" (not lowercase true)
    results["b"] = True
    out_bool = run_call("c3", "b")
    assert out_bool.observation == "True"
    assert out_bool.output is True

    # None -> str "None"
    results["n"] = None
    out_none = run_call("c4", "n")
    assert out_none.observation == "None"
    assert out_none.output is None


@pytest.mark.parametrize(
    ("raw_args", "expected"),
    [
        ('{"answer": "line 1\nline 2"}', {"answer": "line 1\nline 2"}),
        ('{"answer": "a\tb\rc"}', {"answer": "a\tb\rc"}),
        ('{"answer": "line 1\nline 2', '{"answer": "line 1\nline 2'),
        ('{"answer": "line 1\nline 2"', '{"answer": "line 1\nline 2"'),
        ('{"answer": "ok",}', '{"answer": "ok",}'),
    ],
)
def test_parse_json_if_needed_control_chars_and_cutoff(raw_args: str, expected: dict[str, str] | str):
    from plugin.contrib.smolagents.models import parse_json_if_needed

    assert parse_json_if_needed(raw_args) == expected


def test_final_answer_accepts_literal_newline_and_rejects_cutoff():
    from plugin.chatbot.tool_loop_state import TOOL_CALL_CUT_OFF_MESSAGE
    from plugin.contrib.smolagents.agents import ActionOutput, ToolCallingAgent
    from plugin.contrib.smolagents.default_tools import FinalAnswerTool
    from plugin.contrib.smolagents.memory import ActionStep
    from plugin.contrib.smolagents.models import ChatMessage
    from plugin.contrib.smolagents.utils import AgentToolExecutionError

    def make_agent(raw_args: str, finish_reason: str) -> ToolCallingAgent:
        model = MagicMock()
        model.generate.return_value = ChatMessage.from_dict(
            {
                "role": "assistant",
                "content": None,
                "finish_reason": finish_reason,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "final_answer", "arguments": raw_args},
                    }
                ],
            }
        )
        return ToolCallingAgent(tools=[FinalAnswerTool()], model=model, final_answer_tool_name="final_answer")

    ok_agent = make_agent('{"answer": "line 1\nline 2"}', "tool_calls")
    outputs = list(ok_agent._step_stream(ActionStep(step_number=1, timing=MagicMock())))
    final_outputs = [o for o in outputs if isinstance(o, ActionOutput) and o.is_final_answer]
    assert len(final_outputs) == 1
    assert final_outputs[0].output == "line 1\nline 2"

    cut_tool_calls_agent = make_agent('{"answer": "line 1\nline 2', "tool_calls")
    with pytest.raises(AgentToolExecutionError) as exc_info:
        list(cut_tool_calls_agent._step_stream(ActionStep(step_number=1, timing=MagicMock())))
    assert "did not run because its arguments aren't valid JSON" in str(exc_info.value)

    cut_length_agent = make_agent('{"answer": "line 1\nline 2', "length")
    with pytest.raises(AgentToolExecutionError) as exc_info:
        list(cut_length_agent._step_stream(ActionStep(step_number=1, timing=MagicMock())))
    assert TOOL_CALL_CUT_OFF_MESSAGE in str(exc_info.value)


def test_parse_tool_calls_and_text_helper_accept_literal_newline():
    from plugin.contrib.smolagents.models import ChatMessage, MessageRole, Model, get_tool_call_from_text

    tc = get_tool_call_from_text(
        '{"name": "final_answer", "arguments": "{\\"answer\\": \\"line 1\nline 2\\"}"}',
        "name",
        "arguments",
    )
    assert tc.function.arguments == {"answer": "line 1\nline 2"}

    msg = ChatMessage(role=MessageRole.ASSISTANT, content=None, tool_calls=[tc])
    tc.function.arguments = '{"answer": "a\nb"}'
    parsed = Model.parse_tool_calls(MagicMock(tool_name_key="name", tool_arguments_key="arguments"), msg)
    assert parsed.tool_calls is not None
    assert parsed.tool_calls[0].function.arguments == {"answer": "a\nb"}
