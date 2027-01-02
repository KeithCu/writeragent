# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""ACPConnection stop and reader exit must unblock send_request.

A response still buffered on stdout after the child exits must be
delivered, not replaced by the reader-exit sweep.
"""

from tests.harness.strip_bundle import is_release_build
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.acp.acp_connection import ACPConnection, ACPTimeoutError, _Pending, _QueuedStop, _QueuedWrite, _STDOUT_LINE_MAX
from plugin.framework.errors import ToolExecutionError


def _live_proc():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    return proc


class TestACPConnectionStop:
    def test_stop_unblocks_in_flight_send_request(self):
        conn = ACPConnection(cmd_line=["agent"])
        conn._proc = _live_proc()
        conn._running = True
        errors = []

        def run():
            try:
                conn.send_request("session/prompt", {"sessionId": "s"}, timeout=30)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not conn._pending:
            time.sleep(0.01)
        assert conn._pending
        conn.stop()
        worker.join(timeout=2)
        assert worker.is_alive() is False
        assert errors
        assert isinstance(errors[0], ToolExecutionError)
        assert "stopped" in str(errors[0]).lower()
        assert conn._proc is None

    def test_send_request_after_stop_does_not_wait(self):
        conn = ACPConnection(cmd_line=["agent"])
        conn._proc = _live_proc()
        conn._running = True
        conn.stop()
        started = time.monotonic()
        with pytest.raises(ToolExecutionError):
            conn.send_request("session/prompt", {}, timeout=30)
        assert time.monotonic() - started < 2

    def test_stop_keeps_a_response_already_received(self):
        conn = ACPConnection(cmd_line=["agent"])
        conn._proc = _live_proc()
        conn._running = True
        event = threading.Event()
        conn._pending[1] = _Pending(event, {"result": {"stopReason": "end_turn"}})
        conn.stop()
        assert event.is_set()
        assert conn._pending[1].response["result"]["stopReason"] == "end_turn"

    def test_second_stop_is_safe(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        conn._proc = proc
        conn._running = True
        # stop() kills via the background writer; synchronous assertions race that thread.
        killed: list[object] = []

        def _kill(proc_arg: object) -> None:
            killed.append(proc_arg)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("plugin.acp.acp_connection.kill_process_tree", _kill)
            conn.stop()
            conn.stop()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and proc not in killed:
                time.sleep(0.01)
        assert proc in killed


def _assert_prompt_unblocked(errors: list[BaseException], worker: threading.Thread) -> None:
    assert worker.is_alive() is False
    assert errors
    assert isinstance(errors[0], ToolExecutionError)
    text = str(errors[0]).lower()
    assert "terminated" in text or "stopped" in text


class TestACPConnectionReaderExit:
    """Reader-loop exit must fail an in-flight send_request without stop()."""

    def test_killing_child_unblocks_in_flight_send_request(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        raw_stdin = proc.stdin
        assert raw_stdin is not None
        wrote = threading.Event()

        class _Stdin:
            def write(self, data: bytes) -> int:
                return raw_stdin.write(data)

            def flush(self) -> None:
                raw_stdin.flush()
                wrote.set()

            def close(self) -> None:
                raw_stdin.close()

        proc.stdin = _Stdin()  # type: ignore[assignment]
        conn = ACPConnection(cmd_line=["agent"])
        conn._proc = proc
        conn._running = True
        reader = threading.Thread(target=conn._reader_loop, daemon=True)
        reader.start()
        errors: list[BaseException] = []

        def run() -> None:
            try:
                conn.send_request("session/prompt", {"sessionId": "s"}, timeout=30)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        try:
            assert wrote.wait(timeout=2)
            started = time.monotonic()
            proc.kill()
            worker.join(timeout=2)
            _assert_prompt_unblocked(errors, worker)
            assert time.monotonic() - started < 2
        finally:
            if proc.poll() is None:
                proc.kill()
            conn.stop()
            worker.join(timeout=2)
            reader.join(timeout=2)

    def test_malformed_json_unblocks_in_flight_send_request(self):
        conn = ACPConnection(cmd_line=["agent"])
        release = threading.Event()
        entered = threading.Event()
        proc = _live_proc()
        calls = {"n": 0}

        def readline(limit: int = -1) -> bytes:
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                assert release.wait(timeout=2)
                # Non-object JSON is skipped. The next readline is EOF,
                # which ends the loop and must still unblock the prompt.
                return b"[1, 2]\n"
            return b""

        proc.stdout.readline.side_effect = readline
        conn._proc = proc
        conn._running = True
        reader = threading.Thread(target=conn._reader_loop, daemon=True)
        reader.start()
        assert entered.wait(timeout=2)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                conn.send_request("session/prompt", {"sessionId": "s"}, timeout=30)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        try:
            assert _wait_until(lambda: bool(conn._pending))
            release.set()
            worker.join(timeout=2)
            _assert_prompt_unblocked(errors, worker)
            assert "terminated" in str(errors[0]).lower()
        finally:
            release.set()
            conn.stop()
            worker.join(timeout=2)
            reader.join(timeout=2)

    @pytest.mark.parametrize(
        "lines",
        [
            # Treating non-object JSON lines as dicts raises inside the loop and fails an in-flight prompt.
            pytest.param(
                [
                    b"42\n",
                    b"true\n",
                    b"false\n",
                    b'"stray"\n',
                    b"[1, 2]\n",
                    b'{"jsonrpc": "2.0", "id": 1, "result": {"text": "kept-answer"}}\n',
                ],
                id="non_object_json_skipped",
            ),
            # Boolean ``true`` collides with integer id 1 and would steal the response if not rejected.
            pytest.param(
                [
                    b'{"jsonrpc": "2.0", "id": true, "result": {"text": "stolen"}}\n',
                    b'{"jsonrpc": "2.0", "id": [1], "result": {}}\n',
                    b'{"jsonrpc": "2.0", "id": {"n": 1}, "result": {}}\n',
                    b'{"jsonrpc": "2.0", "id": 1, "result": {"text": "kept-answer"}}\n',
                ],
                id="unhashable_id_skipped",
            ),
        ],
    )
    def test_non_standard_json_skipped_while_prompt_in_flight(self, lines: list[bytes]):
        """Non-object JSON and unhashable ids are skipped without killing the reader."""
        conn = ACPConnection(cmd_line=["agent"])
        release = threading.Event()
        entered = threading.Event()
        done = threading.Event()
        proc = _live_proc()
        calls = {"n": 0}

        def readline(limit: int = -1) -> bytes:
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                assert release.wait(timeout=2)
            index = calls["n"] - 1
            if index < len(lines):
                return lines[index]
            # Hold past the assertion so EOF cannot be what delivered the result.
            assert done.wait(timeout=5)
            return b""

        proc.stdout.readline.side_effect = readline
        conn._proc = proc
        conn._running = True
        reader = threading.Thread(target=conn._reader_loop, daemon=True)
        reader.start()
        assert entered.wait(timeout=2)
        results: list[object] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                results.append(conn.send_request("session/prompt", {"sessionId": "s"}, timeout=5))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        try:
            assert _wait_until(lambda: bool(conn._pending))
            release.set()
            worker.join(timeout=2)
            assert worker.is_alive() is False
            assert errors == []
            assert results == [{"text": "kept-answer"}]
            assert reader.is_alive()
        finally:
            done.set()
            release.set()
            conn.stop()
            worker.join(timeout=2)
            reader.join(timeout=2)

    def test_response_buffered_after_child_exit_is_returned(self):
        """In-flight send_request returns a line written as the child exits.

        The child emits a session/update, then waits. The reader is parked
        in that callback when the child writes the JSON-RPC result and
        exits, so the next loop check observes a dead process with the
        answer still unread. That result must win over the exit sweep.
        """
        script = r"""
import json, sys
note = {"jsonrpc": "2.0", "method": "session/update", "params": {}}
sys.stdout.buffer.write((json.dumps(note) + "\n").encode())
sys.stdout.buffer.flush()
sys.stdin.buffer.readline()
resp = {"jsonrpc": "2.0", "id": 1, "result": {"text": "kept-answer"}}
sys.stdout.buffer.write((json.dumps(resp) + "\n").encode())
sys.stdout.buffer.flush()
"""
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        in_callback = threading.Event()
        release = threading.Event()

        def on_notify(method: str, params: object, msg_id: object = None) -> None:
            # Park the reader between lines until the child has exited.
            # A mismatch must not set the gate: the reader swallows callback
            # errors and would otherwise block in the next readline, hiding
            # the poll() race this test is here to catch.
            assert method == "session/update"
            assert params == {}
            assert msg_id is None
            in_callback.set()
            assert release.wait(timeout=5)

        conn = ACPConnection(cmd_line=["agent"])
        conn._proc = proc
        conn._running = True
        conn.set_notification_callback(on_notify)
        reader = threading.Thread(target=conn._reader_loop, daemon=True)
        reader.start()
        results: list[object] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                results.append(conn.send_request("session/prompt", {"sessionId": "s"}, timeout=5))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        try:
            assert in_callback.wait(timeout=2)
            worker.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.01)
            assert proc.poll() is not None
            started = time.monotonic()
            release.set()
            worker.join(timeout=2)
            assert worker.is_alive() is False
            assert errors == []
            assert results == [{"text": "kept-answer"}]
            assert time.monotonic() - started < 2
        finally:
            release.set()
            if proc.poll() is None:
                proc.kill()
            conn.stop()
            if worker.ident is not None:
                worker.join(timeout=2)
            reader.join(timeout=2)

    def test_proc_cleared_between_check_and_readline_is_not_a_reader_error(self, caplog):
        """stop() may null _proc after the loop sees it and before stdout.

        The reader must hold one ``_proc`` reference per iteration. A second
        lookup after ``stop()`` clears ``_proc`` would log a spurious Reader
        error for ``None.stdout``.
        """
        caplog.set_level("ERROR", logger="plugin.acp.acp_connection")
        proc = _live_proc()
        reads = {"n": 0}

        def readline(limit: int = -1) -> bytes:
            reads["n"] += 1
            return b""

        proc.stdout.readline.side_effect = readline

        class _SecondProcReadIsNone(ACPConnection):
            def __getattribute__(self, name: str):
                if name == "_proc":
                    count = object.__getattribute__(self, "_proc_reads")
                    object.__setattr__(self, "_proc_reads", count + 1)
                    if count == 0:
                        return object.__getattribute__(self, "_live_proc")
                    return None
                return object.__getattribute__(self, name)

        conn = _SecondProcReadIsNone(cmd_line=["agent"])
        conn._live_proc = proc
        conn._proc_reads = 0
        conn._running = True
        reader = threading.Thread(target=conn._reader_loop, daemon=True)
        reader.start()
        reader.join(timeout=2)
        assert reader.is_alive() is False
        assert reads["n"] == 1
        assert "Reader error" not in caplog.text

    def test_reader_loop_termination_unblocks_pending_requests(self):
        conn = ACPConnection(cmd_line=["test"])
        mock_proc = MagicMock()
        mock_proc.poll.side_effect = [None, 0]  # running for 1 iteration, then stopped
        mock_proc.stdout.readline.return_value = b""  # EOF
        mock_proc.stdin = MagicMock()
        conn._proc = mock_proc
        conn._running = True

        # Register a pending request manually
        event = threading.Event()
        with conn._lock:
            conn._pending[1] = _Pending(event)

        # Run reader loop (simulating subprocess termination)
        conn._reader_loop()

        # The pending request must have been unblocked immediately
        assert event.is_set()
        entry = conn._pending.get(1)
        assert entry is not None
        assert "error" in entry.response


def _proc_nulled_on_bool(conn: ACPConnection, stdin: object):
    """Process whose truthiness test clears ``conn._proc``.

    ``if self._proc and self._proc.stdin`` loads ``_proc`` twice. The
    truthiness test is the gap ``stop()`` uses to set ``_proc`` to None,
    so the second load can be ``None.stdin`` if the code reads ``_proc`` twice.
    """

    class _Proc:
        def poll(self):
            return None

        def __bool__(self) -> bool:
            conn._proc = None
            return True

        @property
        def stdin(self):
            return stdin

    return _Proc()


class _Stdin:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        return None


class TestStdinWriteCapturesProc:
    """stop() may clear _proc between the two loads in `self._proc and self._proc.stdin`."""

    @staticmethod
    def _resolve_pending(conn: ACPConnection, req_id: int, response: dict) -> None:
        with conn._lock:
            entry = conn._pending.get(req_id)
            if entry is not None and entry.response is None:
                entry.response = response
                entry.event.set()
                conn._notify_idle()

    def test_send_request_writes_captured_proc(self):
        conn = ACPConnection(cmd_line=["agent"])
        stdin = _Stdin()

        def flush() -> None:
            conn._wake_pending("ACP process stopped")

        stdin.flush = flush  # type: ignore[method-assign]
        conn._proc = _proc_nulled_on_bool(conn, stdin)
        conn._running = True
        with pytest.raises(ToolExecutionError, match="stopped"):
            conn.send_request("session/prompt", {"sessionId": "s"}, timeout=2)
        assert stdin.written
        assert b"session/prompt" in stdin.written[0]

    def test_null_error_field_returns_the_result(self):
        """JSON-RPC ``error: null`` is success. The result is returned."""
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        proc.stdin.flush.side_effect = lambda: self._resolve_pending(conn, 1, {"result": {"protocolVersion": 1}, "error": None})
        conn._proc = proc
        conn._running = True
        assert conn.send_request("initialize", {}, timeout=2) == {"protocolVersion": 1}

    @pytest.mark.parametrize(
        ("method", "error_obj", "match", "expected_rpc_code"),
        [
            pytest.param("session/set_model", {"code": -32602, "message": "Unknown model ID: x"}, "Unknown model ID", -32602, id="with_rpc_code"),
            pytest.param("initialize", {"message": "nope"}, "nope", None, id="without_rpc_code"),
        ],
    )
    def test_error_object_raises(self, method: str, error_obj: dict, match: str, expected_rpc_code: int | None):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        proc.stdin.flush.side_effect = lambda: self._resolve_pending(conn, 1, {"error": error_obj})
        conn._proc = proc
        conn._running = True
        with pytest.raises(ToolExecutionError, match=match) as exc_info:
            conn.send_request(method, {}, timeout=2)
        if expected_rpc_code is None:
            assert "rpc_code" not in exc_info.value.details
        else:
            assert exc_info.value.details.get("rpc_code") == expected_rpc_code

    def test_send_request_closed_stdin_is_tool_error(self):
        """A pipe stop() already closed must not escape as ValueError.

        Capturing the process means the write can run after stop() has
        closed stdin. That raises ValueError, not BrokenPipeError.
        """
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()

        def write(data: bytes) -> int:
            raise ValueError("I/O operation on closed file")

        proc.stdin.write.side_effect = write
        conn._proc = proc
        conn._running = True
        with pytest.raises(ToolExecutionError, match="Failed to write"):
            conn.send_request("initialize", {}, timeout=2)

    def test_send_request_non_serializable_params_raises_type_error_and_does_not_leak_pending(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        conn._proc = proc
        conn._running = True
        with pytest.raises(TypeError):
            conn.send_request("session/prompt", {"bad": object()})
        assert conn._pending == {}

    def test_send_request_enqueue_failure_cleans_up_pending(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        conn._proc = proc
        conn._running = True

        def fail_enqueue(item):
            raise RuntimeError("pool down")

        conn._enqueue = fail_enqueue  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="pool down"):
            conn.send_request("initialize", {}, timeout=2)
        assert conn._pending == {}

    def test_send_request_missing_stdin_fails_immediately(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        proc.stdin = None
        conn._proc = proc
        conn._running = True
        with pytest.raises(ToolExecutionError, match="stdin is closed"):
            conn.send_request("initialize", {}, timeout=2)
        assert conn._pending == {}

    def test_send_request_writer_unexpected_exception_recovers(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        proc.stdin.write.side_effect = RuntimeError("boom")
        conn._proc = proc
        conn._running = True

        with pytest.raises(ToolExecutionError, match="Failed to write to ACP: stdin writer failed"):
            conn.send_request("initialize", {}, timeout=2)
        assert conn._writer_thread is not None

        # A following send_request with a working stdin still completes
        def flush() -> None:
            with conn._lock:
                entry = conn._pending.get(2)
                if entry is not None and entry.response is None:
                    entry.response = {"result": {"ok": True}}
                    entry.event.set()
                    conn._notify_idle()

        proc.stdin.write.side_effect = None
        proc.stdin.flush.side_effect = flush
        res = conn.send_request("initialize", {}, timeout=2)
        assert res == {"ok": True}

    def test_send_notification_with_none_stdin_does_not_raise(self):
        conn = ACPConnection(cmd_line=["agent"])
        proc = _live_proc()
        proc.stdin = None
        conn._proc = proc
        conn._running = True
        conn.send_notification("session/cancel", {"sessionId": "s"})

    def test_send_notification_writes_captured_proc(self):
        conn = ACPConnection(cmd_line=["agent"])
        stdin = _Stdin()
        conn._proc = _proc_nulled_on_bool(conn, stdin)
        conn._running = True
        conn.send_notification("session/cancel", {"sessionId": "s"})
        assert _wait_until(lambda: bool(stdin.written))
        assert b"session/cancel" in stdin.written[0]

    def test_send_response_writes_captured_proc(self):
        conn = ACPConnection(cmd_line=["agent"])
        stdin = _Stdin()
        conn._proc = _proc_nulled_on_bool(conn, stdin)
        conn._running = True
        conn.send_response(4, result={"outcome": {"outcome": "cancelled"}})
        assert _wait_until(lambda: bool(stdin.written))
        assert b'"id": 4' in stdin.written[0]

    @pytest.mark.parametrize(
        "result, expected",
        [
            pytest.param(None, {}, id="test_none_defaults_to_dict"),
            pytest.param(False, False, id="test_false_preserved"),
            pytest.param(0, 0, id="test_zero_preserved"),
            pytest.param([], [], id="test_empty_list_preserved"),
            pytest.param("", "", id="test_empty_string_preserved"),
        ],
    )
    def test_send_response_preserves_falsy_results(self, result, expected):
        conn = ACPConnection(cmd_line=["agent"])
        stdin = _Stdin()
        conn._proc = _proc_nulled_on_bool(conn, stdin)
        conn._running = True
        conn.send_response(4, result=result)
        assert _wait_until(lambda: bool(stdin.written))
        payload = json.loads(stdin.written[0].decode("utf-8"))
        assert payload["result"] == expected
        assert payload["id"] == 4


def test_is_alive_does_not_reread_proc():
    """stop() may null _proc between the None check and poll().

    ``is_alive`` must load ``_proc`` once. A second read after ``stop()`` nulls
    it yields ``None.poll()`` and a false not-alive result.
    """
    proc = _live_proc()

    class _SecondProcReadIsNone(ACPConnection):
        def __getattribute__(self, name: str):
            if name == "_proc":
                count = object.__getattribute__(self, "_proc_reads")
                object.__setattr__(self, "_proc_reads", count + 1)
                if count == 0:
                    return object.__getattribute__(self, "_live_proc")
                return None
            return object.__getattribute__(self, name)

    conn = _SecondProcReadIsNone(cmd_line=["agent"])
    conn._live_proc = proc
    conn._proc_reads = 0
    assert conn.is_alive is True
    assert conn._proc_reads == 1


def test_notify_callback_cleared_mid_dispatch_still_runs(caplog):
    """shutdown() may null the callback between the check and the call."""
    caplog.set_level("ERROR", logger="plugin.acp.acp_connection")
    called: list[str] = []

    def on_notify(method: str, params: object, msg_id: object) -> None:
        called.append(method)

    class _SecondCallbackReadIsNone(ACPConnection):
        def __getattribute__(self, name: str):
            if name == "_notify_callback":
                count = object.__getattribute__(self, "_cb_reads")
                object.__setattr__(self, "_cb_reads", count + 1)
                if count == 0:
                    return object.__getattribute__(self, "_live_cb")
                return None
            return object.__getattribute__(self, name)

    conn = _SecondCallbackReadIsNone(cmd_line=["agent"])
    conn._live_cb = on_notify
    conn._cb_reads = 0
    proc = _live_proc()
    proc.stdout.readline.side_effect = [
        b'{"jsonrpc":"2.0","method":"session/update","params":{}}\n',
        b"",
    ]
    conn._proc = proc
    conn._running = True
    conn._reader_loop()
    assert called == ["session/update"]
    assert conn._cb_reads == 1
    assert "Notification callback error" not in caplog.text


def test_stop_keeps_stderr_drain_for_reader(caplog):
    """A normal Stop must not drop the drain the reader finally logs."""
    caplog.set_level("WARNING", logger="plugin.acp.acp_connection")
    conn = ACPConnection(["agent"])
    drain = MagicMock()
    drain.text.return_value = "child said no"
    drain.finish_text.return_value = "child said no\n"
    conn._stderr_drain = drain
    proc = _live_proc()
    proc.stdout.readline.return_value = b""
    proc.wait.return_value = 0
    conn._proc = proc
    conn._running = True
    conn.stop()
    assert conn._stderr_drain is drain
    assert conn.stderr_text() == "child said no"
    conn._reader_loop()
    drain.finish_text.assert_called()
    assert "child said no" in caplog.text


def test_failed_stdin_write_is_logged(caplog):
    caplog.set_level("DEBUG", logger="plugin.acp.acp_connection")
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    proc.stdin.write.side_effect = BrokenPipeError("closed")
    conn._proc = proc
    conn._running = True
    conn.send_notification("session/cancel", {"sessionId": "s"})
    if not is_release_build():  # log.debug call site is stripped in release bundles
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "ACP stdin write failed" not in caplog.text:
            time.sleep(0.01)
        assert "ACP stdin write failed" in caplog.text
    conn.stop()


def test_null_id_error_completes_the_pending_request():
    """A JSON-RPC parse error uses id null. It is not a notification."""
    conn = ACPConnection(["agent"])
    event = threading.Event()
    conn._pending[1] = _Pending(event)
    called: list[tuple[object, ...]] = []
    conn.set_notification_callback(lambda *args: called.append(args))
    conn._running = True
    line = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n"
    proc = _live_proc()
    proc.stdout.readline.side_effect = [line.encode(), b""]
    conn._proc = proc
    conn._reader_loop()
    assert event.is_set()
    assert conn._pending[1].response["error"]["message"] == "Parse error"
    assert called == []


def test_stop_flushes_before_tree_kill():
    from unittest.mock import MagicMock

    conn = ACPConnection(["dummy"])
    mock_proc = MagicMock()
    mock_stdin = MagicMock()
    mock_proc.stdin = mock_stdin

    events = []

    def mock_write(_data):
        events.append("write")

    def mock_kill(_proc):
        events.append("kill")

    mock_stdin.write.side_effect = mock_write

    conn._proc = mock_proc
    conn._running = True
    mock_proc.poll.return_value = None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("plugin.acp.acp_connection.kill_process_tree", mock_kill)
        conn.send_notification("session/cancel", {})
        conn.stop()

        for _ in range(50):
            if "kill" in events:
                break
            time.sleep(0.01)

    assert "write" in events, "write was never called"
    assert "kill" in events, "process tree kill was never called"
    assert events.index("write") < events.index("kill")
    mock_proc.stdout.close.assert_not_called()


def test_json_array_is_not_sliced_into_an_object():
    from plugin.acp.acp_connection import _accept_message

    assert _accept_message('[{"a": 1}]') is None


def test_brace_after_a_prefix_still_parses():
    from plugin.acp.acp_connection import _accept_message

    msg = _accept_message('log {"jsonrpc":"2.0","method":"session/update","params":{}}')
    assert msg is not None
    assert msg["method"] == "session/update"


def test_bracket_log_prefix_still_parses():
    from plugin.acp.acp_connection import _accept_message

    msg = _accept_message('[INFO] {"jsonrpc":"2.0","method":"session/update","params":{}}')
    assert msg is not None
    assert msg["method"] == "session/update"


def test_brace_inside_prefix_still_parses():
    from plugin.acp.acp_connection import _accept_message

    msg = _accept_message('[12:00] {info} {"jsonrpc":"2.0","id":1,"result":{"ok":true}}')
    assert msg is not None
    assert msg["id"] == 1
    assert msg["result"] == {"ok": True}


def test_truncated_object_is_not_sliced_into_nested_object():
    from plugin.acp.acp_connection import _accept_message

    assert _accept_message('{"jsonrpc":"2.0","id":1,"result":{"ok":true}') is None


def test_prefixed_truncated_object_is_not_sliced_into_nested_object():
    from plugin.acp.acp_connection import _accept_message

    assert _accept_message('[INFO] {"jsonrpc":"2.0","id":5,"result":{"id":1,"result":{"stopReason":"end_turn"}}') is None


def test_integral_float_id_completes_the_integer_request():
    conn = ACPConnection(["agent"])
    event = threading.Event()
    conn._pending[1] = _Pending(event)
    conn._running = True
    line = json.dumps({"jsonrpc": "2.0", "id": 1.0, "result": {"ok": True}}) + "\n"
    proc = _live_proc()
    proc.stdout.readline.side_effect = [line.encode(), b""]
    conn._proc = proc
    conn._reader_loop()
    assert event.is_set()
    assert conn._pending[1].response["result"] == {"ok": True}


def test_fractional_float_id_does_not_complete_the_request():
    conn = ACPConnection(["agent"])
    event = threading.Event()
    conn._pending[1] = _Pending(event)
    conn._running = True
    line = json.dumps({"jsonrpc": "2.0", "id": 1.5, "result": {"ok": True}}) + "\n"
    proc = _live_proc()
    proc.stdout.readline.side_effect = [line.encode(), b""]
    conn._proc = proc
    conn._reader_loop()
    assert conn._pending[1].response["error"]["message"] == "ACP process terminated"
    assert "result" not in conn._pending[1].response
    assert all("result" not in (entry.response or {}) for entry in conn._pending.values())


def test_inbound_lines_extend_the_idle_wait():
    """Silence times out. Accepted-line bumps of the clock keep the wait alive."""
    conn = ACPConnection(["agent"])
    proc = _live_proc()
    conn._proc = proc
    conn._running = True

    def bump() -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not conn._pending:
            time.sleep(0.01)
        assert conn._pending
        # send_request stamps the clock at the start of the wait, after pending.
        time.sleep(0.05)
        end = time.monotonic() + 0.55
        while time.monotonic() < end:
            conn._notify_idle(time.monotonic())
            time.sleep(0.04)

    bumper = threading.Thread(target=bump)
    bumper.start()
    started = time.monotonic()
    try:
        with pytest.raises(ACPTimeoutError):
            conn.send_request("session/prompt", {}, timeout=0.3)
    finally:
        conn.stop()
        bumper.join(timeout=2)
    assert time.monotonic() - started >= 0.5


def test_watchdog_does_not_kill_again_when_wait_returns():
    conn = ACPConnection(["agent"])
    proc = _live_proc()
    proc.wait.return_value = 0
    kills: list[object] = []
    conn._proc = proc
    conn._running = True
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("plugin.acp.acp_connection.kill_process_tree", lambda process: kills.append(process))
        conn.stop()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(kills) < 1:
            time.sleep(0.01)
        time.sleep(0.2)
    assert len(kills) == 1


def test_watchdog_kills_when_wait_times_out():
    conn = ACPConnection(["agent"])
    proc = _live_proc()
    proc.wait.side_effect = subprocess.TimeoutExpired(cmd="agent", timeout=0.5)
    kills: list[object] = []
    conn._proc = proc
    conn._running = True
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("plugin.acp.acp_connection.kill_process_tree", lambda process: kills.append(process))
        conn.stop()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(kills) < 2:
            time.sleep(0.01)
    assert len(kills) >= 2


def test_reader_answers_a_request_when_the_callback_is_gone():
    conn = ACPConnection(["agent"])
    conn._running = True
    conn._notify_callback = None
    replies = []

    def send_response(msg_id, result=None, error=None):
        replies.append((msg_id, result, error))

    conn.send_response = send_response  # type: ignore[method-assign]
    permission = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "session/request_permission", "params": {}}) + "\n"
    fs_read = json.dumps({"jsonrpc": "2.0", "id": 5, "method": "fs/read_text_file", "params": {}}) + "\n"
    note = json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {}}) + "\n"
    proc = _live_proc()
    proc.stdout.readline.side_effect = [permission.encode(), fs_read.encode(), note.encode(), b""]
    conn._proc = proc
    conn._reader_loop()
    assert replies == [
        (4, {"outcome": {"outcome": "cancelled"}}, None),
        (5, None, {"code": -32601, "message": "Method not found: fs/read_text_file"}),
    ]


def test_agent_request_ids_are_echoed_and_do_not_complete_an_integer_request():
    conn = ACPConnection(["agent"])
    conn._running = True
    conn._notify_callback = None
    recorder = []

    def send_response(msg_id, result=None, error=None):
        recorder.append((msg_id, result, error))

    conn.send_response = send_response  # type: ignore[method-assign]
    event = threading.Event()
    pending = _Pending(event)
    conn._pending[1] = pending

    lines = [
        b'{"jsonrpc":"2.0","id":1.0,"method":"session/update","params":{}}\n',
        b'{"jsonrpc":"2.0","id":1.5,"method":"fs/read_text_file","params":{}}\n',
        b'{"jsonrpc":"2.0","id":true,"method":"session/request_permission","params":{}}\n',
        b'{"jsonrpc":"2.0","id":[1],"method":"fs/read_text_file","params":{}}\n',
    ]
    done = threading.Event()
    calls = {"n": 0}

    def readline(limit: int = -1) -> bytes:
        calls["n"] += 1
        index = calls["n"] - 1
        if index < len(lines):
            return lines[index]
        assert done.wait(timeout=5)
        return b""

    proc = _live_proc()
    proc.stdout.readline.side_effect = readline
    conn._proc = proc

    reader = threading.Thread(target=conn._reader_loop, daemon=True)
    reader.start()

    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(recorder) < 4:
            time.sleep(0.01)

        assert recorder == [
            (1.0, None, {"code": -32601, "message": "Method not found: session/update"}),
            (1.5, None, {"code": -32601, "message": "Method not found: fs/read_text_file"}),
            (True, {"outcome": {"outcome": "cancelled"}}, None),
            ([1], None, {"code": -32601, "message": "Method not found: fs/read_text_file"}),
        ]
        assert type(recorder[0][0]) is float
        assert type(recorder[1][0]) is float
        assert type(recorder[2][0]) is bool
        assert pending.event.is_set() is False
        assert pending.response is None
    finally:
        done.set()
        conn.stop()
        reader.join(timeout=2)


def _wait_until(pred) -> bool:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_request_after_the_writer_stops_fails_without_a_new_thread():
    conn = ACPConnection(["agent"])
    proc = _live_proc()
    conn._proc = proc
    conn._running = True
    names: list[str | None] = []
    from plugin.framework.worker_pool import run_in_background as real_run

    def run(*args, **kwargs):
        names.append(kwargs.get("name"))
        return real_run(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("plugin.acp.acp_connection.run_in_background", run)
        patch.setattr("plugin.acp.acp_connection.kill_process_tree", lambda process: None)
        conn._enqueue(_QueuedStop(proc))
        # The handle is cleared in the writer's finally. Waiting for that,
        # Wait for the writer handle to clear, not only _closed, or a second writer starts.
        assert _wait_until(lambda: conn._writer_thread is None)
        event = threading.Event()
        conn._pending[3] = _Pending(event)
        conn._enqueue(_QueuedWrite(proc, b"{}\n", 3))
        assert event.wait(timeout=1)
    assert "Failed to write" in conn._pending[3].response["error"]["message"]
    assert names == ["acp-writer"]


def test_write_queued_behind_stop_is_failed():
    conn = ACPConnection(["agent"])
    proc = _live_proc()
    event = threading.Event()
    conn._pending[8] = _Pending(event)
    conn._write_queue.put(_QueuedStop(proc))
    conn._write_queue.put(_QueuedWrite(proc, b"{}\n", 8))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("plugin.acp.acp_connection.kill_process_tree", lambda process: None)
        conn._ensure_writer()
        assert event.wait(timeout=2)
    assert "Failed to write" in conn._pending[8].response["error"]["message"]


def test_start_keeps_worker_stdio_and_default_drain_name():
    import os
    from typing import Any
    import plugin.framework.managed_subprocess as ms

    wrapper_records: dict[str, Any] = {}

    def fake_wrap_command(cmd, *, env=None, cwd=None, watch_bus=False):
        wrapper_records["env"] = env
        wrapper_records["cwd"] = cwd
        wrapper_records["watch_bus"] = watch_bus
        return list(cmd)

    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    fake_proc = MagicMock()
    fake_proc.pid = 4242
    fake_proc.stderr = MagicMock()
    fake_proc.stdin = MagicMock()
    fake_proc.stdout = MagicMock()
    fake_proc.poll.return_value = 0

    def fake_popen(cmd, **kwargs):
        popen_calls.append((cmd, kwargs))
        return fake_proc

    drain_calls: list[tuple[Any, dict[str, Any]]] = []
    fake_drain = MagicMock()

    def fake_start_stderr_drain(stream, **kwargs):
        drain_calls.append((stream, kwargs))
        return fake_drain

    prev_sentinel = os.environ.get("WRITERAGENT_ACP_SPAWN_SENTINEL")
    os.environ["WRITERAGENT_ACP_SPAWN_SENTINEL"] = "secret"

    conn = None
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("plugin.scripting.sandbox.wrap_command_for_sandbox", fake_wrap_command)
            patch.setattr("plugin.framework.managed_subprocess.subprocess.Popen", fake_popen)
            patch.setattr("plugin.framework.managed_subprocess.start_stderr_drain", fake_start_stderr_drain)
            patch.setattr("plugin.acp.acp_connection.run_in_background", lambda *args, **kwargs: MagicMock())

            conn = ACPConnection(["agent", "--flag"], env={"EXTRA": "1"}, cwd="/work")
            conn.start()

            assert len(popen_calls) == 1
            cmd, popen_kw = popen_calls[0]
            assert cmd == ["agent", "--flag"]

            assert popen_kw["stdin"] is subprocess.PIPE
            assert popen_kw["stdout"] is subprocess.PIPE
            assert popen_kw["stderr"] is subprocess.PIPE
            assert popen_kw["bufsize"] == 0
            assert popen_kw["cwd"] == "/work"

            env = popen_kw["env"]
            assert isinstance(env, dict)
            assert env.get("EXTRA") == "1"
            assert env.get("WRITERAGENT_ACP_SPAWN_SENTINEL") == "secret"
            assert env is not os.environ

            assert wrapper_records["env"] is env
            assert wrapper_records["cwd"] == "/work"
            assert wrapper_records["watch_bus"] is False

            if sys.platform == "win32":
                assert popen_kw.get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)
                assert "start_new_session" not in popen_kw
            else:
                assert popen_kw.get("start_new_session") is True
                assert "creationflags" not in popen_kw

            assert len(drain_calls) == 1
            stream, drain_kw = drain_calls[0]
            assert stream is fake_proc.stderr
            assert drain_kw == {"name": "managed-stderr-4242"}

            assert conn._proc is conn._managed.popen
            assert conn._stderr_drain is conn._managed.stderr_tail

            assert conn._managed in ms._instances
            conn._managed.unregister()
            assert conn._managed not in ms._instances
    finally:
        if conn is not None and conn._managed is not None:
            conn._managed.unregister()
        if prev_sentinel is None:
            os.environ.pop("WRITERAGENT_ACP_SPAWN_SENTINEL", None)
        else:
            os.environ["WRITERAGENT_ACP_SPAWN_SENTINEL"] = prev_sentinel


def test_send_request_and_notification_falsy_params():
    conn = ACPConnection(cmd_line=["agent"])
    stdin = _Stdin()
    proc = _live_proc()
    proc.stdin = stdin
    conn._proc = proc
    conn._running = True

    # send_notification with params=""
    conn.send_notification("notify", params="")
    for _ in range(50):
        if stdin.written:
            break
        time.sleep(0.01)
    assert len(stdin.written) == 1
    msg0 = json.loads(stdin.written[0].decode("utf-8"))
    assert msg0["params"] == ""
    assert '"params": ""' in stdin.written[0].decode("utf-8")

    # send_request("m", params=[])
    def answer(expected_writes):
        for _ in range(100):
            if len(stdin.written) >= expected_writes and conn._pending:
                break
            time.sleep(0.01)
        with conn._lock:
            for _req_id, pending in conn._pending.items():
                pending.response = {"result": "ok"}
                pending.event.set()
            conn._notify_idle()

    t = threading.Thread(target=answer, args=(2,))
    t.start()
    res = conn.send_request("m", params=[], timeout=2)
    t.join(timeout=2)
    assert res == "ok"
    assert len(stdin.written) >= 2
    msg1 = json.loads(stdin.written[1].decode("utf-8"))
    assert msg1["params"] == []

    # send_request("m", params=0)
    t = threading.Thread(target=answer, args=(3,))
    t.start()
    res = conn.send_request("m", params=0, timeout=2)
    t.join(timeout=2)
    assert res == "ok"
    assert len(stdin.written) >= 3
    msg2 = json.loads(stdin.written[2].decode("utf-8"))
    assert msg2["params"] == 0


def test_oversized_stdout_line_discarded_and_next_line_parsed():
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    oversized = b"X" * _STDOUT_LINE_MAX
    valid_json = b'{"jsonrpc": "2.0", "method": "session/update", "params": {"status": "ok"}}\n'
    chunks = [oversized, b"tail_of_long_line\n", valid_json, b""]
    calls = {"n": 0}

    def readline(limit: int = -1) -> bytes:
        idx = calls["n"]
        calls["n"] += 1
        if idx < len(chunks):
            return chunks[idx]
        return b""

    proc.stdout.readline.side_effect = readline
    conn._proc = proc
    conn._running = True

    received: list[tuple[str, Any, Any]] = []
    conn.set_notification_callback(lambda m, p, i: received.append((m, p, i)))

    conn._reader_loop()

    assert len(received) == 1
    assert received[0][0] == "session/update"
    assert received[0][1] == {"status": "ok"}


def test_is_healthy_and_reader_exit_kills_tree(monkeypatch):
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    conn._proc = proc
    conn._running = False
    assert conn.is_alive is True
    assert conn.is_healthy is False

    conn._running = True
    assert conn.is_alive is True
    assert conn.is_healthy is True

    proc.poll.return_value = 0
    assert conn.is_alive is False
    assert conn.is_healthy is False

    # Reset proc to live for reader EOF test
    proc.poll.return_value = None
    proc.stdout.readline.return_value = b""
    conn._running = True

    killed: list[Any] = []
    monkeypatch.setattr("plugin.acp.acp_connection.kill_process_tree", lambda p: killed.append(p))

    conn._reader_loop()

    assert conn._running is False
    assert conn.is_alive is True
    assert conn.is_healthy is False
    assert killed == [proc]


def _lone_surrogate_in(value: Any) -> bool:
    if isinstance(value, str):
        return any("\ud800" <= ch <= "\udfff" for ch in value)
    if isinstance(value, dict):
        return any(_lone_surrogate_in(k) or _lone_surrogate_in(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_lone_surrogate_in(item) for item in value)
    return False


def _update_line(text_escape: str) -> bytes:
    return (
        '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"'
        + text_escape
        + '"}}}}\n'
    ).encode("ascii")


def test_split_emoji_halves_are_joined_before_the_callback():
    """A JavaScript agent can cut 😀 between \\ud83d and \\ude00. PyUNO must not see either half."""
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    proc.stdout.readline.side_effect = [_update_line("\\ud83d"), _update_line("\\ude00"), b""]
    conn._proc = proc
    conn._running = True
    received: list[Any] = []
    conn.set_notification_callback(lambda method, params, msg_id: received.append(params))
    conn._reader_loop()
    texts = [params["update"]["content"]["text"] for params in received]
    assert texts
    assert not any(_lone_surrogate_in(params) for params in received)
    assert "".join(texts) == "😀"


def test_unpaired_surrogate_halves():
    """A low half with no partner becomes U+FFFD; a high half with no partner is dropped."""
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    proc.stdout.readline.side_effect = [_update_line("\\ude00"), b""]
    conn._proc = proc
    conn._running = True
    received: list[Any] = []
    conn.set_notification_callback(lambda method, params, msg_id: received.append(params))
    conn._reader_loop()
    assert len(received) == 1
    text = received[0]["update"]["content"]["text"]
    assert text == "\ufffd"
    assert not _lone_surrogate_in(received[0])

    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    proc.stdout.readline.side_effect = [_update_line("a\\ud83d"), _update_line("b"), b""]
    conn._proc = proc
    conn._running = True
    received = []
    conn.set_notification_callback(lambda method, params, msg_id: received.append(params))
    conn._reader_loop()
    texts = [params["update"]["content"]["text"] for params in received]
    assert texts == ["a", "b"]
    assert not any(_lone_surrogate_in(params) for params in received)


def test_deeply_nested_surrogate_line_does_not_stop_the_reader():
    """A nested line whose surrogate clean overflows is skipped; the next line still arrives."""
    conn = ACPConnection(cmd_line=["agent"])
    proc = _live_proc()
    nested = (
        '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"\\ud83d"}},"d":'
        + "[" * 2000
        + "]" * 2000
        + "}}\n"
    ).encode("ascii")
    proc.stdout.readline.side_effect = [nested, _update_line("ok"), b""]
    conn._proc = proc
    conn._running = True
    received: list[Any] = []
    conn.set_notification_callback(lambda method, params, msg_id: received.append(params))
    conn._reader_loop()
    texts = [params["update"]["content"]["text"] for params in received]
    assert texts == ["ok"]


def test_waiting_for_user_holds_the_idle_timeout():
    """A permission box can stay open past the idle budget. The wait ends after the box closes."""
    conn = ACPConnection(["agent"])
    conn._proc = _live_proc()
    conn._running = True
    waiting = {"on": True}
    conn.waiting_for_user = lambda: waiting["on"]
    errors: list[BaseException] = []
    done = threading.Event()

    def run() -> None:
        try:
            conn.send_request("session/prompt", {}, timeout=0.2)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert _wait_until(lambda: bool(conn._pending))
        assert not done.wait(timeout=0.5)
        waiting["on"] = False
        assert done.wait(timeout=2)
        worker.join(timeout=2)
        assert worker.is_alive() is False
        assert errors
        assert isinstance(errors[0], ACPTimeoutError)
    finally:
        waiting["on"] = False
        conn.stop()
        worker.join(timeout=2)


def test_send_response_restarts_the_idle_clock():
    """Answering the agent starts its silence again, the same way an inbound line does."""
    conn = ACPConnection(["agent"])
    conn._proc = _live_proc()
    conn._running = True
    conn._last_inbound_at = 0.0
    conn.send_response(99, result={})
    assert conn._last_inbound_at > 0
    conn.stop()
    writer = conn._writer_thread
    if writer is not None:
        writer.join(timeout=2)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group")
def test_dead_child_holding_stdout_fails_the_request(monkeypatch):
    """The agent exits, a grandchild keeps stdout, and the request must not sit on the idle timeout."""
    monkeypatch.setattr("plugin.acp.acp_connection._DEAD_CHILD_SILENCE_SEC", 0.1)
    script = r"""
import subprocess
import sys
sys.stdin.readline()
subprocess.Popen(["sleep", "60"], stdout=sys.stdout, stderr=sys.stderr)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    leader_pid = proc.pid
    conn = ACPConnection(cmd_line=["agent"])
    conn._proc = proc
    conn._running = True
    reader = threading.Thread(target=conn._reader_loop, daemon=True)
    reader.start()
    errors: list[BaseException] = []
    done = threading.Event()

    def run() -> None:
        try:
            conn.send_request("session/prompt", {"sessionId": "s"}, timeout=10)
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        # Hang guard: the idle timeout is 10s, so finishing sooner means the dead child ended the wait.
        assert done.wait(timeout=3)
        worker.join(timeout=2)
        assert worker.is_alive() is False
        assert errors
        assert isinstance(errors[0], ToolExecutionError)
        assert "ACP process terminated" in str(errors[0])
        gone = False
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.killpg(leader_pid, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.01)
        assert gone
    finally:
        conn.stop()
        worker.join(timeout=2)
        reader.join(timeout=2)
        try:
            os.killpg(leader_pid, 9)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
