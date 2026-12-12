# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""MCP protocol document echo and tools/call thread-guard. No LibreOffice."""

import io
import json
import threading
import time
from email.message import Message
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.tool import ToolBase, ToolRegistry
from plugin.framework.send_cancellation import SendCancellation
import plugin.mcp_server.mcp_session as mcp_session
from plugin.mcp_server.mcp_protocol import MCPProtocolHandler, _PreparedMcpCall
from plugin.mcp_server.routes import HttpRouteRegistry
from plugin.mcp_server.server import GenericRequestHandler, SseRegistry
from plugin.mcp_server.wire_types import INVALID_PARAMS, INVALID_REQUEST
from tests.mcp_server.conftest import MockHandler
from plugin.tests.testing_utils import DisposedException


def test_precomputed_echo_shape_and_absence():
    from plugin.framework.tool import ToolContext
    from plugin.mcp_server.mcp_protocol import _PreparedMcpCall, _document_echo_payload

    protocol = MCPProtocolHandler(MagicMock())
    protocol.tool_registry = MagicMock()

    doc = MagicMock()
    doc.URL = "file:///Users/x/Peti%C3%A7%C3%A3o%20Inicial.odt"
    doc.RuntimeUID = "42"

    def make_prepared(echo: dict[str, Any] | None) -> _PreparedMcpCall:
        ctx_mock = MagicMock(spec=ToolContext)
        ctx_mock.send_cancellation = None
        return _PreparedMcpCall(
            tool=MagicMock(),
            context=ctx_mock,
            doc=doc,
            doc_key="test_key",
            needs_gate=False,
            echo=echo,
        )

    protocol.tool_registry.execute.return_value = {"status": "ok"}
    result = protocol._invoke_prepared_mcp_tool(make_prepared(_document_echo_payload(doc)), "test_tool", {})
    assert result["document"]["name"] == "Petição Inicial.odt"
    assert result["document"]["uid"]
    # No doc -> no field; existing field -> untouched.
    protocol.tool_registry.execute.return_value = {"status": "ok"}
    r2 = protocol._invoke_prepared_mcp_tool(make_prepared(_document_echo_payload(None)), "test_tool", {})
    assert "document" not in r2
    protocol.tool_registry.execute.return_value = {"status": "ok", "document": {"name": "keep"}}
    r3 = protocol._invoke_prepared_mcp_tool(make_prepared(_document_echo_payload(doc)), "test_tool", {})
    assert r3["document"]["name"] == "keep"


def test_document_echo_payload_logs_and_returns_none(caplog):
    import logging
    from plugin.mcp_server.mcp_protocol import _document_echo_payload

    class _DocWithFailingURL:
        @property
        def URL(self):
            raise RuntimeError("simulated document URL access failure")

    caplog.set_level(logging.ERROR, logger="plugin.mcp_server.mcp_protocol")
    assert _document_echo_payload(_DocWithFailingURL()) is None
    record = next(r for r in caplog.records if r.exc_info is not None)
    assert "simulated document URL access failure" in str(record.exc_info[1])


def test_long_running_precomputes_echo_without_post_execute_doc_access():
    """Echo is captured once inside _prepare_mcp_execution (main-thread marshal); the worker path attaches
    the precomputed echo and does not read the document again after the tool body runs."""

    class _Registry:
        def get(self, name):
            class _Tool:
                is_mutation = False
                requires_document = True

                def detects_mutation(self):
                    return False

                def requires_document_lock(self, arguments=None):
                    return False

            return _Tool()

        def execute(self, name, context, **kwargs):
            assert "bypass_thread_guard" not in kwargs
            return {"status": "ok"}

    class _FakeMainThread:
        def call(self, fn, *args, **kwargs):
            kwargs.pop("timeout", None)
            kwargs.pop("bound_scope", None)
            return fn(*args, **kwargs)

    class _FakeDocSvc:
        def resolve_document_by_url(self, url):
            doc = type("Doc", (), {"URL": url, "RuntimeUID": "uid-1", "getURL": lambda self: url})()
            return (doc, "writer")

        def get_active_document(self):
            return None

        def detect_doc_type(self, doc):
            return "writer"

    class _FakeServices:
        def __init__(self, registry):
            self.tools = registry
            self.document = _FakeDocSvc()
            self.main_thread = _FakeMainThread()

    registry = _Registry()
    handler = MCPProtocolHandler(_FakeServices(registry))

    with patch("plugin.mcp_server.mcp_protocol._document_echo_payload", return_value={"name": "doc.odt", "uid": "uid-1"}) as mock_echo:
        result = handler._run_tool("any_tool", {}, document_url="file:///doc.odt", cancel=SendCancellation())

    assert result["status"] == "ok"
    assert result["document"] == {"name": "doc.odt", "uid": "uid-1"}
    assert mock_echo.call_count == 1


class _DisposedDoc:
    """First getURL() succeeds for MCP prep; every later call raises DisposedException."""

    def __init__(self):
        self._url_calls = 0

    def getURL(self):
        self._url_calls += 1
        if self._url_calls == 1:
            return "file:///gone.odt"
        raise DisposedException("disposed")

    def supportsService(self, service_name):
        return True


class _LiveDoc:
    def getURL(self):
        return "file:///live.odt"

    def supportsService(self, service_name):
        return True


class _DocSvc:
    def __init__(self, doc):
        self._doc = doc

    def resolve_document_by_url(self, url):
        return (self._doc, "writer")

    def get_active_document(self):
        return self._doc

    def detect_doc_type(self, doc):
        return "writer"

    def open_documents(self):
        return [self._doc] if self._doc is not None else []


class _InlineMain:
    def call(self, fn, *args, **kwargs):
        kwargs.pop("timeout", None)
        kwargs.pop("bound_scope", None)
        return fn(*args, **kwargs)


class _Services:
    def __init__(self, tools, doc):
        self.tools = tools
        self.document = _DocSvc(doc)
        self.config = MagicMock()
        self.config.get.side_effect = lambda key, default=None: default
        self.main_thread = _InlineMain()


class _SyncProbe(ToolBase):
    """Real tool so execute_safe's disposed-document check runs."""

    name = "sync_probe"
    description = "probe"
    parameters = {"type": "object", "properties": {"note": {"type": "string"}}}
    uno_services = None
    doc_types = None
    is_mutation = True
    long_running = False
    requires_document = True

    def __init__(self):
        self.body_calls: list[dict] = []

    def execute(self, ctx, **kwargs):
        self.body_calls.append(dict(kwargs))
        return {"status": "ok", "note": kwargs.get("note")}


def _handler(doc, tool):
    registry = ToolRegistry(MagicMock())
    registry.register(tool)
    return MCPProtocolHandler(_Services(registry, doc))


def _watch_execute_safe(handler):
    """Fail if MCP passes bypass_thread_guard, and count execute_safe entries."""
    registry = handler.tool_registry
    real_execute = registry.execute
    seen: list[dict] = []

    def execute(tool_name, ctx, *args, **kwargs):
        assert args == ()
        assert "bypass_thread_guard" not in kwargs
        tool = registry.get(tool_name)
        safe_calls: list[dict] = []
        original_safe = None
        if tool is not None:
            original_safe = tool.execute_safe

            def execute_safe(ctx, **tool_kwargs):
                safe_calls.append(dict(tool_kwargs))
                return original_safe(ctx, **tool_kwargs)

            tool.execute_safe = execute_safe
        try:
            return real_execute(tool_name, ctx, *args, **kwargs)
        finally:
            seen.append({"kwargs": dict(kwargs), "execute_safe": len(safe_calls)})
            if original_safe is not None and tool is not None:
                tool.execute_safe = original_safe

    registry.execute = execute
    return seen


def _payload(result):
    if isinstance(result, dict) and "content" in result:
        return json.loads(result["content"][0]["text"])
    return result


def test_tools_call_rejects_unadvertised_tiers():
    class FakeTool(ToolBase):
        name = "secret_tool"
        tier = "specialized"
        description = "secret"
        parameters = {}
        def execute(self, ctx, **kwargs):
            return "done"

    class FakeChatTool(ToolBase):
        name = "chat_tool"
        tier = "chat"
        description = "chat"
        parameters = {}
        def execute(self, ctx, **kwargs):
            return "done"

    # Fake services so we can mock config
    class FakeServices:
        def __init__(self, mode, tools=None):
            self.mode = mode
            self.tools = tools
            class FakeConfig:
                def get(inner_self, key, default):
                    if key == "mcp.tool_exposure_mode":
                        return self.mode
                    return default
            self.config = FakeConfig()
            self.document = _DocSvc(_LiveDoc())
            self.main_thread = _InlineMain()

    registry = ToolRegistry(FakeServices("delegate"))
    registry._tools["secret_tool"] = FakeTool()
    registry._tools["chat_tool"] = FakeChatTool()

    # 1. delegate mode: rejects 'specialized' and 'chat'
    handler_delegate = MCPProtocolHandler(FakeServices("delegate", tools=registry))
    handler_delegate._tool_exposure_mode = lambda: "delegate"
    handler_delegate.tool_registry = registry

    res1 = handler_delegate._mcp_tools_call({"name": "secret_tool", "arguments": {}}, cancel=SendCancellation())
    assert res1.get("isError") is True
    assert _payload(res1)["code"] == "UNKNOWN_TOOL"

    res2 = handler_delegate._mcp_tools_call({"name": "chat_tool", "arguments": {}}, cancel=SendCancellation())
    assert res2.get("isError") is True
    assert _payload(res2)["code"] == "UNKNOWN_TOOL"

    # 2. direct_flat mode: allows 'specialized', rejects 'chat'
    handler_flat = MCPProtocolHandler(FakeServices("direct_flat", tools=registry))
    handler_flat._tool_exposure_mode = lambda: "direct_flat"
    handler_flat.tool_registry = registry
    handler_flat.event_bus = MagicMock()

    res3 = handler_flat._mcp_tools_call({"name": "secret_tool", "arguments": {}}, cancel=SendCancellation())
    # The specialized tool is accepted in direct_flat mode and its result comes back as a non-error MCP result.
    assert "isError" not in res3
    assert _payload(res3) == "done"

    res4 = handler_flat._mcp_tools_call({"name": "chat_tool", "arguments": {}}, cancel=SendCancellation())
    assert res4.get("isError") is True
    assert _payload(res4)["code"] == "UNKNOWN_TOOL"


@pytest.mark.parametrize("bypass", [True, 1, "yes"])
def test_tools_call_cannot_skip_disposed_document_check(bypass):
    """A client bypass_thread_guard value must still go through execute_safe.

    bypass_thread_guard must not reach ToolRegistry.execute, which skips the
    disposed-document check. MCP must strip the key and never forward the keyword.
    """
    tool = _SyncProbe()
    handler = _handler(_DisposedDoc(), tool)
    seen = _watch_execute_safe(handler)
    args = {"bypass_thread_guard": bypass, "note": "keep"}

    direct = handler._run_tool("sync_probe", dict(args), document_url="file:///gone.odt", cancel=SendCancellation())
    assert direct["code"] == "DOCUMENT_DISPOSED"
    assert direct["status"] == "error"

    handler.services.document._doc = _DisposedDoc()
    wrapped = handler._mcp_tools_call({"name": "sync_probe", "arguments": dict(args)}, cancel=SendCancellation())
    assert wrapped["isError"] is True
    assert _payload(wrapped)["code"] == "DOCUMENT_DISPOSED"

    tool.long_running = False
    handler.services.document._doc = _DisposedDoc()
    debug = handler._debug_call_tool("sync_probe", dict(args), document_url="file:///gone.odt")
    handler.services.document._doc = _DisposedDoc()
    backpressure = handler._run_tool("sync_probe", dict(args), document_url="file:///gone.odt", cancel=SendCancellation())
    assert debug["code"] == "DOCUMENT_DISPOSED"
    assert backpressure["code"] == "DOCUMENT_DISPOSED"
    assert tool.body_calls == []
    assert seen and all(call["execute_safe"] == 1 for call in seen)
    assert all("bypass_thread_guard" not in call["kwargs"] for call in seen)
    assert all(call["kwargs"].get("note") == "keep" for call in seen)


def test_tools_call_keeps_real_arguments_when_stripping_bypass():
    tool = _SyncProbe()
    handler = _handler(_LiveDoc(), tool)
    seen = _watch_execute_safe(handler)
    result = handler._run_tool("sync_probe", {"bypass_thread_guard": True, "note": "keep"}, document_url="file:///live.odt", cancel=SendCancellation())
    assert result["status"] == "ok"
    assert result["note"] == "keep"
    assert tool.body_calls == [{"note": "keep"}]
    assert seen == [{"kwargs": {"note": "keep"}, "execute_safe": 1}]


def test_long_running_bypass_still_marshals_to_the_main_thread():
    """Long-running tools/call must marshal execute_safe on the main thread, not tool.execute on the worker.
    MCP must strip bypass_thread_guard so the worker never runs tool.execute directly.
    """
    tool = _SyncProbe()
    handler = _handler(_LiveDoc(), tool)
    seen = _watch_execute_safe(handler)
    marshalled = []

    def fake_marshal(fn):
        marshalled.append(threading.current_thread().name)
        return fn()

    box = {}

    def worker():
        box["result"] = handler._mcp_tools_call({"name": "sync_probe", "arguments": {"bypass_thread_guard": True, "note": "keep"}}, cancel=SendCancellation())

    with patch("plugin.framework.queue_executor.main.call", side_effect=fake_marshal):
        thread = threading.Thread(target=worker, name="http-worker")
        thread.start()
        thread.join()

    assert marshalled == ["http-worker"]
    assert tool.body_calls == [{"note": "keep"}]
    assert _payload(box["result"])["status"] == "ok"
    assert seen == [{"kwargs": {"note": "keep"}, "execute_safe": 1}]


def test_backpressure_and_debug_bypass_still_marshals_to_the_main_thread():
    tool = _SyncProbe()
    tool.long_running = False
    handler = _handler(_LiveDoc(), tool)
    seen = _watch_execute_safe(handler)
    marshalled = []

    def fake_marshal(fn):
        marshalled.append("marshal")
        return fn()

    box = {}

    def worker():
        box["debug"] = handler._debug_call_tool("sync_probe", {"bypass_thread_guard": True, "note": "keep"}, document_url="file:///live.odt")
        box["direct"] = handler._run_tool("sync_probe", {"bypass_thread_guard": True}, document_url="file:///live.odt", cancel=SendCancellation())

    with patch("plugin.framework.queue_executor.main.call", side_effect=fake_marshal):
        thread = threading.Thread(target=worker, name="http-worker")
        thread.start()
        thread.join()

    assert marshalled == ["marshal", "marshal"]
    assert tool.body_calls == [{"note": "keep"}, {}]
    assert box["debug"]["status"] == "ok"
    assert box["direct"]["status"] == "ok"
    assert len(seen) == 2
    assert all(call["execute_safe"] == 1 for call in seen)
    assert all("bypass_thread_guard" not in call["kwargs"] for call in seen)


class _NoHeaders:
    def get(self, name, default=None):
        del name
        return default


def test_notification_batch_includes_session_id(monkeypatch):
    """HTTP 202 for a notifications-only batch must refresh Mcp-Session-Id."""

    monkeypatch.setattr(mcp_session, "current_session_id", lambda: "sess-batch")
    handler = MagicMock()
    handler.headers = _NoHeaders()
    sent: list[tuple[str, str]] = []
    handler.send_header.side_effect = lambda key, value: sent.append((key, value))
    services = MagicMock()
    services.tools = MagicMock()
    mcp = MCPProtocolHandler(services)
    batch = [{"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}]
    mcp._handle_mcp(batch, handler)
    handler.send_response.assert_called_with(202)
    assert ("Mcp-Session-Id", "sess-batch") in sent


def test_stale_batch_containing_initialize_is_404(monkeypatch):
    monkeypatch.setattr(mcp_session, "current_session_id", lambda: "live-session")

    class _DeadHeaders:
        def get(self, name, default=None):
            if name == "Mcp-Session-Id":
                return "dead-session"
            return default

    handler = MagicMock()
    handler.headers = _DeadHeaders()
    services = MagicMock()
    mcp = MCPProtocolHandler(services)
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    with patch.object(MCPProtocolHandler, "_process_jsonrpc") as mock_process:
        mcp._handle_mcp(batch, handler)
        mock_process.assert_not_called()
    handler.send_response.assert_called_with(404)


def test_debug_endpoint_auth_matrix(monkeypatch):
    services = MagicMock()
    handler = MCPProtocolHandler(services, debug_token="secret-token-123")

    for method in ("GET", "POST"):
        # 1. Loopback without token -> 403
        req = MockHandler({})
        req.client_address = ("127.0.0.1", 12345)
        _invoke_debug(handler, method, req)
        assert req.sent_responses == [403]

        # 2. Loopback with token -> 200 even when current_tunnel() is running and with X-Forwarded-For
        mock_tunnel = MagicMock()
        mock_tunnel.is_running = True
        monkeypatch.setattr("plugin.mcp_server.current_tunnel", lambda: mock_tunnel)
        req = MockHandler({
            "X-WriterAgent-Debug-Token": "secret-token-123",
            "X-Forwarded-For": "1.2.3.4",
        })
        req.client_address = ("127.0.0.1", 12345)
        _invoke_debug(handler, method, req)
        assert req.sent_responses == [200]

        # 3. Non-loopback peer with token -> 403
        req = MockHandler({"X-WriterAgent-Debug-Token": "secret-token-123"})
        req.client_address = ("192.168.1.50", 12345)
        _invoke_debug(handler, method, req)
        assert req.sent_responses == [403]

        # 4. Request with Origin header -> 403 with valid token
        req = MockHandler({
            "X-WriterAgent-Debug-Token": "secret-token-123",
            "Origin": "http://localhost:3000",
        })
        req.client_address = ("127.0.0.1", 12345)
        _invoke_debug(handler, method, req)
        assert req.sent_responses == [403]


def _invoke_debug(handler: MCPProtocolHandler, method: str, req: MockHandler) -> None:
    if method == "GET":
        handler.handle_debug_info(req)
    else:
        with patch("plugin.mcp_server.mcp_protocol.read_json_body", return_value={}):
            handler.handle_debug_post(req)


def test_debug_non_ascii_token_compares_utf8_bytes():
    """A non-ASCII debug token is compared as UTF-8 bytes, so it is 200 or 403, never TypeError."""
    services = MagicMock()
    cases = (
        (MCPProtocolHandler(services, debug_token="tökën"), "tökën", 200),
        (MCPProtocolHandler(services, debug_token="secret-token-123"), "tökën", 403),
    )
    for protocol, token, expect in cases:
        for method in ("GET", "POST"):
            req = MockHandler({"X-WriterAgent-Debug-Token": token})
            req.client_address = ("127.0.0.1", 9)
            _invoke_debug(protocol, method, req)
            assert req.sent_responses == [expect]


@pytest.mark.parametrize("addr", [None, (), "127.0.0.1", (None, 1), ("", 1), (123, 80)])
def test_debug_missing_or_malformed_peer_is_forbidden(addr):
    """A missing or unusable client_address is refused even with a valid debug token."""
    services = MagicMock()
    protocol = MCPProtocolHandler(services, debug_token="secret-token-123")
    for method in ("GET", "POST"):
        req = MockHandler({"X-WriterAgent-Debug-Token": "secret-token-123"})
        req.client_address = addr
        _invoke_debug(protocol, method, req)
        assert req.sent_responses == [403]


@pytest.mark.parametrize("payload", [[1, 2], 1, "x", True])
def test_handle_debug_post_rejects_non_object_json(payload):
    services = MagicMock()
    handler = MCPProtocolHandler(services, debug_token="test-token")

    raw = json.dumps(payload).encode("utf-8")
    mock_req = MockHandler({
        "Content-Length": str(len(raw)),
        "X-WriterAgent-Debug-Token": "test-token",
    }, body=raw)
    mock_req.client_address = ("127.0.0.1", 12345)
    handler.handle_debug_post(mock_req)

    assert 400 in mock_req.sent_responses
    assert 500 not in mock_req.sent_responses
    assert json.loads(mock_req.wfile.getvalue().decode("utf-8")) == {"error": "JSON body must be an object"}


def test_debug_call_tool_rejects_non_dict_args():
    services = MagicMock()
    handler = MCPProtocolHandler(services)
    res = handler._debug_call_tool("my_tool", [])
    assert isinstance(res, dict) and "error" in res


def _free_port() -> int:
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def _read_until(sock: Any, needle: bytes, timeout: float = 2.0) -> bytes:
    sock.settimeout(timeout)
    data = b""
    deadline = time.monotonic() + timeout
    while needle not in data:
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for %r in %r" % (needle, data[:300]))
        chunk = sock.recv(4096)
        if not chunk:
            raise AssertionError("eof before %r in %r" % (needle, data[:300]))
        data += chunk
    return data


def _alive(tcp_server):
    with tcp_server.sse_registry.lock:
        return [thread for thread in list(tcp_server.sse_registry.threads) if thread.is_alive()]


def _wait_alive(tcp_server, want: bool, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = bool(_alive(tcp_server))
        if alive == want:
            return True
        time.sleep(0.02)
    return bool(_alive(tcp_server)) == want


def test_http_server_stop_ends_sse_keepalive():
    """stop() must wake the SSE request thread instead of leaving it in select."""
    import socket

    from plugin.mcp_server.routes import HttpRouteRegistry
    from plugin.mcp_server.server import HttpServer

    services = MagicMock()
    services.tools = MagicMock()
    protocol = MCPProtocolHandler(services)
    registry = HttpRouteRegistry()
    registry.add("GET", "/mcp", protocol.handle_mcp_sse)

    srv = None
    client = None
    last_error = None
    for _attempt in range(3):
        candidate = HttpServer(route_registry=registry, port=_free_port(), host="127.0.0.1")
        try:
            candidate.start()
            srv = candidate
            break
        except OSError as exc:
            last_error = exc
            candidate.stop()
    if srv is None or srv._server is None:
        pytest.fail("HTTP server did not bind: %s" % last_error)
    try:
        with patch("plugin.mcp_server.server.SSE_MAX_STREAMS", 1):
            for _spin in range(40):
                try:
                    client = socket.create_connection(("127.0.0.1", srv.port), timeout=2)
                    break
                except ConnectionRefusedError:
                    time.sleep(0.05)
            assert client is not None
            client.sendall(b"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\nConnection: keep-alive\r\n\r\n")
            _read_until(client, b": keepalive")
            assert _wait_alive(srv._server, True)

            client2 = socket.create_connection(("127.0.0.1", srv.port), timeout=2)
            try:
                client2.sendall(b"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n")
                resp = _read_until(client2, b"405")
                assert b"405" in resp
                assert b"Allow: POST, DELETE, OPTIONS" in resp
            finally:
                client2.close()

            assert len(_alive(srv._server)) == 1

            srv.stop()
            assert _wait_alive(srv._server, False), "SSE keepalive thread still alive after HttpServer.stop"
            client.settimeout(2)
            try:
                client.recv(4096)
            except socket.timeout:
                raise AssertionError("client socket still open after HttpServer.stop") from None
    finally:
        if client is not None:
            client.close()
        if srv is not None:
            srv.stop()


def test_sse_keepalive_readable_socket_uses_plain_recv():
    services = MagicMock()
    protocol = MCPProtocolHandler(services)

    sock = MagicMock()
    recv_calls = []
    recv_returns = [b"x", b""]

    def _recv(*args):
        recv_calls.append(args)
        if len(args) > 1 and args[1] != 0:
            raise ValueError("non-zero flags not allowed")
        if recv_returns:
            return recv_returns.pop(0)
        return b""

    sock.recv.side_effect = _recv

    http = MagicMock()
    http.connection = sock
    stop_event = threading.Event()
    sse = MagicMock()
    sse.reserve.return_value = stop_event
    http.server = MagicMock(sse_registry=sse)

    with patch("plugin.mcp_server.mcp_protocol.select.select", return_value=([sock], [], [])):
        protocol._run_sse_keepalive_loop(http, interval=30)

    sse.release.assert_called_once_with(sock)
    assert len(recv_calls) == 2


def test_mcp_run_tool_captures_send_cancellation() -> None:
    seen_cancels: list[Any] = []
    bound_scopes: list[Any] = []

    class _CancelProbeTool(ToolBase):
        name = "my_tool"
        description = "probe"
        requires_document = False

        def execute(self, ctx, **kwargs):
            seen_cancels.append(ctx.send_cancellation)
            return {"status": "ok"}

    class _RecordingMain(_InlineMain):
        def call(self, fn, *args, **kwargs):
            bound_scopes.append(kwargs.get("bound_scope"))
            return super().call(fn, *args, **kwargs)

    handler = _handler(_LiveDoc(), _CancelProbeTool())
    handler.queue_executor = _RecordingMain()
    scope = SendCancellation()

    res = handler._run_tool("my_tool", {}, cancel=scope)

    assert res["status"] == "ok"
    assert seen_cancels == [scope]
    assert scope in bound_scopes

def test_async_long_running_uses_execute_safe_without_bypass_keyword():
    """is_async tools are the long-running path and still use execute_safe."""

    class _AsyncProbe(ToolBase):
        name = "async_probe"
        description = "probe"
        parameters = {"type": "object", "properties": {"note": {"type": "string"}}}
        uno_services = None
        doc_types = None
        requires_document = True
        long_running = True
        timeout = 30

        def __init__(self):
            self.body_calls: list[dict] = []

        def is_async(self):
            return True

        def execute(self, ctx, **kwargs):
            self.body_calls.append(dict(kwargs))
            return {"status": "ok", "note": kwargs.get("note")}

    tool = _AsyncProbe()
    handler = _handler(_LiveDoc(), tool)
    seen = _watch_execute_safe(handler)
    marshalled = []

    def fail_marshal(fn):
        marshalled.append(fn)
        raise AssertionError("is_async MCP tool must not be marshalled to the main thread")

    with patch("plugin.framework.queue_executor.main.call", side_effect=fail_marshal):
        result = handler._run_tool("async_probe", {"bypass_thread_guard": False, "note": "keep"}, document_url="file:///live.odt", cancel=SendCancellation())

    assert marshalled == []
    assert result["status"] == "ok"
    assert result["note"] == "keep"
    assert tool.body_calls == [{"note": "keep"}]
    assert seen == [{"kwargs": {"note": "keep"}, "execute_safe": 1}]


def test_document_url_not_popped_when_declared():
    class MockDocUrlTool(ToolBase):
        name = "doc_url_mock"
        parameters = {"properties": {"document_url": {"type": "string"}}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    registry = ToolRegistry(MagicMock())
    registry._tools["doc_url_mock"] = MockDocUrlTool()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    seen: list[dict[str, Any]] = []
    with patch.object(handler, "_run_tool", side_effect=lambda name, args, **kw: seen.append(args) or {"status": "ok"}):
        handler._mcp_tools_call({"name": "doc_url_mock", "arguments": {"document_url": "test"}}, cancel=SendCancellation())
    assert seen == [{"document_url": "test"}]


def test_mcp_tools_call_pops_undeclared_document_url_over_header():
    class _DummyTool(ToolBase):
        name = "dummy_tool"
        parameters = {"properties": {"arg1": {"type": "string"}}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    registry = ToolRegistry(MagicMock())
    registry._tools["dummy_tool"] = _DummyTool()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    seen: list[tuple[str, dict[str, Any], Any]] = []
    with patch.object(
        handler,
        "_run_tool",
        side_effect=lambda name, args, **kw: seen.append((name, args, kw.get("document_url"))) or {"status": "ok"},
    ):
        handler._mcp_tools_call(
            {"name": "dummy_tool", "arguments": {"arg1": "value", "document_url": "file:///my/custom/doc.odt"}},
            document_url="file:///default/header/doc.odt",
            cancel=SendCancellation(),
        )
    assert seen == [("dummy_tool", {"arg1": "value"}, "file:///my/custom/doc.odt")]


def test_debug_call_tool_shares_document_url_rules():
    """POST /debug call_tool prefers arguments.document_url and pops it only when undeclared."""

    class _Declared(ToolBase):
        name = "declared_url"
        parameters = {"properties": {"document_url": {"type": "string"}, "note": {"type": "string"}}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class _Undeclared(ToolBase):
        name = "undeclared_url"
        parameters = {"properties": {"note": {"type": "string"}}}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    registry = ToolRegistry(MagicMock())
    registry._tools["declared_url"] = _Declared()
    registry._tools["undeclared_url"] = _Undeclared()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    seen: list[tuple[str, dict[str, Any], Any]] = []
    with patch.object(
        handler,
        "_run_tool",
        side_effect=lambda name, args, **kw: seen.append((name, dict(args), kw.get("document_url"))) or {"status": "ok"},
    ):
        handler._debug_call_tool(
            "declared_url",
            {"document_url": "file:///arg.odt", "note": "n"},
            document_url="file:///header.odt",
        )
        handler._debug_call_tool(
            "undeclared_url",
            {"document_url": "file:///arg.odt", "note": "n"},
            document_url="file:///header.odt",
        )
        handler._debug_call_tool("declared_url", {"document_url": "file:///only-arg.odt"})
        handler._debug_call_tool("undeclared_url", {"note": "only"}, document_url="file:///header.odt")
    assert seen == [
        ("declared_url", {"document_url": "file:///arg.odt", "note": "n"}, "file:///arg.odt"),
        ("undeclared_url", {"note": "n"}, "file:///arg.odt"),
        ("declared_url", {"document_url": "file:///only-arg.odt"}, "file:///only-arg.odt"),
        ("undeclared_url", {"note": "only"}, "file:///header.odt"),
    ]


def test_timeout_zero_rejects_async_tool():
    class MockAsyncZeroTimeoutTool(ToolBase):
        name = "async_zero_timeout"
        timeout = 0

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

        def is_async(self):
            return True

    registry = ToolRegistry(MagicMock())
    registry._tools["async_zero_timeout"] = MockAsyncZeroTimeoutTool()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    result = handler._prepare_mcp_execution("async_zero_timeout", {}, None, cancel=SendCancellation())
    assert isinstance(result, dict)
    assert result["status"] == "error"
    assert result["code"] == "TOOL_EXECUTION_ERROR"


def test_async_tool_without_timeout_runs():
    class MockAsyncNoTimeoutTool(ToolBase):
        name = "async_no_timeout"

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

        def is_async(self):
            return True

    registry = ToolRegistry(MagicMock())
    registry._tools["async_no_timeout"] = MockAsyncNoTimeoutTool()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    result = handler._prepare_mcp_execution("async_no_timeout", {}, None, cancel=SendCancellation())
    assert isinstance(result, _PreparedMcpCall)
    assert result.is_async is True


def test_is_async_uses_long_running_path():
    """Tools with is_async() exactly True set is_async on _PreparedMcpCall and run inline."""
    class _AsyncProbe(ToolBase):
        name = "async_probe"
        description = "probe"
        parameters = {"type": "object", "properties": {}}
        is_mutation = False
        long_running = False
        requires_document = False
        timeout = 30

        def is_async(self) -> bool:
            return True

        def execute(self, ctx, **kwargs):
            return {"status": "ok", "from_long_running": True}

    tool = _AsyncProbe()
    handler = _handler(None, tool)

    prep = handler._prepare_mcp_execution("async_probe", {}, cancel=SendCancellation())
    assert prep.is_async is True

    result = handler._mcp_tools_call({"name": "async_probe", "arguments": {}}, cancel=SendCancellation())
    payload = _payload(result)
    assert payload.get("from_long_running") is True


def test_initialize_with_supported_older_version_passes(mcp_server, monkeypatch):
    """Test 1: initialize with 2025-06-18 then a POST with that MCP-Protocol-Version header passes."""
    import urllib.request

    # Init
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    }
    req = urllib.request.Request(f"{mcp_server}/mcp", method="POST", data=json.dumps(init_payload).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as response:
        assert response.status == 200
        res = json.loads(response.read().decode())
        assert res["result"]["protocolVersion"] == "2025-06-18"

    # POST
    post_payload = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "ping"
    }
    req2 = urllib.request.Request(f"{mcp_server}/mcp", method="POST", data=json.dumps(post_payload).encode("utf-8"))
    req2.add_header("Content-Type", "application/json")
    req2.add_header("Mcp-Protocol-Version", "2025-06-18")
    with urllib.request.urlopen(req2, timeout=5) as response2:
        assert response2.status == 200

def test_initialize_with_unsupported_version_returns_server_version(mcp_server, monkeypatch):
    """Test 2: initialize with foo returns the server version."""
    import urllib.request
    from plugin.mcp_server.wire_types import MCP_PROTOCOL_VERSION

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "foo", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    }
    req = urllib.request.Request(f"{mcp_server}/mcp", method="POST", data=json.dumps(init_payload).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as response:
        assert response.status == 200
        res = json.loads(response.read().decode())
        assert res["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION


def test_post_does_not_register_sse_keepalive(mcp_server, monkeypatch):
    """POST /sse and /mcp must NOT register in SseRegistry (only SSE stream threads are joined in stop)."""
    import urllib.request
    from plugin.mcp_server.server import SseRegistry

    events = []
    orig_reserve = SseRegistry.reserve

    def fake_reserve(self, sock=None):
        events.append("reserve")
        return orig_reserve(self, sock)

    monkeypatch.setattr(SseRegistry, "reserve", fake_reserve)

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "ping"
    }
    req = urllib.request.Request(f"{mcp_server}/sse", method="POST", data=json.dumps(payload).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as response:
        assert response.status == 200

    # POST handlers must not register keepalives
    assert "reserve" not in events


def test_initialize_non_string_protocol_version_returns_invalid_params():
    """Non-string protocolVersion (e.g. list, dict, int) must return JSON-RPC INVALID_PARAMS (-32602), not HTTP 500."""
    from plugin.mcp_server.wire_types import INVALID_PARAMS

    services = MagicMock()
    protocol = MCPProtocolHandler(services)

    for bad_version in ([1, 2], {"ver": "1"}, 123, True):
        msg = {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "initialize",
            "params": {"protocolVersion": bad_version, "capabilities": {}}
        }
        res = protocol._process_jsonrpc(msg)
        assert res is not None
        status, response = res
        assert status == 400
        assert "error" in response
        assert response["error"]["code"] == INVALID_PARAMS
        assert "string" in response["error"]["message"].lower()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"jsonrpc": "2.0", "id": 7, "method": "", "params": {}}, 7),
        ({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": []}, 3),
        ({"jsonrpc": "1.0", "id": "abc", "method": "ping"}, "abc"),
        ({"jsonrpc": "2.0", "id": True, "method": "ping", "params": {}}, None),
    ],
)
def test_process_jsonrpc_echoes_detectable_id(message, expected):
    from plugin.mcp_server import wire_types

    status, body = MCPProtocolHandler(MagicMock())._process_jsonrpc(message)
    assert status == 400
    assert body["id"] == expected
    assert body["error"]["code"] == wire_types.INVALID_REQUEST


def test_tool_exposure_mode_config_error_propagates():
    services = MagicMock()
    handler = MCPProtocolHandler(services)
    with patch("plugin.framework.config.get_config", side_effect=RuntimeError("config")):
        with pytest.raises(RuntimeError, match="config"):
            handler._tool_exposure_mode()


def test_real_active_document_does_not_swallow_supports_service():
    from plugin.mcp_server.mcp_protocol import _real_active_document

    doc = MagicMock()
    doc.supportsService.side_effect = RuntimeError("disposed")
    svc = MagicMock()
    svc.get_active_document.return_value = doc
    with pytest.raises(RuntimeError, match="disposed"):
        _real_active_document(svc)

    doc.supportsService.side_effect = None
    doc.supportsService.return_value = False
    assert _real_active_document(svc) is None


def test_resolve_exception_is_not_document_not_found():
    from plugin.framework.errors import DocumentDisposedError

    services = MagicMock()
    tool = MagicMock()
    tool.requires_document = True
    services.tools.get.return_value = tool
    services.document.resolve_document_by_url.side_effect = DocumentDisposedError("closed", object_type="Document")
    handler = MCPProtocolHandler(services)
    with pytest.raises(DocumentDisposedError):
        handler._prepare_mcp_execution("apply_content", {}, document_url="file:///gone.odt", cancel=SendCancellation())


def test_unresolved_document_url_is_still_document_not_found():
    services = MagicMock()
    tool = MagicMock()
    tool.requires_document = True
    services.tools.get.return_value = tool
    services.document.resolve_document_by_url.return_value = (None, None)
    handler = MCPProtocolHandler(services)
    result = handler._prepare_mcp_execution("apply_content", {}, document_url="file:///missing.odt", cancel=SendCancellation())
    assert result["code"] == "DOCUMENT_NOT_FOUND"
    assert "missing.odt" in result["message"]


def test_open_documents_failure_is_not_no_document_open():
    services = MagicMock()
    tool = MagicMock()
    tool.requires_document = True
    services.tools.get.return_value = tool
    services.document.get_active_document.return_value = None
    services.document.open_documents.side_effect = RuntimeError("desktop")
    handler = MCPProtocolHandler(services)
    with pytest.raises(RuntimeError, match="desktop"):
        handler._prepare_mcp_execution("t", {}, cancel=SendCancellation())


def test_draw_page_index_failure_propagates():
    services = MagicMock()
    tool = MagicMock()
    tool.requires_document = True
    services.tools.get.return_value = tool
    services.document.resolve_document_by_url.return_value = (MagicMock(), "draw")
    handler = MCPProtocolHandler(services)
    with patch("plugin.draw.bridge.DrawBridge", side_effect=RuntimeError("no page")):
        with pytest.raises(RuntimeError, match="no page"):
            handler._prepare_mcp_execution("t", {}, document_url="file:///a.odg", cancel=SendCancellation())


def test_sse_keepalive_unexpected_error_is_logged(caplog):
    import logging

    protocol = MCPProtocolHandler(MagicMock())
    http = MagicMock()
    http.wfile.write.side_effect = RuntimeError("bug")
    http.connection = MagicMock()
    sse = MagicMock()
    stop_event = threading.Event()
    sse.reserve.return_value = stop_event
    http.server = MagicMock(sse_registry=sse)
    with caplog.at_level(logging.ERROR, logger="plugin.mcp_server.mcp_protocol"):
        protocol._run_sse_keepalive_loop(http, interval=30)
    sse.release.assert_called_once()
    assert any(r.exc_info is not None for r in caplog.records)


def test_process_jsonrpc_writeragent_exception_keeps_message():
    from plugin.framework.errors import WriterAgentException

    protocol = MCPProtocolHandler(MagicMock())
    with patch.object(protocol, "_mcp_ping", side_effect=WriterAgentException("bad thing", code="CONFIG_ERROR")):
        status, body = protocol._process_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert status == 500
    assert body["error"]["message"] == "bad thing"
    assert body["error"]["data"]["code"] == "CONFIG_ERROR"


def test_open_sse_stream_releases_reservation_on_unexpected_header_error():
    protocol = MCPProtocolHandler(MagicMock())
    handler = MagicMock()
    handler.headers = {}
    handler.server = MagicMock()
    sse = MagicMock()
    sse.reserve.return_value = threading.Event()
    handler.server.sse_registry = sse
    handler.connection = MagicMock()

    def send_header_side_effect(name: str, value: str) -> None:
        if name == "Cache-Control":
            raise RuntimeError("unexpected header failure")

    handler.send_header.side_effect = send_header_side_effect

    with pytest.raises(RuntimeError, match="unexpected header failure"):
        protocol._open_sse_stream(handler)

    sse.release.assert_called_once_with(handler.connection)




@pytest.mark.parametrize("lock", [True, False])
def test_prepare_mcp_execution_passes_arguments_to_requires_document_lock(lock):
    """needs_gate comes from requires_document_lock(arguments) with the call's own arguments."""
    seen: list[Any] = []

    class _LockProbeTool(ToolBase):
        name = "lock_probe"
        requires_document = False

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

        def requires_document_lock(self, arguments: Any = None) -> bool:
            seen.append(arguments)
            return lock

    registry = ToolRegistry(MagicMock())
    registry._tools["lock_probe"] = _LockProbeTool()
    handler = MCPProtocolHandler(MagicMock(tool_registry=registry))
    handler.tool_registry = registry
    args = {"domain": "shapes", "note": 1}
    prepared = handler._prepare_mcp_execution("lock_probe", args, None, cancel=SendCancellation())
    assert isinstance(prepared, _PreparedMcpCall)
    assert seen == [args]
    assert prepared.needs_gate is lock


def test_empty_batch_returns_400():
    services = MagicMock()
    handler = MCPProtocolHandler(services)
    mock_handler = MockHandler({})

    handler._handle_mcp([], mock_handler)

    assert mock_handler.sent_responses == [400]
    assert json.loads(mock_handler.wfile.getvalue()) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": INVALID_REQUEST, "message": "Empty batch"},
    }


def test_batch_initialize_rejected():
    services = MagicMock()
    handler = MCPProtocolHandler(services)
    mock_handler = MockHandler({})

    msg = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        }
    ]

    with (
        patch.object(mcp_session, "mint_session_id_once") as mock_mint,
        patch.object(MCPProtocolHandler, "_process_jsonrpc") as mock_process,
    ):
        handler._handle_mcp(msg, mock_handler)

    mock_mint.assert_not_called()
    mock_process.assert_not_called()
    assert mock_handler.sent_responses == [400]
    assert json.loads(mock_handler.wfile.getvalue()) == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": INVALID_REQUEST,
            "message": "initialize must not be part of a JSON-RPC batch",
        },
    }


def test_tools_list_leaves_out_the_mcp_domain():
    from plugin.doc.specialized_base import DelegateToSubagent
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL
    from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
    from plugin.writeragent_hooks import register_writeragent_prompt_hooks, register_writeragent_tool_filters

    register_writeragent_prompt_hooks()
    services = MagicMock()
    registry = ToolRegistry(services)
    registry.register(DelegateToSubagent())
    register_writeragent_tool_filters(registry)

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s in (TEXT_DOCUMENT_SERVICE, "com.sun.star.document.OfficeDocument")
    services.tools = registry
    services.get.side_effect = lambda name: getattr(services, name, None)
    services.main_thread.call.side_effect = lambda fn, *a, **k: fn(*a, **{kk: vv for kk, vv in k.items() if kk != "timeout"})
    services.document.get_active_document.return_value = doc
    services.document.detect_doc_type.return_value = "writer"
    handler = MCPProtocolHandler(services)
    handler._tool_exposure_mode = lambda: "delegate"

    with patch("plugin.mcp_client.client.configured_servers", return_value=[{"name": "claw", "url": "http://localhost"}]):
        tools = handler._mcp_tools_list({})["tools"]
    delegate = next(t for t in tools if t["name"] == DELEGATE_SUBAGENT_TOOL)
    assert "mcp" not in delegate["inputSchema"]["properties"]["domain"]["enum"]


def test_sse_stream_writes_tools_list_changed_when_catalog_advances():
    from plugin.mcp_server.mcp_protocol import _TOOLS_LIST_CHANGED_EVENT

    mcp_session.reset_tool_catalog_for_tests()
    try:
        services = MagicMock()
        services.tools = MagicMock()
        protocol = MCPProtocolHandler(services)
        stop_event = threading.Event()
        handler = MagicMock()
        handler.connection = MagicMock()
        sse = MagicMock()
        sse.reserve.return_value = stop_event
        handler.server.sse_registry = sse

        calls = {"n": 0}

        def _fake_select(_r, _w, _x, _t):
            calls["n"] += 1
            if calls["n"] == 1:
                mcp_session.record_open_doc_types(frozenset({"calc"}))
                mcp_session.record_open_doc_types(frozenset({"calc", "writer"}))
            else:
                stop_event.set()
            return ([], [], [])

        with patch("plugin.mcp_server.mcp_protocol.select.select", side_effect=_fake_select):
            protocol._run_sse_keepalive_loop(handler, interval=15, stop_event=stop_event)

        writes = [c.args[0] for c in handler.wfile.write.call_args_list]
        assert writes.count(_TOOLS_LIST_CHANGED_EVENT) == 1
        sse.release.assert_called_once_with(handler.connection)
    finally:
        mcp_session.reset_tool_catalog_for_tests()


def test_get_mcp_stream_announces_new_document_type():
    import socket
    from plugin.mcp_server.routes import HttpRouteRegistry
    from plugin.mcp_server.server import HttpServer

    mcp_session.reset_tool_catalog_for_tests()
    services = MagicMock()
    services.tools = MagicMock()
    protocol = MCPProtocolHandler(services)
    registry = HttpRouteRegistry()
    registry.add("GET", "/mcp", protocol.handle_mcp_sse)

    srv = None
    client = None
    last_error = None
    for _attempt in range(3):
        candidate = HttpServer(route_registry=registry, port=_free_port(), host="127.0.0.1")
        try:
            candidate.start()
            srv = candidate
            break
        except OSError as exc:
            last_error = exc
            candidate.stop()
    if srv is None or srv._server is None:
        pytest.fail("HTTP server did not bind: %s" % last_error)
    try:
        for _spin in range(40):
            try:
                client = socket.create_connection(("127.0.0.1", srv.port), timeout=2)
                break
            except ConnectionRefusedError:
                time.sleep(0.05)
        assert client is not None
        client.sendall(b"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\nConnection: keep-alive\r\n\r\n")
        _read_until(client, b": keepalive")

        mcp_session.record_open_doc_types(frozenset({"calc"}))
        mcp_session.record_open_doc_types(frozenset({"calc", "writer"}))
        first = _read_until(client, b'"method": "notifications/tools/list_changed"')
        assert b"event: message\n" in first

        mcp_session.record_open_doc_types(frozenset({"calc"}))
        second = _read_until(client, b'"method": "notifications/tools/list_changed"')
        assert b"event: message\n" in second
    finally:
        if client is not None:
            client.close()
        srv.stop()
        assert _wait_alive(srv._server, False), "SSE keepalive thread still alive after HttpServer.stop"
        mcp_session.reset_tool_catalog_for_tests()


def test_process_jsonrpc_rejects_lone_surrogates_without_running_tool():
    from plugin.framework.tool import ToolBase, ToolRegistry
    from plugin.mcp_server.wire_types import INVALID_PARAMS

    called = False

    class _ProbeTool(ToolBase):
        name = "probe_text"
        description = "Probe."
        requires_document = False
        parameters = {
            "type": "object",
            "properties": {"content": {"type": "string"}},
            "required": ["content"],
        }

        def execute(self, ctx, **kwargs):
            nonlocal called
            called = True
            return {"status": "ok"}

    services = MagicMock()
    services.document.get_active_document.return_value = None
    services.document.open_documents.return_value = []
    reg = ToolRegistry(services)
    reg.register(_ProbeTool())
    services.tools = reg
    services.events = None

    protocol = MCPProtocolHandler(services)
    protocol.queue_executor = MagicMock()
    protocol.queue_executor.call.side_effect = lambda fn, *a, **kw: fn(*a, **{k: v for k, v in kw.items() if k not in ("timeout", "bound_scope")})

    # Whole-message surrogate gate rejects tools/call arguments, document_url, and non-tool params with INVALID_PARAMS (-32602).
    for bad_msg in (
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "probe_text", "arguments": {"content": "Hello \ud83d world"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "probe_text", "arguments": {"document_url": "file:///a\ud83db.odt", "content": "ok"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "prompts/get",
            "params": {"name": "bad\ud83d"},
        },
    ):
        status, resp = protocol._process_jsonrpc(bad_msg)
        assert status == 400
        assert resp["id"] == bad_msg["id"]
        assert resp["error"]["code"] == INVALID_PARAMS
        assert "U+D83D" in resp["error"]["message"]
        json.dumps(resp, ensure_ascii=False).encode("utf-8")
    assert called is False

    # Notifications with lone surrogates are dropped; a surrogate request id is cleared in the error reply.
    assert protocol._process_jsonrpc({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"reason": "\ud83d"}}) is None
    status, resp = protocol._process_jsonrpc({"jsonrpc": "2.0", "id": "\ud83d", "method": "ping"})
    assert status == 400
    assert resp["id"] is None
    assert resp["error"]["code"] == INVALID_PARAMS
    json.dumps(resp, ensure_ascii=False).encode("utf-8")


def test_open_sse_stream_marks_response_started_so_dispatch_skips_500():
    """A header write failure after 200 on SSE must not append a 500 JSON body onto the stream."""
    protocol = MCPProtocolHandler(MagicMock())
    route_registry = HttpRouteRegistry()
    route_registry.add("GET", "/mcp", protocol.handle_mcp_sse)

    handler = GenericRequestHandler.__new__(GenericRequestHandler)
    handler.path = "/mcp"
    headers = Message()
    headers["Host"] = "127.0.0.1"
    headers["Accept"] = "text/event-stream"
    handler.headers = headers
    handler.client_address = ("127.0.0.1", 12345)
    handler.connection = MagicMock()
    handler.wfile = io.BytesIO()
    handler.close_connection = False

    server = MagicMock()
    server.route_registry = route_registry
    server.sse_registry = SseRegistry()
    server.bind_host = "127.0.0.1"
    handler.server = server

    sent_statuses: list[int] = []
    handler.send_response = sent_statuses.append  # type: ignore[method-assign]

    def _fail_on_cache_control(name: str, _value: str) -> None:
        if name == "Cache-Control":
            raise RuntimeError("header failure after 200")

    handler.send_header = _fail_on_cache_control  # type: ignore[method-assign]
    handler.end_headers = MagicMock()  # type: ignore[method-assign]

    handler._dispatch("GET")

    assert handler._response_started is True
    assert sent_statuses == [200]
    assert handler.wfile.getvalue() == b""
    assert server.sse_registry.count == 0


@pytest.mark.parametrize("mode", ["delegate", "direct_discovery"])
def test_tools_list_keeps_open_document_tools_when_no_active_document(mode: str):
    """Focus on Start Center or Basic IDE must not hide open documents' tools in delegate or direct_discovery."""
    class _AppAgnosticCore(ToolBase):
        name = "doc_list_probe"
        description = "always available"
        tier = "core"
        parameters = {"type": "object", "properties": {}, "required": []}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    class _WriterOnlyCore(ToolBase):
        name = "writer_only_probe"
        description = "writer only"
        tier = "core"
        uno_services = ["com.sun.star.text.TextDocument"]
        parameters = {"type": "object", "properties": {}, "required": []}

        def execute(self, ctx, **kwargs):
            return {"status": "ok"}

    services = MagicMock()
    services.get.side_effect = lambda name: getattr(services, name, None)
    services.main_thread.call.side_effect = lambda fn, *a, **k: fn(*a, **{kk: vv for kk, vv in k.items() if kk not in ("timeout", "bound_scope")})

    # Active window is Start Center / Basic IDE (not an OfficeDocument), while a Writer doc is open.
    start_center = MagicMock()
    start_center.supportsService.return_value = False
    services.document.get_active_document.return_value = start_center

    writer_doc = MagicMock()
    writer_doc.supportsService.side_effect = lambda svc: svc in ("com.sun.star.document.OfficeDocument", "com.sun.star.text.TextDocument")
    services.document.open_documents_by_type.return_value = {"writer": writer_doc}

    registry = ToolRegistry(services)
    registry.register(_AppAgnosticCore())
    registry.register(_WriterOnlyCore())
    services.tools = registry

    protocol = MCPProtocolHandler(services)
    protocol._tool_exposure_mode = lambda: mode

    names = {tool["name"] for tool in protocol._mcp_tools_list({})["tools"]}
    assert "doc_list_probe" in names
    assert "writer_only_probe" in names


def test_tools_call_rejects_non_string_document_url():
    """Non-string arguments.document_url returns JSON-RPC INVALID_PARAMS; explicit null stays omitted."""
    services = MagicMock()
    services.tools.get.return_value = None
    services.events = None
    protocol = MCPProtocolHandler(services)
    protocol._tool_exposure_mode = lambda: "direct_flat"

    for bad_url in (123, True, ["file:///a.odt"], {"url": "file:///a.odt"}, 0, False):
        with patch.object(protocol, "_run_tool") as mock_run:
            status, body = protocol._process_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "get_content", "arguments": {"document_url": bad_url}},
                },
            )

        assert status == 400
        assert body["id"] == 7
        assert body["error"]["code"] == INVALID_PARAMS
        assert "document_url" in body["error"]["message"]
        mock_run.assert_not_called()
        assert not protocol._request_scopes

    # Contrasting guard: explicit null is treated as omitted and falls back to the header.
    with patch.object(protocol, "_run_tool", return_value={"status": "ok"}) as mock_run:
        status, _body = protocol._process_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "get_content", "arguments": {"document_url": None}},
            },
            document_url="file:///header.odt",
        )

    assert status == 200
    assert mock_run.call_args.kwargs["document_url"] == "file:///header.odt"
