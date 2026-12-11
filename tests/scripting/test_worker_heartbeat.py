# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for heartbeat and result frames in plugin.scripting.venv.worker_harness."""

from __future__ import annotations

import io
import threading

import plugin.framework.ipc
from plugin.framework.ipc import (
    FRAME_HEARTBEAT,
    FRAME_RESULT,
    read_frame_payload,
)
from plugin.scripting.venv_worker import parse_worker_stdout_frame
from plugin.scripting.venv.worker_harness import (
    emit_heartbeat,
    write_result_frame,
)


class _GateStream:
    def __init__(self, buf: io.BytesIO) -> None:
        self.buf = buf
        self.first_write_entered = threading.Event()
        self.release_write = threading.Event()

    def write(self, b: bytes) -> int:
        if not self.first_write_entered.is_set():
            self.first_write_entered.set()
            self.release_write.wait(timeout=5.0)
        return self.buf.write(b)

    def flush(self) -> None:
        self.buf.flush()


def test_write_and_parse_heartbeat_frame():
    buf = io.BytesIO()
    emit_heartbeat(buf, {"phase": "extract"})
    buf.seek(0)
    payload = read_frame_payload(buf)
    assert payload is not None
    data = parse_worker_stdout_frame(payload)
    assert data["frame_type"] == FRAME_HEARTBEAT
    assert data["payload"]["phase"] == "extract"


def test_write_result_frame():
    buf = io.BytesIO()
    write_result_frame(buf, {"id": "1", "status": "ok", "result": {"mode": "cold"}})
    buf.seek(0)
    payload = read_frame_payload(buf)
    assert payload is not None
    data = parse_worker_stdout_frame(payload)
    assert data["frame_type"] == FRAME_RESULT
    assert data["status"] == "ok"


def test_emit_holds_tool_call_lock_across_the_write():
    buf = io.BytesIO()
    stream = _GateStream(buf)
    t = threading.Thread(target=lambda: emit_heartbeat(stream, {"phase": "a"}))
    t.start()
    try:
        assert stream.first_write_entered.wait(timeout=2.0)
        assert plugin.framework.ipc._tool_call_lock.acquire(blocking=False) is False
    finally:
        stream.release_write.set()
        t.join(timeout=2.0)

    write_result_frame(stream, {"id": "9", "status": "ok", "result": {"n": 1}})
    buf.seek(0)
    p1 = read_frame_payload(buf)
    assert p1 is not None
    d1 = parse_worker_stdout_frame(p1)
    assert d1["frame_type"] == FRAME_HEARTBEAT
    assert d1["payload"]["phase"] == "a"

    p2 = read_frame_payload(buf)
    assert p2 is not None
    d2 = parse_worker_stdout_frame(p2)
    assert d2["frame_type"] == FRAME_RESULT
    assert d2["id"] == "9"


def test_main_writes_frames_through_write_child_ipc_frame(monkeypatch) -> None:
    import struct
    from plugin.framework.ipc import EXEC_STARTED, write_pickle_frame
    from plugin.scripting.host_tool_call import set_process_role
    from plugin.scripting.venv import worker_harness

    stdin = io.BytesIO()
    # 1. Invalid pickle payload -> triggers bad_req_frame
    bad_payload = b"not-a-pickle"
    stdin.write(struct.pack("!I", len(bad_payload)) + bad_payload)
    # 2. Valid request whose response is OK -> triggers exec_started + response
    write_pickle_frame(stdin, {"id": "req-ok", "action": "execute", "code": "1"})
    # 3. Valid request whose response is unpicklable -> triggers exec_started + err_response
    write_pickle_frame(stdin, {"id": "req-bad-resp", "action": "execute", "code": "2"})
    stdin.seek(0)
    stdout = io.BytesIO()

    def _fake_handle(request: dict, stdout: object = None) -> dict:
        del stdout
        if request.get("id") == "req-bad-resp":
            return {"status": "ok", "result": lambda: None}
        return {"status": "ok", "result": 42}

    recorded: list[dict] = []
    real_write = worker_harness.write_child_ipc_frame

    def _spy_write(stream: io.BytesIO, message: dict, **kwargs: object) -> None:
        recorded.append(dict(message))
        real_write(stream, message, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(worker_harness, "_init_logging", lambda: None)
    monkeypatch.setattr(worker_harness, "claim_ipc_stdin", lambda: stdin)
    monkeypatch.setattr(worker_harness, "claim_ipc_channel", lambda: stdout)
    monkeypatch.setattr(worker_harness, "_handle_request", _fake_handle)
    monkeypatch.setattr(worker_harness, "write_child_ipc_frame", _spy_write)

    try:
        worker_harness.main()
    finally:
        set_process_role(None)

    assert len(recorded) == 6
    assert recorded[0]["status"] == "error"
    assert "Invalid pickle request" in recorded[0]["message"]
    assert recorded[1] == {"type": EXEC_STARTED, "id": "req-ok"}
    assert recorded[2] == {"status": "ok", "result": 42, "id": "req-ok"}
    assert recorded[3] == {"type": EXEC_STARTED, "id": "req-bad-resp"}
    assert recorded[4]["id"] == "req-bad-resp"
    assert recorded[4]["status"] == "ok"
    assert recorded[5]["id"] == "req-bad-resp"
    assert recorded[5]["status"] == "error"
    assert "Pickle serialization failed" in recorded[5]["message"]
