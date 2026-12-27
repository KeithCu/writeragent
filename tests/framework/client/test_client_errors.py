
from plugin.framework.client.errors import (
    format_http_error_response,
    append_zai_unknown_model_hint,
    format_context_window_label,
    is_local_model_server_crash,
    local_model_overflow_message,
    stream_error_message,
)
import pytest


class TestZaiUnknownModelHint:

    def test_hint_on_general_endpoint_unknown_model(self):
        msg = "HTTP Error 400 from AI Provider: Bad Request. Unknown Model"
        err_body = '{"error":{"code":"1211","message":"Unknown Model, please check the model code."}}'
        out = append_zai_unknown_model_hint(msg, err_body, "/api/paas/v4/chat/completions", "zai", "glm-5.2")
        assert out != msg
        assert out.startswith(msg)
        assert "glm-5.2" in out

    @pytest.mark.parametrize(
        "value, value_2, value_3",
        [
            pytest.param("/api/coding/paas/v4/chat/completions", "zai", "glm-5.2", id="test_no_hint_on_coding_endpoint"),
            pytest.param("/api/paas/v4/chat/completions", "openai", "gpt-4o", id="test_no_hint_for_other_providers"),
        ],
    )
    def test_no_hint_on_coding_endpoint(self, value, value_2, value_3):
        msg = "HTTP Error 400"
        err_body = '{"error":{"code":"1211","message":"Unknown Model"}}'
        out = append_zai_unknown_model_hint(msg, err_body, value, value_2, value_3)
        assert out == msg

class TestLlamaServerOverflowSentence:
    """Issue #570: sidebar sentence names overflow; no raw HTTP 500 dict."""

    _CRASH_BODY = (
        '{"error":{"message":"llama-server process has terminated: '
        'exit status 0xc0000005: The instruction at 0xp referenced memory."}}'
    )

    def test_format_names_4k_when_window_known(self):
        msg = format_http_error_response(
            500, "Internal Server Error", self._CRASH_BODY, context_window=4096
        )
        assert "4K" in msg
        assert "HTTP Error 500" not in msg
        assert "0xc0000005" not in msg
        assert "{'status'" not in msg

    def test_format_without_window_still_explains_overflow(self):
        msg = format_http_error_response(500, "Internal Server Error", self._CRASH_BODY)
        assert msg == local_model_overflow_message()
        assert "too-small context" in msg
        assert "HTTP Error 500" not in msg

    def test_generic_500_keeps_provider_detail(self):
        body = '{"error":{"message":"boom"}}'
        msg = format_http_error_response(500, "Internal Server Error", body)
        assert "HTTP Error 500" in msg
        assert "boom" in msg

    def test_markers_detected(self):
        assert is_local_model_server_crash(self._CRASH_BODY)
        assert is_local_model_server_crash("truncating input prompt limit=4095")
        assert is_local_model_server_crash("model runner has unexpectedly stopped, this may be caused by resource limitations")
        assert not (is_local_model_server_crash("HTTP Error 500 from AI Provider: boom"))

    def test_ollama_020_crash_formatted_as_overflow(self):
        body = '{"error":"model runner has unexpectedly stopped, this may be caused by resource limitations"}'
        msg = format_http_error_response(500, "Internal Server Error", body, 4096)
        assert msg == local_model_overflow_message(4096)
        assert "HTTP Error 500" not in msg
        assert "model runner has unexpectedly stopped" not in msg

    def test_format_context_window_label_overflow(self):
        assert format_context_window_label(float("inf")) is None
        assert format_context_window_label(float("-inf")) is None
        assert format_context_window_label("inf") is None
        assert format_context_window_label(float("nan")) is None
        assert format_context_window_label(4096) == "4K"
        assert format_context_window_label("8192") == "8K"


class TestStreamErrorMessage:
    """stream_error_message decodes wire error payloads into display strings."""

    def test_dict_error_with_message(self):
        assert stream_error_message({"error": {"message": "Invalid model"}}) == "Invalid model"

    def test_dict_error_with_type_fallback(self):
        assert stream_error_message({"error": {"type": "permission_denied"}}) == "permission_denied"

    def test_string_error(self):
        assert stream_error_message({"error": "Service Unavailable"}) == "Service Unavailable"

    def test_type_error_event(self):
        assert stream_error_message({"type": "error"}) == "error"
        assert stream_error_message({"type": "overloaded_error"}) == "overloaded_error"
        assert stream_error_message({"type": "error", "message": "boom", "code": "server_error"}) == "boom"

    def test_responses_failed_event(self):
        assert stream_error_message({"type": "response.failed", "response": {"error": {"message": "Invalid call"}}}) == "Invalid call"
        assert stream_error_message({"type": "response.failed", "response": {"error": {"code": "rate_limit"}}}) == "rate_limit"
        assert stream_error_message({"type": "response.failed"}) == "response.failed"
        assert stream_error_message({"type": "response.incomplete"}) is None
        assert stream_error_message({"type": "response.completed"}) is None

    def test_empty_or_null_error_returns_none(self):
        assert stream_error_message({}) is None
        assert stream_error_message({"error": None}) is None
        assert stream_error_message({"error": {}}) is None
        assert stream_error_message({"error": ""}) is None
        assert stream_error_message({"type": "message_delta"}) is None


def test_is_400_input_validation_uses_status():
    from plugin.framework.client.errors import is_400_input_validation

    assert is_400_input_validation({
        "code": "HTTP_ERROR",
        "message": "HTTP Error 400 from AI Provider: Bad Request",
        "details": {"status": 400},
    }) is True

    assert is_400_input_validation({
        "code": "HTTP_ERROR",
        "message": "HTTP Error 400 from AI Provider: Bad Request input validation",
        "details": {"status": 500},
    }) is False

    assert is_400_input_validation("HTTP Error 400 bad request input validation") is False

    assert is_400_input_validation({
        "code": "HTTP_ERROR",
        "message": "HTTP Error 400 from AI Provider: Bad Request",
        "details": {"status": True},
    }) is False


def test_529_empty_reason_joins_message():
    msg = format_http_error_response(529, "", '{"error":{"message":"Overloaded"}}')
    assert msg == "HTTP Error 529 from AI Provider. Overloaded"
    assert ": . " not in msg


def test_429_detail_has_single_period():
    msg = format_http_error_response(429, "Too Many Requests", '{"error":{"message":"Overloaded"}}')
    assert msg == "Rate limited (429). Wait a moment and try again. Overloaded"
    assert "try again.." not in msg


def test_nonzero_reason_unchanged():
    msg = format_http_error_response(500, "Internal Server Error", '{"error":{"message":"boom"}}')
    assert msg == "HTTP Error 500 from AI Provider: Internal Server Error. boom"


def test_source_label_replaces_ai_provider():
    msg = format_http_error_response(500, "Internal Server Error", "", source="https://lite.duckduckgo.com")
    assert msg == "HTTP Error 500 from https://lite.duckduckgo.com: Internal Server Error"


def test_parse_provider_envelope_redacts_path_secret_and_query():
    from plugin.framework.client.errors import parse_provider_envelope
    from plugin.framework.errors import NetworkError

    secret_uuid = "123e4567-e89b-12d3-a456-426614174000"
    with pytest.raises(NetworkError) as exc_info:
        parse_provider_envelope(b"[]", f"/s/{secret_uuid}/v1/chat/completions?key=secret")
    assert exc_info.value.code == "BAD_RESPONSE"
    assert secret_uuid not in exc_info.value.details["url"]
    assert "secret" not in exc_info.value.details["url"]
    assert exc_info.value.details["url"] == "/s/<redacted>/v1/chat/completions"


def test_full_url_for_request_path_redacts_userinfo_and_path_secret():
    from plugin.framework.client.errors import _full_url_for_request_path

    secret_uuid = "123e4567-e89b-12d3-a456-426614174000"
    out = _full_url_for_request_path(
        "https://user:topsecret@proxy.example",
        f"/s/{secret_uuid}/v1/models/gemini-3.1-pro-preview:generateContent?key=k",
    )
    assert out == "https://proxy.example/s/<redacted>/v1/models/gemini-3.1-pro-preview:generateContent"


def test_full_url_for_request_path_redacts_path_without_leading_slash():
    from plugin.framework.client.errors import _full_url_for_request_path

    secret_uuid = "123e4567-e89b-12d3-a456-426614174000"
    out = _full_url_for_request_path(
        f"u:topsecret@h.example/s/{secret_uuid}",
        f"topsecret@h.example/s/{secret_uuid}/v1/chat/completions?key=k",
    )
    assert out == "h.example/s/<redacted>/v1/chat/completions"


def test_parse_provider_envelope_redacts_path_secret():
    from plugin.framework.client.errors import parse_provider_envelope
    from plugin.framework.errors import NetworkError

    secret_uuid = "123e4567-e89b-12d3-a456-426614174000"
    with pytest.raises(NetworkError) as exc_info:
        parse_provider_envelope(
            f'{{"error": {{"message": "no route /s/{secret_uuid}/v1/x"}}}}'.encode("utf-8"),
            f"/s/{secret_uuid}/v1/x",
            api_key="",
        )
    assert exc_info.value.code == "STREAM_ERROR"
    assert secret_uuid not in str(exc_info.value)


def test_parse_provider_envelope_replaces_lone_surrogates():
    from plugin.framework.client.errors import parse_provider_envelope
    from plugin.framework.errors import NetworkError

    raw = rb'{"choices": [{"message": {"content": "mid \ud83c x end \uD83C"}}]}'
    parsed = parse_provider_envelope(raw, "/v1/chat/completions")
    content = parsed["choices"][0]["message"]["content"]
    assert content == "mid \ufffd x end \ufffd"
    content.encode("utf-8")

    err_raw = rb'{"error": {"message": "bad \ud83c"}}'
    with pytest.raises(NetworkError) as exc_info:
        parse_provider_envelope(err_raw, "/v1/chat/completions")
    assert exc_info.value.code == "STREAM_ERROR"
    assert str(exc_info.value) == "bad \ufffd"
    str(exc_info.value).encode("utf-8")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"error":{"message":"bad char \\ud83c in input"}}', "HTTP Error 400 from AI Provider: Bad Request. bad char \ufffd in input"),
        ('{"error":"plain \\ud83c string"}', "HTTP Error 400 from AI Provider: Bad Request. plain \ufffd string"),
    ],
)
def test_format_http_error_response_replaces_lone_surrogates(body, expected):
    msg = format_http_error_response(400, "Bad Request", body)
    assert msg == expected
    msg.encode("utf-8")


def test_parse_provider_envelope_deep_surrogate_raises_bad_response():
    from plugin.framework.client.errors import parse_provider_envelope
    from plugin.framework.errors import NetworkError

    raw = ('{"choices":[{"message":{"content":"x"}}],"x":' + "[" * 3000 + r'"\ud83c"' + "]" * 3000 + "}").encode("utf-8")
    with pytest.raises(NetworkError) as exc_info:
        parse_provider_envelope(raw, "/v1/chat/completions")
    assert exc_info.value.code == "BAD_RESPONSE"
