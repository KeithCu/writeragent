# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/live_fuzz.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from scripts import live_fuzz as lf


def test_missing_tools_and_one_line_install_message() -> None:
    present = {"dbus-run-session", "import"}
    missing = lf.missing_tools(which=lambda name: f"/usr/bin/{name}" if name in present else None)
    assert missing == ["xvfb-run", "openbox", "xdotool"]
    msg = lf.format_missing_tools_message("sidebar-fuzz", missing)
    assert "\n" not in msg
    assert "xorg-server-xvfb" in msg
    assert "openbox" in msg
    assert "xdotool" in msg
    assert "apt install" in msg


def test_missing_tools_accepts_scrot_without_import() -> None:
    present = {"xvfb-run", "dbus-run-session", "openbox", "xdotool", "scrot"}
    assert lf.missing_tools(which=lambda name: f"/usr/bin/{name}" if name in present else None) == []


def test_isolated_env_uses_fuzz_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = lf.isolated_env(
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


def test_save_failure_artifact_writes_json_when_screenshot_times_out(
    monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setattr(lf.shutil, "which", lambda name: f"/usr/bin/{name}")

    def raise_timeout(cmd: list[str], **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 15)

    monkeypatch.setattr(lf.subprocess, "run", raise_timeout)
    json_path = lf.save_failure_artifact(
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
