# WriterAgent - smolagents tool-call text parsing tests

from plugin.contrib.smolagents.memory import ActionStep, ToolCall
from plugin.contrib.smolagents.models import MessageRole, get_tool_call_from_text
from plugin.contrib.smolagents.monitoring import Timing
from plugin.contrib.smolagents.utils import (
    content_looks_like_tool_call,
    coerce_final_answer_value,
    parse_json_blob,
    try_parse_implicit_final_answer_tool_call,
)
import pytest

USER_LOG_SNIPPET = (
    "Calling tools:\n"
    "[{'id': 'call_019e8619a1967b11b7fccbbf', 'type': 'function', "
    "'function': {'name': 'web_search', 'arguments': {'query': "
    "'Cottage Inn Pizza Madison Heights Michigan 505 W Eleven Mile Rd phone number reviews'}}}]"
)


def test_parse_json_blob_python_repr_calling_tools_prefix():
    data, prefix = parse_json_blob(USER_LOG_SNIPPET)
    assert prefix.startswith("Calling tools:")
    assert data["function"]["name"] == "web_search"
    assert "Cottage Inn Pizza" in data["function"]["arguments"]["query"]


def test_get_tool_call_from_text_openai_nested_python_repr():
    tc = get_tool_call_from_text(USER_LOG_SNIPPET, "name", "arguments")
    assert tc.function.name == "web_search"
    assert tc.function.arguments == {
        "query": "Cottage Inn Pizza Madison Heights Michigan 505 W Eleven Mile Rd phone number reviews"
    }


def test_get_tool_call_from_text_standard_action_json():
    text = 'Action:\n{"name": "web_search", "arguments": "Population Shanghai"}'
    tc = get_tool_call_from_text(text, "name", "arguments")
    assert tc.function.name == "web_search"
    assert tc.function.arguments == "Population Shanghai"


def test_get_tool_call_from_text_openai_nested_double_quoted_json():
    text = (
        '{"id": "call_1", "type": "function", '
        '"function": {"name": "web_search", "arguments": {"query": "test"}}}'
    )
    tc = get_tool_call_from_text(text, "name", "arguments")
    assert tc.function.name == "web_search"
    assert tc.function.arguments == {"query": "test"}


def test_content_looks_like_tool_call_for_mimicked_output():
    known = {"web_search", "final_answer", "visit_webpage"}
    assert content_looks_like_tool_call(USER_LOG_SNIPPET, known_tool_names=known)


def test_content_looks_like_tool_call_false_for_plain_answer():
    known = {"web_search", "final_answer"}
    assert not content_looks_like_tool_call("Shanghai has the larger population.", known_tool_names=known)


def test_coerce_final_answer_value_joins_html_array():
    assert coerce_final_answer_value(["<p>a</p>", "<p>b</p>"]) == "<p>a</p>\n<p>b</p>"


def test_try_parse_implicit_final_answer_mercury_style_blob():
    text = '{"answer": ["<h1>Title</h1>", "<p>Body with \\\\(4.3\\\\) stars.</p>"]}'
    tc = try_parse_implicit_final_answer_tool_call(text, "final_answer")
    assert tc is not None
    assert tc.function.name == "final_answer"
    assert tc.function.arguments == {
        "answer": "<h1>Title</h1>\n<p>Body with \\(4.3\\) stars.</p>"
    }


@pytest.mark.parametrize(
    "value",
    [
        pytest.param('{"name": "web_search", "arguments": {"query": "pizza"}}', id="test_try_parse_implicit_final_answer_none_for_web_search_shape"),
        pytest.param('{"name": "final_answer", "arguments": "Done."}', id="test_try_parse_implicit_final_answer_none_for_proper_tool_call"),
    ],
)
def test_try_parse_implicit_final_answer_none_for_web_search_shape(value):
    text = value
    assert try_parse_implicit_final_answer_tool_call(text, "final_answer") is None

def test_content_looks_like_tool_call_false_for_answer_only_json():
    known = {"web_search", "final_answer"}
    blob = '{"answer": ["<p>hi</p>"]}'
    assert not content_looks_like_tool_call(blob, known_tool_names=known)


def test_action_step_to_messages_uses_action_json_not_calling_tools_repr():
    step = ActionStep(
        step_number=1,
        timing=Timing(start_time=0.0),
        tool_calls=[
            ToolCall(
                name="web_search",
                arguments={"query": "Population Shanghai"},
                id="call_1",
            )
        ],
    )
    messages = step.to_messages()
    tool_msg = next(m for m in messages if m.role == MessageRole.TOOL_CALL)
    text = tool_msg.content[0]["text"]
    assert text.startswith("Action:\n")
    assert "Calling tools:" not in text
    assert '"name": "web_search"' in text
    assert "Population Shanghai" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            # Leading U+5CA8 ("岨") stray token before Gemini's leaked call:default_api syntax.
            "岨call:default_api:web_search{queries:null,query:Liberty Pizza Berlin Potsdamer Strasse deep dish,recency:null}",
            True,
        ),
        ("call:default_api:visit_webpage{url:https://example.com}", True),
        ("default_api.web_search(query='pizza')", True),
        ("print(default_api.web_search(query='pizza'))", True),
        ("call:web_search{query:pizza}", True),
        ("<|call|>call:default_api:web_search{query:pizza}", True),
        ("call:unknown_tool{query:pizza}", False),
        ("recall:default_api:web_search{query:pizza}", False),
        ("To call a function with the Gemini API, use default_api.get_weather(location='Paris').", False),
        ("- default_api.get_weather(location='Paris')", False),
        ("Liberty Pizza Berlin serves deep dish on Potsdamer Strasse. Call: 030-5551234.", False),
    ],
)
def test_content_looks_like_tool_call_leaked_gemini_syntax(text: str, expected: bool):
    known = {"web_search", "visit_webpage", "read_page", "find_in_page", "final_answer"}
    assert content_looks_like_tool_call(text, known_tool_names=known) is expected


def test_tool_calling_agent_retries_on_leaked_gemini_tool_call_text():
    from plugin.contrib.smolagents.agents import ToolCallingAgent
    from plugin.contrib.smolagents.models import (
        ChatMessage,
        ChatMessageToolCall,
        ChatMessageToolCallFunction,
        Model,
    )
    from plugin.contrib.smolagents.monitoring import LogLevel
    from plugin.contrib.smolagents.utils import AgentParsingError

    # Leading U+5CA8 ("岨") stray token emitted before Gemini's raw function-call text.
    leaked = "岨call:default_api:web_search{queries:null,query:Liberty Pizza Berlin Potsdamer Strasse deep dish,recency:null}"

    class _StubModel(Model):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def generate(self, messages, **kwargs):
            del messages, kwargs
            self.calls += 1
            if self.calls == 1:
                return ChatMessage(role=MessageRole.ASSISTANT, content=leaked)
            return ChatMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[
                    ChatMessageToolCall(
                        function=ChatMessageToolCallFunction(
                            name="workflow_finished",
                            arguments={"answer": "Recovered answer."},
                        ),
                        id="c1",
                        type="function",
                    )
                ],
            )

    model = _StubModel()
    agent = ToolCallingAgent(
        tools=[],
        model=model,
        max_steps=3,
        final_answer_tool_name="workflow_finished",
        verbosity_level=LogLevel.OFF,
    )

    assert agent.run("Find pizza") == "Recovered answer."
    assert model.calls == 2
    action_steps = [step for step in agent.memory.steps if isinstance(step, ActionStep)]
    assert isinstance(action_steps[0].error, AgentParsingError)
    assert "structured tool call" in str(action_steps[0].error)
    assert "workflow_finished" in str(action_steps[0].error)
    assert action_steps[0].is_final_answer is False


@pytest.mark.parametrize(
    "text",
    [
        'default_api.python_run_script(code=\'print({"answer":"done"})\')',
        'call:default_api:web_search{"answer": "done"}',
    ],
)
def test_try_parse_implicit_final_answer_ignores_leaked_non_finish_call(text: str):
    assert try_parse_implicit_final_answer_tool_call(text, "final_answer") is None


def test_try_parse_implicit_final_answer_allows_leaked_finish_call():
    tc = try_parse_implicit_final_answer_tool_call(
        'call:default_api:final_answer{"answer": "Paris"}',
        "final_answer",
    )
    assert tc is not None
    assert tc.function.name == "final_answer"
    assert tc.function.arguments == {"answer": "Paris"}


def test_tool_calling_agent_retries_on_leaked_non_finish_call_with_answer_json():
    from plugin.contrib.smolagents.agents import ToolCallingAgent
    from plugin.contrib.smolagents.models import (
        ChatMessage,
        ChatMessageToolCall,
        ChatMessageToolCallFunction,
        Model,
    )
    from plugin.contrib.smolagents.monitoring import LogLevel
    from plugin.contrib.smolagents.utils import AgentParsingError

    leaked = 'default_api.python_run_script(code=\'print({"answer":"done"})\')'

    class _StubModel(Model):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def generate(self, messages, **kwargs):
            del messages, kwargs
            self.calls += 1
            if self.calls == 1:
                return ChatMessage(role=MessageRole.ASSISTANT, content=leaked)
            return ChatMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[
                    ChatMessageToolCall(
                        function=ChatMessageToolCallFunction(
                            name="workflow_finished",
                            arguments={"answer": "Recovered answer."},
                        ),
                        id="c1",
                        type="function",
                    )
                ],
            )

    model = _StubModel()
    agent = ToolCallingAgent(
        tools=[],
        model=model,
        max_steps=3,
        final_answer_tool_name="workflow_finished",
        verbosity_level=LogLevel.OFF,
    )

    assert agent.run("Run script") == "Recovered answer."
    assert model.calls == 2
    action_steps = [step for step in agent.memory.steps if isinstance(step, ActionStep)]
    assert isinstance(action_steps[0].error, AgentParsingError)
