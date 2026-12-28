#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run UNO tests in one process (<=6 files) or across parallel LibreOffice workers.

Shares ``UNO_SHARD_COUNT`` (for ``--shard``) and duration-balanced packing
(``pack_uno_subset``) with ``plugin/testing_runner.py``. Full runs (``--all``)
discover files via ``discover_uno_files`` and pack them across ``--workers``
(or ``UNO_DEFAULT_WORKERS``); CI shard runs (``--shard N --workers W --tier T``)
discover shard ``N`` via ``discover_uno_files``, pack those files across ``W``
workers, and forward ``--tier T`` so individual test exclusions still apply.
Each worker gets its own temporary directory (``TMPDIR``/``TEMP``/``TMP``),
throwaway LibreOffice profile, and random UNO pipe name; parallel workers
write output to log files under a separate ``writeragent-<label>-logs-*``
directory outside ``worker_tmp``. Clean runs delete the log directory; failed
or interrupted runs intentionally leave it on disk for the user to inspect.
``--coverage-dir DIR`` wraps each worker in ``coverage run`` and writes that
worker's data file under DIR, which must sit outside the worker temp directory
because that directory is deleted when the worker exits.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Sequence, TextIO

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.testing_runner import (  # noqa: E402
    UNO_SHARD_COUNT,
    UNO_TIERS,
    discover_uno_files,
    pack_uno_subset,
)
from scripts import lo_kill, lo_paths  # noqa: E402

# LibreOffice startup dominates below ~6 files, so spawning multiple workers is slower than 1 process.
UNO_PARALLEL_THRESHOLD = 6
# Default local worker count (fitting memory under uno-probe's 4G MemoryMax per worker).
UNO_DEFAULT_WORKERS = 3
_HEARTBEAT_INTERVAL_SEC = 30.0
_LOG_TAIL_READ_BYTES = 65536
_FAILURE_LINE_RE = re.compile(
    r"^(?:TEST end .+ FAIL |TIMEOUT |Error loading |SUITE (?:filter|discovery) miss|SUITE end .+ failed=[1-9]|ERROR: LibreOffice UNO bootstrap failed|ERROR: officehelper)"
)


def uno_worker_chunks(files: Sequence[str]) -> list[list[str]]:
    """Split *files* into per-worker groups: one group at <= UNO_PARALLEL_THRESHOLD files, else duration-packed across UNO_DEFAULT_WORKERS workers."""
    items = list(files)
    return [items] if len(items) <= UNO_PARALLEL_THRESHOLD else pack_uno_subset(items, UNO_DEFAULT_WORKERS)
# Give a terminated worker (and uno-probe's exit trap) time to stop its soffice before force-kill.
_STOP_WAIT_SEC = 5.0
_INTERRUPT_LOG_TAIL_LINES = 60
_WORKER_TMP_PREFIX = "writeragent-uno-worker-"
_WORKER_TMP_PID_RE = re.compile(r"^writeragent-uno-worker-([0-9]+)-")
_SUITE_START_RE = re.compile(r"^SUITE start (\S+)")
_SUITE_END_RE = re.compile(r"^SUITE end (\S+)")
_TEST_CALL_RE = re.compile(r"^TEST call (\S+)")
_TEST_END_RE = re.compile(r"^TEST end (\S+) ")
_TEST_TIMEOUT_RE = re.compile(r"^TIMEOUT (\S+) after \d+s:")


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
    target_label: str = ""


@dataclass(frozen=True)
class WorkerResult:
    """Exit code and optional log file path for one finished worker."""

    index: int
    files: list[str]
    returncode: int
    log_path: Path | None = None
    timeout_label: str = ""
    target_label: str = ""


def _stop_processes(procs: Sequence[subprocess.Popen[str]]) -> None:
    """Terminate all running worker subprocesses in parallel, then force-kill any survivor."""
    running = [proc for proc in procs if proc.poll() is None]
    if not running:
        return
    for proc in running:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + _STOP_WAIT_SEC
    for proc in running:
        if proc.poll() is not None:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
            continue
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
            proc.wait(timeout=_STOP_WAIT_SEC)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _describe_spec(spec: WorkerSpec) -> str:
    if spec.target_label:
        return spec.target_label
    return f"{len(spec.files)} file(s): {', '.join(spec.files)}"


def _read_log_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(could not read worker log {path}: {exc})\n"


def _last_progress_line(path: Path) -> str:
    """Return the latest ``SUITE`` or ``TEST`` line from the tail of *path*, or empty."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _LOG_TAIL_READ_BYTES))
            chunk = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    for line in reversed(chunk.splitlines()):
        if line.startswith(("SUITE ", "TEST ")):
            return line
    return ""


def _extract_failure_lines(path: Path) -> list[str]:
    """Return runner failure marker lines from *path* so the summary names failed tests."""
    return [line for line in _read_log_text(path).splitlines() if _FAILURE_LINE_RE.match(line)]


def _dump_interrupted_logs(
    specs: Sequence[WorkerSpec],
    log_paths: dict[int, Path],
    *,
    label: str,
    stream: TextIO,
) -> None:
    """Print the tail and path of every worker log after Ctrl-C / SIGTERM."""
    total = len(specs)
    for spec in specs:
        path = log_paths.get(spec.index)
        if path is None:
            continue
        text = _read_log_text(path)
        lines = text.splitlines()
        shown = lines[-_INTERRUPT_LOG_TAIL_LINES:]
        print(
            f"\n=== {label}: worker {spec.index}/{total} interrupted (last {len(shown)} of {len(lines)} lines, log: {path}) ===",
            file=stream,
            flush=True,
        )
        if shown:
            stream.write("\n".join(shown) + "\n")
            stream.flush()


def run_workers(
    specs: Sequence[WorkerSpec],
    *,
    label: str = "uno-parallel",
) -> tuple[list[WorkerResult], Path | None]:
    """Run one or more UNO workers and return ``(results, log_dir)``.

    A single worker inherits stdout/stderr and streams live. Multiple workers
    write combined stdout/stderr to files under a run log directory outside each
    worker's temp dir so logs survive cleanup and interrupts.
    """
    spec_list = list(specs)
    if not spec_list:
        return [], None

    total_workers = len(spec_list)
    log_dir: Path | None = None
    log_paths: dict[int, Path] = {}

    if total_workers == 1:
        spec = spec_list[0]
        suffix = f" ({spec.timeout_label})" if spec.timeout_label else ""
        print(f"{label}: running {_describe_spec(spec)}{suffix}", flush=True)
    else:
        log_dir = Path(tempfile.mkdtemp(prefix=f"writeragent-{label}-logs-")).resolve()
        total_files = sum(len(spec.files) for spec in spec_list)
        scope = f"{total_files} UNO file(s)" if total_files else f"{total_workers} UNO shard(s)"
        print(
            f"{label}: running {scope} across {total_workers} parallel workers (logs: {log_dir})",
            flush=True,
        )
        for spec in spec_list:
            log_path = log_dir / f"worker-{spec.index}.log"
            log_paths[spec.index] = log_path
            suffix = f" ({spec.timeout_label})" if spec.timeout_label else ""
            print(
                f"  worker {spec.index}/{total_workers}{suffix} -> {log_path} ({_describe_spec(spec)})",
                flush=True,
            )

    prev_sigterm = None
    install_sigterm = threading.current_thread() is threading.main_thread()
    if install_sigterm:

        def _on_sigterm(_signum: int, _frame: object) -> None:
            # timeout and make each send SIGTERM; a second one would abort the cleanup and log dump.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise SystemExit(143)

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    launched: list[tuple[WorkerSpec, subprocess.Popen[str]]] = []
    results_by_index: dict[int, WorkerResult] = {}
    interrupted = False

    try:
        for spec in spec_list:
            log_path = log_paths.get(spec.index)
            if log_path is not None:
                try:
                    with log_path.open("w", encoding="utf-8") as handle:
                        proc = subprocess.Popen(
                            spec.cmd,
                            cwd=spec.cwd,
                            env=spec.env,
                            stdout=handle,
                            stderr=subprocess.STDOUT,
                            text=True,
                        )
                    launched.append((spec, proc))
                except OSError as exc:
                    msg = f"error: failed to launch worker {spec.index}: {exc}\n"
                    log_path.write_text(msg, encoding="utf-8")
                    results_by_index[spec.index] = WorkerResult(
                        spec.index, spec.files, 1, log_path, spec.timeout_label, spec.target_label
                    )
            else:
                try:
                    proc = subprocess.Popen(spec.cmd, cwd=spec.cwd, env=spec.env, text=True)
                    launched.append((spec, proc))
                except OSError as exc:
                    print(f"error: failed to execute {spec.cmd[0]}: {exc}", file=sys.stderr, flush=True)
                    results_by_index[spec.index] = WorkerResult(
                        spec.index, spec.files, 1, None, spec.timeout_label, spec.target_label
                    )

        if total_workers == 1:
            for spec, proc in launched:
                rc = int(proc.wait())
                results_by_index[spec.index] = WorkerResult(
                    spec.index,
                    spec.files,
                    rc,
                    log_paths.get(spec.index),
                    spec.timeout_label,
                    spec.target_label,
                )
        else:
            poll_interval = min(0.2, max(0.01, _HEARTBEAT_INTERVAL_SEC / 2))
            start_time = time.monotonic()
            next_heartbeat = start_time + _HEARTBEAT_INTERVAL_SEC
            pending = list(launched)
            while pending:
                still_running: list[tuple[WorkerSpec, subprocess.Popen[str]]] = []
                for spec, proc in pending:
                    rc = proc.poll()
                    if rc is None:
                        still_running.append((spec, proc))
                        continue
                    results_by_index[spec.index] = WorkerResult(
                        spec.index,
                        spec.files,
                        int(rc),
                        log_paths.get(spec.index),
                        spec.timeout_label,
                        spec.target_label,
                    )
                    elapsed = time.monotonic() - start_time
                    print(
                        f"{label}: worker {spec.index}/{total_workers} finished (exit {rc}, {elapsed:.1f}s)",
                        flush=True,
                    )
                pending = still_running
                if not pending:
                    break
                now = time.monotonic()
                if now >= next_heartbeat:
                    elapsed = now - start_time
                    parts = []
                    for spec, _proc in pending:
                        path = log_paths.get(spec.index)
                        latest = _last_progress_line(path) if path is not None else ""
                        parts.append(f"worker {spec.index}: {latest}" if latest else f"worker {spec.index}")
                    print(
                        f"{label}: {elapsed:.0f}s elapsed, {len(pending)}/{total_workers} running ({'; '.join(parts)})",
                        flush=True,
                    )
                    next_heartbeat = now + _HEARTBEAT_INTERVAL_SEC
                time.sleep(poll_interval)
    except BaseException:
        interrupted = True
        raise
    finally:
        _stop_processes([proc for _spec, proc in launched])
        for spec in spec_list:
            if spec.cleanup is not None:
                spec.cleanup()
        if interrupted and log_paths:
            _dump_interrupted_logs(spec_list, log_paths, label=label, stream=sys.stderr)
        if install_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    ordered = [results_by_index[spec.index] for spec in sorted(spec_list, key=lambda s: s.index)]
    return ordered, log_dir


def _rel_to_suite_name(rel: str) -> str | None:
    """Convert ``tests/a/test_b_uno.py`` to ``testing_runner``'s suite name ``a.test_b_uno``."""
    norm = rel.replace("\\", "/")
    if norm.startswith("tests/") and norm.endswith(".py"):
        return norm[len("tests/") : -len(".py")].replace("/", ".")
    return None


def _summarize_unfinished_from_log(
    files: Sequence[str], log_text: str
) -> tuple[list[str], list[str], list[str]]:
    """Parse ``testing_runner`` progress markers into ``(unfinished_files, timed_out_tests, inflight_tests)``."""
    suite_map: dict[str, str] = {}
    for rel in files:
        suite = _rel_to_suite_name(rel)
        if suite is not None:
            suite_map[suite] = rel

    def _format_qual(qual: str) -> str:
        if "." in qual:
            suite, func = qual.rsplit(".", 1)
            rel = suite_map.get(suite)
            if rel is not None:
                return f"{rel}::{func}"
        return qual

    saw_suite = False
    finished_suites: set[str] = set()
    inflight: dict[str, None] = {}
    timed_out: dict[str, None] = {}

    for raw in log_text.splitlines():
        line = raw.strip()
        if _SUITE_START_RE.match(line):
            saw_suite = True
        elif m := _SUITE_END_RE.match(line):
            saw_suite = True
            finished_suites.add(m.group(1))
        elif m := _TEST_CALL_RE.match(line):
            inflight[m.group(1)] = None
        elif m := _TEST_END_RE.match(line):
            inflight.pop(m.group(1), None)
        elif m := _TEST_TIMEOUT_RE.match(line):
            timed_out[m.group(1)] = None

    # A suite that hit a per-test watchdog still emits SUITE end after breaking
    # out, leaving later tests in that file unrun.
    finished_suites -= {q.rsplit(".", 1)[0] for q in timed_out if "." in q}

    unfinished_files: list[str] = []
    if saw_suite:
        for rel in files:
            suite = _rel_to_suite_name(rel)
            if suite is not None and suite not in finished_suites:
                unfinished_files.append(rel)

    timed_out_ids = [_format_qual(q) for q in timed_out]
    inflight_ids = [_format_qual(q) for q in inflight]
    return unfinished_files, timed_out_ids, inflight_ids


def report_worker_results(
    results: Sequence[WorkerResult],
    *,
    label: str = "uno-parallel",
    log_dir: Path | None = None,
) -> int:
    """Print grouped per-worker logs and return 0 only when every worker succeeded.

    Clean passes remove *log_dir* after printing; failures leave it on disk for
    the user to inspect.
    """
    ordered = list(results)
    total_workers = len(ordered)

    if total_workers > 1:
        for res in ordered:
            status = "PASS" if res.returncode == 0 else f"FAIL (exit {res.returncode})"
            detail = res.target_label or f"{len(res.files)} files"
            print(
                f"\n=== {label}: worker {res.index}/{total_workers} ({detail}, {status}) ===",
                flush=True,
            )
            if res.log_path is not None:
                text = _read_log_text(res.log_path)
                if text:
                    sys.stdout.write(text)
                    if not text.endswith("\n"):
                        sys.stdout.write("\n")
                    sys.stdout.flush()

    failed = [res for res in ordered if res.returncode != 0]
    if not failed:
        total_files = sum(len(res.files) for res in ordered)
        scope = f" ({total_files} UNO file(s))" if total_files else ""
        print(f"{label}: all {total_workers} worker(s) passed{scope}", flush=True)
        if log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)
        return 0

    for res in failed:
        worker_tag = f"worker {res.index}/{total_workers}"
        if res.returncode == 124 and res.timeout_label:
            print(
                f"{label}: {worker_tag} timed out after {res.timeout_label} (exit 124)",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(f"{label}: {worker_tag} failed (exit {res.returncode})", file=sys.stderr, flush=True)
        unfinished_files: list[str] = []
        timed_out_tests: list[str] = []
        inflight_tests: list[str] = []
        if res.log_path is not None:
            print(f"{label}: {worker_tag} log: {res.log_path}", file=sys.stderr, flush=True)
            failure_lines = _extract_failure_lines(res.log_path)
            if failure_lines:
                print(f"{label}: {worker_tag} failures:", file=sys.stderr, flush=True)
                for line in failure_lines:
                    print(f"  {line}", file=sys.stderr, flush=True)
            last_line = _last_progress_line(res.log_path)
            if last_line:
                print(f"{label}: {worker_tag} last progress: {last_line}", file=sys.stderr, flush=True)
            log_text = _read_log_text(res.log_path)
            unfinished_files, timed_out_tests, inflight_tests = _summarize_unfinished_from_log(
                res.files, log_text
            )
        if timed_out_tests:
            print(
                f"{label}: {worker_tag} timed out test(s): {', '.join(timed_out_tests)}",
                file=sys.stderr,
                flush=True,
            )
        if res.returncode == 124 and inflight_tests:
            print(
                f"{label}: {worker_tag} in-flight test(s): {', '.join(inflight_tests)}",
                file=sys.stderr,
                flush=True,
            )
        if res.returncode == 124 and unfinished_files:
            print(f"{label}: {worker_tag} unfinished file(s):", file=sys.stderr, flush=True)
            for rel in unfinished_files:
                print(f"  {rel}", file=sys.stderr, flush=True)
        elif res.files:
            print(f"{label}: {worker_tag} files:", file=sys.stderr, flush=True)
            for rel in res.files:
                print(f"  {rel}", file=sys.stderr, flush=True)
    return int(failed[0].returncode) or 1


def worker_tempdir_env(base_env: dict[str, str], worker_tmp: Path) -> dict[str, str]:
    """Point Python and LibreOffice temp paths at *worker_tmp* so profiles and temp files stay isolated."""
    env = base_env.copy()
    tmp_str = str(worker_tmp)
    env["TMPDIR"] = tmp_str
    env["TEMP"] = tmp_str
    env["TMP"] = tmp_str
    return env


def cleanup_worker_tempdir(worker_tmp: Path) -> None:
    """Stop only LibreOffice processes using profiles inside *worker_tmp* and delete *worker_tmp*."""
    try:
        pids = lo_kill.office_pids_under(worker_tmp)
        if pids:
            lo_kill.kill(pids)
            # Let the killed soffice release profile files before rmtree (matters on Windows).
            time.sleep(0.2)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    shutil.rmtree(worker_tmp, ignore_errors=True)


def _pid_is_dead(pid: int) -> bool:
    """True on POSIX when *pid* no longer exists; conservative False on Windows."""
    if sys.platform == "win32" or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def reap_stale_worker_dirs(temp_root: Path | None = None) -> None:
    """Reap leftover ``writeragent-uno-worker-<pid>-*`` dirs whose parent PID is gone (skipping symlinks)."""
    root = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return
    for entry in root.glob(f"{_WORKER_TMP_PREFIX}*"):
        if entry.is_symlink() or not entry.is_dir():
            continue
        match = _WORKER_TMP_PID_RE.match(entry.name)
        if not match:
            continue
        if _pid_is_dead(int(match.group(1))):
            cleanup_worker_tempdir(entry)


def make_worker_tempdir(idx: int) -> Path:
    """Create a worker temp directory tagged with the current PID so :func:`reap_stale_worker_dirs` can reclaim it."""
    return Path(tempfile.mkdtemp(prefix=f"{_WORKER_TMP_PREFIX}{os.getpid()}-{idx}-")).resolve()


def uno_coverage_data_path(coverage_dir: Path, idx: int) -> Path:
    """Absolute coverage data file for UNO worker *idx* under *coverage_dir*."""
    return (coverage_dir / f".coverage.uno-{idx}").resolve()


def _lo_python_imports_coverage(lo_python: str, env: dict[str, str]) -> bool:
    """True when LibreOffice's Python can import coverage with the worker environment."""
    probe = subprocess.run(
        [lo_python, "-c", "import coverage"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def _make_lo_worker_spec(
    idx: int,
    *,
    lo_python: str,
    base_env: dict[str, str],
    repo_root: Path,
    runner_args: list[str],
    files: list[str],
    target_label: str = "",
    coverage_dir: Path | None = None,
) -> WorkerSpec:
    worker_tmp = make_worker_tempdir(idx)
    cmd = [lo_python, "-u", "-m", "plugin.testing_runner", *runner_args]
    env = worker_tempdir_env(base_env, worker_tmp)
    if coverage_dir is not None:
        cmd = [lo_python, "-u", "-m", "coverage", "run", "-m", "plugin.testing_runner", *runner_args]
        data_file = uno_coverage_data_path(coverage_dir, idx)
        if data_file == worker_tmp or worker_tmp in data_file.parents:
            cleanup_worker_tempdir(worker_tmp)
            raise ValueError(f"coverage data file {data_file} is inside worker temp directory {worker_tmp}")
        env["COVERAGE_FILE"] = str(data_file)
    return WorkerSpec(
        index=idx,
        files=files,
        cmd=cmd,
        env=env,
        cwd=repo_root,
        cleanup=lambda: cleanup_worker_tempdir(worker_tmp),
        target_label=target_label,
    )


def run_lo_uno_files(
    files: Sequence[str],
    *,
    lo_python: str,
    repo_root: Path = REPO_ROOT,
    run_all: bool = False,
    shard: int = 0,
    workers: int = 0,
    tier: str = "all",
    coverage_dir: Path | None = None,
) -> int:
    """Run UNO tests via ``plugin.testing_runner`` (1 process at <=6 files, parallel workers above)."""
    if workers < 0:
        raise ValueError("workers must be >= 0")
    items = list(files)
    if not run_all and not shard and not items:
        return 0

    # Always forward --tier so an exported WRITERAGENT_UNO_TIER cannot make
    # workers disagree with the parent's discovery when tier == "all".
    tier_args = ["--tier", tier]
    reap_stale_worker_dirs()
    base_env = lo_paths.build_child_env(lo_python)
    resolved_coverage_dir: Path | None = None
    if coverage_dir is not None:
        resolved_coverage_dir = coverage_dir.expanduser().resolve()
        resolved_coverage_dir.mkdir(parents=True, exist_ok=True)
        if not _lo_python_imports_coverage(lo_python, base_env):
            print(
                f"error: LibreOffice Python {lo_python} cannot import coverage",
                file=sys.stderr,
                flush=True,
            )
            return 1
    specs: list[WorkerSpec] = []
    try:
        if run_all or shard:
            items = discover_uno_files(repo_root, tier=tier, shard=shard)
            if not items:
                scope = f" for shard {shard}/{UNO_SHARD_COUNT}" if shard else ""
                print(f"error: no UNO test files discovered{scope} (tier={tier})", file=sys.stderr, flush=True)
                return 1
            chunks = pack_uno_subset(items, workers or UNO_DEFAULT_WORKERS)
        else:
            chunks = pack_uno_subset(items, workers) if workers > 0 else uno_worker_chunks(items)
        for idx, chunk in enumerate(chunks, start=1):
            specs.append(
                _make_lo_worker_spec(
                    idx,
                    lo_python=lo_python,
                    base_env=base_env,
                    repo_root=repo_root,
                    # Absolute: the runner matches paths by substring, so "./tests/..." would match no suite and fail discovery.
                    runner_args=[*tier_args, *(str(repo_root / rel) for rel in chunk)],
                    files=chunk,
                    target_label=f"shard {shard}/{UNO_SHARD_COUNT}, {len(chunk)} files" if shard else "",
                    coverage_dir=resolved_coverage_dir,
                )
            )
    except BaseException:
        for spec in specs:
            if spec.cleanup is not None:
                spec.cleanup()
        raise

    results, log_dir = run_workers(specs, label="test-uno")
    return report_worker_results(results, label="test-uno", log_dir=log_dir)


def main(argv: list[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """CLI entry point used by ``make test-uno`` and ``make test-uno-shard``."""
    parser = argparse.ArgumentParser(description="Run UNO tests via plugin.testing_runner (parallel above 6 files).")
    parser.add_argument("--lo-python", required=True, help="LibreOffice Python interpreter path.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--all",
        action="store_true",
        help="Run the full UNO suite packed across parallel workers.",
    )
    mode.add_argument(
        "--shard",
        type=int,
        choices=range(1, UNO_SHARD_COUNT + 1),
        default=0,
        help="Run one CI shard of UNO_SHARD_COUNT packed across --workers parallel workers.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Parallel worker count (0 keeps the default threshold / UNO_DEFAULT_WORKERS behavior).",
    )
    parser.add_argument(
        "--tier",
        choices=UNO_TIERS,
        default="all",
        help="Suite tier passed to shard discovery and every worker.",
    )
    parser.add_argument(
        "--coverage-dir",
        default="",
        help="Write one coverage data file per worker under this directory (opt-in).",
    )
    parser.add_argument("files", nargs="*", help="UNO test file paths (relative to repo root or absolute).")
    args = parser.parse_args(argv)

    lo_python = args.lo_python.strip()
    if not lo_python:
        print("error: LO_PYTHON is empty", file=sys.stderr, flush=True)
        return 1
    if args.workers < 0:
        print("error: --workers must be >= 0", file=sys.stderr, flush=True)
        return 2
    if args.shard and args.files:
        print("error: --shard cannot be combined with explicit file paths", file=sys.stderr, flush=True)
        return 2

    coverage_dir = Path(args.coverage_dir) if str(args.coverage_dir).strip() else None

    if args.all:
        return run_lo_uno_files(
            [],
            lo_python=lo_python,
            repo_root=repo_root,
            run_all=True,
            workers=args.workers,
            tier=args.tier,
            coverage_dir=coverage_dir,
        )
    if args.shard:
        return run_lo_uno_files(
            [],
            lo_python=lo_python,
            repo_root=repo_root,
            shard=args.shard,
            workers=args.workers,
            tier=args.tier,
            coverage_dir=coverage_dir,
        )

    files = list(args.files)
    if not files:
        print("test-uno: no matching UNO files — nothing to test", flush=True)
        return 0
    return run_lo_uno_files(
        files,
        lo_python=lo_python,
        repo_root=repo_root,
        workers=args.workers,
        tier=args.tier,
        coverage_dir=coverage_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
