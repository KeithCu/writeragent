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
from collections import deque
import json
import os
from pathlib import Path
import random
import select
import signal
import subprocess
import sys
import time
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.live_fuzz import (  # noqa: E402
    format_missing_tools_message,
    isolated_env,
    missing_tools,
    prepare_isolated_profile,
    profile_dir,
    read_debug_log_since,
    save_failure_artifact,
    start_openbox,
    stop_home_office,
    stop_process,
    xvfb_reexec_argv,
)
from scripts.lo_paths import find_lo_python  # noqa: E402

DEFAULT_OUT_DIR = Path("build/sidebar-fuzz")
DEFAULT_MINUTES = 5.0
DEFAULT_REPLAY_TRIES = 10
# Outer inactivity ceiling covering LibreOffice startup, click phase, and one 150 s rest wait.
SESSION_HANG_TIMEOUT_SEC = 300.0
_RUNNER_TAIL_LINES = 120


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
) -> tuple[int, bool, list[str]]:
    """Run one LibreOffice testing_runner batch until it exits or a session hangs.

    Reads the stdout pipe unbuffered with ``os.read`` after ``select`` so
    multi-line writes (like a ``FAIL`` line followed by ``debug_log:`` lines)
    flush immediately instead of waiting in a Python text buffer.
    """
    run_env = dict(env)
    run_env["WA_SIDEBAR_FUZZ_OUT_DIR"] = str(out_dir.resolve())
    run_env["WA_SIDEBAR_FUZZ_STATE_FILE"] = str(state_file.resolve())
    run_env["WA_SIDEBAR_FUZZ_SEED"] = str(seed)
    run_env["WA_SIDEBAR_FUZZ_DEADLINE"] = str(deadline)
    run_env["WA_SIDEBAR_FUZZ_REPLAY_TRIES"] = str(replay_tries)
    run_env["WA_SIDEBAR_FUZZ_START_TRY"] = str(tries_done)
    remaining = max(360, int(max(0.0, deadline - time.time())) + 300)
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
        start_new_session=True,
    )
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buf = bytearray()
    tail: deque[str] = deque(maxlen=_RUNNER_TAIL_LINES)
    last_activity = time.monotonic()
    timed_out = False

    def _consume_line(raw_line: bytes) -> None:
        nonlocal last_activity
        stripped = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        tail.append(stripped)
        if stripped.startswith(("SIDEBAR_FUZZ ", "  debug_log:")):
            print(stripped, flush=True)
            last_activity = time.monotonic()

    try:
        while True:
            ready, _w, _e = select.select([fd], [], [], 1.0)
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    if buf:
                        _consume_line(bytes(buf))
                        buf.clear()
                    break
                buf.extend(chunk)
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    _consume_line(bytes(buf[:nl]))
                    del buf[: nl + 1]
            elif proc.poll() is not None:
                if buf:
                    _consume_line(bytes(buf))
                    buf.clear()
                break
            if time.monotonic() - last_activity > session_timeout:
                timed_out = True
                # Kill the whole runner process group so lo_paths.py's child
                # testing_runner process does not outlive the wrapper; soffice
                # runs in its own session so the hung window stays up for screenshot.
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=5)
                break
    finally:
        proc.stdout.close()
    # Wait for the exit status rather than polling: EOF on the pipe often
    # arrives before the child is reaped, so poll() can still return None.
    return proc.wait(), timed_out, list(tail)


def _run_in_xvfb(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    home_dir = out_dir / "home"
    debug_log_path = profile_dir(home_dir) / "user" / "config" / "writeragent_debug.log"
    state_file = out_dir / ".state.json"

    env = isolated_env(home_dir)
    wm = start_openbox(env)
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
            exit_code, timed_out, runner_tail = _run_runner_batch(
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
            state = _read_state(state_file)
            # "done_session" means every started session finished; "running" means one was cut short.
            finished = state.get("status") == "done_session"
            batch_run = int(state.get("sessions_run") or 0)
            batch_fail = int(state.get("sessions_failed") or 0)

            if not finished or timed_out or exit_code != 0:
                # Take the screenshot before stopping soffice so a hung window is captured.
                failed_seed = int(state.get("seed") or current_seed)
                debug_offset = int(state.get("debug_log_offset") or 0)
                reason = (
                    f"runner hung for >{SESSION_HANG_TIMEOUT_SEC:.0f}s (LibreOffice restarted)"
                    if timed_out
                    else f"test runner exited unexpectedly (exit={exit_code})"
                )
                fail_path = save_failure_artifact(
                    out_dir,
                    seed=failed_seed,
                    actions=[],
                    problems=[reason],
                    debug_log=read_debug_log_since(debug_log_path, debug_offset),
                    record=None,
                    runner_tail=runner_tail,
                )
                print(f"SIDEBAR_FUZZ seed={failed_seed} CRASH/HANG ({reason}) -> {fail_path}", flush=True)
                if not finished:
                    batch_run += 1
                    batch_fail += 1
                elif not state["last_problems"]:
                    # The last session passed but LibreOffice failed right after it. A last
                    # session that already failed is in sessions_failed.
                    batch_fail += 1
            stop_home_office(home_dir)

            total_run += batch_run
            total_failed += batch_fail
            tries_done += batch_run
            if replay_tries == 0:
                current_seed += batch_run
    finally:
        stop_home_office(home_dir)
        state_file.unlink(missing_ok=True)
        stop_process(wm)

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
        print(format_missing_tools_message("sidebar-fuzz", missing), file=sys.stderr)
        return 1

    lo_python = args.lo_python or str(find_lo_python() or "")
    if not lo_python:
        print("sidebar-fuzz: LibreOffice Python not found (pass --lo-python or install LibreOffice)", file=sys.stderr)
        return 1
    args.lo_python = lo_python

    out_dir = Path(args.out_dir).resolve()
    home_dir = out_dir / "home"
    prepare_isolated_profile(home_dir, REPO_ROOT)

    extra: list[str] = [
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
        extra.extend(["--replay", str(args.replay)])
    elif args.seed is not None:
        extra.extend(["--seed", str(args.seed)])

    proc = subprocess.run(xvfb_reexec_argv(Path(__file__), extra), cwd=str(REPO_ROOT), check=False)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
