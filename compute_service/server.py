# WriterAgent - Python Compute Service Server
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lightweight HTTP server for sandboxed Python execution using standard wsgiref."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from functools import partial
import hmac
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping
    from compute_service.formula_mirror import GeometricSessionManager

# Ensure repo root is on sys.path to resolve plugin.* / compute_service imports
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from compute_service import __version__
from compute_service import error_codes as ec
from compute_service.config import (
    DEFAULT_SETTINGS,
    FILE_PATH_DENIED_MESSAGE,
    ComputeSettings,
    ConfigError,
    clamp_timeout_ms,
    load_settings,
    ocr_path_is_allowed,
)
from compute_service.wsgi_server import (
    HTTP_DRAIN_SEC,
    REQUEST_READ_TIMEOUT_SEC,
    REQUEST_WRITE_TIMEOUT_SEC,
    WSGIDualStackServer,
    admission_permits,
    listener_thread_count,
    request_conn,
    results_poll_permits,
)
from plugin.framework.child_runtime import Deadline
from plugin.framework.http_server import parse_content_length
from compute_service.json_forward import (
    CellsResultsRequest,
    CellsSyncRequest,
    ExecuteRequestError,
    ExecuteRequestParts,
    SetCell,
    VisionRequestParts,
    check_req_id,
    dumps_cells_results,
    dumps_response,
    is_multipart_content_type,
    parse_cells_results,
    parse_cells_sync,
    parse_execute_request,
    parse_multipart_vision,
    reject_json_constant,
    validate_session_id,
)
from plugin.vision.vision_common import HELPER_NAMES

log = logging.getLogger("compute_service")


def _formula_pool():
    """Return ``compute_service.formula_pool``, imported on first use.

    The pool stack loads lazily (see ``create_wsgi_app``); every formula-pool
    access goes through this helper so the import and that rule live once.
    """
    from compute_service import formula_pool

    return formula_pool


def _vision():
    """Return ``compute_service.vision``, imported on first use like ``_formula_pool``."""
    from compute_service import vision

    return vision


def _formula_mirror():
    """Return ``compute_service.formula_mirror``, imported on first use like ``_formula_pool``."""
    from compute_service import formula_mirror

    return formula_mirror


def _accept_clock(accept_time: float | None) -> float:
    """Accept monotonic timestamp from the listener, or now when missing."""
    if accept_time is not None:
        return accept_time
    return time.monotonic()


def setup_logging(level_name: str = "INFO") -> None:
    """Configure standard logging format and level for the compute service."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", force=True)
    log.setLevel(level)


def check_dependencies(pool: Any) -> None:
    """Verify required dependencies are importable in worker; exit if missing."""
    ok, err = pool.check_dependencies()
    if not ok:
        print(err or "Error: Required dependencies are not installed in the worker Python environment.\nPlease start the server using './compute_service/start.sh' or activate the correct virtual environment.", file=sys.stderr)
        _formula_pool().shutdown_formula_pool()
        sys.exit(1)


# =============================================================================
# Response & Error Helpers
# =============================================================================


def _inject_req_id(body: dict[str, Any], req_id: Any) -> dict[str, Any]:
    """Attach correlation id to response body dict if present."""
    if req_id is not None:
        body["id"] = req_id
    return body


def _start_raw_json(start_response: Any, status: str, body: bytes, *, extra_headers: list[tuple[str, str]] | None = None) -> list[bytes]:
    """Send already-encoded JSON bytes (worker result_json) without re-dumps."""
    headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
    if extra_headers:
        headers.extend(extra_headers)
    start_response(status, headers)
    return [body]


def _start_json(start_response: Any, status: str, payload: Mapping[str, Any], *, extra_headers: list[tuple[str, str]] | None = None) -> list[bytes]:
    """Serialize and send a JSON payload mapping."""
    return _start_raw_json(start_response, status, dumps_response(payload), extra_headers=extra_headers)


def _error(start_response: Any, code: str, msg: str, req_id: Any = None, *, extra_headers: list[tuple[str, str]] | None = None) -> list[bytes]:
    """Send a coded JSON error; HTTP status comes from ``error_codes.HTTP_STATUS``."""
    status = ec.HTTP_STATUS[code]
    payload: dict[str, Any] = {"status": "error", "error": msg, "code": code}
    return _start_json(start_response, status, _inject_req_id(payload, req_id), extra_headers=extra_headers)


def _request_error(start_response: Any, exc: ExecuteRequestError, req_id: Any) -> list[bytes]:
    err_code = exc.code if exc.code is not None else ec.BAD_REQUEST_BODY
    return _error(start_response, err_code, str(exc), req_id=req_id)


def _infrastructure_status(payload: dict[str, Any]) -> str | None:
    """Map a worker payload to an HTTP status, or None to keep 200.

    503 is only the miss-and-retry set. A crash, an empty frame, or a
    dict-shaped worker fault (``WORKER_EXECUTION_ERROR``,
    ``VISION_WORKER_ERROR``) is 500. Bad vision input and a denied OCR
    path are 400. OCR disabled or a missing OCR backend module is 501.
    Raw ``result_json`` never reaches this map.
    """
    if payload.get("status") != "error":
        return None
    code = payload.get("code")
    if not isinstance(code, str):
        return None
    status = ec.HTTP_STATUS.get(code)
    return None if status == "200 OK" else status


def _send_execution_result(start_response: Any, result_payload: Any, req_id: Any, *, error_status: str = "200 OK") -> list[bytes]:
    """Send worker result (raw JSON bytes, pool error status, or serialized dict).

    Eval errors stay HTTP 200 so the sheet shows them. Pass *error_status*
    when an unmapped ``status: error`` is a server fault (session reset).
    Mapped codes, including 413, come from ``error_codes.HTTP_STATUS``.
    Every ``_start_json`` path shares one encode guard. Raw ``result_json``
    bytes are already encoded and stay outside it. Non-empty bytes are
    always 200. Empty bytes are ``EMPTY_RESPONSE`` at 500: they are falsy
    and would fall through into ``json.dumps`` of a dict that still held them.
    *error_status* applies only to a dict with no ``result_json``.
    ``reset_session`` does not return ``result_json``, so its 500 override
    is not skipped. A formula ``WORKER_EXECUTION_ERROR`` is inside those
    bytes on purpose; re-statusing them would hide the cell text behind #N/A.
    """
    if isinstance(result_payload, dict):
        raw_out = result_payload.get("result_json")
        if isinstance(raw_out, (bytes, bytearray)):
            if raw_out:
                return _start_raw_json(start_response, "200 OK", bytes(raw_out))
            # Empty bytes are falsy. An empty frame is EMPTY_RESPONSE, not a second encode.
            return _error(start_response, ec.EMPTY_RESPONSE, "Worker returned an empty result.", req_id=req_id)
        # Internal signal for the mirror runner; HTTP responses only expose session_reset.
        result_payload.pop("namespace_created", None)
        infra = _infrastructure_status(result_payload)
        _inject_req_id(result_payload, req_id)
        if infra is not None:
            http_status = infra
        elif result_payload.get("status") == "error" and error_status != "200 OK":
            http_status = error_status
        else:
            http_status = "200 OK"
    else:
        http_status = "200 OK"

    try:
        return _start_json(start_response, http_status, result_payload)
    except (TypeError, ValueError) as e:
        return _error(start_response, ec.INTERNAL_ERROR, f"JSON encode failed: {e}")


ExecuteFn = Callable[..., dict[str, Any]]
ResetFn = Callable[..., dict[str, Any]]

# =============================================================================
# Request Parsing & Validation Helpers
# =============================================================================


def _drain_body_before_error(environ: dict[str, Any], max_bytes: int = 1024 * 1024) -> None:
    """Read the unread request body before an error reply so the client does not get a TCP RST.

    Reads stop after one second (each read's socket timeout is the time left,
    and the previous timeout is put back) or *max_bytes*. When the declared body
    is not fully consumed (chunked, a bad length, the cap, EOF or a timeout)
    the connection is marked to close so leftover bytes never parse as the next
    request.
    """
    rc = request_conn(environ)
    if _transfer_encoding_is_chunked(environ):
        rc.close_connection = True
        return
    # Already buffered: reading Content-Length again would eat the next request.
    if rc.raw_body is not None:
        return
    length = parse_content_length(environ.get("CONTENT_LENGTH") or "0")
    if length is None:
        rc.close_connection = True
        return
    stream = environ.get("wsgi.input")
    cap = min(length, max_bytes)
    done = 0
    if cap > 0 and stream is not None:
        conn = rc.connection
        saved: float | None = None
        try:
            saved = conn.gettimeout() if conn is not None else None
        except OSError:
            conn = None  # A timeout that cannot be read cannot be restored, so it is left alone.
        read = getattr(stream, "read1", None) or stream.read
        deadline = time.monotonic() + min(1.0, REQUEST_READ_TIMEOUT_SEC)
        try:
            while done < cap and (budget := deadline - time.monotonic()) > 0:
                if conn is not None:
                    conn.settimeout(max(0.1, budget))
                chunk = read(min(64 * 1024, cap - done))
                if not chunk:
                    break
                done += len(chunk)
        except OSError:
            pass
        finally:
            if conn is not None:
                try:
                    conn.settimeout(saved)
                except OSError:
                    pass
    if done < length:
        rc.close_connection = True


def _has_declared_body(environ: dict[str, Any]) -> bool:
    """True when client declared a non-empty request body or chunked encoding."""
    if _transfer_encoding_is_chunked(environ):
        return True
    raw_len = environ.get("CONTENT_LENGTH")
    if raw_len:
        parsed = parse_content_length(raw_len)
        return parsed is None or parsed > 0
    return False


def _close_if_unread_body(environ: dict[str, Any]) -> None:
    """Flag the connection to close when a declared body is left unread.

    Any unread request bytes left in the socket buffer would otherwise be
    parsed as the start of the next HTTP request on a persistent connection.
    Marking the connection to close ensures the socket is torn down instead.
    """
    if _has_declared_body(environ):
        request_conn(environ).close_connection = True


def _set_write_deadline(environ: dict[str, Any]) -> None:
    """Set a bounded socket write deadline once the body is buffered.

    The handler sets a read timeout so a client that accepts and then sends
    nothing cannot hold a worker thread indefinitely. Once the request body
    is buffered, reset that socket timeout to a bounded write deadline
    (REQUEST_WRITE_TIMEOUT_SEC) so that in-progress execution is not prematurely
    aborted while preparing to stream or complete the calculation.
    """
    conn = request_conn(environ).connection
    if conn is not None:
        try:
            conn.settimeout(REQUEST_WRITE_TIMEOUT_SEC)
        except OSError:
            pass


def _validate_source_text(raw: Any, *, limit: int, label: str, required: bool, max_bytes: int | None = None) -> str | None:
    """Validate and return text from part, or raise ExecuteRequestError.

    Character length is checked after UTF-8 decode. *max_bytes* rejects a
    part before that decode; the HTTP body cap is the right bound.
    """
    if isinstance(raw, (bytes, bytearray)):
        if max_bytes is not None and len(raw) > max_bytes:
            raise ExecuteRequestError(f"{label} exceeds max body size ({max_bytes} bytes).", code=ec.CODE_TOO_LARGE)
        if len(raw) == 0:
            text: str | None = None
        else:
            try:
                text = bytes(raw).decode("utf-8")
            except UnicodeDecodeError:
                raise ExecuteRequestError(f"Invalid UTF-8 in {label} part.")
    elif isinstance(raw, str):
        text = raw
    elif raw is None:
        text = None
    else:
        raise ExecuteRequestError(f"{label} must be text.")

    if text is None or text == "":
        if required:
            raise ExecuteRequestError(f"Missing '{label}' string parameter.")
        return None
    if len(text) > limit:
        raise ExecuteRequestError(f"{label} exceeds max_code_chars ({limit}).", code=ec.CODE_TOO_LARGE)
    return text


def _transfer_encoding_is_chunked(environ: dict[str, Any]) -> bool:
    """True when the client asked for a chunked body.

    This server speaks HTTP/1.1 and still reads ``Content-Length``. A chunked
    body is not decoded. A missing length is not ``{}``: a chunked reset would
    otherwise succeed and ignore the body.
    """
    raw = environ.get("HTTP_TRANSFER_ENCODING")
    if not isinstance(raw, str):
        return False
    return "chunked" in raw.lower()


def _reject_chunked(environ: dict[str, Any], start_response: Any) -> list[bytes] | None:
    """400 when the body is chunked. ``None`` when the request may continue."""
    if not _transfer_encoding_is_chunked(environ):
        return None
    request_conn(environ).close_connection = True
    return _error(start_response, ec.BAD_FRAMING, "Chunked transfer encoding is not supported")


def _read_request_body(environ: dict[str, Any], settings: ComputeSettings, start_response: Any) -> tuple[bytes | None, list[bytes] | None]:
    """Read a bounded POST body with total read deadline enforcement. Returns ``(body, None)`` or ``(None, error_body)``.

    Shared with plugin.mcp_server.server.read_json_body: chunked transfer is 400 and
    unread, a bad Content-Length is 400, declared length above
    settings.max_body_bytes is 413. This reader also requires a positive
    Content-Length and stops REQUEST_READ_TIMEOUT_SEC after the read began,
    not after accept: a request can wait longer than that for a listener.
    """
    rc = request_conn(environ)
    cached = rc.raw_body
    if cached is not None:
        return cached, None
    chunked = _reject_chunked(environ, start_response)
    if chunked is not None:
        return None, chunked
    raw_len = environ.get("CONTENT_LENGTH")
    if raw_len is None or raw_len == "":
        rc.close_connection = True
        return None, _error(start_response, ec.BAD_FRAMING, "Missing Content-Length")
    content_length = parse_content_length(raw_len)
    if content_length is None or content_length <= 0:
        rc.close_connection = True
        return None, _error(start_response, ec.BAD_FRAMING, "Invalid Content-Length")
    if content_length > settings.max_body_bytes:
        _drain_body_before_error(environ, max_bytes=64 * 1024)
        rc.close_connection = True
        return None, _error(start_response, ec.PAYLOAD_TOO_LARGE, "Request body too large")

    wsgi_input = environ.get("wsgi.input")
    if wsgi_input is None:
        rc.close_connection = True
        return None, _error(start_response, ec.INTERNAL_ERROR, "Missing wsgi.input stream")

    def fail(code: str, msg: str) -> tuple[None, list[bytes]]:
        rc.close_connection = True
        _set_write_deadline(environ)
        return None, _error(start_response, code, msg)

    conn = rc.connection
    read_deadline = time.monotonic() + REQUEST_READ_TIMEOUT_SEC

    chunks: list[bytes] = []
    bytes_read = 0
    buf_size = 64 * 1024
    # read() can loop many recv()s under one timeout, so a slow drip outlives
    # the deadline. read1() is one raw read; the timeout is then the time left.
    read1 = getattr(wsgi_input, "read1", None)

    try:
        while bytes_read < content_length:
            now = time.monotonic()
            if now >= read_deadline:
                return fail(ec.READ_TIMEOUT, "Request read timeout")
            remaining_time = read_deadline - now
            if conn is not None:
                try:
                    conn.settimeout(max(0.1, remaining_time))
                except OSError:
                    # If the deadline cannot be armed, stop. The next read would
                    # keep the previous socket timeout.
                    log.debug("failed to arm body-read deadline", exc_info=True)
                    return fail(ec.READ_TIMEOUT, "Request read timeout")

            to_read = min(buf_size, content_length - bytes_read)
            raw_chunk: Any = read1(to_read) if callable(read1) else wsgi_input.read(to_read)
            if not isinstance(raw_chunk, (bytes, bytearray)) or not raw_chunk:
                break
            chunk = bytes(raw_chunk)
            chunks.append(chunk)
            bytes_read += len(chunk)
    except TimeoutError:
        return fail(ec.READ_TIMEOUT, "Request read timeout")
    except OSError as e:
        log.warning("Socket read error during body ingress: %s", e)
        return fail(ec.BAD_FRAMING, "Connection error reading request body")

    _set_write_deadline(environ)
    if bytes_read != content_length:
        rc.close_connection = True
        return None, _error(start_response, ec.BAD_FRAMING, "Request body truncated")

    body = b"".join(chunks)
    # Admission reads the body before the permit wait. The handler must not
    # read the socket again: on a keep-alive connection that would consume
    # the next request.
    rc.raw_body = body
    return body, None


def _read_request_json(environ: dict[str, Any], settings: ComputeSettings, start_response: Any) -> tuple[dict[str, Any] | None, list[bytes] | None]:
    """Read request body and parse as top-level JSON dict."""
    body, err_resp = _read_request_body(environ, settings, start_response)
    if err_resp is not None:
        return None, err_resp
    assert body is not None

    try:
        data = json.loads(body.decode("utf-8"), parse_constant=reject_json_constant)
    except Exception:
        return None, _error(start_response, ec.BAD_REQUEST_BODY, "Invalid JSON")

    if not isinstance(data, dict):
        return None, _error(start_response, ec.BAD_REQUEST_BODY, "JSON body must be an object")

    # The id is echoed on every reply, so it must be a finite scalar before it is cached.
    req_id = data.get("id")
    try:
        check_req_id(req_id)
    except ExecuteRequestError:
        return None, _error(start_response, ec.BAD_REQUEST_BODY, "Invalid JSON")

    return data, None


def _read_optional_request_json(environ: dict[str, Any], settings: ComputeSettings, start_response: Any) -> tuple[dict[str, Any] | None, list[bytes] | None]:
    """Parse an optional POST JSON object. Missing or empty body is ``{}``.

    ``/v1/session/reset`` allows an empty body (correlation ``id`` only).
    A missing or zero ``Content-Length`` is that empty body. Chunked
    transfer encoding is 400 here, same as ``/v1/execute`` and ``/v1/vision``.
    """
    chunked = _reject_chunked(environ, start_response)
    if chunked is not None:
        return None, chunked
    raw_len = environ.get("CONTENT_LENGTH")
    if not raw_len:
        return {}, None
    if parse_content_length(raw_len) == 0:
        return {}, None
    return _read_request_json(environ, settings, start_response)


def authenticate_request(environ: dict[str, Any], settings: ComputeSettings) -> str | None:
    """Validate Authorization when an API key is configured.

    Returns the error reason string on failure, or None on success.
    """
    if not settings.auth_required:
        return None

    raw = environ.get("HTTP_AUTHORIZATION")
    if not isinstance(raw, str) or not raw:
        return "missing"

    if len(raw) < 7 or raw[:7].lower() != "bearer ":
        return "malformed"

    provided = raw[7:]
    expected = settings.api_key
    try:
        provided_bytes = provided.encode("utf-8")
        expected_bytes = expected.encode("utf-8")
    except UnicodeEncodeError:
        return "invalid"
    if not hmac.compare_digest(provided_bytes, expected_bytes):
        return "invalid"
    return None


def _check_keyless_cors(environ: dict[str, Any], settings: ComputeSettings, start_response: Any) -> list[bytes] | None:
    """In keyless mode, reject cross-origin requests and non-loopback hosts to prevent CSRF/SSRF."""
    if settings.auth_required:
        return None

    if environ.get("HTTP_ORIGIN"):
        _close_if_unread_body(environ)
        return _error(start_response, ec.CROSS_ORIGIN_REFUSED, "Cross-origin requests are forbidden in keyless mode.")

    # HTTP/1.0 may omit Host. No Host is not a loopback Host, so keyless
    # mode still refuses it.
    raw_host_value = environ.get("HTTP_HOST")
    if not isinstance(raw_host_value, str) or not raw_host_value.strip():
        _close_if_unread_body(environ)
        return _error(start_response, ec.CROSS_ORIGIN_REFUSED, "Only loopback hosts are allowed in keyless mode.")
    raw_host = raw_host_value.lower()
    if raw_host.startswith("["):
        if raw_host == "[::1]":
            host = "[::1]"
        elif raw_host.startswith("[::1]:"):
            port = raw_host[len("[::1]:") :]
            host = "[::1]" if port.isascii() and port.isdigit() else ""
        else:
            host = ""
    else:
        host = raw_host.split(":")[0]

    if host not in ("localhost", "127.0.0.1", "[::1]"):
        _close_if_unread_body(environ)
        return _error(start_response, ec.CROSS_ORIGIN_REFUSED, "Only loopback hosts are allowed in keyless mode.")
    return None


# Fixed in code on purpose, not a setting: one warning per client IP and reason per interval.
_AUTH_WARN_INTERVAL_SEC = 60.0
_auth_warn_lock = threading.Lock()
_auth_warn_history: dict[tuple[str, str], float] = {}


def _log_auth_warning(remote_addr: str, reason: str) -> None:
    now = time.monotonic()
    should_warn = False
    with _auth_warn_lock:
        cutoff = now - _AUTH_WARN_INTERVAL_SEC
        expired = [k for k, t in _auth_warn_history.items() if t < cutoff]
        for k in expired:
            _auth_warn_history.pop(k, None)
        last_t = _auth_warn_history.get((remote_addr, reason))
        if last_t is None or (now - last_t) >= _AUTH_WARN_INTERVAL_SEC:
            _auth_warn_history[(remote_addr, reason)] = now
            should_warn = True
    if should_warn:
        log.warning("Authentication failed: remote_addr=%s reason=%s", remote_addr, reason)


def _authenticate_or_401(environ: dict[str, Any], settings: ComputeSettings, start_response: Any) -> list[bytes] | None:
    """Authenticate request; return 401 response on failure or None on success."""
    auth_err = authenticate_request(environ, settings)
    if auth_err is not None:
        remote_addr = str(environ.get("REMOTE_ADDR") or "")
        _log_auth_warning(remote_addr, auth_err)
        _drain_body_before_error(environ)
        return _error(start_response, ec.UNAUTHORIZED, "Unauthorized", extra_headers=[("WWW-Authenticate", "Bearer")])
    return _check_keyless_cors(environ, settings, start_response)


def _parse_session_id(environ: dict[str, Any]) -> str | None:
    """Extract and validate the session_id URL query parameter, if present."""
    query_string = environ.get("QUERY_STRING", "")
    query_params = urllib.parse.parse_qs(query_string, keep_blank_values=False)
    session_ids = query_params.get("session_id")
    if session_ids and session_ids[0].strip():
        return validate_session_id(session_ids[0])
    return None


def _require_session_id(environ: dict[str, Any], start_response: Any, req_id: Any) -> tuple[str | None, list[bytes] | None]:
    """Extract a required, non-reserved ``?session_id=`` query parameter or return a 400 error."""
    try:
        session_id = _parse_session_id(environ)
    except ExecuteRequestError as exc:
        return None, _request_error(start_response, exc, req_id)
    if not session_id:
        return None, _error(start_response, ec.BAD_REQUEST_BODY, "Missing 'session_id' URL query parameter (?session_id=...).", req_id=req_id)
    return session_id, None


# =============================================================================
# Route Handlers & WSGI Application Router
# =============================================================================


@dataclass
class _Admission:
    """Admitted request: its one deadline and the parsed body.

    ``deadline`` starts at the accept stamp (kept-alive resubmits are
    re-stamped; without one, now). The semaphore wait, the pool lease, and
    the child all spend this one clock.
    """

    deadline: Deadline
    parsed: Any = None
    req_id: Any = None


def _admission(environ: dict[str, Any], timeout_sec: float, parsed: Any, req_id: Any) -> _Admission:
    end = _accept_clock(request_conn(environ).accept_time) + timeout_sec
    return _Admission(deadline=Deadline.from_absolute(timeout_sec, end), parsed=parsed, req_id=req_id)


Parse = Callable[[bytes, str], Any]
Prepare = Callable[[dict[str, Any], ComputeSettings, Any, "_Route"], tuple[_Admission | None, list[bytes] | None]]
Handle = Callable[[dict[str, Any], Any, ComputeSettings, _Admission], list[bytes]]


@dataclass(frozen=True, slots=True)
class _Route:
    """One POST endpoint. ``_gated`` runs ``prepare`` before the permit and ``handle`` under it.

    ``default_timeout_sec`` sets the default admission wait. ``parse`` and the
    two error strings are read by ``_admit_parts`` (execute, vision).
    """

    prepare: Prepare
    handle: Handle
    default_timeout_sec: float
    parse: Parse | None = None
    multipart_error: str = ""
    other_error: str = ""
    busy_code: str = ec.WORKER_POOL_BUSY
    busy_message: str = "All compute workers are currently busy."
    use_poll_semaphore: bool = False


def _admit_parts(
    environ: dict[str, Any],
    settings: ComputeSettings,
    start_response: Any,
    route: _Route,
) -> tuple[_Admission | None, list[bytes] | None]:
    """Read and parse request body parts according to the route configuration."""
    raw_body, err_resp = _read_request_body(environ, settings, start_response)
    if err_resp is not None:
        return None, err_resp
    assert raw_body is not None

    assert route.parse is not None
    content_type = environ.get("CONTENT_TYPE") or ""
    try:
        parts = route.parse(raw_body, content_type)
    except ExecuteRequestError as exc:
        if exc.code is not None:
            return None, _error(start_response, exc.code, str(exc))
        err = route.multipart_error if is_multipart_content_type(content_type) else route.other_error
        return None, _error(start_response, ec.BAD_REQUEST_BODY, err)

    timeout_sec = float(
        clamp_timeout_ms(
            parts.timeout_ms,
            default=int(route.default_timeout_sec),
            maximum=settings.max_timeout_sec,
        )
    )
    return _admission(environ, timeout_sec, parts, parts.req_id), None


def _admit_cells(
    environ: dict[str, Any],
    settings: ComputeSettings,
    start_response: Any,
    route: _Route,
) -> tuple[_Admission | None, list[bytes] | None]:
    """Read and parse a JSON body for ``/v1/session/sync`` or ``/v1/session/results``."""
    raw_body, err_resp = _read_request_body(environ, settings, start_response)
    if err_resp is not None:
        return None, err_resp
    assert raw_body is not None

    assert route.parse is not None
    content_type = environ.get("CONTENT_TYPE") or ""
    try:
        parsed = route.parse(raw_body, content_type)
    except ExecuteRequestError as exc:
        return None, _request_error(start_response, exc, None)

    return _admission(environ, float(route.default_timeout_sec), parsed, parsed.req_id), None


def _admit_reset(
    environ: dict[str, Any],
    settings: ComputeSettings,
    start_response: Any,
    route: _Route,
) -> tuple[_Admission | None, list[bytes] | None]:
    """Admit and validate optional reset request body, returning an _Admission or error response.

    The row's parse fields do not apply here because session reset receives an
    optional JSON body.
    """
    data, err = _read_optional_request_json(environ, settings, start_response)
    if err is not None:
        return None, err
    assert data is not None
    return _admission(environ, float(route.default_timeout_sec), data, data.get("id")), None


def _admit_vision(
    environ: dict[str, Any],
    settings: ComputeSettings,
    start_response: Any,
    route: _Route,
) -> tuple[_Admission | None, list[bytes] | None]:
    """Admit vision request, returning 501 early if vision workers are disabled."""
    if settings.ocr_workers <= 0:
        _close_if_unread_body(environ)
        return None, _error(start_response, ec.VISION_SERVICE_DISABLED, "Vision / OCR service is not enabled on this instance (ocr_workers=0).")
    return _admit_parts(environ, settings, start_response, route)


class _PermitGate(Protocol):
    """Acquire/release surface shared by the production gate and test overrides."""

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool: ...
    def release(self) -> None: ...


class _ArrivalOrderSemaphore:
    """Hand permits to waiters in the order they called ``acquire``.

    ``threading.Semaphore`` lets a later caller take a permit while an earlier
    waiter is still blocked, so a storm can 503 a cell that arrived first.
    """

    def __init__(self, value: int = 1) -> None:
        if value < 0:
            raise ValueError("semaphore initial value must be >= 0")
        self._value: int = value
        self._cond: threading.Condition = threading.Condition()
        self._waiters: deque[object] = deque()

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if not blocking and timeout is not None:
            raise ValueError("can't specify timeout for non-blocking acquire")
        with self._cond:
            if self._value > 0 and not self._waiters:
                self._value -= 1
                return True
            if not blocking or timeout == 0:
                return False
            ticket = object()
            self._waiters.append(ticket)
            got = False
            deadline = None if timeout is None else time.monotonic() + timeout
            try:
                while True:
                    if self._waiters[0] is ticket and self._value > 0:
                        self._waiters.popleft()
                        self._value -= 1
                        got = True
                        if self._waiters and self._value > 0:
                            self._cond.notify_all()
                        return True
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            finally:
                if not got:
                    try:
                        self._waiters.remove(ticket)
                    except ValueError:
                        pass
                    if self._waiters and self._value > 0:
                        self._cond.notify_all()

    def release(self, n: int = 1) -> None:
        if n < 1:
            raise ValueError("n must be one or more")
        with self._cond:
            self._value += n
            self._cond.notify_all()


def _gated(
    environ: dict[str, Any],
    start_response: Any,
    settings: ComputeSettings,
    semaphore: _PermitGate,
    route: _Route,
) -> list[bytes]:
    """Execute route.handle guarded by auth, concurrency permit, try/finally, and 500 fallback.

    ``route.handle`` receives environ, the tracking ``start_response``, settings, and the admission record.
    A second call is illegal in wsgiref, so a failure after headers are sent is logged
    and returns an empty body instead of another status line.

    ``route.prepare`` runs after auth and before the permit. It reads the body
    and returns the admission record. An error response from ``route.prepare`` does
    not take a permit.
    """
    started = False

    def _start(status: str, headers: list[tuple[str, str]]) -> Any:
        nonlocal started
        started = True
        return start_response(status, headers)

    auth_resp = _authenticate_or_401(environ, settings, _start)
    if auth_resp is not None:
        return auth_resp

    admission: _Admission | None = None
    acquired = False
    path = environ.get("PATH_INFO", "")
    try:
        admission, prep_err = route.prepare(environ, settings, _start, route)
        if prep_err is not None:
            return prep_err
        assert admission is not None

        req_id = admission.req_id

        remaining = admission.deadline.left()
        if remaining <= 0:
            return _error(_start, ec.QUEUE_TIMEOUT, "Request deadline expired before execution.", req_id=req_id, extra_headers=[("Retry-After", "1")])

        # A results poll that finds every poll permit taken answers 503 at once instead of holding a listener thread.
        if not semaphore.acquire(timeout=0 if route.use_poll_semaphore else remaining):
            return _error(_start, route.busy_code, route.busy_message, req_id=req_id, extra_headers=[("Retry-After", "1")])
        acquired = True

        log.debug("exec %s id=%r", path, req_id)
        start_t = time.perf_counter()
        res = route.handle(environ, _start, settings, admission)
        duration_ms = (time.perf_counter() - start_t) * 1000.0
        log.info("done %s id=%r duration=%.2fms", path, req_id, duration_ms)
        return res
    except Exception as e:
        log.exception("fail %s: %s", path, e)
        request_conn(environ).close_connection = True
        if started:
            return []
        req_id = None if admission is None else admission.req_id
        return _error(_start, ec.INTERNAL_ERROR, "Internal server execution failure", req_id=req_id)
    finally:
        if acquired:
            semaphore.release()


def _health(start_response: Any) -> list[bytes]:
    return _start_json(start_response, "200 OK", {"status": "healthy", "service": "python-compute", "version": __version__})


def _plain_reply(
    environ: dict[str, Any],
    start_response: Any,
    status: str,
    body: bytes,
    *,
    allow: str | None = None,
) -> list[bytes]:
    """Send a plain text response, closing the connection if an unread body was declared."""
    _close_if_unread_body(environ)
    headers = [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))]
    if allow is not None:
        headers.append(("Allow", allow))
    start_response(status, headers)
    return [body]


def _handle_execute(
    environ: dict[str, Any],
    start_response: Any,
    settings: ComputeSettings,
    admission: _Admission,
    *,
    get_execute: Callable[[], ExecuteFn],
) -> list[bytes]:
    parts = admission.parsed
    assert isinstance(parts, ExecuteRequestParts)

    req_id = parts.req_id

    try:
        code = _validate_source_text(parts.code, limit=settings.max_code_chars, label="code", required=True, max_bytes=settings.max_body_bytes)
        assert code is not None

        if parts.has_session_id:
            raise ExecuteRequestError("session_id must be provided as a URL query parameter (?session_id=...), not in the request body.")

        # Parsed here, inside the 400 mapping, so a bad session_id is a client error.
        session_id = _parse_session_id(environ)

        init_script = _validate_source_text(parts.init_script, limit=settings.max_code_chars, label="init_script", required=False, max_bytes=settings.max_body_bytes)
        if parts.calc_settings is not None and not isinstance(parts.calc_settings, dict):
            raise ExecuteRequestError("calc_settings must be a JSON object", code=ec.INVALID_REQUEST)
    except ExecuteRequestError as exc:
        return _request_error(start_response, exc, req_id)

    # Resolved per request (shutdown can replace the pool); after validation so a bad request does not start workers.
    run_execute = get_execute()
    result_payload = run_execute(code=code, data_json=parts.data_json, session_id=session_id, init_script=init_script, req_id=req_id, deadline=admission.deadline, calc_settings=parts.calc_settings)
    alarm_sec = result_payload.pop("alarm_sec", None)
    budget = admission.deadline.budget_sec
    # Collabora keeps a 200 as the cell's result. With session_reset the 200 stays: coolwsd passes that
    # flag on only from a 200, and the AddIn normally runs every shared cell again on it.
    if alarm_sec is not None and alarm_sec < budget and result_payload.get("code") == ec.EXECUTION_TIMEOUT and not result_payload.get("session_reset"):
        return _error(start_response, ec.TIMEOUT_AFTER_QUEUE, f"This cell started {budget - alarm_sec:.0f} s late and had only {alarm_sec} s left to run.", req_id=req_id)
    return _send_execution_result(start_response, result_payload, req_id)


def _handle_session_reset(
    environ: dict[str, Any],
    start_response: Any,
    settings: ComputeSettings,
    admission: _Admission,
    *,
    get_reset: Callable[[], ResetFn],
) -> list[bytes]:
    del settings
    req_data = admission.parsed
    assert isinstance(req_data, dict)
    req_id = req_data.get("id")

    if "session_id" in req_data:
        return _error(start_response, ec.BAD_REQUEST_BODY, "session_id must be provided as a URL query parameter (?session_id=...), not in the JSON body.", req_id=req_id)

    session_id, sid_err = _require_session_id(environ, start_response, req_id)
    if sid_err is not None:
        return sid_err
    assert session_id is not None

    # Resolved per request (shutdown can replace the pool); after validation so a bad request does not start workers.
    run_reset = get_reset()
    result_payload = run_reset(session_id, deadline=admission.deadline)

    if result_payload.get("status") == "error":
        # Unmapped reset failures are a server fault (500). Mapped codes
        # (503, 413, 400) stay on the shared table.
        return _send_execution_result(start_response, result_payload, req_id, error_status="500 Internal Server Error")

    ok_resp: dict[str, Any] = {"status": "ok"}
    return _start_json(start_response, "200 OK", _inject_req_id(ok_resp, req_id))


def _handle_vision(environ: dict[str, Any], start_response: Any, settings: ComputeSettings, admission: _Admission) -> list[bytes]:
    parts = admission.parsed
    assert isinstance(parts, VisionRequestParts)

    req_id = parts.req_id
    raw_helper = parts.helper
    # Missing or empty, including numeric 0, selects the default helper.
    helper = str(raw_helper).strip() if raw_helper else ""
    if not helper:
        helper = "extract_text"
    elif helper not in HELPER_NAMES:
        return _error(start_response, ec.INVALID_REQUEST, f"Unknown vision helper: {helper!r}.", req_id=req_id)

    # An empty image part counts as missing.
    image_bytes = parts.image or None
    file_path = parts.file_path
    path_str = file_path if isinstance(file_path, str) and file_path.strip() else None

    if image_bytes and path_str:
        return _error(start_response, ec.INVALID_REQUEST, "Provide image or file_path, not both.", req_id=req_id)

    if not image_bytes and not path_str:
        return _error(start_response, ec.MISSING_IMAGE_SOURCE, "Missing image input: either 'image' (raw binary part) or 'file_path' (server path) is required.", req_id=req_id)

    if path_str and not ocr_path_is_allowed(path_str, settings.ocr_allow_paths):
        return _error(start_response, ec.FILE_PATH_DENIED, FILE_PATH_DENIED_MESSAGE, req_id=req_id)

    raw_params = parts.params
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return _error(start_response, ec.INVALID_REQUEST, "params must be an object.", req_id=req_id)

    vision_pool = _vision().get_vision_pool(settings)
    result_payload = vision_pool.execute(
        helper=helper,
        image=image_bytes,
        file_path=path_str,
        params=params,
        req_id=req_id,
        allow_paths=settings.ocr_allow_paths,
        deadline=admission.deadline,
    )
    return _send_execution_result(start_response, result_payload, req_id)


def _handle_cells_sync(
    environ: dict[str, Any],
    start_response: Any,
    settings: ComputeSettings,
    admission: _Admission,
    *,
    get_mirror: Callable[[], GeometricSessionManager],
) -> list[bytes]:
    req = admission.parsed
    assert isinstance(req, CellsSyncRequest)
    req_id = req.req_id

    session_id, sid_err = _require_session_id(environ, start_response, req_id)
    if sid_err is not None:
        return sid_err
    assert session_id is not None

    if req.init_script is not None and len(req.init_script) > settings.max_code_chars:
        return _error(start_response, ec.CODE_TOO_LARGE, f"init_script exceeds max_code_chars ({settings.max_code_chars}).", req_id=req_id)
    for op in req.ops:
        if isinstance(op, SetCell) and len(op.code) > settings.max_code_chars:
            return _error(start_response, ec.CODE_TOO_LARGE, f"code exceeds max_code_chars ({settings.max_code_chars}).", req_id=req_id)

    mirror = get_mirror()
    fm = _formula_mirror()
    try:
        reply = mirror.sync(session_id, req, deadline=admission.deadline)
    except fm.MirrorTooLargeError as exc:
        return _error(start_response, ec.MIRROR_TOO_LARGE, str(exc), req_id=req_id)
    except fm.MirrorShutdownError as exc:
        return _error(start_response, ec.SERVICE_SHUTDOWN, str(exc), req_id=req_id)
    return _start_json(start_response, "200 OK", reply)


def _handle_cells_results(
    environ: dict[str, Any],
    start_response: Any,
    settings: ComputeSettings,
    admission: _Admission,
    *,
    get_mirror: Callable[[], GeometricSessionManager],
) -> list[bytes]:
    del settings
    req = admission.parsed
    assert isinstance(req, CellsResultsRequest)
    req_id = req.req_id

    session_id, sid_err = _require_session_id(environ, start_response, req_id)
    if sid_err is not None:
        return sid_err
    assert session_id is not None

    mirror = get_mirror()
    fm = _formula_mirror()
    try:
        reply, raw = mirror.results(session_id, req, deadline=admission.deadline)
    except fm.MirrorShutdownError as exc:
        return _error(start_response, ec.SERVICE_SHUTDOWN, str(exc), req_id=req_id)
    return _start_raw_json(start_response, "200 OK", dumps_cells_results(reply, raw))


def create_wsgi_app(
    settings: ComputeSettings,
    *,
    execute_fn: ExecuteFn | None = None,
    reset_fn: ResetFn | None = None,
    semaphore: threading.Semaphore | None = None,
    poll_semaphore: threading.Semaphore | None = None,
    mirror: GeometricSessionManager | None = None,
) -> Callable[[dict[str, Any], Any], list[bytes]]:
    """Build a WSGI app bound to *settings* (and optional test hooks).

    The pools and geometric session manager are imported on first use so the HTTP, config and
    auth layer does not load the process-pool stack (``process_worker``,
    ``warm_child``, ``managed_subprocess``). Each execute and reset resolves
    the current pool.

    Execute (isolated or sticky), session reset, vision, and ``/v1/session/sync``
    share one semaphore of ``admission_permits``; ``GET /health`` has a thread
    of its own, so it answers while all listeners wait. Long-polling ``/v1/session/results``
    uses its own ``poll_semaphore`` (default ``results_poll_permits``) so
    waiting polls never starve syncs or executes. Execute and vision wait until
    the clamped ``timeout_ms`` (the pool default when it is omitted); session
    reset has no ``timeout_ms`` and waits until ``max_timeout_sec``. The pools
    queue for their own workers past the permit. Header and body reads occupy a
    listener before the permit. ``semaphore`` and ``poll_semaphore`` override
    the gates in tests.
    """
    permits: _PermitGate = semaphore if semaphore is not None else _ArrivalOrderSemaphore(admission_permits(settings))
    poll_permits: _PermitGate = poll_semaphore if poll_semaphore is not None else _ArrivalOrderSemaphore(results_poll_permits(settings))
    mirror_lock = threading.Lock()
    resolved_mirror: GeometricSessionManager | None = mirror

    def _current_formula_pool() -> Any:
        # Resolve the pool on each call. shutdown_formula_pool() can replace
        # it, and a cached bound method would keep talking to the dead pool.
        return _formula_pool().get_formula_pool(settings)

    def _get_execute() -> ExecuteFn:
        if execute_fn is not None:
            return execute_fn
        return _current_formula_pool().execute

    def _get_reset() -> ResetFn:
        if reset_fn is not None:
            return reset_fn
        return _current_formula_pool().reset_session

    def _get_mirror() -> GeometricSessionManager:
        nonlocal resolved_mirror
        if resolved_mirror is not None:
            return resolved_mirror
        with mirror_lock:
            if resolved_mirror is None:
                resolved_mirror = _formula_mirror().GeometricSessionManager(_current_formula_pool, settings)
            return resolved_mirror

    routes: dict[str, _Route] = {
        "/v1/execute": _Route(
            _admit_parts,
            partial(_handle_execute, get_execute=_get_execute),
            default_timeout_sec=settings.default_timeout_sec,
            parse=parse_execute_request,
            multipart_error="Invalid multipart execute body",
            other_error="Invalid JSON",
        ),
        "/v1/session/reset": _Route(
            _admit_reset,
            partial(_handle_session_reset, get_reset=_get_reset),
            # Reset carries no timeout_ms, so this is its whole budget, sized to the longest cell it can wait behind.
            default_timeout_sec=settings.max_timeout_sec,
        ),
        "/v1/vision": _Route(
            _admit_vision,
            _handle_vision,
            default_timeout_sec=settings.ocr_timeout_sec,
            parse=parse_multipart_vision,
            multipart_error="Invalid multipart vision body",
            other_error="Invalid vision body",
            busy_code=ec.VISION_POOL_BUSY,
            busy_message="All vision workers are currently busy.",
        ),
        "/v1/session/sync": _Route(
            _admit_cells,
            partial(_handle_cells_sync, get_mirror=_get_mirror),
            default_timeout_sec=settings.default_timeout_sec,
            parse=parse_cells_sync,
        ),
        "/v1/session/results": _Route(
            _admit_cells,
            partial(_handle_cells_results, get_mirror=_get_mirror),
            default_timeout_sec=settings.results_poll_sec,
            parse=parse_cells_results,
            use_poll_semaphore=True,
        ),
    }

    def wsgi_app(environ: dict[str, Any], start_response: Any) -> list[bytes]:
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "GET")

        if path == "/health":
            if method != "GET":
                return _plain_reply(environ, start_response, "405 Method Not Allowed", b"Method Not Allowed", allow="GET")
            _close_if_unread_body(environ)
            return _health(start_response)

        route = routes.get(path)
        if route is None:
            return _plain_reply(environ, start_response, "404 Not Found", b"Not Found")

        if method != "POST":
            return _plain_reply(environ, start_response, "405 Method Not Allowed", b"Method Not Allowed", allow="POST")

        sem = poll_permits if route.use_poll_semaphore else permits
        return _gated(environ, start_response, settings, sem, route)

    return wsgi_app


# =============================================================================
# Server Execution & CLI
# =============================================================================


def run_server(settings: ComputeSettings) -> None:
    setup_logging(settings.log_level)
    auth_note = "auth=yes" if settings.auth_required else "auth=no (insecure)"
    log.info("Starting Python Compute Service on %s:%d (%s, workers=%d, ocr_workers=%d)...", settings.host, settings.port, auth_note, settings.workers, settings.ocr_workers)

    formula_pool = _formula_pool().get_formula_pool(settings)
    # Shut the pool down on bind failure and on the normal exit. The HTTP
    # drain stays on serve_forever, which is the only path that has a server.
    try:
        check_dependencies(formula_pool)

        if settings.ocr_workers > 0:
            _vision().get_vision_pool(settings)

        listener_threads = listener_thread_count(settings.threads) + results_poll_permits(settings)
        try:
            server = WSGIDualStackServer(settings.host, settings.port, listener_threads=listener_threads)
        except OSError as exc:
            print(f"Failed to bind {settings.host}:{settings.port}: {exc}", file=sys.stderr)
            raise
        server.max_body_bytes = settings.max_body_bytes
        mirror = _formula_mirror().GeometricSessionManager(lambda: _formula_pool().get_formula_pool(settings), settings)
        server.set_app(create_wsgi_app(settings, mirror=mirror))

        shutdown_signals_received = 0

        def _handle_shutdown(signum: int, _frame: Any) -> None:
            nonlocal shutdown_signals_received
            shutdown_signals_received += 1
            # Only SIGINT and SIGTERM are registered, and both are Signals members.
            sig_name = signal.Signals(signum).name
            if shutdown_signals_received > 1:
                log.warning("Received repeated signal %s, aborting immediately...", sig_name)
                os._exit(1)
            log.info("Received signal %s, initiating graceful shutdown...", sig_name)
            # shutdown() waits until serve_forever returns (socketserver.TCPServer.shutdown),
            # so the signal handler must not call it on this thread.
            threading.Thread(target=server.shutdown, daemon=True).start()

        try:
            signal.signal(signal.SIGTERM, _handle_shutdown)
            signal.signal(signal.SIGINT, _handle_shutdown)
        except (ValueError, AttributeError):
            pass

        try:
            server.serve_forever()
        finally:
            log.info("Stopping Python Compute Service...")
            server.close_sockets()
            mirror.shutdown(wait=False)
            server.drain_executor(HTTP_DRAIN_SEC)
            server.server_close()
    finally:
        _formula_pool().shutdown_formula_pool(permanent=True)
        _vision().shutdown_vision_pool(permanent=True)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone Python compute service for Collabora Online =PY()")
    parser.add_argument("--config", dest="config_path", default=None, help="Path to python-compute.json (or set PYTHON_COMPUTE_CONFIG)")
    parser.add_argument("--host", default=None, help="Bind host (overrides config/env)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (overrides config/env)")
    parser.add_argument("--workers", dest="workers", type=int, default=None, help=f"Number of formula worker subprocesses (default: {DEFAULT_SETTINGS.workers})")
    parser.add_argument("--worker-max-tasks", dest="worker_max_tasks", type=int, default=None, help=f"Recycle formula worker process after N tasks (default: {DEFAULT_SETTINGS.worker_max_tasks})")
    parser.add_argument("--ocr-workers", dest="ocr_workers", type=int, default=None, help=f"Dedicated OCR/Vision worker subprocesses (default: {DEFAULT_SETTINGS.ocr_workers}, 0 to disable)")
    parser.add_argument("--ocr-timeout", dest="ocr_timeout_sec", type=int, default=None, help=f"Execution timeout for vision tasks in seconds (default: {DEFAULT_SETTINGS.ocr_timeout_sec})")
    parser.add_argument("--ocr-max-tasks", dest="ocr_max_tasks", type=int, default=None, help=f"Recycle OCR worker process after N tasks (default: {DEFAULT_SETTINGS.ocr_max_tasks})")
    parser.add_argument("--api-key-file", dest="api_key_file", default=None, help="Read Bearer shared secret from this file (preferred over argv secrets)")
    parser.add_argument("--log-level", dest="log_level", default=None, help=f"Logging level: DEBUG, INFO, WARNING, ERROR (default: {DEFAULT_SETTINGS.log_level})")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    overrides = {key: value for key, value in vars(args).items() if key != "config_path"}
    try:
        settings = load_settings(overrides=overrides, config_path=args.config_path)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        run_server(settings)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
