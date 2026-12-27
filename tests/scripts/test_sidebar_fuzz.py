# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/sidebar_fuzz.py."""

from __future__ import annotations

from pathlib import Path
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
    env = sf.isolated_env(home, base_env={"HOME": "/home/real-user", "PATH": "/usr/bin"})
    assert env["HOME"] == str(home.resolve())
    assert env["XDG_CONFIG_HOME"] == str((home / ".config").resolve())
    assert env["WRITERAGENT_KEYSTORE"] == "0"
    assert env["PATH"] == "/usr/bin"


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
