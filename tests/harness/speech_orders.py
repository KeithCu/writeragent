# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared process runner and setup for the speech-engine order tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, IO

from plugin.framework import config as config_mod
from plugin.framework import config_schema
from plugin.tests.testing_utils import pid_is_alive

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_WORKERS = 4
_CHILD_TIMEOUT_SEC = 25.0
# Distinct from a normal assertion failure so the parent can retry a load-only miss.
HELD_EXIT = 75


class CallerHeldTooLong(AssertionError):
    """``speak_text_async`` or ``stop_speech`` held the caller for 0.15 s or more."""


class SpeechRunFailed(AssertionError):
    """Ordinary speech-order failure. *run_folder* is kept until the caller deletes it."""

    def __init__(self, message: str, run_folder: str) -> None:
        super().__init__(message)
        self.run_folder = run_folder


def isolate_config(run: str) -> None:
    # Subprocess orders skip pytest's session fixture that fills MODULES when
    # plugin/_manifest.py has not been generated.
    if not config_schema.MODULES:
        from scripts.generate_manifest import load_sorted_modules

        config_schema.set_manifest_modules(load_sorted_modules())
    os.environ["WRITERAGENT_KEYSTORE"] = "0"
    config_mod.reset_config_for_tests()
    config_mod._resolved_config_path = os.path.join(run, "writeragent.json")


def make_pth_venv(venv_dir: str, python: str, pth_name: str, paths: Sequence[str]) -> str:
    """Create a pip-less venv whose site-packages exposes *paths* via *pth_name*."""
    subprocess.check_call([python, "-m", "venv", "--without-pip", venv_dir])
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_dir = os.path.join(venv_dir, "lib", ver, "site-packages")
    exe = os.path.join(venv_dir, "bin", "python")
    os.makedirs(site_dir, exist_ok=True)
    unique = list(dict.fromkeys(paths))
    with open(os.path.join(site_dir, pth_name), "w", encoding="utf-8") as handle:
        handle.write("\n".join(unique) + "\n")
    return exe


def finish_run(run: str, error: BaseException | None) -> None:
    """Delete *run* after a pass or a 0.15 s caller hold. Keep it on other failures."""
    if error is None or isinstance(error, CallerHeldTooLong):
        shutil.rmtree(run, ignore_errors=True)
        if error is not None:
            raise error
        return
    if not isinstance(error, Exception):
        raise error
    raise SpeechRunFailed(f"{error} (run folder {run})", run) from error


def require_expected_failure(
    run_case: Callable[[], None],
    *expected: str,
    wrong: str,
    missing: str,
) -> None:
    """Run *run_case*, require a failure whose text contains every *expected* part.

    A matching failure deletes the run folder named on the error. A wrong
    message keeps the folder. ``CallerHeldTooLong`` is re-raised so a child
    can exit 75 and the parent can retry.
    """
    try:
        run_case()
    except CallerHeldTooLong:
        raise
    except AssertionError as exc:
        text = str(exc)
        if not all(part in text for part in expected):
            raise AssertionError(f"{wrong}: {exc}") from exc
        if isinstance(exc, SpeechRunFailed):
            shutil.rmtree(exc.run_folder, ignore_errors=True)
        return
    raise AssertionError(missing)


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

    def _spawn(snippet: str) -> tuple[subprocess.Popen[bytes], IO[bytes], IO[bytes]]:
        env = os.environ.copy()
        env["PYTHONPATH"] = _REPO + os.pathsep + env.get("PYTHONPATH", "")
        # Files, not pipes: a child that prints more than a pipe holds would block
        # until the time limit and be reported as timed out.
        out = tempfile.TemporaryFile()
        err = tempfile.TemporaryFile()
        proc = subprocess.Popen(
            [sys.executable, "-c", snippet],
            cwd=_REPO,
            env=env,
            stdout=out,
            stderr=err,
        )
        return proc, out, err

    def _read_child(
        proc: subprocess.Popen[bytes], out: IO[bytes], err: IO[bytes]
    ) -> tuple[str, str]:
        proc.wait(timeout=5.0)
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode("utf-8", errors="replace")
        stderr = err.read().decode("utf-8", errors="replace")
        out.close()
        err.close()
        return stdout, stderr

    jobs_by_label = {label: snippet for label, snippet in jobs}

    def _drain(queue: list[tuple[str, str]], *, allow_retry: bool, workers: int) -> None:
        waiting = list(queue)
        running: list[tuple[str, subprocess.Popen[bytes], IO[bytes], IO[bytes], float]] = []
        while waiting or running:
            while waiting and len(running) < workers:
                label, snippet = waiting.pop(0)
                proc, out, err = _spawn(snippet)
                running.append((label, proc, out, err, time.monotonic() + timeout))
            still: list[tuple[str, subprocess.Popen[bytes], IO[bytes], IO[bytes], float]] = []
            finished = False
            for label, proc, out, err, deadline in running:
                if proc.poll() is None:
                    if time.monotonic() >= deadline:
                        proc.kill()
                        stdout, stderr = _read_child(proc, out, err)
                        failures.append(f"{label} timed out after {timeout:.0f}s\n{stdout}\n{stderr}")
                        finished = True
                    else:
                        still.append((label, proc, out, err, deadline))
                    continue
                stdout, stderr = _read_child(proc, out, err)
                rc = proc.returncode
                finished = True
                if rc == 0:
                    continue
                if rc == HELD_EXIT and allow_retry:
                    retry.append((label, jobs_by_label[label]))
                    continue
                failures.append(f"{label} exited {rc}\n{stdout}\n{stderr}")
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
