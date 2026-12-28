import http.client
import socket
import ssl
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.client.http_transport import _ERROR_BODY_MAX_BYTES, LlmHttpTransport
from plugin.framework.client.requests import sync_request
from plugin.framework.send_cancellation import SendCancellation

from plugin.framework.client.request_controls import (
    RETRY_MAX_ATTEMPTS,
    StreamOverload,
    enable_local_unverified,
    mark_host_sent,
    remember_host_gap,
    reset_host_pacing_for_tests,
    reset_local_unverified_hosts_for_tests,
    wait_host_gap,
)
from plugin.framework.errors import NetworkError
from plugin.framework.worker_pool import run_in_background
from plugin.tests.testing_utils import cancelled_scope


@pytest.fixture(autouse=True)
def _reset_host_pacing():
    reset_host_pacing_for_tests()
    reset_local_unverified_hosts_for_tests()
    yield
    reset_host_pacing_for_tests()
    reset_local_unverified_hosts_for_tests()


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:1a34",
        "https://localhost:70000",
        "http://[::1",
        "http://[::1]extra",
        "http://[]/v1",
    ],
)
def test_endpoint_parts_invalid_url_is_network_error(url: str):
    """``_endpoint_parts`` must map bad ports and malformed brackets to ``NetworkError``.

    Bracket rows: ``urlparse`` raises on unmatched brackets before ``_explicit_port`` runs,
    so these must also surface as ``NetworkError``, not raw ``ValueError``.
    """
    transport = LlmHttpTransport(lambda: url, lambda: 5)
    with pytest.raises(NetworkError) as raised:
        transport._endpoint_parts()
    assert raised.value.code == "INVALID_URL"
    assert not isinstance(raised.value, ValueError)


def test_exchange_malformed_bracket_redirect_is_network_error():
    """``Location: http://[::1`` is ``NetworkError``, not a raw ``ValueError``.

    ``urljoin`` can raise on a malformed redirect Location before port validation.
    Exchange must still map that to ``NetworkError``, not leak ``ValueError``.
    """
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        response = MagicMock()
        response.status = 302
        response.reason = "Found"
        response.read.return_value = b""
        response.getheader.side_effect = lambda name, default=None: "http://[::1" if str(name).lower() == "location" else default
        return response

    with pytest.raises(NetworkError) as raised:
        transport.exchange("GET", "/start", None, {}, sender=sender, parse_json=False)
    assert raised.value.code == "INVALID_URL"
    assert not isinstance(raised.value, ValueError)


def test_exchange_stops_after_bounded_redirects():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    calls = {"n": 0}

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        calls["n"] += 1
        response = MagicMock()
        response.status = 302
        response.reason = "Found"
        response.read.return_value = b"go"
        response.getheader.side_effect = lambda name, default=None: "/next" if str(name).lower() == "location" else default
        return response

    with pytest.raises(NetworkError):
        transport.exchange("GET", "/start", None, {}, sender=sender, parse_json=False)
    # One original response plus _MAX_REDIRECTS followed hops, then the next 302 errors.
    assert calls["n"] == 6


def test_transport_reuses_connection_and_reopens_on_endpoint_change():
    from plugin.framework.constants import LLM_CONNECT_TIMEOUT_SEC

    endpoint = {"url": "https://api.openai.com"}
    transport = LlmHttpTransport(lambda: endpoint["url"], lambda: 60)

    with (
        patch("http.client.HTTPSConnection") as mock_https,
        patch("http.client.HTTPConnection") as mock_http,
        patch("plugin.framework.client.http_transport.get_verified_ssl_context") as mock_ssl,
    ):
        conn1 = transport.get_connection()
        conn2 = transport.get_connection()

        assert conn1 is conn2
        mock_https.assert_called_once_with(
            "api.openai.com", 443, context=mock_ssl.return_value, timeout=LLM_CONNECT_TIMEOUT_SEC
        )

        endpoint["url"] = "http://localhost:11434"
        conn3 = transport.get_connection()

        assert conn3 is not conn1
        conn1.close.assert_called_once()
        mock_http.assert_called_once_with("localhost", 11434, timeout=LLM_CONNECT_TIMEOUT_SEC)


def test_transport_local_cert_fallback_reopens_with_unverified_context():
    transport = LlmHttpTransport(lambda: "https://localhost:11434", lambda: 60)

    with (
        patch("http.client.HTTPSConnection") as mock_https,
        patch("plugin.framework.client.http_transport.get_verified_ssl_context") as mock_verified_ssl,
        patch("plugin.framework.client.http_transport.get_unverified_ssl_context") as mock_unverified_ssl,
    ):
        transport.get_connection()
        assert mock_https.call_args_list[0].kwargs["context"] == mock_verified_ssl.return_value

        assert enable_local_unverified(transport._endpoint_parts()[1], ssl.SSLCertVerificationError("self-signed certificate")) is True
        transport.close()
        transport.get_connection()

        assert mock_https.call_args_list[1].kwargs["context"] == mock_unverified_ssl.return_value


def test_transport_non_local_cert_error_does_not_enable_local_fallback():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)

    with pytest.raises(NetworkError):
        transport.handle_connection_error(
            ssl.SSLCertVerificationError("self-signed certificate"),
            path="/v1/chat/completions",
            retries_left=0,
            retry_log_message="retry",
        )


def test_transport_stop_checker_suppresses_retry():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    transport._persistent_conn = MagicMock()

    with pytest.raises(NetworkError) as err:
        transport.handle_connection_error(
            OSError("closed by stop"),
            path="/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            cancel=cancelled_scope(),
        )

    assert err.value.code == "STOPPED"


def test_transport_connection_retry_waits_with_backoff():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    statuses: list[str] = []
    with patch("plugin.framework.client.http_transport.wait_abortable", return_value=True) as wait:
        transport.handle_connection_error(
            OSError("reset"),
            path="/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            status_callback=statuses.append,
        )
    wait.assert_called_once()
    assert len(statuses) == 1


def test_transport_stop_before_retry_does_not_emit_status():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    statuses: list[str] = []
    with pytest.raises(NetworkError) as err:
        transport.handle_connection_error(
            OSError("closed by stop"),
            path="/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            cancel=cancelled_scope(),
            status_callback=statuses.append,
        )
    assert err.value.code == "STOPPED"
    assert statuses == []


def test_transport_connection_retry_stop_during_wait():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    with patch("plugin.framework.client.http_transport.wait_abortable", return_value=False):
        with pytest.raises(NetworkError) as err:
            transport.handle_connection_error(
                OSError("reset"),
                path="/v1/chat/completions",
                retries_left=1,
                retry_log_message="retry",
            )
    assert err.value.code == "STOPPED"


def test_transport_send_uses_free_pacing_key_for_openrouter_free():
    transport = LlmHttpTransport(lambda: "https://openrouter.ai/api/v1", lambda: 60)
    mock_conn = MagicMock()
    transport.get_connection = lambda: mock_conn
    with patch("plugin.framework.client.http_transport.wait_host_gap", return_value=True) as wait:
        transport.send(
            "POST",
            "/api/v1/chat/completions",
            b'{"model": "openrouter/free"}',
            headers={"Content-Type": "application/json"},
        )
    wait.assert_called_once()
    assert wait.call_args[0][0] == "openrouter.ai:443:free"


def test_transport_send_stop_already_set_does_not_open_or_send():
    """Stop latched before DNS must not connect and must not send the prompt."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    mock_conn = MagicMock()
    mock_conn.sock = None
    transport.get_connection = lambda: mock_conn
    with pytest.raises(NetworkError) as err:
        transport.send(
            "POST",
            "/v1/chat/completions",
            b"{}",
            headers={"Content-Type": "application/json"},
            cancel=cancelled_scope(),
        )
    assert err.value.code == "STOPPED"
    mock_conn.connect.assert_not_called()
    mock_conn.request.assert_not_called()


def test_transport_stop_during_connect_does_not_wait_or_send():
    """Stop during DNS/connect must abort the caller. Waiting out connect is a no-op Stop."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 120)
    mock_conn = MagicMock()
    mock_conn.sock = None
    started = threading.Event()
    release = threading.Event()

    def _connect() -> None:
        started.set()
        release.wait(10)
        mock_conn.sock = MagicMock()

    mock_conn.connect.side_effect = _connect
    scope = SendCancellation()

    def _stop_later() -> None:
        assert started.wait(2)
        scope.cancel()

    threading.Thread(target=_stop_later, daemon=True).start()
    t0 = time.monotonic()
    transport.get_connection = lambda: mock_conn
    try:
        with pytest.raises(NetworkError) as err:
            transport.send(
                "POST",
                "/v1/chat/completions",
                b"{}",
                headers={"Content-Type": "application/json"},
                cancel=scope,
            )
        assert err.value.code == "STOPPED"
        assert time.monotonic() - t0 < 2
        mock_conn.request.assert_not_called()
    finally:
        release.set()


def test_transport_connect_timeout_does_not_wait_for_read_budget():
    """A hung connect must use the connect budget, not Settings request_timeout."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30, connect_timeout=0.2)
    mock_conn = MagicMock()
    mock_conn.sock = None
    transport.get_connection = lambda: mock_conn
    release = threading.Event()

    def _connect() -> None:
        release.wait(10)
        mock_conn.sock = MagicMock()

    mock_conn.connect.side_effect = _connect
    t0 = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            transport.send(
                "POST",
                "/v1/chat/completions",
                b"{}",
                headers={"User-Agent": "test"},
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 2
        mock_conn.request.assert_not_called()
    finally:
        release.set()


def test_transport_send_stop_on_open_socket_does_not_reconnect():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    mock_conn = MagicMock()
    mock_conn.sock = MagicMock()
    transport.get_connection = lambda: mock_conn
    with pytest.raises(NetworkError) as err:
        transport.send(
            "POST",
            "/v1/chat/completions",
            b"{}",
            headers={"User-Agent": "test"},
            cancel=cancelled_scope(),
        )
    assert err.value.code == "STOPPED"
    mock_conn.connect.assert_not_called()
    mock_conn.request.assert_not_called()


def test_transport_send_stop_during_host_gap_raises_stopped():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    with patch("plugin.framework.client.http_transport.wait_host_gap", return_value=False):
        with pytest.raises(NetworkError) as err:
            transport.send("POST", "/v1/chat/completions", b"{}", headers={"Content-Type": "application/json"})
    assert err.value.code == "STOPPED"


def test_transport_send_applies_later_timeout_on_reused_socket():
    timeouts = {"n": 30}
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: timeouts["n"])
    mock_conn = MagicMock()
    mock_conn.sock = MagicMock()
    transport.get_connection = lambda: mock_conn

    def _send() -> None:
        transport.send(
            "POST",
            "/v1/chat/completions",
            b"{}",
            headers={"User-Agent": "test"},
        )

    _send()
    assert mock_conn.timeout == 30
    mock_conn.sock.settimeout.assert_called_with(30)
    # Keep-alive socket: connect() must not run again (would replace the socket).
    mock_conn.connect.assert_not_called()

    timeouts["n"] = 5
    _send()
    assert mock_conn.timeout == 5
    mock_conn.sock.settimeout.assert_called_with(5)


def test_transport_send_connects_with_short_timeout_then_raises_read_timeout():
    from plugin.framework.constants import LLM_CONNECT_TIMEOUT_SEC

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 120)
    mock_conn = MagicMock()
    mock_conn.sock = None
    sock_after = MagicMock()
    timeouts_seen: list[object] = []

    def _connect() -> None:
        timeouts_seen.append(mock_conn.timeout)
        mock_conn.sock = sock_after

    mock_conn.connect.side_effect = _connect
    transport.get_connection = lambda: mock_conn
    transport.send(
        "POST",
        "/v1/chat/completions",
        b"{}",
        headers={"User-Agent": "test"},
    )
    assert timeouts_seen == [LLM_CONNECT_TIMEOUT_SEC]
    assert mock_conn.timeout == 120
    sock_after.settimeout.assert_called_with(120)


def test_transport_send_injects_user_agent():
    from plugin.framework.constants import USER_AGENT

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    mock_conn = MagicMock()
    transport.get_connection = lambda: mock_conn

    # When sending with no User-Agent
    transport.send(
        "POST",
        "/v1/chat/completions",
        b"{}",
        headers={"Content-Type": "application/json"},
    )

    mock_conn.request.assert_called_once()
    called_headers = mock_conn.request.call_args.kwargs["headers"]
    assert called_headers["User-Agent"] == USER_AGENT
    assert called_headers["Content-Type"] == "application/json"


def test_connection_error_backoff_uses_free_pacing_key_not_paid_host():
    """An OpenRouter ``:free`` failure must not stick a gap on the paid host key."""
    from plugin.framework.client.request_controls import _host_gap_sec

    transport = LlmHttpTransport(lambda: "https://openrouter.ai/api/v1", lambda: 30)
    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=4.0),
    ):
        transport.handle_connection_error(
            OSError("reset"),
            path="/api/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            model="deepseek/deepseek-r1:free",
        )
    assert _host_gap_sec.get("openrouter.ai:443:free") == 4.0
    assert "openrouter.ai:443" not in _host_gap_sec


def test_explicit_openrouter_flag_uses_free_key_on_custom_host():
    from plugin.framework.client.request_controls import _host_gap_sec

    t1 = LlmHttpTransport(lambda: "https://proxy.example/v1", lambda: 30, openrouter_getter=lambda: True)
    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=4.0),
    ):
        t1.handle_connection_error(
            OSError("reset"),
            path="/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            model="x:free",
        )
    assert _host_gap_sec.get("proxy.example:443:free") == 4.0

    t2 = LlmHttpTransport(lambda: "https://proxy.example/v1", lambda: 30)
    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=4.0),
    ):
        t2.handle_connection_error(
            OSError("reset"),
            path="/v1/chat/completions",
            retries_left=1,
            retry_log_message="retry",
            model="x:free",
        )
    assert _host_gap_sec.get("proxy.example:443") == 4.0


def test_over_cap_retry_after_fails_without_sleep():
    from plugin.framework.client.request_controls import RETRY_MAX_DELAY_SEC, _host_gap_sec

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    response = MagicMock()
    response.status = 429
    response.reason = "Too Many Requests"
    response.read.return_value = b'{"error": "rate limit"}'
    response.getheader.side_effect = lambda name, default=None: "120" if str(name).lower() == "retry-after" else default

    with patch("plugin.framework.client.http_transport.wait_abortable") as mock_wait:
        with pytest.raises(NetworkError) as exc_info:
            transport.handle_http_status(
                response,
                request_body=b'{"model":"gpt-4o"}',
                path="/v1/chat/completions",
                retries_left=2,
                emitted_any=False,
            )
        mock_wait.assert_not_called()
    assert exc_info.value.code == "HTTP_ERROR"
    assert _host_gap_sec.get("api.openai.com:443") == RETRY_MAX_DELAY_SEC


def test_retry_after_ms_used_when_retry_after_absent():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    response = MagicMock()
    response.status = 429
    response.reason = "Too Many Requests"
    response.read.return_value = b'{"error": "rate limit"}'

    def get_header(name, default=None):
        low = str(name).lower()
        if low == "retry-after":
            return None
        if low == "retry-after-ms":
            return "2000"
        return default

    response.getheader.side_effect = get_header
    recorded: list[float | None] = []

    def fake_backoff(*, attempt=1, retry_after_sec=None):
        recorded.append(retry_after_sec)
        return 0.0

    with (
        patch("plugin.framework.client.http_transport.backoff_delay_sec", side_effect=fake_backoff),
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True) as mock_wait,
    ):
        transport.handle_http_status(
            response,
            request_body=b'{"model":"gpt-4o"}',
            path="/v1/chat/completions",
            retries_left=2,
            emitted_any=False,
        )
    mock_wait.assert_called_once()
    assert recorded == [2.0]


def test_localhost_ports_do_not_share_a_pacing_key():
    from plugin.framework.client.request_controls import _host_gap_sec

    t1 = LlmHttpTransport(lambda: "http://localhost:11434", lambda: 30)
    t2 = LlmHttpTransport(lambda: "http://localhost:1234", lambda: 30)
    assert t1.pacing_key_for_model() == "localhost:11434"
    assert t2.pacing_key_for_model() == "localhost:1234"

    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=4.0),
    ):
        t1.handle_connection_error(
            OSError("reset"),
            path="/api/chat",
            retries_left=1,
            retry_log_message="retry",
        )
    assert _host_gap_sec.get("localhost:11434") == 4.0
    assert "localhost:1234" not in _host_gap_sec


def test_exchange_truncated_json_is_not_a_finished_reply():
    """A cut-off provider body must not be repaired into choices/content."""
    from plugin.framework.json_utils import safe_json_loads

    raw = b'{"choices":[{"message":{"content":"hel'
    repaired = safe_json_loads(raw)
    assert isinstance(repaired, dict)
    assert repaired["choices"][0]["message"]["content"] == "hel"

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    response = MagicMock()
    response.status = 200
    response.read.return_value = raw
    response.getheader.return_value = None
    with patch.object(transport, "send", return_value=response):
        with pytest.raises(NetworkError) as err:
            transport.exchange("POST", "/v1/chat/completions", b"{}", {"Content-Type": "application/json"}, parse_json=True)
    assert err.value.code == "BAD_RESPONSE"
    assert "hel" not in str(err.value)


def _exchange_sender(script: list):
    """Return a sender that walks ``script`` and fails if the budget runs away.

    Each item is an exception (raised instead of a response) or a response mock.
    """
    calls = {"n": 0}
    steps = list(script)

    def _sender(method, path, body, headers, *, cancel=None, status_callback=None):
        calls["n"] += 1
        if calls["n"] > len(steps):
            raise AssertionError("exchange kept sending after the script ended")
        step = steps[calls["n"] - 1]
        if isinstance(step, BaseException):
            raise step
        return step

    return _sender, calls


def _status_response(status: int, *, read_error: BaseException | None = None, body: bytes = b"", content_type: str | None = None):
    response = MagicMock()
    response.status = status
    response.reason = "error" if status != 200 else "OK"
    if read_error is not None:
        response.read.side_effect = read_error
    else:
        response.read.return_value = body
    response.getheader.return_value = content_type
    return response


@pytest.mark.parametrize("mode", ["exchange", "stream"])
def test_error_body_read_failure_costs_one_retry(mode: str):
    """A reset while reading a non-200 body is one attempt, so the third try still runs."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    read_error = http.client.IncompleteRead(b"partial", 40)
    ok = _status_response(200, body=b'{"ok": true}', content_type="application/json")
    sender, calls = _exchange_sender([
        _status_response(500, read_error=read_error),
        _status_response(500, read_error=read_error),
        ok,
    ])
    attempts: list[int] = []

    def _delay(*, attempt: int = 1, **_kwargs):
        attempts.append(attempt)
        return 0.0

    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", side_effect=_delay),
    ):
        if mode == "exchange":
            result = transport.exchange("GET", "/v1/models", None, {}, sender=sender, parse_json=True)
            assert result.parsed == {"ok": True}
        else:
            transport.send = sender  # type: ignore[assignment]
            result = transport.stream("POST", "/v1/chat/completions", b"{}", {}, lambda _resp, _budget: "finished")
            assert result == "finished"
    assert calls["n"] == 3
    assert attempts == [1, 2]


def test_exchange_error_body_read_failures_stop_after_three_attempts():
    """Three failed error-body reads exhaust the budget. They must not stop after two."""

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    read_error = ConnectionResetError("reset while reading error body")
    sender, calls = _exchange_sender([
        _status_response(503, read_error=read_error),
        _status_response(503, read_error=http.client.IncompleteRead(b"", 8)),
        _status_response(503, read_error=read_error),
    ])
    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=0.0),
    ):
        with pytest.raises(NetworkError) as err:
            transport.exchange("GET", "/v1/models", None, {}, sender=sender)
    assert err.value.code == "CONNECTION_ERROR"
    assert calls["n"] == 3


def test_exchange_error_body_read_is_capped():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    response = MagicMock()
    response.status = 400
    response.reason = "Bad Request"
    response.read = MagicMock(
        side_effect=lambda amt=None: b'{"error":"x"}' + b" " * (amt or 50_000_000)
    )
    response.getheader.return_value = None

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    with pytest.raises(NetworkError) as err:
        transport.exchange("GET", "/v1/models", None, {}, sender=sender)
    assert err.value.code == "HTTP_ERROR"
    assert response.read.call_args.args == (_ERROR_BODY_MAX_BYTES,)


def test_exchange_connection_error_before_status_still_costs_one_retry():
    """A failure before any status is unchanged: each send still spends one attempt."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    ok = _status_response(200, body=b"audio", content_type="audio/mpeg")
    sender, calls = _exchange_sender([
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
        ok,
    ])
    attempts: list[int] = []

    def _delay(*, attempt: int = 1, **_kwargs):
        attempts.append(attempt)
        return 0.0

    with (
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        patch("plugin.framework.client.http_transport.backoff_delay_sec", side_effect=_delay),
    ):
        result = transport.exchange("POST", "/v1/audio/speech", b"{}", {}, sender=sender, parse_json=False)
    assert result.body == b"audio"
    assert calls["n"] == 3
    assert attempts == [1, 2]


def _open_socket():
    """A real socket so send() treats the connection as an already-open keep-alive."""
    return socket.socket(socket.AF_INET, socket.SOCK_STREAM)


@pytest.mark.parametrize(
    "exc",
    [
        http.client.RemoteDisconnected("closed"),
        BrokenPipeError("pipe"),
        ConnectionResetError("reset"),
    ],
)
def test_reused_socket_failure_before_response_resends_once(exc):
    """An already-open socket that dies before response bytes is resent once.

    The resend must not remember a host gap or show Provider busy. A second
    failure is not swallowed.
    """
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    sockets = []
    conns = []
    ok = MagicMock()
    ok.status = 200

    def getter():
        conn = MagicMock()
        if len(conns) == 0:
            sock = _open_socket()
            sockets.append(sock)
            conn.sock = sock
            conn.request.side_effect = exc
        else:
            conn.sock = None
            conn.getresponse.return_value = ok
        conns.append(conn)
        return conn

    statuses: list[str] = []
    transport.get_connection = getter
    try:
        with patch("plugin.framework.client.http_transport.remember_host_gap") as remember:
            response = transport.send(
                "POST",
                "/v1/chat/completions",
                b'{"model":"gpt-4o"}',
                {"Content-Type": "application/json"},
                status_callback=statuses.append,
            )
        assert response is ok
        assert len(conns) == 2
        assert statuses == []
        remember.assert_not_called()
    finally:
        for sock in sockets:
            sock.close()


def test_reused_socket_remote_disconnected_on_getresponse_resends_once():
    """RemoteDisconnected from getresponse() is still before any response bytes."""

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    sock = _open_socket()
    stale = MagicMock()
    stale.sock = sock
    stale.getresponse.side_effect = http.client.RemoteDisconnected("closed")
    ok = MagicMock()
    ok.status = 200
    fresh = MagicMock()
    fresh.sock = None
    fresh.getresponse.return_value = ok
    conns = [stale, fresh]

    def getter():
        return conns.pop(0)

    statuses: list[str] = []
    transport.get_connection = getter
    try:
        with patch("plugin.framework.client.http_transport.remember_host_gap") as remember:
            response = transport.send(
                "POST",
                "/v1/chat/completions",
                b'{"model":"gpt-4o"}',
                {"User-Agent": "test"},
                status_callback=statuses.append,
            )
        assert response is ok
        assert statuses == []
        remember.assert_not_called()
        stale.getresponse.assert_called_once()
        fresh.request.assert_called_once()
    finally:
        sock.close()


def test_stale_resend_does_not_loop():
    """The free resend happens once. The next same failure leaves send()."""

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    sockets = []
    conns = []

    def getter():
        if len(conns) >= 2:
            raise AssertionError("resent more than once")
        conn = MagicMock()
        sock = _open_socket()
        sockets.append(sock)
        conn.sock = sock
        conn.request.side_effect = http.client.RemoteDisconnected("closed")
        conns.append(conn)
        return conn

    statuses: list[str] = []
    transport.get_connection = getter
    try:
        with patch("plugin.framework.client.http_transport.remember_host_gap") as remember:
            with pytest.raises(http.client.RemoteDisconnected):
                transport.send(
                    "POST",
                    "/v1/chat/completions",
                    b'{"model":"gpt-4o"}',
                    {"Content-Type": "application/json"},
                    status_callback=statuses.append,
                )
        assert len(conns) == 2
        assert statuses == []
        remember.assert_not_called()
    finally:
        for sock in sockets:
            sock.close()


def test_fresh_socket_reset_is_not_a_free_resend():
    """A reset while opening a new socket still belongs to the retry budget."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    conn = MagicMock()
    conn.sock = None
    conn.request.side_effect = ConnectionResetError("reset")
    transport.get_connection = lambda: conn
    with pytest.raises(ConnectionResetError):
        transport.send(
            "POST",
            "/v1/chat/completions",
            b"{}",
            {"User-Agent": "test"},
        )
    assert conn.request.call_count == 1


def test_reused_socket_timeout_is_not_a_free_resend():
    """Only RemoteDisconnected, BrokenPipe, and ConnectionReset get the free resend."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    sock = _open_socket()
    conn = MagicMock()
    conn.sock = sock
    conn.request.side_effect = TimeoutError("timed out")
    transport.get_connection = lambda: conn
    try:
        with pytest.raises(TimeoutError):
            transport.send(
                "POST",
                "/v1/chat/completions",
                b"{}",
                {"User-Agent": "test"},
            )
        assert conn.request.call_count == 1
    finally:
        sock.close()


def test_reused_socket_broken_pipe_raises_immediately_when_stop_requested():
    """When stop_checker() becomes True, broken pipe must not reconnect."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport._pacer.min_interval_sec = 0
    sock = _open_socket()
    conn = MagicMock()
    conn.sock = sock
    scope = SendCancellation()

    def raise_broken_pipe(*a, **k):
        scope.cancel()
        raise BrokenPipeError("broken pipe")

    conn.request.side_effect = raise_broken_pipe
    transport.get_connection = lambda: conn
    try:
        with pytest.raises(BrokenPipeError):
            transport.send(
                "POST",
                "/v1/chat/completions",
                b"{}",
                {"User-Agent": "test"},
                cancel=scope,
            )
        assert conn.request.call_count == 1
    finally:
        sock.close()


def test_stream_stop_before_send_raises_stopped():
    """Pre-cancelled scope: stream raises STOPPED without calling send or consume."""
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    transport.send = MagicMock(side_effect=AssertionError("send must not run"))  # type: ignore[method-assign]

    def consume(_response, _budget):
        raise AssertionError("consume must not run")

    with pytest.raises(NetworkError) as err:
        transport.stream(
            "POST",
            "/v1/chat/completions",
            b"{}",
            {},
            consume,
            cancel=cancelled_scope(),
        )
    assert err.value.code == "STOPPED"


def test_handle_connection_error_downgrades_to_debug_on_stop(caplog):
    """When stopped, handle_connection_error must exit with 'stop' and log at debug rather than error."""
    import logging

    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    with caplog.at_level(logging.DEBUG, logger="plugin.framework.client.http_transport"):
        with pytest.raises(NetworkError) as err:
            transport.handle_connection_error(
                BrokenPipeError("broken pipe"),
                path="/v1/chat/completions",
                retries_left=2,
                retry_log_message="retrying",
                cancel=cancelled_scope(),
            )
    assert err.value.code == "STOPPED"
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_transport_get_connection_disables_auto_open():
    """get_connection() must set auto_open = 0 so closed sockets do not auto-reconnect."""
    transport_https = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 30)
    conn_https = transport_https.get_connection()
    assert getattr(conn_https, "auto_open", None) == 0

    transport_http = LlmHttpTransport(lambda: "http://localhost:11434", lambda: 30)
    conn_http = transport_http.get_connection()
    assert getattr(conn_http, "auto_open", None) == 0


def test_exchange_omitting_max_bytes_uses_single_read():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.read.return_value = b"entire-body"
    response.getheader.return_value = None

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    result = transport.exchange("GET", "/test", None, {}, sender=sender, parse_json=False)
    assert result.body == b"entire-body"
    response.read.assert_called_once_with()


def test_exchange_with_max_bytes_uses_chunked_read():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.length = None
    response.read.side_effect = [b"chunk1", b"chunk2", b""]
    response.getheader.return_value = None

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    result = transport.exchange("GET", "/test", None, {}, sender=sender, parse_json=False, max_bytes=1000)
    assert result.body == b"chunk1chunk2"
    assert response.read.call_count == 3


def test_exchange_with_max_bytes_exceeded_raises_network_error():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.read.side_effect = [b"x" * 50, b"x" * 60]
    response.getheader.return_value = None

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    with pytest.raises(NetworkError) as exc_info:
        transport.exchange("GET", "/test", None, {}, sender=sender, parse_json=False, max_bytes=100)
    assert exc_info.value.code == "HTTP_ERROR"
    assert "exceeded 100 bytes" in str(exc_info.value)


def test_exchange_redirect_body_respects_max_bytes():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    redirect = MagicMock()
    redirect.status = 302
    redirect.reason = "Found"
    redirect.getheader.side_effect = (
        lambda name, default=None: "/next" if str(name).lower() == "location" else default
    )
    redirect.read.side_effect = [b"x" * 60, b"x" * 60, b""]
    ok = _status_response(200, body=b"ok", content_type="application/octet-stream")
    calls = {"n": 0}

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        calls["n"] += 1
        return redirect if calls["n"] == 1 else ok

    with pytest.raises(NetworkError) as exc_info:
        transport.exchange("GET", "/start", None, {}, sender=sender, parse_json=False, max_bytes=100)
    assert exc_info.value.code == "HTTP_ERROR"
    assert "exceeded 100 bytes" in str(exc_info.value)
    assert calls["n"] == 1


def test_exchange_follows_redirect_with_cut_body():
    cut_302 = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: /real.png\r\n"
        b"Content-Length: 154\r\n"
        b"Connection: close\r\n\r\n"
    )
    ok_200 = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nIMAGE"
    hits: list[str] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def serve() -> None:
        for _idx in range(2):
            conn, _ = srv.accept()
            with conn:
                path = conn.recv(4096).split()[1].decode("ascii")
                hits.append(path)
                conn.sendall(ok_200 if path == "/real.png" else cut_302)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    transport = LlmHttpTransport(lambda: f"http://127.0.0.1:{port}", lambda: 5, connect_timeout=5.0)
    try:
        result = transport.exchange("GET", "/start", None, {}, max_bytes=10_000)
        assert result.body == b"IMAGE"
        assert hits == ["/start", "/real.png"]
    finally:
        transport.close()
        thread.join(timeout=5)
        srv.close()


def test_exchange_content_length_over_max_bytes_closes_connection():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.getheader.return_value = "5000"

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    with patch.object(transport, "close") as close:
        with pytest.raises(NetworkError) as exc_info:
            transport.exchange("GET", "/test", None, {}, sender=sender, parse_json=False, max_bytes=100)
    assert exc_info.value.code == "HTTP_ERROR"
    close.assert_called_once()


def test_exchange_with_max_bytes_stop_during_body_raises_stopped():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    cancel = SendCancellation()
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.getheader.return_value = None

    def read_chunk(*_args, **_kwargs):
        cancel.cancel()
        return b"first-chunk"

    response.read.side_effect = read_chunk

    def sender(method, path, body, headers, *, cancel=None, status_callback=None):
        return response

    with pytest.raises(NetworkError) as exc_info:
        transport.exchange("GET", "/test", None, {}, sender=sender, parse_json=False, max_bytes=1000, cancel=cancel)
    assert exc_info.value.code == "STOPPED"
    assert response.read.call_count == 1


def test_exchange_with_max_bytes_survives_body_pause_under_read_timeout():
    payload = b'{"ok": true, "items": [1, 2, 3]}'
    split_at = 10
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve() -> None:
        conn, _ = srv.accept()
        with conn:
            conn.recv(4096)
            headers = (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            conn.sendall(headers + payload[:split_at])
            time.sleep(1.3)
            conn.sendall(payload[split_at:])

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        result = sync_request(
            f"http://127.0.0.1:{port}/v1/models",
            timeout=5,
            connect_timeout=5,
            max_bytes=1 << 20,
            shared=False,
        )
        assert result == {"ok": True, "items": [1, 2, 3]}
    finally:
        thread.join(timeout=5)
        srv.close()


def _serve_bounded_replies(payload: bytes, whole_flags: list[bool]) -> tuple[socket.socket, threading.Thread, int]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(len(whole_flags))
    port = srv.getsockname()[1]

    def serve() -> None:
        for whole in whole_flags:
            conn, _ = srv.accept()
            with conn:
                conn.recv(4096)
                headers = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: application/octet-stream\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                conn.sendall(headers + (payload if whole else payload[:6]))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return srv, thread, port


def test_exchange_with_max_bytes_retries_cut_body_and_returns_whole():
    payload = b"0123456789" * 500
    srv, thread, port = _serve_bounded_replies(payload, [False, True])
    transport = LlmHttpTransport(lambda: f"http://127.0.0.1:{port}", lambda: 5, connect_timeout=5.0)
    try:
        with (
            patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
            patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=0.0),
        ):
            result = transport.exchange("GET", "/file.bin", None, {}, max_bytes=10_000)
        assert result.body == payload
    finally:
        transport.close()
        thread.join(timeout=5)
        srv.close()


def test_exchange_with_max_bytes_repeated_cut_body_raises_network_error():
    payload = b"0123456789" * 500
    srv, thread, port = _serve_bounded_replies(payload, [False] * RETRY_MAX_ATTEMPTS)
    transport = LlmHttpTransport(lambda: f"http://127.0.0.1:{port}", lambda: 5, connect_timeout=5.0)
    try:
        with (
            patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
            patch("plugin.framework.client.http_transport.backoff_delay_sec", return_value=0.0),
        ):
            with pytest.raises(NetworkError) as exc_info:
                transport.exchange("GET", "/file.bin", None, {}, max_bytes=10_000)
        assert exc_info.value.code == "CONNECTION_ERROR"
        assert isinstance(exc_info.value.__cause__, http.client.IncompleteRead)
    finally:
        transport.close()
        thread.join(timeout=5)
        srv.close()


def test_transport_send_refused_connect_preserves_type_and_errno():
    import errno

    # Pick an unbound loopback port so connect() fails deterministically with ECONNREFUSED.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    # Windows loopback TCP retries SYN for ~2s before returning WSAECONNREFUSED,
    # so a 1.0s connect_timeout trips TimeoutError before connect fails.
    transport = LlmHttpTransport(lambda: f"http://127.0.0.1:{port}", lambda: 5, connect_timeout=5.0)
    with pytest.raises(ConnectionRefusedError) as exc_info:
        transport.send("POST", "/mcp", b"{}", headers={"Content-Type": "application/json"})
    assert exc_info.value.errno in (errno.ECONNREFUSED, getattr(errno, "WSAECONNREFUSED", errno.ECONNREFUSED))
    assert transport.request_started is False


def test_http_error_redacts_path_secret_in_details_and_message(caplog):
    import logging

    secret_uuid = "123e4567-e89b-12d3-a456-426614174000"
    path = f"/s/{secret_uuid}/v1/chat/completions"
    transport = LlmHttpTransport(lambda: "https://proxy.example", lambda: 5)
    response = _status_response(404, body=f"Not found: {path}".encode("utf-8"))

    with caplog.at_level(logging.ERROR, logger="plugin.framework.client"):
        with pytest.raises(NetworkError) as exc_info:
            transport.exchange("POST", path, b"{}", {}, sender=lambda *_a, **_kw: response)

    assert secret_uuid not in str(exc_info.value)
    assert secret_uuid not in exc_info.value.details["url"]
    assert "<redacted>" in exc_info.value.details["url"]
    assert secret_uuid not in caplog.text


def test_stream_overload_stop_during_backoff_rolls_back_host_gap():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    response = MagicMock(status=200)

    def _consume(_resp, _budget):
        raise StreamOverload("Overloaded")

    with (
        patch.object(transport, "send", return_value=response),
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=False),
        pytest.raises(NetworkError) as err,
    ):
        transport.stream("POST", "/v1/chat/completions", b"{}", {}, _consume)

    assert err.value.code == "STOPPED"
    key = transport.pacing_key_for_model(None)
    mark_host_sent(key, monotonic=lambda: 100.0)
    assert wait_host_gap(key, cancelled_scope(), monotonic=lambda: 100.0)


def test_stream_overload_stop_during_backoff_keeps_peer_host_gap():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    key = transport.pacing_key_for_model(None)
    response = MagicMock(status=200)

    def _consume(_resp, _budget):
        raise StreamOverload("Overloaded")

    def _peer_raises_gap(_delay, _cancel):
        remember_host_gap(key, 30.0)
        return False

    with (
        patch.object(transport, "send", return_value=response),
        patch("plugin.framework.client.http_transport.wait_abortable", side_effect=_peer_raises_gap),
        pytest.raises(NetworkError) as err,
    ):
        transport.stream("POST", "/v1/chat/completions", b"{}", {}, _consume)

    assert err.value.code == "STOPPED"
    mark_host_sent(key, monotonic=lambda: 100.0)
    assert wait_host_gap(key, cancelled_scope(), monotonic=lambda: 100.0) is False


def test_http_429_stop_during_backoff_keeps_earlier_peer_host_gap():
    transport = LlmHttpTransport(lambda: "https://api.openai.com", lambda: 60)
    key = transport.pacing_key_for_model(None)
    remember_host_gap(key, 30.0)
    response = MagicMock(status=429, reason="Too Many Requests")
    response.read.return_value = b'{"error": "rate limit"}'
    response.getheader.return_value = None

    with (
        patch.object(transport, "send", return_value=response),
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=False),
        pytest.raises(NetworkError) as err,
    ):
        transport.stream("POST", "/v1/chat/completions", b"{}", {}, lambda _r, _b: None)

    assert err.value.code == "STOPPED"
    mark_host_sent(key, monotonic=lambda: 100.0)
    assert wait_host_gap(key, cancelled_scope(), monotonic=lambda: 100.0) is False


@pytest.mark.parametrize(
    ("headers", "path", "leak"),
    [
        ({"Authorization": "Bearer sk-HEADER-ONLY-123"}, "/v1/chat/completions", "sk-HEADER-ONLY-123"),
        ({}, "/s/123e4567-e89b-12d3-a456-426614174000/v1/chat/completions", "123e4567-e89b-12d3-a456-426614174000"),
    ],
)
def test_stream_connection_error_redacts_header_and_path_secrets(headers, path, leak):
    transport = LlmHttpTransport(lambda: "https://proxy.example", lambda: 60)

    with (
        patch.object(transport, "send", side_effect=ConnectionResetError(f"reset at {leak}")),
        patch("plugin.framework.client.http_transport.wait_abortable", return_value=True),
        pytest.raises(NetworkError) as err,
    ):
        transport.stream("POST", path, b"{}", headers, MagicMock())

    assert err.value.code == "CONNECTION_ERROR"
    assert leak not in str(err.value)
    assert "<redacted>" in str(err.value)


def test_drop_stopped_connection_non_current_keeps_saved_socket():
    transport = LlmHttpTransport(lambda: "http://127.0.0.1:9", lambda: 30)
    saved = MagicMock()
    transport._sock = saved
    orphan = http.client.HTTPConnection("127.0.0.1", 9)

    transport._drop_stopped_connection(orphan)
    transport.close()

    saved.shutdown.assert_called_once()


def test_exchange_stop_during_unbounded_read_checks_stop_before_parsing_json():
    transport = LlmHttpTransport(lambda: "https://example.invalid", lambda: 5)
    cancel = SendCancellation()
    response = MagicMock()
    response.status = 200
    response.reason = "OK"
    response.getheader.return_value = None

    def read_body() -> bytes:
        cancel.cancel()
        return b""

    response.read.side_effect = read_body

    with pytest.raises(NetworkError) as err:
        transport.exchange(
            "POST",
            "/v1/chat/completions",
            b"{}",
            {},
            sender=lambda *_a, **_kw: response,
            parse_json=True,
            cancel=cancel,
        )

    assert err.value.code == "STOPPED"


def test_sync_request_stop_on_stalled_500_content_length_raises_stopped():
    headers_sent = threading.Event()
    release_server = threading.Event()
    outcome: dict[str, BaseException | object] = {}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(5.0)
    port = srv.getsockname()[1]

    def serve() -> None:
        try:
            conn, _addr = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5.0)
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 500 Internal Server Error\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 50\r\n\r\n"
                )
            except OSError:
                return
            finally:
                headers_sent.set()
            release_server.wait(timeout=30.0)

    cancel = SendCancellation()

    def run_request() -> None:
        try:
            outcome["value"] = sync_request(
                f"http://127.0.0.1:{port}/v1/models",
                timeout=30,
                connect_timeout=5,
                cancel=cancel,
                shared=False,
            )
        except BaseException as exc:
            outcome["error"] = exc

    server_thread = threading.Thread(target=serve, daemon=True)
    worker_thread = threading.Thread(target=run_request, daemon=True)
    server_thread.start()
    worker_thread.start()
    try:
        assert headers_sent.wait(timeout=5.0), "server never sent 500 headers"
        time.sleep(0.05)
        cancel.cancel()
        worker_thread.join(timeout=5.0)
        assert not worker_thread.is_alive(), "sync_request stayed blocked on stalled 500 body after Stop"
    finally:
        cancel.cancel()
        release_server.set()
        srv.close()
        worker_thread.join(timeout=5.0)
        server_thread.join(timeout=5.0)

    err = outcome.get("error")
    assert isinstance(err, NetworkError), f"expected NetworkError(STOPPED), got {outcome!r}"
    assert err.code == "STOPPED"


def test_stopped_read_without_connection_leaves_later_connection_open():
    """A stopped read that began after Stop closed the connection must not close the next request's connection."""
    transport = LlmHttpTransport(lambda: "http://127.0.0.1:9", lambda: 30)
    release_read = threading.Event()
    workers = []

    def start_worker(*args, **kwargs):
        workers.append(run_in_background(*args, **kwargs))
        return workers[-1]

    def read() -> bytes:
        release_read.wait(timeout=5)
        return b""

    try:
        with (
            patch("plugin.framework.client.http_transport.run_in_background", side_effect=start_worker),
            pytest.raises(NetworkError) as err,
        ):
            transport._read_abortable(read, cancelled_scope())
        later = transport.get_connection()
    finally:
        release_read.set()
        for worker in workers:
            worker.join(timeout=5)

    assert err.value.code == "STOPPED"
    assert transport._persistent_conn is later
