# WriterAgent - Raw Socket HTTP Client for Compute Service Fuzzing
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Plain-socket HTTP/1.1 client for testing slow, fragmented, and broken connections.

Shares :class:`ConnectionReader` with ``tests/compute_service/test_keepalive.py`` and
provides the ten rough connection actions used by ``tests/harness/compute_mix.py --rough``.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import random
import socket
import struct
import time
from typing import Any
import urllib.parse

from tests.compute_service.multipart_encode import encode_multipart_vision

ROUGH_KINDS: tuple[str, ...] = (
    "fragmented",
    "truncated",
    "fire_and_close",
    "rst_mid_run",
    "pipelined",
    "idle_reuse",
    "slow_large_read",
    "bad_content_length",
    "silent_burst",
    "poll_hangup",
)

POST_ROUTES: tuple[str, ...] = (
    "/v1/execute",
    "/v1/session/sync",
    "/v1/session/results",
    "/v1/session/reset",
    "/v1/vision",
)

ALL_ROUTES: tuple[str, ...] = (*POST_ROUTES, "/health")

# Default server config runs with ocr_workers=0, so /v1/vision replies 501 and closes before
# reading the body. Keep it out of multi-request keep-alive slots and fragmented body reads.
KEEPALIVE_ROUTES: tuple[str, ...] = (
    "/v1/execute",
    "/v1/session/sync",
    "/v1/session/results",
    "/v1/session/reset",
    "/health",
)

# Multibyte UTF-8 text embedded in fragmented bodies so arbitrary byte cuts split characters.
_UTF8_SAMPLE = "caf\u00e9-\u65e5\u672c"


class ConnectionReader:
    """Read HTTP responses one after another from a persistent socket."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.f = sock.makefile("rb")

    def read_response(self, timeout: float = 3.0) -> tuple[str, int, dict[str, str], bytes]:
        self.sock.settimeout(timeout)
        status_line = self.f.readline().decode("latin1").rstrip("\r\n")
        if not status_line:
            return "", 0, {}, b""
        parts = status_line.split(" ", 2)
        headers: dict[str, str] = {}
        while line := self.f.readline().decode("latin1").rstrip("\r\n"):
            name, val = line.split(":", 1)
            headers[name.strip().lower()] = val.strip()
        if "content-length" in headers:
            body = self.f.read(int(headers["content-length"]))
        elif headers.get("connection") == "close":
            body = self.f.read()
        else:
            body = b""
        return parts[0], int(parts[1]), headers, body

    def assert_eof(self, timeout: float = 1.0, *, allow_reset: bool = False) -> None:
        self.sock.settimeout(timeout)
        try:
            assert self.sock.recv(1024) == b""
        except ConnectionResetError:
            if not allow_reset:
                raise

    def close(self) -> None:
        for obj in (self.f, self.sock):
            try:
                obj.close()
            except OSError:
                pass


@dataclass
class RawReply:
    """Parsed outcome of reading one raw HTTP/1.1 response."""

    version: str = ""
    status: int = 0
    headers: dict[str, str] | None = None
    body: bytes = b""
    closed: bool = False
    well_formed: bool = False
    error: str | None = None

    def to_record(self) -> dict[str, Any]:
        json_status: str | None = None
        reply_id: Any = None
        if self.body:
            try:
                parsed = json.loads(self.body.decode("utf-8"))
                if isinstance(parsed, dict):
                    raw_status = parsed.get("status")
                    if isinstance(raw_status, str):
                        json_status = raw_status
                    if "id" in parsed:
                        reply_id = parsed["id"]
            except (UnicodeDecodeError, ValueError):
                pass
        return {
            "well_formed": self.well_formed,
            "closed": self.closed,
            "http_version": self.version,
            "status": self.status,
            "json_status": json_status,
            "id": reply_id,
            "body_len": len(self.body),
            "error": self.error,
        }


def parse_base_url(base_url: str) -> tuple[str, int]:
    """Extract ``(host, port)`` from an HTTP base URL."""
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port if parsed.port is not None else 80
    return host, port


def reset_socket(sock: socket.socket) -> None:
    """Close *sock* immediately with TCP RST (``SO_LINGER`` with timeout 0)."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _parse_response_head(head: bytes) -> tuple[str, int, dict[str, str]]:
    lines = head.decode("latin1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise ValueError(f"Malformed status line: {lines[0]!r}")
    status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            raise ValueError(f"Malformed header line: {line!r}")
        name, val = line.split(":", 1)
        headers[name.strip().lower()] = val.strip()
    return parts[0], status, headers


def _check_json_body(body: bytes) -> bool:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(parsed, dict)


def read_raw_reply(reader: ConnectionReader, timeout: float = 15.0) -> RawReply:
    """Read one HTTP/1.1 response from *reader*, capturing closure and framing errors."""
    try:
        ver, status, headers, body = reader.read_response(timeout=timeout)
    except OSError as exc:
        return RawReply(closed=True, error=f"{type(exc).__name__}: {exc}")
    except (ValueError, IndexError) as exc:
        return RawReply(well_formed=False, error=f"{type(exc).__name__}: {exc}")
    if not ver:
        return RawReply(closed=True, error="EOF")
    expected_len = headers.get("content-length")
    if expected_len is not None:
        try:
            body_ok = len(body) == int(expected_len)
        except ValueError:
            body_ok = False
    else:
        body_ok = True
    json_ok = True
    if "application/json" in headers.get("content-type", "").lower():
        json_ok = _check_json_body(body)
    return RawReply(
        version=ver,
        status=status,
        headers=headers,
        body=body,
        well_formed=ver.startswith("HTTP/") and 100 <= status <= 599 and body_ok and json_ok,
    )


def read_raw_reply_bites(
    sock: socket.socket,
    bite_size: int,
    *,
    pause_sec: float = 0.0,
    timeout: float = 30.0,
) -> RawReply:
    """Read one HTTP/1.1 response directly from *sock* in *bite_size*-byte ``recv()`` calls."""
    sock.settimeout(timeout)
    buf = bytearray()
    try:
        while True:
            sep = buf.find(b"\r\n\r\n")
            if sep != -1:
                break
            chunk = sock.recv(bite_size)
            if not chunk:
                return RawReply(closed=True, error="EOF before headers complete")
            buf.extend(chunk)
        ver, status, headers = _parse_response_head(bytes(buf[:sep]))
        body = bytearray(buf[sep + 4 :])
        raw_cl = headers.get("content-length")
        if raw_cl is not None:
            need = int(raw_cl)
            while len(body) < need:
                to_read = min(bite_size, need - len(body))
                chunk = sock.recv(to_read)
                if not chunk:
                    return RawReply(
                        version=ver,
                        status=status,
                        headers=headers,
                        body=bytes(body),
                        closed=True,
                        well_formed=False,
                        error=f"EOF after {len(body)}/{need} body bytes",
                    )
                body.extend(chunk)
                if pause_sec > 0:
                    time.sleep(pause_sec)
            body_bytes = bytes(body[:need])
            body_ok = len(body_bytes) == need
        elif headers.get("connection") == "close":
            while chunk := sock.recv(bite_size):
                body.extend(chunk)
                if pause_sec > 0:
                    time.sleep(pause_sec)
            body_bytes = bytes(body)
            body_ok = True
        else:
            body_bytes = bytes(body)
            body_ok = True
    except OSError as exc:
        return RawReply(closed=True, error=f"{type(exc).__name__}: {exc}")
    except (ValueError, IndexError) as exc:
        return RawReply(well_formed=False, error=f"{type(exc).__name__}: {exc}")

    json_ok = True
    if "application/json" in headers.get("content-type", "").lower():
        json_ok = _check_json_body(body_bytes)
    return RawReply(
        version=ver,
        status=status,
        headers=headers,
        body=body_bytes,
        well_formed=ver.startswith("HTTP/") and 100 <= status <= 599 and body_ok and json_ok,
    )


def send_raw_chunks(
    sock: socket.socket,
    data: bytes,
    n_pieces: int,
    rng: random.Random,
    *,
    max_gap_sec: float = 0.2,
) -> list[int]:
    """Split *data* at random byte offsets into *n_pieces* pieces and send with random pauses."""
    if not data:
        return []
    pieces = max(1, min(n_pieces, len(data)))
    cuts = sorted(rng.sample(range(1, len(data)), pieces - 1)) if pieces > 1 else []
    bounds = [0, *cuts, len(data)]
    sizes: list[int] = []
    for idx in range(len(bounds) - 1):
        chunk = data[bounds[idx] : bounds[idx + 1]]
        try:
            sock.sendall(chunk)
        except OSError:
            break
        sizes.append(len(chunk))
        if idx + 1 < len(bounds) - 1 and max_gap_sec > 0:
            gap = rng.uniform(0.0, max_gap_sec)
            if gap > 0:
                time.sleep(gap)
    return sizes


def build_http_request(
    method: str,
    target: str,
    host: str,
    port: int,
    *,
    body: bytes = b"",
    content_type: str | None = None,
    content_length: int | None = None,
    connection: str = "keep-alive",
) -> bytes:
    """Build raw HTTP/1.1 request bytes."""
    lines = [f"{method} {target} HTTP/1.1", f"Host: {host}:{port}", f"Connection: {connection}"]
    if content_type is not None:
        lines.append(f"Content-Type: {content_type}")
    if content_length is not None:
        lines.append(f"Content-Length: {content_length}")
    elif body:
        lines.append(f"Content-Length: {len(body)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin1")
    return head + body


def build_route_request(
    host: str,
    port: int,
    route: str,
    req_id: str,
    session_id: str,
    *,
    code: str | None = None,
    connection: str = "keep-alive",
    content_length_override: int | None = None,
    include_utf8: bool = False,
) -> tuple[bytes, bytes, bool]:
    """Build a raw HTTP/1.1 request for *route*.

    Returns ``(raw_request, body_bytes, expects_id)``. Non-``poll_hangup`` calls
    to ``/v1/session/results`` target ``{session_id}-miss`` so the server replies
    immediately with ``unknown_session`` instead of holding a long-poll.
    """
    if route == "/health":
        raw = build_http_request("GET", "/health", host, port, connection=connection)
        return raw, b"", False

    encoded_id = f"{req_id}-{_UTF8_SAMPLE}" if include_utf8 else req_id
    if route == "/v1/execute":
        cell_code = code if code is not None else "result = 1 + 2"
        if include_utf8:
            cell_code = f"# {_UTF8_SAMPLE}\n{cell_code}"
        body = json.dumps(
            {"id": encoded_id, "code": cell_code, "timeout_ms": 5000},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        target = f"/v1/execute?session_id={urllib.parse.quote(session_id, safe='')}"
        content_type = "application/json"
    elif route == "/v1/session/sync":
        body = json.dumps(
            {
                "id": encoded_id,
                "partial": False,
                "ops": [],
                "cells": [],
                "init_script": f"# {_UTF8_SAMPLE}" if include_utf8 else None,
                "run": False,
                "reset": False,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        target = f"/v1/session/sync?session_id={urllib.parse.quote(session_id, safe='')}"
        content_type = "application/json"
    elif route == "/v1/session/results":
        body = json.dumps({"id": encoded_id, "after": 0}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        target = f"/v1/session/results?session_id={urllib.parse.quote(f'{session_id}-miss', safe='')}"
        content_type = "application/json"
    elif route == "/v1/session/reset":
        body = json.dumps({"id": encoded_id}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        target = f"/v1/session/reset?session_id={urllib.parse.quote(session_id, safe='')}"
        content_type = "application/json"
    elif route == "/v1/vision":
        content_type, body = encode_multipart_vision({"id": encoded_id, "helper": "extract_text"})
        target = "/v1/vision"
        cl = len(body) if content_length_override is None else content_length_override
        raw = build_http_request(
            "POST",
            target,
            host,
            port,
            body=body,
            content_type=content_type,
            content_length=cl,
            connection=connection,
        )
        # With ocr_workers=0 (default), server.py replies 501 before reading the body or id.
        return raw, body, False
    else:
        raise ValueError(f"Unsupported route: {route!r}")

    cl = len(body) if content_length_override is None else content_length_override
    raw = build_http_request(
        "POST",
        target,
        host,
        port,
        body=body,
        content_type=content_type,
        content_length=cl,
        connection=connection,
    )
    return raw, body, True


def _connect(host: str, port: int, timeout: float = 5.0) -> socket.socket:
    return socket.create_connection((host, port), timeout=timeout)


def _req_entry(req_id: str, route: str, expects_id: bool) -> dict[str, Any]:
    return {"req_id": req_id, "route": route, "expects_id": expects_id}


def run_rough_action(
    action: str,
    host: str,
    port: int,
    rng: random.Random,
    *,
    session_prefix: str,
    seq: int,
    route: str | None = None,
    max_fragment_gap_sec: float = 0.2,
    max_idle_wait_sec: float = 3.0,
    rst_code: str = "import time\ntime.sleep(0.4)\nresult = 1\n",
    rst_wait_sec: float = 0.06,
    large_code: str = "result = 'x' * 5_000_000",
    large_bite_size: int | None = None,
    large_pause_sec: float = 0.0,
    burst_count: int = 50,
    burst_hold_sec: float = 1.0,
    poll_hold_sec: float = 0.15,
    reply_timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Execute one of the ten rough connection kinds and return a JSON-ready record dict."""
    base_id = f"{session_prefix}-{seq}"
    session_id = f"{session_prefix}-exec"
    rec: dict[str, Any] = {
        "action": action,
        "session": session_id,
        "complete": False,
        "requests": [],
        "replies": [],
    }

    if action == "fragmented":
        chosen_route = route or KEEPALIVE_ROUTES[rng.randrange(len(KEEPALIVE_ROUTES))]
        req_id = f"{base_id}-frag-{_UTF8_SAMPLE}" if chosen_route != "/health" else f"{base_id}-frag"
        raw, _body, expects_id = build_route_request(
            host, port, chosen_route, f"{base_id}-frag", session_id, include_utf8=True, connection="close"
        )
        n_pieces = rng.randint(2, 20)
        rec["route"] = chosen_route
        rec["complete"] = True
        rec["pieces"] = n_pieces
        rec["requests"] = [_req_entry(req_id, chosen_route, expects_id)]
        sock = _connect(host, port)
        reader = ConnectionReader(sock)
        try:
            sizes = send_raw_chunks(sock, raw, n_pieces, rng, max_gap_sec=max_fragment_gap_sec)
            rec["chunk_sizes"] = sizes
            reply = read_raw_reply(reader, timeout=reply_timeout_sec)
            rec["replies"] = [reply.to_record()]
        finally:
            reader.close()
        return rec

    if action == "truncated":
        part = "headers" if rng.randrange(2) == 0 else "body"
        pool = ALL_ROUTES if part == "headers" else POST_ROUTES
        chosen_route = route if (route is not None and (part == "headers" or route != "/health")) else pool[rng.randrange(len(pool))]
        req_id = f"{base_id}-trunc"
        raw, body, expects_id = build_route_request(host, port, chosen_route, req_id, session_id, connection="close")
        head, _sep, _rest = raw.partition(b"\r\n\r\n")
        if part == "headers":
            cut = max(1, len(head) // 2)
            partial = head[:cut]
        else:
            cut = max(1, len(body) // 2)
            partial = head + b"\r\n\r\n" + body[:cut]
        rec["route"] = chosen_route
        rec["part"] = part
        rec["bytes_sent"] = len(partial)
        rec["requests"] = [_req_entry(req_id, chosen_route, expects_id)]
        sock = _connect(host, port)
        try:
            sock.sendall(partial)
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            sock.close()
        return rec

    if action == "fire_and_close":
        chosen_route = route or ALL_ROUTES[rng.randrange(len(ALL_ROUTES))]
        req_id = f"{base_id}-fire"
        raw, _body, expects_id = build_route_request(host, port, chosen_route, req_id, session_id, connection="keep-alive")
        rec["route"] = chosen_route
        rec["requests"] = [_req_entry(req_id, chosen_route, expects_id)]
        sock = _connect(host, port)
        try:
            sock.sendall(raw)
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            sock.close()
        return rec

    if action == "rst_mid_run":
        req_id = f"{base_id}-rst"
        raw, _body, expects_id = build_route_request(
            host, port, "/v1/execute", req_id, f"{session_prefix}-rst", code=rst_code, connection="keep-alive"
        )
        rec["route"] = "/v1/execute"
        rec["session"] = f"{session_prefix}-rst"
        rec["wait_before_rst_sec"] = rst_wait_sec
        rec["requests"] = [_req_entry(req_id, "/v1/execute", expects_id)]
        sock = _connect(host, port)
        try:
            sock.sendall(raw)
            if rst_wait_sec > 0:
                time.sleep(rst_wait_sec)
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            reset_socket(sock)
        return rec

    if action == "pipelined":
        r1 = route or KEEPALIVE_ROUTES[rng.randrange(len(KEEPALIVE_ROUTES))]
        r2 = ALL_ROUTES[rng.randrange(len(ALL_ROUTES))]
        id1 = f"{base_id}-pipe-1"
        id2 = f"{base_id}-pipe-2"
        raw1, _b1, exp1 = build_route_request(host, port, r1, id1, session_id, connection="keep-alive")
        raw2, _b2, exp2 = build_route_request(host, port, r2, id2, session_id, connection="close")
        rec["route"] = [r1, r2]
        rec["complete"] = True
        rec["requests"] = [_req_entry(id1, r1, exp1), _req_entry(id2, r2, exp2)]
        sock = _connect(host, port)
        reader = ConnectionReader(sock)
        try:
            sock.sendall(raw1 + raw2)
            rep1 = read_raw_reply(reader, timeout=reply_timeout_sec)
            rep2 = read_raw_reply(reader, timeout=reply_timeout_sec)
            rec["replies"] = [rep1.to_record(), rep2.to_record()]
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            reader.close()
        return rec

    if action == "idle_reuse":
        r1 = route or KEEPALIVE_ROUTES[rng.randrange(len(KEEPALIVE_ROUTES))]
        r2 = ALL_ROUTES[rng.randrange(len(ALL_ROUTES))]
        id1 = f"{base_id}-idle-1"
        id2 = f"{base_id}-idle-2"
        wait_sec = rng.uniform(0.0, max_idle_wait_sec)
        raw1, _b1, exp1 = build_route_request(host, port, r1, id1, session_id, connection="keep-alive")
        raw2, _b2, exp2 = build_route_request(host, port, r2, id2, session_id, connection="close")
        rec["route"] = [r1, r2]
        rec["complete"] = True
        rec["wait_sec"] = round(wait_sec, 4)
        rec["requests"] = [_req_entry(id1, r1, exp1), _req_entry(id2, r2, exp2)]
        sock = _connect(host, port)
        reader = ConnectionReader(sock)
        try:
            sock.sendall(raw1)
            rep1 = read_raw_reply(reader, timeout=reply_timeout_sec)
            if wait_sec > 0:
                time.sleep(wait_sec)
            sock.sendall(raw2)
            rep2 = read_raw_reply(reader, timeout=reply_timeout_sec)
            rec["replies"] = [rep1.to_record(), rep2.to_record()]
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            reader.close()
        return rec

    if action == "slow_large_read":
        req_id = f"{base_id}-large"
        bite = large_bite_size if large_bite_size is not None else rng.choice((1024, 2048, 4096))
        raw, _body, expects_id = build_route_request(
            host, port, "/v1/execute", req_id, session_id, code=large_code, connection="close"
        )
        rec["route"] = "/v1/execute"
        rec["complete"] = True
        rec["bite_size"] = bite
        rec["requests"] = [_req_entry(req_id, "/v1/execute", expects_id)]
        sock = _connect(host, port)
        try:
            sock.sendall(raw)
            reply = read_raw_reply_bites(sock, bite, pause_sec=large_pause_sec, timeout=max(reply_timeout_sec, 30.0))
            rec["replies"] = [reply.to_record()]
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return rec

    if action == "bad_content_length":
        chosen_route = route if (route is not None and route != "/health") else POST_ROUTES[rng.randrange(len(POST_ROUTES))]
        req_id = f"{base_id}-badcl"
        _raw, body, expects_id = build_route_request(host, port, chosen_route, req_id, session_id, connection="close")
        mode = "larger" if rng.randrange(2) == 0 else "smaller"
        if mode == "larger":
            declared = len(body) + rng.randint(1, 512)
        else:
            delta = rng.randint(1, max(1, min(len(body) - 1, 512)))
            declared = max(1, len(body) - delta)
        raw, _body2, _exp2 = build_route_request(
            host, port, chosen_route, req_id, session_id, content_length_override=declared, connection="close"
        )
        rec["route"] = chosen_route
        rec["cl_mode"] = mode
        rec["cl_declared"] = declared
        rec["cl_actual"] = len(body)
        rec["requests"] = [_req_entry(req_id, chosen_route, expects_id)]
        sock = _connect(host, port)
        reader = ConnectionReader(sock)
        try:
            sock.sendall(raw)
            if mode == "larger":
                sock.shutdown(socket.SHUT_WR)
            reply = read_raw_reply(reader, timeout=reply_timeout_sec)
            rec["replies"] = [reply.to_record()]
        except OSError as exc:
            rec["replies"] = [RawReply(closed=True, error=f"{type(exc).__name__}: {exc}").to_record()]
        finally:
            reader.close()
        return rec

    if action == "silent_burst":
        rec["route"] = None
        rec["hold_sec"] = burst_hold_sec
        socks: list[socket.socket] = []
        errors = 0
        try:
            for _idx in range(burst_count):
                try:
                    socks.append(_connect(host, port, timeout=3.0))
                except OSError:
                    errors += 1
            if burst_hold_sec > 0:
                time.sleep(burst_hold_sec)
        finally:
            for s in socks:
                try:
                    s.close()
                except OSError:
                    pass
        rec["opened"] = len(socks)
        rec["errors"] = errors
        return rec

    if action == "poll_hangup":
        poll_session = f"{session_prefix}-poll"
        sync_id = f"{base_id}-pollsync"
        poll_id = f"{base_id}-poll"
        rec["route"] = "/v1/session/results"
        rec["session"] = poll_session
        rec["hold_sec"] = poll_hold_sec
        rec["requests"] = [_req_entry(poll_id, "/v1/session/results", True)]
        # Create an empty session first so /v1/session/results blocks in cond.wait()
        # instead of returning unknown_session right away.
        sync_raw, _sb, _se = build_route_request(host, port, "/v1/session/sync", sync_id, poll_session, connection="close")
        sync_sock = _connect(host, port)
        sync_reader = ConnectionReader(sync_sock)
        try:
            sync_sock.sendall(sync_raw)
            sync_reply = read_raw_reply(sync_reader, timeout=reply_timeout_sec)
            rec["sync_status"] = sync_reply.status
        except OSError as exc:
            rec["sync_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            sync_reader.close()

        poll_body = json.dumps({"id": poll_id, "after": 0}, separators=(",", ":")).encode("utf-8")
        poll_raw = build_http_request(
            "POST",
            f"/v1/session/results?session_id={urllib.parse.quote(poll_session, safe='')}",
            host,
            port,
            body=poll_body,
            content_type="application/json",
            connection="close",
        )
        poll_sock = _connect(host, port)
        try:
            poll_sock.sendall(poll_raw)
            if poll_hold_sec > 0:
                time.sleep(poll_hold_sec)
        except OSError as exc:
            rec["send_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            poll_sock.close()
        return rec

    raise ValueError(f"Unknown rough action: {action!r}")
