import errno
import io
import json
import os
import subprocess
import sys
import threading
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.ipc import read_json_line as real_read_json_line
from plugin.framework.managed_subprocess import ManagedSubprocess
from plugin.audio.recorder_service import (
    Recording,
    make_temp_wav_path,
    resolve_recording_python,
)


def _recording_child(proc: MagicMock, drain: object | None = None) -> Recording:
    return Recording(ManagedSubprocess.wrap_existing(proc, label="audio-recorder", stderr_tail=drain))  # type: ignore[arg-type]


class _ClosingStringIO(StringIO):
    """StringIO that preserves getvalue() after close()."""

    def __init__(self, initial_value: str = "") -> None:
        super().__init__(initial_value)
        self._saved_value = ""

    def close(self) -> None:
        if not self.closed:
            self._saved_value = self.getvalue()
        super().close()

    def getvalue(self) -> str:
        if self.closed:
            return self._saved_value
        return super().getvalue()


def test_reap_kills_the_group_before_dropping_stderr(monkeypatch):
    proc = MagicMock()
    proc.pid = 99
    proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="rec", timeout=1),
        subprocess.TimeoutExpired(cmd="rec", timeout=1),
        None,
    ]
    order: list[str] = []
    proc.terminate.side_effect = lambda: order.append("terminate")
    drain = MagicMock()
    drain.join.side_effect = lambda timeout=None: order.append("join")
    child = _recording_child(proc, drain)

    def _kill(target):
        order.append("kill")
        assert target is proc

    monkeypatch.setattr("plugin.audio.recorder_service.kill_process_tree", _kill)
    child._reap(0.01)
    assert order == ["terminate", "kill", "join"]


def test_wait_for_recording_ready_accepts_ready_line():
    proc = MagicMock()
    proc.stdout = MagicMock()
    proc.stdout.readline.return_value = json.dumps({"status": "ready"}) + "\n"
    _recording_child(proc).wait_ready()


def test_finish_recording_stop_returns_path():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.return_value = 0
    child = _recording_child(proc)
    child.handoff.note_ok("/tmp/x.wav")

    assert child.finish() == "/tmp/x.wav"


def test_signal_recording_stop_writes_stop_command():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = _ClosingStringIO()

    _recording_child(proc).signal_stop()
    assert proc.stdin.getvalue() == json.dumps({"command": "stop"}) + "\n"


def test_signal_recording_stop_noop_when_already_exited():
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdin = _ClosingStringIO()

    _recording_child(proc).signal_stop()
    assert proc.stdin.getvalue() == ""


def test_signal_recording_stop_broken_pipe_while_poll_still_running():
    """poll() can still report running after the child has closed stdin.

    On POSIX a child closes pipes before waitpid reports exit, so the stop
    write raises BrokenPipeError while poll() is still None.
    """
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = os.fdopen(write_fd, "w")
    try:
        _recording_child(proc).signal_stop()
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def test_signal_recording_stop_write_failure_while_alive_raises():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdin.write.side_effect = OSError("stdin write failed")

    with pytest.raises(RuntimeError, match="Failed to signal recording subprocess"):
        _recording_child(proc).signal_stop()


def test_signal_recording_stop_einval_while_poll_still_running():
    """Windows reports a closed stdin as EINVAL while poll() is still None.

    CPython subprocess.Popen._stdin_write maps that closed-pipe write to
    EINVAL, the same race BrokenPipeError covers on POSIX.
    """
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdin.write.side_effect = OSError(errno.EINVAL, "Invalid argument")

    _recording_child(proc).signal_stop()


def test_signal_stop_and_terminate_ignore_closed_stdin():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = _ClosingStringIO()
    proc.stdin.close()
    child = _recording_child(proc)

    child.signal_stop()
    child.terminate()


def test_signal_stop_reraises_value_error_when_stdin_open():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = MagicMock()
    proc.stdin.closed = False
    proc.stdin.write.side_effect = ValueError("bad json value")

    with pytest.raises(RuntimeError, match="Failed to signal recording subprocess"):
        _recording_child(proc).signal_stop()


def test_signal_stop_broken_pipe_leaves_crash_to_monitor_and_finish():
    """A stop write that loses the exit race must not replace crash reporting."""
    stdin_r, stdin_w = os.pipe()
    os.close(stdin_r)
    stdout_r, stdout_w = os.pipe()
    alive = True
    proc = MagicMock()
    proc.poll.side_effect = lambda: None if alive else -11
    proc.wait.return_value = -11
    proc.stdin = os.fdopen(stdin_w, "w")
    proc.stdout = os.fdopen(stdout_r, "r")
    errors: list[str] = []
    child = _recording_child(proc)
    try:
        child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
        child.signal_stop()
        alive = False
        os.close(stdout_w)
        stdout_w = -1
        assert child.monitor is not None
        child.monitor.join(timeout=2.0)
        with pytest.raises(RuntimeError, match="Recording subprocess exited unexpectedly"):
            child.finish(timeout_sec=0.5)
    finally:
        if stdout_w >= 0:
            try:
                os.close(stdout_w)
            except OSError:
                pass
        try:
            proc.stdin.close()
        except OSError:
            pass
        if child.monitor is not None:
            child.monitor.join(timeout=2.0)

    assert errors == ["Recording subprocess exited unexpectedly."]
    assert child.handoff.snapshot_error() == "Recording subprocess exited unexpectedly."


def test_finish_recording_stop_returns_path_and_reaps():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = _ClosingStringIO()
    proc.wait.return_value = 0
    child = _recording_child(proc)
    child.handoff.note_ok("/tmp/y.wav")

    assert child.finish() == "/tmp/y.wav"
    proc.wait.assert_called()


def test_monitor_recording_stdout_skips_non_json_lines_before_ok():
    """Stray non-JSON lines (e.g. ALSA warnings or library prints) must be skipped."""
    proc = MagicMock()
    proc.poll.side_effect = [None, None, 0]
    proc.stdout = StringIO("ALSA lib pcm.c: unknown PCM\n" + json.dumps({"status": "ok", "path": "/tmp/good.wav"}) + "\n")
    child = _recording_child(proc)

    child.start_monitor(on_auto_stopped=lambda _p: None)
    assert child.monitor is not None
    child.monitor.join(timeout=2.0)
    assert child.handoff.snapshot_path() == "/tmp/good.wav"


def test_stop_recording_via_handoff_reaps_on_timeout():
    """Handoff timeout must reap the child process via try/finally."""
    from plugin.audio.recorder_service import _RECORDING_REAP_TIMEOUT_SEC

    proc = MagicMock()
    proc.poll.return_value = None
    # StringIO.write returns a length, so the stop line is sent and wait_for_path can time out.
    proc.stdin = StringIO()
    drain = MagicMock()
    child = _recording_child(proc, drain)

    # Note nothing so wait_for_path times out
    with pytest.raises(RuntimeError, match="timed out"):
        child.finish(timeout_sec=0.01)

    proc.wait.assert_called_with(timeout=_RECORDING_REAP_TIMEOUT_SEC)
    drain.join.assert_called()


def test_wait_for_recording_ready_eof_raises_runtime_error():
    proc = MagicMock()
    proc.stdout = StringIO("")
    proc.stderr = StringIO("")
    proc.poll.return_value = None

    with pytest.raises(RuntimeError, match="ended before responding"):
        _recording_child(proc).wait_ready(timeout_sec=0.01)


def test_resolve_recording_python_requires_venv():
    with patch("plugin.audio.recorder_service.configured_venv_path", return_value=""):
        exe, err = resolve_recording_python()
        assert exe is None
        assert "Settings" in err


def test_stop_gets_ok_path_already_consumed_by_stdout_monitor():
    """Manual Stop Rec must still get the WAV while the silence monitor is running.

    The monitor is the only stdout reader. It used to ignore ``{"status":"ok"}``,
    so a second reader in ``Recording.finish`` lost the path and timed out.
    Stop now waits on the handoff after that line has already been consumed.
    """
    import time

    wav_path = "/tmp/manual-stop.wav"
    stdout = StringIO(
        json.dumps({"status": "silence_progress", "ms": 250}) + "\n"
        + json.dumps({"status": "ok", "path": wav_path}) + "\n"
    )
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdin = _ClosingStringIO()
    proc.stdout = stdout
    proc.wait.return_value = 0
    child = _recording_child(proc)

    progress: list[int] = []
    child.start_monitor(
        on_auto_stopped=lambda _path: None,
        on_silence_progress=progress.append,
    )
    deadline = time.monotonic() + 2
    while child.handoff.snapshot_path() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert child.monitor is not None
    child.monitor.join(timeout=2)

    # The ok line is gone from stdout. A competing read would see EOF.
    assert stdout.read() == ""
    assert progress == [250]
    assert child.handoff.snapshot_path() == wav_path
    child.signal_stop()
    assert child.finish(timeout_sec=1) == wav_path
    assert json.loads(proc.stdin.getvalue()) == {"command": "stop"}


def test_audio_record_main_accepts_only_json_stop_command():
    from plugin.audio.venv.record_main import _is_stop_command

    assert _is_stop_command(json.dumps({"command": "stop"}))
    assert not _is_stop_command("stop\n")
    assert not _is_stop_command(json.dumps({"command": "continue"}))


def test_stdin_stop_reader_sets_event_on_eof(monkeypatch):
    from plugin.audio.venv.record_main import _stdin_stop_reader

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    stop_event = threading.Event()
    _stdin_stop_reader(stop_event)
    assert stop_event.is_set()


def test_stdin_stop_reader_sets_event_on_stop_and_returns(monkeypatch):
    from plugin.audio.venv.record_main import _stdin_stop_reader

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"command": "stop"}) + "\nNEXT\n"))
    stop_event = threading.Event()
    _stdin_stop_reader(stop_event)
    assert stop_event.is_set()


def test_stdin_stop_reader_sets_event_when_read_raises(monkeypatch):
    from plugin.audio.venv.record_main import _stdin_stop_reader

    class _RaisingStdin:
        def __iter__(self):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(sys, "stdin", _RaisingStdin())
    stop_event = threading.Event()
    with pytest.raises(UnicodeDecodeError):
        _stdin_stop_reader(stop_event)
    assert stop_event.is_set()


def test_error_line_wakes_handoff_without_callback():
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdout = StringIO(json.dumps({"status": "error", "message": "mic gone"}) + "\n")
    child = _recording_child(proc)

    child.start_monitor(on_auto_stopped=lambda _p: None, on_error=None)
    assert child.monitor is not None
    child.monitor.join(timeout=2.0)
    with pytest.raises(RuntimeError, match="mic gone"):
        child.handoff.wait_for_path(0.01)

    # Error line with no message defaults to "Audio recording failed."
    proc2 = MagicMock()
    proc2.poll.return_value = 0
    proc2.stdout = StringIO(json.dumps({"status": "error"}) + "\n")
    child2 = _recording_child(proc2)

    child2.start_monitor(on_auto_stopped=lambda _p: None, on_error=None)
    assert child2.monitor is not None
    child2.monitor.join(timeout=2.0)
    with pytest.raises(RuntimeError, match="Audio recording failed."):
        child2.handoff.wait_for_path(0.01)


def test_callback_exception_still_reads_ok():
    proc = MagicMock()
    proc.poll.side_effect = [None, None, 0]
    proc.stdout = StringIO(
        json.dumps({"status": "auto_stopped", "path": "/tmp/a.wav"}) + "\n"
        + json.dumps({"status": "silence_progress", "ms": 100}) + "\n"
        + json.dumps({"status": "ok", "path": "/tmp/b.wav"}) + "\n"
    )
    auto_paths: list[str] = []
    progress: list[int] = []

    def _failing_auto_stop(p: str) -> None:
        auto_paths.append(p)
        raise RuntimeError("callback exploded")

    child = _recording_child(proc)
    child.start_monitor(
        on_auto_stopped=_failing_auto_stop,
        on_silence_progress=progress.append,
    )
    assert child.monitor is not None
    child.monitor.join(timeout=2.0)

    assert auto_paths == ["/tmp/a.wav"]
    assert progress == [100]
    assert child.handoff.snapshot_path() == "/tmp/a.wav"
    assert not child.monitor.is_alive()


def test_spawn_recording_process_uses_managed_text_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.audio.silence_detector import SilenceDetectorConfig
    from plugin.framework.subprocess_env import scrub_subprocess_env
    from plugin.scripting.sandbox import wrap_command_for_sandbox
    from plugin.audio.recorder_service import (
        _RECORD_MAIN,
        spawn_recording_process,
    )
    import plugin.framework.managed_subprocess as ms

    captured_cmds: list[list[str]] = []
    captured_kwargs: list[dict[str, Any]] = []
    mock_proc = MagicMock()
    mock_proc.pid = 4242
    mock_proc.stdin = MagicMock()
    mock_proc.stdout = MagicMock()
    mock_proc.stderr = MagicMock()

    def fake_popen(cmd: list[str], **kwargs: Any) -> MagicMock:
        captured_cmds.append(list(cmd))
        captured_kwargs.append(dict(kwargs))
        return mock_proc

    drain_kwargs_list: list[dict[str, Any]] = []

    def fake_drain(stream: Any, **kwargs: Any) -> MagicMock:
        drain_kwargs_list.append(dict(kwargs))
        return MagicMock()

    monkeypatch.setattr(ms.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ms, "start_stderr_drain", fake_drain)

    exe = "/venv/bin/python"
    out_path = "/tmp/take.wav"
    res = spawn_recording_process(exe, out_path, silence_config=SilenceDetectorConfig(silence_stop_ms=250))

    assert isinstance(res, Recording)
    assert res.managed.popen is mock_proc
    assert res.managed not in ms._instances
    assert res.popen is mock_proc

    kwargs = captured_kwargs[0]
    assert kwargs["stdin"] == subprocess.PIPE
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["text"] is True
    assert kwargs["bufsize"] == 1
    assert kwargs["cwd"] is None
    assert "shell" not in kwargs

    if sys.platform == "win32":
        assert kwargs.get("creationflags") == subprocess.CREATE_NO_WINDOW
        assert "start_new_session" not in kwargs
    else:
        assert kwargs.get("start_new_session") is True
        assert "creationflags" not in kwargs

    assert kwargs["env"] == scrub_subprocess_env(dict(os.environ))
    expected_cmd = wrap_command_for_sandbox(
        [exe, _RECORD_MAIN, "--output", out_path, "--silence-stop-ms=250"],
        env=kwargs["env"],
        cwd=None,
        watch_bus=True,
    )
    assert captured_cmds[0] == expected_cmd
    assert drain_kwargs_list[0]["name"] == "audio-rec-stderr-4242"

    res2 = spawn_recording_process(exe, out_path)
    assert isinstance(res2, Recording)
    assert res2.managed.popen is mock_proc
    assert res2.popen is mock_proc
    assert "--silence-stop-ms=250" not in captured_cmds[1]
    assert captured_kwargs[1]["text"] is True


def test_spawn_recording_process_popen_oserror_is_not_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin.audio.recorder_service import spawn_recording_process
    import plugin.framework.managed_subprocess as ms

    def fake_popen(*a: Any, **kw: Any) -> Any:
        raise FileNotFoundError(2, "No such file", "/missing/python")

    monkeypatch.setattr(ms.subprocess, "Popen", fake_popen)

    before = set(ms._instances)
    with pytest.raises(FileNotFoundError):
        spawn_recording_process("/missing/python", "/tmp/take.wav")

    assert set(ms._instances) == before


def test_spawn_recording_process_flatpak_uses_watch_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.audio.silence_detector import SilenceDetectorConfig
    from plugin.audio.recorder_service import spawn_recording_process
    import plugin.framework.managed_subprocess as ms

    captured_cmds: list[list[str]] = []
    mock_proc = MagicMock()
    mock_proc.pid = 4242
    mock_proc.stdin = MagicMock()
    mock_proc.stdout = MagicMock()
    mock_proc.stderr = MagicMock()

    def fake_popen(cmd: list[str], **kwargs: Any) -> MagicMock:
        captured_cmds.append(list(cmd))
        return mock_proc

    monkeypatch.setattr(ms.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ms, "start_stderr_drain", lambda *a, **kw: MagicMock())

    with patch("plugin.scripting.sandbox.detect_sandbox", return_value="flatpak"):
        spawn_recording_process("/venv/bin/python", "/tmp/take.wav", silence_config=SilenceDetectorConfig(silence_stop_ms=250))

    assert captured_cmds[0][:3] == ["flatpak-spawn", "--host", "--watch-bus"]


@pytest.mark.parametrize(
    "msg",
    [
        "I/O operation on closed file.",
        "JSON line exceeds 16777216 bytes",
        'JSON line truncated at EOF: \'{"status"\'',
    ],
)
def test_monitor_breaks_on_fatal_stdout_value_error(msg: str) -> None:
    call_count = 0

    def fake_read_json_line(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        raise ValueError(msg)

    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdout = MagicMock()
    child = _recording_child(proc)

    with patch("plugin.audio.recorder_service.read_json_line", side_effect=fake_read_json_line):
        child.start_monitor(on_auto_stopped=lambda _p: None)
        assert child.monitor is not None
        child.monitor.join(timeout=1.0)

    assert call_count == 1
    assert child.monitor.is_alive() is False


def test_reap_stops_and_joins_monitor_before_closing_stdout() -> None:
    from plugin.framework.worker_pool import run_in_background

    order: list[str] = []
    proc = MagicMock()
    proc.wait.return_value = 0
    proc.stdout = MagicMock()
    proc.stdout.fileno.return_value = 7
    proc.stdout.close.side_effect = lambda: order.append("close-stdout")
    proc.stdin = None
    proc.stderr = None
    child = _recording_child(proc)

    def _monitor_loop() -> None:
        while not child.handoff.monitor_stop_requested():
            threading.Event().wait(0.01)
        order.append("monitor-exit")

    child.monitor = run_in_background(_monitor_loop, dedicated=True)

    child._reap(0.01)

    assert child.handoff.monitor_stop_requested() is True
    assert order == ["monitor-exit", "close-stdout"]


def test_reap_skips_monitor_join_on_the_monitor_thread() -> None:
    from plugin.framework.worker_pool import run_in_background

    start_event = threading.Event()
    success = False

    proc = MagicMock()
    proc.wait.return_value = 0
    proc.stdout = MagicMock()
    proc.stdout.fileno.return_value = 7
    proc.stdin = None
    proc.stderr = None
    child = _recording_child(proc)

    def _worker() -> None:
        nonlocal success
        start_event.wait()
        child._reap(0.01)
        success = True

    handle = run_in_background(_worker, dedicated=True)
    child.monitor = handle
    start_event.set()
    handle.join(timeout=2.0)

    assert success is True
    assert child.handoff.monitor_stop_requested() is True


def test_finish_recording_stop_child_already_exited_returns_known_path():
    """Child exited before Stop: return the WAV path the monitor already saw, no stop line."""
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdout = StringIO("")
    child = _recording_child(proc)
    child.handoff.note_ok("/tmp/already-done.wav")
    assert child.finish(timeout_sec=0.05) == "/tmp/already-done.wav"
    proc.stdin.write.assert_not_called()


def test_finish_recording_stop_child_already_exited_without_path_raises():
    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdout = StringIO("")
    child = _recording_child(proc)
    with pytest.raises(RuntimeError, match="already exited without a WAV path"):
        child.finish(timeout_sec=0.05)
    proc.stdin.write.assert_not_called()


def test_start_monitor_twice_raises() -> None:
    proc = MagicMock()
    proc.stdout = StringIO("")
    child = _recording_child(proc)
    child.start_monitor(on_auto_stopped=lambda _p: None)
    try:
        with pytest.raises(RuntimeError, match="already started"):
            child.start_monitor(on_auto_stopped=lambda _p: None)
    finally:
        if child.monitor is not None:
            child.monitor.join(timeout=2.0)


def test_terminate_stops_and_joins_a_running_monitor() -> None:
    r, w = os.pipe()
    try:
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdin = _ClosingStringIO()
        proc.stdout = os.fdopen(r, "r")
        proc.wait.return_value = 0
        child = _recording_child(proc)
        child.start_monitor(on_auto_stopped=lambda _p: None)
        child.terminate()
        assert child.handoff.monitor_stop_requested() is True
        assert child.monitor is not None
        assert not child.monitor.is_alive()
        assert json.loads(proc.stdin.getvalue()) == {"command": "stop"}
        assert proc.stdout.closed is True
    finally:
        try:
            os.close(w)
        except OSError:
            pass


def test_monitor_eof_waits_for_exit_and_reports_unexpected_exit() -> None:
    from plugin.audio.recorder_service import _RECORDING_EOF_WAIT_SEC

    proc = MagicMock()
    proc.stdout = StringIO("")
    proc.poll.side_effect = [None, -11]
    proc.wait.return_value = -11
    errors: list[str] = []
    child = _recording_child(proc)

    child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
    assert child.monitor is not None
    child.monitor.join(timeout=2.0)

    proc.wait.assert_called_once_with(timeout=_RECORDING_EOF_WAIT_SEC)
    assert errors == ["Recording subprocess exited unexpectedly."]
    assert child.handoff.snapshot_error() == "Recording subprocess exited unexpectedly."
    assert child.handoff.is_settled() is True


def test_monitor_timeout_after_exit_reads_pending_ok() -> None:
    calls = 0

    def fake_read_json_line(_stream: Any, *, timeout_sec: float | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd="rec", timeout=0.25)
        return {"status": "ok", "path": "/tmp/late.wav"}

    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdout = MagicMock()
    errors: list[str] = []
    child = _recording_child(proc)

    with patch("plugin.audio.recorder_service.read_json_line", side_effect=fake_read_json_line):
        child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
        assert child.monitor is not None
        child.monitor.join(timeout=2.0)

    assert child.handoff.snapshot_path() == "/tmp/late.wav"
    assert errors == []


def test_monitor_timeout_after_exit_drains_multiple_pending_lines_to_ok() -> None:
    calls = 0
    progress: list[int] = []

    def fake_read_json_line(_stream: Any, *, timeout_sec: float | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd="rec", timeout=0.25)
        if calls == 2:
            return {"status": "silence_progress", "ms": 500}
        return {"status": "ok", "path": "/tmp/drained.wav"}

    proc = MagicMock()
    proc.poll.return_value = 0
    proc.stdout = MagicMock()
    errors: list[str] = []
    child = _recording_child(proc)

    with patch("plugin.audio.recorder_service.read_json_line", side_effect=fake_read_json_line):
        child.start_monitor(
            on_auto_stopped=lambda _p: None,
            on_silence_progress=progress.append,
            on_error=errors.append,
        )
        assert child.monitor is not None
        child.monitor.join(timeout=2.0)

    assert progress == [500]
    assert child.handoff.snapshot_path() == "/tmp/drained.wav"
    assert errors == []


def test_monitor_timeout_after_exit_without_line_reports_error_once() -> None:
    calls = 0

    def fake_read_json_line(_stream: Any, *, timeout_sec: float | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd="rec", timeout=0.25)
        return None

    proc = MagicMock()
    proc.poll.return_value = 1
    proc.stdout = MagicMock()
    errors: list[str] = []
    child = _recording_child(proc)

    with patch("plugin.audio.recorder_service.read_json_line", side_effect=fake_read_json_line):
        child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
        assert child.monitor is not None
        child.monitor.join(timeout=2.0)

    assert errors == ["Recording subprocess exited unexpectedly."]
    assert child.handoff.snapshot_error() == "Recording subprocess exited unexpectedly."
    assert child.handoff.is_settled() is True


def test_monitor_timeout_after_exit_reads_ok_queued_in_real_pipe() -> None:
    r, w = os.pipe()
    os.write(w, b'{"status": "ok", "path": "/tmp/queued.wav"}\n')
    os.close(w)

    calls = 0

    def fake_read_json_line(stream: Any, *, timeout_sec: float | None = None) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd="rec", timeout=0.25)
        return real_read_json_line(stream, timeout_sec=timeout_sec)

    proc = MagicMock()
    proc.poll.return_value = 0
    errors: list[str] = []

    with os.fdopen(r, "r") as stdout_pipe:
        proc.stdout = stdout_pipe
        child = _recording_child(proc)
        with patch("plugin.audio.recorder_service.read_json_line", side_effect=fake_read_json_line):
            child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
            assert child.monitor is not None
            child.monitor.join(timeout=2.0)

    assert child.handoff.snapshot_path() == "/tmp/queued.wav"
    assert errors == []


def test_reap_requests_monitor_stop_before_escalating() -> None:
    proc = MagicMock()
    proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="rec", timeout=0.01), 0]
    proc.stdin = proc.stdout = proc.stderr = None
    child = _recording_child(proc)
    seen: list[bool] = []
    proc.terminate.side_effect = lambda: seen.append(child.handoff.monitor_stop_requested())

    child._reap(0.01)

    assert seen == [True]


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("JSON line exceeds 16777216 bytes"),
        ValueError('JSON line truncated at EOF: \'{"status"\''),
        OSError("broken pipe"),
    ],
)
def test_monitor_abnormal_ipc_error_settles_handoff_and_calls_on_error_once(exc: Exception) -> None:
    proc = MagicMock()
    proc.poll.return_value = None
    proc.stdout = MagicMock()
    errors: list[str] = []
    child = _recording_child(proc)

    with patch("plugin.audio.recorder_service.read_json_line", side_effect=exc):
        child.start_monitor(on_auto_stopped=lambda _p: None, on_error=errors.append)
        assert child.monitor is not None
        child.monitor.join(timeout=2.0)

    assert len(errors) == 1
    assert child.handoff.snapshot_error() == errors[0]
    assert child.handoff.is_settled() is True


def test_finish_already_exited_preserves_child_error() -> None:
    proc = MagicMock()
    proc.poll.return_value = 1
    proc.wait.return_value = 1
    proc.stdout = StringIO("")
    child = _recording_child(proc)
    child.handoff.note_error("mic disconnected")

    with pytest.raises(RuntimeError, match="mic disconnected"):
        child.finish(timeout_sec=0.05)


def test_record_main_starts_by_path(tmp_path):
    from plugin.audio import recorder_service

    proc = subprocess.run(
        [sys.executable, "-I", recorder_service._RECORD_MAIN, "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0
    assert "--output" in (proc.stdout + proc.stderr)


def test_record_main_import_does_not_load_uno_bootstrap_or_sandbox():
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import plugin.audio.venv.record_main; "
                "print('plugin.framework.uno_bootstrap' in sys.modules, 'plugin.scripting.sandbox' in sys.modules)"
            ),
        ],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.stdout.strip() == "False False"


def test_make_temp_wav_path_uses_host_shared_dir_in_flatpak(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plugin.audio.model_cache_paths.detect_sandbox", lambda: "flatpak")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    path = make_temp_wav_path()
    try:
        assert Path(path).parent == tmp_path / "writeragent" / "tmp"
        assert Path(path).is_file()
    finally:
        Path(path).unlink(missing_ok=True)
