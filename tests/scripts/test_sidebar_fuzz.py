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
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any
import pytest

from scripts import sidebar_fuzz as sf


class _FakeWM:
    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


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
                        "sessions_run": 4,
                        "sessions_failed": 2,
                        "debug_log_offset": 0,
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
                    "sessions_run": remaining,
                    "sessions_failed": 0,
                    "last_problems": [],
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


@pytest.mark.parametrize(
    ("exit_code", "timed_out", "last_problems", "sessions_failed", "expected_out", "expected_rc", "expected_artifacts"),
    [
        (0, False, [], 0, "0/2 failed", 0, 0),
        (1, False, [], 0, "1/2 failed", 1, 1),
        (-15, True, [], 0, "1/2 failed", 1, 1),
        (1, False, ["check1(C): hung"], 1, "1/2 failed", 1, 1),
    ],
)
def test_run_in_xvfb_counts_post_session_crash_or_hang(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    timed_out: bool,
    last_problems: list[str],
    sessions_failed: int,
    expected_out: str,
    expected_rc: int,
    expected_artifacts: int,
) -> None:
    monkeypatch.setattr(sf.subprocess, "Popen", lambda *a, **kw: _FakeWM())
    monkeypatch.setattr(sf.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sf, "_stop_home_office", lambda _home: None)
    monkeypatch.setattr(sf, "capture_screenshot", lambda _dest: None)

    def fake_batch(*, state_file: Path, seed: int, **_kw: Any) -> tuple[int, bool, list[str]]:
        state_file.write_text(
            json.dumps(
                {
                    "status": "done_session",
                    "seed": seed,
                    "sessions_run": 2,
                    "sessions_failed": sessions_failed,
                    "last_problems": last_problems,
                }
            ),
            encoding="utf-8",
        )
        return exit_code, timed_out, []

    monkeypatch.setattr(sf, "_run_runner_batch", fake_batch)
    args = argparse.Namespace(
        out_dir=tmp_path,
        replay=7,
        replay_tries=2,
        seed=None,
        minutes=1.0,
        lo_python="x",
    )
    rc = sf._run_in_xvfb(args)
    out = capsys.readouterr().out

    assert rc == expected_rc
    assert expected_out in out
    assert len(list(tmp_path.glob("fail-seed-7-*.json"))) == expected_artifacts


def test_run_runner_batch_waits_for_exit_status_after_eof(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    r_fd, w_fd = os.pipe()
    os.close(w_fd)
    fake_proc = SimpleNamespace(
        pid=999999,
        stdout=os.fdopen(r_fd, "rb"),
        poll=lambda: None,
        wait=lambda timeout=None: 0,
    )
    monkeypatch.setattr(sf.subprocess, "Popen", lambda *a, **kw: fake_proc)
    code, timed_out, _tail = sf._run_runner_batch(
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
    assert code == 0
    assert timed_out is False


def test_run_runner_batch_enforces_inactivity_limit_while_printing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"soffice warning: noisy stderr\n")
    os.close(w_fd)
    fake_proc = SimpleNamespace(
        pid=999999,
        stdout=os.fdopen(r_fd, "rb"),
        poll=lambda: None,
        wait=lambda timeout=None: -15,
    )
    monkeypatch.setattr(sf.subprocess, "Popen", lambda *a, **kw: fake_proc)
    monkeypatch.setattr(sf.select, "select", lambda rlist, _w, _e, _t: (rlist, [], []))
    monkeypatch.setattr(sf.os, "killpg", lambda _pid, _sig: None)
    _code, timed_out, tail = sf._run_runner_batch(
        lo_python="py",
        env={},
        out_dir=tmp_path,
        state_file=tmp_path / "state.json",
        seed=1,
        deadline=sf.time.time() + 60,
        replay_tries=0,
        tries_done=0,
        session_timeout=-1.0,
    )
    assert timed_out is True
    assert "soffice warning: noisy stderr" in tail


def test_save_failure_artifact_writes_json_when_screenshot_times_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sf.shutil, "which", lambda name: f"/usr/bin/{name}")

    def raise_timeout(cmd: list[str], **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 15)

    monkeypatch.setattr(sf.subprocess, "run", raise_timeout)
    json_path = sf.save_failure_artifact(
        tmp_path,
        seed=99,
        actions=[],
        problems=["runner hung"],
        debug_log="",
        record=None,
    )
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["problems"] == ["runner hung"]
    assert data["screenshot"] is None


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


def test_main_reports_missing_lo_python(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sf.sys, "platform", "linux")
    monkeypatch.setattr(sf, "missing_tools", lambda: [])
    monkeypatch.setattr(sf, "find_lo_python", lambda: None)
    rc = sf.main([])
    assert rc == 1
    assert "LibreOffice Python not found" in capsys.readouterr().err


def test_main_rejects_non_linux(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sf.sys, "platform", "darwin")
    rc = sf.main(["--minutes", "1"])
    assert rc == 1
    assert "Linux only" in capsys.readouterr().err
