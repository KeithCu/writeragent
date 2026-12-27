# WriterAgent - Rough Connection Tests for Compute Service
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise all ten rough socket actions in-process and verify rough record checks."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import random
import socket
import threading
import time
from typing import Any

import pytest

import compute_service.server as cs_server
import compute_service.wsgi_server as cs_http
from compute_service.config import ComputeSettings
from compute_service.json_forward import CellsResultsReply, CellsResultsRequest, CellsSyncReply, CellsSyncRequest
from compute_service.server import create_wsgi_app
from compute_service.wsgi_server import WSGIDualStackServer
from tests.harness.compute_mix import check_record, format_summary, run_mix
from tests.harness.compute_raw_client import (
    ROUGH_KINDS,
    ConnectionReader,
    build_route_request,
    read_raw_reply,
    run_rough_action,
)


class _StubMirror:
    """Minimal in-process mirror matching ``GeometricSessionManager`` for socket tests."""

    def __init__(self, poll_sec: float) -> None:
        self._poll_sec = poll_sec
        self._lock = threading.Lock()
        self._sessions: set[str] = set()
        self._stop = threading.Event()
        self.poll_entered = threading.Event()

    def close(self) -> None:
        self._stop.set()

    def sync(self, session_id: str, req: CellsSyncRequest, *, deadline: Any) -> CellsSyncReply:
        del deadline
        with self._lock:
            self._sessions.add(session_id)
        reply: CellsSyncReply = {"status": "ok", "pass_id": 1, "started": False, "missing": []}
        if req.req_id is not None:
            reply["id"] = req.req_id
        return reply

    def results(
        self, session_id: str, req: CellsResultsRequest, *, deadline: Any
    ) -> tuple[CellsResultsReply, list[bytes]]:
        with self._lock:
            known = session_id in self._sessions
        if not known:
            reply: CellsResultsReply = {"status": "unknown_session", "pass_id": None, "running": False, "results": []}
            if req.req_id is not None:
                reply["id"] = req.req_id
            return reply, []
        self.poll_entered.set()
        self._stop.wait(min(self._poll_sec, max(0.0, float(deadline.left()))))
        reply = {"status": "ok", "pass_id": 1, "running": False, "results": []}
        if req.req_id is not None:
            reply["id"] = req.req_id
        return reply, []


@contextmanager
def _rough_server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    header_timeout_sec: float = 0.5,
    read_timeout_sec: float = 1.0,
    poll_sec: float = 0.4,
) -> Iterator[tuple[WSGIDualStackServer, int, _StubMirror, threading.Event]]:
    monkeypatch.setattr(cs_http, "_HEADER_READ_TIMEOUT_SEC", header_timeout_sec)
    monkeypatch.setattr(cs_http, "REQUEST_READ_TIMEOUT_SEC", read_timeout_sec)
    monkeypatch.setattr(cs_server, "REQUEST_READ_TIMEOUT_SEC", read_timeout_sec)

    rst_started = threading.Event()
    mirror = _StubMirror(poll_sec=poll_sec)

    def _exec(code: str, **kwargs: Any) -> dict[str, Any]:
        req_id = kwargs.get("req_id")
        if "sleep" in code:
            rst_started.set()
            time.sleep(0.2)
            return {"status": "ok", "result": 1, "id": req_id}
        if "5_000_000" in code:
            return {"status": "ok", "result": "x" * 5_000_000, "id": req_id}
        return {"status": "ok", "result": 3, "id": req_id}

    def _reset(session_id: str, **kwargs: Any) -> dict[str, Any]:
        del session_id, kwargs
        return {"status": "ok"}

    settings = ComputeSettings(log_level="WARNING", api_key="", results_poll_sec=poll_sec)
    app = create_wsgi_app(
        settings,
        execute_fn=_exec,
        reset_fn=_reset,
        mirror=mirror,  # type: ignore[arg-type]
    )
    server = WSGIDualStackServer("127.0.0.1", 0, listener_threads=8)
    server.set_app(app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, server.server_port, mirror, rst_started
    finally:
        mirror.close()
        server.shutdown()
        server.close_sockets()
        server.drain_executor(3.0)
        server.server_close()
        thread.join(timeout=3.0)


def _write_jsonl(tmp_path: Path, lines: list[dict[str, Any]], name: str = "record.jsonl") -> Path:
    path = tmp_path / name
    with path.open("w", encoding="utf-8") as fh:
        for idx, line in enumerate(lines):
            fh.write(json.dumps({"counter": idx, "t": float(idx) * 0.01, **line}, separators=(",", ":")) + "\n")
    return path


@pytest.mark.parametrize("action", ROUGH_KINDS)
def test_each_rough_action_against_in_process_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action: str,
) -> None:
    """Every rough connection kind runs cleanly against a real WSGIDualStackServer with short timeouts."""
    with _rough_server(monkeypatch) as (server, port, mirror, rst_started):
        rng = random.Random(101 + ROUGH_KINDS.index(action))
        rec = run_rough_action(
            action,
            "127.0.0.1",
            port,
            rng,
            session_prefix="test-rough",
            seq=1,
            max_fragment_gap_sec=0.01,
            max_idle_wait_sec=0.1,
            rst_code="import time\ntime.sleep(0.2)\nresult = 1\n",
            rst_wait_sec=0.05,
            large_bite_size=16384,
            large_pause_sec=0.0,
            burst_count=50,
            burst_hold_sec=0.15,
            poll_hold_sec=0.1,
            reply_timeout_sec=3.0,
        )
        if action == "rst_mid_run":
            assert rst_started.wait(timeout=1.0)
        elif action == "poll_hangup":
            assert rec.get("sync_status") == 200
            assert mirror.poll_entered.wait(timeout=1.0)
        elif action == "silent_burst":
            assert rec["opened"] == 50
            assert rec["errors"] == 0
        elif action == "bad_content_length":
            assert len(rec["replies"]) >= 1
            rep = rec["replies"][0]
            assert rep["closed"] or rep["status"] >= 400
        elif action == "fragmented":
            assert 2 <= rec["pieces"] <= 20
        elif action == "pipelined":
            assert len(rec["replies"]) == 2
        elif action == "slow_large_read":
            assert rec["replies"][0]["body_len"] >= 4_000_000

        path = _write_jsonl(tmp_path, [{"kind": "header", "seed": 1}, {"kind": "rough", "thread": 0, **rec}])
        assert check_record(path) == []

        # Confirm the server still answers a normal request and drops all rough connections.
        follow_raw, follow_id, _exp = build_route_request(
            "127.0.0.1", port, "/v1/execute", f"after-{action}", "unused", connection="close"
        )
        sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        reader = ConnectionReader(sock)
        try:
            sock.sendall(follow_raw)
            follow_rep = read_raw_reply(reader, timeout=3.0)
        finally:
            reader.close()
        assert follow_rep.well_formed and follow_rep.status == 200
        assert json.loads(follow_rep.body.decode("utf-8"))["id"] == follow_id

        deadline = time.monotonic() + 2.0
        while server._conns and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not server._conns, f"{action} left connections open: {len(server._conns)}"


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
    failures = check_record(_write_jsonl(tmp_path, lines))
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
    failures = check_record(_write_jsonl(tmp_path, lines))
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
    assert check_record(_write_jsonl(tmp_path, lines)) == []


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
    failures = check_record(_write_jsonl(tmp_path, lines))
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
    failures = check_record(_write_jsonl(tmp_path, lines))
    assert any(f.check == "check_rough_complete" and "HTTP 400" in f.message for f in failures)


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
