from unittest.mock import MagicMock, patch
import json

import pytest
from io import BytesIO
from typing import Any

from plugin.mcp_server.mcp_protocol import MCPProtocolHandler
from plugin.mcp_server.server import HttpServer, drain_request_body, read_json_body, write_http_json_and_close
from tests.harness.strip_bundle import skip_if_release_build
from tests.mcp_server.conftest import MockHandler

def test_handle_mcp_post_unsupported_protocol_drains_and_closes():
    """400 protocol-version rejection must drain the body, close cleanly, and frame the JSON."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)
    handler = MockHandler({"Mcp-Protocol-Version": "2099-01-01", "Content-Length": "2"}, b"{}")

    mcp_protocol.handle_mcp_post(handler)

    assert 400 in handler.sent_responses
    assert handler.rfile.read() == b""
    assert handler.close_connection is True
    body = handler.wfile.getvalue()
    headers_dict = dict(handler.sent_headers)
    assert headers_dict.get("Content-Length") == str(len(body))
    assert headers_dict.get("Connection") == "close"
    data = json.loads(body.decode("utf-8"))
    assert data.get("error", {}).get("code") == -32600


def test_drain_request_body_reads_up_to_content_length():
    handler = MockHandler({"Content-Length": "11"}, b"hello world")
    drain_request_body(handler)
    assert handler.rfile.read() == b""

    # Stop at Content-Length without over-reading trailing bytes on the stream.
    bounded_handler = MockHandler({"Content-Length": "5"}, b"helloEXTRA")
    drain_request_body(bounded_handler)
    assert bounded_handler.rfile.read() == b"EXTRA"

    # 100 KiB body is drained (> one 64 KiB read1 chunk, so the loop runs more than once).
    large_handler = MockHandler({"Content-Length": "102400"}, b"x" * 102400)
    drain_request_body(large_handler)
    assert large_handler.rfile.read() == b""


def test_drain_request_body_swallows_valueerror_and_oserror():
    from tests.mcp_server.conftest import StubConnection

    class _BadLength:
        headers = {"Content-Length": "nope"}
        rfile = BytesIO(b"extra")
        connection = StubConnection()

    bad = _BadLength()
    drain_request_body(bad)
    assert bad.rfile.read() == b""

    class _Reset:
        headers = {"Content-Length": "4"}
        connection = StubConnection()

        class _R:
            def read1(self, n):
                raise OSError("reset")

        rfile = _R()

    drain_request_body(_Reset())


def test_drain_request_body_other_error_propagates():
    from tests.mcp_server.conftest import StubConnection

    class _Bug:
        headers = {"Content-Length": "4"}
        connection = StubConnection()

        class _R:
            def read1(self, n):
                raise RuntimeError("bug")

        rfile = _R()

    with pytest.raises(RuntimeError, match="bug"):
        drain_request_body(_Bug())


def test_write_http_json_and_close_drains_and_sends_connection_close():
    handler = MockHandler({"Content-Length": "5"}, b"hello")
    write_http_json_and_close(
        handler,
        400,
        {"error": "bad"},
        extra_headers=lambda h: h.send_header("X-Test", "1"),
    )
    assert handler.sent_responses == [400]
    assert handler.rfile.read() == b""
    assert handler.close_connection is True
    headers = dict(handler.sent_headers)
    assert headers.get("X-Test") == "1"
    assert headers.get("Connection") == "close"
    assert json.loads(handler.wfile.getvalue().decode("utf-8")) == {"error": "bad"}

    # drain=False leaves rfile untouched (used when the body was already parsed).
    parsed_handler = MockHandler({"Content-Length": "5"}, b"hello")
    write_http_json_and_close(parsed_handler, 404, {"error": "gone"}, drain=False)
    assert parsed_handler.rfile.read() == b"hello"
    assert parsed_handler.close_connection is True
    assert dict(parsed_handler.sent_headers).get("Connection") == "close"


def test_write_http_json_sets_content_length_and_flushes():
    from plugin.mcp_server.server import write_http_json

    handler = MockHandler({})
    flushed = []
    orig_write = handler.wfile.write

    def _write(data):
        orig_write(data)
        return len(data)

    setattr(handler.wfile, "write", _write)
    setattr(handler.wfile, "flush", lambda: flushed.append(True))
    payload = {"jsonrpc": "2.0", "error": {"code": -32600}}
    write_http_json(handler, 400, payload)
    body = handler.wfile.getvalue()
    assert 400 in handler.sent_responses
    assert dict(handler.sent_headers).get("Content-Length") == str(len(body))
    assert json.loads(body.decode("utf-8"))["error"]["code"] == -32600
    assert flushed == [True]


def test_write_http_json_swallows_flush_oserror():
    from plugin.mcp_server.server import write_http_json

    handler = MockHandler({})

    def _flush():
        raise BrokenPipeError("gone")

    setattr(handler.wfile, "flush", _flush)
    write_http_json(handler, 200, {"ok": True})
    assert 200 in handler.sent_responses


def test_write_http_json_flush_other_error_propagates():
    from plugin.mcp_server.server import write_http_json

    handler = MockHandler({})
    handler.wfile.flush = MagicMock(side_effect=RuntimeError("bug"))
    with pytest.raises(RuntimeError, match="bug"):
        write_http_json(handler, 200, {"ok": True})


def test_shutdown_sse_socket_swallows_oserror_only():
    from plugin.mcp_server.server import _shutdown_sse_socket

    class _Sock:
        def shutdown(self, how):
            raise OSError("closed")

        def close(self):
            raise OSError("closed")

    _shutdown_sse_socket(_Sock())

    class _Bug:
        def shutdown(self, how):
            raise RuntimeError("bug")

        def close(self):
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        _shutdown_sse_socket(_Bug())


def test_handle_mcp_post_routing():
    """Test that handle_mcp_post properly parses body and extracts X-Document-URL."""
    # Setup mock services
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    # We patch _handle_mcp to just record the call, to verify parameters
    with patch.object(mcp_protocol, '_handle_mcp') as mock_handle_mcp:
        body_data = {"jsonrpc": "2.0", "method": "test"}
        body_bytes = json.dumps(body_data).encode("utf-8")

        headers = {
            "Content-Length": str(len(body_bytes)),
            "X-Document-URL": "file:///test/doc.odt"
        }

        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        mock_handle_mcp.assert_called_once()
        args, kwargs = mock_handle_mcp.call_args

        # Verify body
        assert args[0] == body_data
        # Verify handler
        assert args[1] == handler
        # Verify X-Document-URL logic
        assert kwargs.get("document_url") == "file:///test/doc.odt"

def test_handle_mcp_post_no_doc_url():
    """Test handle_mcp_post with missing X-Document-URL header."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    with patch.object(mcp_protocol, '_handle_mcp') as mock_handle_mcp:
        body_bytes = b'{"jsonrpc": "2.0", "method": "test"}'
        headers = {"Content-Length": str(len(body_bytes))}
        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        args, kwargs = mock_handle_mcp.call_args
        assert kwargs.get("document_url") is None

def test_handle_mcp_post_invalid_json():
    """Test handle_mcp_post with invalid JSON body."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    with patch.object(mcp_protocol, '_handle_mcp') as mock_handle_mcp:
        body_bytes = b'{invalid_json}'
        headers = {"Content-Length": str(len(body_bytes))}
        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        # _handle_mcp should not be called if body is invalid
        mock_handle_mcp.assert_not_called()

        # Response should be 400 Bad Request
        assert 400 in handler.sent_responses

        response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
        assert response_data.get("status") == "error"
        assert response_data.get("code") == "PARSE_ERROR"

def test_send_cors_headers_preflight_mode():
    from plugin.mcp_server.cors import send_cors_headers

    handler = MockHandler(
        {
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Headers": "content-type, Mcp-Protocol-Version",
        }
    )
    send_cors_headers(handler, preflight=True)
    headers_dict = dict(handler.sent_headers)
    assert headers_dict.get("Access-Control-Max-Age") == "86400"
    assert "mcp-protocol-version" in headers_dict["Access-Control-Allow-Headers"].lower()
    assert "Mcp-Protocol-Version" in headers_dict["Access-Control-Expose-Headers"]


def test_handle_mcp_post_chunked_is_parse_error_not_jsonrpc():
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)
    handler = MockHandler({"Transfer-Encoding": "chunked"}, b'{"jsonrpc":"2.0","method":"ping"}')

    mcp_protocol.handle_mcp_post(handler)

    assert 400 in handler.sent_responses
    response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
    assert response_data.get("status") == "error"
    assert response_data.get("code") == "PARSE_ERROR"
    assert "Chunked" in response_data.get("message", "")
    assert response_data.get("error", {}).get("code") != -32600
    assert handler.rfile.read() == b""
    assert handler.close_connection is True
    assert dict(handler.sent_headers).get("Connection") == "close"


def test_handle_mcp_post_missing_content_length():
    """Test missing Content-Length header returns a structured JSON-RPC error."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    # Missing Content-Length means read_json_body returns {}
    # and _handle_mcp processes {} which results in a 400 JSON-RPC error.
    body_bytes = b'{"jsonrpc": "2.0", "method": "test"}'
    headers = {}  # No Content-Length
    handler = MockHandler(headers, body_bytes)

    mcp_protocol.handle_mcp_post(handler)

    assert 400 in handler.sent_responses
    response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
    assert response_data.get("jsonrpc") == "2.0"
    assert response_data.get("id") is None
    assert "error" in response_data
    assert response_data["error"].get("code") == -32600
    assert "Invalid JSON-RPC" in response_data["error"].get("message", "")

def test_handle_mcp_post_negative_content_length():
    """Test negative Content-Length header returns a 400 Bad Request error."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    with patch.object(mcp_protocol, '_handle_mcp') as mock_handle_mcp:
        body_bytes = b'{"jsonrpc": "2.0", "method": "test"}'
        headers = {"Content-Length": "-100"}
        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        mock_handle_mcp.assert_not_called()
        assert 400 in handler.sent_responses

        response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
        assert response_data.get("status") == "error"
        assert response_data.get("code") == "PARSE_ERROR"


def _bare_generic_handler(headers, body=b""):
    """Skip BaseHTTPRequestHandler.__init__ (it wants a live socket)."""
    from plugin.mcp_server.server import GenericRequestHandler
    from tests.mcp_server.conftest import StubConnection

    handler = GenericRequestHandler.__new__(GenericRequestHandler)
    handler.headers = headers
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    handler.connection = StubConnection()
    handler.client_address = ("127.0.0.1", 9)
    handler.requestline = "POST /mcp HTTP/1.0"
    handler.request_version = "HTTP/1.0"
    handler.close_connection = False
    return handler


def _response_json(handler) -> tuple[int, dict]:
    raw = handler.wfile.getvalue().decode("utf-8")
    head, _, payload = raw.partition("\r\n\r\n")
    status = int(head.split("\r\n", 1)[0].split(" ", 2)[1])
    return status, json.loads(payload)


def _has_connection_close(handler) -> bool:
    raw = handler.wfile.getvalue().decode("utf-8")
    head, _, _ = raw.partition("\r\n\r\n")
    return any(line.lower() == "connection: close" for line in head.split("\r\n")[1:])


def test_generic_handler_body_cap_timeout_and_negative_length():
    from plugin.mcp_server.server import MCP_HTTP_MAX_BODY_BYTES, _DRAIN_CHUNK_BYTES

    oversized = _bare_generic_handler({"Content-Length": str(MCP_HTTP_MAX_BODY_BYTES + 1)}, b"{}")
    reads: list[int] = []
    oversized.rfile.read1 = lambda n=-1: reads.append(n) or b""
    assert read_json_body(oversized) is None
    assert reads == [_DRAIN_CHUNK_BYTES]
    assert oversized.close_connection is True
    assert _has_connection_close(oversized)
    status, body = _response_json(oversized)
    assert status == 413
    assert body.get("code") == "PARSE_ERROR"
    assert "exceeds" in body.get("message", "")

    stalled = _bare_generic_handler({"Content-Length": "8"}, b"")

    def _timeout(n=-1):
        del n
        raise TimeoutError("stalled")

    stalled.rfile.read = _timeout
    assert read_json_body(stalled) is None
    assert stalled.close_connection is True
    assert _has_connection_close(stalled)
    status, body = _response_json(stalled)
    assert status == 408
    assert body.get("code") == "PARSE_ERROR"

    negative = _bare_generic_handler({"Content-Length": "-1"}, b"{}")
    neg_reads: list[int] = []
    orig_neg_read = negative.rfile.read1

    def _bounded_read(n=-1):
        assert 0 < n <= _DRAIN_CHUNK_BYTES
        neg_reads.append(n)
        return orig_neg_read(n)

    negative.rfile.read1 = _bounded_read
    assert read_json_body(negative) is None
    assert neg_reads
    assert orig_neg_read() == b""
    assert negative.close_connection is True
    assert _has_connection_close(negative)
    status, body = _response_json(negative)
    assert status == 400
    assert body.get("code") == "PARSE_ERROR"
    assert "Invalid Content-Length" in body.get("message", "")

    at_cap = _bare_generic_handler({"Content-Length": str(MCP_HTTP_MAX_BODY_BYTES)}, b"{}")
    seen: list[int] = []

    def _read_cap(n=-1):
        seen.append(n)
        return b"{}"

    at_cap.rfile.read = _read_cap
    assert read_json_body(at_cap) == {}
    assert seen == [MCP_HTTP_MAX_BODY_BYTES]


@pytest.mark.parametrize("raw_len", ["+12", "1_0"])
def test_read_json_body_rejects_non_digit_content_length(raw_len):
    # int() reads "+12" as 12 and "1_0" as 10, so the drain would stop there and leave the rest unread.
    body = b'{"a":  1234}' + b" " * 20
    handler = _bare_generic_handler({"Content-Length": raw_len}, body)
    assert read_json_body(handler) is None
    status, payload = _response_json(handler)
    assert status == 400
    assert payload.get("code") == "PARSE_ERROR"
    assert _has_connection_close(handler)
    assert handler.rfile.read() == b""


def test_read_json_body_accepts_trailing_whitespace_in_content_length():
    # http.client.parse_headers keeps trailing spaces and tabs in header values.
    handler = _bare_generic_handler({"Content-Length": "2 \t"}, b"{}")
    assert read_json_body(handler) == {}


def test_read_json_body_rejects_chunked_and_drains_bounded():
    from plugin.mcp_server.server import _DRAIN_CHUNK_BYTES

    chunked = _bare_generic_handler({"Transfer-Encoding": "chunked"}, b"5\r\nhello\r\n0\r\n\r\n")
    reads: list[int] = []
    orig_read = chunked.rfile.read1

    def _bounded_read(n=-1):
        assert 0 < n <= _DRAIN_CHUNK_BYTES
        reads.append(n)
        return orig_read(n)

    chunked.rfile.read1 = _bounded_read
    assert read_json_body(chunked) is None
    assert reads
    assert orig_read() == b""
    status, body = _response_json(chunked)
    assert status == 400
    assert body.get("code") == "PARSE_ERROR"
    assert "chunked" in body.get("message", "").lower()
    assert chunked.close_connection is True
    assert _has_connection_close(chunked)

    ping_bytes = b'{"jsonrpc":"2.0","method":"ping"}'
    with_both = _bare_generic_handler(
        {"Content-Length": str(len(ping_bytes)), "Transfer-Encoding": "Chunked"},
        ping_bytes,
    )
    assert read_json_body(with_both) is None
    assert with_both.rfile.read() == b""
    status, body = _response_json(with_both)
    assert status == 400
    assert body.get("code") == "PARSE_ERROR"
    assert "chunked" in body.get("message", "").lower()
    assert with_both.close_connection is True
    assert _has_connection_close(with_both)

    identity = _bare_generic_handler(
        {"Transfer-Encoding": "identity", "Content-Length": str(len(b"{}"))},
        b"{}",
    )
    assert read_json_body(identity) == {}


def test_write_http_json_and_close_shuts_down_write_side_and_caps_drain():
    import socket
    from plugin.mcp_server.server import MCP_HTTP_MAX_DRAIN_BYTES

    events: list[str] = []

    class _FakeConn:
        def shutdown(self, how):
            events.append(f"shutdown:{how}")

        def settimeout(self, timeout):
            events.append(f"timeout:{timeout}")

    handler = _bare_generic_handler({"Content-Length": str(MCP_HTTP_MAX_DRAIN_BYTES + 1024)}, b"")
    handler.connection = _FakeConn()
    drained = 0

    def _fake_read(n=-1):
        nonlocal drained
        drained += n
        return b"x" * n

    handler.rfile.read1 = _fake_read
    write_http_json_and_close(handler, 413, {"error": "too big"})
    assert drained == MCP_HTTP_MAX_DRAIN_BYTES
    assert events[0] == f"shutdown:{socket.SHUT_WR}"
    assert events[1].startswith("timeout:")
    assert _has_connection_close(handler)

    # Known-length under-cap drain also uses the bounded read1 loop with linger timeout.
    known_events: list[str] = []

    class _KnownConn:
        def shutdown(self, how):
            known_events.append(f"shutdown:{how}")

        def settimeout(self, timeout):
            known_events.append(f"timeout:{timeout}")

    known = _bare_generic_handler({"Content-Length": "5"}, b"hello")
    known.connection = _KnownConn()
    write_http_json_and_close(known, 400, {"error": "bad version"})
    assert known.rfile.read() == b""
    assert known_events[0] == f"shutdown:{socket.SHUT_WR}"
    assert known_events[1].startswith("timeout:")


@pytest.mark.parametrize(
    "headers",
    [{"Transfer-Encoding": "chunked"}, {"Content-Length": "1024"}],
    ids=["chunked", "known_length"],
)
def test_drain_request_body_discard_stops_at_total_deadline(monkeypatch, headers):
    import socket
    import threading
    from types import SimpleNamespace
    import plugin.mcp_server.server as server_module

    monkeypatch.setattr(server_module, "_DRAIN_DEADLINE_SEC", 0.5)
    a, b = socket.socketpair()
    stop = threading.Event()
    eof_reached = threading.Event()

    def _trickle():
        try:
            for _ in range(60):
                if stop.wait(0.05):
                    return
                b.sendall(b"x")
            eof_reached.set()
        except OSError:
            pass
        finally:
            b.close()

    sender = threading.Thread(target=_trickle, daemon=True)
    rfile = a.makefile("rb", -1)
    handler = SimpleNamespace(
        headers=headers,
        connection=a,
        rfile=rfile,
    )
    sender.start()
    try:
        drain_request_body(handler)
        # Stands in for "returned before the sender's ~3 s EOF" without a wall-clock assert.
        assert not eof_reached.is_set()
    finally:
        stop.set()
        rfile.close()
        a.close()
        sender.join(timeout=2.0)


def test_cors_write_forbidden_writes_403_before_shutdown_and_drain():
    import socket
    from plugin.mcp_server.cors import _write_forbidden

    events: list[str] = []

    class _Conn:
        def shutdown(self, how):
            events.append(f"shutdown:{how}")

        def settimeout(self, timeout):
            events.append(f"timeout:{timeout}")

    handler = _bare_generic_handler({"Transfer-Encoding": "chunked"}, b"5\r\nhello\r\n0\r\n\r\n")
    handler.connection = _Conn()
    orig_end_headers = handler.end_headers

    def _end_headers():
        events.append("end_headers")
        orig_end_headers()

    handler.end_headers = _end_headers
    _write_forbidden(handler)
    assert handler.close_connection is True
    assert handler.rfile.read() == b""
    assert events[0] == "end_headers"
    assert events[1] == f"shutdown:{socket.SHUT_WR}"
    assert events[2].startswith("timeout:")


@pytest.mark.parametrize(
    ("headers_text", "body", "expected_status"),
    [
        (
            "Transfer-Encoding: chunked\r\n",
            b"5\r\nhello\r\n0\r\n\r\n",
            400,
        ),
        (
            f"Content-Length: {4 * 1024 * 1024 + 1024}\r\n",
            b"x" * (4 * 1024 * 1024 + 1024),
            413,
        ),
        (
            "Content-Length: -1\r\n",
            b"{}",
            400,
        ),
        (
            "Content-Length: not-a-number\r\n",
            b"x" * 16384,
            400,
        ),
    ],
    ids=["chunked_400", "oversized_413", "negative_length_400", "invalid_length_400"],
)
def test_read_json_body_refusals_deliver_response_over_tcp_without_rst(headers_text, body, expected_status):
    import socket
    import threading
    from plugin.mcp_server.routes import HttpRouteRegistry, json_route
    from plugin.mcp_server.server import GenericRequestHandler, _ThreadedHTTPServer

    reg = HttpRouteRegistry()
    reg.add("POST", "/echo", json_route(lambda data, _h, _q: (200, data)))
    srv = _ThreadedHTTPServer(("127.0.0.1", 0), GenericRequestHandler)
    srv.route_registry = reg
    srv.bind_host = "127.0.0.1"
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        req_head = (
            f"POST /echo HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Content-Type: application/json\r\n"
            f"{headers_text}"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(req_head)
            sock.sendall(body)
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
        raw = b"".join(chunks)
        head, _sep, response_body = raw.partition(b"\r\n\r\n")
        assert int(head.split(b" ", 2)[1]) == expected_status
        assert any(line.lower() == b"connection: close" for line in head.split(b"\r\n")[1:])
        payload = json.loads(response_body.decode("utf-8"))
        assert payload.get("code") == "PARSE_ERROR"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_handle_error_timeout_does_not_call_super():
    import socket

    from plugin.mcp_server.server import _ThreadedHTTPServer

    server = _ThreadedHTTPServer.__new__(_ThreadedHTTPServer)
    # Before 3.10 these are different classes. On 3.10+ they are one class,
    # and the loop still checks that both names skip the traceback.
    for exc_type in (TimeoutError, socket.timeout):
        try:
            raise exc_type("stalled body")
        except (TimeoutError, socket.timeout):
            with patch("socketserver.BaseServer.handle_error") as super_handle:
                server.handle_error(None, ("127.0.0.1", 1))
        super_handle.assert_not_called()


def test_use_ssl_without_certs_raises_and_closes_listener():
    from plugin.mcp_server.server import HttpServer

    srv = HttpServer(MagicMock(), port=0, host="127.0.0.1", use_ssl=True)
    with pytest.raises(ValueError, match="no certificates"):
        srv.start()
    assert srv._server is None
    assert not srv.is_running()


def test_route_registry_is_per_server_instance():
    from plugin.mcp_server.server import GenericRequestHandler, _ThreadedHTTPServer

    reg_a, reg_b = MagicMock(name="a"), MagicMock(name="b")
    srv_a = _ThreadedHTTPServer(("127.0.0.1", 0), GenericRequestHandler)
    srv_b = _ThreadedHTTPServer(("127.0.0.1", 0), GenericRequestHandler)
    try:
        srv_a.route_registry = reg_a
        srv_b.route_registry = reg_b
        assert srv_a.route_registry is reg_a
        assert srv_b.route_registry is reg_b
        assert not hasattr(GenericRequestHandler, "route_registry")
    finally:
        srv_a.server_close()
        srv_b.server_close()


def test_wrap_accepted_socket_wraps_tls_per_connection():
    from plugin.mcp_server.server import _ThreadedHTTPServer

    server = _ThreadedHTTPServer.__new__(_ThreadedHTTPServer)
    server._accept_pause_until = 0.0
    server._accept_backoff_sec = 0.05
    server.park_idle_connections = False
    server._accept_times = {}
    conn, wrapped = MagicMock(name="conn"), MagicMock(name="tls")
    listener = MagicMock()
    listener.accept.return_value = (conn, ("127.0.0.1", 5))
    server.ssl_ctx = MagicMock()
    server.ssl_ctx.wrap_socket.return_value = wrapped
    processed = []
    server.process_request = lambda c, a: processed.append((c, a))
    server._accept_one(listener)
    assert processed == [(wrapped, ("127.0.0.1", 5))]
    server.ssl_ctx.wrap_socket.assert_called_once_with(conn, server_side=True, do_handshake_on_connect=False)


def test_dispatch_after_start_skips_500_and_closes():
    handler = _bare_generic_handler({"Host": "127.0.0.1"})
    handler.path = "/boom"
    handler.command = "GET"
    route = MagicMock()

    def _half_written(h):
        h.mark_response_started()
        raise RuntimeError("after headers")

    route.handler.side_effect = _half_written
    handler.server = MagicMock()
    handler.server.route_registry.match.return_value = route
    with patch("plugin.mcp_server.server.write_http_json") as send:
        handler._dispatch("GET")
    route.handler.assert_called_once_with(handler)
    send.assert_not_called()
    assert handler.close_connection is True


def test_dispatch_closes_connection_when_500_write_raises_oserror():
    handler = _bare_generic_handler({"Host": "127.0.0.1"})
    handler.path = "/boom"
    handler.command = "GET"
    route = MagicMock()
    route.handler.side_effect = RuntimeError("before headers")
    handler.server = MagicMock()
    handler.server.route_registry.match.return_value = route
    with patch("plugin.mcp_server.server.write_http_json", side_effect=TimeoutError("write stalled")) as send:
        handler._dispatch("GET")
    route.handler.assert_called_once_with(handler)
    send.assert_called_once()
    assert handler.close_connection is True


def test_handle_one_request_disconnect_during_404_is_not_raised():
    class DisconnectingWfile(BytesIO):
        def write(self, b: Any) -> int:
            super().write(b)
            if b" 404 " in b:
                raise BrokenPipeError("client disconnected during 404")
            return len(b)

        def flush(self) -> None:
            raise ConnectionResetError("flush after disconnect")

    req = b"GET /no-such-path HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n"
    handler = _bare_generic_handler({}, req)
    handler.wfile = DisconnectingWfile()
    handler.server = MagicMock()
    handler.server.route_registry = None

    handler.handle_one_request()

    assert handler.close_connection is True
    assert b" 404 " in handler.wfile.getvalue()


def test_handle_one_request_non_disconnect_still_propagates():
    req = b"GET /no-such-path HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n"
    handler = _bare_generic_handler({}, req)
    handler.wfile = BytesIO()
    handler.wfile.write = MagicMock(side_effect=RuntimeError("bug"))
    handler.server = MagicMock()
    handler.server.route_registry = None

    with pytest.raises(RuntimeError, match="bug"):
        handler.handle_one_request()


def test_handle_mcp_post_truncated_json():
    """Test when Content-Length is larger than body (truncated JSON).
    Should hit invalid-json path and not call _handle_mcp."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    with patch.object(mcp_protocol, '_handle_mcp') as mock_handle_mcp:
        # A valid json but we say it's much longer than it is.
        # Wait, if we use a valid json but rfile.read returns it, it might still parse valid!
        # Let's provide an actual truncated json.
        body_bytes = b'{"jsonrpc": "2.0", "method":'
        headers = {"Content-Length": "100"}  # Claiming it's 100 bytes long
        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        mock_handle_mcp.assert_not_called()
        assert 400 in handler.sent_responses

        response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
        assert response_data.get("status") == "error"
        assert response_data.get("code") == "PARSE_ERROR"

def test_handle_mcp_invalid_json_rpc():
    """Test when JSON-RPC method format is unknown or invalid.
    Ensure invalid JSON-RPC method formats return the expected error shape."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    # Valid JSON but unknown method
    body_data = {"jsonrpc": "2.0", "method": "invalid/method", "id": 1}
    body_bytes = json.dumps(body_data).encode("utf-8")
    headers = {"Content-Length": str(len(body_bytes))}
    handler = MockHandler(headers, body_bytes)

    mcp_protocol.handle_mcp_post(handler)

    assert 400 in handler.sent_responses

    response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
    assert response_data.get("jsonrpc") == "2.0"
    assert response_data.get("id") == 1
    assert "error" in response_data
    assert response_data["error"].get("code") == -32601  # Method not found
    assert "Unknown method" in response_data["error"].get("message", "")

def test_handle_mcp_raises():
    """Ensure when _handle_mcp raises or its internal handler raises,
    the server returns a stable error envelope (500)."""
    services = MagicMock()
    mcp_protocol = MCPProtocolHandler(services)

    # We patch _mcp_ping (a valid method) to raise an exception
    with patch.object(mcp_protocol, '_mcp_ping', side_effect=Exception("Test Internal Error")):
        body_data = {"jsonrpc": "2.0", "method": "ping", "id": 42}
        body_bytes = json.dumps(body_data).encode("utf-8")
        headers = {"Content-Length": str(len(body_bytes))}
        handler = MockHandler(headers, body_bytes)

        mcp_protocol.handle_mcp_post(handler)

        # 500 status code is sent
        assert 500 in handler.sent_responses

        response_data = json.loads(handler.wfile.getvalue().decode("utf-8"))
        assert response_data.get("jsonrpc") == "2.0"
        assert response_data.get("id") == 42
        assert "error" in response_data
        assert response_data["error"].get("code") == -32603  # Internal error
        assert "Test Internal Error" in response_data["error"].get("message", "")


def test_try_reserve_sse_capped_at_eight():
    from plugin.mcp_server.server import SSE_MAX_STREAMS, SseRegistry

    reg = SseRegistry()
    for _ in range(SSE_MAX_STREAMS):
        assert reg.reserve() is not None
    assert reg.reserve() is None


def test_try_reserve_sse_after_stop_returns_none():
    from plugin.mcp_server.server import SseRegistry

    reg = SseRegistry()
    reg.stop_all()
    assert reg.reserve() is None


def test_dispatch_resets_response_started_for_subsequent_requests():
    from http.client import HTTPMessage
    from plugin.mcp_server.routes import HttpRouteRegistry, json_route
    from plugin.mcp_server.server import GenericRequestHandler

    registry = HttpRouteRegistry()
    calls = []

    def _handler(body, headers, query):
        del body, headers, query
        calls.append(True)
        if len(calls) == 1:
            return 200, {"status": "first"}
        raise RuntimeError("second request failure")

    registry.add("POST", "/test", json_route(_handler))
    server = MagicMock()
    server.route_registry = registry

    handler = GenericRequestHandler.__new__(GenericRequestHandler)
    handler.server = server
    handler.client_address = ("127.0.0.1", 12345)
    handler.request_version = "HTTP/1.1"

    def _make_headers():
        msg = HTTPMessage()
        msg.add_header("Host", "127.0.0.1")
        msg.add_header("Content-Length", "2")
        return msg

    # First request succeeds
    handler.path = "/test"
    handler.requestline = "POST /test HTTP/1.1"
    handler.headers = _make_headers()
    handler.rfile = BytesIO(b"{}")
    handler.wfile = BytesIO()
    handler._dispatch("POST")
    assert handler._response_started is True
    status1, body1 = _response_json(handler)
    assert status1 == 200
    assert body1 == {"status": "first"}

    # Second request on the same handler fails; error response must be sent
    handler.path = "/test"
    handler.requestline = "POST /test HTTP/1.1"
    handler.headers = _make_headers()
    handler.rfile = BytesIO(b"{}")
    handler.wfile = BytesIO()
    handler._dispatch("POST")
    assert handler._response_started is True
    status2, body2 = _response_json(handler)
    assert status2 == 500
    assert "second request failure" in str(body2)


def test_dispatch_client_disconnect_is_not_a_500():
    skip_if_release_build("log.info stripped in release bundle")
    from http.client import HTTPMessage

    handler = _bare_generic_handler({}, b"{}")
    handler.headers = HTTPMessage()
    handler.headers.add_header("Host", "127.0.0.1")
    handler.headers.add_header("Content-Length", "2")
    handler.path = "/mcp"
    handler.command = "POST"
    route = MagicMock()
    route.handler.side_effect = ConnectionResetError(104, "Connection reset by peer")
    handler.server = MagicMock()
    handler.server.route_registry.match.return_value = route

    with patch("plugin.mcp_server.server.log") as mock_log:
        handler._dispatch("POST")

    assert handler.close_connection is True
    assert handler.wfile.getvalue() == b""
    mock_log.exception.assert_not_called()
    mock_log.info.assert_called_once()


def test_dispatch_body_read_reset_does_not_write_a_500():
    skip_if_release_build("log.info stripped in release bundle")
    from http.client import HTTPMessage

    handler = _bare_generic_handler({}, b"")
    handler.headers = HTTPMessage()
    handler.headers.add_header("Host", "127.0.0.1")
    handler.headers.add_header("Content-Length", "100")
    handler.path = "/mcp"
    handler.command = "POST"

    def _reset(n=-1):
        del n
        raise ConnectionResetError(104, "Connection reset by peer")

    from plugin.mcp_server.routes import Route

    def _reset_on_read(handler: Any) -> None:
        del handler
        raise ConnectionResetError(104, "Connection reset by peer")

    handler.rfile.read = _reset
    handler.server = MagicMock()
    handler.server.route_registry.match.return_value = Route(handler=_reset_on_read)

    with patch("plugin.mcp_server.server.log") as mock_log:
        handler._dispatch("POST")

    assert handler.close_connection is True
    assert handler.wfile.getvalue() == b""
    mock_log.exception.assert_not_called()
    mock_log.info.assert_called_once()


def test_get_status_urls_bracket_ipv6_host():
    st = HttpServer(MagicMock(), 18765, host="::1").get_status()
    assert st["url"] == "http://[::1]:18765"
    assert st["mcp_url"] == "http://[::1]:18765/mcp"
