# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the real compute-service random mix harness, record checker, and replay."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any

import pytest

from compute_service.formula_mirror import GeometricSessionManager
from compute_service.json_forward import CellsResultsReply, CellsResultsRequest, CellsSyncReply, CellsSyncRequest
from compute_service.worker_base import BaseProcessPool
from tests.harness import compute_mix
from tests.harness.compute_mix import (
    check_record,
    encode_real_dep_data,
    eval_real_cell,
    format_failure,
    format_summary,
    make_real_cell_code,
    make_shared_cell_code,
    replay_record,
    run_mix,
)
from tests.harness.compute_raw_client import ROUGH_KINDS
from tests.harness.compute_sim import ClientCell, SheetClient, plain_run
from tests.harness.order_runs import planted


def _write_record(tmp_path: Path, lines: list[dict[str, Any]], name: str = "record.jsonl") -> Path:
    path = tmp_path / name
    with path.open("w", encoding="utf-8") as fh:
        for idx, line in enumerate(lines):
            rec = {"counter": idx, **line}
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return path


def _shared_req(req_id: str, name: str, t: float) -> dict[str, Any]:
    return {"t": t, "kind": "req", "req_id": req_id, "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": make_shared_cell_code(name), "timeout_ms": 5000}}


def _shared_rep(req_id: str, seen: list[str], t: float, *, status: str = "ok", session_reset: bool = False) -> dict[str, Any]:
    reply: dict[str, Any] = {"status": status}
    if status == "ok":
        reply["result"] = seen
    if session_reset:
        reply["session_reset"] = True
    return {"t": t, "kind": "reply", "req_id": req_id, "workbook": "shared-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.005, "reply": reply}


def _expected_two_cells(init_script: str | None = None) -> tuple[str, str, dict[tuple[int, int, int], str]]:
    c0 = make_real_cell_code("v0", 1)
    c1 = make_real_cell_code("v1", 2)
    cells = {
        (0, 0, 0): ClientCell(code=c0, deps=()),
        (0, 1, 0): ClientCell(code=c1, deps=((0, 0, 0),)),
    }
    expected = plain_run(cells, init_script, eval_cell=eval_real_cell, encode_data=encode_real_dep_data)
    return c0, c1, expected


def _good_record_lines() -> list[dict[str, Any]]:
    c0, c1, expected = _expected_two_cells(None)
    v0_val = expected[(0, 0, 0)]
    v1_val = expected[(0, 1, 0)]
    return [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 10.0, "workbooks": 1, "workers": 2, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {"t": 0.1, "kind": "proc", "phase": "start", "pid": 100, "workers": 2, "fds": 20, "threads": 14},
        # Initial snapshot of wb-0 with 2 cells.
        {
            "t": 0.2,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {
                "partial": False,
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": c1, "data": [[v0_val]], "waits_on": [[0, 0, 0]], "seen": 0},
                ],
                "init_script": None,
                "run": False,
                "reset": False,
            },
        },
        {"t": 0.21, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        # Transient error during trouble before quiet point (allowed).
        {"t": 0.3, "kind": "req", "req_id": "p1", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {
            "t": 0.31,
            "kind": "reply",
            "req_id": "p1",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {"status": "ok", "pass_id": 1, "running": False, "results": [{"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "error", "error": "WORKER_CRASHED"}]},
        },
        # Quiet point: recovery run + lost poll reply + retry poll returning clean results.
        {"t": 1.0, "kind": "quiet_start", "quiet_id": 1, "workbook": "wb-0"},
        {
            "t": 1.01,
            "kind": "req",
            "req_id": "s2",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": True, "ops": [], "init_script": None, "run": True, "reset": False},
        },
        {"t": 1.02, "kind": "reply", "req_id": "s2", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 2, "started": True, "missing": []}},
        # Dropped poll reply (lost reply) followed by retry with same after=1.
        {"t": 1.03, "kind": "req", "req_id": "p2", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 1}},
        {
            "t": 1.04,
            "kind": "reply",
            "req_id": "p2",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "dropped": True,
            "reply": {"status": "ok", "pass_id": 2, "running": True, "results": [{"seq": 2, "pass_id": 2, "cell": [0, 0, 0], "status": "ok", "result": v0_val}]},
        },
        {"t": 1.05, "kind": "req", "req_id": "p3", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 1}},
        {
            "t": 1.06,
            "kind": "reply",
            "req_id": "p3",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {
                "status": "ok",
                "pass_id": 2,
                "running": False,
                "results": [
                    {"seq": 2, "pass_id": 2, "cell": [0, 0, 0], "status": "ok", "result": v0_val},
                    {"seq": 3, "pass_id": 2, "cell": [0, 1, 0], "status": "ok", "result": v1_val},
                ],
            },
        },
        {"t": 1.07, "kind": "quiet_end", "quiet_id": 1, "workbook": "wb-0", "quiet": True},
        # Shared session: ok call sh_1 -> 503 call sh_2 -> ok call sh_3 seeing sh_1 -> kill -> ok call sh_4 seeing [].
        {"t": 2.0, "kind": "req", "req_id": "sh1", "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": make_shared_cell_code("sh_1"), "timeout_ms": 5000}},
        {"t": 2.01, "kind": "reply", "req_id": "sh1", "workbook": "shared-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "result": []}},
        {"t": 2.1, "kind": "req", "req_id": "sh2", "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 1.0, "body": {"code": make_shared_cell_code("sh_2"), "timeout_ms": 1000}},
        {"t": 2.2, "kind": "reply", "req_id": "sh2", "workbook": "shared-0", "route": "/v1/execute", "status": 503, "duration_sec": 0.1, "reply": {"status": "error", "code": "WORKER_POOL_BUSY"}},
        {"t": 2.3, "kind": "req", "req_id": "sh3", "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": make_shared_cell_code("sh_3"), "timeout_ms": 5000}},
        {"t": 2.31, "kind": "reply", "req_id": "sh3", "workbook": "shared-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "result": ["sh_1"]}},
        {"t": 2.4, "kind": "trouble", "action": "kill", "workbook": None, "phase": "start"},
        {"t": 2.9, "kind": "trouble", "action": "kill", "workbook": None, "phase": "done"},
        {"t": 3.0, "kind": "req", "req_id": "sh4", "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": make_shared_cell_code("sh_4"), "timeout_ms": 5000}},
        {"t": 3.01, "kind": "reply", "req_id": "sh4", "workbook": "shared-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "result": [], "session_reset": True}},
        # Health and proc snapshots.
        {"t": 4.0, "kind": "health", "probes_total": 40, "probes_failed": 0, "max_ms": 18.2, "p95_ms": 5.1, "failures": []},
        {"t": 14.0, "kind": "proc", "phase": "idle", "pid": 100, "workers": 2, "fds": 23, "threads": 17},
        {"t": 14.5, "kind": "proc", "phase": "stopped", "pid": 100, "workers": 0, "remaining_pids": []},
    ]


def test_check_record_good_record_passes(tmp_path: Path) -> None:
    path = _write_record(tmp_path, _good_record_lines())
    assert check_record(path) == []


def test_check_record_breaks_check1_plain_run(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("req_id") == "p3" and line.get("kind") == "reply":
            line["reply"]["results"][1]["result"] = "deadbeef00000000"
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert len(failures) == 1
    assert failures[0].check == "check1_plain_run"
    assert failures[0].workbook == "wb-0"
    rendered = format_failure(failures[0], path)
    assert "check1_plain_run" in rendered
    assert "wb-0" in rendered
    assert str(path) in rendered
    assert len(failures[0].relevant_lines) <= 40


def test_check_record_breaks_check2_missing_answer(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("req_id") == "p3" and line.get("kind") == "reply":
            line["reply"]["results"] = [line["reply"]["results"][0]]
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert any(f.check == "check2_answers_and_seq" and "missing an answer" in f.message for f in failures)


def test_check_record_breaks_check2_seq_regression(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("req_id") == "p3" and line.get("kind") == "reply":
            line["reply"]["results"][1]["seq"] = 2
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert any(f.check == "check2_answers_and_seq" and "not strictly greater" in f.message for f in failures)


def test_check_record_breaks_check2_quiet_too_slow(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("kind") == "quiet_end":
            line["t"] = 25.0
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert any(f.check == "check2_answers_and_seq" and "20s" in f.message for f in failures)


def test_check_record_breaks_check3_shared_lost_name(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("req_id") == "sh3" and line.get("kind") == "reply":
            line["reply"]["result"] = []
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert len(failures) == 1
    assert failures[0].check == "check3_shared_names"
    assert failures[0].workbook == "shared-0"
    assert "sh_1" in failures[0].message


def test_check_record_shared_names_with_many_resets(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 1, "seconds": 1.0, "workbooks": 0, "workers": 1, "worker_max_tasks": 50, "shared_session": "shared-0"},
    ]
    epoch_names: list[str] = []
    for idx in range(3000):
        name = f"sh_{idx}"
        reset = idx % 50 == 0
        if reset:
            epoch_names = []
        seen = [n for n in epoch_names if not (idx == 1525 and n == "sh_1510")]
        t = idx * 0.01
        lines.append({"t": t, "kind": "req", "req_id": f"sh{idx}", "workbook": "shared-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": make_shared_cell_code(name), "timeout_ms": 5000}})
        reply: dict[str, Any] = {"status": "ok", "result": seen}
        if reset:
            reply["session_reset"] = True
        lines.append({"t": t + 0.005, "kind": "reply", "req_id": f"sh{idx}", "workbook": "shared-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.005, "reply": reply})
        epoch_names.append(name)

    failures = check_record(_write_record(tmp_path, lines))
    assert len(failures) == 1
    assert failures[0].check == "check3_shared_names"
    assert failures[0].workbook == "shared-0"
    assert "sh1525" in failures[0].message
    assert "sh_1510" in failures[0].message


def test_check_record_shared_names_kill_window_without_reset(tmp_path: Path) -> None:
    # Explicit counters keep sh2 starting inside the kill window (7 < 8) and sh3 starting at its end (8 == 8).
    raw = [
        {"counter": 0, "t": 0.0, "kind": "header", "seed": 1, "seconds": 1.0, "workbooks": 0, "workers": 1, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {"counter": 1, **_shared_req("sh1", "sh_1", 0.1)},
        {"counter": 2, **_shared_rep("sh1", [], 0.11)},
        {"counter": 3, "t": 0.2, "kind": "trouble", "action": "kill", "workbook": None, "phase": "start"},
        {"counter": 7, **_shared_req("sh2", "sh_2", 0.24)},
        {"counter": 8, "t": 0.25, "kind": "trouble", "action": "kill", "workbook": None, "phase": "done"},
        {"counter": 8, **_shared_req("sh3", "sh_3", 0.25)},
        {"counter": 9, **_shared_rep("sh2", [], 0.26)},
        {"counter": 10, **_shared_rep("sh3", [], 0.31)},
        {"counter": 11, **_shared_req("sh4", "sh_4", 0.4)},
        {"counter": 12, **_shared_rep("sh4", [], 0.41)},
    ]
    path = tmp_path / "kill_overlap.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for rec in raw:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    failures = check_record(path)
    assert len(failures) == 1
    assert failures[0].check == "check3_shared_names"
    assert failures[0].workbook == "shared-0"
    assert "sh4" in failures[0].message
    assert "sh_3" in failures[0].message


def test_check_record_shared_names_skips_overlap_and_failed_reset(tmp_path: Path) -> None:
    lines = [
        {"t": 0.0, "kind": "header", "seed": 1, "seconds": 1.0, "workbooks": 0, "workers": 1, "worker_max_tasks": 50, "shared_session": "shared-0"},
        _shared_req("sh1", "sh_1", 0.1),
        _shared_req("sh2", "sh_2", 0.11),
        _shared_rep("sh1", [], 0.12),
        _shared_rep("sh2", [], 0.13),
        _shared_req("sh3", "sh_3", 0.2),
        _shared_rep("sh3", [], 0.21, status="error", session_reset=True),
        _shared_req("sh4", "sh_4", 0.3),
        _shared_rep("sh4", [], 0.31),
    ]
    assert check_record(_write_record(tmp_path, lines)) == []


def test_check_record_breaks_check4_503_name_appeared(tmp_path: Path) -> None:
    lines = _good_record_lines()
    for line in lines:
        if line.get("req_id") == "sh3" and line.get("kind") == "reply":
            line["reply"]["result"] = ["sh_1", "sh_2"]
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    assert len(failures) == 1
    assert failures[0].check == "check4_503_never_ran"
    assert "sh_2" in failures[0].message


def test_check_record_breaks_check5_slow_reply_missing_reply_and_health(tmp_path: Path) -> None:
    # 1. Slow reply past timeout_sec + 10s.
    lines_slow = _good_record_lines()
    for line in lines_slow:
        if line.get("req_id") == "sh1" and line.get("kind") == "reply":
            line["duration_sec"] = 16.5
    f_slow = check_record(_write_record(tmp_path, lines_slow, "slow.jsonl"))
    assert any(f.check == "check5_reply_timing" and "sh1" in f.message for f in f_slow)

    # 2. Request with no reply.
    lines_missing = [line for line in _good_record_lines() if not (line.get("req_id") == "sh4" and line.get("kind") == "reply")]
    f_missing = check_record(_write_record(tmp_path, lines_missing, "missing.jsonl"))
    assert any(f.check == "check5_reply_timing" and "never received a reply" in f.message for f in f_missing)

    # 3. /health slower than 2 seconds.
    lines_health = _good_record_lines()
    for line in lines_health:
        if line.get("kind") == "health":
            line["max_ms"] = 2500.0
    f_health = check_record(_write_record(tmp_path, lines_health, "health.jsonl"))
    assert any(f.check == "check5_reply_timing" and "/health" in f.message for f in f_health)


def test_check_record_breaks_check6_leftovers(tmp_path: Path) -> None:
    # Excess workers, fds, threads at idle + worker left after stop.
    lines = _good_record_lines()
    for line in lines:
        if line.get("kind") == "proc" and line.get("phase") == "idle":
            line["workers"] = 3
            line["fds"] = 26
            line["threads"] = 20
        elif line.get("kind") == "proc" and line.get("phase") == "stopped":
            line["workers"] = 1
            line["remaining_pids"] = [999]
    failures = check_record(_write_record(tmp_path, lines))
    c6 = [f for f in failures if f.check == "check6_nothing_left_over"]
    assert len(c6) == 4


def test_check_record_allows_move_and_unknown_session(tmp_path: Path) -> None:
    c0 = make_real_cell_code("v0", 1)
    expected = plain_run({(0, 1, 0): ClientCell(code=c0, deps=())}, None, eval_cell=eval_real_cell, encode_data=encode_real_dep_data)
    good_val = expected[(0, 1, 0)]
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 1, "seconds": 5.0, "workbooks": 1, "workers": 2, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {
            "t": 0.1,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": False, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0}], "init_script": None, "run": False, "reset": False},
        },
        {"t": 0.11, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        {
            "t": 0.21,
            "kind": "req",
            "req_id": "s_move",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": True, "ops": [{"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]}], "init_script": None, "run": False, "reset": False},
        },
        {"t": 0.22, "kind": "reply", "req_id": "s_move", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 2, "started": True, "missing": []}},
        # unknown_session resets seq floor back to 0, then full resend restarts seq at 1 cleanly.
        {"t": 0.3, "kind": "req", "req_id": "p_unk", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {"t": 0.31, "kind": "reply", "req_id": "p_unk", "workbook": "wb-0", "route": "/v1/session/results", "status": 200, "duration_sec": 0.01, "reply": {"status": "unknown_session", "pass_id": None, "running": False, "results": []}},
        {"t": 0.4, "kind": "quiet_start", "quiet_id": 1, "workbook": "wb-0"},
        {
            "t": 0.41,
            "kind": "req",
            "req_id": "s_refill",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": False, "cells": [[0, 1, 0]], "ops": [{"op": "set", "cell": [0, 1, 0], "code": c0, "waits_on": [], "seen": 0}], "init_script": None, "run": True, "reset": False},
        },
        {"t": 0.42, "kind": "reply", "req_id": "s_refill", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        {"t": 0.43, "kind": "req", "req_id": "p_ok", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {
            "t": 0.44,
            "kind": "reply",
            "req_id": "p_ok",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {"status": "ok", "pass_id": 1, "running": False, "results": [{"seq": 1, "pass_id": 1, "cell": [0, 1, 0], "status": "ok", "result": good_val}]},
        },
        {"t": 0.45, "kind": "quiet_end", "quiet_id": 1, "workbook": "wb-0", "quiet": True},
    ]
    assert check_record(_write_record(tmp_path, lines)) == []


def test_check_record_allows_repoll_after_move_rekeys_cell(tmp_path: Path) -> None:
    """A lost poll reply followed by a move is retried; the rekeyed cell keeps the same seq/pass_id."""
    c0 = make_real_cell_code("v0", 1)
    expected = plain_run({(0, 1, 0): ClientCell(code=c0, deps=())}, None, eval_cell=eval_real_cell, encode_data=encode_real_dep_data)
    good_val = expected[(0, 1, 0)]
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 1, "seconds": 5.0, "workbooks": 1, "workers": 3, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {
            "t": 0.1,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": False, "cells": [[0, 0, 0]], "ops": [{"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0}], "init_script": None, "run": False, "reset": False},
        },
        {"t": 0.11, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        {"t": 0.2, "kind": "req", "req_id": "p_stale", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {
            "t": 0.21,
            "kind": "reply",
            "req_id": "p_stale",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "dropped": True,
            "reply": {"status": "ok", "pass_id": 1, "running": False, "results": [{"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": good_val}]},
        },
        {
            "t": 0.22,
            "kind": "req",
            "req_id": "s_move",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": True, "ops": [{"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]}], "init_script": None, "run": False, "reset": False},
        },
        {"t": 0.23, "kind": "reply", "req_id": "s_move", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": False, "missing": []}},
        # Retry poll with after=0 after the lost reply receives seq=1 rekeyed to the moved cell position [0, 1, 0].
        {"t": 0.24, "kind": "quiet_start", "quiet_id": 1, "workbook": "wb-0"},
        {"t": 0.25, "kind": "req", "req_id": "p_again", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {
            "t": 0.26,
            "kind": "reply",
            "req_id": "p_again",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {"status": "ok", "pass_id": 1, "running": False, "results": [{"seq": 1, "pass_id": 1, "cell": [0, 1, 0], "status": "ok", "result": good_val}]},
        },
        {"t": 0.27, "kind": "quiet_end", "quiet_id": 1, "workbook": "wb-0", "quiet": True},
    ]
    assert check_record(_write_record(tmp_path, lines)) == []


def test_check_record_reports_client_error(tmp_path: Path) -> None:
    lines = _good_record_lines()
    lines.insert(4, {"t": 0.25, "kind": "client_error", "workbook": "wb-0", "error": "AssertionError: seq did not strictly increase: got 3 after 5"})
    path = _write_record(tmp_path, lines)
    failures = check_record(path)
    err_failures = [f for f in failures if f.check == "client_error"]
    assert len(err_failures) == 1
    assert err_failures[0].workbook == "wb-0"
    assert "seq did not strictly increase" in err_failures[0].message
    assert any(line.get("kind") == "client_error" for line in err_failures[0].relevant_lines)


def test_sheet_client_failed_poll_while_editing_does_not_trip_quiet_deadline() -> None:
    class _NoPollReply:
        def sync(self, _req: CellsSyncRequest) -> CellsSyncReply:
            return {"status": "ok", "pass_id": 1, "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            del drop_reply
            return None

    clock = [0.0]
    client = SheetClient(
        lambda _n, _k: 0,
        lambda: clock[0],
        _NoPollReply(),
        threading.Lock(),
        quiet_limit_sec=20.0,
        allow_transport_retry=True,
        fast_quiet=True,
    )
    client.start_initial_snapshot()
    clock[0] = 25.0
    assert client.editor_done is False
    assert client.poll_once(drop_reply=False) is False


def test_replay_clean_on_kill_followed_by_edit(tmp_path: Path) -> None:
    """A record cut after a worker kill and one edit (no run: true) replays clean on a healthy service."""
    c0 = make_real_cell_code("v0", 1)
    c1 = make_real_cell_code("v1", 2)
    c0_edited = make_real_cell_code("v0", 3)
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 1.0, "workbooks": 1, "workers": 1, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {
            "t": 0.0,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {
                "partial": False,
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": c1, "waits_on": [[0, 0, 0]], "seen": 0},
                ],
                "init_script": None,
                "run": False,
                "reset": False,
            },
        },
        {"t": 0.005, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.005, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        {"t": 0.02, "kind": "trouble", "action": "kill", "workbook": None, "phase": "start"},
        {"t": 0.03, "kind": "trouble", "action": "kill", "workbook": None, "phase": "done"},
        {
            "t": 0.04,
            "kind": "req",
            "req_id": "s2",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {
                "partial": True,
                "ops": [{"op": "set", "cell": [0, 0, 0], "code": c0_edited, "waits_on": [], "seen": 0}],
                "init_script": None,
                "run": False,
                "reset": False,
            },
        },
        {"t": 0.045, "kind": "reply", "req_id": "s2", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.005, "reply": {"status": "ok", "pass_id": 2, "started": True, "missing": []}},
    ]
    path = _write_record(tmp_path, lines)
    seed, err = replay_record(path, 0, max_orders=30)
    assert seed is None, f"Expected clean replay after kill + edit, got seed={seed}: {err}"


def test_replay_finds_planted_no_restart_on_lost_namespace(tmp_path: Path) -> None:
    """Replay a record with mid-pass /v1/session/reset: clean normally, fails under planted fault."""
    c0 = make_real_cell_code("v0", 1)
    c1 = make_real_cell_code("v1", 2)
    c2 = make_real_cell_code("v2", 3)
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 1.0, "workbooks": 1, "workers": 1, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {
            "t": 0.0,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {
                "partial": False,
                "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": c1, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 2, 0], "code": c2, "waits_on": [], "seen": 0},
                ],
                "init_script": None,
                "run": False,
                "reset": False,
            },
        },
        {"t": 0.005, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.005, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        # External /v1/session/reset arrives mid-pass (after cell 0 finishes on typical 10-60ms FakeWorker latency).
        {"t": 0.04, "kind": "req", "req_id": "rst1", "workbook": "wb-0", "route": "/v1/session/reset", "timeout_sec": 30.0, "body": {"id": "rst1"}},
        {"t": 0.05, "kind": "reply", "req_id": "rst1", "workbook": "wb-0", "route": "/v1/session/reset", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok"}},
    ]
    path = _write_record(tmp_path, lines)

    clean_seed, clean_err = replay_record(path, 0, max_orders=30)
    assert clean_seed is None, f"Expected clean replay without planted fault, got seed={clean_seed}: {clean_err}"

    with planted(
        GeometricSessionManager,
        "_run_pass",
        "if gen_changed and not pass_obj.kernel_restarted:",
        "if False:",
    ):
        fail_seed, fail_err = replay_record(path, 0, max_orders=500)
    assert fail_seed is not None, "Expected replay to catch planted lost-namespace fault"
    assert fail_err is not None and "value mismatch" in fail_err


def _kill_replay_record(kill_times: list[float], run_time: float) -> list[dict[str, Any]]:
    good = _good_record_lines()
    snap_req, snap_rep = good[2], good[3]
    snap_req["t"] = 0.0
    snap_rep["t"] = 0.001
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 3.0, "workbooks": 1, "workers": 3, "worker_max_tasks": 50, "shared_session": "shared-0"},
        snap_req,
        snap_rep,
    ]
    for t in kill_times:
        lines.append({"t": t, "kind": "trouble", "action": "kill", "workbook": None, "phase": "start"})
    lines.append(
        {
            "t": run_time,
            "kind": "req",
            "req_id": "s_run",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {"partial": True, "ops": [], "init_script": None, "run": True, "reset": False},
        }
    )
    lines.append(
        {
            "t": run_time + 0.001,
            "kind": "reply",
            "req_id": "s_run",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "status": 200,
            "duration_sec": 0.001,
            "reply": {"status": "ok", "pass_id": 2, "started": True, "missing": []},
        }
    )
    return lines


def test_replay_kill_during_cell_catches_stranded_lease(tmp_path: Path) -> None:
    """With 3 workers, a kill mid-cell still crashes the busy worker so a stranded-lease bug is caught."""
    path = _write_record(tmp_path, _kill_replay_record([0.005], run_time=0.5))

    clean_seed, clean_err = replay_record(path, 0, max_orders=30)
    assert clean_seed is None, f"Expected clean replay without planted fault, got seed={clean_seed}: {clean_err}"

    with planted(
        BaseProcessPool,
        "release_worker",
        "self._leased.discard(worker)",
        "if worker.is_alive(): self._leased.discard(worker)",
    ):
        fail_seed, fail_err = replay_record(path, 0, max_orders=30)
    assert fail_seed is not None, "Expected replay to catch stranded lease after mid-cell crash"
    assert fail_err is not None and "not quiet" in fail_err


def test_replay_kill_when_all_workers_dead_stays_clean(tmp_path: Path) -> None:
    """A second kill while all workers are already dead does not arm a crash for a later healthy run."""
    path = _write_record(tmp_path, _kill_replay_record([1.0, 1.5], run_time=2.0))
    seed, err = replay_record(path, 0, max_orders=30)
    assert seed is None, f"Expected clean replay after killing already-dead workers, got seed={seed}: {err}"


def test_replay_cut_off_before_late_code_stays_clean(tmp_path: Path) -> None:
    """Four announced cells whose code never arrives hold the pass for longer than the quiet limit."""
    lines = _kill_replay_record([], run_time=0.5)
    cells = [list(cell) for cell in lines[1]["body"]["cells"]]
    for idx in range(4):
        cells.append([0, 10 + idx, 0])
        body = {"partial": True, "cells": list(cells), "ops": [], "init_script": None, "run": False, "reset": False}
        lines.append({"t": 0.6 + idx * 0.05, "kind": "req", "req_id": f"late{idx}", "workbook": "wb-0", "route": "/v1/session/sync", "timeout_sec": 30.0, "body": body})
        reply = {"status": "ok", "pass_id": 3 + idx, "started": True, "missing": [cells[-1]]}
        lines.append({"t": 0.601 + idx * 0.05, "kind": "reply", "req_id": f"late{idx}", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.001, "reply": reply})
    seed, err = replay_record(_write_record(tmp_path, lines), 0, max_orders=5)
    assert seed is None, f"Expected clean replay with code missing for four cells, got seed={seed}: {err}"


@pytest.mark.parametrize("workbook", ["99", "shared-0"])
def test_main_replay_unknown_workbook_exits_with_error(tmp_path: Path, workbook: str) -> None:
    path = _write_record(tmp_path, _good_record_lines())
    with pytest.raises(SystemExit) as exc_info:
        compute_mix.main(["--replay", str(path), "--workbook", workbook])
    assert exc_info.value.code == 2


def test_main_rejects_zero_workbooks(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unexpected_run_mix(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("run_mix should not be called")

    monkeypatch.setattr(compute_mix, "run_mix", _unexpected_run_mix)
    with pytest.raises(SystemExit) as exc_info:
        compute_mix.main(["--workbooks", "0"])
    assert exc_info.value.code == 2


@pytest.mark.slow
@pytest.mark.integration
def test_real_service_mix_10s(tmp_path: Path) -> None:
    summary = run_mix(seconds=10.0, workbooks=4, seed=7, out_dir=tmp_path, trouble_wait_sec=(0.3, 1.0))
    assert summary.failures == [], "\n".join(format_failure(f, summary.record_path) for f in summary.failures)
    assert summary.quiet_points_checked >= 1
    assert summary.requests_per_route.get("/v1/session/sync", 0) > 0
    assert summary.requests_per_route.get("/v1/session/results", 0) > 0
    assert summary.requests_per_route.get("/v1/execute", 0) > 0
    assert summary.http_503_count >= 1
    assert "kill" in summary.trouble_per_kind
    assert "reset" in summary.trouble_per_kind


def test_check_record_rough_catches_bad_complete_and_cross_id_and_probe(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"kind": "header", "seed": 1},
        {"kind": "req", "req_id": "polite-1", "workbook": "wb-0", "route": "/v1/execute", "timeout_sec": 5.0, "body": {"code": "result=1"}},
        {"kind": "reply", "req_id": "polite-1", "workbook": "wb-0", "route": "/v1/execute", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "result": 1}},
        # Pipelined replies returned out of order.
        {
            "kind": "rough",
            "thread": 0,
            "action": "pipelined",
            "complete": True,
            "requests": [
                {"req_id": "r1", "route": "/v1/execute", "expects_id": True},
                {"req_id": "r2", "route": "/v1/execute", "expects_id": True},
            ],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 200, "json_status": "ok", "id": "r2", "body_len": 30, "error": None},
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 200, "json_status": "ok", "id": "r1", "body_len": 30, "error": None},
            ],
        },
        # Incomplete request got another client's id.
        {
            "kind": "rough",
            "thread": 1,
            "action": "bad_content_length",
            "complete": False,
            "requests": [{"req_id": "r3", "route": "/v1/execute", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 400, "json_status": "error", "id": "polite-1", "body_len": 40, "error": None},
            ],
        },
        # Post-rough probe lost a reply.
        {
            "kind": "rough_probe",
            "results": [
                {"req_id": f"rough-probe-{idx}", "status": 200 if idx < 7 else 503, "duration_sec": 0.05, "id": f"rough-probe-{idx}", "ok": idx < 7}
                for idx in range(8)
            ],
        },
    ]
    failures = check_record(_write_record(tmp_path, lines))
    checks = {f.check for f in failures}
    assert "check_rough_complete" in checks
    assert "check_rough_incomplete" in checks
    assert "check_rough_probe" in checks


def test_check_record_rough_incomplete_rejects_ok_reply(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"kind": "header", "seed": 1},
        {
            "kind": "rough",
            "thread": 0,
            "action": "bad_content_length",
            "complete": False,
            "requests": [{"req_id": "r1", "route": "/v1/execute", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 200, "json_status": "ok", "id": "r1", "body_len": 25, "error": None},
            ],
        },
    ]
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_rough_incomplete" and "expected error or closed" in f.message for f in failures)


@pytest.mark.parametrize("status", [500, 503])
def test_check_record_rough_killed_large_read_passes(tmp_path: Path, status: int) -> None:
    lines: list[dict[str, Any]] = [
        {"kind": "header", "seed": 1},
        {
            "kind": "rough",
            "thread": 0,
            "action": "slow_large_read",
            "complete": True,
            "requests": [{"req_id": "large-1", "route": "/v1/execute", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": status, "json_status": "error", "id": "large-1", "body_len": 124, "error": None},
            ],
        },
    ]
    assert check_record(_write_record(tmp_path, lines)) == []


def test_check_record_rough_incomplete_rejects_garbage_refused_burst_and_failed_poll_sync(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"kind": "header", "seed": 1},
        {
            "kind": "rough",
            "thread": 0,
            "action": "bad_content_length",
            "complete": False,
            "requests": [{"req_id": "r1", "route": "/v1/execute", "expects_id": True}],
            "replies": [
                {"well_formed": False, "closed": False, "http_version": "", "status": 0, "json_status": None, "id": None, "body_len": 0, "error": "IndexError: list index out of range"},
            ],
        },
        {
            "kind": "rough",
            "thread": 1,
            "action": "silent_burst",
            "complete": False,
            "opened": 0,
            "errors": 50,
            "requests": [],
            "replies": [],
        },
        {
            "kind": "rough",
            "thread": 0,
            "action": "poll_hangup",
            "complete": False,
            "sync_status": 503,
            "requests": [{"req_id": "p1", "route": "/v1/session/results", "expects_id": True}],
            "replies": [],
        },
    ]
    failures = check_record(_write_record(tmp_path, lines))
    assert len(failures) == 3
    assert all(f.check == "check_rough_incomplete" for f in failures)


def test_check_record_rough_complete_rejects_4xx(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"kind": "header", "seed": 1},
        {
            "kind": "rough",
            "thread": 0,
            "action": "fragmented",
            "complete": True,
            "requests": [{"req_id": "f1", "route": "/v1/execute", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 400, "json_status": "error", "id": "f1", "body_len": 80, "error": None},
            ],
        },
    ]
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_rough_complete" and "HTTP 400" in f.message for f in failures)


def test_apply_sync_to_state_deletes_before_moves() -> None:
    st = compute_mix._WorkbookCheckState(
        cells={
            (0, 0, 0): ClientCell(code="v0 = 1", deps=()),
            (0, 1, 0): ClientCell(code="v1 = 2", deps=()),
        },
        values={(0, 0, 0): ("ok", "a"), (0, 1, 0): ("ok", "b")},
    )
    compute_mix._apply_sync_to_state(
        st,
        {
            "partial": True,
            "ops": [
                {"op": "delete", "cell": [0, 1, 0]},
                {"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]},
            ],
            "init_script": None,
            "run": False,
            "reset": False,
        },
    )
    assert st.cells == {(0, 1, 0): ClientCell(code="v0 = 1", deps=())}
    assert st.values == {(0, 1, 0): ("ok", "a")}


def test_eval_real_cell_data_only_omits_other_names() -> None:
    q_code = make_real_cell_code("q0", 1)
    assert "sorted(_ns.items())" not in q_code
    assert eval_real_cell(q_code, b"[[]]", None, {}) == eval_real_cell(q_code, b"[[]]", None, {"v1": "abc"})
    v_code = make_real_cell_code("v0", 1)
    assert "sorted(_ns.items())" in v_code
    assert eval_real_cell(v_code, b"[[]]", None, {}) != eval_real_cell(v_code, b"[[]]", None, {"v1": "abc"})


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.timeout(120)
def test_real_service_mix_10s_rough(tmp_path: Path) -> None:
    summary = run_mix(
        seconds=10.0,
        workbooks=4,
        seed=7,
        out_dir=tmp_path,
        trouble_wait_sec=(0.4, 1.2),
        rough=True,
        rough_idle_wait_sec=35.0,
    )
    assert summary.failures == [], format_summary(summary)
    assert set(summary.rough_per_kind) == set(ROUGH_KINDS)


def _good_ocr_lines() -> list[dict[str, Any]]:
    return [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 10.0, "workbooks": 1, "workers": 3, "worker_max_tasks": 50, "shared_session": "shared-0", "ocr": True},
        {"t": 0.1, "kind": "proc", "phase": "start", "pid": 100, "workers": 3, "vision_workers": 1, "fds": 20, "threads": 14},
        {"t": 0.2, "kind": "req", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "timeout_sec": 30.0, "body": {"partial": False, "cells": [], "ops": [], "init_script": None, "run": False, "reset": False}},
        {"t": 0.22, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.02, "reply": {"status": "ok", "pass_id": 1, "started": False, "missing": []}},
        {"t": 0.3, "kind": "req", "req_id": "ocr-0-1", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-0-1", "op": "work", "name": "pic-1", "timeout_ms": None}},
        {"t": 0.35, "kind": "reply", "req_id": "ocr-0-1", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.05, "reply": {"id": "ocr-0-1", "status": "ok", "full_text": "hello pic-1"}},
        {"t": 0.4, "kind": "req", "req_id": "ocr-0-2", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-0-2", "op": "big_text", "name": "pic-big", "timeout_ms": None, "big_bytes": 100}},
        {"t": 0.45, "kind": "reply", "req_id": "ocr-0-2", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.05, "reply": {"id": "ocr-0-2", "status": "ok", "full_text": "pic-big " + ("x" * 100)}},
        {"t": 0.5, "kind": "req", "req_id": "ocr-0-3", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-0-3", "op": "work", "name": "pic-busy", "timeout_ms": None}},
        {"t": 0.51, "kind": "reply", "req_id": "ocr-0-3", "workbook": None, "route": "/v1/vision", "status": 503, "duration_sec": 0.01, "reply": {"id": "ocr-0-3", "status": "error", "code": "VISION_POOL_BUSY", "error": "All vision workers are currently busy."}},
        {"t": 0.6, "kind": "req", "req_id": "ocr-0-4", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-0-4", "op": "raise_convert", "name": "pic-err", "timeout_ms": None}},
        {"t": 0.62, "kind": "reply", "req_id": "ocr-0-4", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.02, "reply": {"id": "ocr-0-4", "status": "error", "error": "convert failed for pic-err"}},
        {"t": 0.7, "kind": "req", "req_id": "ocr-0-5", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-0-5", "op": "work", "name": "pic-cut", "timeout_ms": None, "cut_after_sec": 0.05}},
        {"t": 0.75, "kind": "reply", "req_id": "ocr-0-5", "workbook": None, "route": "/v1/vision", "status": 0, "duration_sec": 0.05, "reply": None, "cut": True},
        {"t": 1.0, "kind": "req", "req_id": "ocr-final-0", "workbook": None, "route": "/v1/vision", "timeout_sec": 10.0, "final_plain": True, "body": {"id": "ocr-final-0", "op": "work", "name": "final-plain-0", "timeout_ms": 10000}},
        {"t": 1.02, "kind": "reply", "req_id": "ocr-final-0", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.02, "reply": {"id": "ocr-final-0", "status": "ok", "full_text": "final-plain-0"}},
        {"t": 1.1, "kind": "req", "req_id": "ocr-final-1", "workbook": None, "route": "/v1/vision", "timeout_sec": 10.0, "final_plain": True, "body": {"id": "ocr-final-1", "op": "work", "name": "final-plain-1", "timeout_ms": 10000}},
        {"t": 1.12, "kind": "reply", "req_id": "ocr-final-1", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.02, "reply": {"id": "ocr-final-1", "status": "ok", "full_text": "final-plain-1"}},
        {"t": 2.0, "kind": "proc", "phase": "idle", "pid": 100, "workers": 3, "vision_workers": 1, "fds": 21, "threads": 15},
        {"t": 2.5, "kind": "proc", "phase": "stopped", "pid": 100, "workers": 0, "remaining_pids": [], "vision_workers": 0, "vision_remaining_pids": []},
        {
            "t": 2.6,
            "kind": "ocr_log",
            "events": [
                {"event": "convert", "name": "pic-1"},
                {"event": "convert", "name": "pic-big"},
                {"event": "convert", "name": "pic-err"},
                {"event": "convert", "name": "final-plain-0"},
                {"event": "convert", "name": "final-plain-1"},
            ],
        },
    ]


def test_check_record_ocr_good_record_passes(tmp_path: Path) -> None:
    assert check_record(_write_record(tmp_path, _good_ocr_lines())) == []


def test_check_record_ocr_catches_bad_reply_text_id_and_empty_error(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("req_id") == "ocr-0-1" and line.get("kind") == "reply":
            line["reply"]["full_text"] = "wrong text"
        elif line.get("req_id") == "ocr-0-2" and line.get("kind") == "reply":
            line["reply"]["id"] = "other-id"
            line["reply"]["full_text"] = "pic-big short"
        elif line.get("req_id") == "ocr-0-4" and line.get("kind") == "reply":
            line["reply"]["error"] = "   "
        elif line.get("req_id") == "ocr-final-1" and line.get("kind") == "reply":
            line["reply"] = {"id": "ocr-final-1", "status": "error", "error": "boom"}
    failures = check_record(_write_record(tmp_path, lines))
    msgs = [f.message for f in failures if f.check == "check_vision_reply"]
    assert any("lost its text" in m for m in msgs)
    assert any("id mismatch" in m for m in msgs)
    assert any("truncated" in m for m in msgs)
    assert any("no error text" in m for m in msgs)
    assert any("Final plain" in m for m in msgs)
    assert any("final plain pictures" in m for m in msgs)


def test_check_record_ocr_catches_slow_503_and_503_that_ran(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("req_id") == "ocr-0-3" and line.get("kind") == "reply":
            line["duration_sec"] = 1.2
        elif line.get("kind") == "ocr_log":
            line["events"].append({"event": "convert", "name": "pic-busy"})
    lines.extend(
        [
            {"t": 0.8, "kind": "req", "req_id": "ocr-lease-ok", "workbook": None, "route": "/v1/vision", "timeout_sec": 1.0, "body": {"id": "ocr-lease-ok", "op": "work", "name": "pic-lease-ok", "timeout_ms": 1000}},
            {"t": 1.801, "kind": "reply", "req_id": "ocr-lease-ok", "workbook": None, "route": "/v1/vision", "status": 503, "duration_sec": 1.001, "reply": {"id": "ocr-lease-ok", "status": "error", "code": "VISION_POOL_BUSY", "error": "All vision workers are currently busy and request timed out waiting for worker lease."}},
            {"t": 0.85, "kind": "req", "req_id": "ocr-lease-slow", "workbook": None, "route": "/v1/vision", "timeout_sec": 1.0, "body": {"id": "ocr-lease-slow", "op": "work", "name": "pic-lease-slow", "timeout_ms": 1000}},
            {"t": 3.05, "kind": "reply", "req_id": "ocr-lease-slow", "workbook": None, "route": "/v1/vision", "status": 503, "duration_sec": 2.2, "reply": {"id": "ocr-lease-slow", "status": "error", "code": "VISION_POOL_BUSY", "error": "All vision workers are currently busy and request timed out waiting for worker lease."}},
            {"t": 0.9, "kind": "req", "req_id": "ocr-spawn-ok", "workbook": None, "route": "/v1/vision", "timeout_sec": 1.0, "body": {"id": "ocr-spawn-ok", "op": "work", "name": "pic-spawn-ok", "timeout_ms": 1000}},
            {"t": 2.19, "kind": "reply", "req_id": "ocr-spawn-ok", "workbook": None, "route": "/v1/vision", "status": 503, "duration_sec": 1.29, "reply": {"id": "ocr-spawn-ok", "status": "error", "code": "WORKER_SPAWN_FAILED", "error": "Vision worker #1 could not be started."}},
            {"t": 0.95, "kind": "req", "req_id": "ocr-pipe-slow", "workbook": None, "route": "/v1/vision", "timeout_sec": 1.0, "body": {"id": "ocr-pipe-slow", "op": "work", "name": "pic-pipe-slow", "timeout_ms": 1000}},
            {"t": 3.15, "kind": "reply", "req_id": "ocr-pipe-slow", "workbook": None, "route": "/v1/vision", "status": 503, "duration_sec": 2.2, "reply": {"id": "ocr-pipe-slow", "status": "error", "code": "WORKER_PIPE_BROKEN", "error": "Vision worker pipe broke."}},
        ]
    )
    failures = check_record(_write_record(tmp_path, lines))
    msgs = [f.message for f in failures if f.check == "check_vision_503"]
    assert any("ocr-0-3" in m and "took 1.200s" in m for m in msgs)
    assert any("actually ran" in m for m in msgs)
    assert any("ocr-lease-slow" in m and "took 2.200s" in m for m in msgs)
    assert not any("ocr-lease-ok" in m for m in msgs)
    assert not any("ocr-spawn-ok" in m for m in msgs)
    assert any("ocr-pipe-slow" in m and "took 2.200s" in m for m in msgs)


def test_check_record_ocr_catches_missing_or_empty_ocr_log(tmp_path: Path) -> None:
    no_log = [line for line in _good_ocr_lines() if line.get("kind") != "ocr_log"]
    f_missing = check_record(_write_record(tmp_path, no_log, "no_log.jsonl"))
    assert any(f.check == "check_vision_no_duplicate" and "no convert line" in f.message for f in f_missing)

    empty_log = _good_ocr_lines()
    for line in empty_log:
        if line.get("kind") == "ocr_log":
            line["events"] = []
    f_empty = check_record(_write_record(tmp_path, empty_log, "empty_log.jsonl"))
    assert any(f.check == "check_vision_no_duplicate" and "no convert line" in f.message for f in f_empty)


def test_check_record_quiet_reset_failure(tmp_path: Path) -> None:
    lines = _good_record_lines() + [
        {"t": 1.0, "kind": "req", "req_id": "quiet-reset-1-wb-0-0", "workbook": "wb-0", "route": "/v1/session/reset", "timeout_sec": 30.0, "body": {"id": "quiet-reset-1-wb-0-0"}},
        {"t": 1.01, "kind": "reply", "req_id": "quiet-reset-1-wb-0-0", "workbook": "wb-0", "route": "/v1/session/reset", "status": 503, "duration_sec": 0.01, "reply": {"status": "error", "code": "WORKER_POOL_BUSY", "error": "busy"}},
    ]
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_quiet_reset" and "quiet-reset-1-wb-0-0" in f.message for f in failures)


def test_check_record_ocr_catches_cut_error(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("req_id") == "ocr-0-5" and line.get("kind") == "reply":
            line["reply"] = {"error": "ConnectionRefusedError: refused"}
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_vision_cut" and "ocr-0-5" in f.message for f in failures)


def test_check_record_ocr_catches_unexpected_error_codes(tmp_path: Path) -> None:
    lines = _good_ocr_lines() + [
        {"t": 0.8, "kind": "req", "req_id": "ocr-e-400", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-400", "op": "work", "name": "pic-e-400", "timeout_ms": None}},
        {"t": 0.81, "kind": "reply", "req_id": "ocr-e-400", "workbook": None, "route": "/v1/vision", "status": 400, "duration_sec": 0.01, "reply": {"id": "ocr-e-400", "status": "error", "code": "BAD_REQUEST_BODY", "error": "bad"}},
        {"t": 0.82, "kind": "req", "req_id": "ocr-e-501", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-501", "op": "work", "name": "pic-e-501", "timeout_ms": None}},
        {"t": 0.83, "kind": "reply", "req_id": "ocr-e-501", "workbook": None, "route": "/v1/vision", "status": 501, "duration_sec": 0.01, "reply": {"id": "ocr-e-501", "status": "error", "code": "VISION_SERVICE_DISABLED", "error": "off"}},
        {"t": 0.84, "kind": "req", "req_id": "ocr-e-int", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-int", "op": "work", "name": "pic-e-int", "timeout_ms": None}},
        {"t": 0.85, "kind": "reply", "req_id": "ocr-e-int", "workbook": None, "route": "/v1/vision", "status": 500, "duration_sec": 0.01, "reply": {"id": "ocr-e-int", "status": "error", "code": "INTERNAL_ERROR", "error": "boom"}},
        {"t": 0.86, "kind": "req", "req_id": "ocr-e-to", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-to", "op": "hang", "name": "pic-e-to", "timeout_ms": None}},
        {"t": 0.87, "kind": "reply", "req_id": "ocr-e-to", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 3.0, "reply": {"id": "ocr-e-to", "status": "error", "code": "EXECUTION_TIMEOUT", "error": "timed out"}},
        {"t": 0.88, "kind": "req", "req_id": "ocr-e-emp", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-emp", "op": "sigkill", "name": "pic-e-emp", "timeout_ms": None}},
        {"t": 0.89, "kind": "reply", "req_id": "ocr-e-emp", "workbook": None, "route": "/v1/vision", "status": 500, "duration_sec": 0.1, "reply": {"id": "ocr-e-emp", "status": "error", "code": "EMPTY_RESPONSE", "error": "empty"}},
        {"t": 0.9, "kind": "req", "req_id": "ocr-e-vis", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-vis", "op": "raise_convert", "name": "pic-e-vis", "timeout_ms": None}},
        {"t": 0.91, "kind": "reply", "req_id": "ocr-e-vis", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.1, "reply": {"id": "ocr-e-vis", "status": "error", "code": "VISION_ERROR", "error": "convert failed"}},
        {"t": 0.92, "kind": "req", "req_id": "ocr-e-status", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-status", "op": "raise_convert", "name": "pic-e-status", "timeout_ms": None}},
        {"t": 0.93, "kind": "reply", "req_id": "ocr-e-status", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.1, "reply": {"id": "ocr-e-status", "status": "unknown", "error": "invalid status"}},
        {"t": 0.94, "kind": "req", "req_id": "ocr-e-message", "workbook": None, "route": "/v1/vision", "timeout_sec": 3.0, "body": {"id": "ocr-e-message", "op": "raise_convert", "name": "pic-e-message", "timeout_ms": None}},
        {"t": 0.95, "kind": "reply", "req_id": "ocr-e-message", "workbook": None, "route": "/v1/vision", "status": 200, "duration_sec": 0.1, "reply": {"id": "ocr-e-message", "status": "error", "message": "convert failed"}},
    ]
    failures = check_record(_write_record(tmp_path, lines))
    msgs = [f.message for f in failures if f.check == "check_vision_reply"]
    assert any("ocr-e-400" in m for m in msgs)
    assert any("ocr-e-501" in m for m in msgs)
    assert any("ocr-e-int" in m for m in msgs)
    assert any("ocr-e-status" in m for m in msgs)
    assert any("ocr-e-message" in m and "no error text" in m for m in msgs)
    assert not any("ocr-e-to" in m for m in msgs)
    assert not any("ocr-e-emp" in m for m in msgs)
    assert not any("ocr-e-vis" in m for m in msgs)


def test_check_record_ocr_catches_duplicate_convert(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("kind") == "ocr_log":
            line["events"].append({"event": "convert", "name": "pic-1"})
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_vision_no_duplicate" and "pic-1" in f.message for f in failures)


def test_check_record_ocr_catches_slow_sync_under_ocr(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("req_id") == "s1" and line.get("kind") == "reply":
            line["duration_sec"] = 1.5
    failures = check_record(_write_record(tmp_path, lines))
    assert any(f.check == "check_vision_sync_latency" and "s1" in f.message for f in failures)


def test_check_record_ocr_catches_vision_worker_left_after_stop(tmp_path: Path) -> None:
    lines = _good_ocr_lines()
    for line in lines:
        if line.get("kind") == "proc" and line.get("phase") == "idle":
            line["vision_workers"] = 2
        elif line.get("kind") == "proc" and line.get("phase") == "stopped":
            line["vision_workers"] = 1
            line["vision_remaining_pids"] = [777]
    failures = check_record(_write_record(tmp_path, lines))
    c6 = [f for f in failures if f.check == "check6_nothing_left_over"]
    assert any("Idle vision worker count grew" in f.message for f in c6)
    assert any("Vision worker processes left after stop" in f.message for f in c6)


def test_check_record_rough_ocr_allows_vision_400_with_id_and_rejects_501(tmp_path: Path) -> None:
    ok_lines = _good_ocr_lines() + [
        {
            "t": 0.8,
            "kind": "rough",
            "thread": 0,
            "action": "pipelined",
            "complete": True,
            "requests": [{"req_id": "v-ok", "route": "/v1/vision", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 400, "json_status": "error", "id": "v-ok", "body_len": 80, "error": None},
            ],
        },
    ]
    assert check_record(_write_record(tmp_path, ok_lines, "ok.jsonl")) == []

    bad_lines = _good_ocr_lines() + [
        {
            "t": 0.8,
            "kind": "rough",
            "thread": 0,
            "action": "pipelined",
            "complete": True,
            "requests": [{"req_id": "v-bad", "route": "/v1/vision", "expects_id": True}],
            "replies": [
                {"well_formed": True, "closed": False, "http_version": "HTTP/1.1", "status": 501, "json_status": "error", "id": None, "body_len": 80, "error": None},
            ],
        },
    ]
    failures = check_record(_write_record(tmp_path, bad_lines, "bad.jsonl"))
    assert any(f.check == "check_rough_complete" and "id mismatch" in f.message for f in failures)


def test_check_record_quiet_probe_catches_mismatch_before_repair(tmp_path: Path) -> None:
    c0, c1, expected = _expected_two_cells(None)
    v0_val = expected[(0, 0, 0)]
    v1_val = expected[(0, 1, 0)]
    lines: list[dict[str, Any]] = [
        {"t": 0.0, "kind": "header", "seed": 7, "seconds": 10.0, "workbooks": 1, "workers": 2, "worker_max_tasks": 50, "shared_session": "shared-0"},
        {
            "t": 0.1,
            "kind": "req",
            "req_id": "s1",
            "workbook": "wb-0",
            "route": "/v1/session/sync",
            "timeout_sec": 30.0,
            "body": {
                "partial": False,
                "cells": [[0, 0, 0], [0, 1, 0]],
                "ops": [
                    {"op": "set", "cell": [0, 0, 0], "code": c0, "waits_on": [], "seen": 0},
                    {"op": "set", "cell": [0, 1, 0], "code": c1, "data": [[v0_val]], "waits_on": [[0, 0, 0]], "seen": 0},
                ],
                "init_script": None,
                "run": False,
                "reset": False,
            },
        },
        {"t": 0.11, "kind": "reply", "req_id": "s1", "workbook": "wb-0", "route": "/v1/session/sync", "status": 200, "duration_sec": 0.01, "reply": {"status": "ok", "pass_id": 1, "started": True, "missing": []}},
        {"t": 0.2, "kind": "quiet_start", "quiet_id": 1, "workbook": "wb-0"},
        {"t": 0.21, "kind": "req", "req_id": "p1", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 0}},
        {
            "t": 0.22,
            "kind": "reply",
            "req_id": "p1",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {
                "status": "ok",
                "pass_id": 1,
                "running": False,
                "results": [
                    {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": v0_val},
                    {"seq": 2, "pass_id": 1, "cell": [0, 1, 0], "status": "ok", "result": "bad0000000000000"},
                ],
            },
        },
        {"t": 0.23, "kind": "quiet_probe_end", "quiet_id": 1, "probe": 0, "workbook": "wb-0", "quiet": True, "duration_sec": 0.03},
        # Later recovery run repairs the sheet before quiet_end.
        {"t": 0.24, "kind": "req", "req_id": "p2", "workbook": "wb-0", "route": "/v1/session/results", "timeout_sec": 25.0, "body": {"after": 2}},
        {
            "t": 0.25,
            "kind": "reply",
            "req_id": "p2",
            "workbook": "wb-0",
            "route": "/v1/session/results",
            "status": 200,
            "duration_sec": 0.01,
            "reply": {
                "status": "ok",
                "pass_id": 2,
                "running": False,
                "results": [
                    {"seq": 3, "pass_id": 2, "cell": [0, 0, 0], "status": "ok", "result": v0_val},
                    {"seq": 4, "pass_id": 2, "cell": [0, 1, 0], "status": "ok", "result": v1_val},
                ],
            },
        },
        {"t": 0.26, "kind": "quiet_end", "quiet_id": 1, "workbook": "wb-0", "quiet": True},
    ]
    failures = check_record(_write_record(tmp_path, lines))
    assert len(failures) == 1
    assert failures[0].check == "check1_plain_run"
    assert "reset probe 0" in failures[0].message


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.timeout(120)
def test_real_service_mix_10s_ocr(tmp_path: Path) -> None:
    summary = run_mix(
        seconds=10.0,
        workbooks=4,
        seed=7,
        out_dir=tmp_path,
        trouble_wait_sec=(0.4, 1.2),
        ocr=True,
    )
    assert summary.failures == [], format_summary(summary)
    assert summary.requests_per_route.get("/v1/vision", 0) > 0
    assert summary.ocr_503_count >= 1
    assert "kill_vision" in summary.trouble_per_kind
    assert summary.vision_workers_after_stop == 0
