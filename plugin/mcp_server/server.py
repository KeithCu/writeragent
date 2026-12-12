# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Generic threaded HTTP server with route dispatch.

Any module can register HTTP endpoints through HttpRouteRegistry.
The server handles CORS, JSON encode/decode, and main-thread dispatch.
Route handlers are looked up from an HttpRouteRegistry instance.

Concurrency: the socket accept loop runs on its **own** daemon thread
(``run_in_background(..., dedicated=True, name="http-server")``) so it
does not occupy the short-job pool. Incoming HTTP is **not** the
LibreOffice UI thread. Anything that touches a document, a dialog, or
most UNO services must be posted through ``MainThread``
(``main.call``). Route reads and register/unregister share
``HttpRouteRegistry``'s lock. MCP toggle mutates the table while ``GET /``
iterates it; the lock is what keeps that from raising ``RuntimeError``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import logging
import socket
import ssl
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, ClassVar, cast

from plugin.framework.errors import AgentParsingError, WriterAgentException, format_error_payload
from plugin.framework.http_server import DualStackThreadPoolHTTPServer
from plugin.framework.json_utils import safe_json_loads
from plugin.framework.log_redaction import bracket_ipv6_host
from plugin.framework.thread_guard import background
from plugin.framework.url_utils import get_url_path
from plugin.framework.worker_pool import run_in_background
from plugin.mcp_server.cors import reject_forbidden_host, reject_forbidden_origin, send_cors_headers
from plugin.mcp_server.http_trace import log_cors_preflight, log_http_request, log_no_route

if TYPE_CHECKING:
    from plugin.framework.worker_pool import BackgroundHandle
    from plugin.mcp_server.routes import HttpRouteRegistry

log = logging.getLogger("writeragent.mcp.server")

# Maximum concurrent SSE streams to prevent thread exhaustion.
SSE_MAX_STREAMS = 8

# MCP JSON-RPC bodies are tool arguments, not file uploads. A few MiB is
# enough for a document slice and small enough that one request cannot
# force a multi-gigabyte allocation in the ThreadingMixIn worker.
MCP_HTTP_MAX_BODY_BYTES = 4 * 1024 * 1024

# Refusal drains discard at most MCP_HTTP_MAX_DRAIN_BYTES. Each recv waits at
# most _DRAIN_LINGER_TIMEOUT_SEC, and the whole discard stops after
# _DRAIN_DEADLINE_SEC, so a trickling client cannot pin an mcp-worker thread.
# The 1 s budget matches compute_service's _drain_body_before_error.
MCP_HTTP_MAX_DRAIN_BYTES = 2 * MCP_HTTP_MAX_BODY_BYTES
_DRAIN_CHUNK_BYTES = 64 * 1024
_DRAIN_LINGER_TIMEOUT_SEC = 0.2
_DRAIN_DEADLINE_SEC = 1.0

# rfile.read blocks forever when BaseHTTPRequestHandler.timeout is None.
# A client that sends Content-Length and then stalls held one request
# thread until the process exited. 30s fails that read closed. SSE
# keepalive waits in select(), which does not follow this socket timeout,
# so a long GET /mcp is not cut off by it.
MCP_HTTP_SOCKET_TIMEOUT_SEC = 30.0


_WILDCARD_BIND_HOSTS = frozenset({"", "0.0.0.0", "::"})  # nosec B104


def client_connect_host(host: str | None) -> str:
    """Map wildcard bind addresses to localhost for client-facing URLs."""
    return "localhost" if not host or host in _WILDCARD_BIND_HOSTS else host


def mcp_base_url(host: str, port: int, use_ssl: bool = False) -> str:
    """Base HTTP(S) URL for the local MCP server (without trailing path)."""
    scheme = "https" if use_ssl else "http"
    return f"{scheme}://{bracket_ipv6_host(host)}:{port}"


def mcp_endpoint_url(host: str, port: int, use_ssl: bool = False) -> str:
    """Full streamable-HTTP MCP URL for external clients (LM Studio, Cursor, etc.)."""
    return f"{mcp_base_url(host, port, use_ssl)}/mcp"


def write_http_json(handler: Any, status: int, data: Any, extra_headers: Any = None, indent: int | None = None) -> None:
    """Send a JSON body with Content-Length and flush.

    ThreadingMixIn closes the client socket when the request thread exits.
    Without Content-Length, urllib on Darwin treats that close as
    ``ConnectionResetError`` while reading a 400 body (macOS CI
    ``test_post_unsupported_protocol_version``).
    """
    body = json.dumps(data, ensure_ascii=False, default=str, indent=indent).encode("utf-8")
    handler.mark_response_started()
    handler.send_response(status)
    (extra_headers or send_cors_headers)(handler)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
    try:
        handler.wfile.flush()
    except OSError:
        pass


def _is_chunked(headers: Any) -> bool:
    """True when Transfer-Encoding includes chunked (mirrors compute_service._transfer_encoding_is_chunked)."""
    raw_te = headers.get("Transfer-Encoding", "")
    return isinstance(raw_te, str) and "chunked" in raw_te.lower()


def drain_request_body(handler: Any) -> None:
    """Drain any pending request body so unread bytes do not cause a TCP RST on close.

    On Windows (Winsock), closing a socket with unread incoming data in the
    receive buffer sends an immediate abortive TCP RST instead of a graceful
    FIN, raising ConnectionAbortedError (WinError 10053) on the client before it
    can read the refusal response. Zero-length non-chunked bodies return
    immediately; all other bodies (known-length, chunked, oversized, negative,
    or unparseable lengths) are discarded with ``read1`` in 64 KiB chunks, up
    to ``min(content_length, MCP_HTTP_MAX_DRAIN_BYTES)`` (or
    ``MCP_HTTP_MAX_DRAIN_BYTES`` when no positive length is given) and a
    ``_DRAIN_DEADLINE_SEC`` total deadline, so a slow or endless sender cannot
    hold the worker thread. A slow client whose body does not arrive within
    ``_DRAIN_DEADLINE_SEC`` may see a TCP RST, which is accepted to keep the
    worker thread free.
    """
    try:
        remaining = MCP_HTTP_MAX_DRAIN_BYTES
        if not _is_chunked(handler.headers):
            try:
                content_length = int(handler.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                content_length = None
            if content_length == 0:
                return
            if content_length is not None and content_length > 0:
                remaining = min(content_length, MCP_HTTP_MAX_DRAIN_BYTES)
        deadline = time.monotonic() + _DRAIN_DEADLINE_SEC
        while remaining > 0:
            time_left = deadline - time.monotonic()
            if time_left <= 0:
                break
            with contextlib.suppress(OSError):
                handler.connection.settimeout(min(_DRAIN_LINGER_TIMEOUT_SEC, time_left))
            chunk = handler.rfile.read1(min(_DRAIN_CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
    except OSError:
        # A client socket read or linger timeout is OSError; other exceptions are bugs.
        pass


def close_after_refusal(handler: Any, *, drain: bool = True) -> None:
    """Shut down the write side so the client sees EOF, then drain unread request bytes."""
    with contextlib.suppress(OSError):
        handler.connection.shutdown(socket.SHUT_WR)
    if drain:
        drain_request_body(handler)


def write_http_json_and_close(
    handler: Any,
    status: int,
    data: Any,
    extra_headers: Any = None,
    *,
    drain: bool = True,
) -> None:
    """Send a JSON refusal and close the connection cleanly.

    Writes the response with ``Connection: close`` (and sets ``close_connection``
    so the socket still closes cleanly if HTTP/1.1 keep-alive is ever enabled on
    the handler), shuts down the write side so the client receives EOF
    immediately, and drains unread request bytes (when ``drain`` is True) so
    closing the socket does not emit a TCP RST (WinError 10053 on Windows /
    Errno 104 on Linux) before the client reads the refusal.
    """
    handler.close_connection = True

    def _headers(h: Any) -> None:
        (extra_headers or send_cors_headers)(h)
        h.send_header("Connection", "close")

    write_http_json(handler, status, data, extra_headers=_headers)
    close_after_refusal(handler, drain=drain)


def read_json_body(handler: Any, extra_headers: Any = None) -> Any:
    """Parse a JSON object body, or return None after writing an error response.

    Early refusals that leave the request body unread (chunked Transfer-Encoding,
    invalid or negative Content-Length, oversized Content-Length, or body read
    timeout) close the connection cleanly via :func:`write_http_json_and_close`.
    An empty body with no chunked coding is ``{}`` and does not touch ``rfile``.

    Shared with compute_service.server._read_request_body: chunked transfer is
    400, a bad Content-Length is 400, over the cap is 413. Length 0 is {} here;
    that reader rejects missing or <=0 as 400.
    """
    def _fail(status: int, message: str, *, close: bool = False, drain: bool = True, **details: Any) -> None:
        err = AgentParsingError(message, details=details)
        payload = format_error_payload(err)
        if close:
            write_http_json_and_close(handler, status, payload, extra_headers=extra_headers, drain=drain)
        else:
            write_http_json(handler, status, payload, extra_headers=extra_headers)
        return None

    if _is_chunked(handler.headers):
        # A chunked body is refused with 400 because there is no chunk parser.
        log.warning("Rejecting chunked Transfer-Encoding")
        return _fail(
            400,
            "Chunked transfer encoding is not supported",
            close=True,
            transfer_encoding=handler.headers.get("Transfer-Encoding"),
        )

    raw_length = handler.headers.get("Content-Length", 0)
    try:
        content_length = int(raw_length)
    except (TypeError, ValueError):
        return _fail(400, "Invalid Content-Length in HTTP request", close=True, length=raw_length)
    if content_length < 0:
        # Never pass a negative length to rfile.read (which reads until EOF).
        log.warning("Invalid negative Content-Length: %s", content_length)
        return _fail(400, "Invalid negative Content-Length in HTTP request", close=True, length=content_length)
    if content_length == 0:
        return {}
    if content_length > MCP_HTTP_MAX_BODY_BYTES:
        # Refuse oversized bodies before reading to avoid allocating the declared length;
        # the handler/server timeout covers a stall whose declared length is still under the cap.
        log.warning("Rejecting oversized Content-Length: %s", content_length)
        return _fail(
            413,
            "HTTP body exceeds %s bytes" % MCP_HTTP_MAX_BODY_BYTES,
            close=True,
            length=content_length,
            max=MCP_HTTP_MAX_BODY_BYTES,
        )
    try:
        raw_bytes = handler.rfile.read(content_length)
    # Before Python 3.10 socket.timeout is a distinct class (same rule as http_server.handle_error).
    except (TimeoutError, socket.timeout):
        log.warning("Timed out reading HTTP body (%s bytes declared)", content_length)
        return _fail(408, "Timed out reading HTTP body", close=True, drain=False, length=content_length)
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return _fail(400, "HTTP body is not UTF-8", length=content_length)
    data = safe_json_loads(raw, default=None, strict=True)
    if data is None and raw.strip():
        log.warning("Invalid JSON body: %s", raw[:200])
        return _fail(400, "Invalid JSON body in HTTP request", raw=raw[:200])
    return data if data is not None else {}


def write_http_empty(handler: Any, status: int, extra_headers: Any = None) -> None:
    """Status-only response (204/202) with Content-Length: 0 so the client is not left reading to EOF."""
    handler.mark_response_started()
    handler.send_response(status)
    if extra_headers is not None:
        extra_headers(handler)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _shutdown_sse_socket(sock: Any) -> None:
    """Wake select on *sock*, then close it.

    close() from another thread does not reliably interrupt select, and
    the fd can be reused under that wait. shutdown(SHUT_RDWR) marks the
    socket readable so the keepalive loop returns and checks the stop flag.
    """
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


@dataclass
class SseRegistry:
    """Per-listener keepalive tracking.

    serve_forever()/shutdown() does not join ThreadingMixIn request threads.
    State lives on that listener: stopping one server must not mark a
    different listener's streams as stopped. Weak refs so a handler that
    already exited does not pin the connection.
    """

    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    sockets: weakref.WeakSet[Any] = field(default_factory=weakref.WeakSet)
    threads: weakref.WeakSet[threading.Thread] = field(default_factory=weakref.WeakSet)
    count: int = 0

    def reserve(self, sock: Any = None) -> threading.Event | None:
        """Reserve an SSE stream slot.

        Returns the stop event the loop must watch, or None when this listener
        is already stopped or the stream cap is reached.
        """
        with self.lock:
            active = max(self.count, len(self.threads))
            if self.stop_event.is_set() or active >= SSE_MAX_STREAMS:
                return None
            self.count += 1
            if sock is not None:
                self.sockets.add(sock)
            self.threads.add(threading.current_thread())
            return self.stop_event

    def release(self, sock: Any = None) -> None:
        """Drop a keepalive that has left its loop and release its reservation."""
        with self.lock:
            if sock is not None:
                self.sockets.discard(sock)
            self.threads.discard(threading.current_thread())
            if self.count > 0:
                self.count -= 1

    def stop_all(self) -> None:
        """End SSE loops still running after the accept loop exits.

        HttpServer.stop() only makes serve_forever() return. Each GET /mcp and
        GET /sse keepalive stays on its request thread until the client drops or
        the 15s select timeout, and a restart adds more. Set this listener's flag
        and shut down its registered sockets so those loops exit.
        """
        with self.lock:
            self.stop_event.set()
            socks = list(self.sockets)
        if socks:
            log.info("Closing %d SSE keepalive socket(s)", len(socks))
        for sock in socks:
            _shutdown_sse_socket(sock)


class _ThreadedHTTPServer(DualStackThreadPoolHTTPServer):
    """Dual-stack thread-pooled HTTP server for MCP and local routes.

    ``route_registry`` and ``bind_host`` are MCP-only. The shared base does
    not carry them. ``cors`` reads ``bind_host`` with getattr.
    """

    route_registry: HttpRouteRegistry | None = None
    bind_host: str | None = None
    sse_registry: SseRegistry

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sse_registry = SseRegistry()


class GenericRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler that dispatches to registered routes."""

    # Applied in StreamRequestHandler.setup to the accepted socket.
    # ClassVar matches StreamRequestHandler.timeout so this stays a class
    # attribute (a bare annotation is treated as an instance variable).
    timeout: ClassVar[float | None] = MCP_HTTP_SOCKET_TIMEOUT_SEC
    _response_started: bool = False
    close_connection: bool

    def mark_response_started(self) -> None:
        self._response_started = True

    def handle_one_request(self) -> None:
        """A client that goes away while the response is written is a closed request.

        Client disconnect during response write is a normal ConnectionError here, not handle_error noise.
        This override sits above do_* where 404/403 writes are not wrapped like the 500 path.
        """
        try:
            super().handle_one_request()
        except ConnectionError:
            self.close_connection = True

    def _guard(self) -> bool:
        """False when Host or Origin was rejected and the 403 is already written."""
        self._response_started = False
        return not reject_forbidden_host(self) and not reject_forbidden_origin(self)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        if not self._guard():
            return
        path = get_url_path(self.path)
        log_cors_preflight(self, path)
        write_http_empty(self, 204, extra_headers=lambda h: send_cors_headers(h, preflight=True))

    def _dispatch(self, method: str) -> None:
        if not self._guard():
            return
        path = get_url_path(self.path)
        log_http_request(self, method, path)
        server = cast("_ThreadedHTTPServer", self.server)
        route_registry = server.route_registry
        route = route_registry.match(method, path) if route_registry else None

        if route is None:
            log_no_route(self, method, path)
            err = WriterAgentException("Not found", code="NOT_FOUND", details={"path": path})
            write_http_json(self, 404, format_error_payload(err))
            return

        try:
            route.handler(self)
        except ConnectionError:
            # Peer went away (RST/EPIPE) during the body read or a write.
            # That is a closed request, not a server bug: no 500, no traceback.
            self.close_connection = True
            log.info("%s %s: client disconnected", method, path)
        except Exception as e:
            log.exception("%s %s failed", method, path)
            # Drop the connection after any handler failure so half-written
            # headers or a failed 500 write cannot leave keep-alive open.
            self.close_connection = True
            if not self._response_started:
                try:
                    write_http_json(self, 500, format_error_payload(e))
                except OSError:
                    pass

    def log_message(self, format: str, *args: object) -> None:
        log.info("%s - %s", self.client_address[0], format % args)


class HttpServer:
    """Generic threaded HTTP server with optional TLS."""

    def __init__(self, route_registry: HttpRouteRegistry, port: int, host: str = "localhost", use_ssl: bool = False, ssl_cert: str = "", ssl_key: str = "") -> None:
        self.route_registry: HttpRouteRegistry = route_registry
        self.port: int = port
        self.host: str = host
        self.use_ssl: bool = use_ssl
        self.ssl_cert: str = ssl_cert
        self.ssl_key: str = ssl_key
        self._server: _ThreadedHTTPServer | None = None
        self._thread: BackgroundHandle | None = None
        self._running: bool = False

    def start(self) -> None:
        if self._running:
            log.warning("HTTP server is already running")
            return

        # Load TLS certs before bind, so a missing file or use_ssl without certificates fails before the port is taken.
        ssl_ctx = None
        if self.use_ssl:
            if not (self.ssl_cert and self.ssl_key):
                raise ValueError("use_ssl is True but no certificates provided.")
            log.info("TLS using custom certs: %s", self.ssl_cert)
            ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ssl_ctx.load_cert_chain(certfile=self.ssl_cert, keyfile=self.ssl_key)

        # Single bind attempt; port-in-use surfaces immediately for UI guidance, no retry sleep.
        self._server = _ThreadedHTTPServer(
            (self.host, self.port),
            GenericRequestHandler,
            max_threads=32,
            thread_name_prefix="mcp-worker",
        )
        self._server.route_registry = self.route_registry
        # The configured bind host (e.g. a LAN name) is an allowed Host header
        # alongside loopback and the tunnel host (DNS-rebinding check).
        self._server.bind_host = self.host
        if ssl_ctx is not None:
            self._server.ssl_ctx = ssl_ctx

        self._running = True
        self._thread = run_in_background(self._run, name="http-server", dedicated=True)

        status = self.get_status()
        log.info("HTTP server ready — %s (%d routes)", status["url"], status["routes"])

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        try:
            if self._server:
                self._server.shutdown()
                self._server.server_close()
                log.info("HTTP server stopped")
        finally:
            # shutdown() does not join request threads. SSE keepalives are
            # still blocked in select until their sockets are closed.
            if self._server:
                self._server.sse_registry.stop_all()
            # Do not join SSE threads here: stop() can run on the UI thread, and the
            # threads are daemon (DualStackThreadPoolHTTPServer.daemon_threads in framework/http_server.py) with their sockets already closed by stop_all().

    @background
    def _run(self) -> None:
        server = self._server
        assert server is not None  # start() sets _server before queuing _run
        try:
            server.serve_forever()
        except Exception:
            if self._running:
                log.exception("HTTP server error")
        finally:
            # stop() sets _running False before shutdown() and server_close().
            # When serve_forever returns on its own, this finally clears
            # _running and stops SSE keepalives but would leave the listen
            # socket open. stop() then returns immediately, so server_close()
            # never runs and the port stays bound. Call server_close() only on
            # that unexpected exit. The normal stop() path has already closed
            # the listener, so this branch does not run and does not close it
            # a second time.
            unexpected = self._running and self._server is server
            self._running = False
            if unexpected:
                try:
                    server.server_close()
                finally:
                    server.sse_registry.stop_all()

    def is_running(self) -> bool:
        return self._running

    def get_status(self) -> dict[str, Any]:
        base_url = mcp_base_url(self.host, self.port, self.use_ssl)
        return {"running": self._running, "host": self.host, "port": self.port, "ssl": self.use_ssl, "url": base_url, "mcp_url": mcp_endpoint_url(self.host, self.port, self.use_ssl), "routes": len(self.route_registry.list_routes()), "thread_alive": (self._thread.is_alive() if self._thread else False)}
