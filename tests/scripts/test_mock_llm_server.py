# Tests for scripts/mock_llm_server.py

from __future__ import annotations

from contextlib import contextmanager
import json
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from scripts.mock_llm_server import (
    COMPACTION_SUMMARY,
    DEFAULT_TRANSCRIPT,
    HISTORY_FLOOD_MARK,
    MOCK_CONTEXT_WINDOW,
    MOCK_MODEL_ID,
    MOCK_STT_MODEL_ID,
    RAMBLE_PARTS,
    Completion,
    CompletionRule,
    MockLLMConfig,
    _TurnState,
    _consume_one_shot,
    apply_scripted_rules,
    build_parser,
    completion_tool_calls,
    config_from_args,
    current_query_text,
    decide_completion,
    detect_scenario,
    is_compaction_summarizer,
    iter_sse_timed_payloads,
    make_handler_class,
    match_completion_rule,
    models_list_body,
    parse_peer_catalog,
    parse_peer_envelope,
    response_delay_s,
    summarize_chat_payload,
    sync_response_body,
)


def _tools(*names: str) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}} for n in names]


def test_models_list_includes_mock_id():
    body = models_list_body()
    ids = [row["id"] for row in body["data"]]
    assert MOCK_MODEL_ID in ids
    assert MOCK_STT_MODEL_ID in ids
    chat = next(row for row in body["data"] if row["id"] == MOCK_MODEL_ID)
    assert "audio" in chat["architecture"]["input_modalities"]
    assert chat["context_length"] == MOCK_CONTEXT_WINDOW


def test_response_delay_s_sync_override():
    """Packet E8: stretch nested stream=False POSTs without slowing main SSE."""
    cfg = MockLLMConfig(delay_ms=80, sync_delay_ms=8000)
    assert response_delay_s(cfg, stream=True) == 0.08
    assert response_delay_s(cfg, stream=False) == 8.0
    inherit = MockLLMConfig(delay_ms=1500)
    assert response_delay_s(inherit, stream=False) == 1.5
    zero = MockLLMConfig(delay_ms=80, sync_delay_ms=0)
    assert response_delay_s(zero, stream=False) == 0.0
    assert response_delay_s(zero, stream=True) == 0.08


def test_chit_chat_html():
    out = decide_completion(
        {"messages": [{"role": "user", "content": "hello there"}], "tools": _tools("delegate_to_subagent", "apply_content")},
        MockLLMConfig(delay_ms=0),
        _TurnState(),
    )
    assert out.tool_name is None
    assert out.content is not None
    assert "<p>" in out.content
    assert "hello there" in out.content


def test_research_keyword_delegates_to_web_research_domain():
    out = decide_completion(
        {
            "messages": [{"role": "user", "content": "look up the latest Python release"}],
            "tools": _tools("delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "delegate_to_subagent"
    assert out.tool_args == {"domain": "web_research", "task": "look up the latest Python release"}

    miss = decide_completion(
        {
            "messages": [{"role": "user", "content": "look up the latest Python release"}],
            "tools": _tools("apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert miss.tool_name is None
    assert miss.content is not None
    assert "<p>" in miss.content


def test_tool_result_becomes_html_summary():
    out = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "look up cats"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "delegate_to_subagent",
                                "arguments": '{"domain":"web_research","task":"cats"}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "Findings\n- Cats are mammals"},
            ],
            "tools": _tools("delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name is None
    assert out.content is not None
    assert "<p>" in out.content
    assert "Cats are mammals" in out.content


def test_smol_offline_final_answer_plain():
    out = decide_completion(
        {
            "messages": [{"role": "user", "content": "### CURRENT QUERY:\nPython 3.13"}],
            "tools": _tools("web_search", "visit_webpage", "final_answer"),
        },
        MockLLMConfig(offline=True),
    )
    assert out.tool_name == "final_answer"
    answer = (out.tool_args or {}).get("answer") or ""
    assert "<p>" not in answer
    assert "Python 3.13" in answer
    assert "- " in answer
    assert "Step budget" not in answer


def test_smol_offline_ignores_step_budget_banner():
    """Live smolagents appends a step-budget block to each turn (Packet E1)."""
    out = decide_completion(
        {
            "messages": [
                {
                    "role": "system",
                    "content": 'Example Action:\n{"name": "web_search", "arguments": "Population Guangzhou"}',
                },
                {
                    "role": "user",
                    "content": (
                        "New task:\n### CONVERSATION HISTORY:\nNone\n\n"
                        "### CURRENT QUERY:\nlook up latest Python\n"
                        "Step budget: 0 step(s) used, 15 step(s) remaining (maximum 15). "
                        "You are on step 1 of 15."
                    ),
                },
            ],
            "tools": _tools("web_search", "visit_webpage", "final_answer"),
        },
        MockLLMConfig(offline=True),
    )
    assert out.tool_name == "final_answer"
    answer = (out.tool_args or {}).get("answer") or ""
    assert "look up latest Python" in answer
    assert "Step budget" not in answer


def test_smol_online_sequence():
    tools = _tools("web_search", "visit_webpage", "final_answer")
    cfg = MockLLMConfig(offline=False)
    first = decide_completion({"messages": [{"role": "user", "content": "q"}], "tools": tools}, cfg)
    assert first.tool_name == "web_search"
    second = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "q"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "web_search", "arguments": '{"query":"q"}'},
                        }
                    ],
                },
                {"role": "tool", "content": "1. https://example.com/a Title"},
            ],
            "tools": tools,
        },
        cfg,
    )
    assert second.tool_name == "visit_webpage"
    urls = (second.tool_args or {}).get("urls") or []
    assert urls and urls[0].startswith("http")
    third = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "q"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "web_search", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": "hits"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {"name": "visit_webpage", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": "page body"},
            ],
            "tools": tools,
        },
        cfg,
    )
    assert third.tool_name == "final_answer"


def test_smol_action_in_content_advances_search_then_visit():
    """smolagents memory is Action JSON in user content, not assistant.tool_calls (Packet E2)."""
    tools = _tools("web_search", "visit_webpage", "final_answer")
    cfg = MockLLMConfig(offline=False)
    system = 'Example Action:\n{"name": "web_search", "arguments": "Population Guangzhou"}'
    task = (
        "New task:\n### CURRENT QUERY:\nlook up latest Python\n"
        "Step budget: 0 step(s) used, 15 remaining."
    )
    first = decide_completion(
        {"messages": [{"role": "system", "content": system}, {"role": "user", "content": task}], "tools": tools},
        cfg,
    )
    assert first.tool_name == "web_search"
    assert (first.tool_args or {}).get("query") == "look up latest Python"

    obs_body = (
        'Action:\n{"name": "web_search", "arguments": {"query": "look up latest Python"}}\n'
        "Observation:\n<h2>Search Results</h2>"
        "<a href='https://www.python.org/downloads/'>Download Python</a>"
    )
    obs = obs_body + "\nStep budget: 1 step(s) used, 14 remaining."
    second = decide_completion(
        {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": task},
                {"role": "user", "content": obs},
            ],
            "tools": tools,
        },
        cfg,
    )
    assert second.tool_name == "visit_webpage"
    assert (second.tool_args or {}).get("urls") == ["https://www.python.org/downloads/"]

    visited = (
        obs_body
        + '\nAction:\n{"name": "visit_webpage", "arguments": {"urls": ["https://www.python.org/downloads/"]}}\n'
        "Observation:\nPython 3.14 notes\n"
        "Step budget: 2 step(s) used, 13 remaining."
    )
    third = decide_completion(
        {
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": task},
                {"role": "user", "content": visited},
            ],
            "tools": tools,
        },
        cfg,
    )
    assert third.tool_name == "final_answer"
    assert "look up latest Python" in ((third.tool_args or {}).get("answer") or "")
    assert "Step budget" not in ((third.tool_args or {}).get("answer") or "")


def test_sync_tool_call_arguments_are_json_string():
    body = sync_response_body(
        Completion(
            tool_name="delegate_to_subagent",
            tool_args={"domain": "web_research", "task": "x"},
            finish_reason="tool_calls",
        ),
        "m",
    )
    args = body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(args, str)
    assert json.loads(args) == {"domain": "web_research", "task": "x"}


@contextmanager
def _running_server(config: MockLLMConfig) -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler_class(config))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=2)


@pytest.fixture
def mock_http():
    with _running_server(MockLLMConfig(delay_ms=0, offline=True)) as base:
        yield base


@pytest.fixture
def mock_http_fail():
    bases = {}
    servers = []
    for status, fail in ((500, "http500"), (429, "http429")):
        config = MockLLMConfig(delay_ms=0, fail=fail)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler_class(config))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        host, port = httpd.server_address[:2]
        bases[status] = f"http://{host}:{port}"
        servers.append((httpd, thread))
    yield bases
    for httpd, thread in servers:
        httpd.shutdown()
        thread.join(timeout=2)


@pytest.fixture
def mock_http_hang():
    with _running_server(MockLLMConfig(delay_ms=0, fail="hang", fail_after_chunks=3)) as base:
        yield base


@pytest.fixture
def mock_http_comments():
    with _running_server(MockLLMConfig(delay_ms=0, sse_comments=True)) as base:
        yield base


def _post_json(url: str, payload: dict[str, Any]) -> Any:
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=5) as resp:
        return resp.read().decode("utf-8"), resp.headers.get_content_type()


def test_http_models_and_health(mock_http):
    with urlopen(mock_http + "/health", timeout=5) as resp:
        assert resp.read() == b"ok"
    with urlopen(mock_http + "/v1/models", timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    assert data["data"][0]["id"] == MOCK_MODEL_ID
    assert data["data"][0]["context_length"] == MOCK_CONTEXT_WINDOW


def test_http_overflow_once_returns_error_message_then_ok():
    config = MockLLMConfig(delay_ms=0, offline=True)
    with _running_server(config) as base:
        payload = {
            "model": MOCK_MODEL_ID,
            "stream": True,
            "messages": [{"role": "user", "content": "overflow once"}],
            "tools": _tools("delegate_to_subagent"),
        }
        with pytest.raises(HTTPError) as exc_info:
            _post_json(base + "/v1/chat/completions", payload)
        assert exc_info.value.code == 400
        assert "prompt is too long" in exc_info.value.read().decode("utf-8")
        raw, _ctype = _post_json(base + "/v1/chat/completions", payload)
        assert "[DONE]" in raw


def test_http_stream_chit_chat(mock_http):
    raw, ctype = _post_json(
        mock_http + "/v1/chat/completions",
        {
            "model": MOCK_MODEL_ID,
            "stream": True,
            "messages": [{"role": "user", "content": "hello mock"}],
            "tools": _tools("delegate_to_subagent"),
        },
    )
    assert "text/event-stream" in ctype
    assert "[DONE]" in raw
    assert "<p>" in raw


def test_http_stream_web_research_tool(mock_http):
    raw, unused_ctype = _post_json(
        mock_http + "/v1/chat/completions",
        {
            "model": MOCK_MODEL_ID,
            "stream": True,
            "messages": [{"role": "user", "content": "look up pandas"}],
            "tools": _tools("delegate_to_subagent"),
        },
    )
    assert "delegate_to_subagent" in raw
    assert "web_research" in raw
    assert "tool_calls" in raw


def test_http_sync_offline_final_answer(mock_http):
    raw, unused_ctype = _post_json(
        mock_http + "/v1/chat/completions",
        {
            "model": MOCK_MODEL_ID,
            "stream": False,
            "messages": [{"role": "user", "content": "query"}],
            "tools": _tools("web_search", "final_answer"),
        },
    )
    body = json.loads(raw)
    tc = body["choices"][0]["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "final_answer"
    args = json.loads(tc["function"]["arguments"])
    assert "<p>" not in args["answer"]


def test_http_404(mock_http):
    with pytest.raises(HTTPError) as err:
        urlopen(mock_http + "/nope", timeout=5)
    assert err.value.code == 404


def test_comment_with_document_text_calls_add_comment():
    doc_system_msg = (
        "You are WriterAgent.\n\n"
        "[DOCUMENT CONTENT]\n"
        "Document length: 30 characters.\n\n"
        "[DOCUMENT START]\n"
        "Welcome to the document test.\n"
        "[END DOCUMENT]"
    )
    out = decide_completion(
        {
            "messages": [
                {"role": "system", "content": doc_system_msg},
                {"role": "user", "content": "Please add a comment to this document"},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "comment_add"
    assert out.tool_args is not None
    assert out.tool_args["search"] == "Welcome"
    assert bool(out.tool_args["content"])


def test_comment_with_empty_document_calls_apply_document_content():
    empty_system_msg = (
        "You are WriterAgent.\n\n"
        "[DOCUMENT CONTENT]\n"
        "[DOCUMENT START]\n\n"
        "[END DOCUMENT]"
    )
    out = decide_completion(
        {
            "messages": [
                {"role": "system", "content": empty_system_msg},
                {"role": "user", "content": "insert a comment"},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "apply_content"
    assert out.tool_args is not None
    assert out.tool_args["target"] == "beginning"
    assert len(out.tool_args["content"]) > 0


def test_comment_ignores_selection_markers():
    empty_with_caret = (
        "You are WriterAgent.\n\n"
        "[DOCUMENT CONTENT]\n"
        "[DOCUMENT START]\n"
        "[SELECTION_START][SELECTION_END]\n"
        "[END DOCUMENT]"
    )
    out = decide_completion(
        {
            "messages": [
                {"role": "system", "content": empty_with_caret},
                {"role": "user", "content": "insert a comment"},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "apply_content"

    non_empty_with_caret = (
        "You are WriterAgent.\n\n"
        "[DOCUMENT CONTENT]\n"
        "[DOCUMENT START]\n"
        "[SELECTION_START][SELECTION_END]Welcome to the sample document\n"
        "[END DOCUMENT]"
    )
    out2 = decide_completion(
        {
            "messages": [
                {"role": "system", "content": non_empty_with_caret},
                {"role": "user", "content": "insert a comment"},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out2.tool_name == "comment_add"
    assert out2.tool_args is not None
    assert out2.tool_args["search"] == "Welcome"


def test_comment_after_apply_content_step():
    out = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "insert a comment"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "apply_content",
                                "arguments": '{"target":"beginning","content":["<p>Hello world</p>"]}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": '{"status": "ok", "inserted": true}'},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "comment_add"
    assert out.tool_args is not None
    assert out.tool_args["search"] == "Hello"


def test_comment_after_add_comment_step():
    out = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "insert a comment"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {
                                "name": "comment_add",
                                "arguments": '{"search":"Hello","content":"Mock comment"}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c2", "content": '{"status": "ok", "comment_added": true}'},
            ],
            "tools": _tools("comment_add", "apply_content"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name is None
    assert out.content is not None
    assert out.finish_reason == "stop"


def test_detect_scenario_phrases_and_force():
    assert detect_scenario("please keep talking") == "ramble"
    assert detect_scenario("say nothing now") == "empty"
    assert detect_scenario("empty finish stop") == "empty_stop"
    assert detect_scenario("blank stop reason") == "empty_stop"
    assert detect_scenario("please content filter this") == "content_filter"
    assert detect_scenario("filtered reply please") == "content_filter"
    assert detect_scenario("hello", forced="flood") == "flood"
    assert detect_scenario("show a table") == "table"
    assert detect_scenario("send a table please") == "table"
    assert detect_scenario("hello") == ""
    assert detect_scenario("please flood history") == "history_flood"
    assert detect_scenario("pad the context now") == "history_flood"
    assert detect_scenario("overflow once then continue") == "overflow_once"
    assert detect_scenario("prompt too large once") == "overflow_once"
    assert detect_scenario("llama process died") == "process_death"
    assert detect_scenario("Ask the budget workbook to add a Total row") == "peer_total"
    assert detect_scenario("wait after accepted then hang") == "peer_wait"


def test_history_flood_and_compaction_summarizer():
    cfg = MockLLMConfig(delay_ms=0)
    flood = decide_completion(
        {"messages": [{"role": "user", "content": "flood history"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert flood.content and HISTORY_FLOOD_MARK in flood.content
    assert flood.http_error is None
    summarizer_payload = {
        "stream": False,
        "tools": None,
        "messages": [
            {"role": "system", "content": "You are a conversation compaction assistant for LibreOffice."},
            {
                "role": "user",
                "content": (
                    "<conversation>\nUSER: overflow once\nASSISTANT: pad\n"
                    "USER: llama process died\n</conversation>\n\n"
                    "Summarize the conversation inside <conversation>."
                ),
            },
        ],
    }
    assert is_compaction_summarizer(summarizer_payload)
    summary = decide_completion(summarizer_payload, cfg)
    assert summary.content == COMPACTION_SUMMARY
    assert summary.http_error is None
    rec = summarize_chat_payload(summarizer_payload, summary, cfg)
    assert rec["is_summarizer"] is True
    view_payload = {
        "stream": True,
        "tools": _tools("delegate_to_subagent"),
        "messages": [
            {"role": "system", "content": "base"},
            {"role": "user", "content": "[CONVERSATION SUMMARY]\n" + COMPACTION_SUMMARY + "\n[END SUMMARY]"},
            {"role": "assistant", "content": "Acknowledged. I will continue from the summary above."},
            {"role": "user", "content": "hello"},
        ],
    }
    rec_view = summarize_chat_payload(view_payload, Completion(content="hi"), cfg)
    assert rec_view["has_conversation_summary"] is True
    assert rec_view["is_summarizer"] is False


def test_overflow_once_then_ok_and_process_death():
    cfg = MockLLMConfig(delay_ms=0)
    tools = _tools("delegate_to_subagent", "comment_add")
    first = decide_completion(
        {"stream": True, "messages": [{"role": "user", "content": "overflow once"}], "tools": tools},
        cfg,
    )
    assert first.http_error == 400
    assert first.http_error_message == "prompt is too long"
    second = decide_completion(
        {"stream": True, "messages": [{"role": "user", "content": "overflow once"}], "tools": tools},
        cfg,
    )
    assert second.http_error is None
    assert second.content
    death = decide_completion(
        {"stream": True, "messages": [{"role": "user", "content": "llama process died"}], "tools": tools},
        cfg,
    )
    assert death.http_error == 400
    assert death.http_error_message and "llama-server process has terminated" in death.http_error_message
    # Dumped history must not overflow the summarizer.
    dumped = decide_completion(
        {
            "stream": False,
            "tools": None,
            "messages": [
                {"role": "system", "content": "You are a conversation compaction assistant."},
                {"role": "user", "content": "<conversation>\nUSER: overflow once\n</conversation>"},
            ],
        },
        cfg,
    )
    assert dumped.content == COMPACTION_SUMMARY
    assert dumped.http_error is None


def test_ramble_and_empty_and_flood():
    cfg = MockLLMConfig(delay_ms=0)
    ramble = decide_completion(
        {"messages": [{"role": "user", "content": "keep talking"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert ramble.ramble_parts == RAMBLE_PARTS
    assert ramble.content and ramble.content.count("word") >= 50
    empty = decide_completion(
        {"messages": [{"role": "user", "content": "say nothing"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert empty.content is None
    assert empty.finish_reason == "length"
    assert not completion_tool_calls(empty)
    empty_stop = decide_completion(
        {"messages": [{"role": "user", "content": "empty finish stop"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert empty_stop.content is None
    assert empty_stop.finish_reason == "stop"
    assert not completion_tool_calls(empty_stop)
    filtered = decide_completion(
        {"messages": [{"role": "user", "content": "content filter"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert filtered.content is None
    assert filtered.finish_reason == "content_filter"
    assert not completion_tool_calls(filtered)
    flood = decide_completion(
        {"messages": [{"role": "user", "content": "fill the sidebar"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert flood.content and flood.content.count("<p>") >= 40
    assert "<table>" in flood.content


def test_think_modes():
    cfg = MockLLMConfig(delay_ms=0)
    think = decide_completion(
        {"messages": [{"role": "user", "content": "think out loud"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert think.reasoning
    assert think.reasoning_mode == "reasoning"
    assert "<p>" in (think.content or "")
    tags = decide_completion(
        {"messages": [{"role": "user", "content": "think tags please"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert tags.reasoning_mode == "think_tags"
    assert "<think>" in (tags.content or "")
    details = decide_completion(
        {"messages": [{"role": "user", "content": "reasoning details"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert details.reasoning_mode == "details"
    body = sync_response_body(details, "m")
    msg = body["choices"][0]["message"]
    assert "reasoning_content" in msg
    assert msg["reasoning_details"][0]["type"] == "reasoning.text"


def test_delegate_when_advertised_else_html():
    cfg = MockLLMConfig(delay_ms=0)
    hit = decide_completion(
        {
            "messages": [{"role": "user", "content": "outline this document"}],
            "tools": _tools("delegate_to_subagent"),
        },
        cfg,
    )
    assert hit.tool_name == "delegate_to_subagent"
    assert hit.tool_args is not None
    assert hit.tool_args["domain"] == "document_research"
    miss = decide_completion(
        {"messages": [{"role": "user", "content": "outline this document"}], "tools": _tools("apply_content")},
        cfg,
    )
    assert miss.tool_name is None
    assert miss.content and "<p>" in miss.content


@pytest.mark.parametrize(
    ("tool_names", "first_tool", "followup_msg", "finish_tool"),
    [
        pytest.param(
            ("get_tree", "final_answer"),
            "get_tree",
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "get_tree", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": '{"headings": []}'},
            ],
            "final_answer",
            id="tree_then_final_answer",
        ),
        # Packet E7: live document_research inner HTTP has workflow_finished, often no tree tool.
        pytest.param(
            ("research_search_nearby_files", "workflow_finished"),
            "research_search_nearby_files",
            [{"role": "user", "content": 'Action:\n{"name": "research_search_nearby_files", "arguments": {"query": "outline"}}\nObservation:\n[]'}],
            "workflow_finished",
            id="search_nearby_then_finish",
        ),
        # Packet E7 soak: empty-path research_delegate_read loops the inner agent.
        pytest.param(
            ("research_list_nearby_files", "research_delegate_read", "workflow_finished"),
            "research_list_nearby_files",
            [{"role": "user", "content": 'Action:\n{"name": "research_list_nearby_files", "arguments": {}}\nObservation:\n[]'}],
            "workflow_finished",
            id="list_nearby_skips_delegate_read_document",
        ),
    ],
)
def test_specialized_inner_two_step_routing(
    tool_names: tuple[str, ...],
    first_tool: str,
    followup_msg: list[dict[str, Any]],
    finish_tool: str,
):
    tools = _tools(*tool_names)
    cfg = MockLLMConfig(delay_ms=0)
    first = decide_completion({"messages": [{"role": "user", "content": "outline this"}], "tools": tools}, cfg)
    assert first.tool_name == first_tool
    second = decide_completion(
        {"messages": [{"role": "user", "content": "outline this"}, *followup_msg], "tools": tools},
        cfg,
    )
    assert second.tool_name == finish_tool
    assert bool((second.tool_args or {}).get("answer"))
    assert second.content is None


def test_specialized_inner_finish_only_when_no_discovery_tools():
    out = decide_completion(
        {
            "messages": [{"role": "user", "content": "outline this"}],
            "tools": _tools("workflow_finished"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "workflow_finished"
    assert bool((out.tool_args or {}).get("answer"))


def test_empty_nested_answer_delegates_then_empty_finish():
    main = _tools("delegate_to_subagent", "apply_content")
    out = decide_completion(
        {"messages": [{"role": "user", "content": "empty nested answer"}], "tools": main},
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "delegate_to_subagent"
    inner = _tools("research_list_nearby_files", "workflow_finished")
    finish = decide_completion(
        {"messages": [{"role": "user", "content": "empty nested answer"}], "tools": inner},
        MockLLMConfig(delay_ms=0),
    )
    assert finish.tool_name == "workflow_finished"
    assert (finish.tool_args or {}).get("answer") == ""


def test_mixed_tools_apply_and_failing_comment():
    tools = _tools("apply_content", "comment_add", "delegate_to_subagent")
    out = decide_completion(
        {"messages": [{"role": "user", "content": "mixed tools"}], "tools": tools},
        MockLLMConfig(delay_ms=0),
    )
    names = [n for n, _a in completion_tool_calls(out)]
    assert names == ["comment_add", "apply_content"]
    assert (out.tool_args or {}).get("search") == ""


@pytest.mark.parametrize(
    "tool_names",
    [
        pytest.param(("research_list_nearby_files", "workflow_finished"), id="discovery_only"),
        # E22 after E12/P: leftover Calc advertises peer tools; old gate finished instead of looping.
        pytest.param(
            ("peer_send_work", "peer_send_result", "research_list_nearby_files", "workflow_finished"),
            id="with_advertised_peer_tools",
        ),
    ],
)
def test_nested_never_finish_keeps_discovery(tool_names: tuple[str, ...]):
    tools = _tools(*tool_names)
    cfg = MockLLMConfig(delay_ms=0, nested_never_finish=True)
    first = decide_completion({"messages": [{"role": "user", "content": "endless nested outline"}], "tools": tools}, cfg)
    assert first.tool_name == "research_list_nearby_files"
    second = decide_completion(
        {
            "messages": [
                {"role": "user", "content": "endless nested outline"},
                {
                    "role": "user",
                    "content": 'Action:\n{"name": "research_list_nearby_files", "arguments": {}}\nObservation:\n[]',
                },
            ],
            "tools": tools,
        },
        cfg,
    )
    assert second.tool_name == "research_list_nearby_files"
    phrase_only = decide_completion(
        {"messages": [{"role": "user", "content": "endless nested outline"}], "tools": tools},
        MockLLMConfig(delay_ms=0),
    )
    assert phrase_only.tool_name == "research_list_nearby_files"


def test_none_transcript_uses_default():
    from scripts.mock_llm_server import canned_transcript

    assert canned_transcript(MockLLMConfig(transcript=None)) == DEFAULT_TRANSCRIPT


def test_empty_transcript_stt_returns_empty_text():
    from scripts.mock_llm_server import canned_transcript

    cfg = MockLLMConfig(delay_ms=0, transcript="")
    assert canned_transcript(cfg) == ""
    with _running_server(cfg) as base:
        stt_req = Request(
            f"{base}/v1/audio/transcriptions",
            data=json.dumps({"model": MOCK_STT_MODEL_ID, "input_audio": {"data": "QQ==", "format": "wav"}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(stt_req, timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body.get("text") == ""


def test_fail_stt_500_then_hello_chat_ok():
    cfg = MockLLMConfig(delay_ms=0, fail_stt=True)
    with _running_server(cfg) as base:
        stt_req = Request(
            f"{base}/v1/audio/transcriptions",
            data=json.dumps({"model": MOCK_STT_MODEL_ID, "input_audio": {"data": "QQ==", "format": "wav"}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as err:
            urlopen(stt_req, timeout=5)
        assert err.value.code == 500
        hello = Request(
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": MOCK_MODEL_ID, "messages": [{"role": "user", "content": "hello"}], "stream": False}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(hello, timeout=5) as resp:
            assert resp.status == 200
        assert any(row.get("stt") for row in cfg.captures)


def test_fail_native_audio_400_then_stt_ok():
    cfg = MockLLMConfig(delay_ms=0, fail_native_audio=True)
    audio_user = {
        "role": "user",
        "content": [{"type": "input_audio", "input_audio": {"data": "QQ==", "format": "wav"}}],
    }
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": MOCK_MODEL_ID, "messages": [audio_user], "stream": False}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as err:
            urlopen(req, timeout=5)
        assert err.value.code == 400
        body = err.value.read().decode("utf-8")
        assert "input validation" in body.lower() or "unsupported modality" in body.lower()
        stt_req = Request(
            f"{base}/v1/audio/transcriptions",
            data=json.dumps({"model": MOCK_STT_MODEL_ID, "input_audio": {"data": "QQ==", "format": "wav"}}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(stt_req, timeout=5) as resp:
            assert resp.status == 200
        hello = Request(
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": MOCK_MODEL_ID, "messages": [{"role": "user", "content": "hello"}], "stream": False}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(hello, timeout=5) as resp:
            assert resp.status == 200
        assert any(row.get("has_input_audio") for row in cfg.captures)
        assert any(row.get("stt") for row in cfg.captures)


@pytest.mark.parametrize(
    ("user_text", "tool_name", "tool_result", "advertised", "expected"),
    [
        pytest.param(
            "insert filler",
            "apply_content",
            '{"status": "ok", "message": "Inserted content at end."}',
            ("apply_content", "delegate_to_subagent"),
            "Inserted content",
            id="apply_content",
        ),
        pytest.param(
            "outline this",
            "delegate_to_subagent",
            "Mock outline complete.",
            ("delegate_to_subagent", "get_tree"),
            "Specialized agent finished",
            id="delegate_to_subagent",
        ),
        pytest.param(
            "two tools",
            "get_tree",
            '{"headings": []}',
            ("delegate_to_subagent", "get_tree"),
            "<code>get_tree</code>",
            id="get_tree",
        ),
    ],
)
def test_tool_followup_returns_html_wrapup(
    user_text: str,
    tool_name: str,
    tool_result: str,
    advertised: tuple[str, ...],
    expected: str,
):
    cfg = MockLLMConfig(delay_ms=0)
    tools = _tools(*advertised)
    out = decide_completion(
        {
            "messages": [
                {"role": "user", "content": user_text},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "content": tool_result},
            ],
            "tools": tools,
        },
        cfg,
    )
    assert out.tool_name is None
    assert out.content is not None
    assert "<p>" in out.content
    assert expected in out.content


def test_parallel_two_core_tools():
    out = decide_completion(
        {
            "messages": [{"role": "user", "content": "run two tools please"}],
            "tools": _tools("search", "get_tree", "delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    names = [n for n, _a in completion_tool_calls(out)]
    assert names == ["search", "get_tree"]
    body = sync_response_body(out, "m")
    tcs = body["choices"][0]["message"]["tool_calls"]
    assert len(tcs) == 2
    chunks = [obj for obj, _delay in iter_sse_timed_payloads(out, "m")]
    indexes = set()
    for obj in chunks:
        for tc in obj["choices"][0]["delta"].get("tool_calls") or []:
            if "index" in tc:
                indexes.add(tc["index"])
    assert indexes == {0, 1}


def test_parallel_missing_tools_falls_back_html():
    out = decide_completion(
        {
            "messages": [{"role": "user", "content": "in parallel"}],
            "tools": _tools("delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name is None
    assert out.content and "<p>" in out.content


@pytest.mark.parametrize(
    ("user_text", "tool_name", "expected_target"),
    [
        pytest.param("insert filler", "apply_content", "end", id="writer_apply"),
        pytest.param("list sheets", "sheet_list", None, id="calc_sheet_list"),
        pytest.param("list sheets", "get_sheet_summary", None, id="calc_sheet_summary"),
        pytest.param("list pages", "slide_list", None, id="draw_list_pages"),
    ],
)
def test_mutate_and_calc_draw_thin_tools(user_text: str, tool_name: str, expected_target: str | None):
    out = decide_completion(
        {"messages": [{"role": "user", "content": user_text}], "tools": _tools(tool_name)},
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == tool_name
    if expected_target is not None:
        assert out.tool_args and out.tool_args["target"] == expected_target


def test_fail_and_hang_completions():
    cfg = MockLLMConfig(delay_ms=0)
    boom = decide_completion(
        {"messages": [{"role": "user", "content": "crash the stream"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert boom.http_error == 500
    limited = decide_completion(
        {"messages": [{"role": "user", "content": "rate limit me"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert limited.http_error == 429
    hung = decide_completion(
        {"messages": [{"role": "user", "content": "hang the stream"}], "tools": _tools("delegate_to_subagent")},
        cfg,
    )
    assert hung.hang is True


def test_packet_f_auth_and_sse_quirk_completions():
    cfg = MockLLMConfig(delay_ms=0)
    tools = _tools("delegate_to_subagent")

    def one(text: str):
        return decide_completion({"messages": [{"role": "user", "content": text}], "tools": tools}, cfg)

    assert one("error 401").http_error == 401
    assert one("unauthorized").http_error == 401
    assert one("error 403").http_error == 403
    assert one("forbidden").http_error == 403
    assert one("connection reset").sse_quirk == "connection_reset"
    assert one("empty body").sse_quirk == "empty_body"
    assert one("malformed sse").sse_quirk == "malformed"
    assert one("truncated json").sse_quirk == "truncated"
    assert one("two dones").sse_quirk == "two_dones"
    assert one("event ping").sse_quirk == "event_ping"
    ping = one("sse pings")
    assert ping.sse_comments is True
    assert ping.content and "<p>" in ping.content


def test_packet_f_sse_quirk_http_roundtrips():
    """One live HTTP POST per Packet F stream quirk (not drain/UI)."""
    import http.client
    import socket as socket_mod
    from urllib.error import URLError

    with _running_server(MockLLMConfig(delay_ms=0)) as base:
        def post(text: str, *, stream: bool = True) -> str:
            req = Request(
                base + "/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": MOCK_MODEL_ID,
                        "stream": stream,
                        "messages": [{"role": "user", "content": text}],
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urlopen(req, timeout=3) as resp:
                    return resp.read().decode("utf-8", errors="replace")
            except HTTPError:
                raise
            except (http.client.IncompleteRead, URLError, ConnectionResetError, socket_mod.timeout, BrokenPipeError) as err:
                for obj in (err, getattr(err, "reason", None)):
                    partial = getattr(obj, "partial", None)
                    if isinstance(partial, bytes) and partial:
                        return partial.decode("utf-8", errors="replace")
                return ""

        with pytest.raises(HTTPError) as err401:
            post("error 401", stream=False)
        assert err401.value.code == 401

        with pytest.raises(HTTPError) as err403:
            post("error 403", stream=False)
        assert err403.value.code == 403

        raw_mal = post("malformed sse")
        assert "data: {not json}" in raw_mal
        assert "[DONE]" in raw_mal

        raw_trunc = post("truncated json")
        assert "data: {" in raw_trunc
        assert "[DONE]" in raw_trunc

        raw_two = post("two dones")
        assert raw_two.count("[DONE]") >= 2

        raw_event = post("event ping")
        assert "event: ping" in raw_event
        assert "[DONE]" in raw_event

        raw_empty = post("empty body")
        assert "choices" not in raw_empty

        # F13: socket closed before headers — raise or empty body.
        try:
            raw_reset = post("connection reset")
        except (URLError, ConnectionResetError, OSError, HTTPError):
            raw_reset = None
        assert raw_reset is None or "choices" not in raw_reset


def test_current_query_ignores_librarian_history_phrases():
    """Packet F recovery: hello after crash must not keep matching crash the stream."""
    wrapped = (
        "New task:\n### CONVERSATION HISTORY:\nUser: crash the stream\n\n"
        "Assistant HTML leftover\n\n### CURRENT QUERY:\nhello"
    )
    assert current_query_text(wrapped) == "hello"
    assert detect_scenario(wrapped) == ""
    still_crash = wrapped.replace("### CURRENT QUERY:\nhello", "### CURRENT QUERY:\ncrash the stream")
    assert detect_scenario(still_crash) == "fail_http"
    hello_after = decide_completion(
        {"messages": [{"role": "user", "content": wrapped}], "tools": _tools("delegate_to_subagent")},
        MockLLMConfig(delay_ms=0),
    )
    assert hello_after.http_error is None
    assert hello_after.hang is False
    assert hello_after.content is not None


def test_current_query_empty_suffix_does_not_match_crash():
    assert current_query_text("### CURRENT QUERY:\n") == ""
    assert detect_scenario("### CURRENT QUERY:\n") == ""
    double = "### CURRENT QUERY:\ncrash the stream\n### CURRENT QUERY:\nhello"
    assert current_query_text(double) == "hello"
    assert detect_scenario(double) == ""


def test_current_query_ignores_librarian_history_look_up():
    """look up / comment matchers must use the current turn, not history."""
    wrapped = (
        "New task:\n### CONVERSATION HISTORY:\nUser: look up cats\n\n"
        "### CURRENT QUERY:\nhello"
    )
    out = decide_completion(
        {"messages": [{"role": "user", "content": wrapped}], "tools": _tools("delegate_to_subagent")},
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name is None
    assert out.content is not None


def test_summarize_chat_payload_doc_len_and_current_query():
    from scripts.mock_llm_server import document_content_len, summarize_chat_payload

    payload = {
        "stream": True,
        "tools": _tools("delegate_to_subagent", "comment_add"),
        "messages": [
            {
                "role": "system",
                "content": "intro\n[DOCUMENT CONTENT]\nWelcome to WriterAgent.\n[END DOCUMENT]\n",
            },
            {
                "role": "user",
                "content": "### CONVERSATION HISTORY:\nlook up cats\n### CURRENT QUERY:\nlook up latest Python",
            },
        ],
    }
    assert document_content_len(payload["messages"]) == len("Welcome to WriterAgent.")
    rec = summarize_chat_payload(
        payload,
        Completion(tool_name="delegate_to_subagent", tool_args={"domain": "web_research", "task": "q"}),
    )
    assert rec["has_current_query_mark"] is True
    assert rec["current_query"] == "look up latest Python"
    assert rec["doc_content_len"] == len("Welcome to WriterAgent.")
    assert rec["n_messages"] == 2
    assert rec["payload_chars"] == sum(
        len(m["content"]) for m in payload["messages"] if isinstance(m.get("content"), str)
    )
    assert rec["decided_tools"] == ["delegate_to_subagent"]
    assert rec["last_assistant_tool_calls"] == []
    assert "comment_add" in rec["advertised_tools"]

    with_tools = {
        "messages": payload["messages"]
        + [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "delegate_to_subagent", "arguments": "{}"}}],
            }
        ],
        "tools": payload["tools"],
    }
    rec2 = summarize_chat_payload(with_tools)
    assert rec2["last_assistant_tool_calls"] == ["delegate_to_subagent"]
    assert "delegate_to_subagent" in rec2["called_tools"]


def test_document_content_len_and_words_snapshot_header():
    from scripts.mock_llm_server import _extract_document_words, document_content_len
    from plugin.framework.client.shim_helpers import snapshot_text

    doc = "Welcome to WriterAgent with important words."
    snap = snapshot_text(doc)
    # User send format: list of content blocks
    messages_user = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": [{"type": "text", "text": "hello"}, {"type": "text", "text": snap}]},
    ]
    assert document_content_len(messages_user) == len(doc)
    words = _extract_document_words(messages_user)
    assert "WriterAgent" in words
    assert "Welcome" in words

    # Tool loop format: snapshot folded into the last tool result message
    messages_tool = [
        {"role": "system", "content": "You are helpful."},
        {"role": "tool", "content": f"result\n\n{snap}", "tool_call_id": "1"},
    ]
    assert document_content_len(messages_tool) == len(doc)
    words_tool = _extract_document_words(messages_tool)
    assert "WriterAgent" in words_tool

    # Tracked-deletion markers must not leak into extracted document words
    marked_snap = snapshot_text("Alpha\n[tracked deletion]\n[tracked deletion, 2 paragraphs]\nOmega")
    marked_words = _extract_document_words([{"role": "user", "content": marked_snap}])
    assert marked_words == ["Alpha", "Omega"]


def test_current_query_strips_folded_document_snapshot():
    from plugin.framework.client.shim_helpers import snapshot_text

    snap = snapshot_text("Sidebar body text.")
    joined = "hello\n\n" + snap
    assert current_query_text(joined) == "hello"

    payload = {
        "stream": True,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hello"}, {"type": "text", "text": snap}]},
        ],
        "tools": [],
    }
    rec = summarize_chat_payload(payload)
    assert rec["current_query"] == "hello"


def test_fail_tool_followup_http500():
    cfg = MockLLMConfig(delay_ms=0, fail_tool_followup=True)
    with _running_server(cfg) as base:
        url = f"{base}/v1/chat/completions"

        def post(body: dict[str, Any]) -> None:
            req = Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urlopen(req, timeout=5)

        user_turn = {
            "messages": [{"role": "user", "content": "add a comment"}],
            "tools": _tools("comment_add"),
            "stream": False,
        }
        post(user_turn)
        follow = {
            "messages": [
                {"role": "user", "content": "add a comment"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "comment_add", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": '{"status": "ok"}'},
            ],
            "tools": _tools("comment_add"),
            "stream": False,
        }
        with pytest.raises(HTTPError) as err:
            post(follow)
        assert err.value.code == 500
        assert [row for row in cfg.captures if row.get("last_role") == "tool"]



def test_forced_scenario_overrides_phrase():
    out = decide_completion(
        {"messages": [{"role": "user", "content": "look up cats"}], "tools": _tools("delegate_to_subagent")},
        MockLLMConfig(delay_ms=0, scenario="empty"),
    )
    assert out.finish_reason == "length"
    assert out.tool_name is None


def test_http_500_and_429(mock_http_fail):
    import json as json_mod

    def post(base: str):
        req = Request(
            base + "/v1/chat/completions",
            data=json_mod.dumps({"model": MOCK_MODEL_ID, "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urlopen(req, timeout=5)

    with pytest.raises(HTTPError) as err500:
        post(mock_http_fail[500])
    assert err500.value.code == 500
    with pytest.raises(HTTPError) as err429:
        post(mock_http_fail[429])
    assert err429.value.code == 429


def test_http_hang_stream_incomplete(mock_http_hang):
    from urllib.error import URLError
    import http.client
    import json as json_mod
    import socket as socket_mod

    req = Request(
        mock_http_hang + "/v1/chat/completions",
        data=json_mod.dumps(
            {
                "model": MOCK_MODEL_ID,
                "stream": True,
                "messages": [{"role": "user", "content": "hello"}],
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    raw = ""
    try:
        with urlopen(req, timeout=2) as resp:
            raw = resp.read().decode("utf-8")
    except (http.client.IncompleteRead, URLError, ConnectionResetError, socket_mod.timeout, BrokenPipeError) as err:
        # SHUT_WR EOF is usually IncompleteRead; keep whatever SSE the mock
        # flushed before the half-close.
        for obj in (err, getattr(err, "reason", None)):
            partial = getattr(obj, "partial", None)
            if isinstance(partial, bytes) and partial:
                raw = partial.decode("utf-8", errors="replace")
                break
    assert "[DONE]" not in raw
    assert raw.count("data:") >= 1


def test_http_hang_nonstream_drops(mock_http_hang):
    from urllib.error import URLError
    import http.client
    import json as json_mod

    req = Request(
        mock_http_hang + "/v1/chat/completions",
        data=json_mod.dumps(
            {
                "model": MOCK_MODEL_ID,
                "stream": False,
                "messages": [{"role": "user", "content": "hello"}],
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    raw = b""
    try:
        with urlopen(req, timeout=2) as resp:
            raw = resp.read()
    except (http.client.IncompleteRead, URLError, ConnectionResetError, BrokenPipeError):
        return
    assert b"[DONE]" not in raw
    assert b'"choices"' not in raw


def test_http_ramble_many_chunks(mock_http):
    raw, unused_ctype = _post_json(
        mock_http + "/v1/chat/completions",
        {
            "model": MOCK_MODEL_ID,
            "stream": True,
            "messages": [{"role": "user", "content": "keep talking"}],
            "tools": _tools("delegate_to_subagent"),
        },
    )
    assert raw.count("data:") > 50
    assert "[DONE]" in raw


def test_http_sse_comments(mock_http_comments):
    raw, unused_ctype = _post_json(
        mock_http_comments + "/v1/chat/completions",
        {
            "model": MOCK_MODEL_ID,
            "stream": True,
            "messages": [{"role": "user", "content": "hello mock"}],
        },
    )
    assert ": ping" in raw
    assert "[DONE]" in raw
    assert "<p>" in raw


def test_iter_sse_reasoning_split():
    chunks = [
        obj
        for obj, _delay in iter_sse_timed_payloads(
            Completion(content="Hi.", reasoning="One two three four five six", reasoning_mode="reasoning"),
            "m",
        )
    ]
    reasoning_bits = [c["choices"][0]["delta"].get("reasoning") for c in chunks if c["choices"][0]["delta"].get("reasoning")]
    assert len(reasoning_bits) >= 2


def _tiny_wav_bytes() -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)  # 0.1s silence
    return buf.getvalue()


def _audio_user(text: str = "", wav_b64: str | None = None) -> dict[str, Any]:
    import base64

    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    data = wav_b64 if wav_b64 is not None else base64.b64encode(_tiny_wav_bytes()).decode("ascii")
    parts.append({"type": "input_audio", "input_audio": {"data": data, "format": "wav"}})
    return {"role": "user", "content": parts}


def test_native_audio_html_contains_transcript():
    import base64

    b64 = base64.b64encode(_tiny_wav_bytes()).decode("ascii")
    out = decide_completion(
        {
            "messages": [_audio_user("please listen", wav_b64=b64)],
            "tools": _tools("delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name is None
    assert out.content is not None
    assert "<p>" in out.content
    assert DEFAULT_TRANSCRIPT in out.content
    assert "please listen" in out.content
    assert "~0.1s" in out.content


def test_audio_only_not_empty_chat():
    out = decide_completion(
        {"messages": [_audio_user("")], "tools": _tools("delegate_to_subagent")},
        MockLLMConfig(delay_ms=0),
    )
    assert out.content is not None
    assert DEFAULT_TRANSCRIPT in out.content
    assert "<p>" in out.content


def test_stt_prompt_plain_transcript():
    out = decide_completion(
        {
            "messages": [
                _audio_user("Transcribe this audio exactly. Output ONLY the transcript. No preamble, no markers.")
            ]
        },
        MockLLMConfig(delay_ms=0, transcript="Custom line."),
    )
    assert out.content == "Custom line."
    assert "<p>" not in (out.content or "")


def test_audio_phrase_still_research():
    out = decide_completion(
        {
            "messages": [_audio_user("look up pandas")],
            "tools": _tools("delegate_to_subagent"),
        },
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "delegate_to_subagent"
    assert out.tool_args == {"domain": "web_research", "task": "look up pandas"}


def test_http_transcriptions_json(mock_http):
    import base64

    b64 = base64.b64encode(_tiny_wav_bytes()).decode("ascii")
    raw, unused_ctype = _post_json(
        mock_http + "/v1/audio/transcriptions",
        {"model": MOCK_STT_MODEL_ID, "input_audio": {"data": b64, "format": "wav"}},
    )
    body = json.loads(raw)
    assert body["text"] == DEFAULT_TRANSCRIPT


def test_http_transcriptions_multipart(mock_http):
    wav = _tiny_wav_bytes()
    boundary = "Boundary-testmock"
    body = b"\r\n".join(
        [
            f"--{boundary}".encode(),
            b'Content-Disposition: form-data; name="file"; filename="clip.wav"',
            b"Content-Type: audio/wav",
            b"",
            wav,
            f"--{boundary}".encode(),
            b'Content-Disposition: form-data; name="model"',
            b"",
            MOCK_STT_MODEL_ID.encode(),
            f"--{boundary}--".encode(),
            b"",
        ]
    )
    req = Request(
        mock_http + "/v1/audio/transcriptions",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    assert data["text"] == DEFAULT_TRANSCRIPT


def test_http_models_lists_stt_id(mock_http):
    with urlopen(mock_http + "/v1/models", timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    ids = [row["id"] for row in data["data"]]
    assert MOCK_STT_MODEL_ID in ids


_WRITER_OUTER = (
    "apply_content",
    "delegate_to_subagent",
    "get_tree",
)
_CALC_OUTER = (
    "sheet_list",
    "write_range",
    "delegate_to_subagent",
)
_INNER_PEER = (
    "peer_send_work",
    "peer_send_result",
    "workflow_finished",
    "research_list_nearby_files",
    "research_delegate_read",
)
_PEER_SYS = "Open peers: BudgetPeer.ods (uid=calc-uid, url=file:///tmp/BudgetPeer.ods, type=calc)."
_WRITER_SYS = "Open peers: Memo.odt (uid=writer-uid, url=file:///tmp/Memo.odt, type=writer)."


def _payload(user: str, tools: tuple[str, ...], *, system: str = "", prior: list[Any] | None = None) -> dict[str, Any]:
    messages: list[Any] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})
    messages.extend(prior or [])
    return {"messages": messages, "tools": _tools(*tools)}


def _tool_follow(name: str, content: str = '{"status":"ok","accepted":true,"envelope_kind":"work"}') -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": name, "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": content},
    ]


def test_parse_peer_envelope_and_catalog():
    wrapped = (
        "[Peer work from: Memo.odt | uid=writer-uid | url=file:///tmp/Memo.odt]\n\n"
        "Add a Total row."
    )
    env = parse_peer_envelope(wrapped)
    assert env is not None
    assert env["uid"] == "writer-uid"
    assert env.get("kind") == "work"
    peers = parse_peer_catalog(_PEER_SYS)
    assert peers and peers[0]["uid"] == "calc-uid"
    assert peers[0]["type"] == "calc"
    noisy = "Earlier uid=not-a-peer, url=file:///tmp/x.ods, type=calc.\n" + _PEER_SYS
    only_open = parse_peer_catalog(noisy)
    assert only_open and only_open[0]["uid"] == "calc-uid"
    assert all(p["uid"] != "not-a-peer" for p in only_open)


def test_peer_total_writer_outer_delegates_not_send_peer():
    """Outer main never calls peer send tools (#673 specialized-inner)."""
    out = decide_completion(
        _payload("Ask the budget workbook to add a Total row", _WRITER_OUTER, system=_PEER_SYS),
        MockLLMConfig(delay_ms=0),
    )
    assert out.tool_name == "delegate_to_subagent"
    assert (out.tool_args or {}).get("domain") == "document_research"
    names = [n for n, _a in completion_tool_calls(out)]
    assert "peer_send_work" not in names
    assert "peer_send_result" not in names


def test_peer_total_writer_inner_sends_then_finishes_immediately():
    cfg = MockLLMConfig(delay_ms=0)
    first = decide_completion(
        _payload("Ask the budget workbook to add a Total row", _INNER_PEER, system=_PEER_SYS),
        cfg,
    )
    assert first.tool_name == "peer_send_work"
    args = first.tool_args or {}
    assert args.get("document_url") == "calc-uid"
    assert "Total" in (args.get("message") or "")
    second = decide_completion(
        _payload(
            "Ask the budget workbook to add a Total row",
            _INNER_PEER,
            system=_PEER_SYS,
            prior=_tool_follow(
                "peer_send_work",
                '{"status":"ok","accepted":true,"envelope_kind":"work",'
                '"message":"Queued. You MUST call workflow_finished immediately."}',
            ),
        ),
        cfg,
    )
    assert second.tool_name == "workflow_finished"


@pytest.mark.parametrize(
    ("user_text", "cfg"),
    [
        pytest.param("wait after accepted then hang", MockLLMConfig(delay_ms=0, scenario="peer_wait"), id="scenario"),
        pytest.param("peer total", MockLLMConfig(delay_ms=0, peer_wait_after_accepted=True), id="flag"),
    ],
)
def test_peer_wait_after_accepted_never_finishes(user_text: str, cfg: MockLLMConfig):
    """Locks the Scrolly hang: specialized stays in the loop after accepted."""
    first = decide_completion(_payload(user_text, _INNER_PEER, system=_PEER_SYS), cfg)
    assert first.tool_name == "peer_send_work"
    stuck = decide_completion(
        _payload(user_text, _INNER_PEER, system=_PEER_SYS, prior=_tool_follow("peer_send_work")),
        cfg,
    )
    assert stuck.tool_name not in {"workflow_finished", "final_answer"}


def test_calc_envelope_writes_formula_then_delegates_reply():
    envelope = (
        "[Peer work from: Memo.odt | uid=writer-uid | url=file:///tmp/Memo.odt]\n\n"
        "Add a Total row under the numbers."
    )
    write = decide_completion(_payload(envelope, _CALC_OUTER, system=_WRITER_SYS), MockLLMConfig(delay_ms=0))
    assert write.tool_name == "write_range"
    assert "A4" in str((write.tool_args or {}).get("range"))
    delegate = decide_completion(
        _payload(envelope, _CALC_OUTER, system=_WRITER_SYS, prior=_tool_follow("write_range", '{"status":"ok"}')),
        MockLLMConfig(delay_ms=0),
    )
    assert delegate.tool_name == "delegate_to_subagent"
    assert (delegate.tool_args or {}).get("domain") == "document_research"
    assert "peer_send_result" in ((delegate.tool_args or {}).get("task") or "")
    assert "peer_send_work" not in [n for n, _a in completion_tool_calls(delegate)]


@pytest.mark.parametrize(
    "user_text",
    [
        pytest.param(
            "[Peer work from: Memo.odt | uid=writer-uid | url=file:///tmp/Memo.odt]\n\nAdd a Total row.",
            id="with_envelope",
        ),
        # Live P3: specialized receives the delegated Reply task rather than the raw peer envelope.
        pytest.param(
            "Reply to the peer envelope with peer_send_result: document_url=writer-uid "
            "message=<one HTML/result string> then finish immediately.",
            id="reply_task_without_envelope",
        ),
    ],
)
def test_calc_inner_reply_sends_peer_result_then_finishes(user_text: str):
    send = decide_completion(_payload(user_text, _INNER_PEER, system=_WRITER_SYS), MockLLMConfig(delay_ms=0))
    assert send.tool_name == "peer_send_result"
    assert "peer_ask_id" not in (send.tool_args or {})
    assert (send.tool_args or {}).get("document_url") == "writer-uid"
    finish = decide_completion(
        _payload(
            user_text,
            _INNER_PEER,
            system=_WRITER_SYS,
            prior=_tool_follow("peer_send_result", '{"status":"ok","accepted":true,"envelope_kind":"result"}'),
        ),
        MockLLMConfig(delay_ms=0),
    )
    assert finish.tool_name == "workflow_finished"


def test_writer_followup_applies_peer_reply():
    envelope = (
        "[Peer result from: BudgetPeer.ods | uid=calc-uid | url=file:///tmp/BudgetPeer.ods]\n\n"
        "Total row written at A4:B4."
    )
    out = decide_completion(_payload(envelope, _WRITER_OUTER), MockLLMConfig(delay_ms=0))
    assert out.tool_name == "apply_content"
    assert "peer_send_work" not in [n for n, _a in completion_tool_calls(out)]


def test_p3_scripted_writer_ramble_does_not_steal_calc_reply():
    """Same mock: Writer 'keep talking' rambles; Calc envelope still writes + replies."""
    cfg = MockLLMConfig(delay_ms=0)
    ramble = decide_completion(_payload("keep talking", _WRITER_OUTER), cfg)
    assert ramble.ramble_parts or (ramble.content and ramble.tool_name is None)
    assert "peer_send_work" not in [n for n, _a in completion_tool_calls(ramble)]
    envelope = (
        "[Peer work from: Memo.odt | uid=writer-uid | url=file:///tmp/Memo.odt]\n\n"
        "Add a Total row under the numbers."
    )
    write = decide_completion(_payload(envelope, _CALC_OUTER, system=_WRITER_SYS), cfg)
    assert write.tool_name == "write_range"
    reply = decide_completion(
        _payload(envelope, _CALC_OUTER, system=_WRITER_SYS, prior=_tool_follow("write_range", '{"status":"ok"}')),
        cfg,
    )
    assert reply.tool_name == "delegate_to_subagent"
    assert "peer_send_work" not in [n for n, _a in completion_tool_calls(reply)]


def test_scripted_rules_branch_writer_vs_calc():
    cfg = MockLLMConfig(
        delay_ms=0,
        rules=[
            CompletionRule(tools_any=("write_range",), tool_name="sheet_list", tool_args={}),
            CompletionRule(tools_any=("apply_content",), content="<p>writer branch</p>"),
        ],
    )
    calc = decide_completion(_payload("hello", _CALC_OUTER), cfg)
    writer = decide_completion(_payload("hello", _WRITER_OUTER), cfg)
    assert calc.tool_name == "sheet_list"
    assert writer.content and "writer branch" in writer.content


def test_decide_hook_wins_over_rules():
    def _hook(payload: dict[str, Any], config: MockLLMConfig) -> Completion:
        return Completion(content="<p>hooked</p>", finish_reason="stop")

    cfg = MockLLMConfig(
        delay_ms=0,
        decide_hook=_hook,
        rules=[CompletionRule(content="<p>rule</p>")],
    )
    out = decide_completion(_payload("hello", _WRITER_OUTER), cfg)
    assert out.content and "hooked" in out.content


def test_match_completion_rule_envelope_and_specialized():
    env_payload = _payload(
        "[Peer work from: A | uid=u | url=]\n\nHi",
        _INNER_PEER,
    )
    rule = CompletionRule(
        envelope=True, specialized=True, tool_name="peer_send_result", tool_args={"document_url": "u"}
    )
    hit = match_completion_rule(rule, env_payload)
    assert hit is not None and hit.tool_name == "peer_send_result"
    miss = match_completion_rule(CompletionRule(envelope=False, content="x"), env_payload)
    assert miss is None
    assert apply_scripted_rules(env_payload, MockLLMConfig(rules=[rule])) is not None


def test_drift_guard_argparse_dests():
    import argparse

    parser = build_parser()
    server_only = {"host", "port"}
    config_fields = set(MockLLMConfig.__dataclass_fields__.keys())
    arg_dests = {action.dest for action in parser._actions if action.dest != "help"}
    assert arg_dests - server_only <= config_fields

    dummy_dict: dict[str, Any] = {
        dest: 42 if dest in {"delay_ms", "port", "chunk_chars", "fail_after_chunks", "image_status"} else f"val_{dest}"
        for dest in arg_dests
    }
    dummy_dict["image_delay_s"] = 1.0
    dummy_dict["offline"] = True
    dummy_dict["always_research"] = True
    dummy_dict["sse_comments"] = True
    dummy_ns = argparse.Namespace(**dummy_dict)
    mapped_cfg = config_from_args(dummy_ns)
    for dest in arg_dests - server_only:
        assert getattr(mapped_cfg, dest) == dummy_dict[dest]


def test_table_scenario_returns_produce_table():
    cfg = MockLLMConfig(delay_ms=0)
    out = decide_completion({"messages": [{"role": "user", "content": "show a table"}]}, cfg)
    plain = decide_completion({"messages": [{"role": "user", "content": "hello"}]}, cfg)
    assert out.content is not None
    assert out.content.count("<tr>") == 4
    assert out.content != plain.content


def test_fail_native_audio_400_counter_only_spends_on_audio():
    cfg = MockLLMConfig(delay_ms=0, fail_native_audio_400_count=1)
    with _running_server(cfg) as base:
        chat = f"{base}/v1/chat/completions"
        hello_req = Request(
            chat,
            data=json.dumps({"model": MOCK_MODEL_ID, "messages": [{"role": "user", "content": "hello"}], "stream": False}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(hello_req, timeout=5) as resp:
            assert resp.status == 200
        assert cfg.fail_native_audio_400_count == 1

        audio_user = {
            "role": "user",
            "content": [{"type": "input_audio", "input_audio": {"data": "QQ==", "format": "wav"}}],
        }
        audio_req = Request(
            chat,
            data=json.dumps({"model": MOCK_MODEL_ID, "messages": [audio_user], "stream": False}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as err:
            urlopen(audio_req, timeout=5)
        assert err.value.code == 400
        assert cfg.fail_native_audio_400_count == 0

        with urlopen(audio_req, timeout=5) as resp:
            assert resp.status == 200


def test_consume_one_shot_concurrency():
    cfg = MockLLMConfig(fail_stt_404_count=20)
    results: list[bool] = []
    lock = threading.Lock()

    def worker():
        for _ in range(15):
            res = _consume_one_shot(cfg, "fail_stt_404_count")
            with lock:
                results.append(res)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert cfg.fail_stt_404_count == 0
    assert results.count(True) == 20
    assert results.count(False) == 10


def test_concurrent_stt_one_shot_404():
    cfg = MockLLMConfig(delay_ms=0, fail_stt_404_count=1)
    statuses: list[int] = []
    status_lock = threading.Lock()
    with _running_server(cfg) as base:
        stt = f"{base}/v1/audio/transcriptions"
        stt_data = json.dumps({"model": MOCK_STT_MODEL_ID, "input_audio": {"data": "QQ==", "format": "wav"}}).encode()

        def post_stt():
            req = Request(stt, data=stt_data, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urlopen(req, timeout=5) as resp:
                    with status_lock:
                        statuses.append(resp.status)
            except HTTPError as err:
                with status_lock:
                    statuses.append(err.code)

        t1 = threading.Thread(target=post_stt)
        t2 = threading.Thread(target=post_stt)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert sorted(statuses) == [200, 404]
    assert cfg.fail_stt_404_count == 0


@pytest.mark.parametrize(
    ("cfg_kwargs", "predicate"),
    [
        pytest.param(
            {"fail_image": "none"},
            lambda raw: json.loads(raw)["data"][0]["b64_json"].startswith("iVBORw0KGgo"),
            id="ok",
        ),
        pytest.param({"fail_image": "malformed"}, lambda raw: "not_base64" in raw, id="malformed"),
        pytest.param({"fail_image": "hang", "fail": "none"}, lambda raw: raw == "", id="hang"),
    ],
)
def test_image_generations_route_ok(cfg_kwargs: dict[str, Any], predicate: Any):
    cfg = MockLLMConfig(delay_ms=0, **cfg_kwargs)
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/images/generations",
            data=b'{"prompt": "cat"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            raw = resp.read().decode("utf-8")
            assert predicate(raw)


@pytest.mark.parametrize(
    ("cfg_kwargs", "req_body", "expected_status", "expected_substr"),
    [
        pytest.param(
            {"fail_image": "status", "image_status": 429},
            b'{"prompt": "cat"}',
            429,
            "mock image failure",
            id="status_429",
        ),
        pytest.param({}, b"not json", 400, "", id="bad_json"),
    ],
)
def test_image_generations_route_errors(
    cfg_kwargs: dict[str, Any],
    req_body: bytes,
    expected_status: int,
    expected_substr: str,
):
    cfg = MockLLMConfig(delay_ms=0, **cfg_kwargs)
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/images/generations",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as err:
            urlopen(req, timeout=5)
        assert err.value.code == expected_status
        if expected_substr:
            assert expected_substr in err.value.read().decode("utf-8")


def test_image_delay_sleep(monkeypatch):
    sleep_calls: list[float] = []
    monkeypatch.setattr("scripts.mock_llm_server.time.sleep", lambda s: sleep_calls.append(s))
    cfg = MockLLMConfig(delay_ms=0, image_delay_s=1.25)
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/images/generations",
            data=b'{"prompt": "cat"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        assert 1.25 in sleep_calls


def test_sse_content_pieces_per_piece_delay_and_on_stream_end(monkeypatch):
    sleep_calls: list[float] = []
    stream_events: list[tuple[int, bool]] = []
    monkeypatch.setattr("scripts.mock_llm_server.time.sleep", lambda s: sleep_calls.append(s))

    def _hook(_payload: dict[str, Any], _cfg: MockLLMConfig) -> Completion:
        return Completion(
            reasoning_pieces=[("thinkW1.0.0 ", 0.01)],
            content_pieces=[("tW1.0.0 ", 0.02), ("tW1.0.1 ", 0.05)],
            tool_name="get_tree",
            tool_args={"strategy": "heading_only"},
            finish_reason="tool_calls",
            on_stream_end=lambda written, completed: stream_events.append((written, completed)),
        )

    cfg = MockLLMConfig(delay_ms=0, decide_hook=_hook)
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": MOCK_MODEL_ID, "stream": True, "messages": [{"role": "user", "content": "Q-W1"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")

    assert "thinkW1.0.0 " in raw
    assert "tW1.0.0 " in raw
    assert "tW1.0.1 " in raw
    assert "get_tree" in raw
    assert "data: [DONE]" in raw
    assert sleep_calls[:3] == [0.01, 0.02, 0.05]
    assert len(stream_events) == 1 and stream_events[0][1] is True


def test_sse_hang_after_chunks_marks_stream_incomplete():
    stream_events: list[tuple[int, bool]] = []

    def _hook(_payload: dict[str, Any], _cfg: MockLLMConfig) -> Completion:
        return Completion(
            content_pieces=[("tW1.0.0 ", 0.0), ("tW1.0.1 ", 0.0), ("tW1.0.2 ", 0.0)],
            hang=True,
            hang_after_chunks=2,
            on_stream_end=lambda written, completed: stream_events.append((written, completed)),
        )

    cfg = MockLLMConfig(delay_ms=0, decide_hook=_hook)
    with _running_server(cfg) as base:
        req = Request(
            f"{base}/v1/chat/completions",
            data=json.dumps({"model": MOCK_MODEL_ID, "stream": True, "messages": [{"role": "user", "content": "Q-W1"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")

    assert "tW1.0.0 " in raw
    assert "tW1.0.1 " in raw
    assert "tW1.0.2 " not in raw
    assert "data: [DONE]" not in raw
    assert stream_events == [(2, False)]
