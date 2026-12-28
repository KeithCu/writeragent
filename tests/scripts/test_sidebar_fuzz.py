# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/sidebar_fuzz.py."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace
from typing import Any
import pytest

from scripts import sidebar_fuzz as sf


def test_missing_tools_and_one_line_install_message() -> None:
    present = {"dbus-run-session", "import"}
    missing = sf.missing_tools(which=lambda name: f"/usr/bin/{name}" if name in present else None)
    assert missing == ["xvfb-run", "openbox", "xdotool"]
    msg = sf.format_missing_tools_message(missing)
    assert "\n" not in msg
    assert "xorg-server-xvfb" in msg
    assert "openbox" in msg
    assert "xdotool" in msg
    assert "apt install" in msg


def test_missing_tools_accepts_scrot_without_import() -> None:
    present = {"xvfb-run", "dbus-run-session", "openbox", "xdotool", "scrot"}
    assert sf.missing_tools(which=lambda name: f"/usr/bin/{name}" if name in present else None) == []


def test_isolated_env_uses_fuzz_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = sf.isolated_env(
        home,
        base_env={
            "HOME": "/home/real-user",
            "PATH": "/usr/bin",
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_SESSION_TYPE": "wayland",
        },
    )
    assert env["HOME"] == str(home.resolve())
    assert env["XDG_CONFIG_HOME"] == str((home / ".config").resolve())
    assert env["WRITERAGENT_KEYSTORE"] == "0"
    assert env["PATH"] == "/usr/bin"
    assert "WAYLAND_DISPLAY" not in env
    assert env["XDG_SESSION_TYPE"] == "x11"


def test_run_in_xvfb_preserves_batch_counts_and_screenshots_before_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events: list[str] = []
    batch_starts: list[int] = []

    class _FakeWM:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def kill(self) -> None:
            pass

    monkeypatch.setattr(sf.subprocess, "Popen", lambda *a, **kw: _FakeWM())
    monkeypatch.setattr(sf.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sf, "_stop_home_office", lambda _home: events.append("stop"))

    def fake_shot(dest: Path) -> str:
        events.append("screenshot")
        dest.write_bytes(b"png")
        return str(dest)

    monkeypatch.setattr(sf, "capture_screenshot", fake_shot)

    def fake_batch(
        *, state_file: Path, seed: int, tries_done: int, replay_tries: int, **_kw: Any
    ) -> tuple[int, bool, list[str]]:
        batch_starts.append(tries_done)
        if len(batch_starts) == 1:
            # Four tries finished (two failed) before the runner exited during the fifth.
            state_file.write_text(
                json.dumps(
                    {
                        "status": "running",
                        "seed": seed,
                        "tries_done": tries_done + 4,
                        "sessions_run": 4,
                        "sessions_failed": 2,
                        "debug_log_offset": 0,
                        "needs_restart": False,
                        "next_seed": seed,
                    }
                ),
                encoding="utf-8",
            )
            return 1, False, ["Traceback (most recent call last):", "RuntimeError: calibration failed"]
        remaining = replay_tries - tries_done
        state_file.write_text(
            json.dumps(
                {
                    "status": "done_session",
                    "seed": seed,
                    "tries_done": replay_tries,
                    "sessions_run": remaining,
                    "sessions_failed": 0,
                    "needs_restart": False,
                    "next_seed": seed,
                }
            ),
            encoding="utf-8",
        )
        return 0, False, []

    monkeypatch.setattr(sf, "_run_runner_batch", fake_batch)
    args = argparse.Namespace(
        out_dir=tmp_path,
        replay=42,
        replay_tries=10,
        seed=None,
        minutes=1.0,
        lo_python="x",
    )
    rc = sf._run_in_xvfb(args)
    out = capsys.readouterr().out

    assert rc == 1
    assert batch_starts == [0, 5]
    assert "replay seed=42: 3/10 failed" in out
    # Crash screenshot must happen before killing soffice.
    assert events[:2] == ["screenshot", "stop"]

    artifacts = list(tmp_path.glob("fail-seed-42-*.json"))
    assert len(artifacts) == 1
    data = json.loads(artifacts[0].read_text(encoding="utf-8"))
    assert "test runner exited unexpectedly (exit=1)" in data["problems"][0]
    assert data["runner_tail"] == ["Traceback (most recent call last):", "RuntimeError: calibration failed"]


def test_run_runner_batch_flushes_multiline_chunk_immediately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the pipe open while asserting so buffered readline loops fail this test."""
    r_fd, w_fd = os.pipe()
    w_closed = False
    os.write(w_fd, b"SIDEBAR_FUZZ seed=1 FAIL\n  debug_log: one\n  debug_log: two\nother line\n")
    select_calls = 0

    def fake_select(rlist: list[Any], _w: list[Any], _e: list[Any], _timeout: float) -> tuple[list[Any], list[Any], list[Any]]:
        nonlocal select_calls, w_closed
        select_calls += 1
        if select_calls == 1:
            return rlist, [], []
        # Before the writer closes, every line from the first pipe read must already be flushed.
        assert capsys.readouterr().out.splitlines() == [
            "SIDEBAR_FUZZ seed=1 FAIL",
            "  debug_log: one",
            "  debug_log: two",
        ]
        if not w_closed:
            os.close(w_fd)
            w_closed = True
        return rlist, [], []

    fake_proc = SimpleNamespace(
        pid=999999,
        stdout=os.fdopen(r_fd, "rb"),
        poll=lambda: 0 if w_closed else None,
        wait=lambda timeout=None: 0,
    )
    monkeypatch.setattr(sf.subprocess, "Popen", lambda *a, **kw: fake_proc)
    monkeypatch.setattr(sf.select, "select", fake_select)
    try:
        code, timed_out, tail = sf._run_runner_batch(
            lo_python="py",
            env={},
            out_dir=tmp_path,
            state_file=tmp_path / "state.json",
            seed=1,
            deadline=sf.time.time() + 60,
            replay_tries=0,
            tries_done=0,
            session_timeout=10.0,
        )
    finally:
        if not w_closed:
            os.close(w_fd)
    assert code == 0 and timed_out is False
    assert select_calls == 2
    assert tail == ["SIDEBAR_FUZZ seed=1 FAIL", "  debug_log: one", "  debug_log: two", "other line"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc and process-group kill")
def test_run_runner_batch_timeout_kills_wrapped_child_process_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Timeout kills the lo_paths.py wrapper AND its wrapped lo-python child process."""
    pid_file = tmp_path / "child.pid"
    stub_lo_python = tmp_path / "stub_lo_python.sh"
    stub_lo_python.write_text(
        f"#!/bin/sh\necho $$ > {str(pid_file)!r}\nexec {sys.executable!r} -c 'import time; time.sleep(30)'\n",
        encoding="utf-8",
    )
    stub_lo_python.chmod(0o755)

    def fake_select(
        _rlist: list[Any], _w: list[Any], _e: list[Any], _timeout: float
    ) -> tuple[list[Any], list[Any], list[Any]]:
        for _idx in range(100):
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip().isdigit():
                break
            time.sleep(0.05)
        return [], [], []

    monkeypatch.setattr(sf.select, "select", fake_select)
    _code, timed_out, _tail = sf._run_runner_batch(
        lo_python=str(stub_lo_python),
        env=dict(os.environ),
        out_dir=tmp_path,
        state_file=tmp_path / "state.json",
        seed=1,
        deadline=time.time() + 60,
        replay_tries=0,
        tries_done=0,
        session_timeout=0.0,
    )
    assert timed_out is True
    raw_pid = pid_file.read_text(encoding="utf-8").strip()
    assert raw_pid.isdigit()
    child_pid = int(raw_pid)
    # Wait briefly for kernel reaping of the signaled child.
    for _idx in range(40):
        if not Path(f"/proc/{child_pid}").exists():
            break
        time.sleep(0.05)
    alive = Path(f"/proc/{child_pid}").exists()
    if alive:
        try:
            os.kill(child_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert not alive, f"wrapped child pid {child_pid} survived timeout group kill"


def test_main_prints_one_line_when_tools_missing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sf.sys, "platform", "linux")
    monkeypatch.setattr(sf, "missing_tools", lambda: ["xvfb-run", "xdotool"])
    rc = sf.main(["--minutes", "1"])
    assert rc == 1
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "xvfb-run" in lines[0] and "xdotool" in lines[0]


def test_main_rejects_non_linux(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sf.sys, "platform", "darwin")
    rc = sf.main(["--minutes", "1"])
    assert rc == 1
    assert "Linux only" in capsys.readouterr().err
