#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run random real-mouse clicks against the live Writer + Calc chat sidebars.

Starts an isolated virtual X11 display (``xvfb-run`` 2200x1050 + ``dbus-run-session``
+ ``openbox``) and an isolated HOME under ``build/sidebar-fuzz/home`` so neither
the user's mouse nor their LibreOffice profile is touched.

Linux only. Not part of ``make test``, PR CI, or the nightly run.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import select
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lo_kill import kill as kill_pids, office_pids  # noqa: E402
from scripts.lo_paths import find as find_lo_bin  # noqa: E402
from scripts.lo_profile import seed_tree  # noqa: E402

DEFAULT_OUT_DIR = Path("build/sidebar-fuzz")
DEFAULT_MINUTES = 5.0
DEFAULT_REPLAY_TRIES = 10
SCREEN_SPEC = "-screen 0 2200x1050x24"
# Kill a wedged soffice if a single session exceeds the 150 s rest check plus slack.
SESSION_HANG_TIMEOUT_SEC = 210.0
_DEBUG_LOG_TAIL_CHARS = 32768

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


def format_missing_tools_message(missing: Sequence[str]) -> str:
    """One-line install instruction listing the missing tools and packages."""
    names = ", ".join(missing)
    pacman = " ".join(dict.fromkeys(_PACMAN_PKGS.get(t, t) for t in missing))
    apt = " ".join(dict.fromkeys(_APT_PKGS.get(t, t) for t in missing))
    return f"sidebar-fuzz: missing {names} — install: pacman -S {pacman} (or apt install {apt})"


def isolated_env(home_dir: Path, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build environment variables pointing HOME/XDG at *home_dir*."""
    env = dict(os.environ if base_env is None else base_env)
    home = str(home_dir.resolve())
    env["HOME"] = home
    env["XDG_CONFIG_HOME"] = str((home_dir / ".config").resolve())
    env["XDG_DATA_HOME"] = str((home_dir / ".local" / "share").resolve())
    env["XDG_CACHE_HOME"] = str((home_dir / ".cache").resolve())
    env["WRITERAGENT_KEYSTORE"] = "0"
    return env


def _profile_dir(home_dir: Path) -> Path:
    return home_dir / ".config" / "libreoffice" / "4"


def _office_pids_for_home(home_dir: Path) -> list[int]:
    """PIDs of LibreOffice processes running with ``HOME=<home_dir>`` (Linux ``/proc``).

    ``testing_runner --user-profile`` does not pass ``-env:UserInstallation=``, so
    matching ``HOME`` in ``/proc/<pid>/environ`` targets only this fuzzer's office
    and never touches the user's LibreOffice.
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


def _stop_home_office(home_dir: Path) -> None:
    pids = _office_pids_for_home(home_dir)
    if pids:
        kill_pids(pids)


def _prepare_isolated_profile(home_dir: Path, repo_root: Path) -> Path:
    """Seed a clean LibreOffice profile under *home_dir* with this checkout's OXT."""
    profile_dir = _profile_dir(home_dir)
    _stop_home_office(home_dir)
    if profile_dir.exists():
        shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.parent.mkdir(parents=True, exist_ok=True)
    seed_tree(repo_root, profile_dir)
    return profile_dir


def _capture_screenshot(dest: Path) -> str | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("import") is not None:
        proc = subprocess.run(["import", "-window", "root", str(dest)], check=False, timeout=15)
        if proc.returncode == 0 and dest.is_file():
            return str(dest)
    if shutil.which("scrot") is not None:
        proc = subprocess.run(["scrot", str(dest)], check=False, timeout=15)
        if proc.returncode == 0 and dest.is_file():
            return str(dest)
    return None


def _read_debug_log_since(profile_dir: Path, offset: int) -> str:
    path = profile_dir / "user" / "config" / "writeragent_debug.log"
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, offset))
            raw = handle.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    return text[-_DEBUG_LOG_TAIL_CHARS:] if len(text) > _DEBUG_LOG_TAIL_CHARS else text


def _save_crash_artifact(
    out_dir: Path,
    profile_dir: Path,
    seed: int,
    reason: str,
    debug_offset: int,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    stem = f"fail-seed-{seed}-{stamp}"
    shot = _capture_screenshot(out_dir / f"{stem}.png")
    artifact = {
        "seed": seed,
        "actions": [],
        "problems": [reason],
        "debug_log": _read_debug_log_since(profile_dir, debug_offset),
        "screenshot": shot,
        "record": None,
    }
    json_path = out_dir / f"{stem}.json"
    json_path.write_text(json.dumps(artifact, indent=2, ensure_ascii=False), encoding="utf-8")
    return json_path


def _read_state(state_file: Path) -> dict[str, Any]:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_runner_batch(
    *,
    lo_python: str,
    env: dict[str, str],
    out_dir: Path,
    state_file: Path,
    seed: int,
    deadline: float,
    replay_tries: int,
    tries_done: int,
    session_timeout: float,
) -> tuple[int | None, bool]:
    """Run one LibreOffice testing_runner batch until it exits or a session hangs."""
    run_env = dict(env)
    run_env["WA_SIDEBAR_FUZZ_OUT_DIR"] = str(out_dir.resolve())
    run_env["WA_SIDEBAR_FUZZ_STATE_FILE"] = str(state_file.resolve())
    run_env["WA_SIDEBAR_FUZZ_SEED"] = str(seed)
    run_env["WA_SIDEBAR_FUZZ_DEADLINE"] = str(deadline)
    run_env["WA_SIDEBAR_FUZZ_REPLAY_TRIES"] = str(replay_tries)
    run_env["WA_SIDEBAR_FUZZ_START_TRY"] = str(tries_done)
    remaining = max(300, int(max(0.0, deadline - time.time())) + 240)
    if replay_tries > 0:
        remaining = max(remaining, replay_tries * 200)
    run_env["WRITERAGENT_UNO_TEST_TIMEOUT"] = str(remaining)

    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "lo_paths.py"),
        "run-lo-python",
        "--python",
        lo_python,
        "--",
        "-u",
        "-m",
        "plugin.testing_runner",
        "--user-profile",
        "tests/chatbot/test_sidebar_clicks_uno.py",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    last_activity = time.monotonic()
    timed_out = False
    try:
        while True:
            ready, _w, _e = select.select([proc.stdout], [], [], 1.0)
            if ready:
                line = proc.stdout.readline()
                if line == "":
                    if proc.poll() is not None:
                        break
                else:
                    stripped = line.rstrip("\r\n")
                    if stripped.startswith(("SIDEBAR_FUZZ ", "  debug_log:")):
                        print(stripped, flush=True)
                        last_activity = time.monotonic()
            else:
                if proc.poll() is not None:
                    break
                if time.monotonic() - last_activity > session_timeout:
                    timed_out = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                    break
    finally:
        proc.stdout.close()
    return proc.poll(), timed_out


def _run_in_xvfb(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = out_dir / "home"
    profile_dir = _profile_dir(home_dir)
    state_file = out_dir / ".state.json"

    env = isolated_env(home_dir)
    wm = subprocess.Popen(
        ["openbox"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)

    replay_seed: int | None = args.replay
    replay_tries = int(args.replay_tries) if replay_seed is not None else 0
    start_seed = replay_seed if replay_seed is not None else (
        int(args.seed) if args.seed is not None else random.SystemRandom().randrange(1, 2**31)
    )
    t_start = time.time()
    deadline = t_start + max(0.1, float(args.minutes)) * 60.0

    current_seed = start_seed
    total_run = 0
    total_failed = 0
    tries_done = 0

    try:
        while True:
            if replay_tries > 0:
                if tries_done >= replay_tries:
                    break
            elif total_run > 0 and time.time() >= deadline:
                break

            state_file.unlink(missing_ok=True)
            exit_code, timed_out = _run_runner_batch(
                lo_python=args.lo_python,
                env=env,
                out_dir=out_dir,
                state_file=state_file,
                seed=current_seed,
                deadline=deadline,
                replay_tries=replay_tries,
                tries_done=tries_done,
                session_timeout=SESSION_HANG_TIMEOUT_SEC,
            )
            _stop_home_office(home_dir)
            state = _read_state(state_file)
            status = state.get("status")

            if status == "done_session":
                batch_run = int(state.get("sessions_run") or 0)
                batch_fail = int(state.get("sessions_failed") or 0)
                total_run += batch_run
                total_failed += batch_fail
                tries_done = int(state.get("tries_done") or (tries_done + batch_run))
                current_seed = int(state.get("next_seed") or (current_seed if replay_tries > 0 else current_seed + 1))
                if not state.get("needs_restart") and (replay_tries > 0 and tries_done >= replay_tries):
                    break
                if not state.get("needs_restart") and replay_tries == 0 and time.time() >= deadline:
                    break
            else:
                # LibreOffice crashed, hung past the outer timeout, or failed during bootstrap.
                failed_seed = int(state.get("seed") or current_seed)
                debug_offset = int(state.get("debug_log_offset") or 0)
                reason = (
                    f"session hung for >{SESSION_HANG_TIMEOUT_SEC:.0f}s (LibreOffice restarted)"
                    if timed_out
                    else f"LibreOffice exited unexpectedly (exit={exit_code})"
                )
                fail_path = _save_crash_artifact(out_dir, profile_dir, failed_seed, reason, debug_offset)
                print(f"SIDEBAR_FUZZ seed={failed_seed} CRASH/HANG ({reason}) -> {fail_path}", flush=True)
                total_run += 1
                total_failed += 1
                tries_done += 1
                if replay_tries == 0:
                    current_seed = failed_seed + 1
    finally:
        _stop_home_office(home_dir)
        state_file.unlink(missing_ok=True)
        wm.terminate()
        try:
            wm.wait(timeout=5)
        except subprocess.TimeoutExpired:
            wm.kill()

    elapsed = round(time.time() - t_start, 1)
    if replay_tries > 0:
        print(f"replay seed={start_seed}: {total_failed}/{tries_done} failed ({elapsed}s)", flush=True)
    else:
        print(
            f"sidebar-fuzz: {total_run} sessions, {total_failed} failed ({elapsed}s, start seed={start_seed})",
            flush=True,
        )
    return 0 if total_failed == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Random real-mouse click fuzzer for the WriterAgent chat sidebar.")
    parser.add_argument("--minutes", type=float, default=DEFAULT_MINUTES, help="Run duration in minutes (default 5)")
    parser.add_argument("--seed", type=int, default=None, help="Starting RNG seed (default: random)")
    parser.add_argument("--replay", type=int, default=None, help="Replay one seed 10 times and report failure count")
    parser.add_argument("--replay-tries", type=int, default=DEFAULT_REPLAY_TRIES, help="Number of replay tries (default 10)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output/profile directory (default build/sidebar-fuzz)")
    parser.add_argument("--lo-python", default="", help="LibreOffice Python interpreter path")
    parser.add_argument("--in-xvfb", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if sys.platform != "linux":
        print("sidebar-fuzz: Linux only (needs xvfb-run, dbus-run-session, openbox, and xdotool)", file=sys.stderr)
        return 1

    if args.in_xvfb:
        return _run_in_xvfb(args)

    missing = missing_tools()
    if missing:
        print(format_missing_tools_message(missing), file=sys.stderr)
        return 1

    lo_python = args.lo_python or str(find_lo_bin("lo-python") or "")
    if not lo_python:
        print("sidebar-fuzz: LibreOffice Python not found (pass --lo-python or install LibreOffice)", file=sys.stderr)
        return 1
    args.lo_python = lo_python

    out_dir = Path(args.out_dir).resolve()
    home_dir = out_dir / "home"
    _prepare_isolated_profile(home_dir, REPO_ROOT)

    reexec: list[str] = [
        "xvfb-run",
        "--auto-servernum",
        f"--server-args={SCREEN_SPEC}",
        "dbus-run-session",
        "--",
        sys.executable,
        str(Path(__file__).resolve()),
        "--in-xvfb",
        "--minutes",
        str(args.minutes),
        "--out-dir",
        str(out_dir),
        "--lo-python",
        lo_python,
        "--replay-tries",
        str(args.replay_tries),
    ]
    if args.replay is not None:
        reexec.extend(["--replay", str(args.replay)])
    elif args.seed is not None:
        reexec.extend(["--seed", str(args.seed)])

    proc = subprocess.run(reexec, cwd=str(REPO_ROOT), check=False)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
