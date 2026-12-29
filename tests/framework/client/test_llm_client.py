# Edge cases adapted from LiteLLM (BerriAI/litellm) streaming_handler.py; class docstrings cite the source anchors.
import json
import logging
import socket
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

import plugin.framework.client.llm_client as llm_client_mod
from plugin.framework.client.llm_client import LlmClient
from plugin.framework.client.response_normalizers import normalize_message_content
from plugin.framework.client.stream_normalizer import reasoning_replay_from_assistant_response
from plugin.framework.errors import NetworkError
from plugin.framework.log_redaction import LOG_REDACT_SECRET_PLACEHOLDER
from plugin.framework.send_cancellation import SendCancellation
from tests.harness.strip_bundle import is_release_build, skip_if_release_build


def _make_sse_lines(*chunks, done=True):
    """Build SSE byte lines from chunk dicts. Used to mock response stream."""
    lines = []
    for c in chunks:
        lines.append(b"data: " + json.dumps(c).encode() + b"\n")
    if done:
        lines.append(b"data: [DONE]\n")
    return lines


def _make_chat_chunk(content="", delta=None, finish_reason=None):
    """One choices[0] chunk for chat completions."""
    d = delta if delta is not None else {}
    if content:
        d = dict(d)
        d["content"] = content
    choice = {"delta": d}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return {"choices": [choice]}


def _mock_connection_with_sse_lines(sse_lines):
    """Return a mock HTTPConnection that getresponse() yields sse_lines when iterated."""
    conn = MagicMock()
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.getheader.return_value = None
    response.read.return_value = b""
    response.__iter__ = lambda self: iter(sse_lines)
    conn.getresponse.return_value = response
    return conn


class TestStreamingBasic:
    """Basic streaming behavior (LiteLLM-equivalent: SSE parsing, [DONE], comments)."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {
            "endpoint": "http://127.0.0.1:5000",
            "model": "test",
            "request_timeout": 60,
        }

    def test_basic_streaming(self):
        """Happy path: two content chunks then [DONE]."""
        chunks = [
            _make_chat_chunk(content="Hello"),
            _make_chat_chunk(content=" world"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        content_parts = []

        client._run_streaming_loop(
            "POST", "/v1/chat/completions", b"{}", {},
            content_parts.append,
        )
        assert content_parts == ["Hello", " world"]

    def test_sse_no_space_after_colon(self):
        """SSE line 'data:{...}' without space after colon is still parsed.
        LiteLLM: streaming_handler.py ~L1280 _strip_sse_data_from_chunk (Sagemaker format).
        """
        chunk = _make_chat_chunk(content="ok")
        # No space after "data:"
        lines = [b"data:" + json.dumps(chunk).encode() + b"\n", b"data: [DONE]\n"]
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        content_parts = []
        client._run_streaming_loop(
            "POST", "/v1/chat/completions", b"{}", {},
            content_parts.append,
        )
        assert content_parts == ["ok"]

    def test_sse_comment_lines_skipped(self):
        """Lines starting with ':' are skipped (OpenRouter heartbeats)."""
        chunks = [
            _make_chat_chunk(content="x"),
        ]
        lines = [b": OPENROUTER PROCESSING\n"]
        lines.extend(_make_sse_lines(*chunks))
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        content_parts = []
        client._run_streaming_loop(
            "POST", "/v1/chat/completions", b"{}", {},
            content_parts.append,
        )
        assert content_parts == ["x"]

    def test_malformed_json_skipped(self):
        """Garbled payload is skipped; subsequent chunks are processed."""
        lines = [
            b"data: not valid json\n",
            *_make_sse_lines(_make_chat_chunk(content="fine")),
        ]
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        content_parts = []
        client._run_streaming_loop(
            "POST", "/v1/chat/completions", b"{}", {},
            content_parts.append,
        )
        assert content_parts == ["fine"]


class TestStreamingFinishReasonError:
    """finish_reason='error' should raise. LiteLLM: streaming_handler.py ~L736."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_finish_reason_error_raises(self):
        """Chunk with finish_reason='error' raises Exception."""
        chunk = _make_chat_chunk(content="", finish_reason="error")
        lines = _make_sse_lines(chunk)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        with pytest.raises(Exception) as ctx:
            client._run_streaming_loop(
                "POST", "/v1/chat/completions", b"{}", {},
                lambda t: None,
            )
        # API re-raises with format_error_message(); user sees friendly text
        assert "finish_reason=error" in str(ctx.value)


class TestStreamingRepeatedChunks:
    """Repeated identical content chunks raise (infinite loop). LiteLLM: streaming_handler.py ~L198, issue #5158."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_repeated_chunks_raises(self):
        """Many identical content chunks raise Exception."""
        # Default REPEATED_STREAMING_CHUNK_LIMIT in api.py is 20
        chunks = [_make_chat_chunk(content="repeat") for _ in range(21)]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        with pytest.raises(Exception) as ctx:
            client._run_streaming_loop(
                "POST", "/v1/chat/completions", b"{}", {},
                lambda t: None,
            )
        assert "repeating" in str(ctx.value).lower()


class TestNormalizeDelta:
    """Mistral/Azure compat: None role, None tool type, None function.arguments.
    LiteLLM: streaming_handler.py ~L847 (role), ~L853 (type), ~L820 (arguments).
    """

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_tool_none_arguments_normalized(self):
        """Streamed tool_call with function.arguments=None becomes '' after accumulate_delta + normalize."""
        # One chunk with tool_calls and arguments None (Azure); after normalize, accumulate_delta gets ""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "foo", "arguments": None}},
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="stop"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
        )
        assert result.get("tool_calls") is not None
        assert len(result["tool_calls"]) == 1
        fn = result["tool_calls"][0].get("function") or {}
        # Normalized from None to ""
        assert "arguments" in fn
        assert fn["arguments"] == ""

    def test_tool_none_type_normalized(self):
        """Streamed tool_call with type=None becomes 'function' (Mistral)."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "type": None, "function": {"name": "bar", "arguments": ""}},
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="stop"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "bar", "description": "y"}}],
        )
        assert result.get("tool_calls") is not None
        assert len(result["tool_calls"]) == 1
        assert result["tool_calls"][0].get("type") == "function"

    def test_role_none_normalized(self):
        """Delta with role=None is normalized to 'assistant' (Mistral)."""
        chunks = [
            {
                "choices": [{
                    "delta": {"role": None, "content": "ok"},
                }],
            },
            _make_chat_chunk(content="", finish_reason="stop"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
        )
        # Delta had role=None; normalize_delta sets role='assistant' before accumulate_delta.
        assert normalize_message_content(result.get("content")) == "ok"


class TestFinishReasonRemap:
    """finish_reason='stop' with tool_calls present -> 'tool_calls'. LiteLLM: streaming_handler.py ~L970."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_finish_reason_stop_with_tool_calls_remapped(self):
        """When finish_reason is 'stop' but tool_calls exist, result has finish_reason='tool_calls'."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {"index": 0, "id": "c1", "type": "function", "function": {"name": "f", "arguments": ""}},
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="stop"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "f", "description": "d"}}],
        )
        assert result["finish_reason"] == "tool_calls"
        assert result.get("tool_calls") is not None


class TestStreamingComplexDeltas:
    """Mixed content and tool_calls, and chunking irregularities."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_mixed_content_and_tool_calls_ordering(self):
        """Provider emits partial content before tool_calls; ensure both are accumulated correctly."""
        chunks = [
            {
                "choices": [{
                    "delta": {"role": "assistant", "content": "I will use "},
                }],
            },
            {
                "choices": [{
                    "delta": {"content": "the tool now."},
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "foo", "arguments": "{\""}},
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": "arg\": \"val\"}"}},
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="tool_calls"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "do something"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
        )

        assert result["content"] == "I will use the tool now."
        assert result["finish_reason"] == "tool_calls"
        assert result.get("tool_calls") is not None
        assert len(result["tool_calls"]) == 1
        assert result["tool_calls"][0]["function"]["name"] == "foo"
        assert result["tool_calls"][0]["function"]["arguments"] == '{"arg": "val"}'

    def test_stream_google_tool_calls_without_index(self):
        """Google OpenAI-compat SSE chunks omit `index` on parallel tool calls."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "page_get_objects", "arguments": '{"page":0}'},
                            },
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {
                                "id": "call_7244459947610570831",
                                "type": "function",
                                "function": {"name": "page_get_objects", "arguments": '{"page":0}'},
                            },
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="tool_calls"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "inspect page 0"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "page_get_objects", "description": "x"}}],
        )

        assert result.get("error") is None
        assert result["finish_reason"] == "tool_calls"
        calls = result.get("tool_calls")
        assert calls is not None
        assert len(calls) == 2
        assert calls[0]["id"] == "call_1"
        assert calls[0]["function"] == {"name": "page_get_objects", "arguments": '{"page":0}'}
        assert calls[1]["id"] == "call_7244459947610570831"
        assert calls[1]["function"] == {"name": "page_get_objects", "arguments": '{"page":0}'}

    def test_stream_replays_two_signed_reasoning_blocks_separately(self):
        """OpenRouter streams with two signed reasoning.text blocks replay each block with its own signature."""
        chunks = [
            {
                "choices": [{
                    "delta": {
                        "role": "assistant",
                        "reasoning": "First block",
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "First ", "format": "anthropic-claude-v1", "index": 0},
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "block", "format": "anthropic-claude-v1", "index": 0},
                            {"type": "reasoning.text", "signature": "sig-0", "format": "anthropic-claude-v1", "index": 0},
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "reasoning": "Second block",
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "Second block", "format": "anthropic-claude-v1", "index": 1},
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "reasoning_details": [
                            {"type": "reasoning.text", "signature": "sig-1", "format": "anthropic-claude-v1", "index": 1},
                        ],
                    },
                }],
            },
            {
                "choices": [{
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "foo", "arguments": "{}"}},
                        ],
                    },
                }],
            },
            _make_chat_chunk(content="", finish_reason="tool_calls"),
        ]
        lines = _make_sse_lines(*chunks)
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

        result = client.stream_request_with_tools(
            [{"role": "user", "content": "think twice"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
        )

        expected = [
            {
                "type": "reasoning.text",
                "text": "First block",
                "format": "anthropic-claude-v1",
                "index": 0,
                "signature": "sig-0",
            },
            {
                "type": "reasoning.text",
                "text": "Second block",
                "format": "anthropic-claude-v1",
                "index": 1,
                "signature": "sig-1",
            },
        ]
        assert result["reasoning_details"] == expected
        assert reasoning_replay_from_assistant_response(result) == {"reasoning_details": expected}


def _mock_error_connection(status, reason, body):
    """Return a mock HTTPConnection that simulates a non-200 response with a body."""
    conn = MagicMock()
    response = MagicMock()
    response.status = status
    response.reason = reason
    response.getheader.return_value = None
    response.read.return_value = body
    conn.getresponse.return_value = response
    return conn


class TestStreamingHttpErrors:
    """Test non-200 HTTP error envelope parsing."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def test_http_error_envelope_parsing(self):
        """Confirm HTTP error bodies are converted into friendly UI exception messages."""
        client = LlmClient(self.config, self.ctx)

        # Scenario 1: JSON body with detailed error
        json_error_body = b'{"error": {"message": "Model not found"}}'
        client._transport.get_connection = lambda: _mock_error_connection(404, "Not Found", json_error_body)

        with pytest.raises(Exception) as ctx:
            client._run_streaming_loop(
                "POST", "/v1/chat/completions", b"{}", {},
                lambda t: None,
            )
        # `format_error_message` operates on the string for generic Exception,
        # meaning it outputs what `format_http_error_response` built, which is
        # "HTTP Error <status>: <reason>. <detail>"
        assert str(ctx.value) == "HTTP Error 404 from AI Provider: Not Found. Model not found"

        # Scenario 2: Non-JSON body (e.g., HTML or plain text)
        plain_error_body = b"Internal Server Error: Database Down"
        client._transport.get_connection = lambda: _mock_error_connection(500, "Internal Server Error", plain_error_body)

        with pytest.raises(Exception) as ctx:
            client._run_streaming_loop(
                "POST", "/v1/chat/completions", b"{}", {},
                lambda t: None,
            )
        assert str(ctx.value) == "HTTP Error 500 from AI Provider: Internal Server Error.\nProvider Response:\nInternal Server Error: Database Down"


def test_streaming_tool_calls_skip_redaction_when_debug_disabled(monkeypatch):
    skip_if_release_build("log.debug stripped in release bundle (sync retry redacts outside log.debug, so it stays)")
    import logging

    import plugin.framework.client.llm_client as llm_client_mod

    chunks = [
        {
            "choices": [{
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {"index": 0, "id": "call_1", "type": "function", "function": {"name": "foo", "arguments": '{"a": 1}'}},
                    ],
                },
            }],
        },
        _make_chat_chunk(content="", finish_reason="tool_calls"),
    ]
    lines = _make_sse_lines(*chunks)
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    redact_calls = []
    real_redact = llm_client_mod.redact_sensitive_payload_for_log

    def spy_redact(obj):
        redact_calls.append(obj)
        return real_redact(obj)

    monkeypatch.setattr(llm_client_mod, "redact_sensitive_payload_for_log", spy_redact)
    client_logger = logging.getLogger("plugin.framework.client.llm_client")
    old_level = client_logger.level
    try:
        client_logger.setLevel(logging.INFO)
        client = LlmClient(config, MagicMock())
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
        )
        assert result.get("tool_calls") is not None
        assert redact_calls == []

        client_logger.setLevel(logging.DEBUG)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
        client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
        )
        assert any(isinstance(c, list) and c and c[0].get("id") == "call_1" for c in redact_calls)
    finally:
        client_logger.setLevel(old_level)


def test_sync_retry_skips_redaction_when_debug_disabled(monkeypatch):
    import logging

    import plugin.framework.client.llm_client as llm_client_mod

    config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}
    messages = [{"role": "user", "content": "retry-secret-check"}]
    redact_calls = []
    real_redact = llm_client_mod.redact_sensitive_payload_for_log

    def spy_redact(obj):
        redact_calls.append(obj)
        return real_redact(obj)

    monkeypatch.setattr(llm_client_mod, "redact_sensitive_payload_for_log", spy_redact)
    client_logger = logging.getLogger("plugin.framework.client.llm_client")
    old_level = client_logger.level

    def fake_exchange(_method, _path, _body, _headers, *, on_retry=None, **_kwargs):
        if on_retry is not None:
            on_retry()
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    try:
        client_logger.setLevel(logging.INFO)
        client = LlmClient(config, MagicMock())
        monkeypatch.setattr(client, "_exchange_json", fake_exchange)
        result = client.request_with_tools(messages, max_tokens=100, stream=False)
        assert result["content"] == "ok"
        assert redact_calls == []

        client_logger.setLevel(logging.DEBUG)
        result = client.request_with_tools(messages, max_tokens=100, stream=False)
        assert result["content"] == "ok"
        assert any(c is messages for c in redact_calls)
    finally:
        client_logger.setLevel(old_level)


@pytest.mark.parametrize("raw_finish", ("stop", "tool_calls"))
def test_sync_all_phantom_tool_calls_do_not_return_tool_calls_finish_reason(monkeypatch, raw_finish):
    """Sync reply whose tool_calls are all empty-name phantoms returns tool_calls=None and finish_reason='stop'."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}
    phantom_calls = [{"id": "", "type": "function", "function": {"name": "", "arguments": "{}"}}]

    client = LlmClient(config, MagicMock())
    monkeypatch.setattr(
        client,
        "_exchange_json",
        lambda *_a, **_kw: {
            "choices": [{"message": {"role": "assistant", "content": "done", "tool_calls": phantom_calls}, "finish_reason": raw_finish}]
        },
    )
    result = client.request_with_tools([{"role": "user", "content": "hi"}], max_tokens=100, stream=False)
    assert result["tool_calls"] is None
    assert result["finish_reason"] == "stop"


def test_sync_hermes_all_phantom_tool_calls_do_not_return_tool_calls_finish_reason(monkeypatch):
    """Hermes fallback parser output with only empty-name phantoms strips markup and returns tool_calls=None, finish_reason='stop'."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test-model", "request_timeout": 60}
    client = LlmClient(config, MagicMock())
    monkeypatch.setattr(
        client,
        "_exchange_json",
        lambda *_a, **_kw: {
            "choices": [
                {
                    "message": {"role": "assistant", "content": '<tool_call>{"name": "", "arguments": {}}</tool_call>'},
                    "finish_reason": "stop",
                }
            ]
        },
    )
    result = client.request_with_tools([{"role": "user", "content": "hi"}], max_tokens=100, stream=False)
    assert result["tool_calls"] is None
    assert result["content"] == ""
    assert result["finish_reason"] == "stop"


def test_sync_all_phantom_tool_calls_allows_hermes_fallback(monkeypatch):
    """All-phantom native tool_calls coalesce to None before the Hermes fallback gate."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test-model", "request_timeout": 60}
    client = LlmClient(config, MagicMock())
    monkeypatch.setattr(
        client,
        "_exchange_json",
        lambda *_a, **_kw: {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": '<tool_call>{"name": "lookup", "arguments": {"q": "x"}}</tool_call>',
                        "tool_calls": [{"id": "", "type": "function", "function": {"name": "", "arguments": "{}"}}],
                    },
                    "finish_reason": "stop",
                }
            ]
        },
    )
    result = client.request_with_tools([{"role": "user", "content": "hi"}], max_tokens=100, stream=False)
    assert result["finish_reason"] == "tool_calls"
    assert result["tool_calls"] is not None
    assert len(result["tool_calls"]) == 1
    assert result["tool_calls"][0]["function"]["name"] == "lookup"


@pytest.mark.parametrize("raw_finish", ("stop", "tool_calls"))
def test_stream_all_phantom_tool_calls_return_stop(raw_finish):
    """Streaming reply whose tool_calls are all empty-name phantoms returns tool_calls=None and finish_reason='stop'."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}
    lines = _make_sse_lines(
        {
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 0, "id": "", "type": "function", "function": {"name": "", "arguments": "{}"}}
                    ]
                },
                "finish_reason": raw_finish,
            }]
        }
    )
    client = LlmClient(config, MagicMock())
    client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
    result = client.stream_request_with_tools(
        [{"role": "user", "content": "hi"}],
        max_tokens=100,
        tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
    )
    assert result["tool_calls"] is None
    assert result["finish_reason"] == "stop"


def test_stream_debug_log_redacts_split_tool_call_arguments(caplog):
    """Streaming tool_calls debug log runs after coalescing so split secret JSON fragments are redacted."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}
    lines = _make_sse_lines(
        {
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 0, "id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"api_key": "sk-ab'}}
                    ]
                },
                "finish_reason": None,
            }]
        },
        {
            "choices": [{
                "delta": {
                    "tool_calls": [
                        {"index": 1, "id": "", "type": "function", "function": {"name": "", "arguments": 'cdef"}'}}
                    ]
                },
                "finish_reason": "tool_calls",
            }]
        },
    )
    client = LlmClient(config, MagicMock())
    client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
    with caplog.at_level(logging.DEBUG, logger="plugin.framework.client.llm_client"):
        client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "f", "description": "x"}}],
        )
    records = [r for r in caplog.records if "accumulated tool_calls" in r.getMessage()]
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "sk-ab" not in msg
    assert LOG_REDACT_SECRET_PLACEHOLDER in msg


@pytest.mark.parametrize("finish_reason", ("length", "content_filter"))
@pytest.mark.parametrize(
    "native_tool_calls",
    (
        None,
        [{"id": "", "type": "function", "function": {"name": "", "arguments": "{}"}}],
    ),
)
def test_sync_truncated_hermes_markup_is_not_a_tool_call(monkeypatch, native_tool_calls, finish_reason):
    """A truncated reply with unclosed <tool_call> markup must not be parsed into a tool call."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test-model", "request_timeout": 60}
    client = LlmClient(config, MagicMock())
    message: dict[str, object] = {
        "role": "assistant",
        "content": 'ok <tool_call>{"name": "insert_text", "arguments": {"text": "half of the cla',
    }
    if native_tool_calls is not None:
        message["tool_calls"] = native_tool_calls
    monkeypatch.setattr(
        client,
        "_exchange_json",
        lambda *_a, **_kw: {
            "choices": [
                {
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ]
        },
    )
    result = client.request_with_tools([{"role": "user", "content": "hi"}], max_tokens=100, stream=False)
    assert result["tool_calls"] is None
    assert result["finish_reason"] == finish_reason
    assert "<tool_call>" in result["content"]


_PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA"
_IMAGE_TOOLS = [{"type": "function", "function": {"name": "image_get", "parameters": {"type": "object", "properties": {}}}}]


def _tool_image_history(with_image: bool) -> list[dict]:
    messages: list[dict] = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "look"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "image_get", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "text result"},
    ]
    if with_image:
        messages += [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "image_get", "arguments": "{}"}}]},
            {
                "role": "tool",
                "tool_call_id": "c2",
                "content": [
                    {"type": "text", "text": "{\"image\":\"x\"}"},
                    {"type": "image_url", "image_url": {"url": _PNG}},
                ],
            },
        ]
    return messages


def _items(body: dict) -> list:
    """Request history items. Responses keeps them in ``input``; other hosts use ``messages``."""
    return body["input"] if "input" in body else body["messages"]


def _chat_body(endpoint: str, model: str, *, with_image: bool) -> dict:
    client = LlmClient({"endpoint": endpoint, "api_key": "sk-test", "model": model}, MagicMock())
    _method, _path, body, _headers = client.make_chat_request(
        _tool_image_history(with_image),
        max_tokens=50,
        tools=_IMAGE_TOOLS,
        prepend_dev_build_system_prefix=False,
    )
    return json.loads(body)


def _strip_cache_control(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_cache_control(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_strip_cache_control(v) for v in value]
    return value


def _dumps(items: list) -> list[str]:
    # cache_control moves to the latest turn on non-streaming multi-turn Anthropic
    # requests and is excluded from Anthropic's cached prefix match.
    return [json.dumps(_strip_cache_control(item), separators=(",", ":")) for item in items]


def _last_tool_result(messages: list) -> dict:
    found = None
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                found = part
    assert found is not None
    return found


@pytest.mark.parametrize(
    ("endpoint", "model"),
    [
        ("https://api.openai.com", "gpt-6"),
        ("https://api.anthropic.com", "claude-sonnet-5-5"),
    ],
)
def test_tool_image_keeps_earlier_request_items_identical(endpoint: str, model: str) -> None:
    """A new tool-result image must not rewrite earlier request items.

    OpenAI Responses keeps the image in function_call_output. Anthropic keeps
    an image block in the tool_result. Both leave the earlier prefix identical.
    """
    earlier = _items(_chat_body(endpoint, model, with_image=False))
    later_body = _chat_body(endpoint, model, with_image=True)
    later = _items(later_body)
    assert _dumps(earlier) == _dumps(later[: len(earlier)])
    if "input" in later_body:
        output = later[-1]["output"]
        assert any(isinstance(part, dict) and part.get("type") == "input_image" for part in output)
    else:
        content = _last_tool_result(later)["content"]
        assert any(isinstance(part, dict) and part.get("type") == "image" for part in content)


def test_chat_completions_moves_tool_image_to_user_message() -> None:
    """Chat Completions tool rows are text-only, so the image moves onto the user row."""
    messages = _chat_body("https://api.openai.com", "gpt-4o", with_image=True)["messages"]
    user = messages[1]
    assert user["role"] == "user"
    assert any(isinstance(part, dict) and part.get("type") == "image_url" for part in user["content"])
    tool = messages[-1]
    assert tool["role"] == "tool"
    content = tool["content"]
    parts = content if isinstance(content, list) else []
    assert not any(isinstance(part, dict) and part.get("type") == "image_url" for part in parts)
    assert _PNG not in json.dumps(tool["content"])


def test_stream_usage_only_chunk_feeds_finish_log_cache_read(caplog):
    """Regression: finish log cache_read ignored usage-only (choices: []) chunks produced by include_usage."""
    config = {"endpoint": "http://127.0.0.1:5000", "model": "test-model", "request_timeout": 60}
    client = LlmClient(config, MagicMock())
    chunks = [
        {
            "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "f", "arguments": '{"a":'}}]}, "finish_reason": None}],
            "usage": None,
        },
        {
            "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}, "finish_reason": "tool_calls"}],
            "usage": None,
        },
        {
            "choices": [],
            "usage": {"prompt_tokens": 50, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 32}},
        },
    ]
    lines = _make_sse_lines(*chunks)
    client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)

    with caplog.at_level(logging.INFO, logger="plugin.framework.client.llm_client"):
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "f", "description": "x"}}],
        )

    assert result["tool_calls"][0]["function"]["arguments"] == '{"a":1}'
    assert result["finish_reason"] == "tool_calls"
    assert result["usage"]["prompt_tokens_details"]["cached_tokens"] == 32
    if not is_release_build():  # log.info call site is stripped in release bundles
        finish_records = [r for r in caplog.records if r.getMessage().startswith("LLM response stream finished")]
        assert len(finish_records) == 1
        assert finish_records[0].args[-1] == 32


def test_sync_length_with_only_thinking_retries_once_at_low_effort(monkeypatch):
    config = {
        "endpoint": "https://api.anthropic.com/v1",
        "api_key": "test-key",
        "model": "claude-sonnet-5-5",
        "reasoning_effort": "high",
        "request_timeout": 60,
    }
    client = LlmClient(config, MagicMock())
    bodies = []
    responses = iter([
        {
            "id": "msg_1",
            "type": "message",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}],
            "stop_reason": "max_tokens",
            "usage": {"output_tokens": 16384, "output_tokens_details": {"thinking_tokens": 16384}},
        },
        {
            "id": "msg_2",
            "type": "message",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": "done"}],
            "stop_reason": "end_turn",
            "usage": {"output_tokens": 5},
        },
    ])

    def fake_exchange(_method, _path, body, _headers, **_kwargs):
        bodies.append(json.loads(body))
        return next(responses)

    monkeypatch.setattr(client, "_exchange_json", fake_exchange)
    caller_extra = {"keep": 1}
    result = client.request_with_tools(
        [{"role": "user", "content": "hi"}],
        max_tokens=16384,
        stream=False,
        chat_extra=caller_extra,
    )

    assert len(bodies) == 2
    assert bodies[0]["output_config"] == {"effort": "high"}
    assert bodies[1]["output_config"] == {"effort": "low"}
    assert result["content"] == "done"
    assert caller_extra == {"keep": 1}


def test_stream_length_with_only_reasoning_retries_once_at_low_effort(caplog):
    config = {
        "endpoint": "https://api.deepseek.com",
        "api_key": "test-key",
        "model": "deepseek-reasoner",
        "reasoning_effort": "max",
        "request_timeout": 60,
    }
    client = LlmClient(config, MagicMock())
    conns = [
        _mock_connection_with_sse_lines(
            _make_sse_lines(
                {"choices": [{"delta": {"reasoning_content": "hmm"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "length"}]},
            )
        ),
        _mock_connection_with_sse_lines(
            _make_sse_lines(
                {"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]},
            )
        ),
    ]
    conns_iter = iter(conns)
    client._transport.get_connection = lambda: next(conns_iter)

    with caplog.at_level(logging.WARNING, logger="plugin.framework.client.llm_client"):
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=16384,
        )

    assert result["content"] == "done"
    first_body = json.loads(conns[0].request.call_args.kwargs["body"])
    second_body = json.loads(conns[1].request.call_args.kwargs["body"])
    assert first_body["reasoning_effort"] == "max"
    assert second_body["reasoning_effort"] == "low"
    retry_warnings = [r for r in caplog.records if "retrying once at low reasoning effort" in r.getMessage()]
    assert len(retry_warnings) == 1


@pytest.mark.parametrize(
    "case",
    ["partial_content", "tool_call", "minimal", "low", "body_override", "stopped"],
)
def test_no_low_effort_retry(monkeypatch, caplog, case: str):
    config = {
        "endpoint": "https://api.anthropic.com/v1",
        "api_key": "test-key",
        "model": "claude-sonnet-5-5",
        "reasoning_effort": "high",
        "request_timeout": 60,
    }
    client = LlmClient(config, MagicMock())
    calls = 0

    def fake_exchange(_method, _path, _body, _headers, **_kwargs):
        nonlocal calls
        calls += 1
        if case == "stopped":
            client.stop()
        if case == "partial_content":
            content_blocks = [{"type": "text", "text": "partial"}]
        elif case == "tool_call":
            content_blocks = [{"type": "tool_use", "id": "t1", "name": "f", "input": {}}]
        else:
            content_blocks = [{"type": "thinking", "thinking": "", "signature": "x"}]
        return {
            "id": "msg_1",
            "type": "message",
            "model": "claude-sonnet-5-5",
            "content": content_blocks,
            "stop_reason": "max_tokens",
            "usage": {"output_tokens": 100},
        }

    monkeypatch.setattr(client, "_exchange_json", fake_exchange)
    kwargs = {"stream": False}
    if case == "minimal":
        kwargs["chat_extra"] = {"reasoning": {"effort": "minimal"}}
    elif case == "low":
        kwargs["chat_extra"] = {"reasoning": {"effort": "low"}}
    elif case == "body_override":
        kwargs["body_override"] = "{}"

    with caplog.at_level(logging.WARNING, logger="plugin.framework.client.llm_client"):
        client.request_with_tools([{"role": "user", "content": "hi"}], max_tokens=100, **kwargs)
    assert calls == 1
    assert not [r for r in caplog.records if "retrying once at low reasoning effort" in r.getMessage()]


@pytest.mark.parametrize("stream", [False, True])
def test_request_with_tools_pre_cancelled_without_api_key_returns_stop(stream: bool):
    from plugin.framework.send_cancellation import SendCancellation

    config = {
        "endpoint": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "request_timeout": 60,
    }
    client = LlmClient(config, MagicMock())
    cancel = SendCancellation()
    cancel.cancel()

    result = client.request_with_tools(
        [{"role": "user", "content": "hi"}],
        max_tokens=100,
        stream=stream,
        cancel=cancel,
    )

    assert result["finish_reason"] == "stop"
    assert result["content"] == ""
    assert result["tool_calls"] is None
    assert result["model"] == "gpt-4o-mini"


def test_stream_completion_retries_thinking_only_reply_at_low_effort():
    config = {
        "endpoint": "https://api.anthropic.com/v1",
        "api_key": "test-key",
        "model": "claude-sonnet-5-5",
        "request_timeout": 60,
    }
    client = LlmClient(config, MagicMock())
    conns = [
        _mock_connection_with_sse_lines(
            _make_sse_lines(
                {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}},
                {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
                {"type": "message_stop"},
                done=False,
            )
        ),
        _mock_connection_with_sse_lines(
            _make_sse_lines(
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "done"}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
                done=False,
            )
        ),
    ]
    conns_iter = iter(conns)
    client._transport.get_connection = lambda: next(conns_iter)

    appended: list[str] = []
    finish = client.stream_completion("prompt", "system", 1000, append_callback=appended.append)

    assert appended == ["done"]
    assert finish == "stop"
    second_body = json.loads(conns[1].request.call_args.kwargs["body"])
    assert second_body["output_config"] == {"effort": "low"}


class TestSplitSurrogates:
    """UTF-16 surrogate halves split across SSE JSON chunks are joined; lone halves become U+FFFD."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config = {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 60}

    def _stream(self, lines):
        client = LlmClient(self.config, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
        content_parts: list[str] = []
        thinking_parts: list[str] = []
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x"}}],
            append_callback=content_parts.append,
            append_thinking_callback=thinking_parts.append,
        )
        return content_parts, thinking_parts, result

    def test_split_emoji_in_content_thinking_and_tool_arguments(self):
        lines = [
            rb'data: {"choices":[{"delta":{"reasoning_content":"Think \ud83c"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"reasoning_content":"\udf89 ok"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"content":"Party \uD83C"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"content":"\uDF89"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"content":" time"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"foo","arguments":"{\"t\":\"\ud83c"}}]}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\udf89\"}"}}]}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}' + b"\n",
            b"data: [DONE]\n",
        ]
        content_parts, thinking_parts, result = self._stream(lines)

        assert "".join(content_parts) == "Party 🎉 time"
        assert result["content"] == "Party 🎉 time"
        assert "".join(thinking_parts) == "Think 🎉 ok"
        assert result["reasoning_content"] == "Think 🎉 ok"
        assert result["tool_calls"][0]["function"]["arguments"] == '{"t":"🎉"}'

    def test_interleaved_parallel_tool_calls_keep_halves_separate(self):
        lines = [
            rb'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c0","type":"function","function":{"name":"foo","arguments":"{\"a\":\"\ud83c"}}]}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"c1","type":"function","function":{"name":"bar","arguments":"{\"b\":\"x\"}"}}]}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\udf89\"}"}}]}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}' + b"\n",
            b"data: [DONE]\n",
        ]
        _c, _t, result = self._stream(lines)

        by_id = {tc["id"]: tc["function"]["arguments"] for tc in result["tool_calls"]}
        assert by_id == {"c0": '{"a":"🎉"}', "c1": '{"b":"x"}'}

    @pytest.mark.parametrize(
        ("endpoint", "model", "lines"),
        [
            (
                "https://api.openai.com/v1",
                "gpt-6",
                [
                    rb'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","call_id":"c0","name":"foo"}}' + b"\n",
                    rb'data: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","call_id":"c1","name":"foo"}}' + b"\n",
                    rb'data: {"type":"response.function_call_arguments.delta","output_index":0,"delta":"{\"a\":\"\ud83c"}' + b"\n",
                    rb'data: {"type":"response.function_call_arguments.delta","output_index":1,"delta":"{\"b\":1}"}' + b"\n",
                    rb'data: {"type":"response.function_call_arguments.delta","output_index":0,"delta":"\udf89\"}"}' + b"\n",
                    rb'data: {"type":"response.completed","response":{"status":"completed"}}' + b"\n",
                ],
            ),
            (
                "https://api.anthropic.com/v1",
                "claude-opus-5-6",
                [
                    rb'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"c0","name":"foo","input":{}}}' + b"\n",
                    rb'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"c1","name":"foo","input":{}}}' + b"\n",
                    rb'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\"a\":\"\ud83c"}}' + b"\n",
                    rb'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"b\":1}"}}' + b"\n",
                    rb'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"\udf89\"}"}}' + b"\n",
                    rb'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}' + b"\n",
                    rb'data: {"type":"message_stop"}' + b"\n",
                ],
            ),
        ],
        ids=["responses", "anthropic"],
    )
    def test_interleaved_output_items_keep_halves_separate(self, endpoint, model, lines):
        client = LlmClient({"endpoint": endpoint, "api_key": "k", "model": model, "request_timeout": 60}, self.ctx)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x", "parameters": {"type": "object"}}}],
            append_callback=lambda _text: None,
        )

        by_id = {tc["id"]: tc["function"]["arguments"] for tc in result["tool_calls"]}
        assert by_id == {"c0": '{"a":"🎉"}', "c1": '{"b":1}'}

    def test_thinking_and_usage_chunks_between_content_halves(self):
        lines = [
            rb'data: {"choices":[{"delta":{"content":"Party \ud83c"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{"content":"","reasoning_content":"pause"}}]}' + b"\n",
            rb'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}' + b"\n",
            rb'data: {"choices":[{"delta":{"content":"\udf89 time"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
            b"data: [DONE]\n",
        ]
        content_parts, thinking_parts, result = self._stream(lines)

        assert "".join(content_parts) == "Party 🎉 time"
        assert result["content"] == "Party 🎉 time"
        assert "".join(thinking_parts) == "pause"
        assert result["usage"]["prompt_tokens"] == 3

    def test_responses_trailing_high_half_does_not_leak_into_tool_arguments(self):
        config = {"endpoint": "https://api.openai.com/v1", "api_key": "k", "model": "gpt-6", "request_timeout": 60}
        client = LlmClient(config, self.ctx)
        lines = [
            rb'data: {"type":"response.output_text.delta","output_index":0,"delta":"Done \ud83c"}' + b"\n",
            rb'data: {"type":"response.output_text.done","output_index":0,"text":"Done \ud83c"}' + b"\n",
            rb'data: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","call_id":"c1","name":"foo"}}' + b"\n",
            rb'data: {"type":"response.function_call_arguments.delta","output_index":1,"delta":"{\"a\":1}"}' + b"\n",
            rb'data: {"type":"response.function_call_arguments.done","output_index":1,"arguments":"{\"a\":1}"}' + b"\n",
            rb'data: {"type":"response.completed","response":{"status":"completed"}}' + b"\n",
        ]
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines(lines)
        content_parts: list[str] = []
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            tools=[{"type": "function", "function": {"name": "foo", "description": "x", "parameters": {"type": "object"}}}],
            append_callback=content_parts.append,
        )

        assert "".join(content_parts) == "Done "
        assert result["content"] == "Done"
        assert result["tool_calls"][0]["function"]["arguments"] == '{"a":1}'

    def test_deeply_nested_chunk_with_surrogate_escape_is_skipped(self):
        deep = b'{"choices":[{"delta":{"content":"hi \\ud83c\\udf89"}}],"x":' + b"[" * 3000 + b"]" * 3000 + b"}"
        lines = [
            b"data: " + deep + b"\n",
            rb'data: {"choices":[{"delta":{"content":"ok"}}]}' + b"\n",
            rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
            b"data: [DONE]\n",
        ]
        content_parts, _thinking, result = self._stream(lines)

        assert "".join(content_parts) == "ok"
        assert result["content"] == "ok"

    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            (
                [
                    rb'data: {"choices":[{"delta":{"content":"a\ud83cb"}}]}' + b"\n",
                    rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
                    b"data: [DONE]\n",
                ],
                "a\ufffdb",
            ),
            (
                [
                    rb'data: {"choices":[{"delta":{"content":"a\udf89b"}}]}' + b"\n",
                    rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
                    b"data: [DONE]\n",
                ],
                "a\ufffdb",
            ),
            (
                [
                    rb'data: {"choices":[{"delta":{"content":"Party \ud83c"}}]}' + b"\n",
                    rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
                    b"data: [DONE]\n",
                ],
                "Party ",
            ),
            (
                [
                    rb'data: {"choices":[{"delta":{"content":"Party \ud83c"}}]}' + b"\n",
                    rb'data: {"choices":[{"delta":{"content":" ok"}}]}' + b"\n",
                    rb'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}' + b"\n",
                    b"data: [DONE]\n",
                ],
                "Party  ok",
            ),
        ],
    )
    def test_lone_surrogate_encodes_to_utf8(self, lines, expected):
        content_parts, _thinking, result = self._stream(lines)

        cb = "".join(content_parts)
        cb.encode("utf-8")
        result["content"].encode("utf-8")
        assert cb == expected
        # strip_think_tags strips leading/trailing whitespace on the assembled result.
        assert result["content"] == expected.strip()


class _LocalSseServer:
    """Minimal single-thread loopback HTTP server for streaming Stop and tail tests."""

    def __init__(self, handler, *, max_requests: int = 4):
        self._handler = handler
        self._max_requests = max_requests
        self._stop = threading.Event()
        self.requests: list[bytes] = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self._srv.settimeout(0.2)
        self.port = self._srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def _serve(self) -> None:
        idx = 0
        while not self._stop.is_set() and idx < self._max_requests:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(1.0)
                req = b""
                while b"\r\n\r\n" not in req:
                    try:
                        part = conn.recv(4096)
                    except OSError:
                        break
                    if not part:
                        break
                    req += part
                # Drain any remaining Content-Length bytes so the client never sees RST on close.
                if b"\r\n\r\n" in req:
                    head, body = req.split(b"\r\n\r\n", 1)
                    cl = 0
                    for line in head.split(b"\r\n")[1:]:
                        if line.lower().startswith(b"content-length:"):
                            cl = int(line.split(b":", 1)[1].strip())
                    while len(body) < cl:
                        try:
                            part = conn.recv(4096)
                        except OSError:
                            break
                        if not part:
                            break
                        body += part
                    req = head + b"\r\n\r\n" + body
                self.requests.append(req)
                conn.settimeout(None)
                self._handler(conn, idx, self._stop)
                idx += 1

    def __enter__(self) -> "_LocalSseServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=5)


def _chunked(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


def _sse_data(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode("utf-8") + b"\n\n"


class TestStreamStopAndTail:
    """Real-socket regression tests for Stop on silent servers and broken/silent stream tails."""

    @staticmethod
    def _client(endpoint: str, *, timeout: int = 30) -> LlmClient:
        return LlmClient(
            {"endpoint": endpoint, "model": "test", "request_timeout": timeout},
            MagicMock(),
            register_with_send=False,
        )

    @pytest.mark.parametrize("mode", ["connection_close", "chunked"])
    def test_stop_on_silent_server_closes_socket_and_returns_stop(self, mode: str):
        chunk_seen = threading.Event()
        server_saw_close = threading.Event()
        worker_done = threading.Event()
        outcome: dict[str, object] = {}

        first_sse = _sse_data(_make_chat_chunk(content="hi"))

        def handler(conn, _idx, stop_event):
            if mode == "connection_close":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Connection: close\r\n\r\n" + first_sse
                )
            else:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n" + _chunked(first_sse)
                )
            conn.settimeout(0.2)
            while not stop_event.is_set():
                try:
                    if conn.recv(4096) == b"":
                        server_saw_close.set()
                        return
                except TimeoutError:
                    continue
                except OSError:
                    server_saw_close.set()
                    return

        with _LocalSseServer(handler, max_requests=1) as srv:
            client = self._client(srv.endpoint, timeout=30)

            def run():
                try:
                    outcome["result"] = client.stream_request_with_tools(
                        [{"role": "user", "content": "hi"}],
                        max_tokens=100,
                        append_callback=lambda _t: chunk_seen.set(),
                    )
                except BaseException as exc:
                    outcome["error"] = exc
                finally:
                    worker_done.set()

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                assert chunk_seen.wait(timeout=5), "client never received first SSE chunk"
                client.stop()
                assert worker_done.wait(timeout=2), f"worker stayed blocked after Stop ({mode})"
                assert server_saw_close.wait(timeout=2), f"server never saw socket close ({mode})"
            finally:
                client.stop()
                thread.join(timeout=5)

        assert "error" not in outcome, f"unexpected error on Stop: {outcome.get('error')!r}"
        result = outcome["result"]
        assert isinstance(result, dict)
        assert result["finish_reason"] == "stop"

    def test_stop_during_chunked_attribute_error_returns_stop(self, monkeypatch, caplog):
        client = self._client("http://127.0.0.1:5000", timeout=30)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines([])

        def broken_iterate(_response):
            yield json.dumps(_make_chat_chunk(content="hi"))
            client.stop()
            raise AttributeError("'NoneType' object has no attribute 'close'")

        monkeypatch.setattr(llm_client_mod, "iterate_sse", broken_iterate)
        with caplog.at_level(logging.ERROR, logger="plugin.framework.client.llm_client"):
            result = client.stream_request_with_tools(
                [{"role": "user", "content": "hi"}],
                max_tokens=100,
            )

        assert result["finish_reason"] == "stop"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_stop_in_tail_after_tool_calls_returns_stop(self, monkeypatch):
        client = self._client("http://127.0.0.1:5000", timeout=30)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines([])
        tool = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "foo", "arguments": "{}"}}

        def stop_in_tail(_response):
            yield json.dumps(
                {
                    "id": "x",
                    "model": "t",
                    "choices": [{"index": 0, "delta": {"content": "Text", "tool_calls": [tool]}, "finish_reason": None}],
                }
            )
            yield json.dumps(_make_chat_chunk(finish_reason="tool_calls"))
            client.stop()

        monkeypatch.setattr(llm_client_mod, "iterate_sse", stop_in_tail)
        result = client.stream_request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
        )

        assert result["finish_reason"] == "stop"
        assert result["tool_calls"] is None
        assert result["content"] == "Text"

    def test_finish_reason_then_broken_chunked_body_keeps_reply_and_reuses_client(self):
        def handler(conn, idx, _stop_event):
            if idx == 0:
                payload = _sse_data(_make_chat_chunk(content="Hello", finish_reason="stop"))
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + _chunked(payload)
                    + b"10\r\ndata: x"
                )
            else:
                body = (
                    _chunked(_sse_data(_make_chat_chunk(content="Again", finish_reason="stop")))
                    + _chunked(b"data: [DONE]\n\n")
                    + b"0\r\n\r\n"
                )
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n" + body
                )

        with _LocalSseServer(handler, max_requests=2) as srv:
            client = self._client(srv.endpoint, timeout=30)
            first = client.stream_request_with_tools(
                [{"role": "user", "content": "one"}],
                max_tokens=100,
            )
            assert first["content"] == "Hello"
            assert first["finish_reason"] == "stop"
            assert len(srv.requests) == 1

            second = client.stream_request_with_tools(
                [{"role": "user", "content": "two"}],
                max_tokens=100,
            )
            assert second["content"] == "Again"
            assert second["finish_reason"] == "stop"
            assert len(srv.requests) == 2

    def test_finish_reason_then_silence_returns_after_tail_timeout(self, monkeypatch):
        monkeypatch.setattr(llm_client_mod, "STREAM_TAIL_TIMEOUT_SEC", 0.2)
        client_closed_first: list[bool] = []
        handler_done = threading.Event()

        def handler(conn, idx, _stop_event):
            if idx == 0:
                payload = _sse_data(_make_chat_chunk(content="Complete", finish_reason="stop"))
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Connection: close\r\n\r\n" + payload
                )
                conn.settimeout(2.0)
                try:
                    client_closed_first.append(conn.recv(1) == b"")
                except TimeoutError:
                    client_closed_first.append(False)
                finally:
                    handler_done.set()
            else:
                body = (
                    _chunked(_sse_data(_make_chat_chunk(content="Next", finish_reason="stop")))
                    + _chunked(b"data: [DONE]\n\n")
                    + b"0\r\n\r\n"
                )
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n" + body
                )

        with _LocalSseServer(handler, max_requests=2) as srv:
            client = self._client(srv.endpoint, timeout=30)
            first = client.stream_request_with_tools(
                [{"role": "user", "content": "one"}],
                max_tokens=100,
            )
            assert first["content"] == "Complete"
            assert first["finish_reason"] == "stop"
            assert len(srv.requests) == 1
            assert handler_done.wait(timeout=3.0)
            assert client_closed_first == [True]

            second = client.stream_request_with_tools(
                [{"role": "user", "content": "two"}],
                max_tokens=100,
            )
            assert second["content"] == "Next"
            assert second["finish_reason"] == "stop"
            assert len(srv.requests) == 2

    def test_finish_reason_still_receives_trailing_usage_and_done(self, monkeypatch):
        monkeypatch.setattr(llm_client_mod, "STREAM_TAIL_TIMEOUT_SEC", 1.0)
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

        def handler(conn, _idx, _stop_event):
            body = (
                _chunked(_sse_data(_make_chat_chunk(content="Hi", finish_reason="stop")))
                + _chunked(_sse_data({"choices": [], "usage": usage}))
                + _chunked(b"data: [DONE]\n\n")
                + b"0\r\n\r\n"
            )
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n" + body
            )

        with _LocalSseServer(handler, max_requests=1) as srv:
            client = self._client(srv.endpoint, timeout=30)
            result = client.stream_request_with_tools(
                [{"role": "user", "content": "hi"}],
                max_tokens=100,
            )

        assert result["content"] == "Hi"
        assert result["finish_reason"] == "stop"
        assert result["usage"] == usage

    def test_done_then_broken_chunked_body_keeps_reply_and_closes_connection(self):
        def handler(conn, _idx, _stop_event):
            body = (
                _chunked(_sse_data(_make_chat_chunk(content="Done")))
                + _chunked(b"data: [DONE]\n\n")
                + b"10\r\ndata: x"
            )
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n" + body
            )

        with _LocalSseServer(handler, max_requests=1) as srv:
            client = self._client(srv.endpoint, timeout=30)
            result = client.stream_request_with_tools(
                [{"role": "user", "content": "hi"}],
                max_tokens=100,
            )

        assert result["content"] == "Done"
        assert len(srv.requests) == 1
        assert client._transport._persistent_conn is None

    def test_cut_before_finish_reason_raises_after_emit(self):
        def handler(conn, _idx, _stop_event):
            payload = _sse_data(_make_chat_chunk(content="Partial"))
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                + _chunked(payload)
                + b"10\r\ndata: x"
            )

        with _LocalSseServer(handler, max_requests=1) as srv:
            client = self._client(srv.endpoint, timeout=5)
            with pytest.raises(NetworkError) as err:
                client.stream_request_with_tools(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=100,
                )

        assert err.value.code == "CONNECTION_LOST"
        assert len(srv.requests) == 1

    def test_cut_before_emit_retries_and_succeeds(self):
        def handler(conn, idx, _stop_event):
            if idx == 0:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + _chunked(b": keepalive\n\n")
                    + b"10\r\ndata: x"
                )
            else:
                body = (
                    _chunked(_sse_data(_make_chat_chunk(content="Recovered", finish_reason="stop")))
                    + _chunked(b"data: [DONE]\n\n")
                    + b"0\r\n\r\n"
                )
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n" + body
                )

        with _LocalSseServer(handler, max_requests=2) as srv:
            client = self._client(srv.endpoint, timeout=5)
            result = client.stream_request_with_tools(
                [{"role": "user", "content": "hi"}],
                max_tokens=100,
            )

        assert result["content"] == "Recovered"
        assert result["finish_reason"] == "stop"
        assert len(srv.requests) == 2

    @pytest.mark.parametrize("status", [200, 500])
    @pytest.mark.parametrize("mode", ["connection_close", "content_length", "chunked"])
    def test_non_streaming_stop_on_silent_body_returns_stop(self, status: int, mode: str, caplog):
        headers_sent = threading.Event()
        outcome: dict[str, object] = {}
        status_line = b"HTTP/1.1 200 OK\r\n" if status == 200 else b"HTTP/1.1 500 Internal Server Error\r\n"
        framing_headers = {
            "connection_close": b"Connection: close\r\n\r\n",
            "content_length": b"Content-Length: 50\r\n\r\n",
            "chunked": b"Transfer-Encoding: chunked\r\n\r\n",
        }

        def handler(conn, _idx, stop_event):
            conn.sendall(status_line + b"Content-Type: application/json\r\n" + framing_headers[mode])
            headers_sent.set()
            conn.settimeout(0.2)
            while not stop_event.is_set():
                try:
                    if conn.recv(4096) == b"":
                        return
                except TimeoutError:
                    continue
                except OSError:
                    return

        with _LocalSseServer(handler, max_requests=1) as srv:
            cancel = SendCancellation()
            client = LlmClient(
                {"endpoint": srv.endpoint, "model": "test", "request_timeout": 30},
                MagicMock(),
                cancel=cancel,
            )

            def run():
                try:
                    outcome["result"] = client.request_with_tools(
                        [{"role": "user", "content": "hi"}],
                        max_tokens=100,
                        stream=False,
                        cancel=cancel,
                    )
                except BaseException as exc:
                    outcome["error"] = exc

            with caplog.at_level(logging.ERROR, logger="plugin.framework.client"):
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                try:
                    assert headers_sent.wait(timeout=5), f"server never sent headers ({status} {mode})"
                    time.sleep(0.05)
                    cancel.cancel()
                    thread.join(timeout=5)
                    assert not thread.is_alive(), f"non-streaming Stop stayed blocked ({status} {mode})"
                finally:
                    cancel.cancel()
                    client.close_connection()
                    thread.join(timeout=5)

        assert "error" not in outcome, f"unexpected error on non-streaming Stop ({status} {mode}): {outcome.get('error')!r}"
        result = outcome["result"]
        assert isinstance(result, dict)
        assert result["finish_reason"] == "stop"
        assert result["tool_calls"] is None
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize("finish_reason", ["tool_calls", "length"])
    def test_stop_after_tool_calls_or_length_clears_tool_calls(self, finish_reason: str, monkeypatch):
        cancel = SendCancellation()
        client = LlmClient(
            {"endpoint": "http://127.0.0.1:5000", "model": "test", "request_timeout": 30},
            MagicMock(),
            cancel=cancel,
            register_with_send=False,
        )
        tool = {"id": "call_1", "type": "function", "function": {"name": "foo", "arguments": "{}"}}
        envelope = {
            "id": "chatcmpl-1",
            "model": "test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Text", "tool_calls": [tool]},
                    "finish_reason": finish_reason,
                }
            ],
        }

        def fake_exchange(*_args, **_kwargs):
            cancel.cancel()
            return envelope

        monkeypatch.setattr(client, "_exchange_json", fake_exchange)
        result = client.request_with_tools(
            [{"role": "user", "content": "hi"}],
            max_tokens=100,
            stream=False,
            cancel=cancel,
        )

        assert result["finish_reason"] == "stop"
        assert result["tool_calls"] is None

    def test_stop_on_truncated_sse_payload_does_not_log_json_error(self, monkeypatch, caplog):
        client = self._client("http://127.0.0.1:5000", timeout=30)
        client._transport.get_connection = lambda: _mock_connection_with_sse_lines([])

        def truncated_after_stop(_response):
            yield json.dumps(_make_chat_chunk(content="hi"))
            client.stop()
            yield '{"choices":[{"delta":'

        monkeypatch.setattr(llm_client_mod, "iterate_sse", truncated_after_stop)
        with caplog.at_level(logging.ERROR, logger="plugin.framework.client.llm_client"):
            result = client.stream_request_with_tools(
                [{"role": "user", "content": "hi"}],
                max_tokens=100,
            )

        assert result["finish_reason"] == "stop"
        assert result["content"] == "hi"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
