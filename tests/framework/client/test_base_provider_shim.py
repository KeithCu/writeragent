import json
import logging

import pytest

from plugin.framework.client.base_provider_shim import (
    BaseProviderShim,
    coerce_image_data_url,
    coerce_raw_b64,
    effort_payload,
    effort_value,
)


def test_parse_sync_response_null_usage():
    class DummyClient:
        def provider(self): return "generic"
        def endpoint(self): return "http://test"
        def api_path(self): return "/v1"
        def headers(self): return {}
    shim = BaseProviderShim(DummyClient())

    # When usage is None ("usage": null in JSON), it must normalize to {}
    resp_null_usage = {
        "choices": [{"message": {"role": "assistant", "content": "hello"}}],
        "usage": None,
    }
    _, _, _, usage, _, _ = shim.parse_sync_response(resp_null_usage)
    assert usage == {}

    # When usage is omitted entirely, it defaults to {}
    resp_no_usage = {
        "choices": [{"message": {"role": "assistant", "content": "hello"}}],
    }
    _, _, _, usage, _, _ = shim.parse_sync_response(resp_no_usage)
    assert usage == {}

    # When usage is present as a dict, it is returned intact
    resp_with_usage = {
        "choices": [{"message": {"role": "assistant", "content": "hello"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
    }
    _, _, _, usage, _, _ = shim.parse_sync_response(resp_with_usage)
    assert usage == {"prompt_tokens": 10, "completion_tokens": 20}

    # A non-list images value is ignored and normalized to [].
    content, _finish, _tools, _usage, images, _message = shim.parse_sync_response({"choices": [{"message": {"role": "assistant", "content": "hi", "images": "http://x"}}]})
    assert content == "hi"
    assert images == []
    assert shim.parse_image_responses(["nope"]) == []

    # Non-list tool_calls and non-dict usage are normalized to None and {};
    # otherwise a string tool_calls is truthy and rewrites finish_reason, and
    # a list usage crashes token accounting on .get.
    _content, _finish, tools, bad_usage, _images, _message = shim.parse_sync_response({"choices": [{"message": {"role": "assistant", "content": "hi", "tool_calls": "x"}}], "usage": ["not", "a", "dict"]})
    assert tools is None
    assert bad_usage == {}


def test_coerce_image_data_url_keeps_any_data_url():
    # Any existing data: or http(s): URL is returned unchanged without adding another prefix.
    assert coerce_image_data_url("data:application/octet-stream;base64,aaa") == "data:application/octet-stream;base64,aaa"
    assert coerce_image_data_url("data:image/jpeg;base64,abc") == "data:image/jpeg;base64,abc"
    assert coerce_image_data_url("https://example.com/a.png") == "https://example.com/a.png"
    assert coerce_image_data_url("HTTP://example.com/a.png") == "HTTP://example.com/a.png"
    assert coerce_image_data_url("HTTPS://example.com/a.png") == "HTTPS://example.com/a.png"
    # Raw selection bytes are PNG exports, so the label stays image/png.
    assert coerce_image_data_url(source_image="aaa") == "data:image/png;base64,aaa"


def test_coerce_raw_b64_rejects_http_url():
    # HTTP(S) URLs (any scheme case) are rejected because Ollama images[] and Gemini inlineData require raw base64.
    for url in ("https://example.com/a.png", "HTTP://example.com/a.png", "HTTPS://example.com/a.png"):
        with pytest.raises(ValueError, match="http"):
            coerce_raw_b64(url)
    assert coerce_raw_b64("data:image/png;base64,aaa") == "aaa"
    assert coerce_raw_b64(source_image="aaa") == "aaa"
    # A data URL with no comma stays the whole string.
    assert coerce_raw_b64("data:image/png;base64") == "data:image/png;base64"


class _DummyClient:
    def endpoint(self):
        return "http://test"

    def api_path(self):
        return "/v1"

    def headers(self):
        return {}


def test_image_payload_omits_size_when_axis_is_zero():
    # A zero width or height omits the size field instead of sending "0x512".
    shim = BaseProviderShim(_DummyClient())
    _method, _path, body, _headers = shim.build_image_request("cat", "flux", 0, 512)
    data = json.loads(body)
    assert "size" not in data
    assert data["prompt"] == "cat"
    assert data["response_format"] == "b64_json"

    _method, _path, body, _headers = shim.build_image_request("cat", "flux", 512, 0)
    assert "size" not in json.loads(body)


def test_parse_response_chunk_flattens_list_content():
    class DummyClient:
        def provider(self):
            return "generic"

        def endpoint(self):
            return "http://test"

        def api_path(self):
            return "/v1"

        def headers(self):
            return {}

    shim = BaseProviderShim(DummyClient())
    chunk = {"choices": [{"delta": {"content": [{"type": "text", "text": "hi"}]}}]}
    content, _finish, _thinking, _delta = shim.parse_response_chunk(chunk)
    assert content == "hi"


def test_parse_response_chunk_ignores_truthy_non_list_choices():
    shim = BaseProviderShim(_DummyClient())
    content, finish, thinking, delta = shim.parse_response_chunk({"choices": 1})
    assert (content, finish, thinking, delta) == ("", None, "", {})


def test_build_chat_request_openrouter_merges_chat_extra():
    class OpenRouterClient(_DummyClient):
        config = {"is_openrouter": True, "openrouter_chat_extra": {"provider": {"order": ["x"]}}}

        def provider(self):
            return "openrouter"

    shim = BaseProviderShim(OpenRouterClient())
    _method, _path, body, _headers = shim.build_chat_request(
        [{"role": "user", "content": "hi"}], 10, None, None, False, "m", None
    )
    payload = json.loads(body)
    assert payload["provider"] == {"order": ["x"]}


def test_build_image_request_refuses_source_image_and_image_url():
    from plugin.framework.client.anthropic_shim import AnthropicShim

    for shim_cls in (BaseProviderShim, AnthropicShim):
        shim = shim_cls(_DummyClient())
        with pytest.raises(ValueError, match="cannot edit"):
            shim.build_image_request("make it blue", "flux", 512, 512, source_image="b64data")
        with pytest.raises(ValueError, match="cannot edit"):
            shim.build_image_request("make it blue", "flux", 512, 512, image_url="https://example.com/a.png")

        # Create without a source keeps the standard OpenAI-compatible payload.
        method, path, body, _headers = shim.build_image_request("a cat", "flux", 512, 512)
        assert method == "POST"
        assert path.endswith("/images/generations")
        data = json.loads(body)
        assert data == {
            "prompt": "a cat",
            "n": 1,
            "response_format": "b64_json",
            "size": "512x512",
            "model": "flux",
        }


def test_parse_image_responses_returns_url_when_no_b64():
    shim = BaseProviderShim(_DummyClient())
    payload = {
        "data": [
            {"url": "https://cdn.example/a.png"},
            {"url": "HTTPS://cdn.example/upper.png"},
            {"b64_json": "abc", "url": "https://cdn.example/b.png"},
            {"url": ""},
            {"url": 5},
            {"url": "/rel.png"},
            {"url": "/renders/img.png?source=https://example.com"},
            {"url": "data:image/png;base64,xx"},
            {"url": 'data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg"/>'},
        ]
    }
    assert shim.parse_image_responses(payload) == [
        "https://cdn.example/a.png",
        "HTTPS://cdn.example/upper.png",
        "abc",
    ]


def test_stream_options_include_usage_only_on_streams_to_listed_hosts():
    """stream_options.include_usage is sent only on streamed requests to documented providers."""
    from plugin.framework.client.openai_shim import get_provider_shim_class

    class ProviderClient(_DummyClient):
        config: dict = {}

        def __init__(self, provider_name: str):
            self._provider_name = provider_name

        def provider(self) -> str:
            return self._provider_name

    msgs = [{"role": "user", "content": "hi"}]
    listed = ("openai", "ollama", "huggingface", "xai", "deepseek")
    unlisted = ("openrouter", "mistral", "nvidia", "groq", "together", "google", "cerebras", "zai", "lmstudio", "custom")

    for provider in listed:
        shim = get_provider_shim_class(provider)(ProviderClient(provider))
        model = "gpt-4.1-mini" if provider == "openai" else "m"
        _m, _p, body_stream, _h = shim.build_chat_request(msgs, 10, None, None, True, model, None)
        assert json.loads(body_stream)["stream_options"] == {"include_usage": True}

        _m, _p, body_sync, _h = shim.build_chat_request(msgs, 10, None, None, False, model, None)
        assert "stream_options" not in json.loads(body_sync)

    for provider in unlisted:
        shim = get_provider_shim_class(provider)(ProviderClient(provider))
        _m, _p, body_stream, _h = shim.build_chat_request(msgs, 10, None, None, True, "m", None)
        assert "stream_options" not in json.loads(body_stream)


@pytest.mark.parametrize(
    "provider",
    ["openai", "deepseek", "mistral", "google", "xai", "groq", "zai", "cerebras", "ollama", "custom", "openrouter"],
)
def test_effort_none_is_sent_where_documented(provider: str) -> None:
    expected = {"reasoning": {"effort": "none"}} if provider == "openrouter" else {"reasoning_effort": "none"}
    assert effort_payload(provider, "none") == expected


@pytest.mark.parametrize(
    ("provider", "level"),
    [
        ("anthropic", "none"),
        ("together", "none"),
        ("deepseek", "2"),
        ("openrouter", "0.5"),
        ("custom", "bogus"),
    ],
)
def test_effort_undocumented_value_is_logged_once(provider: str, level: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="plugin.framework.client.base_provider_shim"):
        assert effort_value(provider, level) == ""
        assert effort_value("deepseek", "") == ""

    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert level in msg
    assert provider in msg


def test_requested_effort_level_turns_numbers_into_text(caplog: pytest.LogCaptureFixture) -> None:
    class ConfigClient(_DummyClient):
        def __init__(self, reasoning_effort: object) -> None:
            self.config = {"reasoning_effort": reasoning_effort}

        def provider(self) -> str:
            return "custom"

    msgs = [{"role": "user", "content": "hi"}]

    # " None " normalizes to "none" and is sent on custom.
    shim_none = BaseProviderShim(ConfigClient(" None "))
    _m, _p, body_none, _h = shim_none.build_chat_request(msgs, 10, None, None, False, "m", None)
    assert json.loads(body_none)["reasoning_effort"] == "none"

    # Numeric effort (int or float) sends no effort field and logs once per request.
    for num in (2, 2.0):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="plugin.framework.client.base_provider_shim"):
            shim_num = BaseProviderShim(ConfigClient(num))
            _m, _p, body_num, _h = shim_num.build_chat_request(msgs, 10, None, None, False, "m", None)
        assert "reasoning_effort" not in json.loads(body_num)
        assert len(caplog.records) == 1
        assert str(num) in caplog.records[0].getMessage()

    # chat_extra beats config.
    shim_override = BaseProviderShim(ConfigClient("high"))
    _m, _p, body_override, _h = shim_override.build_chat_request(
        msgs, 10, None, None, False, "m", None, chat_extra={"reasoning": {"effort": "none"}}
    )
    assert json.loads(body_override)["reasoning_effort"] == "none"


def test_parallel_tool_calls_falls_back_to_schema_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework.config_schema import WriterAgentConfig

    class ConfiglessClient(_DummyClient):
        config: dict = {}

        def provider(self) -> str:
            return "custom"

    monkeypatch.setattr(WriterAgentConfig, "parallel_tool_calls", False)
    shim = BaseProviderShim(ConfiglessClient())
    tools = [{"type": "function", "function": {"name": "test_func", "parameters": {}}}]
    _m, _p, body, _h = shim.build_chat_request(
        [{"role": "user", "content": "hi"}], 10, None, tools, False, "m", None
    )
    assert json.loads(body)["parallel_tool_calls"] is False
