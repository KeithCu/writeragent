#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Resilient stdio<->HTTP MCP bridge for WriterAgent (R7 — plug-and-play connect).

WHY: WriterAgent's MCP server is an HTTP server that lives INSIDE LibreOffice
(http://localhost:18765/mcp). An MCP client configured to talk to that URL directly
(``{"type":"http","url":"..."}``) tries to connect once at startup; if LibreOffice
is not running yet, the connection fails and the user must restart the client to
reconnect ("I have to close and reopen to connect").

A stdio MCP server, by contrast, is *spawned by the client* — so it is always present
the moment the client starts. This bridge is that stdio server: the client launches it,
and it forwards every request to LibreOffice over HTTP, **waiting/retrying when
LibreOffice is not up yet**. So it no longer matters who starts first — the connection
establishes on its own, with no restart. Configure it once (no per-use fiddling):

    "writer-agent": { "command": "python3", "args": ["/abs/path/scripts/mcp_bridge.py"] }

Override the target with WRITERAGENT_MCP_URL. Pure stdlib so the client's Python can run it.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

MCP_URL = os.environ.get("WRITERAGENT_MCP_URL", "http://localhost:18765/mcp")
# Keep default in sync with plugin/mcp_server/wire_types.py MCP_PROTOCOL_VERSION.
PROTOCOL_VERSION = os.environ.get("WRITERAGENT_MCP_PROTOCOL", "2025-11-25")
_HEALTH_URL = MCP_URL.rsplit("/mcp", 1)[0] + "/health"
_POLL_SECONDS = 3.0
_HTTP_TIMEOUT = 30.0
# The manual (instructions) is delivered only once, at initialize. If LibreOffice is still coming
# up, briefly wait for it so the client gets the REAL manual instead of the placeholder (it won't
# re-initialize later). Bounded so a never-present LO doesn't hang the client's handshake.
_INIT_ATTEMPTS = 5
_INIT_RETRY_DELAY = 1.5

_stdout_lock = threading.Lock()


def parse_response(raw: str) -> dict:
    """Parse an MCP HTTP response body — either plain JSON or an SSE ``data:`` stream.

    Returns the LAST JSON object found (streamable-HTTP may send several SSE events; the final
    one carries the result). Raises ValueError if nothing parses."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("empty response")
    if raw[:1] in "{[":
        return json.loads(raw)
    last = None
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            if payload and payload != "[DONE]":
                try:
                    last = json.loads(payload)
                except json.JSONDecodeError:
                    continue
    if last is None:
        raise ValueError("no JSON object in response")
    return last


def post_to_lo(body: dict, timeout: float = _HTTP_TIMEOUT) -> dict:
    """POST one JSON-RPC message to the LibreOffice MCP server and return the parsed envelope."""
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        MCP_URL,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return parse_response(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # The server sends JSON-RPC error envelopes with 4xx/5xx HTTP statuses; pass them through unchanged.
        with exc:
            raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = parse_response(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "jsonrpc" in parsed:
            return parsed
        raise


def _local_initialize_result(req_id) -> dict:
    """A valid initialize result used when LibreOffice is not reachable yet, so the client's
    handshake still succeeds. Advertises listChanged so the client refreshes tools once LO appears."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "WriterAgent MCP (bridge)", "version": "bridge"},
            "instructions": (
                "WriterAgent bridge: LibreOffice is not reachable yet at %s. Open LibreOffice with the "
                "WriterAgent extension; tools will appear automatically (no restart needed)." % MCP_URL
            ),
        },
    }


def _error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _lone_surrogate_error(obj: object) -> str | None:
    """Return a clear error when *obj* contains any unpaired UTF-16 surrogate, else None.

    stdin uses ``surrogateescape`` so malformed UTF-8 bytes do not crash the read loop, and
    ``json.loads`` accepts lone ``\\uD800``..``\\uDFFF`` escapes. Reject them before HTTP
    forwarding because PyUNO segfaults on lone surrogates (Python 3.13+).
    Pure-stdlib script; cannot import ``plugin.framework.tool_schema.lone_surrogate_error``—keep
    the error message in step with it.
    """
    try:
        json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        bad = exc.object[exc.start]
        return (
            f"Request contains an unpaired Unicode surrogate (U+{ord(bad):04X}), "
            "which is not valid UTF-8. Remove or fix the malformed character and retry."
        )
    return None


def handle_request(msg: dict, poster=post_to_lo) -> dict | None:
    """Route one client->bridge JSON-RPC message. Returns the envelope to send back, or None for
    notifications (no response). ``poster`` does the HTTP call (injected in tests).

    Resilience: when LibreOffice is down, ``initialize`` still succeeds (local result), ``tools/list``
    returns an empty list (not an error, so the client keeps the connection), and other calls return a
    clear error the model can act on — instead of the whole connection failing."""
    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg

    surrogate_err = _lone_surrogate_error(msg)
    if surrogate_err is not None:
        if is_notification:
            return None
        safe_id = None if _lone_surrogate_error(req_id) is not None else req_id
        return _error(safe_id, -32602, surrogate_err)

    if is_notification:
        # Client notifications (e.g. notifications/initialized) need no response and nothing
        # actionable downstream; forward best-effort and never raise.
        if method and method != "notifications/initialized":
            try:
                poster(msg)
            except Exception:
                pass
        return None

    if method == "initialize":
        # The manual (instructions) is delivered ONCE here, so it's worth briefly waiting for
        # LibreOffice if it's coming up — otherwise the client connects with the placeholder manual
        # and never gets the real one this session. Retry a few times before falling back.
        import time

        for attempt in range(_INIT_ATTEMPTS):
            try:
                return poster(msg)
            except Exception:
                if attempt < _INIT_ATTEMPTS - 1:
                    time.sleep(_INIT_RETRY_DELAY)
        return _local_initialize_result(req_id)

    try:
        return poster(msg)
    except Exception as e:
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        return _error(req_id, -32001, "WriterAgent (LibreOffice) is not reachable at %s: %s" % (MCP_URL, e))


def _write(obj: dict) -> None:
    with _stdout_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def _health() -> dict | None:
    try:
        with urllib.request.urlopen(_HEALTH_URL, timeout=2) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _watch_lo(stop: threading.Event) -> None:
    """Emit notifications/tools/list_changed on down->up or tool_catalog_generation change.

    Down->up: a client that connected while LO was down got the placeholder's
    empty tool list and must refresh automatically. Generation change: open
    document types changed in LO. LO's initialize result (relayed verbatim)
    advertises tools.listChanged, so the client acts on the notification. A full
    LO restart inside one poll interval whose counter happens to match is not
    detected here.
    """
    last = _health()
    while not stop.is_set():
        stop.wait(_POLL_SECONDS)
        if stop.is_set():
            break
        now = _health()
        if now is not None and (last is None or now.get("tool_catalog_generation") != last.get("tool_catalog_generation")):
            _write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
        last = now


def _force_utf8_stdio() -> None:
    """Pin stdin, stdout, and stderr to UTF-8 (surrogateescape / backslashreplace).

    WHAT WAS WRONG: on Windows sys.stdin/sys.stdout/sys.stderr default to the ANSI codepage
    (cp1252 in most locales), not UTF-8.

    HOW IT HAPPENED: MCP clients speak UTF-8 JSON over the pipe, so every
    multi-byte character was decoded a byte at a time with the wrong codec --
    U+00ED (bytes C3 AD) surfaced as two cp1252 characters, an em dash
    (E2 80 94) as three. The text was already corrupted here, before the request
    reached the HTTP layer, which decodes UTF-8 explicitly and is correct. That
    is why the same server returns clean text over direct HTTP and mangled text
    through this bridge -- the stdio hop was the only ambiguous one.

    WHY THIS FIXES IT: pinning all three streams to UTF-8 makes this hop match
    what the client sends and what the HTTP layer already expects. stdin/stdout
    use surrogateescape so a malformed byte does not raise UnicodeDecodeError
    inside ``for line in sys.stdin`` (which would kill the bridge); the existing
    JSONDecodeError handler then skips that line. stderr uses backslashreplace,
    matching Python's UTF-8 mode, so a later traceback stays readable. getattr
    guards the call because tests (and any caller) may substitute a plain
    StringIO, which has no reconfigure().
    """
    for stream, errors in (
        (sys.stdin, "surrogateescape"),
        (sys.stdout, "surrogateescape"),
        (sys.stderr, "backslashreplace"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors=errors)


def main() -> int:
    # Must run before the first read: the first client message can already carry non-ASCII.
    _force_utf8_stdio()
    stop = threading.Event()
    watcher = threading.Thread(target=_watch_lo, args=(stop,), daemon=True)
    watcher.start()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                reply = handle_request(msg)
            except Exception as e:  # never let one message kill the bridge
                reply = _error(msg.get("id"), -32603, "bridge error: %s" % e)
            if reply is not None:
                _write(reply)
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
