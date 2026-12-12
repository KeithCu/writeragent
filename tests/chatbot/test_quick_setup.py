"""Unit tests for quick_setup server detection and connection testing."""

from __future__ import annotations

from unittest.mock import patch

from plugin.chatbot.quick_setup import check_endpoint_connection
import plugin.framework.client.model_fetcher as model_fetcher
from plugin.framework.errors import NetworkError


def _ok_models(model_ids: list[str]) -> dict:
    return {"data": [{"id": mid} for mid in model_ids]}


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_success(mock_sync_request):
    """Test check_endpoint_connection successful 200 response."""
    mock_sync_request.return_value = _ok_models(["gpt-4o", "gpt-4o-mini"])

    ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-test")
    assert ok is True
    assert "✓ Connected successfully!" in msg
    assert models == ["gpt-4o", "gpt-4o-mini"]

    kwargs = mock_sync_request.call_args.kwargs
    headers = kwargs["headers"]
    assert "HTTP-Referer" not in headers
    assert kwargs["timeout"] == 3.5
    assert kwargs["connect_timeout"] == 3.5
    assert kwargs["max_bytes"] == model_fetcher.CATALOG_MAX_BYTES
    assert kwargs["parse_json"] is True
    assert kwargs["shared"] is False


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_openrouter_headers(mock_sync_request):
    """Test check_endpoint_connection sends OpenRouter identification headers."""
    from plugin.framework.constants import APP_REFERER, APP_TITLE

    mock_sync_request.return_value = _ok_models(["openai/gpt-oss-120b"])

    ok, msg, models = check_endpoint_connection("https://openrouter.ai/api", "sk-or-test")
    assert ok is True

    headers = mock_sync_request.call_args.kwargs["headers"]
    assert headers["HTTP-Referer"] == APP_REFERER
    assert headers["X-Title"] == APP_TITLE


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_auth_error(mock_sync_request):
    """Test check_endpoint_connection 401 Unauthorized."""
    mock_sync_request.side_effect = NetworkError(
        "HTTP Error 401",
        code="HTTP_ERROR",
        details={"url": "https://api.openai.com/v1/models", "status": 401},
    )

    ok, msg, models = check_endpoint_connection("https://api.openai.com", "bad-key")
    assert ok is False
    assert "401 Unauthorized" in msg
    assert models == []


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_not_found_error(mock_sync_request):
    """Test check_endpoint_connection 404 Not Found."""
    mock_sync_request.side_effect = NetworkError(
        "HTTP Error 404",
        code="HTTP_ERROR",
        details={"url": "https://api.openai.com/v1/models", "status": 404},
    )

    ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-test")
    assert ok is False
    assert "404" in msg
    assert models == []


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_http_error(mock_sync_request):
    """Test check_endpoint_connection non-401/404 HTTP error."""
    mock_sync_request.side_effect = NetworkError(
        "HTTP Error 500 from https://api.openai.com: Internal Server Error",
        code="HTTP_ERROR",
        details={"url": "https://api.openai.com/v1/models", "status": 500},
    )

    ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-test")
    assert ok is False
    assert msg.count("HTTP Error 500") == 1
    assert "Internal Server Error" in msg
    assert models == []


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_network_error(mock_sync_request):
    """Test check_endpoint_connection connection refused."""
    mock_sync_request.side_effect = NetworkError(
        "Connection refused",
        code="CONNECTION_ERROR",
        details={"url": "/v1/models"},
    )

    ok, msg, models = check_endpoint_connection("http://127.0.0.1:9999")
    assert ok is False
    assert "Connection failed" in msg
    assert models == []


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_bad_response(mock_sync_request):
    """Test check_endpoint_connection non-JSON or oversized response."""
    mock_sync_request.side_effect = NetworkError(
        "LLM response was not JSON",
        code="BAD_RESPONSE",
    )

    ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-test")
    assert ok is False
    assert "Error:" in msg
    assert models == []


def test_check_endpoint_connection_empty_url():
    """Test check_endpoint_connection with empty URL."""
    ok, msg, models = check_endpoint_connection("")
    assert ok is False
    assert "cannot be empty" in msg
    assert models == []


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_rejects_non_http_scheme(mock_sync_request):
    """Test check_endpoint_connection rejects non-http schemes like file://."""
    ok, msg, models = check_endpoint_connection("file:///etc/passwd")
    assert ok is False
    assert "Invalid endpoint URL" in msg
    assert models == []
    mock_sync_request.assert_not_called()


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_spoofed_openrouter_path_has_no_referer(mock_sync_request):
    """Test check_endpoint_connection does not treat path with openrouter.ai as OpenRouter."""
    mock_sync_request.return_value = _ok_models(["gpt-4o"])

    ok, msg, models = check_endpoint_connection("https://example.com/openrouter.ai", "sk-test")
    assert ok is True

    headers = mock_sync_request.call_args.kwargs["headers"]
    assert "HTTP-Referer" not in headers
    assert "Authorization" in headers


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_openwebui_uses_catalog_url(mock_sync_request):
    """Test check_endpoint_connection probes OpenWebUI at /api/models."""
    mock_sync_request.return_value = _ok_models(["llama3:latest"])

    with patch("plugin.framework.client.model_fetcher.get_config", side_effect=lambda key: key == "is_openwebui"):
        ok, msg, models = check_endpoint_connection("https://chat.example.com")
        assert ok is True
        assert mock_sync_request.call_args.args[0] == "https://chat.example.com/api/models"


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_non_ascii_key_reports_auth_setup(mock_sync_request):
    """Test check_endpoint_connection maps AuthError to auth setup failure without HTTP."""
    ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-tést")
    assert ok is False
    assert "Authentication setup failed" in msg
    assert models == []
    mock_sync_request.assert_not_called()


@patch("plugin.framework.client.requests.sync_request")
def test_check_endpoint_connection_translates_template_before_format(mock_sync_request):
    """Test check_endpoint_connection translates format string before inserting numbers."""
    mock_sync_request.return_value = _ok_models(["m1", "m2"])

    def _translate(s):
        if s == "✓ Connected successfully! ({0}ms, {1} models available)":
            return "✓ ¡{1} modelos en {0}ms!"
        return s

    with patch("plugin.chatbot.quick_setup._", side_effect=_translate):
        ok, msg, models = check_endpoint_connection("https://api.openai.com", "sk-test")
        assert ok is True
        assert msg.startswith("✓ ¡2 modelos en ")
