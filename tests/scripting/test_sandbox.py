# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.scripting.sandbox (Flatpak wrapping and interpreter resolution)."""

from __future__ import annotations

import stat
import sys
from unittest.mock import patch
import pytest

from plugin.scripting.sandbox import (
    configured_venv_python,
    detect_sandbox,
    resolve_libreoffice_python,
    resolve_venv_python,
    wrap_command_for_sandbox,
)
import plugin.scripting.sandbox as sandbox

def test_resolve_venv_python_finds_posix_python(tmp_path):
    venv = tmp_path / "venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    py.write_text("#!/bin/sh\necho ok\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    got = resolve_venv_python(str(venv))
    assert got == str(py)


def test_resolve_venv_python_finds_python3_only(tmp_path):
    venv = tmp_path / "venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    py3 = bindir / "python3"
    py3.write_text("#!/bin/sh\necho ok\n")
    py3.chmod(py3.stat().st_mode | stat.S_IEXEC)
    got = resolve_venv_python(str(venv))
    assert got == str(py3)


def test_resolve_venv_python_none_when_missing(tmp_path):
    assert resolve_venv_python(str(tmp_path / "nope")) is None


def test_configured_venv_python_resolves_the_settings_path(tmp_path):
    venv = tmp_path / "venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    py.write_text("#!/bin/sh\necho ok\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    with patch("plugin.framework.config.get_config", return_value=f"  {venv}  "):
        assert configured_venv_python() == str(py)
    with patch("plugin.framework.config.get_config", return_value=None):
        assert configured_venv_python() is None


def test_resolve_venv_python_accepts_bin_python_path(tmp_path):
    venv = tmp_path / "venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python3.12"
    py.write_text("#!/bin/sh\necho ok\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    assert resolve_venv_python(str(py)) == str(py)


def test_resolve_venv_python_accepts_bin_directory(tmp_path):
    venv = tmp_path / "venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    py.write_text("#!/bin/sh\necho ok\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    assert resolve_venv_python(str(bindir)) == str(py)


def _make_posix_venv(root):
    bindir = root / "bin"
    bindir.mkdir(parents=True)
    py = bindir / "python"
    py.write_text("#!/bin/sh\necho ok\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    return py


def test_resolve_venv_python_spaces_parens_non_ascii(tmp_path):
    venv = tmp_path / "José Doe (work)" / ".venv"
    py = _make_posix_venv(venv)
    assert resolve_venv_python(str(venv)) == str(py)


def test_resolve_venv_python_strips_surrounding_quotes(tmp_path):
    venv = tmp_path / "José Doe (work)" / ".venv"
    py = _make_posix_venv(venv)
    assert resolve_venv_python(f'"{venv}"') == str(py)
    assert resolve_venv_python(f"'{venv}'") == str(py)


def test_resolve_venv_python_accepts_file_url(tmp_path):
    venv = tmp_path / "José Doe (work)" / ".venv"
    py = _make_posix_venv(venv)
    assert resolve_venv_python(venv.as_uri()) == str(py)


def test_resolve_venv_python_accepts_uppercase_file_url(tmp_path):
    venv = tmp_path / "José Doe (work)" / ".venv"
    py = _make_posix_venv(venv)
    uri = venv.as_uri()
    assert resolve_venv_python("FILE:" + uri[len("file:"):]) == str(py)


def test_normalize_venv_path_input_uppercase_file_scheme():
    from plugin.scripting.sandbox import _normalize_venv_path_input

    assert _normalize_venv_path_input("FILE:///tmp/x") == "/tmp/x"
    assert _normalize_venv_path_input('"FILE:///tmp/x"') == "/tmp/x"


def test_resolve_venv_python_windows_scripts_layout(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.scripting.sandbox.os.name", "nt")
    venv = tmp_path / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    py = scripts / "python.exe"
    py.write_text("")
    assert resolve_venv_python(str(venv)) == str(py)


def test_resolve_venv_python_env_root_python_exe(tmp_path, monkeypatch):
    """conda / pyenv-win: python.exe at env root; Scripts/ may exist without python.exe."""
    monkeypatch.setattr("plugin.scripting.sandbox.os.name", "nt")
    venv = tmp_path / "conda-env"
    (venv / "Scripts").mkdir(parents=True)
    py = venv / "python.exe"
    py.write_text("")
    assert resolve_venv_python(str(venv)) == str(py)


def test_resolve_venv_python_direct_python_exe(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.scripting.sandbox.os.name", "nt")
    py = tmp_path / "python.exe"
    py.write_text("")
    assert resolve_venv_python(str(py)) == str(py)


def test_resolve_venv_python_rejects_pythonw_exe(tmp_path, monkeypatch):
    monkeypatch.setattr("plugin.scripting.sandbox.os.name", "nt")
    venv = tmp_path / "venv"
    venv.mkdir()
    (venv / "pythonw.exe").write_text("")
    assert resolve_venv_python(str(venv)) is None
    assert resolve_venv_python(str(venv / "pythonw.exe")) is None


def test_resolve_venv_python_rejects_python_prefix_files(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    fake = bindir / "pythonista"
    fake.write_text("#!/bin/sh\necho fake\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    assert resolve_venv_python(str(fake)) is None

    pybin = bindir / "python.bin"
    pybin.write_text("#!/bin/sh\necho real\n")
    pybin.chmod(pybin.stat().st_mode | stat.S_IEXEC)
    assert resolve_venv_python(str(pybin)) == str(pybin)


def test_resolve_venv_python_none_for_empty_dir(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert resolve_venv_python(str(empty)) is None


def test_resolve_libreoffice_python_returns_executable(tmp_path, monkeypatch):
    p = tmp_path / "python"
    p.write_text("#!/bin/sh\necho\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(p))
    assert resolve_libreoffice_python() == str(p)


def test_resolve_libreoffice_python_none_when_missing_executable(tmp_path, monkeypatch):
    p = tmp_path / "python"
    p.write_text("not executable")
    p.chmod(0o644)
    monkeypatch.setattr(sys, "executable", str(p))
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    if sys.platform == "win32":
        assert resolve_libreoffice_python() == str(p)
    else:
        assert resolve_libreoffice_python() is None


def test_resolve_libreoffice_python_empty_string(monkeypatch):
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    assert resolve_libreoffice_python() is None


def test_resolve_libreoffice_python_nonexistent_path(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "does_not_exist"))
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    assert resolve_libreoffice_python() is None


def test_resolve_libreoffice_python_neighbor_of_soffice(tmp_path, monkeypatch):
    """Windows GHA 33752806292: sys.executable is soffice.exe; use sibling python.exe."""
    soffice = tmp_path / "soffice.exe"
    py = tmp_path / "python.exe"
    soffice.write_text("", encoding="utf-8")
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(soffice))
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    assert resolve_libreoffice_python() == str(py)


def test_resolve_libreoffice_python_macos_resources(tmp_path, monkeypatch):
    """Darwin: Contents/MacOS/soffice → Contents/Resources/python (PR #561)."""
    macos = tmp_path / "Contents" / "MacOS"
    resources = tmp_path / "Contents" / "Resources"
    macos.mkdir(parents=True)
    resources.mkdir()
    soffice = macos / "soffice"
    py = resources / "python"
    soffice.write_text("", encoding="utf-8")
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(soffice))
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    assert resolve_libreoffice_python() == str(py)


def test_resolve_libreoffice_python_empty_uses_bundled(tmp_path, monkeypatch):
    """Darwin soffice sys.executable is often empty (GHA 33749078050)."""
    py = tmp_path / "python"
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [str(py)])
    assert resolve_libreoffice_python() == str(py)


def test_resolve_libreoffice_python_prefers_wrapper_over_python_bin(tmp_path, monkeypatch):
    """TDF Linux: sys.executable is program/python.bin; prefer sibling program/python wrapper."""
    program = tmp_path / "program"
    program.mkdir()
    pybin = program / "python.bin"
    wrapper = program / "python"
    for p in (pybin, wrapper):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(pybin))
    assert resolve_libreoffice_python() == str(wrapper)


def test_resolve_libreoffice_python_keeps_python_bin_without_wrapper(tmp_path, monkeypatch):
    """Keep python.bin when no sibling program/python exists."""
    program = tmp_path / "program"
    program.mkdir()
    pybin = program / "python.bin"
    pybin.write_text("#!/bin/sh\n", encoding="utf-8")
    pybin.chmod(pybin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(pybin))
    assert resolve_libreoffice_python() == str(pybin)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX execute bit check")
def test_resolve_libreoffice_python_keeps_python_bin_when_wrapper_not_executable(tmp_path, monkeypatch):
    """Keep python.bin when sibling program/python is not executable."""
    program = tmp_path / "program"
    program.mkdir()
    pybin = program / "python.bin"
    pybin.write_text("#!/bin/sh\n", encoding="utf-8")
    pybin.chmod(pybin.stat().st_mode | stat.S_IXUSR)
    wrapper = program / "python"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o644)
    monkeypatch.setattr(sys, "executable", str(pybin))
    assert resolve_libreoffice_python() == str(pybin)


def test_resolve_libreoffice_python_soffice_neighbor_prefers_wrapper(tmp_path, monkeypatch):
    """Next to soffice.bin, resolve_libreoffice_python prefers sibling program/python over python.bin."""
    program = tmp_path / "program"
    program.mkdir()
    soffice = program / "soffice.bin"
    soffice.write_text("", encoding="utf-8")
    pybin = program / "python.bin"
    wrapper = program / "python"
    for p in (pybin, wrapper):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(soffice))
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [])
    assert resolve_libreoffice_python() == str(wrapper)


def test_resolve_libreoffice_python_bundled_candidate_prefers_wrapper(tmp_path, monkeypatch):
    """When bundled candidates match python.bin first, resolve_libreoffice_python returns sibling wrapper."""
    program = tmp_path / "program"
    program.mkdir()
    pybin = program / "python.bin"
    wrapper = program / "python"
    for p in (pybin, wrapper):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", "")
    monkeypatch.setattr(sandbox, "_bundled_lo_python_candidates", lambda: [str(pybin), str(wrapper)])
    assert resolve_libreoffice_python() == str(wrapper)


def test_resolve_libreoffice_python_preserves_system_python3(tmp_path, monkeypatch):
    """Distro system /usr/bin/python3 stays python3 even when sibling python exists."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    py3 = bindir / "python3"
    py = bindir / "python"
    for p in (py3, py):
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(py3))
    assert resolve_libreoffice_python() == str(py3)


# --- Subprocess spawn helper tests (relocated from test_subprocess_helpers.py) ---

def test_detect_flatpak_via_file():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True) as mock_exists:
            with patch.dict("os.environ", {}, clear=True):
                assert detect_sandbox() == "flatpak"
                mock_exists.assert_called_with("/.flatpak-info")
    finally:
        detect_sandbox.cache_clear()


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        pytest.param("FLATPAK_ID", "org.libreoffice.LibreOffice", "flatpak", id="test_detect_flatpak_via_env"),
        pytest.param("SNAP_NAME", "libreoffice", "snap", id="test_detect_snap"),
    ],
)
def test_detect_flatpak_via_env(value, value_2, expected):
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {value: value_2}, clear=True):
                assert detect_sandbox() == expected
    finally:
        detect_sandbox.cache_clear()

def test_detect_none():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {}, clear=True):
                assert detect_sandbox() is None
    finally:
        detect_sandbox.cache_clear()


def test_result_is_cached():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True) as mock_exists:
            with patch.dict("os.environ", {}, clear=True):
                assert detect_sandbox() == "flatpak"
                assert detect_sandbox() == "flatpak"
                mock_exists.assert_called_once()
    finally:
        detect_sandbox.cache_clear()


def test_wrap_flatpak():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True):
            with patch.dict("os.environ", {}, clear=True):
                cmd = ["/home/user/.venv/bin/python", "script.py"]
                result = wrap_command_for_sandbox(cmd)
                assert result == ["flatpak-spawn", "--host", "/home/user/.venv/bin/python", "script.py"]
    finally:
        detect_sandbox.cache_clear()


def test_wrap_snap_unchanged():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {"SNAP_NAME": "libreoffice"}, clear=True):
                cmd = ["/home/user/.venv/bin/python", "script.py"]
                result = wrap_command_for_sandbox(cmd)
                assert result == cmd
    finally:
        detect_sandbox.cache_clear()


def test_wrap_no_sandbox():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {}, clear=True):
                cmd = ["/usr/bin/python3", "-c", "print('hello')"]
                result = wrap_command_for_sandbox(cmd)
                assert result == cmd
    finally:
        detect_sandbox.cache_clear()


def test_wrap_flatpak_forwards_env_and_cwd():
    cmd = ["/py", "a"]
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True):
            with patch.dict("os.environ", {}, clear=True):
                res = wrap_command_for_sandbox(cmd, env={"PATH": "/usr/bin", "A": "b=c"}, cwd="/work")
                assert res == [
                    "flatpak-spawn",
                    "--host",
                    "--clear-env",
                    "--directory=/work",
                    "--env=PATH=/usr/bin",
                    "--env=A=b=c",
                    "/py",
                    "a",
                ]

                res_empty_env = wrap_command_for_sandbox(cmd, env={})
                assert res_empty_env == [
                    "flatpak-spawn",
                    "--host",
                    "--clear-env",
                    "/py",
                    "a",
                ]

        # Outside Flatpak
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {}, clear=True):
                detect_sandbox.cache_clear()
                res_outside = wrap_command_for_sandbox(cmd, env={"PATH": "/usr/bin", "A": "b=c"}, cwd="/work")
                assert res_outside == ["/py", "a"]

        # Snap with env=
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {"SNAP_NAME": "libreoffice"}, clear=True):
                detect_sandbox.cache_clear()
                res_snap = wrap_command_for_sandbox(cmd, env={"PATH": "/usr/bin", "A": "b=c"}, cwd="/work")
                assert res_snap == ["/py", "a"]
    finally:
        detect_sandbox.cache_clear()


def test_wrap_flatpak_watch_bus():
    cmd = ["/py", "a"]
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True):
            with patch.dict("os.environ", {}, clear=True):
                res_bus = wrap_command_for_sandbox(cmd, env={"A": "b"}, cwd="/work", watch_bus=True)
                assert res_bus == [
                    "flatpak-spawn",
                    "--host",
                    "--watch-bus",
                    "--clear-env",
                    "--directory=/work",
                    "--env=A=b",
                    "/py",
                    "a",
                ]
                res_no_bus = wrap_command_for_sandbox(cmd, env={"A": "b"}, cwd="/work", watch_bus=False)
                assert "--watch-bus" not in res_no_bus
                assert res_no_bus == [
                    "flatpak-spawn",
                    "--host",
                    "--clear-env",
                    "--directory=/work",
                    "--env=A=b",
                    "/py",
                    "a",
                ]

        with patch("plugin.scripting.sandbox.os.path.exists", return_value=False):
            with patch.dict("os.environ", {}, clear=True):
                detect_sandbox.cache_clear()
                res_outside = wrap_command_for_sandbox(cmd, env={"A": "b"}, cwd="/work", watch_bus=True)
                assert res_outside == ["/py", "a"]
    finally:
        detect_sandbox.cache_clear()


def test_wrap_does_not_mutate_original():
    detect_sandbox.cache_clear()
    try:
        with patch("plugin.scripting.sandbox.os.path.exists", return_value=True):
            with patch.dict("os.environ", {}, clear=True):
                cmd = ["/usr/bin/python3", "script.py"]
                original = cmd.copy()
                wrap_command_for_sandbox(cmd)
                assert cmd == original
    finally:
        detect_sandbox.cache_clear()


def test_is_acceptable_python_basename_rejects_config() -> None:
    """python3.X-config scripts and pythonw must be rejected."""
    from plugin.scripting.sandbox import _is_acceptable_python_basename

    assert _is_acceptable_python_basename("python3.13-config") is False
    assert _is_acceptable_python_basename("python3-config") is False
    assert _is_acceptable_python_basename("python-config.exe") is False
    assert _is_acceptable_python_basename("pythonw") is False
    assert _is_acceptable_python_basename("pythonw.exe") is False
    assert _is_acceptable_python_basename("python") is True
    assert _is_acceptable_python_basename("python3") is True
    assert _is_acceptable_python_basename("python3.13") is True
    assert _is_acceptable_python_basename("python.exe") is True
    assert _is_acceptable_python_basename("python.bin") is True
    assert _is_acceptable_python_basename("Python.BIN") is True
    assert _is_acceptable_python_basename("python3.exe") is True
    assert _is_acceptable_python_basename("python3.13.exe") is True
    assert _is_acceptable_python_basename("python3.12m") is True
    assert _is_acceptable_python_basename("python3.13t.exe") is True
    assert _is_acceptable_python_basename("python3.13d") is True

    assert _is_acceptable_python_basename("pythonista") is False
    assert _is_acceptable_python_basename("python-magic") is False
    assert _is_acceptable_python_basename("python_settings") is False
    assert _is_acceptable_python_basename("python39") is False
    assert _is_acceptable_python_basename("python3.12.1") is False
    assert _is_acceptable_python_basename("python.bin.exe") is False


def test_python_candidates_in_bin_dir_handles_oserror(tmp_path, monkeypatch) -> None:
    """OSError during os.listdir in bin dir must be swallowed."""
    from plugin.scripting.sandbox import _python_candidates_in_bin_dir

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def mock_listdir(_path):
        raise OSError("Permission denied")

    monkeypatch.setattr("os.listdir", mock_listdir)
    candidates = _python_candidates_in_bin_dir(str(bin_dir))
    assert any("python" in c for c in candidates)
