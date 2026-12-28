# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared process runner and setup for the speech-engine order tests."""

from __future__ import annotations

from collections.abc import Sequence
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from plugin.framework import config as config_mod
from plugin.framework import config_schema
from scripts.generate_manifest import load_sorted_modules
from tests.testing_utils import pid_is_alive

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_WORKERS = 4
_CHILD_TIMEOUT_SEC = 25.0
# Distinct from a normal assertion failure so the parent can retry a load-only miss.
HELD_EXIT = 75


class CallerHeldTooLong(AssertionError):
    """``speak_text_async`` or ``stop_speech`` held the caller for 0.15 s or more."""


def isolate_config(run: str) -> None:
    # Subprocess orders skip pytest's session fixture that fills MODULES when
    # plugin/_manifest.py has not been generated.
    if not config_schema.MODULES:
        config_schema.set_manifest_modules(load_sorted_modules())
    os.environ["WRITERAGENT_KEYSTORE"] = "0"
    config_mod.reset_config_for_tests()
    config_mod._resolved_config_path = os.path.join(run, "writeragent.json")


def finish_run(run: str, error: BaseException | None) -> None:
    """Delete *run* after a pass. Keep it on failure and name the path."""
    if error is None:
        shutil.rmtree(run, ignore_errors=True)
        return
    if isinstance(error, CallerHeldTooLong) or not isinstance(error, Exception):
        raise error
    raise AssertionError(f"{error} (run folder {run})") from error


def invoke(module: str, func: str, *args: Any) -> None:
    """Child entry: run *func* and exit 75 when only the 0.15 s caller limit failed."""
    try:
        getattr(importlib.import_module(module), func)(*args)
    except CallerHeldTooLong as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(HELD_EXIT) from exc


def run_jobs(jobs: Sequence[tuple[str, str]], *, timeout: float = _CHILD_TIMEOUT_SEC) -> None:
    """Run each ``(label, -c snippet)`` in its own process, four at a time.

    A child that exits ``HELD_EXIT`` is run once more by itself after the others
    finish. A second hold fails the test. Each child has *timeout* seconds.
    """
    pending = list(jobs)
    retry: list[tuple[str, str]] = []
    failures: list[str] = []

    def _spawn(snippet: str) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.Popen(
            [sys.executable, "-c", snippet],
            cwd=_REPO,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    jobs_by_label = {label: snippet for label, snippet in jobs}

    def _drain(queue: list[tuple[str, str]], *, allow_retry: bool, workers: int) -> None:
        waiting = list(queue)
        running: list[tuple[str, subprocess.Popen[str], float]] = []
        while waiting or running:
            while waiting and len(running) < workers:
                label, snippet = waiting.pop(0)
                running.append((label, _spawn(snippet), time.monotonic() + timeout))
            still: list[tuple[str, subprocess.Popen[str], float]] = []
            finished = False
            for label, proc, deadline in running:
                if proc.poll() is None:
                    if time.monotonic() >= deadline:
                        proc.kill()
                        out, err = proc.communicate(timeout=5.0)
                        failures.append(f"{label} timed out after {timeout:.0f}s\n{out}\n{err}")
                        finished = True
                    else:
                        still.append((label, proc, deadline))
                    continue
                out, err = proc.communicate(timeout=5.0)
                rc = proc.returncode
                finished = True
                if rc == 0:
                    continue
                if rc == HELD_EXIT and allow_retry:
                    retry.append((label, jobs_by_label[label]))
                    continue
                failures.append(f"{label} exited {rc}\n{out}\n{err}")
            running = still
            if running and not finished:
                time.sleep(0.05)

    _drain(pending, allow_retry=True, workers=_WORKERS)
    if retry:
        _drain(retry, allow_retry=False, workers=1)

    if failures:
        raise AssertionError("\n\n".join(failures))


def snippet(module: str, func: str, *args: Any) -> str:
    rendered = ", ".join(repr(arg) for arg in args)
    extra = f", {rendered}" if rendered else ""
    return (
        "from tests.harness.speech_orders import invoke; "
        f"invoke({module!r}, {func!r}{extra})"
    )


def live_pids(rows: list[dict[str, Any]], skip_pid: int) -> list[int]:
    live: list[int] = []
    for row in rows:
        pid = int(row.get("pid") or 0)
        if pid and pid != skip_pid and pid_is_alive(pid):
            live.append(pid)
    return live


def restore_env(old_env: dict[str, str | None]) -> None:
    tempfile.tempdir = None
    for key, value in old_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def close_server(server: Any, thread: Any) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)
