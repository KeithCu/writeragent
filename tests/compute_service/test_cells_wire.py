# WriterAgent - Python Compute Service geometric recalc wire tests
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Wire types, parsers, settings, error codes, and result splicing for /v1/session/sync and /v1/session/results."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from compute_service import error_codes as ec
from compute_service import json_forward
from compute_service.config import ComputeSettings, ConfigError, load_settings
from compute_service.json_forward import (
    CellsResultsReply,
    CellsResultsRequest,
    CellsSyncRequest,
    DeleteCell,
    ExecuteRequestError,
    MoveCell,
    SetCell,
    dumps_cells_results,
    parse_cells_results,
    parse_cells_sync,
    scan_worker_result_json,
)


_DEEP = b"[" * 200_000 + b"]" * 200_000


def _jbytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


# Happy path: design-doc example sync and results bodies

def test_parse_doc_pass1_and_pass2_examples() -> None:
    # Pass 1 step 2: refill sync 1 with five cells and three set ops, plus results poll 1
    sync1_body = (
        b'{"id":"cs-1","sync_id":1,'
        b'"cells":[[0,0,0],[0,2,0],[0,2,2],[0,4,2],[1,0,0]],'
        b'"ops":['
        b'{"op":"set","cell":[0,0,0],"code":"x = data * 2; x","data":5,"waits_on":[],"seen":0},'
        b'{"op":"set","cell":[0,2,0],"code":"y = x + 1; y","waits_on":[],"seen":0},'
        b'{"op":"set","cell":[0,2,2],"code":"float(sum(map(sum, data)))","data":[[1,2],[3,4]],"waits_on":[],"seen":0}],'
        b'"init_script":null,"run":false,"reset":false}'
    )
    req1 = parse_cells_sync(sync1_body, "application/json")
    assert req1 == CellsSyncRequest(
        req_id="cs-1",
        sync_id=1,
        cells=((0, 0, 0), (0, 2, 0), (0, 2, 2), (0, 4, 2), (1, 0, 0)),
        ops=(
            SetCell(cell=(0, 0, 0), code="x = data * 2; x", data_json=b"5", timeout_ms=None, waits_on=(), seen=0),
            SetCell(cell=(0, 2, 0), code="y = x + 1; y", data_json=None, timeout_ms=None, waits_on=(), seen=0),
            SetCell(cell=(0, 2, 2), code="float(sum(map(sum, data)))", data_json=b"[[1,2],[3,4]]", timeout_ms=None, waits_on=(), seen=0),
        ),
        init_script=None,
        run=False,
        reset=False,
    )

    poll1 = parse_cells_results(b'{"id":"cr-1","after":0}', "application/json")
    assert poll1 == CellsResultsRequest(req_id="cr-1", after=0)

    # Pass 1 step 3: off-screen Sheet2.A1 body arrives
    sync2_body = (
        b'{"id":"cs-2","sync_id":2,"cells":null,'
        b'"ops":[{"op":"set","cell":[1,0,0],"code":"x + y","waits_on":[],"seen":0}],'
        b'"init_script":null,"run":false,"reset":false}'
    )
    req2 = parse_cells_sync(sync2_body, "application/json")
    assert req2 == CellsSyncRequest(
        req_id="cs-2",
        sync_id=2,
        cells=None,
        ops=(SetCell(cell=(1, 0, 0), code="x + y", data_json=None, timeout_ms=None, waits_on=(), seen=0),),
        init_script=None,
        run=False,
        reset=False,
    )

    # Pass 1 step 4: C5 arrives with waits_on A1 and seen 1
    sync3_body = (
        b'{"id":"cs-3","sync_id":3,"cells":null,'
        b'"ops":[{"op":"set","cell":[0,4,2],"code":"data + 1","data":10,"waits_on":[[0,0,0]],"seen":1}],'
        b'"init_script":null,"run":false,"reset":false}'
    )
    req3 = parse_cells_sync(sync3_body, "application/json")
    assert req3 == CellsSyncRequest(
        req_id="cs-3",
        sync_id=3,
        cells=None,
        ops=(SetCell(cell=(0, 4, 2), code="data + 1", data_json=b"10", timeout_ms=None, waits_on=((0, 0, 0),), seen=1),),
        init_script=None,
        run=False,
        reset=False,
    )

    # Pass 2: edit B1 -> A1 sync 4, then C5 sync 5 with fresh data and seen 6
    sync4_body = (
        b'{"id":"cs-4","sync_id":4,"cells":null,'
        b'"ops":[{"op":"set","cell":[0,0,0],"code":"x = data * 2; x","data":6,"waits_on":[],"seen":5}],'
        b'"init_script":null,"run":false,"reset":false}'
    )
    req4 = parse_cells_sync(sync4_body, None)
    assert req4.sync_id == 4
    assert req4.ops == (SetCell(cell=(0, 0, 0), code="x = data * 2; x", data_json=b"6", timeout_ms=None, waits_on=(), seen=5),)

    sync5_body = (
        b'{"id":"cs-5","sync_id":5,"cells":null,'
        b'"ops":[{"op":"set","cell":[0,4,2],"code":"data + 1","data":12,"waits_on":[[0,0,0]],"seen":6}],'
        b'"init_script":null,"run":false,"reset":false}'
    )
    req5 = parse_cells_sync(sync5_body, "application/json")
    assert req5.sync_id == 5
    assert req5.ops == (SetCell(cell=(0, 4, 2), code="data + 1", data_json=b"12", timeout_ms=None, waits_on=((0, 0, 0),), seen=6),)


def test_parse_mixed_ops_and_chained_moves() -> None:
    body = _jbytes(
        {
            "id": "cs-9",
            "sync_id": 9,
            "cells": None,
            "ops": [
                {"op": "set", "cell": [0, 4, 2], "code": "data + 1", "data": 19, "timeout_ms": 30000, "waits_on": [[0, 0, 0]], "seen": 14},
                {"op": "delete", "cell": [0, 7, 0]},
                {"op": "move", "from": [0, 2, 0], "to": [0, 3, 0]},
                {"op": "move", "from": [0, 3, 0], "to": [0, 4, 0]},
            ],
            "init_script": "import pandas as pd",
            "run": True,
            "reset": True,
            "extra_ignored": {"nested": [1, 2]},
        }
    )
    req = parse_cells_sync(body, "application/json; charset=utf-8")
    assert req == CellsSyncRequest(
        req_id="cs-9",
        sync_id=9,
        cells=None,
        ops=(
            SetCell(cell=(0, 4, 2), code="data + 1", data_json=b"19", timeout_ms=30000, waits_on=((0, 0, 0),), seen=14),
            DeleteCell(cell=(0, 7, 0)),
            MoveCell(src=(0, 2, 0), dst=(0, 3, 0)),
            MoveCell(src=(0, 3, 0), dst=(0, 4, 0)),
        ),
        init_script="import pandas as pd",
        run=True,
        reset=True,
    )

    poll = parse_cells_results(_jbytes({"id": 7, "after": 14, "ignored": "x"}), None)
    assert poll == CellsResultsRequest(req_id=7, after=14)


# Happy path: defaults, data encoding, and unclamped timeout_ms

def test_parse_defaults() -> None:
    req = parse_cells_sync(b'{"sync_id": 1}', None)
    assert req == CellsSyncRequest(req_id=None, sync_id=1, cells=None, ops=(), init_script=None, run=False, reset=False)

    req_nulls = parse_cells_sync(
        _jbytes({"sync_id": 2, "cells": None, "init_script": None, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "1", "timeout_ms": None}]}),
        None,
    )
    assert req_nulls.cells is None
    assert req_nulls.init_script is None
    assert req_nulls.ops == (SetCell(cell=(0, 0, 0), code="1", data_json=None, timeout_ms=None, waits_on=(), seen=0),)

    poll = parse_cells_results(b'{"after": 0}', None)
    assert poll == CellsResultsRequest(req_id=None, after=0)


def test_parse_data_compact_utf8_and_null() -> None:
    cases: list[tuple[Any, bytes | None]] = [
        (None, None),
        (0, b"0"),
        (False, b"false"),
        ("", b'""'),
        ("café", '"café"'.encode("utf-8")),
        ([1, 2, 3], b"[1,2,3]"),
        ([[1, "α"], [3.5, None]], '[[1,"α"],[3.5,null]]'.encode("utf-8")),
    ]
    for data_val, expected in cases:
        body = _jbytes({"sync_id": 1, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "data", "data": data_val}]})
        req = parse_cells_sync(body, "application/json")
        op = req.ops[0]
        assert isinstance(op, SetCell)
        assert op.data_json == expected

    # Lone surrogate in set-op data falls back to \uXXXX escapes instead of failing the sync.
    surrogate_body = b'{"sync_id":1,"ops":[{"op":"set","cell":[0,0,0],"code":"data","data":"\\ud800"}]}'
    surrogate_req = parse_cells_sync(surrogate_body, "application/json")
    surrogate_op = surrogate_req.ops[0]
    assert isinstance(surrogate_op, SetCell)
    assert surrogate_op.data_json == rb'"\ud800"'
    assert json.loads(surrogate_op.data_json) == "\ud800"

    # timeout_ms is stored verbatim without clamping in the parser.
    huge_timeout = parse_cells_sync(_jbytes({"sync_id": 1, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "1", "timeout_ms": 9_999_999}]}), None)
    op = huge_timeout.ops[0]
    assert isinstance(op, SetCell)
    assert op.timeout_ms == 9_999_999


# Happy path: dumps_cells_results splicing

def test_dumps_cells_results_splices_raw_and_preserves_non_raw() -> None:
    raw_unicode = '"café"'.encode("utf-8")
    raw_grid = b"[[1,2],[3,4]]"
    reply: CellsResultsReply = {
        "id": "cr-2",
        "status": "ok",
        "pass_id": 1,
        "running": False,
        "results": [
            {"seq": 2, "pass_id": 1, "cell": [0, 2, 0], "status": "ok"},
            {"seq": 3, "pass_id": 1, "cell": [0, 2, 2], "status": "ok"},
            {"seq": 4, "pass_id": 1, "cell": [0, 4, 2], "status": "error", "error": "ZeroDivisionError"},
            {"seq": 5, "pass_id": 1, "cell": [1, 0, 0], "status": "skipped"},
        ],
    }
    encoded = dumps_cells_results(reply, [raw_unicode, raw_grid, b"", b""])
    # Exact raw bytes kept without re-dumping or re-escaping.
    assert raw_unicode in encoded
    assert raw_grid in encoded
    parsed = json.loads(encoded.decode("utf-8"))
    assert parsed == {
        "id": "cr-2",
        "status": "ok",
        "pass_id": 1,
        "running": False,
        "results": [
            {"seq": 2, "pass_id": 1, "cell": [0, 2, 0], "status": "ok", "result": "café"},
            {"seq": 3, "pass_id": 1, "cell": [0, 2, 2], "status": "ok", "result": [[1, 2], [3, 4]]},
            {"seq": 4, "pass_id": 1, "cell": [0, 4, 2], "status": "error", "error": "ZeroDivisionError"},
            {"seq": 5, "pass_id": 1, "cell": [1, 0, 0], "status": "skipped"},
        ],
    }
    # Caller's reply dicts were not mutated.
    assert "result" not in reply["results"][0]


def test_dumps_cells_results_byte_equal_and_edge_cases() -> None:
    reply: CellsResultsReply = {
        "id": "cr-3",
        "status": "ok",
        "pass_id": 4,
        "running": True,
        "results": [
            {"seq": 15, "pass_id": 4, "cell": [0, 0, 0], "status": "ok"},
            {"seq": 16, "pass_id": 4, "cell": [0, 1, 0], "status": "timeout", "error": "timed out"},
        ],
    }
    encoded = dumps_cells_results(reply, [b"18", b""])
    expected = json.dumps(
        {
            "id": "cr-3",
            "status": "ok",
            "pass_id": 4,
            "running": True,
            "results": [
                {"seq": 15, "pass_id": 4, "cell": [0, 0, 0], "status": "ok", "result": 18},
                {"seq": 16, "pass_id": 4, "cell": [0, 1, 0], "status": "timeout", "error": "timed out"},
            ],
        },
        allow_nan=False,
    ).encode("utf-8")
    assert encoded == expected

    # Empty results list and out_of_order status
    empty_reply: CellsResultsReply = {"status": "out_of_order", "pass_id": None, "running": False, "results": []}
    empty_out = dumps_cells_results(empty_reply, [])
    assert json.loads(empty_out) == empty_reply

    # Lone surrogates in non-raw fields are replaced with U+FFFD like dumps_response.
    surrogate_reply: CellsResultsReply = {
        "id": "bad-\ud83d",
        "status": "ok",
        "pass_id": 2,
        "running": False,
        "results": [
            {"seq": 1, "pass_id": 2, "cell": [0, 0, 0], "status": "ok"},
            {"seq": 2, "pass_id": 2, "cell": [0, 1, 0], "status": "error", "error": "err \ude00"},
        ],
    }
    surrogate_out = dumps_cells_results(surrogate_reply, [b"42", b""])
    assert rb"\ud83d" not in surrogate_out
    assert rb"\ude00" not in surrogate_out
    parsed_surr = json.loads(surrogate_out)
    assert parsed_surr["id"] == "bad-\ufffd"
    assert parsed_surr["results"][0]["result"] == 42
    assert parsed_surr["results"][1]["error"] == "err \ufffd"

    # Existing "result" placeholder key is replaced in-place.
    placeholder_reply: CellsResultsReply = {
        "status": "ok",
        "pass_id": 1,
        "running": False,
        "results": [{"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": None, "images": [{"format": "png", "data_b64": "AA=="}]}],
    }
    placeholder_out = dumps_cells_results(placeholder_reply, [b"null"])
    assert json.loads(placeholder_out)["results"][0]["result"] is None
    assert json.loads(placeholder_out)["results"][0]["images"] == [{"format": "png", "data_b64": "AA=="}]

    with pytest.raises(ValueError, match="raw length"):
        dumps_cells_results(empty_reply, [b"1"])


# Happy path: mirror settings and error codes

def test_mirror_settings_defaults_config_and_env(tmp_path: Path) -> None:
    defaults = ComputeSettings()
    assert defaults.max_mirror_cells == 20_000
    assert defaults.max_mirror_bytes == 256 * 1024 * 1024
    assert defaults.cell_wait_sec == 5.0
    assert defaults.results_poll_sec == 25.0
    assert defaults.mirror_idle_sec == 3600.0

    cfg = tmp_path / "compute.json"
    cfg.write_text(
        json.dumps(
            {
                "limits": {
                    "max_mirror_cells": 500,
                    "max_mirror_bytes": 1024,
                    "cell_wait_sec": 2.5,
                    "results_poll_sec": 10.0,
                    "mirror_idle_sec": 120.0,
                }
            }
        ),
        encoding="utf-8",
    )
    from_file = load_settings(config_path=cfg, environ={})
    assert from_file.max_mirror_cells == 500
    assert from_file.max_mirror_bytes == 1024
    assert from_file.cell_wait_sec == 2.5
    assert from_file.results_poll_sec == 10.0
    assert from_file.mirror_idle_sec == 120.0

    from_env = load_settings(
        config_path=cfg,
        environ={
            "PYTHON_COMPUTE_MAX_MIRROR_CELLS": "900",
            "PYTHON_COMPUTE_MAX_MIRROR_BYTES": "2048",
            "PYTHON_COMPUTE_CELL_WAIT_SEC": "3.5",
            "PYTHON_COMPUTE_RESULTS_POLL_SEC": "15.5",
            "PYTHON_COMPUTE_MIRROR_IDLE_SEC": "600",
        },
    )
    assert from_env.max_mirror_cells == 900
    assert from_env.max_mirror_bytes == 2048
    assert from_env.cell_wait_sec == 3.5
    assert from_env.results_poll_sec == 15.5
    assert from_env.mirror_idle_sec == 600.0

    # Example config file stays valid JSON and loads cleanly.
    example_path = Path(__file__).resolve().parents[2] / "compute_service" / "python-compute.example.json"
    example_data = json.loads(example_path.read_text(encoding="utf-8"))
    example_data.pop("auth", None)
    example_copy = tmp_path / "example.json"
    example_copy.write_text(json.dumps(example_data), encoding="utf-8")
    loaded_example = load_settings(config_path=example_copy, environ={})
    assert loaded_example.max_mirror_cells == 20_000
    assert loaded_example.max_mirror_bytes == 256 * 1024 * 1024


def test_mirror_error_codes_registered() -> None:
    assert ec.HTTP_STATUS[ec.MIRROR_TOO_LARGE] == "413 Payload Too Large"
    assert ec.HTTP_STATUS[ec.BAD_CELL_OP] == "400 Bad Request"
    assert ec.HTTP_STATUS[ec.CELLS_NOT_SORTED] == "400 Bad Request"


# Error cases: invalid mirror settings

@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("max_mirror_cells", 0),
        ("max_mirror_cells", -5),
        ("max_mirror_bytes", 0),
        ("max_mirror_bytes", -1),
        ("cell_wait_sec", 0.0),
        ("cell_wait_sec", -1.0),
        ("cell_wait_sec", float("inf")),
        ("cell_wait_sec", float("nan")),
        ("results_poll_sec", 0.0),
        ("results_poll_sec", -2.0),
        ("results_poll_sec", float("inf")),
        ("mirror_idle_sec", 0.0),
        ("mirror_idle_sec", -0.5),
        ("mirror_idle_sec", float("nan")),
    ],
)
def test_invalid_mirror_settings_rejected(field_name: str, bad_value: Any) -> None:
    with pytest.raises(ConfigError, match=field_name):
        ComputeSettings(**{field_name: bad_value})


@pytest.mark.parametrize(
    ("field_name", "raw_json"),
    [
        ("max_mirror_cells", '{"limits": {"max_mirror_cells": true}}'),
        ("max_mirror_bytes", '{"limits": {"max_mirror_bytes": 1.5}}'),
        ("cell_wait_sec", '{"limits": {"cell_wait_sec": true}}'),
        ("results_poll_sec", '{"limits": {"results_poll_sec": Infinity}}'),
        ("mirror_idle_sec", '{"limits": {"mirror_idle_sec": NaN}}'),
    ],
)
def test_invalid_mirror_settings_from_json_rejected(tmp_path: Path, field_name: str, raw_json: str) -> None:
    cfg = tmp_path / "bad.json"
    cfg.write_text(raw_json, encoding="utf-8")
    with pytest.raises(ConfigError, match=field_name):
        load_settings(config_path=cfg, environ={})


# Error cases: framing, JSON, and top-level fields

@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b'{"sync_id": 1}', "multipart/form-data; boundary=abc"),
        (b"[1, 2, 3]", "application/json"),
        (b'{"sync_id":', "application/json"),
        (b"\xff\xfe", "application/json"),
        (b'{"sync_id": NaN}', "application/json"),
        (b'{"sync_id": 1, "id": Infinity}', "application/json"),
        (b'{"sync_id": 1, "id": 1e9999}', "application/json"),
        (b'{"sync_id": 1, "ops": [{"op": "set", "cell": [0,0,0], "code": "1", "data": 1e9999}]}', "application/json"),
        (b"{}", "application/json"),
        (b'{"sync_id": 0}', "application/json"),
        (b'{"sync_id": -1}', "application/json"),
        (b'{"sync_id": true}', "application/json"),
        (b'{"sync_id": 1.0}', "application/json"),
        (b'{"sync_id": "1"}', "application/json"),
        (b'{"sync_id": null}', "application/json"),
        (b'{"sync_id": 1, "init_script": 123}', "application/json"),
        (b'{"sync_id": 1, "run": "true"}', "application/json"),
        (b'{"sync_id": 1, "run": 1}', "application/json"),
        (b'{"sync_id": 1, "reset": 0}', "application/json"),
        (b'{"sync_id": 1, "ops": null}', "application/json"),
        (b'{"sync_id": 1, "cells": "A1"}', "application/json"),
        (b'{"sync_id": 1, "x": ' + _DEEP + b"}", "application/json"),
    ],
)
def test_sync_bad_body_and_top_level_fields(body: bytes, content_type: str) -> None:
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(body, content_type)
    assert exc_info.value.code == ec.BAD_REQUEST_BODY


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b'{"after": 0}', "multipart/form-data; boundary=abc"),
        (b"[]", "application/json"),
        (b"{bad", "application/json"),
        (b"\xff", "application/json"),
        (b'{"after": NaN}', "application/json"),
        (b"{}", "application/json"),
        (b'{"after": -1}', "application/json"),
        (b'{"after": false}', "application/json"),
        (b'{"after": 0.0}', "application/json"),
        (b'{"after": "0"}', "application/json"),
        (b'{"after": null}', "application/json"),
        (b'{"after": 0, "x": ' + _DEEP + b"}", "application/json"),
    ],
)
def test_results_bad_body_and_fields(body: bytes, content_type: str) -> None:
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_results(body, content_type)
    assert exc_info.value.code == ec.BAD_REQUEST_BODY


def test_set_data_redump_recursion_is_bad_request_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _jbytes({"sync_id": 1, "ops": [{"op": "set", "cell": [0, 0, 0], "code": "1", "data": [[1]]}]})

    def _too_deep(*_args: Any, **_kwargs: Any) -> str:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(json_forward.json, "dumps", _too_deep)
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(body, "application/json")
    assert exc_info.value.code == ec.BAD_REQUEST_BODY


@pytest.mark.parametrize("bad_id", [True, [1], {"a": 1}, 1.5])
def test_bad_req_id_rejected(bad_id: Any) -> None:
    with pytest.raises(ExecuteRequestError) as exc_sync:
        parse_cells_sync(_jbytes({"id": bad_id, "sync_id": 1}), "application/json")
    assert exc_sync.value.code == ec.INVALID_REQUEST

    with pytest.raises(ExecuteRequestError) as exc_res:
        parse_cells_results(_jbytes({"id": bad_id, "after": 0}), "application/json")
    assert exc_res.value.code == ec.INVALID_REQUEST


# Error cases: bad positions and sorting

@pytest.mark.parametrize(
    "bad_pos",
    [
        "A1",
        None,
        [-1, 0, 0],
        [0, -1, 0],
        [0, 0, -1],
        [0, 0],
        [0, 0, 0, 0],
        [True, 0, 0],
        [0, 1.0, 0],
        [0, 0, "0"],
        [0, None, 0],
    ],
)
def test_bad_cell_positions_rejected(bad_pos: Any) -> None:
    with pytest.raises(ExecuteRequestError) as exc_cells:
        parse_cells_sync(_jbytes({"sync_id": 1, "cells": [bad_pos]}), "application/json")
    assert exc_cells.value.code == ec.BAD_REQUEST_BODY

    with pytest.raises(ExecuteRequestError) as exc_op:
        parse_cells_sync(_jbytes({"sync_id": 1, "ops": [{"op": "set", "cell": bad_pos, "code": "1"}]}), "application/json")
    assert exc_op.value.code == ec.BAD_REQUEST_BODY

    with pytest.raises(ExecuteRequestError) as exc_move:
        parse_cells_sync(_jbytes({"sync_id": 1, "ops": [{"op": "move", "from": [0, 0, 0], "to": bad_pos}]}), "application/json")
    assert exc_move.value.code == ec.BAD_REQUEST_BODY


@pytest.mark.parametrize(
    "payload",
    [
        {"sync_id": 1, "cells": [[0, 1, 0], [0, 0, 0]]},
        {"sync_id": 1, "cells": [[1, 0, 0], [0, 9, 9]]},
        {"sync_id": 1, "cells": [[0, 0, 0], [0, 0, 0]]},
        {"sync_id": 1, "ops": [{"op": "set", "cell": [0, 2, 0], "code": "1", "waits_on": [[0, 1, 0], [0, 0, 0]]}]},
        {"sync_id": 1, "ops": [{"op": "set", "cell": [0, 2, 0], "code": "1", "waits_on": [[0, 0, 0], [0, 0, 0]]}]},
    ],
)
def test_unsorted_or_duplicate_positions_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(_jbytes(payload), "application/json")
    assert exc_info.value.code == ec.CELLS_NOT_SORTED


# Error cases: bad cell ops

@pytest.mark.parametrize(
    "ops",
    [
        ["not-an-object"],
        [{"cell": [0, 0, 0]}],
        [{"op": "rename", "cell": [0, 0, 0]}],
        [{"op": "set", "code": "1"}],
        [{"op": "set", "cell": [0, 0, 0]}],
        [{"op": "set", "cell": [0, 0, 0], "code": 123}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "seen": True}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "seen": -1}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "seen": None}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "timeout_ms": True}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "timeout_ms": 1.5}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "timeout_ms": "100"}],
        [{"op": "set", "cell": [0, 0, 0], "code": "1", "waits_on": None}],
        [{"op": "delete"}],
        [{"op": "move", "from": [0, 0, 0]}],
        [{"op": "move", "to": [0, 1, 0]}],
        [
            {"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]},
            {"op": "move", "from": [0, 0, 0], "to": [0, 2, 0]},
        ],
        [
            {"op": "move", "from": [0, 0, 0], "to": [0, 2, 0]},
            {"op": "move", "from": [0, 1, 0], "to": [0, 2, 0]},
        ],
    ],
)
def test_bad_cell_ops_rejected(ops: list[Any]) -> None:
    with pytest.raises(ExecuteRequestError) as exc_info:
        parse_cells_sync(_jbytes({"sync_id": 1, "ops": ops}), "application/json")
    assert exc_info.value.code == ec.BAD_CELL_OP


# Worker result_json scanner (inverse of dumps_cells_results splicing)

def test_scan_worker_result_json_escapes_nested_strings_and_key_order() -> None:
    # Arbitrary key order, escaped quotes/backslashes, and braces/brackets inside nested strings
    raw_result = rb'{"k": "a \"quoted\" \\\\ } ] [ { end", "grid": [[1, 2], ["x}\\", null]]}'
    payload = (
        b'  { "stdout": "ignored } \\" text", '
        b'"images": [{"format": "png", "data_b64": "AAAA"}], '
        b'"result": ' + raw_result + b', '
        b'"status": "ok" }  '
    )
    fields = scan_worker_result_json(payload)
    assert fields == {
        "status": b'"ok"',
        "result": raw_result,
        "images": b'[{"format": "png", "data_b64": "AAAA"}]',
    }
    # Empty object returns empty dict; error key extracted alongside status
    assert scan_worker_result_json(b"{}") == {}
    err_fields = scan_worker_result_json(rb'{"error": "bad \\\"quote\\\"", "status": "error"}')
    assert json.loads(err_fields["error"].decode("utf-8")) == 'bad \\"quote\\"'
    assert json.loads(err_fields["status"].decode("utf-8")) == "error"


@pytest.mark.parametrize(
    "bad_body",
    [
        b"",
        b"[]",
        b'{"status": "ok"',
        b'{"status" "ok"}',
        b'{"status": "unterminated',
        b'{"status": "trailing-escape\\',
        b'{"status": [1, 2}',
        b'{"status": "ok"} trailing',
        b'{} extra',
    ],
)
def test_scan_worker_result_json_rejects_malformed(bad_body: bytes) -> None:
    with pytest.raises(ValueError):
        scan_worker_result_json(bad_body)
