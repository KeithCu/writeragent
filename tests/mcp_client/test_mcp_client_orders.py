# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seeded real-socket orders against McpServerConnection with a flaky pretend server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import random
import socket
import struct
import sys
import threading
import time
from typing import Any

import pytest

from plugin.framework.send_cancellation import SendCancellation
from plugin.mcp_client import client as mcp_client
from plugin.mcp_client.client import McpClientError, get_connection
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders

MCP_SEED_ENV = "WRITERAGENT_MCP_SEED"
MCP_ORDERS_ENV = "WRITERAGENT_MCP_ORDERS"
_DEFAULT_ORDERS = 8
_HOST = "127.0.0.1"
_CALL_BUDGET_SEC = 9.0
_TOOL = "echo"
_TOOLS = [
    {
        "name": _TOOL,
        "description": "Echo the token.",
        "inputSchema": {"type": "object", "properties": {"token": {"type": "string"}}},
    }
]
# After the 2nd call the list drops echo; calls 2 and 3 are both refused.
_TOOLS_WITHOUT_ECHO = [
    {
        "name": "other",
        "description": "Unused extra tool while the list is changing.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]
_FAULTS = (
    "hangup_before",
    "hangup_after",
    "reset",
    "cut",
    "http_500",
    "http_503",
    "http_429",
    "html",
    "wrong_id",
    "string_body",
    "empty",
    "slow",
    "hang",
)


def _drop(handler: BaseHTTPRequestHandler, *, reset: bool = False) -> None:
    """Close the HTTP connection now.

    ``handler.rfile`` keeps the socket descriptor open, so closing only
    ``handler.connection`` leaves the HTTP/1.1 handler waiting for another request.
    """
    handler.close_connection = True
    if reset:
        handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    handler.rfile.close()
    handler.connection.close()


class _PretendMcp:
    """Streamable-HTTP MCP server that can fail, restart, and forget sessions."""

    def __init__(self, rng: random.Random, *, sse: bool, sessions: bool, unknown_status: int) -> None:
        self.rng = rng
        self.rng_lock = threading.Lock()
        self.sse = sse
        self.sessions = sessions
        self.unknown_status = unknown_status
        self.healthy = True
        self.list_changes = False
        self.echo_gone = False
        self.calls = 0
        self.runs: dict[str, int] = {}
        self.run_lock = threading.Lock()
        self.live_sessions: set[str] = set()
        self._sid = 0
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0
        self.url = ""

    def start(self, port: int = 0) -> None:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:
                try:
                    fake._handle(self)
                except ConnectionError:
                    # Stop closes the client's socket, so there may be nobody left to answer.
                    self.close_connection = True

        self.httpd = ThreadingHTTPServer((_HOST, port), Handler)
        self.port = int(self.httpd.server_address[1])
        self.url = f"http://{_HOST}:{self.port}/mcp"
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="mcp-client-order-server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def restart_forgetting_sessions(self) -> None:
        port = self.port
        self.stop()
        self.live_sessions.clear()
        self.start(port)

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        raw_len = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(raw_len) if raw_len else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._send(handler, 400, b"bad json")
            return
        if not isinstance(body, dict):
            self._send(handler, 400, b"bad body")
            return
        method = body.get("method")
        if method == "notifications/cancelled" or "id" not in body:
            self._send(handler, 202, b"")
            return
        sid = handler.headers.get("Mcp-Session-Id")
        if self.sessions and method != "initialize":
            if sid not in self.live_sessions:
                self._send(handler, self.unknown_status, b"")
                return
        echo_gone = False
        if method == "tools/call":
            with self.run_lock:
                self.calls += 1
                echo_gone = self.list_changes and not self.healthy and self.calls in (2, 3)
                # Call 3 is still refused, but the list offers echo again so the client can retry.
                self.echo_gone = echo_gone and self.calls == 2
        if not self.healthy:
            # A healthy call finishes in a few ms; this delay lets Stop and restart land mid-call.
            with self.rng_lock:
                nap = self.rng.choice((0.01, 0.03, 0.08))
            time.sleep(nap)
        if echo_gone:
            self._send_unknown_echo(handler, body)
            return
        fault = None
        if not self.healthy and method in ("tools/call", "tools/list", "initialize"):
            with self.rng_lock:
                if self.rng.random() < 0.2:
                    fault = self.rng.choice(_FAULTS)
        if fault == "hangup_before":
            _drop(handler)
            return
        if fault == "reset":
            _drop(handler, reset=True)
            return
        if fault in ("http_500", "http_503", "http_429"):
            # Production maps 500/502/504/524 to uncertain. 503 and 429 mean the server did not take the call. Refuse before the tool runs.
            code = {"http_500": 500, "http_503": 503, "http_429": 429}[fault]
            self._send(handler, code, b"nope")
            return
        if fault == "html":
            if method == "tools/call":
                self._run_tool(body)
            self._send(handler, 200, b"<html>nope</html>", "text/html")
            return
        if fault == "string_body":
            if method == "tools/call":
                self._run_tool(body)
            self._send(handler, 200, b'"just a string"')
            return
        if fault == "empty":
            if method == "tools/call":
                self._run_tool(body)
            self._send(handler, 200, b"")
            return
        if fault == "slow":
            time.sleep(0.25)
        if fault == "hang":
            if method == "tools/call":
                self._run_tool(body)
            time.sleep(1.3)
            _drop(handler)
            return

        extra: dict[str, str] = {}
        if method == "initialize" and self.sessions:
            self._sid += 1
            new_sid = f"s{self._sid}"
            self.live_sessions.add(new_sid)
            extra["Mcp-Session-Id"] = new_sid

        if fault == "hangup_after":
            if method == "tools/call":
                self._run_tool(body)
            _drop(handler)
            return
        reply_id = body.get("id")
        if fault == "wrong_id":
            reply_id = 999999
        reply = {"jsonrpc": "2.0", "id": reply_id, **self._answer(body)}
        if fault == "cut":
            payload = json.dumps(reply).encode()
            if self.sse:
                payload = b"event: message\ndata: " + payload + b"\n\n"
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream" if self.sse else "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload[: max(1, len(payload) // 2)])
            handler.wfile.flush()
            _drop(handler)
            return
        if self.sse:
            chunk = b"event: message\ndata: " + json.dumps(reply).encode() + b"\n\n"
            self._send(handler, 200, chunk, "text/event-stream", extra)
        else:
            self._send(handler, 200, json.dumps(reply).encode(), "application/json", extra)

    def _send_unknown_echo(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        """Refuse echo without running it; SSE orders also emit list_changed first."""
        reply = {
            "jsonrpc": "2.0",
            "id": body.get("id"),
            "error": {"code": -32602, "message": f"Unknown tool: {_TOOL}"},
        }
        if self.sse:
            chunk = (
                b"event: message\ndata: "
                + json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}).encode()
                + b"\n\n"
                + b"event: message\ndata: "
                + json.dumps(reply).encode()
                + b"\n\n"
            )
            self._send(handler, 200, chunk, "text/event-stream")
            return
        self._send(handler, 200, json.dumps(reply).encode())

    def _run_tool(self, body: dict[str, Any]) -> str:
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        token = str(arguments.get("token") or "")
        with self.run_lock:
            self.runs[token] = self.runs.get(token, 0) + 1
        return token

    def _answer(self, body: dict[str, Any]) -> dict[str, Any]:
        method = body.get("method")
        if method == "initialize":
            return {
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "pretend"},
                }
            }
        if method == "tools/list":
            tools = _TOOLS_WITHOUT_ECHO if self.echo_gone else _TOOLS
            return {"result": {"tools": tools}}
        if method == "tools/call":
            token = self._run_tool(body)
            return {"result": {"content": [{"type": "text", "text": token}], "isError": False}}
        if method == "ping":
            return {"result": {}}
        return {"error": {"code": -32601, "message": "Method not found"}}

    def _send(
        self,
        handler: BaseHTTPRequestHandler,
        code: int,
        data: bytes,
        ctype: str = "application/json",
        extra: dict[str, str] | None = None,
    ) -> None:
        handler.send_response(code)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        for key, value in (extra or {}).items():
            handler.send_header(key, value)
        handler.end_headers()
        if data:
            handler.wfile.write(data)


def _server_entry(url: str, name: str) -> dict[str, Any]:
    return {"name": name, "url": url, "trust": "full", "timeout": 1, "connect_timeout": 1}


def run_client_order(run: OrderRun) -> None:
    rng = random.Random(run.seed)
    sse = rng.random() < 0.5
    sessions = rng.random() < 0.5
    unknown_status = 400 if rng.randrange(10) < 3 else 404
    restarts = rng.randrange(10) < 6
    list_changes = rng.randrange(10) < 3
    n_chats = rng.randint(1, 3)
    server_name = f"order-{run.seed}"

    prev_cooldown = mcp_client.CIRCUIT_BREAKER_COOLDOWN_SEC
    mcp_client.CIRCUIT_BREAKER_COOLDOWN_SEC = 0.4
    mcp_client.drop_connections()

    pretend = _PretendMcp(random.Random(rng.randrange(1 << 30)), sse=sse, sessions=sessions, unknown_status=unknown_status)
    pretend.start()
    pretend.healthy = False
    if list_changes:
        pretend.list_changes = True
    run.record(
        f"seed={run.seed} sse={sse} sessions={sessions} unknown={unknown_status} "
        f"restarts={restarts} list_changed={list_changes} chats={n_chats}"
    )

    errors: list[BaseException] = []
    chat_threads: list[threading.Thread] = []
    stop_threads: list[threading.Thread] = []

    def _chat(chat_idx: int, chat_rng: random.Random) -> None:
        try:
            conn = get_connection(_server_entry(pretend.url, server_name))
            try:
                conn.list_tools()
            except McpClientError:
                pass
            n_calls = chat_rng.randint(2, 8)
            for call_idx in range(n_calls):
                token = f"chat{chat_idx}-call{call_idx}-{chat_rng.randrange(1_000_000)}"
                cancel = SendCancellation()
                stopper: threading.Thread | None = None
                if chat_rng.random() < 0.2:
                    delay = chat_rng.choice((0.0, 0.01, 0.03))

                    def _stop(scope: SendCancellation = cancel, wait: float = delay) -> None:
                        time.sleep(wait)
                        scope.cancel()

                    stopper = threading.Thread(target=_stop, name=f"mcp-stop-{chat_idx}-{call_idx}")
                    stop_threads.append(stopper)
                    stopper.start()
                started = time.monotonic()
                result: dict[str, Any] | None = None
                err: McpClientError | None = None
                try:
                    result = conn.call_tool(_TOOL, {"token": token}, cancel=cancel)
                except McpClientError as exc:
                    err = exc
                except Exception as exc:
                    raise AssertionError(f"non-McpClientError escaped: {type(exc).__name__}: {exc}") from exc
                elapsed = time.monotonic() - started
                assert elapsed <= _CALL_BUDGET_SEC, f"call {token} took {elapsed:.2f}s"
                ran = pretend.runs.get(token, 0)
                assert ran <= 1, f"token {token} ran {ran} times"
                if result is not None:
                    assert ran == 1, f"good answer for {token} but runs={ran}"
                    text = ""
                    content = result.get("content") or []
                    if content and isinstance(content[0], dict):
                        text = str(content[0].get("text") or "")
                    assert text == token, f"answer {text!r} does not belong to {token}"
                elif err is not None and ran == 1:
                    assert err.code in ("MCP_OUTCOME_UNCERTAIN", "USER_STOPPED"), (
                        f"tool {token} ran but error code is {err.code!r}"
                    )
                if stopper is not None:
                    stopper.join(timeout=1.0)
        except BaseException as exc:
            errors.append(exc)

    try:
        for idx in range(n_chats):
            thread = threading.Thread(
                target=_chat,
                args=(idx, random.Random(rng.randrange(1 << 30))),
                name=f"mcp-chat-{idx}",
            )
            chat_threads.append(thread)
            thread.start()
        if restarts:
            after = rng.randint(1, 4)
            while pretend.calls < after and any(thread.is_alive() for thread in chat_threads):
                time.sleep(0.002)
            pretend.restart_forgetting_sessions()
            run.record("server restarted and forgot sessions")
        for thread in chat_threads:
            thread.join(timeout=20.0)
            assert not thread.is_alive(), f"{thread.name} still alive"
        for thread in stop_threads:
            thread.join(timeout=1.0)
        if errors:
            raise errors[0]
        for token, count in pretend.runs.items():
            assert count <= 1, f"token {token} ran {count} times"

        pretend.healthy = True
        pretend.echo_gone = False
        # Keep the live connection: a forgotten session must be rebuilt on the first healthy call.
        time.sleep(0.45)
        conn = get_connection(_server_entry(pretend.url, server_name))
        conn.list_tools()
        token = f"healthy-{run.seed}"
        result = conn.call_tool(_TOOL, {"token": token})
        assert pretend.runs.get(token, 0) == 1
        content = result.get("content") or []
        assert content and content[0].get("text") == token
        run.record(f"healthy call ok runs={len(pretend.runs)}")
    finally:
        pretend.healthy = True
        for thread in chat_threads:
            thread.join(timeout=2.0)
        for thread in stop_threads:
            thread.join(timeout=1.0)
        pretend.stop()
        mcp_client.drop_connections()
        mcp_client.CIRCUIT_BREAKER_COOLDOWN_SEC = prev_cooldown


def _run_client_orders(orders: int | list[int], *, respect_env: bool = True) -> None:
    run_orders(
        run_client_order,
        orders,
        respect_env=respect_env,
        seed_env=MCP_SEED_ENV,
        orders_env=MCP_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/mcp_client/test_mcp_client_orders.py::test_mcp_client_orders",
    )


def test_mcp_client_orders() -> None:
    _run_client_orders(_DEFAULT_ORDERS, respect_env=True)


def test_planted_no_answer_never_uncertain() -> None:
    with planted(mcp_client.McpServerConnection, "_no_answer", 'if method == "tools/call":', "if False:"):
        with pytest.raises(OrderFailure, match="ran but error code is 'MCP_CLIENT_ERROR'"):
            _run_client_orders(list(range(8)), respect_env=False)


def test_planted_unknown_session_only_404() -> None:
    # Seed 7 uses sessions, answers unknown ids with 400, and restarts.
    with planted(
        mcp_client.McpServerConnection,
        "_is_stale_session",
        "return exc.status in (400, 404) and bool(self._session_id)",
        "return exc.status == 404 and bool(self._session_id)",
    ):
        with pytest.raises(OrderFailure, match="returned HTTP 400 for tools/list"):
            _run_client_orders([7], respect_env=False)


def test_planted_resend_after_dropped_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_FAULTS", ("hangup_after",))
    with planted(
        mcp_client.McpServerConnection,
        "_is_stale_session",
        "return exc.status in (400, 404) and bool(self._session_id)",
        "return isinstance(exc.__cause__, ConnectionError) or (exc.status in (400, 404) and bool(self._session_id))",
    ):
        with pytest.raises(OrderFailure, match="ran 2 times|ran but error code"):
            _run_client_orders(list(range(8)), respect_env=False)
