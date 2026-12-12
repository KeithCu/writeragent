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
"""MCP JSON-RPC protocol handler.

Pure protocol logic — no HTTP server, no request handler class.
Route handlers are registered with the HTTP route registry by McpModule.
"""

from __future__ import annotations

import contextlib
import datetime
import hmac
import json
import logging
import os
import secrets
import select
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, cast
from urllib.parse import unquote

if TYPE_CHECKING:
    from collections.abc import Generator

from plugin.chatbot.agent_manual import (
    get_section,
    list_topic_entries,
    list_topics,
    normalize_topic,
    topic_list_text,
)
from plugin.framework.doc_type import uno_services_for_document
from plugin.framework import uno_context
from plugin.framework.uno_context import get_runtime_uid, normalize_doc_url
from plugin.version import EXTENSION_VERSION
from plugin.framework.tool import ToolBase, ToolContext
from plugin.framework.tool_schema import lone_surrogate_error
from plugin.framework.send_cancellation import SendCancellation, SendCancelled, is_cancelled
from plugin.framework.errors import resolve_exception_message, format_error_payload, make_tool_error, user_stopped_payload
import plugin.mcp_server.document_mutation_gate as document_mutation_gate
import plugin.mcp_server.mcp_session as mcp_session
from plugin.mcp_server.http_trace import log_mcp_transport_entry, log_unsupported_protocol_version
from plugin.mcp_server.server import (
    SseRegistry,
    read_json_body,
    write_http_empty,
    write_http_json,
    write_http_json_and_close,
)
from plugin.mcp_server import wire_types

log = logging.getLogger(__name__)

# Longest an SSE keepalive wait goes without checking HttpServer.stop's flag.
_SSE_STOP_POLL_SEC = 0.5
# event: message is what python-sdk _handle_sse_event reads. One process-wide
# session means every connected stream gets the same notification (the spec's
# "one stream per message" rule assumes one client per session).
_TOOLS_LIST_CHANGED_EVENT = (
    b"event: message\ndata: "
    + json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}).encode("utf-8")
    + b"\n\n"
)

_SUPPORTED_HTTP_PROTOCOL_VERSIONS = frozenset({wire_types.MCP_PROTOCOL_VERSION, "2024-11-05", "2025-06-18", "2025-03-26"})


def _is_long_running(tool: Any) -> bool:
    fn = getattr(tool, "is_async", None) if tool is not None else None
    return fn() is True if callable(fn) else False


def _send_405(handler: Any, allow: str) -> None:
    def _headers(h: Any) -> None:
        mcp_session.send_mcp_response_headers(h)
        h.send_header("Allow", allow)

    write_http_empty(handler, 405, extra_headers=_headers)


def _document_echo_payload(doc: Any) -> dict[str, Any] | None:
    """{name, uid} of the resolved target document, or None. Reads UNO properties — call ONLY
    where UNO access is legal (the main thread); worker-thread callers must precompute this.

    Best-effort: a disposed document or a thread-guard failure must not fail the tool
    result. The exception is logged so that failure is visible in writeragent_debug.log.
    """
    if doc is None:
        return None
    try:
        url = str(getattr(doc, "URL", "") or "")
        name = unquote(os.path.basename(url)) if url else "Untitled"
        return {"name": name, "uid": get_runtime_uid(doc)}
    except Exception:
        # The echo is diagnostic, so a failure only drops the "document" field.
        # It is logged because the cause is a thread-guard or proxy bug.
        log.exception("MCP document echo failed")
        return None


# Chat hides specialized, mcp, and unlisted (_DEFAULT_EXCLUDE_TIERS in tool.py).
# MCP differs on purpose: it keeps mcp-tier tools, and lists specialized ones only in direct_flat.
# Tiers MCP never lists or calls: control tools, sidebar-chat tools (peer_send_*), and
# unlisted tools that host code runs by name (web_research, sidebar-mode tools).
MCP_DIRECT_FLAT_EXCLUDE_TIERS = frozenset({"specialized_control", "chat", "unlisted"})
# delegate mode and the direct_discovery list also hide specialized tools.
MCP_DELEGATE_EXCLUDE_TIERS = MCP_DIRECT_FLAT_EXCLUDE_TIERS | {"specialized"}


def drop_unavailable_domains(schemas: Any, registry: Any, ctx: Any) -> Any:
    """Remove tools whose specialized domain cannot run on this install.

    Keeps the flat tool list consistent with the discovery catalog, which hides
    the same domains. Only domains with a known prerequisite are affected.
    """
    # No ctx means a static listing, which keeps every domain so a server added later in Settings still validates.
    if ctx is None:
        return schemas
    from plugin.vision.vision_availability import specialized_domain_available

    kept = []
    for schema in schemas:
        name = schema.get("name") if isinstance(schema, dict) else None
        domain = None
        if name:
            tool = registry.get(name)
            domain = getattr(tool, "specialized_domain", None) if tool is not None else None
        if domain and not specialized_domain_available(str(domain)):
            continue
        kept.append(schema)
    return kept


@dataclass
class _PreparedMcpCall:
    """Main-thread document resolve + ToolContext. Safe to hand to a worker with precomputed echo."""

    tool: ToolBase
    context: ToolContext
    doc: Any
    doc_key: str
    needs_gate: bool
    echo: dict[str, Any] | None
    is_async: bool = False


# The manual (editing, editing-html, review-modes, search, navigation, images,
# concurrency, ...) is served per topic by manual_read(topic), so the model
# pulls one section when needed. The initialize instructions only point at it,
# because Claude Desktop does not read "instructions" and Claude Code truncates
# it. The topic texts are the shared prompt pieces in constants.py, mapped per
# document type by agent_manual.py.
_MCP_GUIDANCE_POINTER = (
    " HOW TO USE THESE TOOLS: call manual_read(topic) for the manual — topics follow the open "
    f"document's type (for Writer: {topic_list_text('writer', include_mcp=True)}); call manual_read() for the current list. "
    "Confirm edits by the tool result's structured fields, and in Writer accept or reject tracked "
    "changes only when the user asks, never on your own initiative."
)


def format_mcp_clock_context(now: datetime.datetime | None = None) -> str:
    """Return connection-time local clock context for an MCP host's model prompt.

    Emits the local wall clock in Calc's accepted ISO shape (no offset / ``Z``).
    Weekday and timezone *name* follow the process locale / OS tzname; the numeric
    stamp itself stays locale-independent so models can copy it into ``write_range``.
    """
    local_now = now.astimezone() if now is not None else datetime.datetime.now().astimezone()
    # Drop tzinfo so isoformat() cannot emit +HH:MM / Z — Calc serials are timezone-less.
    wall = local_now.replace(tzinfo=None)
    weekday = local_now.strftime("%A")
    timezone_name = local_now.tzname()
    timezone_suffix = f" ({timezone_name})" if timezone_name else ""
    return f"Current local date and time: {weekday}, {wall.isoformat(timespec='seconds')}{timezone_suffix}."


# Clock stamp is already offset-free; remind models not to re-add Z/offsets from other sources.
_MCP_CALC_DATETIME_HINT = " When writing Calc date/time cells, use the same offset-free ISO as the clock above (YYYY-MM-DD, HH:MM[:SS], YYYY-MM-DDTHH:MM[:SS]) or PTnHnMnS for elapsed values; do not append a timezone offset or Z."


def build_initialize_instructions(mode: str, *, now: datetime.datetime | None = None) -> str:
    """Assemble the MCP initialize `instructions` string for a tool-exposure mode.

    Pure function (no server/UNO) so the wording is unit-testable. `mode` is one of
    'direct_flat', 'direct_discovery', or anything else (treated as the delegate default)."""
    # Tool-choice only: targeting + type filter. Edit/nav/bulk stay in manual_read — not a second manual.
    base = "WriterAgent MCP — AI document workspace. WORKFLOW: 1) With more than one document open, call document_list_open and pass document_url (url or uid) on later tools; do not assume focus is stable. 2) tools/list is filtered by active document type (writer/calc/draw)."
    if mode == "direct_flat":
        mode_hint = " Specialized tools are listed directly in tools/list; call them by name. No WriterAgent LLM endpoint is required."
    elif mode == "direct_discovery":
        mode_hint = " Call tool_find with no arguments for the full specialized domain catalog, then tool_find(domain=…) for tool schemas in that area; call tools by name. No WriterAgent LLM endpoint is required."
    else:
        mode_hint = (
            " For specialized capabilities, call delegate_to_subagent"
            " with domain and a plain-language task; a sub-agent with that domain's tools does the work"
            " and returns a summary (requires a WriterAgent chat endpoint for the sub-agent)."
        )
    return format_mcp_clock_context(now) + " " + base + mode_hint + _MCP_CALC_DATETIME_HINT + _MCP_GUIDANCE_POINTER


def _validate_http_protocol_version(handler: Any) -> tuple[int, dict[str, Any]] | None:
    """Return (status, jsonrpc_body) when the HTTP Mcp-Protocol-Version header is unsupported."""
    value = handler.headers.get("Mcp-Protocol-Version")
    requested = value.strip() if value else None
    if requested is None or requested in _SUPPORTED_HTTP_PROTOCOL_VERSIONS:
        return None
    log_unsupported_protocol_version(handler, requested)
    return (400, wire_types.jsonrpc_failure(None, wire_types.INVALID_REQUEST, "Unsupported MCP-Protocol-Version: %s" % requested))


# Backpressure — one fast MCP tool body at a time (_run_tool).
# The semaphore covers prepare and, for a read-only tool, the body. A mutating
# fast call releases it before the per-document gate and takes it again only
# for the body, so a wait on one document does not 429 other documents.
# Long-running tools skip the semaphore and take only the gate.
# See docs/framework/threading.md § MCP tool execution paths.
_tool_semaphore = threading.Semaphore(1)
_WAIT_TIMEOUT = 5.0
_BUSY_MESSAGE = "LibreOffice is busy processing another tool call. Please wait a moment and retry."
_PROCESS_TIMEOUT = 60.0


@contextlib.contextmanager
def _permit() -> Generator[None, None, None]:
    if not _tool_semaphore.acquire(timeout=_WAIT_TIMEOUT):
        raise document_mutation_gate.BusyError(_BUSY_MESSAGE)
    try:
        yield
    finally:
        _tool_semaphore.release()


def _exclude_tiers(mode: str, *, listing: bool) -> frozenset[str]:
    """Tiers to exclude for tools/list or tools/call in the given exposure mode.

    direct_discovery advertises specialized tools via tool_find, so invoking
    them must work (using MCP_DIRECT_FLAT_EXCLUDE_TIERS for calling). When
    listing, only direct_flat advertises specialized tools directly; all other
    listing modes keep core-only.
    """
    if mode == "direct_flat" or (not listing and mode == "direct_discovery"):
        return MCP_DIRECT_FLAT_EXCLUDE_TIERS
    return MCP_DELEGATE_EXCLUDE_TIERS


_ACTIVE_DOCUMENT_SENTINEL = "__active_document__"
_NO_SET = "__NOSET__"


def _doc_titles(docs: list[Any]) -> list[str]:
    """Human-readable names for an error message; never raises."""
    titles = []
    for d in docs:
        try:
            titles.append(str(d.getTitle() or "") or "(untitled)")
        except Exception:
            titles.append("(unknown)")
    return titles


def _real_active_document(doc_svc: Any) -> Any:
    """The active document, or None when no real document is open.

    LibreOffice's Start Center is a live component but not a document, so
    get_active_document() returns it when nothing is open. A real document -- even an
    unsupported type like Math/Base -- supports ``com.sun.star.document.OfficeDocument``;
    the Start Center does not. So only the Start Center is normalized to None (real but
    unsupported docs are left to fail with the clearer "unsupported document" error). This
    keeps the MCP layer (NO_DOCUMENT_OPEN, tool_find' no-doc catalog, direct_flat's no-doc
    broadening) consistent in the real "no document open" state.
    """
    doc = doc_svc.get_active_document()
    if doc is None:
        return None
    # supportsService on the active component does not fail, so there is no try here.
    if not doc.supportsService("com.sun.star.document.OfficeDocument"):
        return None
    return doc


def _resolve_mcp_doc_key(document_url: str | None, doc: Any) -> str:
    """Stable per-document key for the mutation gate, derived from the RESOLVED document (``doc``).

    Keying off the resolved document — not the raw request handle — is what makes addressing the
    SAME document by its file URL OR by its RuntimeUID map to ONE gate, so two concurrent mutating
    calls on that document serialize instead of racing. RuntimeUID is preferred because it
    is stable for the document's whole session (it survives Save As, where the URL changes).

    Falls back to the normalized request URL only when the document couldn't be resolved, and to
    _ACTIVE_DOCUMENT_SENTINEL when there is neither — "target the active document" today.
    """
    if doc is not None:
        # A failed uid or URL read must not fall through to the request URL.
        # That second key lets two calls on the same document run at once.
        uid = get_runtime_uid(doc)
        if uid:
            return "uid:%s" % uid
        url = normalize_doc_url(doc.getURL())
        if url:
            return "url:%s" % url
    # No resolved doc (or one with neither uid nor URL): best-effort key off the raw request URL,
    # namespaced ("url:") so it can never collide with a resolved "uid:"/"url:" key; else the
    # active-document sentinel.
    if document_url:
        return "url:%s" % normalize_doc_url(document_url)
    return _ACTIVE_DOCUMENT_SENTINEL


def _echoable_jsonrpc_id(msg: Any) -> str | int | None:
    """Request id to copy onto a JSON-RPC error, or None when it cannot be detected.

    JSON-RPC 2.0 uses null when the id itself is missing or not a string or
    integer. A bool is an int subclass and is not a valid id.
    """
    if not isinstance(msg, dict):
        return None
    req_id = msg.get("id")
    if isinstance(req_id, bool) or not isinstance(req_id, (str, int)):
        return None
    return req_id


def _mcp_unknown_tool_result(message: str) -> dict[str, Any]:
    """tools/call content block for a tool this exposure mode will not run.

    Text JSON of status/code/message with isError true. make_tool_error omits empty details.
    """
    payload = make_tool_error(message, code="UNKNOWN_TOOL")
    return wire_types.call_tool_result(json.dumps(payload, ensure_ascii=False), is_error=True)


def _extract_document_url(tool: Any, arguments: dict[str, Any], header_url: str | None) -> str | None:
    """Pick the document URL for one tool call.

    The arguments value wins over the X-Document-URL header. The key is removed
    from arguments only when the tool schema does not declare document_url, so
    a tool that accepts the parameter still receives it. A non-string value is
    invalid for both tools/call and POST /debug call_tool.
    """
    tool_params = tool.get_parameters() if tool else {}
    tool_props = tool_params.get("properties", {}) if tool_params else {}
    if "document_url" not in tool_props:
        arg_document_url = arguments.pop("document_url", None)
    else:
        arg_document_url = arguments.get("document_url", None)
    if arg_document_url is not None and not isinstance(arg_document_url, str):
        raise ValueError("tools/call arguments.document_url must be a string")
    if arg_document_url:
        return arg_document_url
    return header_url


class MCPProtocolHandler:
    """MCP JSON-RPC protocol — route handlers for the HTTP server."""

    services: Any
    queue_executor: Any
    tool_registry: Any
    event_bus: Any
    version: str
    debug_token: str

    def __init__(self, services: Any, debug_token: str | None = None) -> None:
        self.services = services
        self.queue_executor = services.main_thread
        self.tool_registry = services.tools
        self.event_bus = getattr(services, "events", None)
        self._request_scopes: dict[tuple[Any, str | int], list[SendCancellation]] = {}
        self._requests_lock: threading.Lock = threading.Lock()
        self.version = EXTENSION_VERSION
        self.debug_token = debug_token or secrets.token_urlsafe(32)

    # ── Raw handlers (receive GenericRequestHandler) ─────────────────

    def _extract_session(self, handler: Any) -> Any:
        """Cancellation key: echoed session header plus client IP.

        The header is the process-wide Mcp-Session-Id when the client sends it
        (every spec client after initialize). X-Session-Id is used only when that
        header is absent. The peer is the IP, not the source port: a cancel is a
        second HTTP request and cannot be paired with the in-flight tools/call by
        TCP port. Loopback clients share one Mcp-Session-Id and one IP, so they
        share this key. That is the one-session contract, not a second session id.
        """
        if handler is None:
            return None
        session_id = mcp_session.get_request_session_id(handler)
        if not session_id and hasattr(handler, "headers") and handler.headers:
            session_id = handler.headers.get("X-Session-Id")
        addr = getattr(handler, "client_address", None)
        peer = addr[0] if isinstance(addr, tuple) and addr else addr
        if session_id and peer:
            return f"{session_id}@{peer}"
        return session_id or peer

    def handle_mcp_post(self, handler: Any, transport: str = "mcp") -> None:
        """POST /mcp — MCP streamable-http (JSON-RPC 2.0)."""
        log_mcp_transport_entry(handler, transport)
        version_error = _validate_http_protocol_version(handler)
        if version_error is not None:
            status, response = version_error
            # Drain unread POST bytes and close cleanly so Windows does not RST before the 400 is read.
            write_http_json_and_close(handler, status, response, extra_headers=self._mcp_session_headers)
            return
        body = read_json_body(handler, extra_headers=self._mcp_session_headers)
        if body is None:
            return
        document_url = handler.headers.get("X-Document-URL") or None

        # POST threads are short-lived daemons. Registering them via
        # SseRegistry makes HttpServer.stop() join them. A POST waiting
        # on the main-thread queue while stop() runs on the main thread can
        # stall or deadlock. Only long-lived SSE streams need keepalive
        # tracking and shutdown.
        self._handle_mcp(body, handler, document_url=document_url)

    def _open_sse_stream(
        self,
        handler: Any,
        *,
        transport: str | None = None,
        check_accept: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
        log_lifecycle: bool = False,
    ) -> None:
        if transport:
            log_mcp_transport_entry(handler, transport)
        if mcp_session.reject_stale_session(handler):
            return
        if check_accept:
            accept = handler.headers.get("Accept", "")
            if "text/event-stream" not in accept:
                self._send_json(handler, 406, {"error": "Not Acceptable: must Accept text/event-stream"})
                return
        tcp_server = handler.server
        sock = getattr(handler, "connection", None)
        sse: SseRegistry = tcp_server.sse_registry
        stop_event = sse.reserve(sock)
        if stop_event is None:
            _send_405(handler, "POST, DELETE, OPTIONS")
            return
        reserved = True
        try:
            handler.mark_response_started()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-cache")
            for name, value in extra_headers:
                handler.send_header(name, value)
            mcp_session.send_mcp_response_headers(handler)
            handler.end_headers()
            if log_lifecycle:
                log.info("[SSE] GET stream opened")
            reserved = False
            self._run_sse_keepalive_loop(handler, stop_event=stop_event)
        except (BrokenPipeError, ConnectionResetError, OSError):
            if log_lifecycle:
                log.info("[SSE] GET stream disconnected")
        finally:
            if reserved:
                sse.release(sock)

    def handle_mcp_sse(self, handler: Any) -> None:
        """GET /mcp — SSE notification stream (keepalive)."""
        self._open_sse_stream(handler, transport="mcp-sse", check_accept=True)

    def handle_mcp_delete(self, handler: Any) -> None:
        """DELETE /mcp — not supported: one process-wide session must stay alive."""
        # A Streamable HTTP client may DELETE /mcp to end its session.
        # WriterAgent has one session id for the whole soffice process, shared by
        # every client, so the session cannot end for one of them: 200 would be
        # false and clearing the id would cut every other client off. 405 says
        # the session is still here. Clients recover from a stale id on 404.
        log_mcp_transport_entry(handler, "mcp")
        _send_405(handler, "GET, POST, OPTIONS")

    def handle_sse_stream(self, handler: Any) -> None:
        """GET /sse — legacy SSE transport (keepalive only)."""
        self._open_sse_stream(
            handler,
            extra_headers=(("Connection", "keep-alive"), ("X-Accel-Buffering", "no")),
            log_lifecycle=True,
        )

    def _run_sse_keepalive_loop(self, handler: Any, interval: float = 15, stop_event: threading.Event | None = None) -> None:
        """Keep an SSE stream alive and announce tool-catalog changes until disconnect or server stop.

        This loop runs on the ThreadingMixIn request thread until the socket
        errors. HttpServer.stop() only ends serve_forever(), so each toggle
        would leave another daemon thread in select() for up to ``interval``
        seconds, including across restart. Register the socket, watch this
        generation's stop event, and leave when stop() shuts the socket down
        (that wakes select).
        """
        sock = handler.connection
        tcp_server = handler.server
        sse: SseRegistry = tcp_server.sse_registry
        if stop_event is None and sock is not None:
            stop_event = sse.reserve(sock)
        if stop_event is None or sock is None:
            log.info("[SSE] GET stream closed")
            return
        seen_generation = mcp_session.tool_catalog_generation()
        try:
            while not stop_event.is_set():
                try:
                    handler.wfile.write(b": keepalive\n\n")
                    handler.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break

                # Wait for client disconnect, the keepalive interval, or
                # stop() shutting this socket down (readable / error).
                # Sliced: on Windows a shutdown()/close() from another thread
                # does not wake select, so the stop flag is re-checked each
                # slice (GHA 37401464435: thread still alive after stop).
                readable: list[Any] = []
                wait_until = time.monotonic() + interval
                try:
                    while not stop_event.is_set():
                        left = wait_until - time.monotonic()
                        if left <= 0:
                            break
                        readable, _unused, _unused2 = select.select([sock], [], [], min(left, _SSE_STOP_POLL_SEC))
                        if readable or mcp_session.tool_catalog_generation() != seen_generation:
                            break
                except (OSError, ValueError):
                    break
                if stop_event.is_set():
                    break
                current_generation = mcp_session.tool_catalog_generation()
                if current_generation != seen_generation:
                    seen_generation = current_generation
                    try:
                        handler.wfile.write(_TOOLS_LIST_CHANGED_EVENT)
                        handler.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                if not readable:
                    continue
                try:
                    # SSE keepalive uses flagless recv so TLS sockets drain bytes and EOF (b"") cleanly.
                    data = sock.recv(4096)
                    if not data:
                        break
                except (ConnectionResetError, OSError):
                    break
        except Exception:
            # Socket disconnects are handled above. Anything else is a bug, so log the traceback.
            log.exception("SSE keepalive loop exception")
        finally:
            if sse is not None:
                sse.release(sock)
            log.info("[SSE] GET stream closed")

    def handle_sse_post(self, handler: Any) -> None:
        """POST /sse or /messages — streamable HTTP (same as /mcp)."""
        # /sse and /messages POSTs are handled as /mcp POSTs.
        # The transport label keeps /sse and /messages distinct in [MCP-HTTP] logs.
        self.handle_mcp_post(handler, transport="sse")

    def _debug_forbidden(self, handler: Any) -> str | None:
        """Return a refusal unless the peer is loopback, the token matches, and Origin is absent.

        client_address must be a non-empty (host, port) pair with a string host.
        A missing or unusable address is refused.
        The token is compared as UTF-8 bytes so a non-ASCII header value cannot
        raise TypeError from hmac.compare_digest (http.server decodes headers as ISO-8859-1).
        """
        addr = handler.client_address
        if isinstance(addr, (list, tuple)) and len(addr) > 0 and isinstance(addr[0], str):
            client_ip = addr[0]
        else:
            client_ip = None
        if client_ip not in ("127.0.0.1", "::1", "localhost"):
            return "Forbidden: Debug actions restricted to localhost"

        headers = handler.headers
        if headers is None:
            headers = {}
        # Reject Origin to block any cross-origin requests on /debug.
        origin = headers.get("Origin")
        if origin:
            return "Forbidden: Origin header not allowed on /debug"

        token = headers.get("X-WriterAgent-Debug-Token")
        # A non-str token cannot be encoded. An empty server token matches nothing.
        if not isinstance(token, str) or not self.debug_token:
            return "Forbidden: Invalid or missing debug token"
        if not hmac.compare_digest(token.encode("utf-8"), self.debug_token.encode("utf-8")):
            return "Forbidden: Invalid or missing debug token"

        return None

    # ── Debug HTTP handlers ──────────────────────────────────────────

    def handle_debug_info(self, handler: Any) -> None:
        """GET /debug — show available debug actions."""
        forbidden = self._debug_forbidden(handler)
        if forbidden:
            log.warning("Blocked /debug access: %s", forbidden)
            write_http_json(handler, 403, {"error": forbidden})
            return

        tools = list(self.tool_registry.tool_names) if self.tool_registry else []
        write_http_json(
            handler,
            200,
            {
                "debug": True,
                "usage": "POST /debug with JSON body",
                "actions": {
                    "call_tool": {"description": "Call a registered tool", "body": {"action": "call_tool", "tool": "get_document_info", "args": {}}},
                    "trigger": {"description": "Simulate a menu trigger command", "body": {"action": "trigger", "command": "settings"}},
                    "services": {"description": "List registered services", "body": {"action": "services"}},
                    "config": {"description": "Get/set config values", "body": {"action": "config", "key": "mcp.mcp_port", "value": None}},
                },
                "tools": tools,
            },
        )

    def handle_debug_post(self, handler: Any) -> None:
        """POST /debug — execute debug actions."""
        forbidden = self._debug_forbidden(handler)
        if forbidden:
            log.warning("Blocked /debug access: %s", forbidden)
            write_http_json_and_close(handler, 403, {"error": forbidden}, extra_headers=self._mcp_session_headers)
            return

        body = read_json_body(handler, extra_headers=self._mcp_session_headers)
        if body is None:
            return
        # /debug routes require a JSON object; arrays/scalars get 400 while POST /mcp keeps batch lists.
        if not isinstance(body, dict):
            self._send_json(handler, 400, {"error": "JSON body must be an object"})
            return
        action = body.get("action", "")
        try:
            if action == "call_tool":
                document_url = handler.headers.get("X-Document-URL") or None
                result = self._debug_call_tool(body.get("tool", ""), body.get("args", {}), document_url=document_url)
            elif action == "trigger":
                result = self._debug_trigger(body.get("command", ""))
            elif action == "services":
                result = self._debug_services()
            elif action == "config":
                result = self._debug_config(body.get("key"), body.get("value", _NO_SET))
            else:
                result = {"error": "Unknown action: %s" % action}
            self._send_json(handler, 200, {"ok": True, "result": result})
        except Exception as e:
            log.exception("Debug %s error", action)
            self._send_json(handler, 500, format_error_payload(e))

    # ── MCP protocol handler ─────────────────────────────────────────

    def _handle_mcp(self, msg: Any, handler: Any, document_url: str | None = None) -> None:
        """Route MCP JSON-RPC request(s) — single or batch."""
        session = self._extract_session(handler)
        method = msg.get("method", "?") if isinstance(msg, dict) else "batch"
        req_id = msg.get("id") if isinstance(msg, dict) else None
        log.info("[MCP] <<< %s (id=%s)", method, req_id)

        if mcp_session.reject_stale_session(handler, msg):
            return

        is_initialize = isinstance(msg, dict) and msg.get("method") == "initialize"

        # Batch request
        if isinstance(msg, list):
            if not msg:
                self._send_json(handler, 400, wire_types.jsonrpc_failure(None, wire_types.INVALID_REQUEST, "Empty batch"))
                return

            if any(isinstance(item, dict) and item.get("method") == "initialize" for item in msg):
                self._send_json(
                    handler,
                    400,
                    wire_types.jsonrpc_failure(None, wire_types.INVALID_REQUEST, "initialize must not be part of a JSON-RPC batch"),
                )
                return

            responses = []
            for item in msg:
                result = self._process_jsonrpc(item, document_url=document_url, session=session)
                if result is not None:
                    _status, response = result
                    responses.append(response)

            if responses:
                self._send_json(handler, 200, responses)
            else:
                self._send_empty(handler, 202)
            return

        # Single request
        result = self._process_jsonrpc(msg, document_url=document_url, session=session)
        if result is None:
            self._send_empty(handler, 202)
            return
        status, response = result

        if is_initialize and status == 200:
            mcp_session.mint_session_id_once()

        log.info("[MCP] >>> %s (id=%s) -> %d", method, req_id, status)
        self._send_json(handler, status, response)

    # ── MCP method handlers ──────────────────────────────────────────

    def _mcp_initialize(self, params: Any) -> Any:
        # We echo the client's version only when it is in
        # _SUPPORTED_HTTP_PROTOCOL_VERSIONS, not any string it sends, because
        # the client then sends that value as Mcp-Protocol-Version and
        # _validate_http_protocol_version answers 400 to every later request.
        client_version = params.get("protocolVersion", wire_types.MCP_PROTOCOL_VERSION)
        if not isinstance(client_version, str):
            # protocolVersion must be a string. A non-string raises TypeError
            # on set membership and becomes HTTP 500 instead of a JSON-RPC
            # INVALID_PARAMS error.
            raise ValueError("protocolVersion must be a string")
        if client_version not in _SUPPORTED_HTTP_PROTOCOL_VERSIONS:
            client_version = wire_types.MCP_PROTOCOL_VERSION
        return wire_types.initialize_result(protocol_version=client_version, server_version=self.version, instructions=build_initialize_instructions(self._tool_exposure_mode()))

    def _mcp_ping(self, params: Any) -> Any:
        return {}

    def _tool_exposure_mode(self) -> str:
        """Read mcp.tool_exposure_mode (delegate | direct_flat | direct_discovery)."""
        from plugin.framework.config import get_config

        return get_config("mcp.tool_exposure_mode")

    def _resolve_target(self, document_url: str | None) -> tuple[Any, str | None]:
        doc_svc = self.services.document
        if document_url:
            doc, _unused = doc_svc.resolve_document_by_url(document_url)
        else:
            doc = _real_active_document(doc_svc)
        doc_type = doc_svc.detect_doc_type(doc) if doc is not None else None
        return doc, doc_type

    def _schemas_for(self, doc: Any, doc_type: str | None, exclude_tiers: Any, *, broaden: bool = False, document_url: str | None = None) -> list[dict[str, Any]]:
        doc_filter = {"filter_doc_type": False} if broaden else {}
        uno_services = uno_services_for_document(doc, doc_type) if doc is not None else frozenset()
        schemas = self.tool_registry.get_schemas("mcp", doc_type=doc_type, uno_services_supported=uno_services, exclude_tiers=exclude_tiers, **doc_filter)

        # direct_flat with no document already lists every type (broaden); an explicit
        # document_url pins the catalog to that document; otherwise follow every open type
        # even when Start Center or Basic IDE has focus (docs/mcp-protocol.md).
        if not broaden and not document_url:
            schemas = self._add_other_open_doc_schemas(schemas, doc_type, exclude_tiers)

        uno_ctx = uno_context.get_ctx()
        return drop_unavailable_domains(schemas, self.tool_registry, uno_ctx)

    def _mcp_tools_list(self, params: Any, document_url: str | None = None) -> Any:
        mode = self._tool_exposure_mode()
        exclude_tiers = _exclude_tiers(mode, listing=True)

        def _collect() -> list[dict[str, Any]]:
            doc, doc_type = self._resolve_target(document_url)
            broaden = mode == "direct_flat" and doc is None and not document_url
            return self._schemas_for(doc, doc_type, exclude_tiers, broaden=broaden, document_url=document_url)

        schemas = self.queue_executor.call(_collect, timeout=10.0)

        # tool_find is the discovery search tool, useful only in direct_discovery mode
        # (small core list + on-demand search). delegate advertises the gateway and
        # direct_flat already lists everything, so hide it by name in those modes.
        # Pure name filtering -- no UNO -- so it stays off the main thread.
        if mode != "direct_discovery":
            schemas = [s for s in schemas if s.get("name") != "tool_find"]

        return {"tools": schemas}

    def _mcp_resources_list(self, params: Any) -> Any:
        return {"resources": []}

    def _prompt_doc_type(self, document_url: str | None) -> str | None:
        def _resolve() -> str | None:
            _doc, doc_type = self._resolve_target(document_url)
            return doc_type

        return self.queue_executor.call(_resolve, timeout=10.0)

    def _mcp_prompts_list(self, params: Any, document_url: str | None = None) -> Any:
        doc_type = self._prompt_doc_type(document_url)
        prompts = [{"name": topic_id, "description": summary} for topic_id, summary in list_topic_entries(doc_type, include_mcp=True)]
        return {"prompts": prompts}

    def _mcp_prompts_get(self, params: Any, document_url: str | None = None) -> Any:
        if not isinstance(params, dict):
            params = {}
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("prompts/get requires params.name")
        doc_type = self._prompt_doc_type(document_url)
        text = get_section(name, doc_type, include_mcp=True)
        if text is None:
            known = ", ".join(list_topics(doc_type, include_mcp=True))
            raise ValueError(f"Unknown prompt {name!r}; known prompts: {known}")
        canonical = cast("str", normalize_topic(name, doc_type, include_mcp=True))
        summary_by_id = dict(list_topic_entries(doc_type, include_mcp=True))
        return {
            "description": summary_by_id[canonical],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }

    def _mcp_tools_call(self, params: Any, document_url: str | None = None, req_id: Any = None, session: Any = None, *, cancel: SendCancellation) -> Any:
        call_params = wire_types.CallToolRequestParams.from_params(params)
        tool_name = call_params.name
        arguments = dict(call_params.arguments)

        tool = self.tool_registry.get(tool_name)
        document_url = _extract_document_url(tool, arguments, document_url)

        # tool_find is advertised only in direct_discovery mode, so calling it by name is refused in the other modes.
        mode = self._tool_exposure_mode()
        if tool_name == "tool_find" and mode != "direct_discovery":
            return _mcp_unknown_tool_result("Tool 'tool_find' is only available when mcp.tool_exposure_mode is 'direct_discovery'.")

        if tool:
            tier = getattr(tool, "tier", "core")
            exclude_tiers = _exclude_tiers(mode, listing=False)
            if tier in exclude_tiers:
                return _mcp_unknown_tool_result(f"Tool '{tool_name}' is not available in the current exposure mode.")

        log.debug("*** tools/call: %s, event_bus=%s ***", tool_name, self.event_bus)
        event_bus = self.event_bus
        if event_bus is not None:
            event_bus.emit("mcp:request", tool=tool_name, args=arguments, method="tools/call", req_id=req_id)

        try:
            res = self._run_tool(tool_name, arguments, document_url=document_url, req_id=req_id, session=session, cancel=cancel)
        except (document_mutation_gate.BusyError, TimeoutError):
            # We map TimeoutError to 504, not a tool error, because only MainThread/gate timeouts reach here; ToolBase.execute_safe already turns a tool's own exceptions (including TimeoutError) into error dicts.
            raise
        except SendCancelled:
            res = user_stopped_payload("Stopped by user")
        except Exception as e:
            # A tool failure is an MCP tool result (isError), not JSON-RPC INTERNAL_ERROR:
            # clients treat HTTP 500 as transient and retry (Hermes retried apply_style
            # about 150 times in 0.5 s). BusyError and TimeoutError are re-raised above
            # and map to 429 and 504.
            log.exception("MCP tool %s raised unexpectedly", tool_name)
            code = getattr(e, "code", None) or "TOOL_EXECUTION_ERROR"
            if code == "INTERNAL_ERROR":
                code = "TOOL_EXECUTION_ERROR"
            res = make_tool_error(resolve_exception_message(e), code=code, tool_name=tool_name, error_type=type(e).__name__)

        if event_bus is not None:
            snippet = str(res)[:100] if res else ""
            event_bus.emit("mcp:result", tool=tool_name, result_snippet=snippet, args=arguments, req_id=req_id)

        # A tool may return an image: {"_mcp_image": {"data": <b64>, "mimeType": ...}} ->
        # emit a native MCP image content block (image_get) instead of base64-as-text.
        is_error = isinstance(res, dict) and res.get("status") == "error"
        img = res.get("_mcp_image") if isinstance(res, dict) else None
        if isinstance(img, dict) and img.get("data"):
            return wire_types.call_tool_result_image(img["data"], img.get("mimeType", "image/png"), is_error=is_error)
        return wire_types.call_tool_result(json.dumps(res, ensure_ascii=False, default=str), is_error=is_error)

    # ── JSON-RPC processing ──────────────────────────────────────────

    def _process_jsonrpc(self, msg: Any, document_url: str | None = None, session: Any = None) -> Any:
        """Process a JSON-RPC message.

        Returns (http_status, response_dict) or None for notifications (no ``id``).
        """
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return (400, wire_types.jsonrpc_failure(_echoable_jsonrpc_id(msg), wire_types.INVALID_REQUEST, "Invalid JSON-RPC 2.0 request"))

        # Reject lone surrogates anywhere in the JSON-RPC message before dispatch (matching the stdio bridge).
        surrogate_err = lone_surrogate_error(msg, subject="JSON-RPC request")
        if surrogate_err is not None:
            if wire_types.is_jsonrpc_notification(msg):
                return None
            raw_id = _echoable_jsonrpc_id(msg)
            safe_id = None if lone_surrogate_error(raw_id) is not None else raw_id
            return (400, wire_types.jsonrpc_failure(safe_id, wire_types.INVALID_PARAMS, surrogate_err))

        # Handle cancellation notifications globally.
        # Key cancellations by (session, requestId). An id alone lets one
        # client cancel another client's request that reused the same id.
        if msg.get("method") == "notifications/cancelled":
            params = msg.get("params")
            req_id_to_cancel = params.get("requestId") if isinstance(params, dict) else None
            if isinstance(req_id_to_cancel, (str, int)) and not isinstance(req_id_to_cancel, bool):
                cancel_target = (session, req_id_to_cancel)
                with self._requests_lock:
                    scopes = list(self._request_scopes.get(cancel_target, []))
                for scope in scopes:
                    scope.cancel()

        # Notifications must not receive a JSON-RPC response (HTTP 202, empty body).
        if wire_types.is_jsonrpc_notification(msg):
            return None

        parsed = wire_types.parse_jsonrpc_request(msg)
        if parsed is None:
            return (400, wire_types.jsonrpc_failure(_echoable_jsonrpc_id(msg), wire_types.INVALID_REQUEST, "Invalid JSON-RPC 2.0 request"))

        method = parsed.method
        params = parsed.params
        req_id = parsed.req_id

        log.debug(f"*** MCP INCOMING METHOD: {method} (id={req_id}) ***")

        # tools/list, tools/call, prompts/list, and prompts/get take document_url. A mixed dict is
        # an unknown callable to mypy, so only the one-argument methods live here.
        one_arg: dict[str, Callable[[Any], Any]] = {
            "initialize": self._mcp_initialize,
            "ping": self._mcp_ping,
            "resources/list": self._mcp_resources_list,
        }
        if method not in one_arg and method not in ("tools/list", "tools/call", "prompts/list", "prompts/get"):
            return (400, wire_types.jsonrpc_failure(req_id, wire_types.METHOD_NOT_FOUND, "Unknown method: %s" % method))

        try:
            if method == "tools/list":
                result = self._mcp_tools_list(params, document_url=document_url)
            elif method == "prompts/list":
                result = self._mcp_prompts_list(params, document_url=document_url)
            elif method == "prompts/get":
                result = self._mcp_prompts_get(params, document_url=document_url)
            elif method == "tools/call":
                cancel_key = (session, req_id) if req_id is not None else None
                scope = SendCancellation()
                if cancel_key is not None:
                    with self._requests_lock:
                        self._request_scopes.setdefault(cancel_key, []).append(scope)
                try:
                    result = self._mcp_tools_call(params, document_url=document_url, req_id=req_id, session=session, cancel=scope)
                finally:
                    if cancel_key is not None:
                        with self._requests_lock:
                            bucket = self._request_scopes.get(cancel_key)
                            if bucket is not None:
                                try:
                                    bucket.remove(scope)
                                except ValueError:
                                    pass
                                if not bucket:
                                    self._request_scopes.pop(cancel_key, None)
            else:
                result = one_arg[method](params)
            if log.isEnabledFor(logging.DEBUG):
                preview = str(result)
                cap = 2000 if (isinstance(result, dict) and result.get("isError")) else 100
                log.debug("*** MCP RESULT: %s ***", preview[:cap])
            if result is None:
                return (500, wire_types.jsonrpc_failure(req_id, wire_types.INTERNAL_ERROR, "No result from MCP handler"))
            return (200, wire_types.jsonrpc_success(req_id, result))
        except ValueError as e:
            return (400, wire_types.jsonrpc_failure(req_id, wire_types.INVALID_PARAMS, str(e)))
        except document_mutation_gate.BusyError as e:
            log.warning("MCP %s: busy (%s)", method, e)
            return (429, wire_types.jsonrpc_failure(req_id, wire_types.SERVER_BUSY, str(e), {"retryable": True}))
        except TimeoutError as e:
            log.exception("MCP %s timeout", method)
            return (504, wire_types.jsonrpc_failure(req_id, wire_types.EXECUTION_TIMEOUT, str(e)))
        except Exception as e:
            log.exception("MCP %s error", method)
            return (500, wire_types.jsonrpc_failure(req_id, wire_types.INTERNAL_ERROR, str(e), data=format_error_payload(e)))

    # ── Tool execution ───────────────────────────────────────────────

    def _run_tool(
        self,
        tool_name: str,
        arguments: Any,
        *,
        document_url: str | None = None,
        req_id: Any = None,
        session: Any = None,
        cancel: SendCancellation,
    ) -> Any:
        with _permit():
            prepared = self.queue_executor.call(
                self._prepare_mcp_execution,
                tool_name,
                arguments,
                document_url,
                req_id,
                timeout=10.0,
                bound_scope=cancel,
                cancel=cancel,
                session=session,
            )
        if not isinstance(prepared, _PreparedMcpCall):
            return prepared

        gate = (
            document_mutation_gate.document_mutation_gate(prepared.doc_key, cancel=cancel)
            if prepared.needs_gate
            else contextlib.nullcontext()
        )
        with gate:
            if prepared.is_async:
                return self._invoke_prepared_mcp_tool(prepared, tool_name, arguments)
            with _permit():
                # HTTP worker threads carry no send contextvar, so bind the request scope
                # explicitly; otherwise notifications/cancelled cannot wake this waiter.
                return self.queue_executor.call(
                    self._invoke_prepared_mcp_tool,
                    prepared,
                    tool_name,
                    arguments,
                    timeout=_PROCESS_TIMEOUT,
                    bound_scope=cancel,
                )

    def _add_other_open_doc_schemas(self, schemas: list[dict[str, Any]], active_doc_type: str | None, exclude_tiers: Any) -> list[dict[str, Any]]:
        """Append tools for the other open document types, active type first.

        Main-thread only (touches UNO). open_documents already skips a bad
        component. A failure here propagates so tools/list does not omit a family.
        """
        by_type = self.services.document.open_documents_by_type()
        if not isinstance(by_type, dict):
            return schemas
        others = {k: v for k, v in by_type.items() if k != active_doc_type}
        if not others:
            return schemas

        seen = {sch.get("name") for sch in schemas}
        for other_type, other_doc in others.items():
            # A get_schemas failure propagates: skipping the type would drop that tool family from tools/list.
            extra = self.tool_registry.get_schemas("mcp", doc_type=other_type, uno_services_supported=uno_services_for_document(other_doc, other_type), exclude_tiers=exclude_tiers)
            for sch in extra:
                name = sch.get("name")
                if name and name not in seen:
                    seen.add(name)
                    schemas.append(sch)
        log.debug("tools/list also covers open types %s (active: %s)", ", ".join(sorted(others)), active_doc_type)
        return schemas

    def _prepare_mcp_execution(self, tool_name: str, arguments: Any, document_url: str | None = None, req_id: Any = None, *, cancel: SendCancellation, session: Any = None) -> Any:
        """Main-thread only: unknown-tool check, document resolve, ToolContext, precomputed echo.

        Returns ``_PreparedMcpCall`` or a structured error dict.

        Callers pass the scope captured on the worker. This method does not read the main thread's send contextvar or the request-scope map.
        """
        tool = self.tool_registry.get(tool_name)
        if tool is None:
            return {"status": "error", "code": "UNKNOWN_TOOL", "message": "No tool named '%s'. Check tools/list for the exact name (tools are filtered by the open document's type)." % tool_name}

        doc = None
        doc_type = "writer"
        # resolve_document_by_url returns (None, None) when nothing matches.
        # An exception is a disposed document or a real failure and propagates with its message.
        doc_svc = self.services.document
        if document_url:
            doc, doc_type = doc_svc.resolve_document_by_url(document_url)
        else:
            doc = _real_active_document(doc_svc)
            if doc:
                doc_type = doc_svc.detect_doc_type(doc)

        if doc is None and document_url:
            return {"status": "error", "code": "DOCUMENT_NOT_FOUND", "message": ("No open document matches document_url '%s'. Call document_list_open and retry with one of the returned url or uid values." % document_url), "details": {"document_url": document_url}}
        if doc is None and getattr(tool, "requires_document", True):
            # Without document_url, resolve among open documents instead of denying when focus is elsewhere.
            # Count DOCUMENTS, not types: with two Writer documents open and neither active,
            # a per-type view has one entry and would silently pick the first -- possibly the
            # wrong petition. Only a single open document is unambiguous.
            # open_documents returns [] when desktop enumeration fails, so no try is needed here.
            open_docs = doc_svc.open_documents()
            if not isinstance(open_docs, list):
                open_docs = []  # stubbed/unavailable service -> behave as before
            if len(open_docs) == 1:
                doc = open_docs[0]
                doc_type = doc_svc.detect_doc_type(doc)
                log.debug("no active document; falling back to the single open %s document", doc_type)
            elif open_docs:
                return {
                    "status": "error",
                    "code": "NO_ACTIVE_DOCUMENT",
                    "message": ("No document is active in LibreOffice (its window may not have focus), but %d are open: %s. Call document_list_open and pass document_url (url or uid) to say which one you mean." % (len(open_docs), ", ".join(_doc_titles(open_docs)))),
                }
            else:
                return {"status": "error", "code": "NO_DOCUMENT_OPEN", "message": ("No document open in LibreOffice. Ask the user to open or create a document; document_list_open works in this state to check what is open.")}

        ctx = uno_context.get_ctx()
        uno_services = uno_services_for_document(doc, doc_type)
        active_page_idx = None
        if doc_type in ("draw", "impress"):
            # get_active_page_index returns 0 for a missing page and re-raises disposal.
            # DrawBridge raises RuntimeError when the document has no page container; that propagates.
            from plugin.draw.bridge import DrawBridge

            active_page_idx = DrawBridge(doc).get_active_page_index()

        # MagicMock tools (and any non-bool is_async result) are not async. A
        # non-numeric timeout is not a positive timeout: comparing MagicMock
        # to int raises TypeError and aborts preparation before ToolContext.
        is_async = _is_long_running(tool)
        timeout = getattr(tool, "timeout", None)
        if is_async and timeout is not None and not (isinstance(timeout, (int, float)) and timeout > 0):
            return {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "Async tools must declare a positive timeout to run off-thread."}

        context = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=self.services, caller="mcp", active_page_index=active_page_idx, uno_services_supported=uno_services, send_cancellation=cancel)
        return _PreparedMcpCall(tool=tool, context=context, doc=doc, doc_key=_resolve_mcp_doc_key(document_url, doc), needs_gate=tool.requires_document_lock(arguments), echo=_document_echo_payload(doc), is_async=is_async)

    def _invoke_prepared_mcp_tool(self, prepared: _PreparedMcpCall, tool_name: str, arguments: Any) -> Any:
        """Registry execute + elapsed/echo. Caller holds the mutation gate when the tool needs it.

        ``prepared.echo`` must already be computed on the main thread.
        Client ``bypass_thread_guard`` is dropped and the keyword is not passed,
        so ``ToolRegistry.execute`` keeps ``execute_safe``. Do not call ``tool.execute``.
        A latched Stop is refused here so the fast path and the long-running path share one pre-execute check.
        """
        scope = prepared.context.send_cancellation
        if is_cancelled(scope):
            # Fast and slow tool paths both honor send_cancellation before execute.
            return user_stopped_payload("Stopped by user")
        # Security: keyword-only bypass flag must never come from a client
        safe_args = {k: v for k, v in arguments.items() if k != "bypass_thread_guard"}
        t0 = time.perf_counter()

        actual_name = getattr(prepared.tool, "name", None) or tool_name
        result = self.tool_registry.execute(actual_name, prepared.context, **safe_args)

        elapsed = time.perf_counter() - t0
        if isinstance(result, dict):
            result["_elapsed_ms"] = round(elapsed * 1000, 1)
            if prepared.echo and "document" not in result:
                result["document"] = prepared.echo
        return result

    # ── Debug helpers ────────────────────────────────────────────────

    def _debug_call_tool(self, tool_name: str, arguments: Any, document_url: str | None = None) -> Any:
        if not tool_name:
            return {"error": "Missing 'tool' parameter"}
        if not isinstance(arguments, dict):
            return {"error": "'args' must be a dictionary"}

        args_copy = dict(arguments)
        tool = self.tool_registry.get(tool_name)
        try:
            document_url = _extract_document_url(tool, args_copy, document_url)
        except ValueError as exc:
            return {"error": str(exc)}

        return self._run_tool(tool_name, args_copy, document_url=document_url, cancel=SendCancellation())

    def _debug_trigger(self, command: str) -> Any:
        if command == "settings":
            from plugin.chatbot.dialog_views import settings_box

            ctx = uno_context.get_ctx()
            self.queue_executor.call(settings_box, ctx, timeout=120.0)
            return "Settings dialog shown"
        return {"triggered": command, "note": "Use menu for UI commands"}

    def _debug_services(self) -> Any:
        if not self.services:
            return []
        return self.services.names()

    def _debug_config(self, key: Any, value: Any) -> Any:
        from plugin.framework.config import get_config, get_config_dict, save

        if key is None:
            return get_config_dict()
        if value == _NO_SET:
            return {key: get_config(key)}
        save({key: value})
        return {key: value, "persisted": True}

    # ── Helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _mcp_session_headers(handler: Any) -> None:
        mcp_session.send_mcp_response_headers(handler, session_id=mcp_session.current_session_id())

    def _send_empty(self, handler: Any, status: int) -> None:
        """Send an empty response via an HTTP handler."""
        write_http_empty(handler, status, extra_headers=self._mcp_session_headers)

    def _send_json(self, handler: Any, status: int, data: Any) -> None:
        """Send a JSON response via an HTTP handler."""
        write_http_json(handler, status, data, extra_headers=self._mcp_session_headers)
