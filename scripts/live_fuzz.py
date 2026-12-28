#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared isolated-desktop helpers for live LibreOffice fuzzers.

``sidebar_fuzz`` and ``mcp_live_fuzz`` both need a private HOME and LibreOffice
profile, an Xvfb + openbox screen, a check for missing programs, screenshots,
a debug-log slice, and a saved failure artifact. Linux only.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from scripts.lo_kill import kill as kill_pids, office_pids
from scripts.lo_profile import seed_tree

SCREEN_SPEC = "-screen 0 2200x1050x24"
DEBUG_LOG_TAIL_CHARS = 32768

_REQUIRED_TOOLS = ("xvfb-run", "dbus-run-session", "openbox", "xdotool")
_SCREENSHOT_TOOLS = ("import", "scrot")
_PACMAN_PKGS: dict[str, str] = {
    "xvfb-run": "xorg-server-xvfb",
    "dbus-run-session": "dbus",
    "openbox": "openbox",
    "xdotool": "xdotool",
    "import": "imagemagick",
}
_APT_PKGS: dict[str, str] = {
    "xvfb-run": "xvfb",
    "dbus-run-session": "dbus-x11",
    "openbox": "openbox",
    "xdotool": "xdotool",
    "import": "imagemagick",
}


def missing_tools(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """Return required external CLI tools missing from PATH."""
    missing = [tool for tool in _REQUIRED_TOOLS if which(tool) is None]
    if not any(which(tool) is not None for tool in _SCREENSHOT_TOOLS):
        missing.append("import")
    return missing


def format_missing_tools_message(prog: str, missing: Sequence[str]) -> str:
    """One-line install instruction listing the missing tools and packages."""
    names = ", ".join(missing)
    pacman = " ".join(dict.fromkeys(_PACMAN_PKGS.get(t, t) for t in missing))
    apt = " ".join(dict.fromkeys(_APT_PKGS.get(t, t) for t in missing))
    return f"{prog}: missing {names} — install: pacman -S {pacman} (or apt install {apt})"


def isolated_env(home_dir: Path, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build environment variables pointing HOME/XDG at *home_dir* and forcing X11.

    Drops ``WAYLAND_DISPLAY`` and sets ``XDG_SESSION_TYPE=x11`` so Qt/kf6 and
    GTK open windows inside Xvfb rather than on a host Wayland desktop.
    """
    env = dict(os.environ if base_env is None else base_env)
    home = str(home_dir.resolve())
    env["HOME"] = home
    env["XDG_CONFIG_HOME"] = str((home_dir / ".config").resolve())
    env["XDG_DATA_HOME"] = str((home_dir / ".local" / "share").resolve())
    env["XDG_CACHE_HOME"] = str((home_dir / ".cache").resolve())
    env["WRITERAGENT_KEYSTORE"] = "0"
    env.pop("WAYLAND_DISPLAY", None)
    env["XDG_SESSION_TYPE"] = "x11"
    return env


def profile_dir(home_dir: Path) -> Path:
    return home_dir / ".config" / "libreoffice" / "4"


def office_pids_for_home(home_dir: Path) -> list[int]:
    """PIDs of LibreOffice processes running with ``HOME=<home_dir>`` (Linux ``/proc``).

    Matching ``HOME`` in ``/proc/<pid>/environ`` targets only this fuzzer's
    office and never touches the user's LibreOffice. ``testing_runner
    --user-profile`` does not pass ``-env:UserInstallation=``, so HOME is
    the identifier that stays unique.
    """
    wanted = f"HOME={home_dir.resolve()}".encode("utf-8")
    matched: list[int] = []
    for pid in office_pids(None):
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        if wanted in raw.split(b"\0"):
            matched.append(pid)
    return matched


def stop_home_office(home_dir: Path) -> None:
    pids = office_pids_for_home(home_dir)
    if pids:
        kill_pids(pids)


def prepare_isolated_profile(home_dir: Path, repo_root: Path) -> Path:
    """Seed a clean LibreOffice profile under *home_dir* with this checkout's OXT."""
    dest = profile_dir(home_dir)
    stop_home_office(home_dir)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    seed_tree(repo_root, dest)
    return dest


def capture_screenshot(dest: Path) -> str | None:
    """Capture the current X11 root window to *dest*, returning its path or None."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for cmd in (["import", "-window", "root", str(dest)], ["scrot", str(dest)]):
        if shutil.which(cmd[0]) is None:
            continue
        try:
            proc = subprocess.run(cmd, check=False, timeout=15)
        except subprocess.TimeoutExpired:
            continue
        if proc.returncode == 0 and dest.is_file():
            return str(dest)
    return None


def read_debug_log_since(log_path: Path, offset: int) -> str:
    """Read *log_path* starting at byte *offset*, capped to ``DEBUG_LOG_TAIL_CHARS``."""
    try:
        with log_path.open("rb") as handle:
            handle.seek(max(0, offset))
            raw = handle.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    return text[-DEBUG_LOG_TAIL_CHARS:] if len(text) > DEBUG_LOG_TAIL_CHARS else text


def save_failure_artifact(
    out_dir: Path,
    *,
    seed: int,
    actions: list[dict[str, Any]],
    problems: list[str],
    debug_log: str,
    record: dict[str, Any] | None,
    runner_tail: list[str] | None = None,
) -> Path:
    """Save one failing/crashed session JSON plus a root-window screenshot under *out_dir*."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    stem = f"fail-seed-{seed}-{stamp}"
    shot = capture_screenshot(out_dir / f"{stem}.png")
    artifact: dict[str, Any] = {
        "seed": seed,
        "actions": actions,
        "problems": problems,
        "debug_log": debug_log,
        "screenshot": shot,
        "record": record,
    }
    if runner_tail is not None:
        artifact["runner_tail"] = runner_tail
    json_path = out_dir / f"{stem}.json"
    json_path.write_text(json.dumps(artifact, indent=2, ensure_ascii=False), encoding="utf-8")
    return json_path


def start_openbox(env: dict[str, str]) -> subprocess.Popen[bytes]:
    """Start openbox on the current DISPLAY and give it a moment to own the screen."""
    proc = subprocess.Popen(
        ["openbox"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)
    return proc


def stop_process(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def xvfb_reexec_argv(script: Path, extra: Sequence[str]) -> list[str]:
    """Argv that re-runs *script* inside xvfb-run + dbus-run-session."""
    return [
        "xvfb-run",
        "--auto-servernum",
        f"--server-args={SCREEN_SPEC}",
        "dbus-run-session",
        "--",
        sys.executable,
        str(script.resolve()),
        "--in-xvfb",
        *extra,
    ]
