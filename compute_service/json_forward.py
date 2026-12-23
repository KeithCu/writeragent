# WriterAgent - Python Compute Service
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compute-only JSON blob forward helpers.

LibrePy desktop ``=PY()`` keeps Pickle5 + ``split_grid``. The HTTP compute
service is a thinner proxy: peel small control fields from today's single
JSON object, or boundary-scan a multipart body and ``json.loads`` only its
``meta`` part. ``code``, ``init_script``, and ``data`` are raw part bytes.
Forward the raw ``data`` JSON to the formula worker, and forward the worker's
``result_json`` bytes back to coolwsd — no host ``json.loads`` of the grid,
no ``host_pack_data``, no second ``json.dumps`` of the result.

Worker stdio still uses the length-prefixed Pickle5 envelope as framing.
There is one payload on that envelope: raw ``data_json`` / ``result_json``
bytes. Pickle copies those buffers; it does not re-encode the JSON tree and
there is no second ``split_grid`` payload field.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict
from compute_service import error_codes as ec
from plugin.scripting.session_key import is_reserved_caller_id, reserved_caller_id_error_message

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

# ``meta`` is id / mode / timeout_ms only. Cap it so a stuffed part cannot
# force ``json.loads`` of a payload-sized buffer.
MAX_META_BYTES = 64 * 1024
_MAX_PART_HEADERS = 8 * 1024
_MAX_MULTIPART_PARTS = 8
_PART_NAMES = frozenset({"meta", "code", "init_script", "data"})
_FORBIDDEN_META_KEYS = ("code", "data", "data_json", "init_script")
_VISION_PART_NAMES = frozenset({"meta", "image"})
_VISION_FORBIDDEN_META_KEYS = ("image", "image_b64")
_ALLOWED_CTE = frozenset({"7bit", "8bit", "binary"})
_JSON_WS = frozenset({0x09, 0x0A, 0x0D, 0x20})

# Matches in JSON text from json.dumps: an escaped backslash, a surrogate pair, or a lone
# surrogate. The first two are matched so that the text "\\ud83d" and a real pair are not
# read as a lone surrogate. Only the lone match is 6 characters long.
_JSON_SURROGATE_RE = re.compile(r"\\\\|\\ud[89ab][0-9a-f]{2}\\ud[c-f][0-9a-f]{2}|\\ud[89a-f][0-9a-f]{2}")

class ExecuteRequestError(ValueError):
    """Raised when an execute request or response does not match the one schema."""

    code: str | None

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def reject_json_constant(token: str) -> None:
    """``json.loads`` accepts NaN/Infinity. The peel walker does not.

    A non-finite ``timeout_ms`` (``Infinity``) or ``id`` (``NaN``) would raise
    OverflowError outside the execute try or fail the kit dump, so reject the
    tokens here.
    """
    raise ValueError(token)


def reject_nonfinite_number(value: Any) -> None:
    """Reject ``inf`` from numeric overflow, not only NaN/Infinity tokens.

    ``json.loads`` turns ``1e9999`` into ``inf`` without calling
    ``parse_constant``; echoing that ``id`` through ``allow_nan=False`` would
    crash the WSGI callable. Walks with one iterator per nesting level, so
    deeply nested JSON cannot raise ``RecursionError`` and a wide list or dict
    is not copied.
    """
    stack: list[Iterator[Any]] = [iter((value,))]
    while stack:
        for current in stack[-1]:
            if isinstance(current, float):
                if not math.isfinite(current):
                    raise ExecuteRequestError("non-finite JSON number")
            elif isinstance(current, list):
                stack.append(iter(current))
                break
            elif isinstance(current, dict):
                stack.append(iter(current.values()))
                break
        else:
            stack.pop()


def check_req_id(req_id: Any) -> None:
    """Validate that *req_id* is a scalar suitable for echoing on responses.

    Every reply echoes the id, so it must be a str or int (not a bool).
    """
    if req_id is not None and (not isinstance(req_id, (str, int)) or isinstance(req_id, bool)):
        raise ExecuteRequestError("id must be a scalar", code=ec.INVALID_REQUEST)


def validate_session_id(session_id: Any) -> str:
    """Validate that *session_id* is a valid identifier and not reserved.

    See :func:`plugin.scripting.session_key.is_reserved_caller_id` and
    :data:`plugin.scripting.session_key.RESERVED_CALLER_ID_HELP`.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        raise ExecuteRequestError("session_id must be a non-empty string.", code=ec.INVALID_SESSION_ID)
    sid = session_id.strip()
    if is_reserved_caller_id(sid):
        raise ExecuteRequestError(reserved_caller_id_error_message(sid), code=ec.INVALID_SESSION_ID)
    return sid


@dataclass(frozen=True)
class ExecuteRequestParts:
    """Control fields plus raw payload bytes.

    On the peel path ``code`` and ``init_script`` are JSON-decoded values.
    On multipart they are the raw part bytes (``init_script`` is ``None`` when
    that part is absent). The HTTP server UTF-8-decodes those bytes.
    ``data_json`` is always the untouched grid bytes.
    """

    req_id: Any
    code: Any
    timeout_ms: Any
    init_script: Any
    data_json: bytes | None
    has_session_id: bool
    # The document's Calc settings block (``SandboxRequest.calc_settings``), a JSON object, or None.
    calc_settings: Any = None


@dataclass(frozen=True)
class VisionRequestParts:
    """Control fields plus raw image bytes for /v1/vision."""

    req_id: Any
    helper: Any
    timeout_ms: Any
    params: Any
    file_path: Any
    image: bytes | None


CellPos = tuple[int, int, int]  # (sheet, row, col), 0-based; sorts row-major


@dataclass(frozen=True)
class SetCell:
    """``{"op": "set", ...}`` operation in a ``/v1/session/sync`` request."""

    cell: CellPos
    code: str
    # The "data" value re-encoded as compact JSON bytes (None if absent); one more
    # dumps per changed cell than /v1/execute. A raw peel like json_peel can replace
    # this if large grids make it slow.
    data_json: bytes | None
    # Stored unclamped here because the parser has no settings; the route clamps
    # with clamp_timeout_ms when the cell runs.
    timeout_ms: int | None
    waits_on: tuple[CellPos, ...]  # =PY() cells among its precedents, sorted row-major
    seen: int  # last result seq the add-in had delivered


@dataclass(frozen=True)
class DeleteCell:
    """``{"op": "delete", "cell": [...]}`` operation in a ``/v1/session/sync`` request."""

    cell: CellPos


@dataclass(frozen=True)
class MoveCell:
    """``{"op": "move", "from": [...], "to": [...]}`` operation in a ``/v1/session/sync`` request."""

    src: CellPos
    dst: CellPos


CellOp = SetCell | DeleteCell | MoveCell


@dataclass(frozen=True)
class CellsSyncRequest:
    """Parsed JSON body for ``POST /v1/session/sync``."""

    req_id: str | int | None
    partial: bool  # True = delta on the live mirror; False = full snapshot that creates or replaces it
    cells: tuple[CellPos, ...] | None  # every =PY() cell, after a refill scan
    ops: tuple[CellOp, ...]  # in order; all moves applied as one rekey
    init_script: str | None  # always the current one
    run: bool  # F9 or a user hard recalc: rerun all
    reset: bool  # Reset: empty namespace, then rerun all


@dataclass(frozen=True)
class CellsResultsRequest:
    """Parsed JSON body for ``POST /v1/session/results``."""

    req_id: str | int | None
    after: int  # last seq seen; 0 at first


# Shared by sync and results replies. On sync, "out_of_order" means a delete/move missed
# the mirror or a move targets an occupied unmoved cell; on results, it means "after"
# predates the trimmed results buffer. Either non-"ok" status tells the add-in to refill.
SyncStatus = Literal["ok", "unknown_session", "out_of_order"]


class CellsSyncReply(TypedDict):
    id: NotRequired[str | int]
    status: SyncStatus  # not "ok": nothing applied; the add-in refills
    pass_id: int | None  # pass running or last run; None before the first
    started: bool  # this sync started pass_id
    missing: list[list[int]]  # cells in the mirror with no code yet


CellStatus = Literal["ok", "error", "timeout", "skipped"]


class CellResult(TypedDict):
    seq: int  # per session, never reused
    pass_id: int
    cell: list[int]
    status: CellStatus  # "skipped": no code arrived in time
    result: NotRequired[Any]  # same JSON value as /v1/execute's "result"
    error: NotRequired[str]
    images: NotRequired[list[dict[str, Any]]]


class CellsResultsReply(TypedDict):
    id: NotRequired[str | int]
    status: SyncStatus  # "out_of_order" when "after" is older than the trimmed results buffer
    pass_id: int | None  # pass running or last run; None before the first
    running: bool
    results: list[CellResult]


def dumps_response(payload: Any) -> bytes:
    """Encode one kit-safe JSON value, with each lone surrogate replaced by U+FFFD.

    Python strings may hold a lone surrogate (``os.fsdecode`` of a non-UTF-8 name).
    POCO's JSON tokenizer in coolwsd rejects the whole body that carries one, which
    would hide the real error text behind "Python compute returned non-JSON body".
    """
    text = json.dumps(payload, allow_nan=False)
    if r"\ud" in text:
        text = _JSON_SURROGATE_RE.sub(lambda m: r"\ufffd" if len(m[0]) == 6 else m[0], text)
    return text.encode("utf-8")


def _dumps_dict_with_raw_field(mapping: Mapping[str, Any], key: str, raw_value: bytes) -> bytes:
    """Encode *mapping* as kit-safe JSON with *key* spliced from already-encoded *raw_value* bytes."""
    parts: list[bytes] = []
    inserted = False
    for k, v in mapping.items():
        if k == key:
            parts.append(dumps_response(k) + b": " + raw_value)
            inserted = True
        else:
            parts.append(dumps_response(k) + b": " + dumps_response(v))
    if not inserted:
        parts.append(dumps_response(key) + b": " + raw_value)
    return b"{" + b", ".join(parts) + b"}"


def dumps_cells_results(reply: CellsResultsReply, raw: list[bytes]) -> bytes:
    """Encode a ``/v1/session/results`` reply, splicing each non-empty ``raw[i]`` into ``results[i]["result"]``.

    Each non-empty ``raw[i]`` must be the JSON-encoded **result value only**
    (for example ``b"18"`` or ``b"[[1,2],[3,4]]"``), not the full
    ``{"status": ..., "result": ...}`` execute envelope produced by
    :func:`json_forward_envelope`. Entries with empty ``raw[i]`` (``error``,
    ``timeout``, ``skipped``) are encoded normally. Non-raw parts keep the
    kit-safe lone-surrogate escaping of :func:`dumps_response`; raw bytes are
    spliced unchanged without a second ``json.loads`` or ``json.dumps``.
    """
    results = reply["results"]
    if len(raw) != len(results):
        raise ValueError(f"raw length ({len(raw)}) must match results length ({len(results)})")
    encoded = [_dumps_dict_with_raw_field(entry, "result", raw_bytes) if raw_bytes else dumps_response(entry) for entry, raw_bytes in zip(results, raw)]
    return _dumps_dict_with_raw_field(reply, "results", b"[" + b", ".join(encoded) + b"]")


def _skip_json_ws(buf: bytes, i: int) -> int:
    n = len(buf)
    while i < n and buf[i] in _JSON_WS:
        i += 1
    return i


def _skip_json_string(buf: bytes, i: int) -> int:
    n = len(buf)
    if i >= n or buf[i] != 0x22:
        raise ValueError("Expected JSON string")
    i += 1
    while i < n:
        b = buf[i]
        if b == 0x5C:
            if i + 1 >= n:
                raise ValueError("Unterminated escape in JSON string")
            i += 2
            continue
        if b == 0x22:
            return i + 1
        i += 1
    raise ValueError("Unterminated JSON string")


def _skip_json_value(buf: bytes, i: int) -> int:
    n = len(buf)
    i = _skip_json_ws(buf, i)
    if i >= n:
        raise ValueError("Unexpected end of JSON")
    b = buf[i]
    if b == 0x22:
        return _skip_json_string(buf, i)
    if b in (0x7B, 0x5B):
        depth = 1
        i += 1
        while i < n and depth > 0:
            c = buf[i]
            if c == 0x22:
                i = _skip_json_string(buf, i)
                continue
            if c in (0x7B, 0x5B):
                depth += 1
            elif c in (0x7D, 0x5D):
                depth -= 1
            i += 1
        if depth != 0:
            raise ValueError("Unterminated JSON container")
        return i
    start = i
    while i < n and buf[i] not in _JSON_WS and buf[i] not in (0x2C, 0x7D, 0x5D):
        i += 1
    if i == start:
        raise ValueError("Expected JSON value")
    return i


def scan_worker_result_json(buf: bytes) -> dict[str, bytes]:
    """Extract raw UTF-8 JSON value slices for ``status``, ``result``, ``error``, and ``images``.

    Inverse of :func:`_dumps_dict_with_raw_field` / :func:`dumps_cells_results`:
    keeps the ``"result"`` value as raw bytes so large grids are not re-loaded
    or re-dumped on the HTTP host.
    """
    n = len(buf)
    i = _skip_json_ws(buf, 0)
    if i >= n or buf[i] != 0x7B:
        raise ValueError("Worker result_json is not a JSON object")
    i = _skip_json_ws(buf, i + 1)
    out: dict[str, bytes] = {}
    if i < n and buf[i] == 0x7D:
        if _skip_json_ws(buf, i + 1) != n:
            raise ValueError("Trailing bytes after worker result_json object")
        return out
    while i < n:
        i = _skip_json_ws(buf, i)
        key_end = _skip_json_string(buf, i)
        key = json.loads(buf[i:key_end].decode("utf-8"))
        i = _skip_json_ws(buf, key_end)
        if i >= n or buf[i] != 0x3A:
            raise ValueError("Expected ':' in worker result_json")
        val_start = _skip_json_ws(buf, i + 1)
        val_end = _skip_json_value(buf, val_start)
        if key in ("status", "result", "error", "images"):
            out[key] = buf[val_start:val_end]
        i = _skip_json_ws(buf, val_end)
        if i >= n:
            raise ValueError("Unterminated worker result_json object")
        if buf[i] == 0x7D:
            if _skip_json_ws(buf, i + 1) != n:
                raise ValueError("Trailing bytes after worker result_json object")
            return out
        if buf[i] != 0x2C:
            raise ValueError("Expected ',' or '}' in worker result_json")
        i += 1
    raise ValueError("Unterminated worker result_json object")


def json_forward_envelope(res: dict[str, Any], *, req_id: Any, session_reset: bool = False, namespace_created: bool = False) -> dict[str, Any]:
    """Pickle envelope: small status for host logs + result_json bytes to forward."""
    if session_reset:
        res["session_reset"] = True
    try:
        result_json = dumps_response(res)
        status = res.get("status")
    except (TypeError, ValueError) as exc:
        fallback: dict[str, Any] = {"status": "error", "error": f"JSON encode failed: {exc}"}
        if req_id is not None:
            fallback["id"] = req_id
        if session_reset:
            fallback["session_reset"] = True
        result_json = dumps_response(fallback)
        status = "error"
    out: dict[str, Any] = {"id": req_id, "status": status, "result_json": result_json, "namespace_created": namespace_created}
    if session_reset:
        out["session_reset"] = True
    return out


def is_multipart_content_type(content_type: str | None) -> bool:
    """True when the kit opted into the optional multipart ingress."""
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower().startswith("multipart/")


def _scan_multipart_body(body: bytes, content_type: str, allowed: frozenset[str]) -> dict[str, bytes]:
    if not is_multipart_content_type(content_type):
        raise ExecuteRequestError("Content-Type is not multipart")
    if not isinstance(body, (bytes, bytearray)):
        raise ExecuteRequestError("Request body must be bytes")
    boundary = _boundary_from_content_type(content_type)
    return _scan_multipart_parts(bytes(body), boundary, allowed)


def parse_multipart_execute(body: bytes, content_type: str) -> ExecuteRequestParts:
    """Long-term kit ingress. Boundary-scan the body and ``json.loads`` meta only.

    ``code`` and ``init_script`` are returned as raw part bytes. They stay
    out of ``meta`` so the HTTP host does not JSON-unescape them: the worker
    needs a ``str``, not a parsed JSON string. The server UTF-8-decodes the
    slice once. ``data`` is returned untouched.

    Performance:
    Benchmarks demonstrate multipart ingress is substantially faster than
    JSON peel:
    - On tabular / grid data (`tabular_stats`), multipart achieves 1.74x - 1.85x
      higher throughput (~517 RPS vs ~280 RPS on 4 workers) because it avoids
      walking the large JSON payload character-by-character on the HTTP host.
    - On formula / vector code (`numpy_vector`), multipart achieves ~25% - 27%
      higher throughput (~551 - 571 RPS vs ~435 - 450 RPS on 4 workers) by
      streaming raw UTF-8 code parts without JSON string unescaping.
    """
    named = _scan_multipart_body(body, content_type, _PART_NAMES)
    meta = _parse_meta_object(named["meta"], _FORBIDDEN_META_KEYS)
    return ExecuteRequestParts(
        req_id=meta.get("id"),
        code=named.get("code"),
        timeout_ms=meta.get("timeout_ms"),
        init_script=named.get("init_script"),
        data_json=named.get("data"),
        has_session_id="session_id" in meta,
        calc_settings=meta.get("calc_settings"),
    )


def _validate_boundary(boundary: str) -> None:
    if not boundary or len(boundary) > 70 or any(ch in boundary for ch in "\r\n\x00"):
        raise ExecuteRequestError("invalid multipart boundary")


def _boundary_from_content_type(content_type: str) -> bytes:
    params = _content_type_params(content_type)
    raw = params.get("boundary")
    if raw is None:
        raise ExecuteRequestError("missing multipart boundary")
    _validate_boundary(raw)
    try:
        return raw.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ExecuteRequestError("multipart boundary must be ASCII") from exc


def _content_type_params(value: str) -> dict[str, str]:
    items = _split_header_list(value)
    params: dict[str, str] = {}
    for item in items[1:]:
        if not item or "=" not in item:
            continue
        key, raw_value = item.split("=", 1)
        params[key.strip().lower()] = _unquote_param(raw_value)
    return params


def _split_header_list(value: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in value:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quotes and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            continue
        if ch == ";" and not in_quotes:
            items.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if escaped or in_quotes:
        raise ExecuteRequestError("unterminated quoted parameter")
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _unquote_param(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                out.append(inner[i + 1])
                i += 2
                continue
            out.append(inner[i])
            i += 1
        return "".join(out)
    return value


def _scan_multipart_parts(body: bytes, boundary: bytes, allowed: frozenset[str]) -> dict[str, bytes]:
    """Slice named parts by boundary.

    A delimiter scan finds ``--boundary`` lines and slices the bytes between
    them instead of building an ``email.parser.BytesParser`` message tree over
    the grid and formula source. Part bodies are not decoded: ``base64`` and
    ``quoted-printable`` are rejected so the host never transforms payload
    bytes.
    """
    delim = b"--" + boundary
    found = _next_delimiter(body, 0, delim)
    if found is None:
        raise ExecuteRequestError("missing multipart boundary")
    pos, kind = found
    parts: dict[str, bytes] = {}
    while kind == "open":
        if len(parts) >= _MAX_MULTIPART_PARTS:
            raise ExecuteRequestError("too many multipart parts")
        header_at = _skip_delimiter_line(body, pos, delim, kind)
        header_end, header_bytes = _read_header_block(body, header_at)
        name, cte = _part_name_and_cte(header_bytes)
        if cte is not None and cte not in _ALLOWED_CTE:
            raise ExecuteRequestError("unsupported content-transfer-encoding")
        if name not in allowed:
            raise ExecuteRequestError(f"unknown multipart part {name!r}")
        if name in parts:
            raise ExecuteRequestError(f"duplicate multipart part {name!r}")
        nxt = _next_delimiter(body, header_end, delim)
        if nxt is None:
            raise ExecuteRequestError("unterminated multipart body")
        nxt_at, nxt_kind = nxt
        payload_end = _payload_end_before_delimiter(body, nxt_at)
        if payload_end < header_end:
            # An empty part shares its header-ending CRLF with the delimiter (RFC 2046); anything else is broken framing.
            if nxt_at == header_end and body[payload_end:header_end] in (b"\r\n", b"\n"):
                payload_end = header_end
            else:
                raise ExecuteRequestError("malformed multipart body")
        parts[name] = body[header_end:payload_end]
        pos, kind = nxt_at, nxt_kind
    if kind != "close":
        raise ExecuteRequestError("unterminated multipart body")
    if "meta" not in parts:
        raise ExecuteRequestError("missing meta part")
    return parts


def _next_delimiter(body: bytes, start: int, delim: bytes) -> tuple[int, str] | None:
    i = start
    n = len(body)
    while i < n:
        j = body.find(delim, i)
        if j < 0:
            return None
        kind = _classify_delimiter(body, j, delim)
        if kind is not None:
            return j, kind
        i = j + 1
    return None


def _classify_delimiter(body: bytes, i: int, delim: bytes) -> str | None:
    """Return ``open`` or ``close`` when ``body[i:]`` is a real delimiter line.

    A hit has to sit at the start of the body or immediately after LF, and the
    bytes after the boundary have to be a line ending (open) or ``--`` plus a
    line ending (close). A longer token such as ``--boundary-1`` is not a
    match for ``--boundary``.
    """
    if body[i : i + len(delim)] != delim:
        return None
    if i > 0 and body[i - 1] != 0x0A:
        return None
    j = i + len(delim)
    if body[j : j + 2] == b"--":
        j += 2
        kind = "close"
    else:
        kind = "open"
    while j < len(body) and body[j] in (0x20, 0x09):
        j += 1
    if j >= len(body) or body[j] in (0x0D, 0x0A):
        return kind
    return None


def _skip_delimiter_line(body: bytes, dash_at: int, delim: bytes, kind: str) -> int:
    j = dash_at + len(delim)
    if kind == "close":
        j += 2
    while j < len(body) and body[j] in (0x20, 0x09):
        j += 1
    if j >= len(body):
        if kind == "close":
            return j
        raise ExecuteRequestError("unterminated multipart delimiter")
    if body[j : j + 2] == b"\r\n":
        return j + 2
    if body[j] == 0x0A:
        return j + 1
    raise ExecuteRequestError("malformed multipart delimiter")


def _payload_end_before_delimiter(body: bytes, dash_at: int) -> int:
    """Index where the part body ends: the introducing linebreak is the delimiter's.

    ``\\r\\n--boundary`` drops both bytes. A lone ``\\n`` drops one, which is
    how LF-only messages parse. A part in an LF-only message cannot end in a
    bare CR, because that CR would look like the first half of CRLF.
    """
    if dash_at >= 2 and body[dash_at - 2 : dash_at] == b"\r\n":
        return dash_at - 2
    if dash_at >= 1 and body[dash_at - 1] == 0x0A:
        return dash_at - 1
    if dash_at == 0:
        return 0
    raise ExecuteRequestError("malformed multipart delimiter")


def _read_header_block(body: bytes, start: int) -> tuple[int, bytes]:
    limit = min(len(body), start + _MAX_PART_HEADERS)
    i = start
    while i < limit:
        nl = body.find(b"\n", i, limit)
        if nl < 0:
            raise ExecuteRequestError("unterminated multipart headers")
        content_end = nl - 1 if nl > i and body[nl - 1] == 0x0D else nl
        if content_end == i:
            return nl + 1, body[start:i]
        i = nl + 1
    raise ExecuteRequestError("multipart headers exceed cap")


def _part_name_and_cte(header_bytes: bytes) -> tuple[str, str | None]:
    disposition: str | None = None
    cte: str | None = None
    for key, value in _unfold_header_fields(header_bytes):
        if key == "content-disposition":
            disposition = value
        elif key == "content-transfer-encoding":
            cte = value
    if disposition is None:
        raise ExecuteRequestError("missing part name")
    name = _disposition_name(disposition)
    if cte is None:
        return name, None
    token = cte.split(";", 1)[0].strip().lower()
    if not token:
        return name, None
    return name, token.split()[0]


def _unfold_header_fields(header_bytes: bytes) -> list[tuple[str, str]]:
    lines: list[str] = []
    for raw_line in header_bytes.split(b"\n"):
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        try:
            text = raw_line.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ExecuteRequestError("multipart headers must be ASCII") from exc
        if text.startswith((" ", "\t")):
            if not lines:
                raise ExecuteRequestError("malformed multipart header")
            lines[-1] = lines[-1] + " " + text.strip()
            continue
        if text:
            lines.append(text)
    fields: list[tuple[str, str]] = []
    for line in lines:
        if ":" not in line:
            raise ExecuteRequestError("malformed multipart header")
        name, value = line.split(":", 1)
        fields.append((name.strip().lower(), value.strip()))
    return fields


def _disposition_name(value: str) -> str:
    """``Content-Disposition`` ``name=`` (quoted or token). ``name*`` is not accepted."""
    found: str | None = None
    for item in _split_header_list(value):
        if "=" not in item:
            continue
        key, raw_value = item.split("=", 1)
        if key.lower() != "name":
            continue
        # Unquoted empty, or a token that starts with space or tab, is rejected
        # as "missing part name" (name=; name="code").
        # A quoted empty name is stored and a later name= can replace it.
        if raw_value == "" or (raw_value[0] != '"' and raw_value[0] in " \t"):
            raise ExecuteRequestError("missing part name")
        found = _unquote_param(raw_value)
    if not found:
        raise ExecuteRequestError("missing part name")
    return found


def _parse_meta_object(meta_bytes: bytes, forbidden_keys: tuple[str, ...] | frozenset[str]) -> dict[str, Any]:
    if len(meta_bytes) > MAX_META_BYTES:
        raise ExecuteRequestError("meta part exceeds size cap")
    try:
        obj = json.loads(meta_bytes.decode("utf-8"), parse_constant=reject_json_constant)
    except Exception as exc:
        raise ExecuteRequestError("invalid meta JSON") from exc
    if not isinstance(obj, dict):
        raise ExecuteRequestError("meta part must be a JSON object")
    for key in forbidden_keys:
        if key in obj:
            raise ExecuteRequestError(f"meta part must not include a {key!r} field", code=ec.INVALID_REQUEST)
    req_id = obj.get("id")
    timeout_ms = obj.get("timeout_ms")
    # 1e9999 survives parse_constant (that hook only sees NaN / Infinity
    # tokens) and becomes inf, which would crash allow_nan=False when echoed as id.
    # Checked before the field checks so it stays a body (JSON) error.
    reject_nonfinite_number(req_id)
    reject_nonfinite_number(timeout_ms)
    check_req_id(req_id)
    if timeout_ms is not None and (not isinstance(timeout_ms, (int, float)) or isinstance(timeout_ms, bool)):
        raise ExecuteRequestError("timeout_ms must be a scalar", code=ec.INVALID_REQUEST)
    return obj


def parse_multipart_vision(body: bytes, content_type: str) -> VisionRequestParts:
    """Boundary-scan vision multipart body and json.loads meta only."""
    named = _scan_multipart_body(body, content_type, _VISION_PART_NAMES)
    meta = _parse_meta_object(named["meta"], _VISION_FORBIDDEN_META_KEYS)
    return VisionRequestParts(
        req_id=meta.get("id"),
        helper=meta.get("helper"),
        timeout_ms=meta.get("timeout_ms"),
        params=meta.get("params"),
        file_path=meta.get("file_path"),
        image=named.get("image"),
    )


def parse_execute_request(body: bytes, content_type: str | None) -> ExecuteRequestParts:
    """MIME dispatch: multipart (long-term) vs JSON-object peel (transitional)."""
    if is_multipart_content_type(content_type):
        return parse_multipart_execute(body, content_type or "")
    # Transitional Collabora contract. Keep until kit ships multipart;
    # then delete this peel branch. Multipart is the long-term ingress;
    # imported here because json_peel imports this module at its top.
    from compute_service.json_peel import peel_execute_request

    return peel_execute_request(body)


def _load_cells_json_object(body: bytes, content_type: str | None) -> dict[str, Any]:
    """Decode one strict JSON object body; reject multipart, bad UTF-8, NaN/Infinity, and non-objects."""
    if is_multipart_content_type(content_type):
        raise ExecuteRequestError("multipart bodies are not accepted on this endpoint", code=ec.BAD_REQUEST_BODY)
    try:
        obj = json.loads(body.decode("utf-8"), parse_constant=reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ExecuteRequestError("Invalid JSON body", code=ec.BAD_REQUEST_BODY) from exc
    if not isinstance(obj, dict):
        raise ExecuteRequestError("Request body must be a JSON object", code=ec.BAD_REQUEST_BODY)
    return obj


def _parse_cells_req_id(obj: dict[str, Any]) -> str | int | None:
    req_id = obj.get("id")
    try:
        reject_nonfinite_number(req_id)
    except ExecuteRequestError as exc:
        raise ExecuteRequestError(str(exc), code=ec.BAD_REQUEST_BODY) from exc
    check_req_id(req_id)
    return req_id


def _require_json_int(value: Any, *, field: str, minimum: int | None = None, code: str = ec.BAD_REQUEST_BODY) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ExecuteRequestError(f"{field} must be an integer", code=code)
    if minimum is not None and value < minimum:
        raise ExecuteRequestError(f"{field} must be >= {minimum}", code=code)
    return value


def _parse_cell_pos(value: Any, *, field: str) -> CellPos:
    if not isinstance(value, list) or len(value) != 3:
        raise ExecuteRequestError(f"{field} must be a [sheet, row, col] list of 3 integers", code=ec.BAD_REQUEST_BODY)
    sheet = _require_json_int(value[0], field=f"{field}[0]", minimum=0)
    row = _require_json_int(value[1], field=f"{field}[1]", minimum=0)
    col = _require_json_int(value[2], field=f"{field}[2]", minimum=0)
    return (sheet, row, col)


def _parse_sorted_positions(value: Any, *, field: str, list_code: str = ec.BAD_REQUEST_BODY) -> tuple[CellPos, ...]:
    if not isinstance(value, list):
        raise ExecuteRequestError(f"{field} must be a list of cell positions", code=list_code)
    out: list[CellPos] = []
    prev: CellPos | None = None
    for item in value:
        pos = _parse_cell_pos(item, field=field)
        if prev is not None and pos <= prev:
            raise ExecuteRequestError(f"{field} must be strictly sorted row-major without duplicates", code=ec.CELLS_NOT_SORTED)
        out.append(pos)
        prev = pos
    return tuple(out)


def _parse_cell_op(raw: Any, move_srcs: set[CellPos], move_dsts: set[CellPos]) -> CellOp:
    """Parse one op from ``ops``.

    Error-code rule: any malformed cell position (wrong type, length, or
    coordinate) is ``BAD_REQUEST_BODY`` wherever it appears, and unsorted or
    duplicate ``waits_on`` entries are ``CELLS_NOT_SORTED``. Missing required
    keys, unknown ops, conflicting moves, and wrong-type non-position op fields
    are ``BAD_CELL_OP``.
    """
    if not isinstance(raw, dict):
        raise ExecuteRequestError("Each op must be a JSON object", code=ec.BAD_CELL_OP)
    op = raw.get("op")
    if op == "set":
        if "cell" not in raw:
            raise ExecuteRequestError("set op requires 'cell'", code=ec.BAD_CELL_OP)
        cell = _parse_cell_pos(raw["cell"], field="op.cell")
        code = raw.get("code")
        if not isinstance(code, str):
            raise ExecuteRequestError("set op requires string 'code'", code=ec.BAD_CELL_OP)
        raw_data = raw.get("data")
        if raw_data is None:
            data_json: bytes | None = None
        else:
            try:
                data_text = json.dumps(raw_data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            # json.dumps can refuse nesting that json.loads accepted (Python 3.14).
            except (ValueError, RecursionError) as exc:
                raise ExecuteRequestError("Invalid JSON value in set op 'data'", code=ec.BAD_REQUEST_BODY) from exc
            try:
                data_json = data_text.encode("utf-8")
            except UnicodeEncodeError:
                # Calc strings (OUString) can hold a lone UTF-16 surrogate, which UTF-8 cannot encode.
                # Re-encode this value with ASCII \u escapes so the op stays valid compact JSON and the
                # worker's json.loads recovers the same string, matching /v1/execute's raw forwarding.
                data_json = json.dumps(raw_data, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
        raw_timeout = raw.get("timeout_ms")
        timeout_ms = None if raw_timeout is None else _require_json_int(raw_timeout, field="op.timeout_ms", code=ec.BAD_CELL_OP)
        waits_on = _parse_sorted_positions(raw["waits_on"], field="op.waits_on", list_code=ec.BAD_CELL_OP) if "waits_on" in raw else ()
        seen = _require_json_int(raw["seen"], field="op.seen", minimum=0, code=ec.BAD_CELL_OP) if "seen" in raw else 0
        return SetCell(cell=cell, code=code, data_json=data_json, timeout_ms=timeout_ms, waits_on=waits_on, seen=seen)
    if op == "delete":
        if "cell" not in raw:
            raise ExecuteRequestError("delete op requires 'cell'", code=ec.BAD_CELL_OP)
        return DeleteCell(cell=_parse_cell_pos(raw["cell"], field="op.cell"))
    if op == "move":
        if "from" not in raw or "to" not in raw:
            raise ExecuteRequestError("move op requires 'from' and 'to'", code=ec.BAD_CELL_OP)
        src = _parse_cell_pos(raw["from"], field="op.from")
        dst = _parse_cell_pos(raw["to"], field="op.to")
        if src in move_srcs:
            raise ExecuteRequestError(f"Duplicate move source {list(src)}", code=ec.BAD_CELL_OP)
        if dst in move_dsts:
            raise ExecuteRequestError(f"Duplicate move target {list(dst)}", code=ec.BAD_CELL_OP)
        move_srcs.add(src)
        move_dsts.add(dst)
        return MoveCell(src=src, dst=dst)
    raise ExecuteRequestError(f"Unknown or missing cell op: {op!r}", code=ec.BAD_CELL_OP)


def parse_cells_sync(body: bytes, content_type: str | None) -> CellsSyncRequest:
    """Parse and validate a JSON body for ``POST /v1/session/sync``.

    ``null`` is accepted as absent/``None`` for ``cells``, ``init_script``,
    ``data``, and ``timeout_ms``, and refused for ``ops``, ``waits_on``,
    ``seen``, ``partial``, ``run``, and ``reset``.
    """
    obj = _load_cells_json_object(body, content_type)
    req_id = _parse_cells_req_id(obj)

    partial = obj.get("partial", False)
    if not isinstance(partial, bool):
        raise ExecuteRequestError("partial must be a boolean", code=ec.BAD_REQUEST_BODY)

    raw_cells = obj.get("cells")
    cells = None if raw_cells is None else _parse_sorted_positions(raw_cells, field="cells")

    ops: list[CellOp] = []
    if "ops" in obj:
        raw_ops = obj["ops"]
        if not isinstance(raw_ops, list):
            raise ExecuteRequestError("ops must be a list", code=ec.BAD_REQUEST_BODY)
        move_srcs: set[CellPos] = set()
        move_dsts: set[CellPos] = set()
        for raw_op in raw_ops:
            ops.append(_parse_cell_op(raw_op, move_srcs, move_dsts))

    raw_init = obj.get("init_script")
    if raw_init is not None and not isinstance(raw_init, str):
        raise ExecuteRequestError("init_script must be a string or null", code=ec.BAD_REQUEST_BODY)

    run = obj.get("run", False)
    if not isinstance(run, bool):
        raise ExecuteRequestError("run must be a boolean", code=ec.BAD_REQUEST_BODY)

    reset = obj.get("reset", False)
    if not isinstance(reset, bool):
        raise ExecuteRequestError("reset must be a boolean", code=ec.BAD_REQUEST_BODY)

    return CellsSyncRequest(
        req_id=req_id,
        partial=partial,
        cells=cells,
        ops=tuple(ops),
        init_script=raw_init,
        run=run,
        reset=reset,
    )


def parse_cells_results(body: bytes, content_type: str | None) -> CellsResultsRequest:
    """Parse and validate a JSON body for ``POST /v1/session/results``."""
    obj = _load_cells_json_object(body, content_type)
    req_id = _parse_cells_req_id(obj)
    if "after" not in obj:
        raise ExecuteRequestError("Missing required 'after'", code=ec.BAD_REQUEST_BODY)
    after = _require_json_int(obj["after"], field="after", minimum=0)
    return CellsResultsRequest(req_id=req_id, after=after)
