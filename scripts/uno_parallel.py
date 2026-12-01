#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run UNO test files in parallel across isolated LibreOffice worker processes.

When more than ``UNO_PARALLEL_THRESHOLD`` (6) UNO test files are selected, splits
them evenly by file count across ``UNO_PARALLEL_WORKERS`` (3) workers. At 6 or
fewer files, runs a single process. Each worker gets its own temporary directory
(``TMPDIR``/``TEMP``/``TMP``), throwaway LibreOffice profile, and random UNO pipe
name, and cleans up only the processes and directory it created.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lo_kill, lo_paths  # noqa: E402
from scripts.test_incremental import collect_uno_files  # noqa: E402

UNO_PARALLEL_THRESHOLD = 6
UNO_PARALLEL_WORKERS = 3
_STOP_WAIT_SEC = 5.0


@dataclass(frozen=True)
class WorkerSpec:
    """One UNO worker process: assigned files, command, environment, and optional cleanup."""

    index: int
    files: list[str]
    cmd: list[str]
    env: dict[str, str]
    cwd: Path
    cleanup: Callable[[], None] | None = None
    timeout_label: str = ""


@dataclass(frozen=True)
class WorkerResult:
    """Exit code and captured combined output for one finished worker."""

    index: int
    files: list[str]
    returncode: int
    output: str
    timeout_label: str = ""


def split_files_evenly(files: Sequence[str], workers: int = UNO_PARALLEL_WORKERS) -> list[list[str]]:
    """Split *files* into *workers* balanced groups by count (sizes differ by at most 1)."""
    if workers < 1:
        raise ValueError("workers must be >= 1")
    items = list(files)
    if not items:
        return []
    count = min(workers, len(items))
    return [items[idx::count] for idx in range(count)]


def _stop_process(proc: subprocess.Popen[str]) -> None:
    """Ask a running worker subprocess to stop, then force-kill it if it does not exit."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=_STOP_WAIT_SEC)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
        proc.wait(timeout=_STOP_WAIT_SEC)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _terminate_active_procs(active_procs: list[subprocess.Popen[str]], lock: threading.Lock) -> None:
    with lock:
        procs = list(active_procs)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    for proc in procs:
        _stop_process(proc)


def run_workers_parallel(specs: Sequence[WorkerSpec], *, label: str = "uno-parallel") -> list[WorkerResult]:
    """Run *specs* concurrently and return their results ordered by worker index."""
    spec_list = list(specs)
    if not spec_list:
        return []

    total_workers = len(spec_list)
    total_files = sum(len(spec.files) for spec in spec_list)
    print(
        f"{label}: running {total_files} UNO file(s) across {total_workers} parallel workers",
        flush=True,
    )
    for spec in spec_list:
        suffix = f" ({spec.timeout_label})" if spec.timeout_label else ""
        print(
            f"  worker {spec.index}/{total_workers} ({len(spec.files)} files){suffix}: {', '.join(spec.files)}",
            flush=True,
        )

    active_procs: list[subprocess.Popen[str]] = []
    procs_lock = threading.Lock()
    cancelled = threading.Event()
    cleaned: set[int] = set()

    def _run_cleanup(spec: WorkerSpec) -> None:
        with procs_lock:
            if spec.index in cleaned:
                return
            cleaned.add(spec.index)
        if spec.cleanup is not None:
            spec.cleanup()

    def _run_one(spec: WorkerSpec) -> WorkerResult:
        proc: subprocess.Popen[str] | None = None
        try:
            if cancelled.is_set():
                return WorkerResult(spec.index, spec.files, 143, "", spec.timeout_label)
            try:
                proc = subprocess.Popen(
                    spec.cmd,
                    cwd=spec.cwd,
                    env=spec.env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError as exc:
                return WorkerResult(
                    spec.index,
                    spec.files,
                    1,
                    f"error: failed to launch worker {spec.index}: {exc}\n",
                    spec.timeout_label,
                )
            with procs_lock:
                if cancelled.is_set():
                    proc.terminate()
                else:
                    active_procs.append(proc)
            output, _unused = proc.communicate()
            return WorkerResult(
                spec.index,
                spec.files,
                int(proc.returncode),
                output,
                spec.timeout_label,
            )
        finally:
            if proc is not None:
                with procs_lock:
                    if proc in active_procs:
                        active_procs.remove(proc)
                if proc.poll() is None:
                    _stop_process(proc)
            _run_cleanup(spec)

    prev_sigterm = None
    install_sigterm = threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM")
    if install_sigterm:

        def _on_sigterm(_signum: int, _frame: object) -> None:
            raise SystemExit(143)

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    results_by_index: dict[int, WorkerResult] = {}
    try:
        with ThreadPoolExecutor(max_workers=total_workers) as pool:
            futures = {pool.submit(_run_one, spec): spec for spec in spec_list}
            try:
                for future in as_completed(futures):
                    res = future.result()
                    results_by_index[res.index] = res
                    print(
                        f"{label}: worker {res.index}/{total_workers} finished (exit {res.returncode})",
                        flush=True,
                    )
            except BaseException:
                cancelled.set()
                _terminate_active_procs(active_procs, procs_lock)
                raise
    finally:
        for spec in spec_list:
            _run_cleanup(spec)
        if install_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    return [results_by_index[spec.index] for spec in sorted(spec_list, key=lambda s: s.index)]


def report_worker_results(results: Sequence[WorkerResult], *, label: str = "uno-parallel") -> int:
    """Print grouped per-worker logs and return 0 only when every worker succeeded."""
    ordered = list(results)
    total_workers = len(ordered)
    for res in ordered:
        status = "PASS" if res.returncode == 0 else f"FAIL (exit {res.returncode})"
        print(
            f"\n=== {label}: worker {res.index}/{total_workers} ({len(res.files)} files, {status}) ===",
            flush=True,
        )
        if res.output:
            sys.stdout.write(res.output)
            if not res.output.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()

    failed = [res for res in ordered if res.returncode != 0]
    if not failed:
        total_files = sum(len(res.files) for res in ordered)
        print(
            f"{label}: all {total_workers} workers passed ({total_files} UNO file(s))",
            flush=True,
        )
        return 0

    for res in failed:
        if res.returncode == 124 and res.timeout_label:
            print(
                f"{label}: worker {res.index}/{total_workers} timed out after {res.timeout_label} (exit 124)",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"{label}: worker {res.index}/{total_workers} failed (exit {res.returncode})",
                file=sys.stderr,
                flush=True,
            )
        print(f"{label}: worker {res.index}/{total_workers} files:", file=sys.stderr, flush=True)
        for rel in res.files:
            print(f"  {rel}", file=sys.stderr, flush=True)
    return int(failed[0].returncode) or 1


def _worker_tempdir_env(base_env: dict[str, str], worker_tmp: Path) -> dict[str, str]:
    """Point Python and LibreOffice temp paths at *worker_tmp* so profiles and temp files stay isolated."""
    env = base_env.copy()
    tmp_str = str(worker_tmp)
    env["TMPDIR"] = tmp_str
    env["TEMP"] = tmp_str
    env["TMP"] = tmp_str
    return env


def _cleanup_worker_tempdir(worker_tmp: Path) -> None:
    """Stop only LibreOffice processes using profiles inside *worker_tmp* and delete *worker_tmp*."""
    try:
        pids = lo_kill.office_pids_under(worker_tmp)
        if pids:
            lo_kill.kill(pids)
            time.sleep(0.2)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    shutil.rmtree(worker_tmp, ignore_errors=True)


def run_lo_uno_files(
    files: Sequence[str],
    *,
    lo_python: str,
    repo_root: Path = REPO_ROOT,
) -> int:
    """Run *files* with ``plugin.testing_runner`` in 1 process (<=6 files) or 3 parallel workers (>6)."""
    items = list(files)
    if not items:
        return 0

    base_env = lo_paths.build_child_env(lo_python)
    if len(items) <= UNO_PARALLEL_THRESHOLD:
        worker_tmp = Path(tempfile.mkdtemp(prefix="writeragent-uno-worker-1-")).resolve()
        try:
            cmd = [lo_python, "-u", "-m", "plugin.testing_runner", *[str(repo_root / rel) for rel in items]]
            try:
                proc = subprocess.run(cmd, cwd=repo_root, env=_worker_tempdir_env(base_env, worker_tmp), check=False)
                return int(proc.returncode)
            except OSError as exc:
                print(f"error: failed to execute {lo_python}: {exc}", file=sys.stderr, flush=True)
                return 1
        finally:
            _cleanup_worker_tempdir(worker_tmp)

    chunks = split_files_evenly(items, UNO_PARALLEL_WORKERS)
    specs: list[WorkerSpec] = []
    try:
        for idx, chunk in enumerate(chunks, start=1):
            worker_tmp = Path(tempfile.mkdtemp(prefix=f"writeragent-uno-worker-{idx}-")).resolve()
            cmd = [lo_python, "-u", "-m", "plugin.testing_runner", *[str(repo_root / rel) for rel in chunk]]

            def _make_cleanup(path: Path) -> Callable[[], None]:
                return lambda: _cleanup_worker_tempdir(path)

            specs.append(
                WorkerSpec(
                    index=idx,
                    files=chunk,
                    cmd=cmd,
                    env=_worker_tempdir_env(base_env, worker_tmp),
                    cwd=repo_root,
                    cleanup=_make_cleanup(worker_tmp),
                )
            )
    except BaseException:
        for spec in specs:
            if spec.cleanup is not None:
                spec.cleanup()
        raise

    results = run_workers_parallel(specs, label="test-uno")
    return report_worker_results(results, label="test-uno")


def main(argv: list[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """CLI entry point used by ``make test-uno`` for incremental and full-fallback UNO runs."""
    parser = argparse.ArgumentParser(description="Run UNO test files via plugin.testing_runner (parallel above 6 files).")
    parser.add_argument("--lo-python", required=True, help="LibreOffice Python interpreter path.")
    parser.add_argument(
        "--all",
        action="store_true",
        help="Discover and run all standard UNO test files under tests/.",
    )
    parser.add_argument("files", nargs="*", help="UNO test file paths (relative to repo root or absolute).")
    args = parser.parse_args(argv)

    lo_python = args.lo_python.strip()
    if not lo_python:
        print("error: LO_PYTHON is empty", file=sys.stderr, flush=True)
        return 1

    files = collect_uno_files(repo_root) if args.all else list(args.files)
    if not files:
        print("test-uno: no matching UNO files — nothing to test", flush=True)
        return 0
    return run_lo_uno_files(files, lo_python=lo_python, repo_root=repo_root)


if __name__ == "__main__":
    raise SystemExit(main())
