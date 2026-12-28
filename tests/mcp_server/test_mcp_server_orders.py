# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seeded real-socket orders against the MCP HTTP server with broken clients.

The test thread is the LibreOffice main thread: it pumps ``MainThread.process_queue``
and now and then sleeps, while two to eight clients send mixed raw requests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import random
import socket
import struct
import sys
import threading
import time
from typing import Any

import pytest

from plugin.framework.http_server import DualStackThreadPoolHTTPServer
from plugin.framework.queue_executor import MainThread, Policy
from plugin.framework.tool import ToolBase
import plugin.mcp_server.document_mutation_gate as document_mutation_gate
import plugin.mcp_server.mcp_protocol as mcp_protocol
from plugin.mcp_server.mcp_protocol import MCPProtocolHandler
import plugin.mcp_server.mcp_session as mcp_session
from plugin.mcp_server import wire_types
from plugin.mcp_server.routes import HttpRouteRegistry
from plugin.mcp_server.server import HttpServer
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders

MCP_SEED_ENV = "WRITERAGENT_MCP_SEED"
MCP_ORDERS_ENV = "WRITERAGENT_MCP_ORDERS"
_DEFAULT_ORDERS = 8
_HOST = "127.0.0.1"
_TOOLS = ("edit", "read", "slowedit", "slowread", "boom")
_DOC_URLS = ("file:///tmp/mcp-order-a.odt", "file:///tmp/mcp-order-b.odt")
# 6 of 14 requests are a normal tools/call; the rest are the broken-client kinds.
_REQUEST_KINDS = (
    ("call", 6),
    ("leave", 1),
    ("reset", 1),
    ("half_leave", 1),
    ("half_wait", 1),
    ("sse", 1),
    ("list", 1),
    ("cancel", 1),
    ("junk", 1),
    ("batch", 1),
)


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((_HOST, 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _restore_permit() -> None:
    """Put the process-wide tool permit back if a previous order leaked it."""
    while mcp_protocol._tool_semaphore._value < 1:
        mcp_protocol._tool_semaphore.release()


class _Doc:
    """Stand-in Writer document with a stable RuntimeUID and file URL."""

    def __init__(self, uid: str, url: str) -> None:
        self.RuntimeUID = uid
        self.URL = url

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.document.OfficeDocument"

    def getURL(self) -> str:
        return self.URL

    def getTitle(self) -> str:
        return self.RuntimeUID


class _Docs:
    """Two open Writer documents; the first is active."""

    def __init__(self, docs: list[_Doc]) -> None:
        self._docs = docs
        self._by_url = {doc.URL: doc for doc in docs}

    def get_active_document(self) -> _Doc:
        return self._docs[0]

    def detect_doc_type(self, doc: Any) -> str:
        return "writer"

    def resolve_document_by_url(self, url: str) -> tuple[_Doc | None, str | None]:
        doc = self._by_url.get(url)
        return (doc, "writer") if doc is not None else (None, None)

    def open_documents(self) -> list[_Doc]:
        return list(self._docs)

    def open_documents_by_type(self) -> dict[str, _Doc]:
        return {"writer": self._docs[0]}


class _CountingTool(ToolBase):
    """Pretend MCP tool that records each run by the token in its arguments."""

    def __init__(self, name: str, runs: dict[str, int], lock: threading.Lock, *, mutation: bool, slow: bool, boom: bool) -> None:
        super().__init__()
        self.name = name
        self.tier = "core"
        self.is_mutation = mutation
        self._runs = runs
        self._lock = lock
        self._slow = slow
        self._boom = boom
        self.parameters = {"type": "object", "properties": {"token": {"type": "string"}}}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        token = str(kwargs.get("token") or "")
        with self._lock:
            self._runs[token] = self._runs.get(token, 0) + 1
        if self._slow:
            time.sleep(0.05)
        if self._boom:
            raise RuntimeError("boom")
        return {"status": "ok", "token": token, "tool": self.name}


class _Registry:
    """Minimal tool registry for the five pretend tools."""

    def __init__(self, tools: list[_CountingTool]) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self.tool_names = list(self._tools)

    def get(self, name: str) -> _CountingTool | None:
        return self._tools.get(name)

    def execute(self, name: str, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        tool = self._tools[name]
        return tool.execute(ctx, **kwargs)

    def get_schemas(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"name": tool.name, "description": tool.name, "inputSchema": tool.parameters}
            for tool in self._tools.values()
        ]


class _Services:
    def __init__(self, main_thread: MainThread, tools: _Registry, docs: _Docs) -> None:
        self.main_thread = main_thread
        self.tools = tools
        self.document = docs
        self.events = None


@dataclass
class _Answer:
    """One client request and whatever came back, if the client stayed to read it."""

    req_id: Any
    kind: str
    token: str | None
    status: int | None = None
    body: Any = None
    dropped: bool = False


@dataclass
class _ClientState:
    answers: list[_Answer] = field(default_factory=list)
    sse_sock: socket.socket | None = None
    error: BaseException | None = None


def _http_read(sock: socket.socket) -> tuple[int, dict[str, str], bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("server closed before headers")
        buf += chunk
    header_blob, rest = buf.split(b"\r\n\r\n", 1)
    lines = header_blob.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            key, value = line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length") or "0")
    body = rest
    while len(body) < length:
        chunk = sock.recv(length - len(body))
        if not chunk:
            break
        body += chunk
    return status, headers, body


def _send_http(sock: socket.socket, method: str, path: str, headers: dict[str, str], body: bytes) -> None:
    lines = [f"{method} {path} HTTP/1.1", f"Host: {_HOST}"]
    for key, value in headers.items():
        lines.append(f"{key}: {value}")
    if body and "Content-Length" not in headers:
        lines.append(f"Content-Length: {len(body)}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body)


def _rpc_headers(session_id: str | None, doc_url: str | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if doc_url:
        headers["X-Document-URL"] = doc_url
    return headers


def _connect(port: int) -> socket.socket:
    # A refused connect sent nothing, so retrying cannot run a tool twice.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            sock = socket.create_connection((_HOST, port), timeout=8.0)
            break
        except ConnectionRefusedError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.02)
    sock.settimeout(8.0)
    return sock


def _initialize(port: int) -> str | None:
    sock = _connect(port)
    try:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "order", "version": "0"}}}).encode()
        _send_http(sock, "POST", "/mcp", _rpc_headers(None), payload)
        status, headers, body = _http_read(sock)
        if status != 200:
            return None
        json.loads(body.decode("utf-8"))
        return headers.get("mcp-session-id")
    finally:
        sock.close()


def _post_json(port: int, session_id: str | None, message: Any, doc_url: str | None = None) -> tuple[int, Any]:
    sock = _connect(port)
    try:
        payload = json.dumps(message).encode()
        _send_http(sock, "POST", "/mcp", _rpc_headers(session_id, doc_url), payload)
        status, _headers, body = _http_read(sock)
        parsed: Any = None
        if body:
            parsed = json.loads(body.decode("utf-8"))
        return status, parsed
    finally:
        sock.close()


def _reset_close(sock: socket.socket) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()


def _pick_kind(rng: random.Random) -> str:
    names = [name for name, _weight in _REQUEST_KINDS]
    weights = [weight for _name, weight in _REQUEST_KINDS]
    return rng.choices(names, weights=weights, k=1)[0]


def _call_message(req_id: int, tool: str, token: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool, "arguments": {"token": token}}}


def _run_client(
    port: int,
    rng: random.Random,
    client_idx: int,
    n_requests: int,
    state: _ClientState,
    stop: threading.Event,
) -> None:
    session_id: str | None = None
    try:
        try:
            session_id = _initialize(port)
        except OSError:
            session_id = None
        for seq in range(n_requests):
            if stop.is_set():
                break
            kind = _pick_kind(rng)
            req_id = client_idx * 1000 + seq + 10
            token = f"c{client_idx}-r{seq}-{rng.randrange(1_000_000)}"
            tool = rng.choice(_TOOLS)
            token = f"{token}-{tool}"
            doc_url = rng.choice(_DOC_URLS)
            try:
                if kind == "leave":
                    sock = _connect(port)
                    sock.close()
                    state.answers.append(_Answer(req_id, kind, None, dropped=True))
                elif kind == "reset":
                    sock = _connect(port)
                    payload = json.dumps(_call_message(req_id, tool, token)).encode()
                    _send_http(sock, "POST", "/mcp", _rpc_headers(session_id, doc_url), payload)
                    _reset_close(sock)
                    state.answers.append(_Answer(req_id, kind, token, dropped=True))
                elif kind in ("half_leave", "half_wait"):
                    sock = _connect(port)
                    payload = json.dumps(_call_message(req_id, tool, token)).encode()
                    header = (
                        f"POST /mcp HTTP/1.1\r\nHost: {_HOST}\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {len(payload)}\r\n\r\n"
                    ).encode()
                    sock.sendall(header + payload[: max(1, len(payload) // 2)])
                    if kind == "half_wait":
                        time.sleep(rng.choice((0.05, 0.15, 0.3)))
                    sock.close()
                    state.answers.append(_Answer(req_id, kind, token, dropped=True))
                elif kind == "sse":
                    sock = _connect(port)
                    headers = {"Accept": "text/event-stream"}
                    if session_id:
                        headers["Mcp-Session-Id"] = session_id
                    _send_http(sock, "GET", "/mcp", headers, b"")
                    sock.settimeout(0.4)
                    try:
                        sock.recv(256)
                    except OSError:
                        pass
                    if state.sse_sock is not None:
                        state.sse_sock.close()
                    state.sse_sock = sock
                    state.answers.append(_Answer(req_id, kind, None, dropped=True))
                elif kind == "junk":
                    sock = _connect(port)
                    sock.sendall(b"NOT HTTP AT ALL\r\n\r\n")
                    sock.close()
                    state.answers.append(_Answer(req_id, kind, None, dropped=True))
                elif kind == "list":
                    status, body = _post_json(port, session_id, {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}}, doc_url)
                    state.answers.append(_Answer(req_id, kind, None, status=status, body=body))
                elif kind == "cancel":
                    sock = _connect(port)
                    payload = json.dumps(_call_message(req_id, tool, token)).encode()
                    _send_http(sock, "POST", "/mcp", _rpc_headers(session_id, doc_url), payload)
                    cancel_sock = _connect(port)
                    cancel_msg = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": req_id}}
                    _send_http(cancel_sock, "POST", "/mcp", _rpc_headers(session_id), json.dumps(cancel_msg).encode())
                    try:
                        _http_read(cancel_sock)
                    except OSError:
                        pass
                    cancel_sock.close()
                    try:
                        status, _headers, body = _http_read(sock)
                        parsed = json.loads(body.decode("utf-8")) if body else None
                        state.answers.append(_Answer(req_id, kind, token, status=status, body=parsed))
                    except OSError:
                        state.answers.append(_Answer(req_id, kind, token, dropped=True))
                    sock.close()
                elif kind == "batch":
                    other_id = req_id + 500
                    batch = [
                        _call_message(req_id, tool, token),
                        {"jsonrpc": "2.0", "id": other_id, "method": "tools/list", "params": {}},
                    ]
                    status, body = _post_json(port, session_id, batch, doc_url)
                    state.answers.append(_Answer(req_id, kind, token, status=status, body=body))
                    state.answers.append(_Answer(other_id, "list", None, status=status, body=body))
                else:
                    status, body = _post_json(port, session_id, _call_message(req_id, tool, token), doc_url)
                    state.answers.append(_Answer(req_id, "call", token, status=status, body=body))
            except OSError:
                state.answers.append(_Answer(req_id, kind, token if kind in ("call", "cancel", "batch", "reset", "half_leave", "half_wait") else None, dropped=True))
    except BaseException as exc:
        state.error = exc


def _jsonrpc_items(body: Any) -> list[dict[str, Any]]:
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    if isinstance(body, dict):
        return [body]
    return []


def _answer_for_id(answer: _Answer) -> dict[str, Any] | None:
    for item in _jsonrpc_items(answer.body):
        if item.get("id") == answer.req_id:
            return item
    return None


def _tool_ran_ok(item: dict[str, Any] | None) -> bool:
    """True when the JSON-RPC result is a successful tools/call payload."""
    if item is None or "result" not in item:
        return False
    result = item["result"]
    return isinstance(result, dict) and "content" in result and not result.get("isError")


def _item_busy(item: dict[str, Any]) -> bool:
    error = item.get("error")
    return isinstance(error, dict) and error.get("code") in (wire_types.SERVER_BUSY, wire_types.EXECUTION_TIMEOUT)


def _start_server(handler: MCPProtocolHandler, port: int) -> HttpServer:
    registry = HttpRouteRegistry()
    registry.add("POST", "/mcp", handler.handle_mcp_post)
    registry.add("GET", "/mcp", handler.handle_mcp_sse)
    last_error: Exception | None = None
    for _attempt in range(8):
        server = HttpServer(route_registry=registry, port=port, host=_HOST)
        try:
            server.start()
            return server
        except OSError as exc:
            last_error = exc
            server.stop()
            time.sleep(0.05)
    raise AssertionError(f"HTTP server did not bind on {port}: {last_error}")


def _gates_held() -> list[str]:
    held: list[str] = []
    with document_mutation_gate._doc_gates_guard:
        for key, gate in list(document_mutation_gate._doc_gates.items()):
            if gate.locked():
                held.append(key)
    return held


def _sse_count(server: HttpServer) -> int:
    inner = server._server
    if inner is None:
        return 0
    return int(inner.sse_registry.count)


def _sse_open(servers: list[HttpServer]) -> int:
    return sum(_sse_count(server) for server in servers)


def _requests_running(servers: list[HttpServer]) -> int:
    """Accepted connections whose HTTP worker has not finished yet."""
    return sum(server._server.executor._pending for server in servers if server._server is not None)


def run_server_order(run: OrderRun) -> None:
    rng = random.Random(run.seed)
    _restore_permit()
    prev_session = mcp_session.current_session_id()
    mcp_session.reset_session_id_for_tests()
    mcp_session.reset_tool_catalog_for_tests()
    prev_wait = mcp_protocol._WAIT_TIMEOUT
    prev_process = mcp_protocol._PROCESS_TIMEOUT
    # 0.3 s is shorter than the main thread's 0.7 s sleep, so 429 and 504 really happen.
    mcp_protocol._WAIT_TIMEOUT = 0.3
    mcp_protocol._PROCESS_TIMEOUT = 0.3

    runs: dict[str, int] = {}
    run_lock = threading.Lock()
    docs = [_Doc("uid-a", _DOC_URLS[0]), _Doc("uid-b", _DOC_URLS[1])]
    tools = [
        _CountingTool("edit", runs, run_lock, mutation=True, slow=False, boom=False),
        _CountingTool("read", runs, run_lock, mutation=False, slow=False, boom=False),
        _CountingTool("slowedit", runs, run_lock, mutation=True, slow=True, boom=False),
        _CountingTool("slowread", runs, run_lock, mutation=False, slow=True, boom=False),
        _CountingTool("boom", runs, run_lock, mutation=True, slow=False, boom=True),
    ]
    executor = MainThread()
    handler = MCPProtocolHandler(_Services(executor, _Registry(tools), _Docs(docs)))
    handler._tool_exposure_mode = lambda: "direct_flat"  # type: ignore[method-assign]

    prev_policy = MainThread._policy
    prev_designated = MainThread.designated
    prev_poke = MainThread.poke

    port = _free_port()
    n_clients = rng.randint(2, 8)
    restarts = rng.randint(1, 2) if rng.random() < (1.0 / 3.0) else 0
    stop = threading.Event()
    states = [_ClientState() for _ in range(n_clients)]
    threads = [
        threading.Thread(
            target=_run_client,
            args=(port, random.Random(rng.randrange(1 << 30)), idx, rng.randint(3, 10), states[idx], stop),
            name=f"mcp-order-client-{idx}",
        )
        for idx in range(n_clients)
    ]
    servers: list[HttpServer] = []
    server: HttpServer | None = None
    run.record(f"seed={run.seed} clients={n_clients} restarts={restarts} port={port}")
    try:
        MainThread.install(Policy.test_marshal, designated=threading.current_thread(), poke=lambda _mt: None)
        server = _start_server(handler, port)
        servers.append(server)
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 20.0
        restarted = 0
        while any(thread.is_alive() for thread in threads):
            if time.monotonic() > deadline:
                raise AssertionError("clients still running at order deadline")
            while executor.pending_work_count():
                executor.process_queue()
            recorded = sum(len(state.answers) for state in states)
            if restarted < restarts and recorded >= 3 * (restarted + 1) and rng.random() < 0.08:
                server.stop()
                time.sleep(0.05)
                server = _start_server(handler, port)
                servers.append(server)
                restarted += 1
                run.record(f"restart {restarted} on port {port}")
            elif rng.random() < 0.08:
                time.sleep(rng.choice((0.1, 0.7)))
            else:
                time.sleep(0.005)
            executor.process_queue()
        for thread in threads:
            thread.join(timeout=2.0)
            assert not thread.is_alive(), f"{thread.name} still alive"
        for state in states:
            if state.error is not None:
                raise state.error
            if state.sse_sock is not None:
                state.sse_sock.close()
                state.sse_sock = None
        session_id = mcp_session.current_session_id()
        status, body = _post_json(port, session_id, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
        # Clients can leave while their request is still waiting to be accepted or running.
        # The server accepts in order, so once this ping is answered every earlier connection has reached a worker.
        # Keep pumping until those workers finish.
        settle_deadline = time.monotonic() + 4.0
        while time.monotonic() < settle_deadline:
            while executor.pending_work_count():
                executor.process_queue()
            if not handler._request_scopes and executor.pending_work_count() == 0 and _sse_open(servers) == 0 and _requests_running(servers) == 0:
                break
            executor.process_queue()
            time.sleep(0.02)

        answers = [answer for state in states for answer in state.answers]
        # Stopping the server may drop a request, so lost answers are allowed only in orders with a restart.
        if restarted == 0:
            for answer in answers:
                if answer.dropped and answer.kind in ("call", "list", "cancel", "batch"):
                    raise AssertionError(f"{answer.kind} {answer.req_id} got no answer")
        for answer in answers:
            if answer.dropped:
                continue
            item = _answer_for_id(answer)
            assert item is not None, f"no answer with id {answer.req_id}: {answer.status} {answer.body!r}"
            assert answer.status in (200, 429, 504), f"HTTP {answer.status} for {answer.req_id}: {answer.body!r}"
            if answer.token is not None and _tool_ran_ok(item):
                payload = json.loads(item["result"]["content"][0]["text"])
                assert payload["token"] == answer.token, f"answer for {answer.token} carries another token"
            if answer.token is not None and _item_busy(item):
                assert runs.get(answer.token, 0) == 0, f"token {answer.token} ran after busy/timeout"
                continue
            if answer.kind in ("call", "batch") and answer.token is not None:
                assert _tool_ran_ok(item) != answer.token.endswith("-boom"), f"wrong outcome for {answer.token}: {item!r}"
            if answer.token is not None and answer.status == 200 and _tool_ran_ok(item):
                assert runs.get(answer.token, 0) == 1, f"good answer for {answer.token} but runs={runs.get(answer.token, 0)}"
        for token, count in runs.items():
            assert count <= 1, f"token {token} ran {count} times"

        assert handler._request_scopes == {}, f"leftover request scopes: {handler._request_scopes!r}"
        assert not _gates_held(), f"mutation gates still held: {_gates_held()}"
        assert mcp_protocol._tool_semaphore.acquire(blocking=False), "tool permit was not given back"
        mcp_protocol._tool_semaphore.release()
        assert _requests_running(servers) == 0, f"requests still running: {_requests_running(servers)}"
        assert _sse_open(servers) == 0, f"event streams still open: {_sse_open(servers)}"
        assert executor.pending_work_count() == 0, "main-thread queue still has work"

        # Checked last, so a wrong answer id is reported against the client request that got it.
        assert status == 200, f"ping failed: {status} {body!r}"
        assert isinstance(body, dict) and body.get("id") == 1

        assert server is not None
        stop_started = time.monotonic()
        stopper = threading.Thread(target=server.stop, name="mcp-order-stop")
        stopper.start()
        stopper.join(timeout=1.0)
        assert not stopper.is_alive(), "stop() did not finish within 1 s"
        run.record(f"stop_s={time.monotonic() - stop_started:.3f} runs={len(runs)}")
    finally:
        stop.set()
        for state in states:
            if state.sse_sock is not None:
                try:
                    state.sse_sock.close()
                except OSError:
                    pass
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=2.0)
        for started in servers:
            try:
                started.stop()
            except Exception:
                pass
        MainThread.install(prev_policy, designated=prev_designated, poke=prev_poke)
        mcp_protocol._WAIT_TIMEOUT = prev_wait
        mcp_protocol._PROCESS_TIMEOUT = prev_process
        mcp_session.set_session_id_for_tests(prev_session)
        _restore_permit()


def _run_server_orders(orders: int | list[int], *, respect_env: bool = True) -> None:
    run_orders(
        run_server_order,
        orders,
        respect_env=respect_env,
        seed_env=MCP_SEED_ENV,
        orders_env=MCP_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/mcp_server/test_mcp_server_orders.py::test_mcp_server_orders",
    )


def test_mcp_server_orders() -> None:
    _run_server_orders(_DEFAULT_ORDERS, respect_env=True)


def test_planted_permit_not_given_back() -> None:
    with planted(mcp_protocol, "_permit", "_tool_semaphore.release()", "pass"):
        with pytest.raises(OrderFailure, match="tool permit was not given back"):
            _run_server_orders([0], respect_env=False)


def test_planted_request_scope_left_behind() -> None:
    with planted(MCPProtocolHandler, "_process_jsonrpc", "bucket.remove(scope)", "pass"):
        with pytest.raises(OrderFailure, match="leftover request scopes"):
            _run_server_orders([0], respect_env=False)


def test_planted_wrong_response_id() -> None:
    with planted(MCPProtocolHandler, "_process_jsonrpc", "jsonrpc_success(req_id, result)", "jsonrpc_success(req_id + 1, result)"):
        with pytest.raises(OrderFailure, match="no answer with id"):
            _run_server_orders([0], respect_env=False)


@pytest.mark.parametrize(("accept_delay", "call_delay"), [(0.05, 0.0), (0.0, 0.3)])
def test_order_waits_for_requests_whose_client_left(monkeypatch: pytest.MonkeyPatch, accept_delay: float, call_delay: float) -> None:
    """No tools/call may start after the cleanup checks, even with a slow accept or a slow worker."""
    this = sys.modules[__name__]
    checking = threading.Event()
    late: list[Any] = []
    servers: list[HttpServer] = []
    real_accept = DualStackThreadPoolHTTPServer._accept_one
    real_rpc = MCPProtocolHandler._process_jsonrpc
    real_gates, real_start = _gates_held, _start_server

    def _slow_accept(self: Any, sock: Any) -> None:
        time.sleep(accept_delay)
        real_accept(self, sock)

    def _slow_call(self: Any, msg: Any, *args: Any, **kwargs: Any) -> Any:
        if msg.get("method") == "tools/call":
            time.sleep(call_delay)
            if checking.is_set():
                late.append(msg["id"])
        return real_rpc(self, msg, *args, **kwargs)

    def _gates() -> list[str]:
        checking.set()
        return real_gates()

    def _start(handler: MCPProtocolHandler, port: int) -> HttpServer:
        servers.append(real_start(handler, port))
        return servers[-1]

    monkeypatch.setattr(DualStackThreadPoolHTTPServer, "_accept_one", _slow_accept)
    monkeypatch.setattr(MCPProtocolHandler, "_process_jsonrpc", _slow_call)
    monkeypatch.setattr(this, "_pick_kind", lambda _rng: "reset")
    monkeypatch.setattr(this, "_gates_held", _gates)
    monkeypatch.setattr(this, "_start_server", _start)
    # Seed 14 has two clients and no restart.
    _run_server_orders([14], respect_env=False)
    inner = servers[-1]._server
    assert inner is not None
    inner.drain_executor(5.0)
    assert late == []


def test_server_start_failure_is_reported_and_state_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_bind(_handler: MCPProtocolHandler, port: int) -> HttpServer:
        raise AssertionError(f"HTTP server did not bind on {port}")

    monkeypatch.setattr(sys.modules[__name__], "_start_server", _no_bind)
    before = (mcp_protocol._WAIT_TIMEOUT, mcp_protocol._PROCESS_TIMEOUT, MainThread._policy)
    with pytest.raises(OrderFailure, match="did not bind"):
        _run_server_orders([0], respect_env=False)
    assert (mcp_protocol._WAIT_TIMEOUT, mcp_protocol._PROCESS_TIMEOUT, MainThread._policy) == before
