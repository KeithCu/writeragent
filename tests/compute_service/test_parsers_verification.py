# WriterAgent - Python Compute Service parser verification tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hypothesis verification for compute_service HTTP and worker parsers."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from compute_service import error_codes as ec
from compute_service.json_forward import (
    CellResult,
    CellsResultsReply,
    ExecuteRequestError,
    ExecuteRequestParts,
    SetCell,
    SyncStatus,
    dumps_cells_results,
    parse_cells_sync,
    parse_execute_request,
    parse_multipart_vision,
    scan_worker_result_json,
)
from tests.compute_service.multipart_encode import encode_multipart_execute, encode_multipart_vision
from tests.harness.vhs_budget import vhs_max_examples

_KNOWN_EXECUTE_KEYS = frozenset({"id", "code", "mode", "timeout_ms", "init_script", "session_id", "calc_settings", "data", "data_json"})
_RESULT_SCAN_KEYS = ("status", "result", "error", "images")

def _surrogate_text(max_size: int) -> st.SearchStrategy[str]:
    return st.one_of(
        st.text(max_size=max_size),
        st.text(alphabet=st.one_of(st.characters(codec="ascii"), st.characters(categories=("Cs",))), max_size=max_size),
    )


def _json_values(text: st.SearchStrategy[str]) -> st.SearchStrategy[Any]:
    return st.recursive(
        st.one_of(
            st.none(),
            st.booleans(),
            st.integers(min_value=-(10**18), max_value=10**18),
            st.floats(allow_nan=False, allow_infinity=False),
            text,
        ),
        lambda children: st.one_of(
            st.lists(children, max_size=4),
            st.dictionaries(text, children, max_size=4),
        ),
        max_leaves=12,
    )


_SURROGATE_TEXT = _surrogate_text(24)
_JSON_VALUES = _json_values(st.text(max_size=20))
_SURROGATE_JSON_VALUES = _json_values(_surrogate_text(20))

_REQ_IDS = st.one_of(st.none(), st.integers(min_value=-(10**12), max_value=10**12), st.text(max_size=20))
_SURROGATE_REQ_IDS = st.one_of(st.none(), st.integers(min_value=-(10**12), max_value=10**12), _SURROGATE_TEXT)
_TIMEOUT_MS = st.one_of(st.none(), st.integers(min_value=0, max_value=600_000), st.floats(min_value=0.0, max_value=600_000.0, allow_nan=False, allow_infinity=False))
_INDENTS = st.sampled_from((None, 0, 2, 4, "\t"))

_EXECUTE_DELIMITER_PIECES = (
    b"--wa-compute",
    b"--wa-compute--",
    b"\r\n",
    b"\n",
    b"\r",
    b"--",
    b" ",
    b"\x00",
    b"\xff",
)

_VISION_DELIMITER_PIECES = (
    b"--wa-vision",
    b"--wa-vision--",
    *_EXECUTE_DELIMITER_PIECES,
)

# Every placeholder piece stays a near miss (text before it on the same line, or
# a character after it extending the token). A bare placeholder could form a real
# delimiter line once replaced with ``--wa-compute``.
_NEAR_MISS_PLACEHOLDER = b"@@wa-compute"
_NEAR_MISS_PIECES = (
    b"x@@wa-compute",
    b"@@wa-compute-1",
    b"@@wa-computeX",
    b"@@wa-compute--x",
    b"\r\n",
    b"\n",
    b"\r",
    b"--",
    b" ",
    b"\x00",
    b"\xff",
)

_MUTATION_OPS = st.lists(
    st.tuples(
        st.sampled_from(("delete", "replace", "insert")),
        st.integers(min_value=0, max_value=10_000),
        st.integers(min_value=0, max_value=255),
    ),
    min_size=1,
    max_size=4,
)

_CELL_POS = st.tuples(
    st.integers(min_value=0, max_value=8),
    st.integers(min_value=0, max_value=200),
    st.integers(min_value=0, max_value=60),
)


def _delimiter_bytes(pieces: tuple[bytes, ...], *, max_size: int = 12) -> st.SearchStrategy[bytes]:
    return st.lists(st.sampled_from(pieces), max_size=max_size).map(b"".join)


def _swap_placeholder(value: bytes | None) -> bytes | None:
    return None if value is None else value.replace(_NEAR_MISS_PLACEHOLDER, b"--wa-compute")


def _execute_dict_strategy(*, text: st.SearchStrategy[str], req_id: st.SearchStrategy[Any], json_values: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, Any]]:
    @st.composite
    def _build(draw: st.DrawFn) -> dict[str, Any]:
        items: list[tuple[str, Any]] = [("code", draw(text))]
        if draw(st.booleans()):
            items.append(("data", draw(json_values)))
        if draw(st.booleans()):
            items.append(("id", draw(req_id)))
        if draw(st.booleans()):
            items.append(("timeout_ms", draw(_TIMEOUT_MS)))
        if draw(st.booleans()):
            items.append(("init_script", draw(st.one_of(st.none(), text))))
        if draw(st.booleans()):
            unknown_key = draw(text.filter(lambda k: k not in _KNOWN_EXECUTE_KEYS))
            items.append((unknown_key, draw(json_values)))
        return dict(draw(st.permutations(items)))

    return _build()


def _execute_meta_strategy() -> st.SearchStrategy[dict[str, Any]]:
    @st.composite
    def _build(draw: st.DrawFn) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if draw(st.booleans()):
            meta["id"] = draw(_REQ_IDS)
        if draw(st.booleans()):
            meta["timeout_ms"] = draw(_TIMEOUT_MS)
        if draw(st.booleans()):
            meta["session_id"] = draw(st.text(min_size=1, max_size=16))
        if draw(st.booleans()):
            meta["extra"] = draw(_JSON_VALUES)
        return meta

    return _build()


def _assert_execute_parts_match_json(body: bytes) -> None:
    expected = json.loads(body.decode("utf-8"))
    parts = parse_execute_request(body, "application/json")
    expected_timeout = expected.get("timeout_ms")
    expected_id = expected.get("id")
    assert parts.code == expected.get("code")
    assert parts.init_script == expected.get("init_script")
    assert parts.timeout_ms == expected_timeout
    assert type(parts.timeout_ms) is type(expected_timeout)
    assert parts.req_id == expected_id
    assert type(parts.req_id) is type(expected_id)
    if "data" in expected:
        assert parts.data_json is not None
        assert json.loads(parts.data_json.decode("utf-8")) == expected["data"]
    else:
        assert parts.data_json is None


def _mutate_bytes(base: bytes, ops: list[tuple[str, int, int]]) -> bytes:
    buf = bytearray(base)
    for kind, pos, value in ops:
        if kind == "delete":
            if buf:
                del buf[pos % len(buf)]
        elif kind == "replace":
            if buf:
                buf[pos % len(buf)] = value
        else:
            buf.insert(pos % (len(buf) + 1), value)
    return bytes(buf)


def _cell_sync_strategy() -> st.SearchStrategy[tuple[dict[str, Any], list[tuple[int, int, int]]]]:
    @st.composite
    def _build(draw: st.DrawFn) -> tuple[dict[str, Any], list[tuple[int, int, int]]]:
        positions = sorted(draw(st.lists(_CELL_POS, unique=True, max_size=6)))
        ops: list[dict[str, Any]] = []
        for pos in positions:
            op: dict[str, Any] = {"op": "set", "cell": list(pos), "code": draw(st.text(max_size=24))}
            if draw(st.booleans()):
                op["data"] = draw(_SURROGATE_JSON_VALUES)
            if draw(st.booleans()):
                op["timeout_ms"] = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=600_000)))
            if draw(st.booleans()):
                waits = sorted(draw(st.lists(_CELL_POS, unique=True, max_size=4)))
                op["waits_on"] = [list(w) for w in waits]
            if draw(st.booleans()):
                op["seen"] = draw(st.integers(min_value=0, max_value=10_000))
            ops.append(op)
        payload: dict[str, Any] = {"cells": [list(p) for p in positions], "ops": ops}
        if draw(st.booleans()):
            payload["id"] = draw(_REQ_IDS)
        if draw(st.booleans()):
            payload["partial"] = draw(st.booleans())
        if draw(st.booleans()):
            payload["init_script"] = draw(st.one_of(st.none(), st.text(max_size=24)))
        if draw(st.booleans()):
            payload["run"] = draw(st.booleans())
        if draw(st.booleans()):
            payload["reset"] = draw(st.booleans())
        return payload, positions

    return _build()


@given(
    payload=_execute_dict_strategy(text=st.text(max_size=24), req_id=_REQ_IDS, json_values=_JSON_VALUES),
    indent=_INDENTS,
    ensure_ascii=st.booleans(),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_json_execute_request_matches_json_loads(payload: dict[str, Any], indent: int | str | None, ensure_ascii: bool) -> None:
    body = json.dumps(payload, indent=indent, ensure_ascii=ensure_ascii, allow_nan=False).encode("utf-8")
    _assert_execute_parts_match_json(body)


@given(
    payload=_execute_dict_strategy(text=_SURROGATE_TEXT, req_id=_SURROGATE_REQ_IDS, json_values=_SURROGATE_JSON_VALUES),
    indent=_INDENTS,
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_json_execute_request_lone_surrogates_ensure_ascii(payload: dict[str, Any], indent: int | str | None) -> None:
    body = json.dumps(payload, indent=indent, ensure_ascii=True, allow_nan=False).encode("utf-8")
    _assert_execute_parts_match_json(body)


@given(
    meta=_execute_meta_strategy(),
    code=_delimiter_bytes(_EXECUTE_DELIMITER_PIECES),
    init_script=st.one_of(st.none(), _delimiter_bytes(_EXECUTE_DELIMITER_PIECES)),
    data_json=st.one_of(st.none(), _delimiter_bytes(_EXECUTE_DELIMITER_PIECES)),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_multipart_execute_round_trips_bytes(meta: dict[str, Any], code: bytes, init_script: bytes | None, data_json: bytes | None) -> None:
    content_type, body = encode_multipart_execute(meta, data_json, code=code, init_script=init_script)
    parts = parse_execute_request(body, content_type)
    assert parts.req_id == meta.get("id")
    assert parts.timeout_ms == meta.get("timeout_ms")
    assert parts.has_session_id == ("session_id" in meta)
    assert parts.code == code
    assert parts.init_script == init_script
    assert parts.data_json == data_json


@given(
    code=_delimiter_bytes(_NEAR_MISS_PIECES),
    init_script=st.one_of(st.none(), _delimiter_bytes(_NEAR_MISS_PIECES)),
    data_json=st.one_of(st.none(), _delimiter_bytes(_NEAR_MISS_PIECES)),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_multipart_execute_ignores_near_miss_boundaries(code: bytes, init_script: bytes | None, data_json: bytes | None) -> None:
    content_type, body = encode_multipart_execute({"id": 1}, data_json, code=code, init_script=init_script)
    swapped_body = body.replace(_NEAR_MISS_PLACEHOLDER, b"--wa-compute")
    parts = parse_execute_request(swapped_body, content_type)
    assert parts.code == _swap_placeholder(code)
    assert parts.init_script == _swap_placeholder(init_script)
    assert parts.data_json == _swap_placeholder(data_json)


@given(
    req_id=_REQ_IDS,
    helper=st.one_of(st.none(), st.text(max_size=16)),
    timeout_ms=_TIMEOUT_MS,
    params=st.one_of(st.none(), _JSON_VALUES),
    file_path=st.one_of(st.none(), st.text(max_size=24)),
    image=st.one_of(st.none(), _delimiter_bytes(_VISION_DELIMITER_PIECES)),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_multipart_vision_round_trips_bytes(req_id: Any, helper: str | None, timeout_ms: Any, params: Any, file_path: str | None, image: bytes | None) -> None:
    meta: dict[str, Any] = {}
    if req_id is not None:
        meta["id"] = req_id
    if helper is not None:
        meta["helper"] = helper
    if timeout_ms is not None:
        meta["timeout_ms"] = timeout_ms
    if params is not None:
        meta["params"] = params
    if file_path is not None:
        meta["file_path"] = file_path
    content_type, body = encode_multipart_vision(meta, image)
    parts = parse_multipart_vision(body, content_type)
    assert parts.req_id == meta.get("id")
    assert parts.helper == meta.get("helper")
    assert parts.timeout_ms == meta.get("timeout_ms")
    assert parts.params == meta.get("params")
    assert parts.file_path == meta.get("file_path")
    assert parts.image == image


@given(
    payload=_execute_dict_strategy(text=st.text(max_size=24), req_id=_REQ_IDS, json_values=_JSON_VALUES),
    ops=_MUTATION_OPS,
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_damaged_json_execute_body_returns_parts_or_error(payload: dict[str, Any], ops: list[tuple[str, int, int]]) -> None:
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    damaged = _mutate_bytes(body, ops)
    try:
        parts = parse_execute_request(damaged, "application/json")
    except ExecuteRequestError:
        return
    assert isinstance(parts, ExecuteRequestParts)


@given(
    meta=_execute_meta_strategy(),
    code=_delimiter_bytes(_EXECUTE_DELIMITER_PIECES, max_size=6),
    init_script=st.one_of(st.none(), _delimiter_bytes(_EXECUTE_DELIMITER_PIECES, max_size=6)),
    data_json=st.one_of(st.none(), _delimiter_bytes(_EXECUTE_DELIMITER_PIECES, max_size=6)),
    ops=_MUTATION_OPS,
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_damaged_multipart_execute_body_returns_parts_or_error(meta: dict[str, Any], code: bytes, init_script: bytes | None, data_json: bytes | None, ops: list[tuple[str, int, int]]) -> None:
    content_type, body = encode_multipart_execute(meta, data_json, code=code, init_script=init_script)
    damaged = _mutate_bytes(body, ops)
    try:
        parts = parse_execute_request(damaged, content_type)
    except ExecuteRequestError:
        return
    assert isinstance(parts, ExecuteRequestParts)


@given(sample=_cell_sync_strategy())
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_parse_cells_sync_round_trips_fields(sample: tuple[dict[str, Any], list[tuple[int, int, int]]]) -> None:
    payload, positions = sample
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    # Compare ops against json.loads(body) rather than the drawn dict because
    # json.loads joins a high and low surrogate drawn side by side into one char.
    expected_ops = json.loads(body.decode("utf-8"))["ops"]
    parsed = parse_cells_sync(body, "application/json")
    assert parsed.req_id == payload.get("id")
    assert parsed.partial == payload.get("partial", False)
    assert parsed.init_script == payload.get("init_script")
    assert parsed.run == payload.get("run", False)
    assert parsed.reset == payload.get("reset", False)
    assert parsed.cells == tuple(positions)
    assert len(parsed.ops) == len(expected_ops)
    for op, raw in zip(parsed.ops, expected_ops):
        assert isinstance(op, SetCell)
        assert op.cell == tuple(raw["cell"])
        assert op.code == raw["code"]
        expected_data = raw.get("data")
        if expected_data is None:
            assert op.data_json is None
        else:
            assert op.data_json is not None
            assert json.loads(op.data_json.decode("utf-8")) == expected_data
        assert op.timeout_ms == raw.get("timeout_ms")
        assert op.waits_on == tuple(tuple(w) for w in raw.get("waits_on", ()))
        assert op.seen == raw.get("seen", 0)


@given(
    positions=st.lists(_CELL_POS, unique=True, min_size=2, max_size=6).map(sorted),
    idx_a=st.integers(min_value=0, max_value=100),
    idx_b=st.integers(min_value=0, max_value=100),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_parse_cells_sync_swapped_positions_rejected(positions: list[tuple[int, int, int]], idx_a: int, idx_b: int) -> None:
    i = idx_a % len(positions)
    j = idx_b % len(positions)
    if i == j:
        j = (i + 1) % len(positions)
    swapped = list(positions)
    swapped[i], swapped[j] = swapped[j], swapped[i]
    body = json.dumps({"cells": [list(p) for p in swapped]}, allow_nan=False).encode("utf-8")
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(body, "application/json")
    assert exc_info.value.code == ec.CELLS_NOT_SORTED


@given(
    positions=st.lists(_CELL_POS, unique=True, min_size=1, max_size=6).map(sorted),
    idx=st.integers(min_value=0, max_value=100),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_parse_cells_sync_duplicate_position_rejected(positions: list[tuple[int, int, int]], idx: int) -> None:
    k = idx % len(positions)
    doubled = positions[:k] + [positions[k]] + positions[k:]
    body = json.dumps({"cells": [list(p) for p in doubled]}, allow_nan=False).encode("utf-8")
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(body, "application/json")
    assert exc_info.value.code == ec.CELLS_NOT_SORTED


@given(
    data=st.data(),
    indent=_INDENTS,
    ensure_ascii=st.booleans(),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_scan_worker_result_json_matches_json_loads(data: st.DataObject, indent: int | str | None, ensure_ascii: bool) -> None:
    items: list[tuple[str, Any]] = []
    if data.draw(st.booleans()):
        items.append(("status", data.draw(st.sampled_from(("ok", "error", "timeout")))))
    if data.draw(st.booleans()):
        items.append(("result", data.draw(_JSON_VALUES)))
    if data.draw(st.booleans()):
        items.append(("error", data.draw(st.text(max_size=40))))
    if data.draw(st.booleans()):
        items.append(("images", data.draw(st.lists(st.dictionaries(st.text(max_size=8), _JSON_VALUES, max_size=3), max_size=3))))
    if data.draw(st.booleans()):
        items.append(("id", data.draw(_REQ_IDS)))
    if data.draw(st.booleans()):
        extra_key = data.draw(st.text(max_size=12).filter(lambda k: k not in _RESULT_SCAN_KEYS and k != "id"))
        items.append((extra_key, data.draw(_JSON_VALUES)))
    obj = dict(data.draw(st.permutations(items)))
    buf = json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii, allow_nan=False).encode("utf-8")
    scanned = scan_worker_result_json(buf)
    expected_keys = {k for k in obj if k in _RESULT_SCAN_KEYS}
    assert set(scanned.keys()) == expected_keys
    for key, raw_value in scanned.items():
        assert json.loads(raw_value.decode("utf-8")) == obj[key]


@given(
    data=st.data(),
    status=st.sampled_from(("ok", "unknown_session", "out_of_order")),
    pass_id=st.one_of(st.none(), st.integers(min_value=0, max_value=10_000)),
    running=st.booleans(),
    count=st.integers(min_value=0, max_value=6),
)
@settings(max_examples=vhs_max_examples(60, 2500), deadline=None)
def test_hypothesis_dumps_cells_results_preserves_each_entry(data: st.DataObject, status: SyncStatus, pass_id: int | None, running: bool, count: int) -> None:
    entries: list[CellResult] = []
    raw_list: list[bytes] = []
    expected_values: list[Any] = []
    for seq in range(1, count + 1):
        cell = list(data.draw(_CELL_POS))
        use_raw = data.draw(st.booleans())
        if use_raw:
            value = data.draw(_JSON_VALUES)
            entry: CellResult = {"seq": seq, "pass_id": pass_id or 0, "cell": cell, "status": "ok"}
            if data.draw(st.booleans()):
                # Exercise replacing an existing "result" placeholder with raw bytes.
                entry["result"] = None
            raw_bytes = json.dumps(value, allow_nan=False).encode("utf-8")
            entries.append(entry)
            raw_list.append(raw_bytes)
            expected_values.append(value)
        else:
            err_status = data.draw(st.sampled_from(("error", "timeout", "skipped")))
            entry = {"seq": seq, "pass_id": pass_id or 0, "cell": cell, "status": err_status}
            if err_status == "error":
                entry["error"] = data.draw(st.text(max_size=30))
            entries.append(entry)
            raw_list.append(b"")
            expected_values.append(None)

    reply: CellsResultsReply = {"status": status, "pass_id": pass_id, "running": running, "results": entries}
    if data.draw(st.booleans()):
        req_id = data.draw(st.one_of(st.integers(min_value=-(10**12), max_value=10**12), st.text(max_size=16)))
        reply["id"] = req_id

    encoded = dumps_cells_results(reply, raw_list)
    expected = [{**entry, "result": value} if raw_bytes else entry for entry, raw_bytes, value in zip(entries, raw_list, expected_values)]
    # Compare bytes: json.loads keeps the last duplicate key, so it would hide a "result" written twice.
    assert encoded == json.dumps({**reply, "results": expected}, allow_nan=False).encode("utf-8")
