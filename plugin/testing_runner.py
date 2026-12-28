#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Mini in-process test runner (no pytest dependency).
#
# This module can be called from:
# - Inside LibreOffice (given a UNO ComponentContext)
# - Outside LibreOffice via headless/user-profile Popen + UNO pipe (not
#   officehelper.bootstrap(soffice=<cmd string>) — current LO treats soffice=
#   as a single executable path)
#
# It aggregates existing in-LO tests (Writer/Calc, etc.) and returns
# a JSON summary that external tools or agents can consume.
#
# URP DisposedException on the next factory open: FAIL lines include
# previous=<last TEST end> (see format_lifecycle_breadcrumb). Soak:
# --repeat N / make test-uno-soak. SalAbort empty-text
# ("Unspecified Application Error") fail-closes the OK test.
# After a clean summary, ``-m`` uses os._exit(0) so pyuno GC SIGABRT
# cannot fail make test-uno (GHA 35527291175).
# docs/framework/uno-test-lifecycle.md

import argparse
import ctypes
import gc
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, NamedTuple, Sequence, final

from plugin.framework.managed_subprocess import kill_process_tree
from plugin.framework.worker_pool import run_in_background

log = logging.getLogger(__name__)

_LC_INITIAL = {
    "last_qual": "",
    "last_result": "",
    "last_end_pids": "",
    "last_ok_qual": "",
    "last_end_mono": 0.0,
    "current_qual": "",
    "current_start_pids": "",
    "current_start_mono": 0.0,
    "current_bridge": "",
}
_APPLICATION_ERROR_MARKER = "Unspecified Application Error"
_OFFICE_STDERR_TAIL = 30
_OFFICE_EXIT_WAIT_SEC = 10


@dataclass
class RunOptions:
    """CLI flags and filters for one harness invocation."""

    # Suite/function substring or packet/case CLI filter tokens.
    filters: list[str] = field(default_factory=list)
    exact_function_names: list[str] = field(default_factory=list)
    soak_repeat: int = 1
    show_window: bool = False
    use_user_profile: bool = False
    # 1-based ``--shard`` from ``UNO_SHARD_COUNT``; 0 runs every suite file.
    shard: int = 0
    # ``all`` (local default), ``pr`` (PR CI shards), or ``nightly`` (moved slow suites/tests).
    tier: str = "all"


# PR CI shard count and packing rule. Every file listed in
# ``uno_shard_durations.json`` is packed by longest-processing-time, ties by
# path, so full-suite shard assignments depend only on that file: adding or
# deleting a test file never moves the others. A file the JSON does not list
# gets the median recorded duration and joins the lightest shard. The ``shard``
# matrix of ``test-uno-shard`` in ``.github/workflows/pr-ci.yml`` must list
# 1 .. UNO_SHARD_COUNT; Ubuntu's workers per shard are set there, and the local
# default worker count lives in ``scripts/uno_parallel.py``.
UNO_SHARD_COUNT = 2
_UNO_SHARD_DURATIONS_NAME = "uno_shard_durations.json"
_uno_shard_durations_cache: dict[str, float] | None = None


def _load_uno_shard_durations() -> dict[str, float]:
    """Repo-relative suite path -> seconds. Keys starting with ``_`` are ignored."""
    global _uno_shard_durations_cache
    if _uno_shard_durations_cache is not None:
        return _uno_shard_durations_cache
    path = Path(__file__).with_name(_UNO_SHARD_DURATIONS_NAME)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        _uno_shard_durations_cache = {}
        return _uno_shard_durations_cache
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if not isinstance(key, str) or key.startswith("_"):
                continue
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                continue
    _uno_shard_durations_cache = out
    return out


def _uno_shard_default_seconds(durations: dict[str, float]) -> float:
    values = sorted(durations.values())
    if not values:
        return 3.0
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def _uno_shards_for(rel_paths: list[str]) -> dict[str, int]:
    """Map repo-relative suite paths (``/`` separators) to a 1-based shard."""
    durations = _load_uno_shard_durations()
    totals = [0.0] * UNO_SHARD_COUNT
    known: dict[str, int] = {}
    for path in sorted(durations, key=lambda name: (-durations[name], name)):
        index = min(range(UNO_SHARD_COUNT), key=lambda i: (totals[i], i))
        known[path] = index + 1
        totals[index] += durations[path]
    default = _uno_shard_default_seconds(durations)
    assigned: dict[str, int] = {}
    for path in sorted(rel_paths):
        if path not in known:
            index = min(range(UNO_SHARD_COUNT), key=lambda i: (totals[i], i))
            known[path] = index + 1
            totals[index] += default
        assigned[path] = known[path]
    return assigned


def pack_uno_subset(rel_paths: Sequence[str], workers: int) -> list[list[str]]:
    """Pack a selected subset of UNO paths into *workers* duration-balanced groups.

    Uses the checked-in ``uno_shard_durations.json`` weights with longest-first
    greedy packing; paths absent from the JSON take the median recorded
    duration. Packs only *rel_paths* so every worker gets at least one file
    when ``len(rel_paths) >= workers``.
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    items = list(rel_paths)
    if not items:
        return []
    count = min(workers, len(items))
    durations = _load_uno_shard_durations()
    default = _uno_shard_default_seconds(durations)
    norm = {path: path.replace("\\", "/") for path in items}
    weighted = sorted(
        items,
        key=lambda path: (-durations.get(norm[path], default), norm[path]),
    )
    totals = [0.0] * count
    groups: list[list[str]] = [[] for _idx in range(count)]
    for path in weighted:
        index = min(range(count), key=lambda i: (len(groups[i]) > 0, totals[i], len(groups[i]), i))
        groups[index].append(path)
        totals[index] += durations.get(norm[path], default)
    return [sorted(group) for group in groups]


@final
class _ProcessMemoryCountersEx(ctypes.Structure):
    """Windows PROCESS_MEMORY_COUNTERS_EX layout for K32GetProcessMemoryInfo."""

    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class _ProcessResources(NamedTuple):
    """Per-process GDI, USER, kernel handle, and private memory snapshot."""

    gdi: int
    gdi_peak: int
    user: int
    user_peak: int
    handles: int
    private_mb: int


class HarnessOffice:
    """One soffice child, stderr tail, lifecycle breadcrumb, and recycle flags."""

    def __init__(self, options: RunOptions | None = None) -> None:
        self.options: RunOptions = options or RunOptions()
        self.soffice_proc: Any = None
        self.stderr_lock: threading.Lock = threading.Lock()
        self.stderr_application_error: bool = False
        self.stderr_tail: list[str] = []
        self.recycle_reasons: list[str] = []
        self.lc: SimpleNamespace = SimpleNamespace(**_LC_INITIAL)
        self.urp_bridge_dead: bool = False
        self.throwaway_profile_dirs: list[Path] = []

    @property
    def throwaway_profile_dir(self) -> Path | None:
        """Profile of the live headless soffice: the last one created. None under --user-profile."""
        return self.throwaway_profile_dirs[-1] if self.throwaway_profile_dirs else None

    def reset_death_signals(self, *, clear_proc: bool = False) -> None:
        with self.stderr_lock:
            self.stderr_application_error = False
            self.stderr_tail = []
        if clear_proc:
            self.soffice_proc = None

    def reset_lifecycle_breadcrumb(self) -> None:
        """Reset lifecycle breadcrumbs once per run, not per suite.

        A DisposedException on the next factory open can come from the previous
        suite's final close tearing down URP, so resetting per suite would hide
        cross-suite URP deaths.
        """
        self.lc = SimpleNamespace(**_LC_INITIAL)
        self.reset_death_signals()

    def note_stderr_line(self, line: str, *, echo: bool = False) -> None:
        text = line.rstrip("\r\n")
        if not text:
            return
        if echo:
            print(text, file=sys.__stderr__, flush=True)
        with self.stderr_lock:
            self.stderr_tail.append(text)
            if len(self.stderr_tail) > _OFFICE_STDERR_TAIL:
                del self.stderr_tail[0 : len(self.stderr_tail) - _OFFICE_STDERR_TAIL]
            if _APPLICATION_ERROR_MARKER in text:
                self.stderr_application_error = True

    def consume_application_error(self) -> bool:
        with self.stderr_lock:
            seen = self.stderr_application_error
            self.stderr_application_error = False
            return seen

    def office_stderr_tail(self) -> list[str]:
        with self.stderr_lock:
            return list(self.stderr_tail)

    def soffice_exit_code(self) -> int | None:
        proc = self.soffice_proc
        if proc is None:
            return None
        return proc.poll()

    def request_recycle(self, reason: str) -> None:
        reason = reason or "unspecified"
        if reason not in self.recycle_reasons:
            self.recycle_reasons.append(reason)

    def consume_recycle_request(self) -> str:
        reasons = ", ".join(self.recycle_reasons)
        self.recycle_reasons.clear()
        return reasons


# The single HarnessOffice holds the process-wide office lifecycle and options.
_office = HarnessOffice()


def current_office() -> HarnessOffice:
    """The active harness office instance."""
    return _office


_RUNNER_START_MONO = time.monotonic()


def _progress(msg: str) -> None:
    """Print a line immediately so soffice aborts still name the last test.

    Always on: which test (``TEST call`` / ``TEST returned``), FAIL / SKIP /
    end, and death attribution for the current test. ``SUITE `` and ``TEST ``
    lines carry a ``t=<seconds>`` suffix since runner start so parallel worker
    logs still record timing after buffered playback. Bootstrap, pid dumps,
    soak iters, and other non-test chatter go through ``_progress_verbose``.
    """
    if msg.startswith(("SUITE ", "TEST ")):
        msg = f"{msg} t={time.monotonic() - _RUNNER_START_MONO:.2f}"
    print(msg, file=sys.stderr, flush=True)


def _progress_verbose(msg: str) -> None:
    """Bootstrap, recycle, soak, and pid dumps. Hidden unless ``WRITERAGENT_CI_DEBUG=1``."""
    if os.environ.get("WRITERAGENT_CI_DEBUG") == "1":
        _progress(msg)


# Every native test fails the test, stops soffice and recycles it after this many
# seconds (override with WRITERAGENT_UNO_TEST_TIMEOUT). Silent — do not print
# arm/disarm lines.
_NATIVE_TEST_TIMEOUT_SEC = 30
_NIGHTLY_TEST_TIMEOUT_SEC = 180
# A PR-tier test slower than this gets a GitHub warning (docs/tests/ci-test-tiers.md). CI runners
# vary by about 2x, so this is well above the 3 s the doc allows a test alone.
_PR_TEST_WARN_SEC = 8
# Hard-exit grace after stopping soffice: pure-Python hangs are not unblocked by killing it.
_NATIVE_TEST_KILL_GRACE_SEC = 30
_OFFICE_ABORT_RECYCLE = "office abort"


class _NativeTestTimeout(Exception):
    """Raised when the per-test watchdog stopped soffice (or expired) on a hung test."""

    killed: bool

    def __init__(self, message: str, *, killed: bool) -> None:
        super().__init__(message)
        self.killed = killed


def _native_test_timeout_sec(min_timeout_sec: int | None = None) -> int:
    base = _NATIVE_TEST_TIMEOUT_SEC
    raw = os.environ.get("WRITERAGENT_UNO_TEST_TIMEOUT")
    if raw:
        try:
            base = max(5, int(raw))
        except ValueError:
            pass
    if isinstance(min_timeout_sec, int) and min_timeout_sec > 0:
        return max(base, min_timeout_sec)
    return base


class _NativeTestWatchdog:
    """Per-test deadline that stops soffice on expiry so the runner can recycle and continue."""

    _qual: str
    seconds: float
    _lock: threading.Lock
    _done: threading.Event
    _fired: bool
    _disarmed: bool
    _killed: bool
    _job: Any

    def __init__(self, qual: str, seconds: float) -> None:
        self._qual = qual
        self.seconds = seconds
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._fired = False
        self._disarmed = False
        self._killed = False
        try:
            import faulthandler

            faulthandler.enable(file=sys.stderr, all_threads=True)
            faulthandler.dump_traceback_later(
                seconds + _NATIVE_TEST_KILL_GRACE_SEC,
                repeat=False,
                exit=True,
                file=sys.stderr,
            )
        except Exception:
            log.debug("native test watchdog arm failed", exc_info=True)
        self._job = run_in_background(self._watch, name="native-test-watchdog", dedicated=True)

    def _watch(self) -> None:
        if self._done.wait(self.seconds):
            return
        with self._lock:
            if self._disarmed:
                return
            self._fired = True
        proc = _office.soffice_proc
        if proc is not None:
            _progress("TIMEOUT %s after %ss: stopping soffice" % (self._qual, self.seconds))
        else:
            _progress(
                "TIMEOUT %s after %ss: soffice not managed by this runner; no kill"
                % (self._qual, self.seconds)
            )
        try:
            import faulthandler

            err_file = sys.__stderr__
            if err_file is not None:
                faulthandler.dump_traceback(file=err_file, all_threads=True)
        except Exception:
            log.debug("native test watchdog traceback dump failed", exc_info=True)
        if proc is not None:
            self._killed = True
            kill_process_tree(proc)

    @property
    def killed(self) -> bool:
        return self._killed

    def timeout_message(self) -> str:
        if self._killed:
            return f"Timeout ({self.seconds}s): soffice stopped; office recycled"
        return f"Timeout ({self.seconds}s): soffice not managed by this runner; no kill"

    def disarm(self) -> bool:
        """Stop the watchdog and return True when it fired (test timed out)."""
        with self._lock:
            self._disarmed = True
            fired = self._fired
        self._done.set()
        self._job.join()
        try:
            import faulthandler

            faulthandler.cancel_dump_traceback_later()
        except Exception:
            log.debug("native test watchdog cancel failed", exc_info=True)
        return fired


def _arm_native_test_watchdog(qual: str, min_timeout_sec: int | None = None) -> _NativeTestWatchdog:
    """Arm a per-test watchdog that stops soffice on expiry."""
    return _NativeTestWatchdog(qual, _native_test_timeout_sec(min_timeout_sec))


def _tasklist_soffice_rows() -> list[tuple[str, str]]:
    """Return ``(image_name_lower, pid)`` pairs for running soffice processes.

    ``pgrep`` is absent on GHA windows-latest (33699746211 printed
    ``soffice.bin=-`` while leftover dump still had soffice.exe / soffice.bin).
    """
    try:
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            timeout=2,
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []
    rows: list[tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) < 2:
            continue
        image = parts[0].strip().strip('"').lower()
        if image not in ("soffice.bin", "soffice.exe"):
            continue
        pid = parts[1].strip().strip('"')
        if pid.isdigit():
            rows.append((image, pid))
    return rows


def _soffice_pids_win32() -> str:
    """Parse ``tasklist`` CSV. ``pgrep`` is absent on GHA windows-latest."""
    return ",".join(dict.fromkeys(pid for _image, pid in _tasklist_soffice_rows())) or "-"


def _soffice_pids() -> str:
    """Best-effort soffice PIDs for correlating aborts with this run.

    Linux uses ``soffice.bin``; macOS Homebrew/app bundles name the process
    ``soffice``. ``pgrep -x soffice.bin`` on Darwin is why CI 33453203864
    printed ``soffice.bin=-`` while ``lo-kill`` still found PID 18456.
    Windows GHA has no ``pgrep`` — use ``tasklist``.
    """
    if sys.platform == "win32":
        return _soffice_pids_win32()

    # When this runner launched soffice (start_new_session=True), scope pgrep
    # to that process group so sibling parallel workers do not flip pids_changed.
    proc = _office.soffice_proc
    group_args = ["-g", str(proc.pid)] if proc is not None else []
    pids: list[str] = []
    for name in ("soffice.bin", "soffice"):
        try:
            out = subprocess.check_output(
                ["pgrep", *group_args, "-x", name],
                timeout=2,
                text=True,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            log.debug("soffice pid probe %s failed", name, exc_info=True)
            continue
        pids.extend(token for token in out.split() if token)
    return ",".join(dict.fromkeys(pids)) or "-"


def _win32_process_resources(pid: int) -> _ProcessResources:
    """Read GDI/USER counts, handle count, and private bytes for a Win32 PID."""
    if sys.platform != "win32":
        raise OSError("Win32 only")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ProcessMemoryCountersEx),
        wintypes.DWORD,
    ]
    kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessHandleCount.restype = wintypes.BOOL
    user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    user32.GetGuiResources.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    # PROCESS_QUERY_INFORMATION (0x0400) | PROCESS_VM_READ (0x0010)
    handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(_ProcessMemoryCountersEx)
        if not kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        handles = wintypes.DWORD(0)
        if not kernel32.GetProcessHandleCount(handle, ctypes.byref(handles)):
            raise ctypes.WinError(ctypes.get_last_error())
        # GetGuiResources flags: 0=GDI, 2=GDI peak, 1=USER, 4=USER peak.
        gdi = user32.GetGuiResources(handle, 0)
        gdi_peak = user32.GetGuiResources(handle, 2)
        user = user32.GetGuiResources(handle, 1)
        user_peak = user32.GetGuiResources(handle, 4)
        return _ProcessResources(
            gdi=int(gdi),
            gdi_peak=int(gdi_peak),
            user=int(user),
            user_peak=int(user_peak),
            handles=int(handles.value),
            private_mb=int(counters.PrivateUsage) // (1024 * 1024),
        )
    finally:
        kernel32.CloseHandle(handle)


def _soffice_resources_note() -> str:
    """Format per-process Win32 resource usage for running ``soffice.bin`` processes."""
    rows = [(image, pid) for image, pid in _tasklist_soffice_rows() if image == "soffice.bin"]
    if not rows:
        return "soffice.bin=-"
    parts: list[str] = []
    for _image, pid_str in rows:
        try:
            r = _win32_process_resources(int(pid_str))
            parts.append(
                "pid=%s gdi=%d/%d user=%d/%d handles=%d private_mb=%d"
                % (pid_str, r.gdi, r.gdi_peak, r.user, r.user_peak, r.handles, r.private_mb)
            )
        except OSError as exc:
            parts.append("pid=%s error=%s" % (pid_str, exc))
    return " ".join(parts)


def _windows_crash_event_lines(max_events: int = 5) -> list[str]:
    """Query recent Windows Application EventID 1000 entries mentioning soffice."""
    try:
        out = subprocess.check_output(
            [
                "wevtutil",
                "qe",
                "Application",
                "/q:*[System[(EventID=1000)]]",
                "/c:%d" % max_events,
                "/rd:true",
                "/f:text",
            ],
            timeout=10,
            text=True,
            errors="replace",
            stderr=subprocess.STDOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ["unavailable: %s" % exc]
    lines: list[str] = []
    for block in out.split("Event[")[1:]:
        text = "Event[" + block
        if "soffice" not in text.lower():
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                lines.append(stripped)
    return lines


def _format_exit_code(code: int | None, missing: str = "-") -> str:
    """Format an exit code, appending unsigned hex for large Windows status codes."""
    if code is None:
        return missing
    if code <= 255:
        return str(code)
    return "%d (0x%08X)" % (code, code & 0xFFFFFFFF)


def _report_office_exit() -> None:
    """Wait briefly for the dead office launcher and report its exit code and crash events.

    On Windows, ``desktop/win32/source/loader.cxx:officeloader_impl`` forwards
    ``GetExitCodeProcess`` from ``soffice.bin`` as ``soffice.exe``'s exit code:
    255 when ``sal/osl/w32/signal.cxx:signalHandlerFunction`` selects
    ``osl_Signal_ActKillApp``, raw NTSTATUS (e.g. ``0xC0000005``) when it
    passes the exception on, ``0x40000015`` (expected, unconfirmed) from
    ``vcl/source/app/salplug.cxx:SalAbort`` (``RaiseException`` + ``FatalAppExitW``),
    or ``0`` (clean exit, or ``SalAbort``'s ``RaiseException(0)`` when sal returns
    ``EXCEPTION_EXECUTE_HANDLER`` — check the crash-event lines).
    """
    proc = _office.soffice_proc
    if proc is None:
        return
    try:
        code: int | None = proc.wait(timeout=_OFFICE_EXIT_WAIT_SEC)
    except subprocess.TimeoutExpired:
        code = None
    _progress(
        "OFFICE EXIT soffice_exit=%s pids=%s"
        % (_format_exit_code(code, "running"), _soffice_pids())
    )
    if sys.platform == "win32":
        for line in _windows_crash_event_lines():
            _progress("OFFICE CRASH EVENT | %s" % line)


def _fail_reason(exc: BaseException) -> str:
    """One-line FAIL reason for GHA. suite_log JSON is lost if a later test hangs."""
    text = "%s: %s" % (type(exc).__name__, exc)
    text = text.replace("\n", " ")
    if len(text) > 400:
        return text[:397] + "..."
    return text


# Named Draw pairs for ``--pair`` / ``make test-uno-soak PAIR=…`` (same office).
_SOAK_PAIRS: Dict[str, List[str]] = {
    "tree-math": ["test_get_draw_tree", "test_insert_math_draw"],
    "dup-move": [
        "test_duplicate_slide_copies_shapes",
        "test_duplicate_rename_move_slide",
    ],
}


def _drain_soffice_stderr(stream: Any) -> None:
    try:
        for line in stream:
            _office.note_stderr_line(line, echo=True)
    except Exception:
        log.debug("soffice stderr drain failed", exc_info=True)
    finally:
        try:
            stream.close()
        except Exception:
            log.debug("soffice stderr drain close failed", exc_info=True)


class _StderrMarkerTee:
    """Wrap ``sys.stderr`` during a TEST call so in-process SalAbort text is flagged."""

    _inner: Any

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def write(self, data: Any) -> int:
        if isinstance(data, bytes):
            text = data.decode("utf-8", "replace")
        else:
            text = data if isinstance(data, str) else str(data)
        if text and _APPLICATION_ERROR_MARKER in text:
            _office.note_stderr_line(text, echo=False)
        return self._inner.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def collect_post_test_death(ctx: Any = None) -> str | None:
    """Fail-closed reason if the office aborted during this TEST, else None.

    QA: killer printed Unspecified Application Error and still returned OK;
    the next open saw Binary URP already disposed. getServiceManager can lag
    SalAbort. Treat the stderr marker or a child exit as URP death.
    """
    app_err = _office.consume_application_error()
    exit_code = _office.soffice_exit_code()
    bridge = probe_uno_bridge(ctx)
    if not app_err and exit_code is None and bridge != "disposed":
        return None
    pids = _soffice_pids()
    crumb = format_lifecycle_breadcrumb()
    tail = _office.office_stderr_tail()
    tail_note = ""
    if tail:
        tail_note = " stderr_tail=%s" % " | ".join(tail[-5:])
    if app_err:
        return (
            "Binary URP bridge disposed during call; Unspecified Application Error "
            "on office stderr (VCL SalAbort) soffice_exit=%s pids=%s bridge=%s %s%s"
            % (
                _format_exit_code(exit_code),
                pids,
                bridge,
                crumb,
                tail_note,
            )
        )
    if exit_code is not None:
        return (
            "Binary URP bridge disposed during call; soffice exited %s during TEST "
            "pids=%s bridge=%s %s%s"
            % (_format_exit_code(exit_code), pids, bridge, crumb, tail_note)
        )
    return (
        "Binary URP bridge disposed during call; office dead after "
        "TEST returned (teardown likely killed URP) %s"
        % crumb
    )


def probe_uno_bridge(ctx: Any = None) -> str:
    """Cheap URP liveness: ``alive``, ``disposed``, ``no_probe``, or ``error:Type``.

    Uses ``ctx.getServiceManager()`` only (same check as ``run_all_tests`` makes before each suite).
    Unit-test ctx objects without that method are ``no_probe`` — not a fail.
    """
    if ctx is None:
        return "no_probe"
    getter = getattr(ctx, "getServiceManager", None)
    if not callable(getter):
        return "no_probe"
    try:
        getter()
    except Exception as exc:
        if _is_uno_bridge_disposed(exc):
            return "disposed"
        return "error:%s" % type(exc).__name__
    return "alive"


def record_test_start(qual: str, ctx: Any = None) -> None:
    """Remember the test about to run, soffice PIDs, and a cheap bridge probe."""
    _office.lc.current_qual = qual
    _office.lc.current_start_pids = _office.lc.last_end_pids or _soffice_pids()
    _office.lc.current_start_mono = time.monotonic()
    _office.lc.current_bridge = probe_uno_bridge(ctx)


def record_test_end(qual: str, result: str) -> None:
    """Promote the current test to 'previous' after TEST end (OK / FAIL / SKIP)."""
    _office.lc.last_qual = qual
    _office.lc.last_result = result
    _office.lc.last_end_pids = _office.lc.current_start_pids or _soffice_pids()
    _office.lc.last_end_mono = time.monotonic()
    if result == "OK":
        _office.lc.last_ok_qual = qual
    _office.lc.current_qual = ""
    _office.lc.current_start_pids = ""
    _office.lc.current_start_mono = 0.0
    _office.lc.current_bridge = ""


def format_lifecycle_breadcrumb() -> str:
    """One line naming the previous TEST end, last OK, current test, PIDs, bridge.

    Intermittent URP ``DisposedException`` on ``loadComponentFromURL`` usually
    names the *victim* (next ``@with_native_doc`` open). This string names the
    last test that finished — the likely killer — plus last successful TEST end,
    elapsed ms since that end, whether soffice PIDs changed, and a cheap
    getServiceManager probe.
    """
    prev = _office.lc.last_qual or "-"
    prev_result = _office.lc.last_result or "-"
    prev_pids = _office.lc.last_end_pids or "-"
    last_ok = _office.lc.last_ok_qual or "-"
    current = _office.lc.current_qual or "-"
    start_pids = _office.lc.current_start_pids or "-"
    now_pids = _soffice_pids()
    dt_ms = "-"
    if _office.lc.last_end_mono and _office.lc.current_start_mono:
        dt_ms = str(int(round((_office.lc.current_start_mono - _office.lc.last_end_mono) * 1000)))
    pids_changed = "0"
    if start_pids not in ("", "-") and now_pids != start_pids:
        pids_changed = "1"
    elif prev_pids not in ("", "-") and now_pids != prev_pids:
        pids_changed = "1"
    bridge = _office.lc.current_bridge or "no_probe"
    return (
        "previous=%s result=%s end_pids=%s last_ok=%s dt_ms=%s "
        "current=%s start_pids=%s now_pids=%s pids_changed=%s bridge=%s"
        % (
            prev,
            prev_result,
            prev_pids,
            last_ok,
            dt_ms,
            current,
            start_pids,
            now_pids,
            pids_changed,
            bridge,
        )
    )


def expand_soak_pair(name: str) -> List[str]:
    """Return ``test_*`` names for a Draw soak pair alias, or empty if unknown."""
    return list(_SOAK_PAIRS.get(str(name).strip().lower(), ()))


def _fail_reason_with_lifecycle(exc: BaseException) -> str:
    """FAIL reason plus previous-test breadcrumb (never truncated off the crumb)."""
    return "%s | %s" % (_fail_reason(exc), format_lifecycle_breadcrumb())


def _is_case_id(token: str) -> bool:
    """True for packet case ids like ``f3a``, ``b1a``, ``e9`` (not a lone packet letter)."""
    if len(token) < 2 or not token[0].isalpha():
        return False
    i = 1
    if not token[1].isdigit():
        return False
    while i < len(token) and token[i].isdigit():
        i += 1
    if i == len(token):
        return True
    return i == len(token) - 1 and token[i].isalpha()


def _parse_dotted_selector(token: str) -> tuple[str, list[str]] | None:
    """Parse tests/dir/test_foo.func1,func2 or tests/dir/test_foo.py.func1,func2.

    Returns (file path with .py, function names), or None for a whole-file
    ``*.py`` path or an older packet/name filter.
    """
    tok = token.replace("\\", "/")
    if ".py." in tok:
        left, right = tok.split(".py.", 1)
        funcs = [part for part in right.split(",") if part]
        if not left or not funcs:
            return None
        return f"{left}.py", funcs
    if tok.endswith(".py"):
        return None
    if "/" in tok:
        dir_part, base = tok.rsplit("/", 1)
    else:
        dir_part, base = "", tok
    if "." not in base:
        return None
    stem, rest = base.split(".", 1)
    funcs = [part for part in rest.split(",") if part]
    if not stem or not funcs:
        return None
    path = f"{dir_part}/{stem}.py" if dir_part else f"{stem}.py"
    return path, funcs


def _paths_refer_to_same_uno_file(full_path: str, file_token: str) -> bool:
    """True if file_token (a *.py path or basename) names full_path."""
    norm = os.path.normpath(full_path.replace("\\", "/")).replace("\\", "/")
    tok = os.path.normpath(file_token.replace("\\", "/")).replace("\\", "/")
    if not tok.endswith(".py"):
        return False
    if os.path.basename(norm) != os.path.basename(tok):
        return False
    if os.path.isabs(tok):
        return os.path.normcase(norm) == os.path.normcase(tok)
    if "/" not in tok:
        return True
    return norm.endswith("/" + tok) or norm.endswith(tok)


def _dotted_functions_for(full_path: str, filters: Sequence[str]) -> list[str] | None:
    """Function names from dotted selectors that target full_path, else None."""
    if not full_path:
        return None
    names: list[str] = []
    found = False
    for token in filters:
        parsed = _parse_dotted_selector(token)
        if parsed is None:
            continue
        file_tok, funcs = parsed
        if _paths_refer_to_same_uno_file(full_path, file_tok):
            found = True
            names.extend(funcs)
    if not found:
        return None
    return names


def _tests_named(basename: str, candidates: Sequence[str]) -> list[str]:
    """Return candidate paths whose basename equals *basename*."""
    return [path for path in candidates if os.path.basename(path) == basename]


def _bare_name_error(basename: str, hits: Sequence[str], repo_root: str) -> str:
    """Error for a bare test_foo.py / test_foo.func selector under tests/."""
    if not hits:
        return f"no test file named {basename} under tests/"
    listed = "\n".join(
        f"  {os.path.relpath(path, repo_root)}" for path in sorted(hits)
    )
    return f"{basename} matches more than one file; pass a path:\n{listed}"


def _expand_bare_test_filters(
    filters: Sequence[str],
    candidates: Sequence[str],
    repo_root: str,
) -> tuple[list[str], str | None]:
    """Resolve bare test_foo, test_foo.py, and test_foo.func1,func2 under tests/.

    Path selectors are left unchanged. A bare stem with no matching file is
    left unchanged so older function-name filters still work. 2+ file hits
    always return an error asking for a path.
    """
    expanded: list[str] = []
    for token in filters:
        parsed = _parse_dotted_selector(token)
        if parsed is not None:
            file_tok, funcs = parsed
            norm_tok = file_tok.replace("\\", "/")
            if "/" in norm_tok or os.path.isabs(file_tok):
                expanded.append(token)
                continue
            hits = _tests_named(os.path.basename(file_tok), candidates)
            if len(hits) != 1:
                return [], _bare_name_error(os.path.basename(file_tok), hits, repo_root)
            hit = hits[0]
            stem = hit[:-3] if hit.endswith(".py") else hit
            expanded.append(f"{stem}.{','.join(funcs)}")
            continue
        tok = token.replace("\\", "/")
        if tok.endswith(".py") and "/" not in tok and not os.path.isabs(token):
            hits = _tests_named(os.path.basename(tok), candidates)
            if len(hits) != 1:
                return [], _bare_name_error(os.path.basename(tok), hits, repo_root)
            expanded.append(hits[0])
            continue
        if "/" not in tok and "." not in tok:
            hits = _tests_named(f"{tok}.py", candidates)
            if len(hits) > 1:
                return [], _bare_name_error(f"{tok}.py", hits, repo_root)
            if len(hits) == 1:
                expanded.append(hits[0])
                continue
        expanded.append(token)
    return expanded, None


def _test_function_filters(filters: Sequence[str]) -> list[str]:
    """Return CLI tokens that select tests (packet letter, case id, or ``test_*``).

    Skips path / ``*_uno`` module tokens. Packet letters are single A–Z;
    case ids are ``f3a`` / ``e9`` / ``r1``-style; full names start with ``test_``.
    """
    names: list[str] = []
    for token in filters:
        if _parse_dotted_selector(token) is not None:
            continue
        if "/" in token or "\\" in token or token.endswith(".py"):
            continue
        if token.endswith("_uno"):
            continue
        if token.startswith("test_"):
            names.append(token)
        elif len(token) == 1 and token.isalpha():
            names.append(token)
        elif _is_case_id(token.lower()):
            names.append(token)
    return names


def _function_name_matches(name: str, filters: Sequence[str]) -> bool:
    """True if ``name`` matches any packet letter, case id, or ``test_*`` filter.

    Packet ``F`` matches ``test_f18_…`` / ``test_f3a_…`` but not ``test_foo``.
    Case ``f1`` matches ``test_f1_…`` but not ``test_f10_…``.
    Full ``test_*`` tokens match exact name or a prefix ending at ``_``.
    """
    for token in filters:
        t = token.strip()
        if not t:
            continue
        if len(t) == 1 and t.isalpha():
            prefix = f"test_{t.lower()}"
            if name.startswith(prefix) and len(name) > len(prefix) and name[len(prefix)].isdigit():
                return True
            continue
        if t.startswith("test_"):
            if name == t:
                return True
            if name.startswith(t) and len(name) > len(t) and name[len(t)] == "_":
                return True
            continue
        low = t.lower()
        if _is_case_id(low):
            if name == f"test_{low}" or name.startswith(f"test_{low}_"):
                return True
    return False


def _test_def_names(full_path: str) -> list[str]:
    """Return ``def test_*`` names found in *full_path*, or [] if unreadable."""
    try:
        source = Path(full_path).read_text(encoding="utf-8")
    except OSError:
        return []
    return re.findall(r"(?m)^\s*def (test_\w*)", source)


def _module_matches_filters(full_path: str, filters: Sequence[str]) -> bool:
    """True if this UNO file should load given CLI filters (path or test selector)."""
    if not filters:
        return True
    if any(
        (parsed := _parse_dotted_selector(token)) is not None
        and _paths_refer_to_same_uno_file(full_path, parsed[0])
        for token in filters
    ):
        return True
    func_filters = _test_function_filters(filters)
    path_filters = [f for f in filters if f not in func_filters]
    norm_full_path = full_path.replace("\\", "/")
    if any(token.replace("\\", "/") in norm_full_path for token in path_filters):
        return True
    if not func_filters:
        return False
    return any(_function_name_matches(def_name, func_filters) for def_name in _test_def_names(full_path))


def _unmatched_filter_error(
    filters: Sequence[str], candidates: Sequence[str]
) -> str | None:
    """Return an error when any filter token matches no suite or test in *candidates*.

    Every token is checked so a typo beside a matching selector fails instead
    of reading as a pass. Takes the full discovered set, because a matching
    suite or test may belong to another shard.
    """
    func_filters = set(_test_function_filters(filters))
    defs_cache: dict[str, list[str]] = {}

    def defs_for(path: str) -> list[str]:
        if path not in defs_cache:
            defs_cache[path] = _test_def_names(path)
        return defs_cache[path]

    unmatched_paths: list[str] = []
    unmatched_funcs: list[str] = []
    for token in filters:
        parsed = _parse_dotted_selector(token)
        if parsed is not None:
            file_tok, funcs = parsed
            matching_paths = [
                path for path in candidates if _paths_refer_to_same_uno_file(path, file_tok)
            ]
            if not matching_paths:
                unmatched_paths.append(token)
                continue
            defined = {name for path in matching_paths for name in defs_for(path)}
            stem = file_tok[:-3]
            unmatched_funcs.extend(f"{stem}.{fn}" for fn in funcs if fn not in defined)
            continue
        if token in func_filters:
            if not any(
                _function_name_matches(def_name, [token])
                for path in candidates
                for def_name in defs_for(path)
            ):
                unmatched_funcs.append(token)
            continue
        norm_tok = token.replace("\\", "/")
        if not any(norm_tok in path.replace("\\", "/") for path in candidates):
            unmatched_paths.append(token)

    parts: list[str] = []
    if unmatched_paths:
        parts.append(
            "No native test suites matched path filter(s) %r "
            "(to run one test, use path/test_file.test_name)" % (unmatched_paths,)
        )
    if unmatched_funcs:
        parts.append("No native tests matched filter(s) %r" % (unmatched_funcs,))
    return "; ".join(parts) if parts else None


# Only these modules run under ``--user-profile`` (and they are skipped otherwise).
_USER_PROFILE_ONLY_UNO = frozenset(
    {
        "test_mock_llm_sidebar_uno.py",
        "test_mock_llm_peer_sidebar_uno.py",
        "test_sidebar_clicks_uno.py",
    }
)

# User-profile modules that run only when a CLI filter explicitly names the file,
# so plain ``make test-mock-sidebar`` keeps running the fixed mock-sidebar suites.
_NAMED_ONLY_USER_PROFILE_UNO = frozenset({"test_sidebar_clicks_uno.py"})

# Product-video scenes (make demo-video). Never load under make test / test-uno /
# test-mock-sidebar: setup raises SkipTest without WRITERAGENT_DEMO=1, and the
# Demo UNO modules skip without WRITERAGENT_DEMO=1—that skip must not count as failure.
_DEMO_ONLY_UNO = frozenset({"test_demo_video_uno.py"})

# Directories or single ``test_*_uno.py`` files whose suites run only in the
# nightly workflow (``--tier nightly``) and are skipped in PR CI (``--tier pr``).
# List directories so newly added suites in them become nightly-only automatically;
# list a single file here once every test in it has moved to nightly. A single slow
# test is marked where it is defined: ``@native_test(nightly=True)``.
NIGHTLY_UNO_PATHS = frozenset(
    {
        "tests/calc/python/test_formula_edit_uno.py",
        "tests/calc/test_spreadsheet_import_corpus_uno.py",
        "tests/edit_checks",
    }
)

_NIGHTLY_MARK_RE = re.compile(r"\bnightly\s*=")


def is_nightly_uno_file(rel_path: str) -> bool:
    """True if every suite test in *rel_path* belongs to the nightly tier."""
    return any(rel_path == p or rel_path.startswith(p + "/") for p in NIGHTLY_UNO_PATHS)


def _suite_rel_path(suite_name: str) -> str:
    return f"tests/{suite_name.replace('.', '/')}.py"


UNO_TIERS = ("all", "pr", "nightly")


def resolve_uno_tier(cli_tier: str | None, default: str, parser: argparse.ArgumentParser) -> str:
    """Resolve the UNO tier from ``--tier``, ``WRITERAGENT_UNO_TIER``, or *default*."""
    if cli_tier is not None:
        return cli_tier
    # Callers that run through uno-probe.sh cannot pass --tier on the CLI;
    # honor WRITERAGENT_UNO_TIER when --tier is omitted.
    raw = os.environ.get("WRITERAGENT_UNO_TIER", "").strip()
    if not raw:
        return default
    if raw not in UNO_TIERS:
        parser.error(f"invalid WRITERAGENT_UNO_TIER {raw!r} (expected {', '.join(UNO_TIERS)})")
    return raw


def uno_file_in_tier(repo_root: str, rel_path: str, tier: str) -> bool:
    """True if *rel_path* has work to run in *tier* (``all`` / ``pr`` / ``nightly``)."""
    if tier == "all":
        return True
    if is_nightly_uno_file(rel_path):
        return tier == "nightly"
    if tier == "pr":
        return True
    return bool(_NIGHTLY_MARK_RE.search(Path(repo_root, rel_path).read_text(encoding="utf-8")))


def _select_tier_tests(test_funcs: Sequence[Any], rel_path: str, tier: str) -> list[Any]:
    """Tests of *rel_path* that run in *tier* (``pr`` / ``nightly``).

    Discovery has already dropped files outside the tier (``uno_file_in_tier``),
    so only a file with single nightly tests is split here.
    """
    if is_nightly_uno_file(rel_path):
        return list(test_funcs)
    return [tf for tf in test_funcs if getattr(tf, "_nightly", False) == (tier == "nightly")]


# uno-probe.sh copies throwaway probes into tests/_wa_probe_<tag>/ during a run
# and refuses to run them directly (uno-probe.sh:71-72). Shared with
# scripts/test_incremental.py so neither test-bot nor full-suite discovery sweeps
# up a sibling probe's temporary copy unless a CLI filter explicitly names it.
PROBE_DIR_PREFIX = "_wa_probe_"


def _select_shard_paths(rel_paths: list[str], shard: int) -> list[str]:
    """Return the subset of *rel_paths* assigned to 1-based *shard*.

    Packs the full discovered set first so ``--shard N --tier pr`` assigns
    the same files regardless of later name filters.
    """
    if not shard or not rel_paths:
        return rel_paths
    shard_of = _uno_shards_for(rel_paths)
    return [path for path in rel_paths if shard_of[path] == shard]


def _filter_names_uno_file(filters: Sequence[str], filename: str) -> bool:
    """True when a CLI filter explicitly names *filename* or its stem."""
    stem = Path(filename).stem
    return any(stem in token for token in filters)


def discover_uno_files(
    repo_root: str | Path,
    *,
    use_user_profile: bool = False,
    tier: str = "all",
    filters: Sequence[str] = (),
    shard: int = 0,
) -> list[str]:
    """Return sorted repo-relative POSIX paths for discovered ``test_*_uno.py`` suites.

    Applies profile, demo, probe-dir, and *tier* filtering, and optionally
    restricts to *shard* via ``_select_shard_paths`` (``run_all_tests`` applies
    ``_select_shard_paths`` after ``_expand_bare_test_filters`` so bare names
    from other shards still report accurately).
    """
    root_str = str(repo_root)
    tests_root = os.path.join(root_str, "tests")
    if not os.path.isdir(tests_root):
        return []
    has_scripts = os.path.isdir(os.path.join(root_str, "scripts"))
    demo_enabled = os.environ.get("WRITERAGENT_DEMO") == "1"
    rel_paths: list[str] = []
    for walk_root, dirs, files in os.walk(tests_root):
        if walk_root == tests_root:
            if not has_scripts and "scripts" in dirs:
                dirs.remove("scripts")
            # Skip sibling uno-probe.sh throwaway copies unless explicitly targeted by filter.
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(PROBE_DIR_PREFIX)
                or any(d in token.replace("\\", "/") for token in filters)
            ]
        for filename in files:
            if not (filename.startswith("test_") and filename.endswith("_uno.py")):
                continue
            # Demo scenes drive the user's real profile, so they are user-profile-only too.
            user_only = filename in _USER_PROFILE_ONLY_UNO or filename in _DEMO_ONLY_UNO
            if user_only != use_user_profile:
                continue
            # Demo scenes only via make demo-video (WRITERAGENT_DEMO=1).
            if filename in _DEMO_ONLY_UNO and not demo_enabled:
                continue
            if filename in _NAMED_ONLY_USER_PROFILE_UNO and not _filter_names_uno_file(filters, filename):
                continue
            full_path = os.path.join(walk_root, filename)
            rel_path = os.path.relpath(full_path, root_str).replace(os.sep, "/")
            if not uno_file_in_tier(root_str, rel_path, tier):
                continue
            rel_paths.append(rel_path)
    return sorted(_select_shard_paths(rel_paths, shard))


def _parse_cli_args(argv: Sequence[str]) -> list[str]:
    """Split runner flags from suite filters.

    Mirror ``--user-profile`` into ``WRITERAGENT_UNO_USER_PROFILE`` as well.

    ``--repeat N`` (or ``WRITERAGENT_UNO_SOAK``) re-runs selected suites in the
    same soffice process to stress native-doc open/close. ``--pair tree-math``
    / ``dup-move`` expands to the two Draw tests that historically sandwich a
    URP death. See ``docs/framework/uno-test-lifecycle.md``.
    """
    _office.options.soak_repeat = 1
    _office.options.exact_function_names = []
    _office.options.show_window = False
    _office.options.use_user_profile = False
    _office.options.tier = "all"

    parser = argparse.ArgumentParser(prog="plugin.testing_runner", allow_abbrev=False)
    parser.add_argument("--visible", "--show-window", action="store_true", dest="show_window")
    parser.add_argument("--user-profile", action="store_true")
    parser.add_argument("--repeat", type=int, default=None)
    parser.add_argument("--pair", default=None)
    parser.add_argument("--shard", type=int, choices=range(1, UNO_SHARD_COUNT + 1), default=0)
    parser.add_argument("--tier", choices=UNO_TIERS, default=None)
    known, filters = parser.parse_known_args(list(argv))
    _office.options.shard = known.shard
    _office.options.tier = resolve_uno_tier(known.tier, "all", parser)

    if known.show_window:
        _office.options.show_window = True
    if known.user_profile:
        _office.options.use_user_profile = True
        _office.options.show_window = True
        os.environ["WRITERAGENT_UNO_USER_PROFILE"] = "1"
    if known.repeat is not None:
        _office.options.soak_repeat = max(1, known.repeat)
    else:
        raw = os.environ.get("WRITERAGENT_UNO_SOAK")
        if raw:
            try:
                _office.options.soak_repeat = max(1, int(raw))
            except ValueError:
                pass
    if known.pair is not None:
        names = expand_soak_pair(known.pair)
        if names:
            filters.extend(names)
            _office.options.exact_function_names = list(names)
        else:
            filters.append(str(known.pair))
    if os.environ.get("WRITERAGENT_UNO_USER_PROFILE") == "1":
        _office.options.use_user_profile = True
        _office.options.show_window = True
    # UNO runs use a throwaway profile but inherit the real D-Bus session; disable
    # the OS keystore so tests do not write keys into the developer's login keyring.
    if not _office.options.use_user_profile:
        os.environ.setdefault("WRITERAGENT_KEYSTORE", "0")
    return filters


def on_github_actions() -> bool:
    """True inside GitHub Actions (``GITHUB_ACTIONS=true``)."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def throwaway_writeragent_json() -> Path | None:
    """``user/config/writeragent.json`` under the headless throwaway profile, if any.

    Matches the UserInstallation created by ``_soffice_bootstrap_command`` so
    soffice ``get_config`` and the URP client read the same config file.
    """
    if _office.throwaway_profile_dir is None:
        return None
    return _office.throwaway_profile_dir / "user" / "config" / "writeragent.json"


def worktree_root() -> Path | None:
    """Return the repo root when running inside a linked git worktree, else None."""
    root = Path(__file__).resolve().parents[1]
    # Linked worktrees have a .git file; main checkouts and CI have a .git directory.
    return root if (root / ".git").is_file() else None


def _worktree_uno_packages(tree: Path) -> Path:
    """Build the worktree OXT once per run and return its ``uno_packages`` dir.

    Seeds into ``throwaway_profile_dirs[0] / "worktree-seed"`` so
    ``_remove_throwaway_profiles`` cleans it up with the run; checking
    ``seed.exists()`` assumes a failed build ends the run without retries.
    Uses ``tree/.venv`` because ``build_oxt`` needs PyYAML and polib, which
    LibreOffice's Python lacks.
    """
    seed = _office.throwaway_profile_dirs[0] / "worktree-seed"
    if not seed.exists():
        py = tree / (".venv/Scripts/python.exe" if sys.platform.startswith("win") else ".venv/bin/python")
        child_env, _removed = _child_env_without_runner_python()
        proc = subprocess.run(
            [str(py), str(tree / "scripts" / "lo_profile.py"), "seed-tree", "--tree", str(tree), "--profile", str(seed)],
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            # Never fall back to the user OXT: soffice would run code that is not the branch.
            output = (proc.stdout + proc.stderr).strip()
            raise RuntimeError("building the worktree extension failed (%s):\n%s" % (tree, output))
        _progress("BOOTSTRAP extension built from %s" % tree)
    return seed / "user" / "uno_packages"


def _seed_throwaway_profile(profile_dir: Path) -> None:
    """Seed a throwaway profile's ``user/uno_packages`` and ``writeragent.json``.

    In a linked git worktree, builds a fresh OXT from the files on disk
    (uncommitted and untracked included) once per run and seeds from that;
    otherwise copies the user-level installed OXT.
    ``-env:UserInstallation=<tmp>`` does not inherit ``unopkg add`` on the real
    profile, so copying ``user/uno_packages`` is what registers the components.
    """
    tree = worktree_root()
    if tree is not None:
        root = _worktree_uno_packages(tree)
    else:
        root = _libreoffice_user_lock_path().parent / "user" / "uno_packages"
        packages = root / "cache" / "uno_packages"
        found = False
        if packages.is_dir():
            try:
                for child in packages.iterdir():
                    if child.name.endswith(".tmp_") and (child / "WriterAgent.oxt").exists():
                        found = True
                        break
            except OSError:
                pass
        if not found:
            _progress_verbose(
                "BOOTSTRAP throwaway seed skip — no user-level WriterAgent.oxt under %s "
                "(user unopkg is invisible to throwaway UserInstallation; "
                "sheet =PY() will be #NAME? 504/525) GITHUB_ACTIONS=%s"
                % (root, on_github_actions())
            )
            if on_github_actions():
                raise RuntimeError(
                    "GitHub Actions must seed the UNO throwaway profile from the "
                    "user-level WriterAgent install (make register-built-oxt). "
                    "Missing %s" % root
                )
            return
    dest = profile_dir / "user" / "uno_packages"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(root, dest)
    _progress_verbose(
        "BOOTSTRAP throwaway seeded uno_packages from %s -> %s GITHUB_ACTIONS=%s"
        % (root, dest, on_github_actions())
    )
    # Shared-kernel leftover UNO needs soffice ``get_config`` to see ``shared``
    # on first read (2s mtime cache + Isolated OnNew otherwise). Isolated
    # tests that care must write Isolated after bootstrap.
    # Checkout ``.venv`` as scripting.python_venv_path made leftover Shared look
    # Isolated (x_geo_live undefined) on Linux and macOS. Sheet =PY() is
    # off-main; workers keep the office interpreter via resolve_libreoffice_python.
    cfg = profile_dir / "user" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    seeded: dict[str, str] = {"scripting.python_session_mode": "shared"}
    cfg_path = cfg / "writeragent.json"
    cfg_path.write_text(json.dumps(seeded, indent=2) + "\n", encoding="utf-8")
    _progress_verbose(
        "BOOTSTRAP throwaway writeragent.json session_mode=shared venv=(not set) path=%s"
        % cfg_path
    )


def _soffice_bootstrap_command() -> tuple[list[str], str]:
    """Headless soffice argv. ``argv[0]`` is the executable path, not a shell string.

    Do not pass this to ``officehelper.bootstrap(soffice=...)``: current
    LibreOffice treats ``soffice=`` as one path and ``Popen``s it with no
    shell. Resolve the binary with ``_resolve_soffice_bin`` (macOS keeps
    ``officehelper.py`` in ``Contents/Resources`` and ``soffice`` in
    ``Contents/MacOS``). Windows must find ``soffice.exe``.
    ``--user-profile`` uses ``_user_profile_soffice_argv`` instead.
    """
    soffice = _resolve_soffice_bin()
    profile_dir = Path(tempfile.mkdtemp(prefix="writeragent-lo-test-profile-"))
    # Append before seeding: _worktree_uno_packages stores the seed under
    # throwaway_profile_dirs[0], and a missing user OXT on GitHub Actions raises.
    _office.throwaway_profile_dirs.append(profile_dir)
    _seed_throwaway_profile(profile_dir)
    profile_url = profile_dir.as_uri()
    # Same pipe name shape as officehelper / tools_lo; we own --accept now.
    pipe_name = "uno" + secrets.token_hex(8)
    accept = "pipe,name=%s;urp;" % pipe_name
    return [
        str(soffice),
        "--headless",
        "--nologo",
        "--nodefault",
        "--norestore",
        "--nofirststartwizard",
        "--nocrashreport",
        "-env:UserInstallation=%s" % profile_url,
        "--accept=%s" % accept,
    ], accept


def _child_env_without_runner_python(*, uno_thread_guard: bool | None = None) -> tuple[dict[str, str], list[str]]:
    """Env for a LibreOffice child, plus venv bin dirs removed from PATH."""
    # In-function import: plugin.main._run_test_suite loads this module inside
    # soffice, where scripts/ is not shipped. Release verify puts a staged copy
    # of lo_paths.py on the runner's PYTHONPATH so the import resolves there.
    from scripts.lo_paths import VENV_ENV_KEYS, path_without_venv_bins

    # Inherited checkout/venv Python env makes soffice load mixed plugin sources;
    # URP then reports the bridge disposed (_bootstrap_office).
    env = dict(os.environ)
    for key in VENV_ENV_KEYS:
        env.pop(key, None)
    # Why a venv bin is removed: path_without_venv_bins.
    kept, removed = path_without_venv_bins(env.get("PATH", ""))
    if removed:
        env["PATH"] = kept
    # URP dispatch of WriterAgentDeck runs getRealInterface off the VCL thread.
    # Product ChatPanel hops path init / get_extension_url via main.call.
    # WRITERAGENT_TESTING=1 still inlines that hop, so this child keeps the official
    # opt-out: Dummy-N create would otherwise abort under @main_thread_only.
    if uno_thread_guard is False:
        env["WRITERAGENT_UNO_THREAD_GUARD"] = "0"
    return env, removed


def _progress_stripped_venv_path(removed: list[str]) -> None:
    """One line when this soffice child lost a venv bin directory on PATH."""
    if not removed:
        return
    _progress(
        "BOOTSTRAP stripped venv dir from PATH: %s (system LibreOffice python would fail to import uno)"
        % ", ".join(removed)
    )


def _user_profile_soffice_argv(soffice: Path, accept: str) -> list[str]:
    """Visible Writer on the real user profile. No ``--nodefault`` (officehelper crash).

    ``--norestore`` skips the crash-recovery dialog that otherwise blocks the UNO pipe.
    Tests then show ``WriterAgentDeck`` over UNO (View → Sidebar may be off).
    """
    return [
        str(soffice),
        "--norestore",
        "--nofirststartwizard",
        "--nocrashreport",
        "--nologo",
        "--writer",
        "--accept=%s" % accept,
    ]


def _libreoffice_user_lock_path() -> Path:
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("APPDATA", "")) / "LibreOffice" / "4"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "LibreOffice" / "4"
    else:
        base = Path.home() / ".config" / "libreoffice" / "4"
    return base / ".lock"


def _soffice_bin_running() -> bool:
    return _soffice_pids() != "-"


def _clear_stale_user_profile_ipc() -> None:
    """Drop leftover SingleOfficeIPC pipes and ``.lock`` when soffice is not running.

    A stale UserInstallation ``.lock`` with ``IPCServer=false`` makes the next
    soffice skip ``--accept``, so Packet F cannot connect.
    """
    if _soffice_bin_running():
        return
    lock = _libreoffice_user_lock_path()
    try:
        if lock.is_file():
            lock.unlink()
    except OSError:
        pass
    if not hasattr(os, "getuid"):
        return
    import glob

    tmp = tempfile.gettempdir()
    for path in glob.glob(os.path.join(tmp, "OSL_PIPE_%s_*" % os.getuid())):
        try:
            os.unlink(path)
        except OSError:
            pass


def _unused_tcp_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _resolve_soffice_bin() -> Path:
    _ensure_libreoffice_python_path()
    import officehelper

    name = "soffice.exe" if sys.platform.startswith("win") else "soffice"
    helper_file = officehelper.__file__
    assert helper_file is not None
    next_to_helper = Path(helper_file).resolve().parent / name
    if next_to_helper.exists():
        return next_to_helper
    which = shutil.which(name)
    if which:
        return Path(which)
    for candidate in (
        Path("/usr/lib/libreoffice/program") / name,
        Path("/snap/libreoffice/current/lib/libreoffice/program") / name,
        Path("/Applications/LibreOffice.app/Contents/MacOS") / name,
    ):
        if candidate.exists():
            return candidate
    raise RuntimeError(
        "soffice not found (PATH, officehelper dir, or common install paths)"
    )


def _uno_resolver_for_local_ctx() -> Any:
    import uno

    local = uno.getComponentContext()
    getter = getattr(local, "getServiceManager", None)
    smgr: Any = getter() if callable(getter) else None
    if smgr is None:
        smgr = getattr(local, "ServiceManager", None)
    if smgr is None:
        raise RuntimeError("no ServiceManager on local UNO context")
    return smgr.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local
    )


def _headless_connect_delays() -> tuple[float, ...]:
    """Connect poll budget for headless ``make test-uno``.

    Windows GHA sometimes needs longer than the Linux ~21.5s budget before the
    named pipe accepts (same SHA: connected in ~5s vs miss at ~22s).
    """
    if sys.platform.startswith("win"):
        # ~44.5s — enough for the slow-accept twin of the intermittent flake.
        return (0.5, 1, 1, 2, 2, 3, 5, 8, 10, 12)
    return (0.5, 1, 1, 2, 2, 3, 5, 7)


def _connect_uno_accept(
    proc: Any,
    accept: str,
    *,
    path_label: str,
    delays: tuple[float, ...] = (0.5, 1, 1, 2, 2, 3, 5, 8, 8),
) -> Any:
    """Resolve ``uno:<accept>StarOffice.ComponentContext`` while soffice stays up."""
    # This URP client imports uno lazily; NoConnectException resolves only after that.
    from com.sun.star.connection import NoConnectException

    resolver = _uno_resolver_for_local_ctx()
    url = "uno:%sStarOffice.ComponentContext" % accept
    last_exc: BaseException | None = None
    t0 = time.monotonic()
    n = len(delays)
    for i, delay in enumerate(delays, start=1):
        time.sleep(delay)
        elapsed = time.monotonic() - t0
        code = proc.poll()
        if code is not None:
            raise RuntimeError(
                "%s soffice exited %s before UNO connect (crash recovery or mixed PYTHONPATH?)"
                % (path_label, code)
            )
        try:
            ctx = resolver.resolve(url)
            _progress_verbose(
                "BOOTSTRAP path=%s connected=True attempt=%s/%s elapsed=%.1fs soffice_exit=%s pids=%s"
                % (path_label, i, n, elapsed, proc.poll(), _soffice_pids())
            )
            return ctx
        except NoConnectException as exc:
            last_exc = exc
            _progress_verbose(
                "BOOTSTRAP path=%s attempt=%s/%s elapsed=%.1fs no_connect=%s pids=%s"
                % (path_label, i, n, elapsed, exc, _soffice_pids())
            )
    tail = _office.office_stderr_tail()
    _progress_verbose(
        "BOOTSTRAP path=%s connected=False soffice_exit=%s pids=%s last=%s stderr_tail=%r"
        % (path_label, proc.poll(), _soffice_pids(), last_exc, tail[-30:])
    )
    raise RuntimeError("could not connect to %s soffice: %s" % (path_label, last_exc))


def _spawn_soffice(cmd: list[str], env: dict[str, str]) -> Any:
    proc = subprocess.Popen(
        cmd,
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    _office.soffice_proc = proc
    run_in_background(
        _drain_soffice_stderr, proc.stderr, name="soffice-stderr-drain", dedicated=True
    )
    return proc


def _bootstrap_user_profile_gui() -> Any:
    """Visible soffice like ``make lo-start``: user profile, ``--norestore --writer``, UNO pipe.

    ``officehelper.bootstrap`` always appends ``--nodefault --nologo --accept=pipe``.
    That path opened a window and then crashed (URP disposed). This start matches
    ``scripts/launch-lo-debug.sh`` plus an accept string so tests can attach.
    """
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise RuntimeError("user-profile sidebar tests need DISPLAY (visible Writer)")
    soffice = _resolve_soffice_bin()
    _clear_stale_user_profile_ipc()
    port = _unused_tcp_port()
    accept = "socket,host=127.0.0.1,port=%s;urp;" % port
    cmd = _user_profile_soffice_argv(soffice, accept)
    import officehelper

    child_env, removed_venv = _child_env_without_runner_python(uno_thread_guard=False)
    _progress_stripped_venv_path(removed_venv)
    _progress_verbose(
        "BOOTSTRAP path=user-profile stripped=%s officehelper=%s soffice_cmd=%r"
        % (
            sorted(key for key in os.environ if key not in child_env),
            getattr(officehelper, "__file__", "?"),
            cmd,
        )
    )
    proc = _spawn_soffice(cmd, child_env)
    # GUI + extension OnStartApp is slower than headless.
    return _connect_uno_accept(proc, accept, path_label="user-profile")



def _terminate_bootstrap_soffice() -> None:
    """Best-effort stop of the harness soffice (bootstrap retry, recycle, exit)."""
    proc = _office.soffice_proc
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    # On Linux proc is the oosplash launcher, and killing only that leaves soffice.bin
    # running (desktop/unx/source/start.c). Both are in the group _spawn_soffice created.
    kill_process_tree(proc)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _progress("OFFICE still running after kill pid=%s" % proc.pid)


def _remove_throwaway_profiles() -> None:
    """Stop the headless soffice and delete every profile this run created.

    A ``--user-profile`` run created none, so its office is left alone. Windows
    may keep some files: soffice.bin ends itself just after soffice.exe
    (sal/osl/w32/dllentry.cxx, ParentMonitorThreadProc).
    """
    if not _office.throwaway_profile_dirs:
        return
    _terminate_bootstrap_soffice()
    for profile in _office.throwaway_profile_dirs:
        shutil.rmtree(profile, ignore_errors=True)
    _office.throwaway_profile_dirs.clear()


# Windows: must run on the original soffice, before any suite-end recycle.
_WINDOWS_FIRST_IN_DIR = frozenset({"test_designs_uno.py"})


def _native_suite_sort_key(module_path: str) -> tuple[int, str]:
    """Windows-only order. POSIX returns ``(0, path)`` and stays path-sorted.

    Leftover docs must not sit in front of a later Hidden open. Band 2
    ``test_peer_message_uno.py`` is last. Band 1 is ``test_draw_uno.py``,
    ``test_formulas_uno.py``, and ``test_rich_html_uno.py``.
    ``test_designs_uno.py`` sorts first inside its directory so it runs on
    the original office, before any suite whose teardown asks for a recycle.
    History: ``docs/framework/uno-test-lifecycle.md``.
    """
    name = os.path.basename(module_path)
    if sys.platform != "win32":
        return (0, module_path)
    if name in _WINDOWS_FIRST_IN_DIR:
        # "\0" sorts before every sibling; the path prefix keeps the
        # suite inside its own directory's slot in band 0.
        return (0, module_path[: -len(name)] + "\0" + name)
    if name == "test_peer_message_uno.py":
        return (2, module_path)
    if name in (
        "test_draw_uno.py",
        "test_formulas_uno.py",
        "test_rich_html_uno.py",
    ):
        return (1, module_path)
    return (0, module_path)


def _ensure_writeragent_bind() -> None:
    """Bind WriterAgent finish hooks when tests import ``plugin.app`` without the loader exec."""
    import plugin.app as app

    # Inside LibreOffice, importing plugin.main again would create a second module object.
    if app.is_bound():
        return
    from plugin.main import bind

    bind()


def _rebootstrap_ctx(ctx: Any) -> None:
    """Bind config and the extension to a live UNO context.

    Recycle and the initial run_all_tests bootstrap both do this.
    Each caller keeps its own try/except.
    """
    from plugin.framework.uno_context import set_fallback_ctx
    from plugin.framework.config import init_config, reset_config_for_tests

    set_fallback_ctx(ctx)
    # Each headless office has its own profile, and init_config keeps the first
    # path it resolved; without this reset a client save() after a recycle
    # would not reach the live soffice.
    reset_config_for_tests()
    init_config(ctx)
    _ensure_writeragent_bind()
    if not _office.options.use_user_profile:
        from unittest.mock import patch

        from plugin.app import bootstrap
        from plugin.writer import review_view_attachment
        from tests.harness.vcl_main import run_unguarded_helpers_on_vcl_main
        from tests.testing_utils import reinstall_office_hooks_for_tests

        # The extension installed in the office runs the review view hooks in-process. A second
        # copy here would recount the review toolbar over the pipe after every document change,
        # about a sixth of the time of a Writer test.
        with patch.object(review_view_attachment, "install"):
            bootstrap(ctx=ctx)
        # bootstrap() is one-shot per process, so after _recycle_harness_office clears dead-office
        # listeners, re-install every office-scoped hook against the new office context.
        reinstall_office_hooks_for_tests(ctx)
        run_unguarded_helpers_on_vcl_main(ctx)


def _open_keeper(ctx: Any) -> Any:
    """Hidden Writer so the last closed test doc does not shut down soffice."""
    import uno
    from plugin.framework.uno_context import get_desktop
    from tests.testing_utils import set_harness_keeper_uid

    hidden_prop = uno.createUnoStruct(
        "com.sun.star.beans.PropertyValue",
        Name="Hidden",
        Value=True,
    )
    doc = get_desktop(ctx).loadComponentFromURL(
        "private:factory/swriter", "_blank", 0, (hidden_prop,)
    )
    set_harness_keeper_uid(str(getattr(doc, "RuntimeUID", None) or ""), doc)
    return doc


def _recycle_harness_office(old_ctx: Any, reason: str) -> tuple[Any, Any]:
    """Kill the current soffice and bootstrap a fresh one.

    Do **not** ``close`` leftover docs first — that is the hung path.
    Do **not** mark URP dead unless the new bootstrap fails.
    """
    _progress_verbose("LIFECYCLE recycle office start reason=%s" % reason)
    _terminate_bootstrap_soffice()
    time.sleep(0.5)
    _office.reset_death_signals(clear_proc=True)
    _office.lc.last_end_pids = ""
    from tests.testing_utils import forget_office_documents

    forget_office_documents()
    try:
        new_ctx = _bootstrap_office()
        _rebootstrap_ctx(new_ctx)
        new_keeper = None
        if not _office.options.use_user_profile:
            new_keeper = _open_keeper(new_ctx)
        _progress_verbose(
            "LIFECYCLE recycle office done reason=%s pids=%s"
            % (reason, _soffice_pids())
        )
        return new_ctx, new_keeper
    except Exception as exc:
        _progress(
            "LIFECYCLE recycle office failed reason=%s err=%s:%s"
            % (reason, type(exc).__name__, exc)
        )
        _mark_urp_dead(exc, "recycle office (%s)" % reason)
        return old_ctx, None


def _bootstrap_office() -> Any:
    """Start soffice without the test runner's Python env in the child.

    A checkout ``PYTHONPATH`` makes the extension import mixed sources and
    the URP bridge comes up disposed. Headless uses argv ``Popen``. Do not
    call ``officehelper.bootstrap(soffice=<command string>)``: current
    LibreOffice treats ``soffice=`` as a path only.
    """
    if _office.options.use_user_profile:
        return _bootstrap_user_profile_gui()
    import officehelper

    child_env, removed_venv = _child_env_without_runner_python()
    # Windows GHA: intermittent pipe miss while soffice stays alive — longer
    # budget plus one full restart. Linux keeps the shorter single attempt.
    attempts = 2 if sys.platform.startswith("win") else 1
    for attempt in range(1, attempts + 1):
        cmd, accept = _soffice_bootstrap_command()
        if attempt == 1:
            _progress_stripped_venv_path(removed_venv)
            _progress_verbose(
                "BOOTSTRAP path=headless stripped=%s officehelper=%s soffice_cmd=%r resolved_soffice=%s"
                % (
                    sorted(key for key in os.environ if key not in child_env),
                    getattr(officehelper, "__file__", "?"),
                    cmd,
                    cmd[0],
                )
            )
        else:
            _progress_verbose(
                "BOOTSTRAP path=headless retry=%s/%s after pipe miss; new profile"
                % (attempt, attempts)
            )
        try:
            proc = _spawn_soffice(cmd, child_env)
            ctx = _connect_uno_accept(
                proc,
                accept,
                path_label="headless",
                delays=_headless_connect_delays(),
            )
            _progress_verbose(
                "BOOTSTRAP path=headless returned=%s attempt=%s/%s pids=%s leftover_PYTHONPATH=%s"
                % (
                    ctx is not None,
                    attempt,
                    attempts,
                    _soffice_pids(),
                    os.environ.get("PYTHONPATH"),
                )
            )
            return ctx
        except Exception as exc:
            _progress_verbose(
                "BOOTSTRAP path=headless error=%s:%s attempt=%s/%s pids=%s stderr_tail=%r"
                % (
                    type(exc).__name__,
                    exc,
                    attempt,
                    attempts,
                    _soffice_pids(),
                    _office.office_stderr_tail()[-30:],
                )
            )
            _terminate_bootstrap_soffice()
            if attempt >= attempts:
                raise
            # Brief pause so Windows releases the named pipe / process handles.
            time.sleep(2.0)



def native_test(func: Any = None, *, timeout: int | None = None, nightly: bool = False) -> Any:
    """Decorator to mark a function as a test in the native test runner.

    ``nightly=True`` keeps a slow test out of PR CI and gives it a longer watchdog;
    see "Which tier a test belongs in" in docs/tests/ci-test-tiers.md.

    Note: pytest-based runs will automatically skip/ignore these via a hook
    in conftest.py to keep the 'skipped' count meaningful.
    """
    def _mark(target: Any) -> Any:
        target._is_test = True
        target._nightly = nightly
        if nightly and timeout is None:
            target._timeout_sec = _NIGHTLY_TEST_TIMEOUT_SEC
        elif timeout is not None:
            target._timeout_sec = timeout
        return target

    if func is not None:
        return _mark(func)
    return _mark


def setup(func: Any) -> Any:
    """Decorator to mark a function as the setup routine for a test module."""
    func._is_setup = True
    return func


def teardown(func: Any) -> Any:
    """Decorator to mark a function as the teardown routine for a test module."""
    func._is_teardown = True
    return func


def _is_uno_bridge_disposed(exc: BaseException) -> bool:
    # A closed document raises the same DisposedException class on a healthy office, so only
    # the bridge's own message (binaryurp/source/bridge.cxx makeCall and checkDisposed) means URP is dead.
    return "Binary URP bridge" in str(exc)


def _mark_urp_dead(exc: BaseException, where: str) -> None:
    """Record a dead URP bridge and stop scheduling more native suites."""
    _office.urp_bridge_dead = True
    _progress("ABORT: URP bridge disposed at %s: %s; remaining suites skipped" % (where, exc))
    _print_office_log_tail()


def _handle_office_abort(exc: BaseException, where: str) -> None:
    """Record an office that died during a native suite (setup, a test, or between suites).

    When this runner started soffice, ask run_all_tests to recycle it before the next suite,
    so one crash fails one test, suite, or `office` entry and later suites still run. An
    office the runner did not start (the in-LibreOffice menu run) cannot be restarted, so the
    run stops.
    """
    if _office.soffice_proc is None:
        _mark_urp_dead(exc, where)
        return
    _progress("ABORT: URP bridge disposed at %s: %s; office recycled for the remaining suites" % (where, exc))
    # Run before the recycle replaces throwaway_profile_dir with the new office's profile.
    _print_office_log_tail()
    _office.request_recycle(_OFFICE_ABORT_RECYCLE)


def _print_office_log_tail(max_lines: int = 40) -> None:
    """Echo the end of the throwaway profile's writeragent_debug.log.

    Tip: Windows soffice has no usable stderr, so this log is the only trace
    of what the extension was doing when the bridge died.
    """
    if _office.throwaway_profile_dir is None:
        return
    path = _office.throwaway_profile_dir / "user" / "config" / "writeragent_debug.log"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        _progress("OFFICE LOG none at %s" % path)
        return
    _progress("OFFICE LOG tail %s (%d of %d lines)" % (path, min(max_lines, len(lines)), len(lines)))
    for line in lines[-max_lines:]:
        _progress("OFFICE LOG | %s" % line)


def _freeze_imported_objects() -> None:
    """Take what the suite's imports created out of later GC passes.

    Every document close runs full collections, and with all of WriterAgent imported one pass
    walks several hundred thousand objects that live until exit. Unfreezing first lets
    garbage from the previous suite go.
    """
    gc.unfreeze()
    gc.collect()
    gc.freeze()


def _wait_out_config_cache() -> None:
    """Let soffice see the settings the previous suite put back.

    soffice caches writeragent.json for 2 s. A suite that restores a setting on its way out
    would otherwise leave the old value to whichever suite this worker runs next.
    """
    path = throwaway_writeragent_json()
    if path is not None and path.exists():
        time.sleep(min(2.1, max(0.0, path.stat().st_mtime + 2.1 - time.time())))


def _call_with_ctx(fn: Any, ctx: Any) -> None:
    """Pass ctx only when that parameter exists. No-arg teardowns stay no-arg."""
    if "ctx" in inspect.signature(fn).parameters:
        fn(ctx=ctx)
    else:
        fn()


def run_module_suite(
    ctx: Any,
    module: Any,
    name: str,
) -> tuple[int, int, list[str]]:
    """Monolithic entry point for running a test module (legacy/menu support).
    Returns (passed, failed, log).
    """
    log.info(f"run_module_suite start: {name}")
    options = _office.options
    total_passed = 0
    total_failed = 0
    suite_log = []

    setup_func = None
    teardown_func = None
    test_funcs = []

    # Discover decorators, iterating over module dict to preserve insertion (definition) order
    for attr in module.__dict__.values():
        if callable(attr):
            # `MagicMock` returns truthy values for any attribute access, so we must
            # check for an explicit boolean marker set by our decorators.
            if getattr(attr, "_is_setup", False) is True:
                setup_func = attr
            elif getattr(attr, "_is_teardown", False) is True:
                teardown_func = attr
            elif getattr(attr, "_is_test", False) is True:
                test_funcs.append(attr)

    # Discovery fallback: if no @test functions, check for old run_*_tests approach
    if not test_funcs:
        fallback_func_name = f"run_{name.split('.')[-1].replace('_tests', '').replace('test_', '')}_tests"
        # calc.tests must map to run_calc_tests—the generic suffix rule yields run_tests_tests.
        if name == "calc.tests":
            fallback_func_name = "run_calc_tests"
        fallback_func = getattr(module, fallback_func_name, None)
        if fallback_func:
            try:
                p, f, lines = fallback_func(ctx)
                return int(p or 0), int(f or 0), list(lines or [])
            except Exception as e:
                return 0, 1, [f"EXCEPTION in {fallback_func_name}: {e}", traceback.format_exc()]

    # Do not reset the lifecycle trail here: the first test of this suite may
    # fail on factory open because the *previous suite's last test* killed URP.
    _progress(f"SUITE start {name}")
    _progress_verbose(
        "SUITE pids %s python_pid=%s soffice.bin=%s" % (name, os.getpid(), _soffice_pids())
    )
    # Isolate notebook suites in their own soffice pool.
    from tests.testing_utils import set_windows_notebook_host

    set_windows_notebook_host(
        name.endswith("test_notebook_runner_uno")
        or name.endswith("test_writer_importer_uno")
    )
    name_filters = _test_function_filters(options.filters)
    dotted_funcs = _dotted_functions_for(str(getattr(module, "__file__", "") or ""), options.filters)
    if dotted_funcs is not None:
        defined_names = {tf.__name__ for tf in test_funcs}
        missing_dotted = [fn for fn in dotted_funcs if fn not in defined_names]
        if missing_dotted:
            msg = f"No tests matched filters {missing_dotted!r} (tier={options.tier!r}) in {name}"
            _progress(f"SUITE filter miss {name}: {missing_dotted} tier={options.tier}")
            set_windows_notebook_host(False)
            _progress(f"SUITE end {name} passed=0 failed=1")
            return 0, 1, [msg]
        exact_dotted = set(dotted_funcs)
        selected = [tf for tf in test_funcs if tf.__name__ in exact_dotted]
    elif options.exact_function_names:
        exact = set(options.exact_function_names)
        selected = [tf for tf in test_funcs if tf.__name__ in exact]
    elif name_filters:
        selected = [tf for tf in test_funcs if _function_name_matches(tf.__name__, name_filters)]
    else:
        selected = list(test_funcs)
    if options.tier != "all":
        before_tier = selected
        selected = _select_tier_tests(selected, _suite_rel_path(name), options.tier)
        dropped = [tf.__name__ for tf in before_tier if tf not in selected]
        if dropped:
            _progress(
                f"SUITE skipping {len(dropped)} test(s) outside tier={options.tier} in {name}: {', '.join(dropped)}"
            )
    if (dotted_funcs is not None or name_filters or options.exact_function_names or options.tier != "all") and not selected:
        msg = f"No tests matched filters {(dotted_funcs or name_filters)!r} (tier={options.tier!r}) in {name}"
        _progress(f"SUITE filter miss {name}: {name_filters} tier={options.tier}")
        set_windows_notebook_host(False)
        _progress(f"SUITE end {name} passed=0 failed=1")
        return 0, 1, [msg]
    if name_filters:
        _progress_verbose(f"SUITE selected {name}: {', '.join(tf.__name__ for tf in selected)}")

    def _note_not_run(idx: int, why: str) -> None:
        remaining = [tf.__name__ for tf in selected[idx + 1 :]]
        if remaining:
            suite_log.append(f"NOT RUN after {why}: {', '.join(remaining)}")

    def _fail_dead_office(idx: int, qual: str, test_line: str, dead_exc: BaseException, lifecycle_msg: str) -> None:
        nonlocal total_failed
        total_failed += 1
        suite_log.append(f"{test_line} — FAIL ({dead_exc})")
        suite_log.append("LIFECYCLE %s" % format_lifecycle_breadcrumb())
        _progress(lifecycle_msg)
        _progress(f"TEST end {qual} FAIL {_fail_reason_with_lifecycle(dead_exc)}")
        _handle_office_abort(dead_exc, qual)
        _note_not_run(idx, _OFFICE_ABORT_RECYCLE)
        record_test_end(qual, "FAIL")

    try:
        if setup_func:
            try:
                _call_with_ctx(setup_func, ctx)
            except unittest.SkipTest as e:
                # Same as a per-test SkipTest: suite is intentionally offline
                # (demo video, mock-sidebar without --user-profile, etc.).
                suite_log.append(f"SUITE SKIPPED: {e}")
                _progress(f"SUITE end {name} passed=0 failed=0 skipped=1")
                set_windows_notebook_host(False)
                return 0, 0, suite_log

        for idx, test_func in enumerate(selected):
            test_line = f"Running test: {test_func.__name__}"
            qual = f"{name}.{test_func.__name__}"
            record_test_start(qual, ctx)
            _progress_verbose(
                "TEST start %s soffice=%s bridge=%s"
                % (qual, _office.lc.current_start_pids, _office.lc.current_bridge or "-")
            )
            watchdog = _arm_native_test_watchdog(qual, getattr(test_func, "_timeout_sec", None))
            try:
                try:
                    # SalAbort can print after the previous TEST end OK. Fail-closed
                    # here so we do not open another Draw factory on a dying office.
                    gap_death = collect_post_test_death(ctx)
                    if gap_death:
                        dead_exc = RuntimeError(gap_death)
                        msg = (
                            "LIFECYCLE office death before TEST call %s soffice_exit=%s %s"
                            % (
                                qual,
                                _format_exit_code(_office.soffice_exit_code(), "None"),
                                format_lifecycle_breadcrumb(),
                            )
                        )
                        _fail_dead_office(idx, qual, test_line, dead_exc, msg)
                        break
                    # GHA 33703959362: execute-done then 20min silence, no TEST end.
                    # call vs returned splits body hang from post-return bookkeeping.
                    _progress(f"TEST call {qual}")
                    call_start = time.monotonic()
                    # In-process SalAbort text hits Python stderr; soffice PIPE drain
                    # catches the same marker from the child.
                    old_err = sys.stderr
                    sys.stderr = _StderrMarkerTee(old_err)
                    try:
                        _call_with_ctx(test_func, ctx)
                    finally:
                        sys.stderr = old_err
                    _progress(f"TEST returned {qual}")
                    call_sec = time.monotonic() - call_start
                    if options.tier == "pr" and on_github_actions() and call_sec > _PR_TEST_WARN_SEC:
                        _progress(
                            f"::warning title=Slow PR test::{qual} took {call_sec:.0f} s. Speed it up or mark it"
                            " @native_test(nightly=True); see docs/tests/ci-test-tiers.md."
                        )
                    # Harness attribution (not a product fix): body + @with_native_doc
                    # teardown returned, but SalAbort already printed, soffice exited,
                    # or getServiceManager is disposed. Name *this* test as the killer.
                    death = collect_post_test_death(ctx)
                    if death:
                        dead_exc = RuntimeError(death)
                        if _APPLICATION_ERROR_MARKER in death:
                            msg = (
                                "LIFECYCLE application error after TEST returned %s soffice_exit=%s %s"
                                % (
                                    qual,
                                    _format_exit_code(_office.soffice_exit_code(), "None"),
                                    format_lifecycle_breadcrumb(),
                                )
                            )
                        else:
                            msg = (
                                "LIFECYCLE office dead after TEST returned %s %s"
                                % (qual, format_lifecycle_breadcrumb())
                            )
                        _fail_dead_office(idx, qual, test_line, dead_exc, msg)
                        break
                finally:
                    if watchdog.disarm():
                        raise _NativeTestTimeout(
                            watchdog.timeout_message(),
                            killed=watchdog.killed,
                        )
                total_passed += 1
                suite_log.append(f"{test_line} — OK")
                record_test_end(qual, "OK")
                exit_code = _office.soffice_exit_code()
                _progress(f"TEST end {qual} OK")
                _progress_verbose(
                    "TEST end detail %s soffice=%s exit=%s"
                    % (qual, _office.lc.last_end_pids, "-" if exit_code is None else exit_code)
                )
            except _NativeTestTimeout as e:
                total_failed += 1
                crumb = format_lifecycle_breadcrumb()
                suite_log.append(f"{test_line} — FAIL ({e})")
                suite_log.append(f"LIFECYCLE {crumb}")
                _note_not_run(idx, "timeout")
                _progress(f"TEST end {qual} FAIL {e}")
                record_test_end(qual, "FAIL")
                if e.killed:
                    _office.request_recycle("timeout")
                break
            except unittest.SkipTest as e:
                total_passed += 1
                suite_log.append(f"{test_line} — OK (skipped) ({e})")
                record_test_end(qual, "SKIP")
                _progress(f"TEST end {qual} SKIP")
            except Exception as e:
                total_failed += 1
                crumb = format_lifecycle_breadcrumb()
                suite_log.append(f"{test_line} — FAIL ({type(e).__name__}: {e})")
                suite_log.append(f"LIFECYCLE {crumb}")
                suite_log.append(traceback.format_exc())
                _progress(f"TEST end {qual} FAIL {_fail_reason_with_lifecycle(e)}")
                record_test_end(qual, "FAIL")
                if _is_uno_bridge_disposed(e):
                    _progress("LIFECYCLE URP dispose at %s %s" % (qual, crumb))
                    _handle_office_abort(e, qual)
                    _note_not_run(idx, _OFFICE_ABORT_RECYCLE)
                    break
            finally:
                watchdog.disarm()

    except Exception as e:
        total_failed += 1
        suite_log.append(f"SUITE ABORTED EXCEPTION: {e}")
        suite_log.append(traceback.format_exc())
        if _is_uno_bridge_disposed(e):
            # The office died in @setup: recycle it like a death inside a test, and list every selected test as not run.
            _handle_office_abort(e, "%s setup" % name)
            _note_not_run(-1, _OFFICE_ABORT_RECYCLE)
    finally:
        if teardown_func:
            try:
                _call_with_ctx(teardown_func, ctx)
            except Exception as e:
                if _is_uno_bridge_disposed(e):
                    suite_log.append(f"TEARDOWN SKIPPED: UNO bridge disposed ({e})")
                else:
                    total_failed += 1
                    suite_log.append(f"TEARDOWN EXCEPTION: {e}")
                    suite_log.append(traceback.format_exc())

    set_windows_notebook_host(False)
    _progress(f"SUITE end {name} passed={total_passed} failed={total_failed}")
    return total_passed, total_failed, suite_log


def _native_suite_save(
    patch: dict[str, Any],
    *,
    event_key: str | None,
    ctx: Any,
    review_mode_override: Dict[str, Any],
    original_save: Callable[..., None],
) -> None:
    """Stand-in for ``save`` while native suites run."""
    if "doc.agent_edit_review_mode" in patch:
        value = patch["doc.agent_edit_review_mode"]
        review_mode_override["doc.agent_edit_review_mode"] = value
        from plugin.framework.event_bus import get_event_bus

        bus = get_event_bus()
        if event_key:
            bus.emit("config:changed", key=event_key, value=value, ctx=ctx)
        else:
            bus.emit("config:changed", ctx=ctx)
        remaining = {k: v for k, v in patch.items() if k != "doc.agent_edit_review_mode"}
        if remaining:
            original_save(remaining, event_key=event_key)
        return
    original_save(patch, event_key=event_key)


def run_all_tests(ctx: Any) -> str:
    """Run all in-process WriterAgent tests and return a JSON summary string.

    The JSON structure is:
        {
          "total_passed": int,
          "total_failed": int,  # omitted when zero
          "suites": [
            {
              "name": "writer.format_tests",
              "failed": int,  # omitted when zero
              "log": ["Running test: foo — OK", "Running test: bar — FAIL (...)", ...]
            },
            ...
          ]
        }

    This is intentionally minimal and self-contained so we don't need pytest
    inside LibreOffice. External callers can parse this JSON, print a report,
    and use total_failed as an exit code condition.
    """
    office = _office
    options = office.options
    office.urp_bridge_dead = False
    office.reset_lifecycle_breadcrumb()
    # Mock doc.agent_edit_review_mode during tests to default to "off"
    # and only track its test-specific overrides in memory.
    import plugin.framework.config
    original_get_config = plugin.framework.config.get_config
    original_save = plugin.framework.config.save
    original_get_config_dict = plugin.framework.config.get_config_dict

    _review_mode_override: Dict[str, Any] = {}

    def test_get_config(key: str) -> Any:
        if key == "doc.agent_edit_review_mode":
            return _review_mode_override.get(key, "off")
        return original_get_config(key)

    def test_save(patch: dict[str, Any], *, event_key: str | None = None) -> None:
        _native_suite_save(
            patch,
            event_key=event_key,
            ctx=ctx,
            review_mode_override=_review_mode_override,
            original_save=original_save,
        )

    def test_get_config_dict() -> dict[str, Any]:
        base = original_get_config_dict()
        merged = dict(base)
        merged["doc.agent_edit_review_mode"] = _review_mode_override.get("doc.agent_edit_review_mode", "off")
        return merged

    setattr(plugin.framework.config, "get_config", test_get_config)
    setattr(plugin.framework.config, "save", test_save)
    setattr(plugin.framework.config, "get_config_dict", test_get_config_dict)
    try:
        suites: List[Dict[str, Any]] = []
        total_passed = 0
        total_failed = 0
        keeper_doc = None

        if not options.use_user_profile:
            try:
                _progress_verbose(
                    "KEEPER load start target=_blank hidden=True "
                    "python_pid=%s soffice=%s" % (os.getpid(), _soffice_pids())
                )
                keeper_doc = _open_keeper(ctx)
                keeper_uid = str(getattr(keeper_doc, "RuntimeUID", None) or "-")
                _progress_verbose(
                    "KEEPER load done ok=%s uid=%s python_pid=%s soffice=%s"
                    % (keeper_doc is not None, keeper_uid, os.getpid(), _soffice_pids())
                )
            except Exception as e:
                log.warning("run_all_tests: could not create keeper document: %s", e)
                if _is_uno_bridge_disposed(e):
                    _mark_urp_dead(e, "keeper document")
                    return json.dumps(
                        {
                            "total_passed": 0,
                            "total_failed": 1,
                            "suites": [
                                {
                                    "name": "bootstrap",
                                    "failed": 1,
                                    "log": [
                                        "could not create keeper document: %s" % e,
                                        "ABORT: URP disposed; not running remaining UNO suites",
                                    ],
                                }
                            ],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )

        # Initialize the tool registry (Writer/Calc/Draw modules) before loading any
        # UNO test file, so every suite's get_tools() sees the full registry.
        # Extension startup already calls mark_initialized; this is a no-op then.
        try:
            _rebootstrap_ctx(ctx)
        except Exception as e:
            log.warning("run_all_tests: bootstrap failed (in-LO tool tests may fail): %s", e)

        from plugin.framework.constants import get_plugin_dir
        import importlib.util

        repo_root = os.path.dirname(get_plugin_dir())
        tests_root = os.path.join(repo_root, "tests")

        if os.path.isdir(tests_root):
            # Discover ``*_uno.py`` recursively under tests/ (collocated with the module).
            test_candidates = [
                os.path.join(repo_root, rel_path.replace("/", os.sep))
                for rel_path in discover_uno_files(
                    repo_root,
                    use_user_profile=options.use_user_profile,
                    tier=options.tier,
                    filters=options.filters,
                )
            ]

            filter_err: str | None = None
            if options.filters:
                expanded, filter_err = _expand_bare_test_filters(
                    options.filters, test_candidates, repo_root
                )
                if not filter_err:
                    options.filters = expanded
                    filter_err = _unmatched_filter_error(expanded, test_candidates)
                if filter_err:
                    test_candidates = []

            if options.shard and test_candidates:
                selected = set(
                    _select_shard_paths(
                        [os.path.relpath(path, repo_root).replace(os.sep, "/") for path in test_candidates],
                        options.shard,
                    )
                )
                test_candidates = [
                    path
                    for path in test_candidates
                    if os.path.relpath(path, repo_root).replace(os.sep, "/") in selected
                ]
            test_candidates = [
                path for path in test_candidates if _module_matches_filters(path, options.filters)
            ]

            if not test_candidates:
                reason = filter_err or (
                    "No native test suites matched filters %r" % (options.filters,)
                    if options.filters
                    else "No native test suites found under %s" % tests_root
                )
                _progress("SUITE discovery miss: %s" % reason)
                suites.append({"name": "discovery", "failed": 1, "log": [reason]})
                total_failed += 1

            skip_keeper_close = False
            if options.soak_repeat > 1:
                _progress_verbose(
                    "SOAK start rounds=%s suites=%s filter=%s"
                    % (options.soak_repeat, len(test_candidates), options.filters or "-")
                )
            for soak_i in range(options.soak_repeat):
                if options.soak_repeat > 1:
                    _progress_verbose("SOAK iter %s/%s" % (soak_i + 1, options.soak_repeat))
                if office.urp_bridge_dead:
                    _progress("SOAK stop: URP already disposed")
                    break
                ordered_candidates = sorted(test_candidates, key=_native_suite_sort_key)
                skip_keeper_close = False
                for i, module_path in enumerate(ordered_candidates):
                    filename = os.path.basename(module_path)
                    if not office.urp_bridge_dead:
                        # Nothing closes the component context except office shutdown, so any
                        # failure here means the office died in the previous suite's teardown or
                        # before the first suite. A runner-started office is recycled and the
                        # death is recorded as one `office` failure. An office the runner did
                        # not start stops the run (_handle_office_abort marks it dead).
                        try:
                            ctx.getServiceManager()
                        except Exception as exc:
                            _handle_office_abort(exc, "start of %s" % filename)
                            if not office.urp_bridge_dead:
                                # Report the crashed office's exit code before _recycle_harness_office replaces soffice_proc.
                                _report_office_exit()
                                ctx, keeper_doc = _recycle_harness_office(
                                    ctx, office.consume_recycle_request()
                                )
                                office_msg = (
                                    "office died before %s; office recycle failed; remaining suites did not run"
                                    if office.urp_bridge_dead
                                    else "office died before %s; office recycled"
                                ) % filename
                                suites.append({"name": "office", "failed": 1, "log": [office_msg]})
                                total_failed += 1
                    if office.urp_bridge_dead:
                        _progress("SUITE skip remaining: URP already disposed")
                        break

                    # Construct a unique module name for sys.modules to avoid collisions
                    # during the recursive walk.
                    rel_path = os.path.relpath(module_path, tests_root)
                    sys_module_name = "plugin.tests." + rel_path[:-3].replace(os.sep, ".")

                    try:
                        spec = importlib.util.spec_from_file_location(sys_module_name, module_path)
                        assert spec is not None and spec.loader is not None
                        test_module = importlib.util.module_from_spec(spec)
                        sys.modules[sys_module_name] = test_module
                        spec.loader.exec_module(test_module)
                        _freeze_imported_objects()
                        _wait_out_config_cache()

                        # Menu-only facade (e.g. calc ``test_calc_uno``): aggregates other UNO
                        # modules via ``run_calc_tests`` / ``run_integration_tests`` and must not
                        # run here — ``'_uno.py' in filename`` matches it, but it has no
                        # ``@native_test`` and the generic fallback name would not map to those runners.
                        if getattr(test_module, "SKIP_NATIVE_RUN_ALL", False):
                            continue

                        suite_name = sys_module_name.replace("plugin.tests.", "")
                        p, f, suite_log = run_module_suite(ctx, test_module, suite_name)
                        entry: Dict[str, Any] = {"name": suite_name, "log": suite_log}
                        if f:
                            entry["failed"] = f
                        suites.append(entry)
                        total_passed += p
                        total_failed += f
                        # Windows headless uses the "win" VCL plugin (real HWND/GDI quotas);
                        # sample before consume_recycle_request so this describes the office that ran the suite.
                        if sys.platform == "win32" and not office.urp_bridge_dead:
                            _progress(
                                "OFFICE RESOURCES after %s %s"
                                % (suite_name, _soffice_resources_note())
                            )
                        aborted = _OFFICE_ABORT_RECYCLE in office.recycle_reasons
                        reason = office.consume_recycle_request()
                        if reason:
                            if aborted:
                                # Report the crashed office's exit code before it is replaced or stopped;
                                # no test watchdog is armed between suites.
                                _report_office_exit()
                            more = i + 1 < len(ordered_candidates) or soak_i + 1 < options.soak_repeat
                            if more:
                                ctx, keeper_doc = _recycle_harness_office(ctx, reason)
                            else:
                                # GHA 34551644954: rebootstrap then hung the next
                                # scalc load. No remaining suites — just kill.
                                _progress_verbose(
                                    "LIFECYCLE recycle office skipped reason=%s; no remaining suites"
                                    % reason
                                )
                                skip_keeper_close = True
                    except Exception as e:
                        # A *_uno.py that fails to import or has a syntax error counts as one failed suite. SKIP_NATIVE_RUN_ALL above is the only skip.
                        load_name = sys_module_name.replace("plugin.tests.", "")
                        message = "%s: %s" % (type(e).__name__, e)
                        print("Error loading %s: %s" % (filename, message), flush=True)
                        suites.append(
                            {
                                "name": load_name,
                                "failed": 1,
                                "log": [
                                    "Error loading %s: %s" % (load_name, message),
                                    traceback.format_exc(),
                                ],
                            }
                        )
                        total_failed += 1

            # A death in the last suite's teardown otherwise exits 0; after a skipped recycle
            # the office may be wedged and is terminated below, so it is not probed.
            if not skip_keeper_close and not office.urp_bridge_dead:
                try:
                    ctx.getServiceManager()
                except Exception as exc:
                    _mark_urp_dead(exc, "after last suite")

            # Report once after every watchdog is disarmed and joined; running the 10 s
            # wait inside _mark_urp_dead could fire an armed watchdog and double-count a timeout.
            if office.urp_bridge_dead:
                _report_office_exit()

            if skip_keeper_close:
                # Leftover peer docs / Impress: do not close(True). Kill soffice.
                _progress_verbose("LIFECYCLE terminate office start")
                _terminate_bootstrap_soffice()
                _progress_verbose("LIFECYCLE terminate office done")
                keeper_doc = None
        else:
            reason = "Tests directory not found: %s (tests not bundled?)" % tests_root
            _progress("SUITE discovery miss: %s" % reason)
            suites.append({"name": "discovery", "failed": 1, "log": [reason]})
            total_failed += 1

        if keeper_doc is not None:
            try:
                _progress_verbose("KEEPER close start")
                keeper_doc.close(True)
                _progress_verbose("KEEPER close done")
            except Exception:
                _progress("KEEPER close failed")

        if office.urp_bridge_dead and not total_failed:
            # The office died outside any test (suite teardown, failed recycle), so no test
            # failed, but the remaining suites did not run.
            suites.append(
                {
                    "name": "office",
                    "failed": 1,
                    "log": ["office died; remaining suites did not run"],
                }
            )
            total_failed += 1

        summary: Dict[str, Any] = {"total_passed": total_passed, "suites": suites}
        if total_failed:
            summary["total_failed"] = total_failed
        return json.dumps(summary, ensure_ascii=False, indent=2)
    finally:
        setattr(plugin.framework.config, "get_config", original_get_config)
        setattr(plugin.framework.config, "save", original_save)
        setattr(plugin.framework.config, "get_config_dict", original_get_config_dict)


def _ensure_libreoffice_python_path() -> None:
    """Add standard LibreOffice installation directories to sys.path if not present.

    On macOS, ``officehelper.py`` / ``uno.py`` live in ``Contents/Resources``
    (LibreOffice ``LIBO_LIB_PYUNO_FOLDER``), not next to the framework
    ``python3`` symlink (not LO's bundled interpreter on macOS). Homebrew Caskroom
    copies of the same app bundle are included so a non-``/Applications``
    install still resolves.
    """
    candidates = [
        # Linux standard paths
        Path("/usr/lib/libreoffice/program"),
        Path("/usr/lib/python3/dist-packages"),
        Path("/usr/lib64/libreoffice/program"),
        Path("/opt/libreoffice/program"),
        # macOS standard paths (officehelper.py is here, not in the framework)
        Path("/Applications/LibreOffice.app/Contents/Resources"),
        Path("/Applications/LibreOffice.app/Contents/Frameworks"),
        Path("/Applications/LibreOffice.app/Contents/MacOS"),
        # Windows standard paths
        Path(os.environ.get("PROGRAMFILES", "C:\\Program Files") + "\\LibreOffice\\program"),
    ]
    for cask_root in (
        Path("/opt/homebrew/Caskroom/libreoffice"),
        Path("/usr/local/Caskroom/libreoffice"),
    ):
        if cask_root.is_dir():
            candidates.extend(cask_root.glob("*/LibreOffice.app/Contents/Resources"))
            candidates.extend(cask_root.glob("*/LibreOffice.app/Contents/Frameworks"))
            candidates.extend(cask_root.glob("*/LibreOffice.app/Contents/MacOS"))
    for p in candidates:
        if p.is_dir() and str(p) not in sys.path:
            sys.path.append(str(p))


def _alias_runner_module() -> None:
    """``python -m`` executes this file as ``__main__``; tests import the package name."""
    sys.modules["plugin.testing_runner"] = sys.modules[__name__]


def main() -> int:
    """Command-line entrypoint: bootstrap LO and run tests.

    This lets you run tests from a normal shell without clicking menus::

        python -m plugin.testing_runner
        python -m plugin.testing_runner tests/chatbot/test_mock_llm_sidebar_uno.py E
        python -m plugin.testing_runner --user-profile …/test_mock_llm_sidebar_uno.py f3a
        python -m plugin.testing_runner --repeat 20 test_draw_uno
        python -m plugin.testing_runner --repeat 50 --pair tree-math
        python -m plugin.testing_runner --shard 2

    Extra tokens select tests: packet letter (``B``/``C``/``D``/``E``/``F``/``G``/``P``/``K``/``T``/``R``), case id
    (``f3a`` / ``p1`` / ``k1``), or full ``test_*`` name. Prefer ``make test-mock-sidebar FILTER=P``
    for the dual-sidebar peer Packet.

    ``--repeat N`` (or ``WRITERAGENT_UNO_SOAK=N``) re-runs selected suites in the
    same soffice process to stress native-doc open/close. Draw subset::

        make test-uno-soak
        make test-uno-soak PAIR=tree-math REPEAT=50
        make test-uno-soak FILTER="test_get_draw_tree test_insert_math_draw" REPEAT=50

    ``--shard N`` runs only the suite files packed into shard N of
    ``UNO_SHARD_COUNT`` (PR CI runs each shard as its own job with ``--tier pr``).
    ``--tier {all,pr,nightly}`` selects the default full set (``all``), the PR CI
    subset (``pr``), or the nightly-only slow suites and tests (``nightly``). It
    combines with other filters.

    See ``docs/framework/uno-test-lifecycle.md``.

    The import of officehelper/uno is done lazily so that this module
    can still be imported inside LibreOffice without pulling them in.
    """
    _ensure_libreoffice_python_path()
    try:
        import officehelper  # noqa: F401  # pyright: ignore[reportUnusedImport]
    except ImportError as exc:
        # ImportError is also raised when officehelper.py is found but its
        # ``import uno`` fails (missing PYTHONPATH / URE_BOOTSTRAP on Darwin).
        print("ERROR: officehelper module is not available; run with LibreOffice's Python.", flush=True)
        print("  (%s: %s)" % (type(exc).__name__, exc), flush=True)
        return 1

    _office.options.filters = _parse_cli_args(sys.argv[1:])

    # WRITERAGENT_TESTING only short-circuits MainThread inline execution; it does
    # NOT disable Layer A (WRITERAGENT_UNO_THREAD_GUARD). Use make lo-test-threadguard
    # to run this suite with the viral UNO proxy so worker-thread violations fail loudly.
    os.environ["WRITERAGENT_TESTING"] = "1"
    from plugin.framework.queue_executor import install_from_environ

    install_from_environ()

    try:
        ctx = _bootstrap_office()
    except Exception as e:
        # Hard fail: silent SKIP hid broken officehelper soffice= command strings
        # on rolling LO (CachyOS) while Ubuntu CI still used shell=True.
        print(
            "ERROR: LibreOffice UNO bootstrap failed; cannot run in-LO tests.\n"
            "  (%s: %s)" % (type(e).__name__, e),
            flush=True,
        )
        return 1

    summary_json = run_all_tests(ctx)
    print(summary_json, flush=True)

    summary = json.loads(summary_json)

    # _exit_after_summary stops a headless office on both clean and failing exits.

    # Print a compact "tail" summary so callers can scan results quickly
    # even when the output above includes verbose tracebacks/log spam.
    total_passed = summary["total_passed"]
    total_failed = summary.get("total_failed", 0)
    print(f'"total_passed": {total_passed},', flush=True)
    if total_failed:
        print(f'"total_failed": {total_failed},', flush=True)

    return 0 if total_failed == 0 else 1


def _stop_office_keeping_profiles() -> None:
    if _office.throwaway_profile_dirs:
        _terminate_bootstrap_soffice()
    for profile in _office.throwaway_profile_dirs:
        _progress("OFFICE PROFILE kept for debugging: %s" % profile)


def _exit_after_summary(code: int) -> None:
    """End ``python -m plugin.testing_runner`` after the suite summary.

    After a clean pass, normal interpreter shutdown runs pyuno / LibreOffice
    destructors, which can SIGABRT (``FATAL: exception not rethrown`` /
    ``Fatal Python error: Aborted``) after every suite has printed
    ``total_passed`` with zero failures, failing ``test-uno`` with exit 134.
    A clean pass stops the headless office and deletes its profiles before
    ``os._exit(0)`` skips atexit and GC of UNO proxies. A failure stops the
    headless office too so it does not leak across failed runs (such as module
    import errors), while keeping the throwaway profiles on disk so diagnostics
    remain available.

    A non-zero *code* still raises ``SystemExit`` so real test / bootstrap
    failures stay visible. Do not hard-exit 0 when the summary failed.
    """
    if code == 0:
        _remove_throwaway_profiles()
        os._exit(0)
    _stop_office_keeping_profiles()
    raise SystemExit(code)


def _run_main() -> None:
    _alias_runner_module()
    try:
        code = main()
    except BaseException:
        # Without this, an exception or Ctrl-C leaves the headless office running in its own session.
        _stop_office_keeping_profiles()
        raise
    _exit_after_summary(code)


if __name__ == "__main__":
    _run_main()
