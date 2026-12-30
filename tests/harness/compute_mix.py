# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random mixed-workload fuzzer for the real compute service, with record checking and replay.

Usage:
    python -m tests.harness.compute_mix --seconds 30 --workbooks 4 --seed 7 --out DIR
    python -m tests.harness.compute_mix --replay RECORD --workbook 2

Starts the real ``compute_service/server.py`` (3 workers, ``--worker-max-tasks 50``),
drives workbook threads (:class:`SheetClient` over HTTP), one-shot and shared-session
``/v1/execute`` threads, a troublemaker thread (worker kills, cell timeouts, self-killing
cells, ``/v1/session/reset``, client pauses), optional ``--rough`` raw-socket threads,
optional ``--ocr`` picture threads (against fake Docling), and ``HealthMonitor``; probes
mid-pass resets before each quiet point's closing ``run: true``; writes every request,
reply, and trouble act to a JSONL record; and checks the invariants purely from the record.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import random
import signal
import socket
import sys
import tempfile
import threading
import time
from typing import Any, cast
import urllib.error
import urllib.parse
import urllib.request

from compute_service import error_codes as ec
from compute_service.config import ComputeSettings, clamp_timeout_ms
from compute_service.formula_mirror import GeometricSessionManager
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import (
    CellPos,
    CellsResultsReply,
    CellsResultsRequest,
    CellsSyncReply,
    CellsSyncRequest,
    DeleteCell,
    MoveCell,
    SetCell,
    dumps_response,
)
from compute_service.wsgi_server import listener_thread_count, results_poll_permits, vision_permits
from plugin.framework.child_runtime import Deadline
from scripts.benchmark_compute_service import (
    HEALTH_LIMIT_MS,
    HealthMonitor,
    ManagedBenchmarkServer,
    _kill_formula_workers,
)
from tests.compute_service.multipart_encode import encode_multipart_vision
from tests.harness.compute_raw_client import ROUGH_KINDS, build_http_request, parse_base_url, run_rough_action
from tests.harness.fake_docling import fake_docling_plan as fake_docling
from tests.harness.fake_speech.voicebox import read_log
from tests.harness.compute_sim import (
    ClientCell,
    DirectSheetTransport,
    FakeWorker,
    SheetClient,
    cell_var_name,
    plain_run,
    simulated_service,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser

# 3 workers so one stays free of sticky sessions and recycles at --worker-max-tasks 50:
# compute_service/formula_pool.py:should_recycle_worker skips workers holding active sessions,
# and 4 workbooks plus the shared session keep 2 workers permanently bound. Rough /v1/execute
# calls are one-shot (no session_id) for the same reason.
_WORKERS = 3
_WORKER_MAX_TASKS = 50
_QUIET_INTERVAL_SEC = 10.0
_QUIET_LIMIT_SEC = 20.0
_IDLE_WAIT_SEC = 10.0
# Longer than the server's 10 s header and 30 s body read limits (compute_service/wsgi_server.py),
# so connections left by the rough clients are closed before the idle snapshot.
_ROUGH_IDLE_WAIT_SEC = 35.0
_ROUGH_PROBE_COUNT = 8
_ROUGH_PROBE_LIMIT_SEC = 10.0
_LARGE_REPLY_MIN_BYTES = 4_000_000
_PROC_SLACK = 5
_REPLY_SLACK_SEC = 10.0
_MAX_FAILURE_LINES = 40
_SHARED_SESSION = "shared-0"
_MAX_WORKBOOK_CELLS = 8
_BLOCKING_SHARED_FIRST = 10
_BLOCKING_SHARED_EVERY = 150
_RESET_PROBES_PER_QUIET = 8
_RESET_PROBE_MAX_WAIT_SEC = 0.008

_OCR_WORKERS = 1
_OCR_TIMEOUT_SEC = 3
_OCR_MAX_TASKS = 7
_OCR_THREADS = 12
_OCR_BIG_TEXT_BYTES = 300 * 1024
_OCR_503_LIMIT_SEC = 1.0
_OCR_SYNC_LIMIT_SEC = 1.0
_OCR_FINAL_PLAIN_COUNT = 2
_FORMULA_WORKER_MARKER = b"formula_worker"
_VISION_WORKER_MARKER = b"compute_service/vision.py"

_OCR_OPS: tuple[tuple[str, int], ...] = (
    ("work", 16),
    ("slow", 14),
    ("raise_convert", 2),
    ("memory_error", 1),
    ("sigsegv", 1),
    ("sigkill", 1),
    ("os_exit", 1),
    ("hang", 2),
    ("noisy", 3),
    ("thread_print", 2),
    ("big_text", 2),
)
_OCR_OP_NAMES = tuple(name for name, _ in _OCR_OPS)
_OCR_OP_WEIGHTS = tuple(weight for _, weight in _OCR_OPS)
_OCR_OK_OPS = frozenset({"work", "slow", "noisy", "thread_print", "big_text"})

_TIMEOUT_CELL_CODE = "import time\ntime.sleep(5)\nresult = 1\n"
# The cell sandbox blocks os._exit, os.kill, and os.abort, so raising SIGSEGV via
# faulthandler._sigsegv() is the way a cell can terminate its own worker process.
_SELF_KILL_CELL_CODE = "import faulthandler\nfaulthandler._sigsegv()\n"


# =============================================================================
# Real-Python Cell Code & Matching Checksum
# =============================================================================


def make_real_cell_code(var_name: str, ver: int) -> str:
    """Return quick real Python code that defines *var_name* and hashes code, data, init, and visible names (omitting names for ``q``-prefixed cells)."""
    tag = f"{var_name} = {ver}"
    hash_ns = (
        ""
        if var_name.startswith("q")
        else (
            "for _k, _v in sorted(_ns.items()):\n"
            '    _h.update((_k + "=" + _v + "\\0").encode("utf-8"))\n'
        )
    )
    return (
        f"{tag}\n"
        "import hashlib, json\n"
        "try:\n"
        "    _ns = NS\n"
        "except NameError:\n"
        "    NS = {}\n"
        "    _ns = NS\n"
        "try:\n"
        "    _init = INIT\n"
        "except NameError:\n"
        '    _init = ""\n'
        "_h = hashlib.blake2b(digest_size=8)\n"
        f'_h.update((str(_init) + "\\0" + {tag!r} + "\\0").encode("utf-8"))\n'
        "_d = None if data is None else data.values[0]\n"
        '_h.update(b"" if _d is None else json.dumps(_d, separators=(",", ":")).encode("utf-8"))\n'
        '_h.update(b"\\0")\n'
        f"{hash_ns}"
        f"{var_name} = _h.hexdigest()\n"
        f"_ns[{var_name!r}] = {var_name}\n"
        f"result = {var_name}\n"
    )


def make_shared_cell_code(var_name: str) -> str:
    """Return real Python code for the shared session: defines *var_name* and returns previously defined names."""
    return (
        f"{var_name} = 1\n"
        "try:\n"
        "    _seen = sorted(NS.keys())\n"
        "except NameError:\n"
        "    NS = {}\n"
        "    _seen = []\n"
        f"NS[{var_name!r}] = 1\n"
        "result = _seen\n"
    )


def encode_real_dep_data(deps: tuple[CellPos, ...], values: dict[CellPos, tuple[str, Any]]) -> bytes | None:
    """Encode upstream cell values as a 1-row 2D JSON grid so ``CalcRange.values[0]`` returns the exact list."""
    if not deps:
        return None
    items = [values[dep][1] if dep in values and values[dep][0] == "ok" else None for dep in deps]
    return dumps_response([items])


def eval_real_cell(
    code: str,
    data_json: bytes | None,
    init_script: str | None,
    names: dict[str, str],
) -> str:
    """Compute the exact checksum that :func:`make_real_cell_code` returns inside ``formula_worker``."""
    tag = code.splitlines()[0].strip() if code.strip() else ""
    var_name = cell_var_name(tag)
    init_val = ""
    if init_script and init_script.strip():
        first_line = init_script.strip().splitlines()[0]
        if "=" in first_line:
            init_val = first_line.split("=", 1)[1].strip()
    h = hashlib.blake2b(digest_size=8)
    h.update(f"{init_val}\x00{tag}\x00".encode("utf-8"))
    if data_json is not None:
        raw = json.loads(data_json.decode("utf-8"))
        row = raw[0] if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], list) else raw
        h.update(json.dumps(row, separators=(",", ":")).encode("utf-8"))
    h.update(b"\x00")
    if not var_name.startswith("q"):
        for key, val in sorted(names.items()):
            h.update(f"{key}={val}\x00".encode("utf-8"))
    digest = h.hexdigest()
    names[var_name] = digest
    return digest


# =============================================================================
# Wire Encoding, JSONL Record Writer, and Recorded HTTP Transport
# =============================================================================


def encode_sync_body(req: CellsSyncRequest) -> dict[str, Any]:
    """Serialize :class:`CellsSyncRequest` into the ``POST /v1/session/sync`` JSON object."""
    ops_wire: list[dict[str, Any]] = []
    for op in req.ops:
        if isinstance(op, SetCell):
            item: dict[str, Any] = {
                "op": "set",
                "cell": [op.cell[0], op.cell[1], op.cell[2]],
                "code": op.code,
                "waits_on": [[p[0], p[1], p[2]] for p in op.waits_on],
                "seen": op.seen,
            }
            if op.data_json is not None:
                item["data"] = json.loads(op.data_json.decode("utf-8"))
            if op.timeout_ms is not None:
                item["timeout_ms"] = op.timeout_ms
            ops_wire.append(item)
        elif isinstance(op, DeleteCell):
            ops_wire.append({"op": "delete", "cell": [op.cell[0], op.cell[1], op.cell[2]]})
        elif isinstance(op, MoveCell):
            ops_wire.append({"op": "move", "from": [op.src[0], op.src[1], op.src[2]], "to": [op.dst[0], op.dst[1], op.dst[2]]})
    body: dict[str, Any] = {
        "partial": req.partial,
        "ops": ops_wire,
        "init_script": req.init_script,
        "run": req.run,
        "reset": req.reset,
    }
    if req.req_id is not None:
        body["id"] = req.req_id
    if req.cells is not None:
        body["cells"] = [[p[0], p[1], p[2]] for p in req.cells]
    return body


class RecordWriter:
    """Thread-safe JSONL writer assigning strictly increasing counters and relative timestamps."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._counter = 0
        self._t0 = time.monotonic()
        self._fh = path.open("w", encoding="utf-8", buffering=1)

    @property
    def now(self) -> float:
        return time.monotonic() - self._t0

    def write(self, kind: str, **fields: Any) -> int:
        with self._lock:
            c = self._counter
            self._counter += 1
            entry: dict[str, Any] = {"counter": c, "t": round(time.monotonic() - self._t0, 6), "kind": kind}
            entry.update(fields)
            self._fh.write(json.dumps(entry, separators=(",", ":"), allow_nan=False) + "\n")
            return c

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


class RecordedHttpClient:
    """HTTP POST client that records every request and reply into a :class:`RecordWriter`."""

    def __init__(self, base_url: str, writer: RecordWriter) -> None:
        self.base_url = base_url.rstrip("/")
        self._writer = writer
        self._lock = threading.Lock()
        self.route_counts: Counter[str] = Counter()
        self.http_503_count: int = 0
        self.ocr_503_count: int = 0
        self._seq = 0

    def next_id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}-{self._seq}"

    def _send_raw(
        self,
        path: str,
        payload: bytes,
        *,
        content_type: str,
        timeout_sec: float,
    ) -> tuple[int, dict[str, Any] | None]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": content_type, "Connection": "close"},
            method="POST",
        )
        # Allow slightly past timeout_sec + _REPLY_SLACK_SEC so a hung server produces a timed-out
        # reply record that Check 5 reports instead of stalling the client thread forever.
        socket_timeout = timeout_sec + _REPLY_SLACK_SEC + 2.0
        try:
            with urllib.request.urlopen(req, timeout=socket_timeout) as resp:
                raw = resp.read()
                status = int(resp.status)
                parsed = json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw = exc.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {"error": str(exc)}
            except Exception:
                parsed = {"error": str(exc)}
        except Exception as exc:
            status = 0
            parsed = {"error": str(exc)}
        return status, parsed

    def post_json(
        self,
        route: str,
        body: dict[str, Any],
        *,
        workbook: str | None = None,
        timeout_sec: float,
        req_id: str | None = None,
        dropped: bool = False,
    ) -> tuple[int, dict[str, Any] | None, float]:
        rid = req_id if req_id is not None else self.next_id("req")
        self._writer.write(
            "req",
            req_id=rid,
            workbook=workbook,
            route=route,
            body=body,
            timeout_sec=timeout_sec,
        )
        path = route
        if workbook is not None:
            path = f"{path}?session_id={urllib.parse.quote(workbook, safe='')}"
        payload = json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        t0 = time.monotonic()
        status, parsed = self._send_raw(path, payload, content_type="application/json", timeout_sec=timeout_sec)
        elapsed = round(time.monotonic() - t0, 6)
        reply_fields: dict[str, Any] = {
            "req_id": rid,
            "workbook": workbook,
            "route": route,
            "status": status,
            "reply": parsed,
            "duration_sec": elapsed,
        }
        if dropped:
            reply_fields["dropped"] = True
        self._writer.write("reply", **reply_fields)
        with self._lock:
            self.route_counts[route] += 1
            if status == 503:
                self.http_503_count += 1
        return status, parsed, elapsed

    def post_multipart(
        self,
        route: str,
        content_type: str,
        payload: bytes,
        meta: dict[str, Any],
        *,
        timeout_sec: float,
        req_id: str | None = None,
        final_plain: bool = False,
    ) -> tuple[int, dict[str, Any] | None, float]:
        rid = req_id if req_id is not None else self.next_id("req")
        req_fields: dict[str, Any] = {
            "req_id": rid,
            "workbook": None,
            "route": route,
            "body": meta,
            "timeout_sec": timeout_sec,
        }
        if final_plain:
            req_fields["final_plain"] = True
        self._writer.write("req", **req_fields)
        t0 = time.monotonic()
        status, parsed = self._send_raw(route, payload, content_type=content_type, timeout_sec=timeout_sec)
        elapsed = round(time.monotonic() - t0, 6)
        self._writer.write(
            "reply",
            req_id=rid,
            workbook=None,
            route=route,
            status=status,
            reply=parsed,
            duration_sec=elapsed,
        )
        with self._lock:
            self.route_counts[route] += 1
            if status == 503:
                self.ocr_503_count += 1
        return status, parsed, elapsed

    def post_multipart_cut(
        self,
        route: str,
        host: str,
        port: int,
        content_type: str,
        payload: bytes,
        meta: dict[str, Any],
        *,
        timeout_sec: float,
        cut_after_sec: float,
        stop_event: threading.Event,
        req_id: str | None = None,
    ) -> None:
        rid = req_id if req_id is not None else self.next_id("req")
        rec_meta = {**meta, "cut_after_sec": cut_after_sec}
        self._writer.write("req", req_id=rid, workbook=None, route=route, body=rec_meta, timeout_sec=timeout_sec)
        raw = build_http_request("POST", route, host, port, body=payload, content_type=content_type, connection="close")
        t0 = time.monotonic()
        cut_err: str | None = None
        sock: socket.socket | None = None
        try:
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.sendall(raw)
            stop_event.wait(cut_after_sec)
        except OSError as exc:
            cut_err = f"{type(exc).__name__}: {exc}"
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._writer.write(
            "reply",
            req_id=rid,
            workbook=None,
            route=route,
            status=0,
            reply={"error": cut_err} if cut_err else None,
            duration_sec=round(time.monotonic() - t0, 6),
            cut=True,
        )
        with self._lock:
            self.route_counts[route] += 1


class HttpSheetTransport:
    """HTTP transport for :class:`SheetClient` recording every sync and results call."""

    def __init__(self, http: RecordedHttpClient, session_id: str) -> None:
        self._http = http
        self._session_id = session_id

    def sync(self, req: CellsSyncRequest) -> CellsSyncReply | None:
        body = encode_sync_body(req)
        rid = f"{self._session_id}-{req.req_id}"
        status, parsed, _elapsed = self._http.post_json(
            "/v1/session/sync",
            body,
            workbook=self._session_id,
            timeout_sec=30.0,
            req_id=rid,
        )
        if status == 200 and isinstance(parsed, dict):
            return cast("CellsSyncReply", parsed)
        return None

    def results(self, req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
        body: dict[str, Any] = {"after": req.after}
        if req.req_id is not None:
            body["id"] = req.req_id
        rid = f"{self._session_id}-{req.req_id}"
        status, parsed, _elapsed = self._http.post_json(
            "/v1/session/results",
            body,
            workbook=self._session_id,
            timeout_sec=25.0,
            req_id=rid,
            dropped=drop_reply,
        )
        if status == 200 and isinstance(parsed, dict):
            return cast("CellsResultsReply", parsed)
        return None


# =============================================================================
# Linux /proc Inspection for Resource-Leak Checks
# =============================================================================


def _worker_pids(server_pid: int, marker: bytes) -> list[int]:
    """Return PIDs of live child processes of *server_pid* whose cmdline contains *marker*."""
    pids: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return pids
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[1])
            cmdline = (entry / "cmdline").read_bytes()
        except (OSError, ValueError, IndexError):
            continue
        if ppid == server_pid and marker in cmdline:
            pids.append(int(entry.name))
    return pids


def _alive_worker_pids(candidate_pids: set[int], server_pid: int, marker: bytes) -> list[int]:
    """Return live worker PIDs matching *marker* that remain children of *server_pid* or orphans from *candidate_pids*."""
    found = set(_worker_pids(server_pid, marker))
    for pid in candidate_pids:
        entry = Path(f"/proc/{pid}")
        if not entry.is_dir():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker in cmdline:
            found.add(pid)
    return sorted(found)


def formula_worker_pids(server_pid: int) -> list[int]:
    """Return PIDs of live ``formula_worker`` children of *server_pid* via Linux ``/proc``."""
    return _worker_pids(server_pid, _FORMULA_WORKER_MARKER)


def vision_worker_pids(server_pid: int) -> list[int]:
    """Return PIDs of live ``compute_service/vision.py`` children of *server_pid* via Linux ``/proc``."""
    return _worker_pids(server_pid, _VISION_WORKER_MARKER)


def alive_formula_worker_pids(candidate_pids: set[int], server_pid: int) -> list[int]:
    """Return live formula-worker PIDs that are still children of *server_pid* or reparented orphans from *candidate_pids*."""
    return _alive_worker_pids(candidate_pids, server_pid, _FORMULA_WORKER_MARKER)


def alive_vision_worker_pids(candidate_pids: set[int], server_pid: int) -> list[int]:
    """Return live vision-worker PIDs that are still children of *server_pid* or reparented orphans from *candidate_pids*."""
    return _alive_worker_pids(candidate_pids, server_pid, _VISION_WORKER_MARKER)


def _kill_vision_workers(server_pid: int) -> None:
    """SIGKILL the server's vision worker children (Linux /proc)."""
    for pid in vision_worker_pids(server_pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)


def _proc_snapshot(server_pid: int) -> tuple[dict[str, int], list[int], list[int]]:
    """Read worker counts, open fd count, and thread count for *server_pid* from ``/proc/<pid>``."""
    worker_pids = formula_worker_pids(server_pid)
    vis_pids = vision_worker_pids(server_pid)
    fds = len(list(Path(f"/proc/{server_pid}/fd").iterdir()))
    threads = len(list(Path(f"/proc/{server_pid}/task").iterdir()))
    return (
        {
            "pid": server_pid,
            "workers": len(worker_pids),
            "vision_workers": len(vis_pids),
            "fds": fds,
            "threads": threads,
        },
        worker_pids,
        vis_pids,
    )


# =============================================================================
# Live Mix Runner
# =============================================================================


@dataclass
class CheckFailure:
    """One failed invariant from :func:`check_record` with the relevant slice of the record."""

    check: str
    workbook: str | None
    message: str
    relevant_lines: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MixSummary:
    """One-screen summary of a completed real-service mix run."""

    seed: int
    seconds: float
    workbooks: int
    record_path: Path
    requests_per_route: dict[str, int]
    http_503_count: int
    trouble_per_kind: dict[str, int]
    quiet_points_checked: int
    health_probes: int
    health_max_ms: float
    proc_start: dict[str, int]
    proc_idle: dict[str, int]
    workers_after_stop: int
    distinct_worker_pids: int
    failures: list[CheckFailure]
    rough_per_kind: dict[str, int] = field(default_factory=dict)
    ocr_per_op: dict[str, int] = field(default_factory=dict)
    ocr_503_count: int = 0
    vision_workers_after_stop: int = 0


class _MixCoordinator:
    """Coordinates quiet-point pauses across workbook, execute, and troublemaker threads."""

    def __init__(self, workbook_ids: list[str], non_wb_count: int) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._non_wb_count = non_wb_count
        self._wb_count = len(workbook_ids)

        self.quiet_requested = threading.Event()
        self.stop_requested = threading.Event()
        self.resume_event = threading.Event()
        self.resume_event.set()
        self.quiet_go_event = threading.Event()

        self.quiet_id = 0
        self._non_wb_parked = 0
        self._wb_ready = 0
        self._wb_done = 0
        self._paused_until: dict[str, float] = {wb: 0.0 for wb in workbook_ids}

    def pause_workbook(self, wb: str, duration_sec: float) -> None:
        with self._lock:
            self._paused_until[wb] = time.monotonic() + duration_sec

    def wait_if_paused(self, wb: str) -> None:
        while not self.quiet_requested.is_set() and not self.stop_requested.is_set():
            with self._lock:
                rem = self._paused_until.get(wb, 0.0) - time.monotonic()
            if rem <= 0:
                return
            self.quiet_requested.wait(min(rem, 0.1))

    def park_non_workbook(self) -> None:
        with self._cond:
            self._non_wb_parked += 1
            self._cond.notify_all()
        self.resume_event.wait()
        with self._cond:
            self._non_wb_parked -= 1
            self._cond.notify_all()

    def wait_for_quiet_go(self) -> int:
        with self._cond:
            self._wb_ready += 1
            self._cond.notify_all()
        self.quiet_go_event.wait()
        return self.quiet_id

    def finish_workbook_quiet(self) -> None:
        with self._cond:
            self._wb_done += 1
            self._cond.notify_all()
        self.resume_event.wait()
        with self._cond:
            self._wb_ready -= 1
            self._wb_done -= 1
            self._cond.notify_all()

    def run_quiet_point(self, *, final: bool) -> int:
        with self._cond:
            self.quiet_id += 1
            qp = self.quiet_id
            self.quiet_go_event.clear()
            self.resume_event.clear()
            self.quiet_requested.set()
            while self._non_wb_parked < self._non_wb_count or self._wb_ready < self._wb_count:
                self._cond.wait(0.05)
            self.quiet_go_event.set()
            while self._wb_done < self._wb_count:
                self._cond.wait(0.05)
            if final:
                self.stop_requested.set()
            else:
                self.quiet_requested.clear()
            self.resume_event.set()
            while self._non_wb_parked > 0 or self._wb_ready > 0:
                self._cond.wait(0.05)
            return qp


def run_mix(
    *,
    seconds: float = 30.0,
    workbooks: int = 4,
    seed: int = 7,
    out_dir: Path | str | None = None,
    idle_wait_sec: float = _IDLE_WAIT_SEC,
    trouble_wait_sec: tuple[float, float] = (1.0, 5.0),
    rough: bool = False,
    rough_idle_wait_sec: float = _ROUGH_IDLE_WAIT_SEC,
    ocr: bool = False,
) -> MixSummary:
    """Run the real-service random mix, write its JSONL record, check all invariants, and return a summary."""
    target_dir = Path(out_dir) if out_dir is not None else Path(tempfile.mkdtemp(prefix="compute-mix-"))
    target_dir.mkdir(parents=True, exist_ok=True)
    record_path = target_dir / "record.jsonl"

    wb_ids = [f"wb-{idx}" for idx in range(workbooks)]
    writer = RecordWriter(record_path)
    trouble_counts: Counter[str] = Counter()
    rough_counts: Counter[str] = Counter()
    rough_lock = threading.Lock()
    ocr_counts: Counter[str] = Counter()
    ocr_lock = threading.Lock()
    seen_worker_pids: set[int] = set()
    seen_vision_pids: set[int] = set()
    pid_lock = threading.Lock()
    quiet_points_checked = 0
    proc_start: dict[str, int] = {}
    proc_idle: dict[str, int] = {}
    workers_after_stop = 0
    vision_workers_after_stop = 0
    health_probes = 0
    health_max_ms = 0.0
    http: RecordedHttpClient | None = None

    def _record_worker_pids(pids: list[int]) -> None:
        with pid_lock:
            seen_worker_pids.update(pids)

    def _record_vision_pids(pids: list[int]) -> None:
        with pid_lock:
            seen_vision_pids.update(pids)

    writer.write(
        "header",
        seed=seed,
        seconds=seconds,
        workbooks=workbooks,
        workers=_WORKERS,
        worker_max_tasks=_WORKER_MAX_TASKS,
        shared_session=_SHARED_SESSION,
        rough=rough,
        ocr=ocr,
    )

    server = ManagedBenchmarkServer(workers=_WORKERS, worker_max_tasks=_WORKER_MAX_TASKS)
    ocr_dir: Path | None = None
    old_docling_env: str | None = None
    if ocr:
        ocr_dir = target_dir / "fake-docling"
        ocr_dir.mkdir(parents=True, exist_ok=True)
        # Drop any calls.log from an earlier run reusing --out so names like final-plain-0 do not collide.
        (ocr_dir / "calls.log").unlink(missing_ok=True)
        fake_venv_py = fake_docling.make_fake_venv(str(ocr_dir / "venv"), sys.executable)
        server.cmd = [
            fake_venv_py,
            *server.cmd[1:],
            "--ocr-workers", str(_OCR_WORKERS),
            "--ocr-timeout", str(_OCR_TIMEOUT_SEC),
            "--ocr-max-tasks", str(_OCR_MAX_TASKS),
        ]  # fmt: skip
        old_docling_env = os.environ.get(fake_docling.RUN_ENV)
        os.environ[fake_docling.RUN_ENV] = str(ocr_dir)
    try:
        with server as base_url:
            assert server.proc is not None
            server_pid = server.proc.pid
            http = RecordedHttpClient(base_url, writer)
            host, port = parse_base_url(base_url)

            # Initialize workbook clients and warm up the lazy HTTP listener pool + mirror runners
            # before taking the steady-state /proc baseline (http_server.py:RequestThreads grows
            # lazily up to peak concurrent requests and retains threads until shutdown).
            clients: dict[str, SheetClient] = {}
            wb_rngs: dict[str, random.Random] = {}
            broken_wbs: set[str] = set()
            broken_lock = threading.Lock()
            for idx, wb in enumerate(wb_ids):
                rng = random.Random(seed * 1009 + idx + 1)
                wb_rngs[wb] = rng
                transport = HttpSheetTransport(http, wb)
                client = SheetClient(
                    lambda n, _kind, r=rng: r.randrange(n),
                    time.monotonic,
                    transport,
                    threading.Lock(),
                    make_code=make_real_cell_code,
                    encode_data=encode_real_dep_data,
                    eval_cell=eval_real_cell,
                    quiet_limit_sec=_QUIET_LIMIT_SEC,
                    fault_quiet_limit_sec=_QUIET_LIMIT_SEC,
                    max_cells=_MAX_WORKBOOK_CELLS,
                    allow_transport_retry=True,
                    fast_quiet=True,
                )
                clients[wb] = client
                client.start_initial_snapshot()

            # Drain initial snapshots and run one concurrent warmup wave matching steady-state thread count.
            def _warmup_wb(wb: str) -> None:
                try:
                    c = clients[wb]
                    c.editor_done = True
                    c.last_edit_time = time.monotonic()
                    while not c.poll_once(drop_reply=False):
                        pass
                    c.resume_editing()
                except Exception as exc:
                    writer.write("client_error", workbook=wb, error=f"{type(exc).__name__}: {exc}")
                    with broken_lock:
                        broken_wbs.add(wb)

            warmup_threads: list[threading.Thread] = [
                threading.Thread(target=_warmup_wb, args=(wb,), name=f"warmup-{wb}") for wb in wb_ids
            ]
            # RequestThreads retains its daemon threads up to server.py:listener_threads.
            # With --rough, abandoned /v1/session/results long-polls stay in cond.wait() until
            # results_poll_sec expires, so warm to that cap to avoid reporting normal pool growth.
            # Stuck connections show up in the open-file count instead.
            if rough or ocr:
                pool_settings = ComputeSettings(workers=_WORKERS, ocr_workers=_OCR_WORKERS if ocr else 0)
                warmup_wave = (
                    listener_thread_count(pool_settings.threads)
                    + results_poll_permits(pool_settings)
                    + vision_permits(pool_settings)
                )
                warmup_timeout = 15.0
            else:
                warmup_wave = workbooks + 6
                warmup_timeout = 5.0
            for w_idx in range(warmup_wave):
                warmup_threads.append(
                    threading.Thread(
                        target=http.post_json,
                        args=("/v1/execute", {"code": "result = 1", "timeout_ms": int(warmup_timeout * 1000)}),
                        kwargs={"workbook": None, "timeout_sec": warmup_timeout, "req_id": f"warmup-{w_idx}"},
                        name=f"warmup-exec-{w_idx}",
                    )
                )
            for t in warmup_threads:
                t.start()
            for t in warmup_threads:
                t.join()

            time.sleep(0.2)
            proc_start, pids, vis_pids = _proc_snapshot(server_pid)
            _record_worker_pids(pids)
            _record_vision_pids(vis_pids)
            writer.write("proc", phase="start", **proc_start)

            health_monitor = HealthMonitor(base_url, interval_sec=0.1)
            health_monitor.start()

            # 2 one-shot + 2 shared + 1 troublemaker = 5 non-workbook threads.
            coord = _MixCoordinator(wb_ids, non_wb_count=5)
            shared_counter_lock = threading.Lock()
            shared_counter = 0

            def _next_shared_name() -> str:
                nonlocal shared_counter
                with shared_counter_lock:
                    shared_counter += 1
                    return f"sh_{shared_counter}"

            def workbook_loop(wb: str) -> None:
                assert http is not None
                client = clients[wb]
                rng = wb_rngs[wb]
                with broken_lock:
                    broken = wb in broken_wbs
                while not coord.stop_requested.is_set():
                    if coord.quiet_requested.is_set():
                        qp = coord.wait_for_quiet_go()
                        writer.write("quiet_start", quiet_id=qp, workbook=wb)
                        ok_quiet = False
                        if not broken:
                            deadline = time.monotonic() + _QUIET_LIMIT_SEC

                            def _run_and_settle(
                                send: Any,
                                *,
                                between: Any = None,
                            ) -> bool:
                                sent = bool(send())
                                while not sent and time.monotonic() < deadline:
                                    time.sleep(0.1)
                                    sent = bool(send())
                                if not sent:
                                    return False
                                if between is not None:
                                    between()
                                while time.monotonic() < deadline:
                                    if client.poll_once(drop_reply=False):
                                        return True
                                return False

                            try:
                                late_ok = client.send_late()
                                while not late_ok and time.monotonic() < deadline:
                                    time.sleep(0.1)
                                    late_ok = client.send_late()
                                # Probe mid-pass resets before the closing run: true repairs anything.
                                if late_ok:
                                    for probe_idx in range(_RESET_PROBES_PER_QUIET):
                                        probe_t0 = time.monotonic()

                                        def _reset_mid_pass(idx: int = probe_idx) -> None:
                                            delay = rng.uniform(0.0, _RESET_PROBE_MAX_WAIT_SEC)
                                            if delay > 0:
                                                time.sleep(delay)
                                            reset_id = f"quiet-reset-{qp}-{wb}-{idx}"
                                            http.post_json(
                                                "/v1/session/reset",
                                                {"id": reset_id},
                                                workbook=wb,
                                                timeout_sec=30.0,
                                                req_id=reset_id,
                                            )

                                        probe_quiet = _run_and_settle(
                                            client.send_recovery_run,
                                            between=_reset_mid_pass,
                                        )
                                        writer.write(
                                            "quiet_probe_end",
                                            quiet_id=qp,
                                            probe=probe_idx,
                                            workbook=wb,
                                            quiet=probe_quiet,
                                            duration_sec=round(time.monotonic() - probe_t0, 6),
                                        )
                                        if not probe_quiet:
                                            break
                                ok_quiet = _run_and_settle(lambda: client.send_late() and client.send_recovery_run())
                            except Exception as exc:
                                writer.write("client_error", workbook=wb, error=f"{type(exc).__name__}: {exc}")
                                broken = True
                                ok_quiet = False
                            client.resume_editing()
                        writer.write("quiet_end", quiet_id=qp, workbook=wb, quiet=ok_quiet)
                        coord.finish_workbook_quiet()
                        continue
                    if broken:
                        coord.quiet_requested.wait(0.1)
                        continue
                    coord.wait_if_paused(wb)
                    if coord.quiet_requested.is_set() or coord.stop_requested.is_set():
                        continue
                    try:
                        client.do_edit_step(allow_poll=True)
                    except Exception as exc:
                        writer.write("client_error", workbook=wb, error=f"{type(exc).__name__}: {exc}")
                        broken = True
                        continue
                    delay = rng.uniform(0.01, 0.06)
                    coord.quiet_requested.wait(delay)

            def oneshot_loop(worker_idx: int) -> None:
                assert http is not None
                rng = random.Random(seed * 2003 + worker_idx + 1)
                seq = 0
                while not coord.stop_requested.is_set():
                    if coord.quiet_requested.is_set():
                        coord.park_non_workbook()
                        continue
                    seq += 1
                    a = rng.randrange(1, 1000)
                    b = rng.randrange(1, 1000)
                    http.post_json(
                        "/v1/execute",
                        {"code": f"result = {a} + {b}", "timeout_ms": 5000},
                        workbook=None,
                        timeout_sec=5.0,
                        req_id=f"oneshot-{worker_idx}-{seq}",
                    )
                    coord.quiet_requested.wait(rng.uniform(0.02, 0.08))

            def shared_loop(worker_idx: int) -> None:
                assert http is not None
                rng = random.Random(seed * 3001 + worker_idx + 1)
                seq = 0
                while not coord.stop_requested.is_set():
                    if coord.quiet_requested.is_set():
                        coord.park_non_workbook()
                        continue
                    seq += 1
                    var_name = _next_shared_name()
                    code = make_shared_cell_code(var_name)
                    if worker_idx == 0:
                        # Periodically hold the shared session gate for 1.5s so thread 1's 1s
                        # deadline hits HTTP 503 WORKER_POOL_BUSY (formula_pool.py:460-466),
                        # exercising Check 4 on the live service. A worker kill can end a hold
                        # before thread 1's deadline, so repeat the hold until the run has seen
                        # a 503. Keep var_name = 1 on line 1.
                        if seq >= _BLOCKING_SHARED_FIRST and (
                            http.http_503_count == 0 or (seq - _BLOCKING_SHARED_FIRST) % _BLOCKING_SHARED_EVERY == 0
                        ):
                            code += "import time\ntime.sleep(1.5)\n"
                        timeout_ms = 10000
                    else:
                        timeout_ms = 1000
                    timeout_sec = float(clamp_timeout_ms(timeout_ms, default=30, maximum=600))
                    http.post_json(
                        "/v1/execute",
                        {"code": code, "timeout_ms": timeout_ms},
                        workbook=_SHARED_SESSION,
                        timeout_sec=timeout_sec,
                        req_id=f"shared-{worker_idx}-{seq}",
                    )
                    coord.quiet_requested.wait(rng.uniform(0.02, 0.08))

            def troublemaker_loop() -> None:
                assert http is not None
                rng = random.Random(seed * 4007 + 1)
                all_actions = ("kill", "timeout", "self_kill", "reset", "pause")
                if ocr:
                    all_actions = (*all_actions, "kill_vision")
                deck: list[str] = []
                wait_lo, wait_hi = trouble_wait_sec
                seq = 0
                while not coord.stop_requested.is_set():
                    wait_sec = rng.uniform(wait_lo, wait_hi)
                    if coord.quiet_requested.wait(wait_sec):
                        coord.park_non_workbook()
                        continue
                    if coord.stop_requested.is_set():
                        break
                    seq += 1
                    if not deck:
                        deck = list(all_actions)
                        rng.shuffle(deck)
                    action = deck.pop()
                    trouble_counts[action] += 1
                    if action == "kill":
                        _record_worker_pids(formula_worker_pids(server_pid))
                        writer.write("trouble", action="kill", workbook=None, phase="start")
                        _kill_formula_workers(server_pid)
                        writer.write("trouble", action="kill", workbook=None, phase="done")
                    elif action == "kill_vision":
                        _record_vision_pids(vision_worker_pids(server_pid))
                        writer.write("trouble", action="kill_vision", workbook=None, phase="start")
                        _kill_vision_workers(server_pid)
                        writer.write("trouble", action="kill_vision", workbook=None, phase="done")
                    elif action == "timeout":
                        timeout_ms = 1000 if rng.randrange(2) == 0 else 2000
                        timeout_sec = float(clamp_timeout_ms(timeout_ms, default=30, maximum=600))
                        writer.write("trouble", action="timeout", workbook=None, timeout_ms=timeout_ms)
                        http.post_json(
                            "/v1/execute",
                            {"code": _TIMEOUT_CELL_CODE, "timeout_ms": timeout_ms},
                            workbook=None,
                            timeout_sec=timeout_sec,
                            req_id=f"trouble-timeout-{seq}",
                        )
                    elif action == "self_kill":
                        _record_worker_pids(formula_worker_pids(server_pid))
                        writer.write("trouble", action="self_kill", workbook=None)
                        http.post_json(
                            "/v1/execute",
                            {"code": _SELF_KILL_CELL_CODE, "timeout_ms": 5000},
                            workbook=None,
                            timeout_sec=5.0,
                            req_id=f"trouble-kill-{seq}",
                        )
                    elif action == "reset":
                        target_wb = wb_ids[rng.randrange(len(wb_ids))]
                        writer.write("trouble", action="reset", workbook=target_wb)
                        http.post_json(
                            "/v1/session/reset",
                            {"id": f"trouble-reset-{seq}"},
                            workbook=target_wb,
                            timeout_sec=30.0,
                            req_id=f"trouble-reset-{seq}",
                        )
                    elif action == "pause":
                        target_wb = wb_ids[rng.randrange(len(wb_ids))]
                        pause_sec = round(rng.uniform(0.5, 2.0), 3)
                        writer.write("trouble", action="pause", workbook=target_wb, duration_sec=pause_sec)
                        coord.pause_workbook(target_wb, pause_sec)

            rough_stop = threading.Event()
            rough_threads: list[threading.Thread] = []
            if rough:

                def rough_loop(worker_idx: int) -> None:
                    rng = random.Random(seed * 5003 + worker_idx + 1)
                    deck: list[str] = []
                    seq = 0
                    prefix = f"rough-{worker_idx}"
                    while not rough_stop.is_set():
                        if not deck:
                            deck = list(ROUGH_KINDS)
                            rng.shuffle(deck)
                        action = deck.pop()
                        seq += 1
                        try:
                            rec = run_rough_action(
                                action,
                                host,
                                port,
                                rng,
                                session_prefix=prefix,
                                seq=seq,
                                large_pause_sec=0.001,
                                ocr=ocr,
                            )
                        except Exception as exc:
                            writer.write(
                                "client_error",
                                workbook=None,
                                error=f"{prefix} {action}: {type(exc).__name__}: {exc}",
                            )
                            rough_stop.wait(rng.uniform(0.05, 0.2))
                            continue
                        writer.write("rough", thread=worker_idx, **rec)
                        with rough_lock:
                            rough_counts[action] += 1
                        rough_stop.wait(rng.uniform(0.05, 0.2))

                rough_threads = [
                    threading.Thread(target=rough_loop, args=(idx,), name=f"mix-rough-{idx}")
                    for idx in range(2)
                ]

            ocr_stop = threading.Event()
            ocr_threads: list[threading.Thread] = []
            if ocr:

                def ocr_loop(worker_idx: int) -> None:
                    assert http is not None
                    rng = random.Random(seed * 6007 + worker_idx + 1)
                    seq = 0
                    while not ocr_stop.is_set():
                        seq += 1
                        op = rng.choices(_OCR_OP_NAMES, weights=_OCR_OP_WEIGHTS, k=1)[0]
                        name = f"s{seed}-ocr{worker_idx}-{seq}"
                        rid = f"ocr-{worker_idx}-{seq}"
                        plan: dict[str, Any] = {"op": op, "name": name}
                        if op == "slow":
                            plan["delay"] = round(rng.uniform(0.0, 1.5), 3)
                        elif op == "big_text":
                            plan["big_bytes"] = _OCR_BIG_TEXT_BYTES
                        timeout_ms = 1000 if rng.randrange(4) == 0 else None
                        timeout_sec = float(timeout_ms / 1000.0) if timeout_ms is not None else float(_OCR_TIMEOUT_SEC)
                        meta: dict[str, Any] = {"id": rid, "helper": "extract_text"}
                        if timeout_ms is not None:
                            meta["timeout_ms"] = timeout_ms
                        content_type, payload = encode_multipart_vision(meta, fake_docling.encode_plan(plan))
                        rec_meta: dict[str, Any] = {"id": rid, "op": op, "name": name, "timeout_ms": timeout_ms}
                        if op == "big_text":
                            rec_meta["big_bytes"] = _OCR_BIG_TEXT_BYTES
                        cut_after = rng.choice((0.05, 0.5)) if rng.randrange(5) == 0 else None
                        with ocr_lock:
                            ocr_counts[op] += 1
                        if cut_after is not None:
                            http.post_multipart_cut(
                                "/v1/vision",
                                host,
                                port,
                                content_type,
                                payload,
                                rec_meta,
                                timeout_sec=timeout_sec,
                                cut_after_sec=cut_after,
                                stop_event=ocr_stop,
                                req_id=rid,
                            )
                            continue
                        status, _parsed, _elapsed = http.post_multipart(
                            "/v1/vision",
                            content_type,
                            payload,
                            rec_meta,
                            timeout_sec=timeout_sec,
                            req_id=rid,
                        )
                        if status == 503:
                            ocr_stop.wait(rng.uniform(0.0, 0.5))

                ocr_threads = [
                    threading.Thread(target=ocr_loop, args=(idx,), name=f"mix-ocr-{idx}")
                    for idx in range(_OCR_THREADS)
                ]

            threads: list[threading.Thread] = [
                *(threading.Thread(target=workbook_loop, args=(wb,), name=f"mix-{wb}") for wb in wb_ids),
                threading.Thread(target=oneshot_loop, args=(0,), name="mix-oneshot-0"),
                threading.Thread(target=oneshot_loop, args=(1,), name="mix-oneshot-1"),
                threading.Thread(target=shared_loop, args=(0,), name="mix-shared-0"),
                threading.Thread(target=shared_loop, args=(1,), name="mix-shared-1"),
                threading.Thread(target=troublemaker_loop, name="mix-troublemaker"),
            ]
            for t in threads:
                t.start()
            for t in rough_threads:
                t.start()
            for t in ocr_threads:
                t.start()

            try:
                mix_start = time.monotonic()
                mix_end = mix_start + seconds
                next_quiet = mix_start + _QUIET_INTERVAL_SEC
                while True:
                    now = time.monotonic()
                    if now >= mix_end:
                        break
                    if next_quiet < mix_end - 1.0:
                        sleep_for = next_quiet - now
                        if sleep_for > 0:
                            time.sleep(sleep_for)
                        coord.run_quiet_point(final=False)
                        _record_worker_pids(formula_worker_pids(server_pid))
                        _record_vision_pids(vision_worker_pids(server_pid))
                        quiet_points_checked += 1
                        next_quiet = time.monotonic() + _QUIET_INTERVAL_SEC
                    else:
                        time.sleep(max(0.0, mix_end - now))
                        break
                rough_stop.set()
                ocr_stop.set()
                coord.run_quiet_point(final=True)
                _record_worker_pids(formula_worker_pids(server_pid))
                _record_vision_pids(vision_worker_pids(server_pid))
                quiet_points_checked += 1
            finally:
                rough_stop.set()
                ocr_stop.set()
                coord.stop_requested.set()
                coord.quiet_requested.clear()
                coord.quiet_go_event.set()
                coord.resume_event.set()
                for t in threads:
                    t.join()
                for t in rough_threads:
                    t.join()
                for t in ocr_threads:
                    t.join()

            wait_sec = max(idle_wait_sec, rough_idle_wait_sec) if rough else idle_wait_sec
            if wait_sec > 0:
                time.sleep(wait_sec)
            proc_idle, idle_pids, idle_vis_pids = _proc_snapshot(server_pid)
            _record_worker_pids(idle_pids)
            _record_vision_pids(idle_vis_pids)
            writer.write("proc", phase="idle", **proc_idle)

            if ocr:
                # Cut pictures hold their vision permits until they finish or time out (up to 3 s),
                # so send the final plain checks after the idle wait to avoid spurious 503s.
                for idx in range(_OCR_FINAL_PLAIN_COUNT):
                    name = f"final-plain-{idx}"
                    rid = f"ocr-final-{idx}"
                    meta = {"id": rid, "helper": "extract_text", "timeout_ms": 10000}
                    content_type, payload = encode_multipart_vision(meta, fake_docling.encode_plan({"op": "work", "name": name}))
                    http.post_multipart(
                        "/v1/vision",
                        content_type,
                        payload,
                        {"id": rid, "op": "work", "name": name, "timeout_ms": 10000},
                        timeout_sec=10.0,
                        req_id=rid,
                        final_plain=True,
                    )
                # The final pictures may respawn a vision worker; record it so post-stop orphan checks see it.
                _record_vision_pids(vision_worker_pids(server_pid))

            if rough:
                barrier = threading.Barrier(_ROUGH_PROBE_COUNT)
                probe_results: list[dict[str, Any]] = [{} for _ in range(_ROUGH_PROBE_COUNT)]

                def _probe(idx: int) -> None:
                    assert http is not None
                    rid = f"rough-probe-{idx}"
                    barrier.wait()
                    status, parsed, elapsed = http.post_json(
                        "/v1/execute",
                        {"id": rid, "code": "result = 1", "timeout_ms": int(_ROUGH_PROBE_LIMIT_SEC * 1000)},
                        timeout_sec=_ROUGH_PROBE_LIMIT_SEC,
                        req_id=rid,
                    )
                    ok = (
                        status == 200
                        and isinstance(parsed, dict)
                        and parsed.get("status") == "ok"
                        and parsed.get("id") == rid
                        and elapsed <= _ROUGH_PROBE_LIMIT_SEC
                    )
                    probe_results[idx] = {
                        "req_id": rid,
                        "status": status,
                        "duration_sec": elapsed,
                        "id": parsed.get("id") if isinstance(parsed, dict) else None,
                        "ok": ok,
                    }

                probe_threads = [
                    threading.Thread(target=_probe, args=(idx,), name=f"mix-rough-probe-{idx}")
                    for idx in range(_ROUGH_PROBE_COUNT)
                ]
                for t in probe_threads:
                    t.start()
                for t in probe_threads:
                    t.join()
                writer.write("rough_probe", results=probe_results)

            health_monitor.stop()
            health_probes = health_monitor.probes_total
            health_max_ms = round(health_monitor.max_ms, 3)
            writer.write(
                "health",
                probes_total=health_monitor.probes_total,
                probes_failed=health_monitor.probes_failed,
                max_ms=health_max_ms,
                p95_ms=round(health_monitor.p95_ms, 3),
                failures=list(health_monitor.failures[:10]),
            )

        # Wait briefly for OS process table to reap stopped worker children.
        reap_deadline = time.monotonic() + 2.0
        with pid_lock:
            candidates = set(seen_worker_pids)
            vis_candidates = set(seen_vision_pids)
        remaining = alive_formula_worker_pids(candidates, server_pid)
        vis_remaining = alive_vision_worker_pids(vis_candidates, server_pid) if ocr else []
        while (remaining or vis_remaining) and time.monotonic() < reap_deadline:
            time.sleep(0.05)
            remaining = alive_formula_worker_pids(candidates, server_pid)
            vis_remaining = alive_vision_worker_pids(vis_candidates, server_pid) if ocr else []
        workers_after_stop = len(remaining)
        vision_workers_after_stop = len(vis_remaining)
        stopped_fields: dict[str, Any] = {
            "phase": "stopped",
            "pid": server_pid,
            "workers": workers_after_stop,
            "remaining_pids": remaining,
        }
        if ocr:
            stopped_fields["vision_workers"] = vision_workers_after_stop
            stopped_fields["vision_remaining_pids"] = vis_remaining
        writer.write("proc", **stopped_fields)
        if ocr and ocr_dir is not None:
            writer.write("ocr_log", events=[row for row in read_log(str(ocr_dir)) if row.get("event") == "convert"])
    finally:
        if ocr:
            if old_docling_env is None:
                os.environ.pop(fake_docling.RUN_ENV, None)
            else:
                os.environ[fake_docling.RUN_ENV] = old_docling_env
        writer.close()

    print(f"Checking record {record_path}...", flush=True)
    failures = check_record(record_path)
    with pid_lock:
        distinct_pids = len(seen_worker_pids)
    with rough_lock:
        rough_snapshot = dict(sorted(rough_counts.items()))
    with ocr_lock:
        ocr_snapshot = dict(sorted(ocr_counts.items()))
    return MixSummary(
        seed=seed,
        seconds=seconds,
        workbooks=workbooks,
        record_path=record_path,
        requests_per_route=dict(sorted(http.route_counts.items())) if http is not None else {},
        http_503_count=http.http_503_count if http is not None else 0,
        trouble_per_kind=dict(sorted(trouble_counts.items())),
        quiet_points_checked=quiet_points_checked,
        health_probes=health_probes,
        health_max_ms=health_max_ms,
        proc_start=proc_start,
        proc_idle=proc_idle,
        workers_after_stop=workers_after_stop,
        distinct_worker_pids=distinct_pids,
        failures=failures,
        rough_per_kind=rough_snapshot,
        ocr_per_op=ocr_snapshot,
        ocr_503_count=http.ocr_503_count if http is not None else 0,
        vision_workers_after_stop=vision_workers_after_stop,
    )


# =============================================================================
# Offline Record Checker (Checks 1–6)
# =============================================================================


def _to_pos(raw: Any) -> CellPos:
    return (int(raw[0]), int(raw[1]), int(raw[2]))


@dataclass
class _WorkbookCheckState:
    cells: dict[CellPos, ClientCell] = field(default_factory=dict)
    values: dict[CellPos, tuple[str, Any]] = field(default_factory=dict)
    init_script: str | None = None
    highest_seq: int = 0
    full_resend_floor: int = 0
    # Maps seq -> pass_id only; a move rekeys session.results in sync (compute_service/formula_mirror.py),
    # so a re-polled seq legitimately carries the moved cell position.
    seq_history: dict[int, int] = field(default_factory=dict)
    pending_polls: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_syncs: dict[str, dict[str, Any]] = field(default_factory=dict)
    quiet_starts: dict[int, float] = field(default_factory=dict)
    recent_lines: list[dict[str, Any]] = field(default_factory=list)

    def remember(self, rec: dict[str, Any]) -> None:
        self.recent_lines.append(rec)
        if len(self.recent_lines) > _MAX_FAILURE_LINES:
            del self.recent_lines[:-_MAX_FAILURE_LINES]


@dataclass
class _SharedCall:
    req_rec: dict[str, Any]
    rep_rec: dict[str, Any]
    req_counter: int
    rep_counter: int
    workbook: str
    defined_name: str
    http_status: int
    ok: bool
    seen_names: set[str]
    session_reset: bool


def _apply_sync_to_state(st: _WorkbookCheckState, body: dict[str, Any]) -> None:
    partial = bool(body.get("partial", False))
    ops = body.get("ops") or []
    if not partial:
        st.cells.clear()
        st.values.clear()
        st.full_resend_floor = st.highest_seq
        st.seq_history.clear()
        for raw_op in ops:
            if raw_op.get("op") == "set":
                pos = _to_pos(raw_op["cell"])
                deps = tuple(_to_pos(p) for p in raw_op.get("waits_on") or ())
                st.cells[pos] = ClientCell(code=str(raw_op["code"]), deps=deps)
    else:
        moves: dict[CellPos, CellPos] = {}
        for raw_op in ops:
            if raw_op.get("op") == "move":
                moves[_to_pos(raw_op["from"])] = _to_pos(raw_op["to"])
        # Match formula_mirror._stage_mirror: process ops in order, applying all moves at the first move.
        moves_applied = False
        for raw_op in ops:
            kind = raw_op.get("op")
            if kind == "move":
                if moves_applied or not moves:
                    continue
                moves_applied = True
                new_cells: dict[CellPos, ClientCell] = {}
                for pos, cell in st.cells.items():
                    dst = moves.get(pos, pos)
                    new_deps = tuple(sorted(moves.get(d, d) for d in cell.deps))
                    new_cells[dst] = ClientCell(code=cell.code, deps=new_deps)
                st.cells = new_cells
                st.values = {moves.get(pos, pos): val for pos, val in st.values.items()}
            elif kind == "delete":
                pos = _to_pos(raw_op["cell"])
                st.cells.pop(pos, None)
                st.values.pop(pos, None)
            elif kind == "set":
                pos = _to_pos(raw_op["cell"])
                deps = tuple(_to_pos(p) for p in raw_op.get("waits_on") or ())
                st.cells[pos] = ClientCell(code=str(raw_op["code"]), deps=deps)
    raw_init = body.get("init_script")
    st.init_script = raw_init.strip() if isinstance(raw_init, str) and raw_init.strip() else None


def _check_shared_names(
    session_exec_calls: list[_SharedCall],
    shared_session: str,
    kill_windows: list[tuple[int, int]],
) -> list[CheckFailure]:
    """Check 3: a shared-session call sees every earlier finished call's name unless session_reset or a kill occurred in between."""
    failures: list[CheckFailure] = []
    shared_calls = [c for c in session_exec_calls if c.workbook == shared_session]
    ok_shared = [c for c in shared_calls if c.ok]
    # A kill window (start, end) and a session_reset reply (start == end) both lose the session's names.
    losses = sorted([*kill_windows, *((c.rep_counter, c.rep_counter) for c in shared_calls if c.session_reset)])
    loss_idx = 0
    # Latest end of any loss that starts before call_b's reply. An earlier call that starts
    # below it may have lost its name. Calls are appended in reply order (RecordWriter writes
    # counters under one lock), so call_b.rep_counter only grows, this floor only advances,
    # and a dropped call never needs checking again.
    last_loss_end = 0
    survivors: list[_SharedCall] = []

    for call_b in ok_shared:
        while loss_idx < len(losses) and losses[loss_idx][0] < call_b.rep_counter:
            last_loss_end = max(last_loss_end, losses[loss_idx][1])
            loss_idx += 1
        survivors = [c for c in survivors if c.req_counter >= last_loss_end]

        if not call_b.session_reset:
            for call_a in survivors:
                if call_a.rep_counter >= call_b.req_counter:
                    continue
                if call_a.defined_name in call_b.seen_names:
                    continue
                slice_lines = [
                    line
                    for c in shared_calls
                    if call_a.req_counter <= c.rep_counter <= call_b.rep_counter
                    for line in (c.req_rec, c.rep_rec)
                ]
                failures.append(
                    CheckFailure(
                        check="check3_shared_names",
                        workbook=shared_session,
                        message=(
                            f"Shared call {call_b.req_rec['req_id']} missed name {call_a.defined_name!r} "
                            f"from earlier finished call {call_a.req_rec['req_id']} without session_reset or kill"
                        ),
                        relevant_lines=slice_lines[-_MAX_FAILURE_LINES:],
                    )
                )
                break

        survivors.append(call_b)
    return failures


def _check_503_never_ran(session_exec_calls: list[_SharedCall]) -> list[CheckFailure]:
    """Check 4: after an HTTP 503, no later call in that session finds the name."""
    failures: list[CheckFailure] = []
    calls_503 = [c for c in session_exec_calls if c.http_status == 503 and c.defined_name]
    for c503 in calls_503:
        for later in session_exec_calls:
            if later.workbook != c503.workbook or not later.ok:
                continue
            if later.rep_counter > c503.req_counter and c503.defined_name in later.seen_names:
                failures.append(
                    CheckFailure(
                        check="check4_503_never_ran",
                        workbook=c503.workbook,
                        message=(
                            f"Name {c503.defined_name!r} from HTTP 503 call {c503.req_rec['req_id']} "
                            f"appeared in later call {later.req_rec['req_id']}"
                        ),
                        relevant_lines=[c503.req_rec, c503.rep_rec, later.req_rec, later.rep_rec],
                    )
                )
                break
    return failures


def _check_rough_records(records: list[dict[str, Any]], *, ocr: bool = False) -> list[CheckFailure]:
    """Check rough connection records and post-rough concurrent probe replies."""
    failures: list[CheckFailure] = []
    rough_recs = [r for r in records if r.get("kind") == "rough"]
    probe_recs = [r for r in records if r.get("kind") == "rough_probe"]
    if not rough_recs and not probe_recs:
        return failures

    for rec in rough_recs:
        action = str(rec.get("action") or "")
        reqs: list[dict[str, Any]] = list(rec.get("requests") or ())
        reps: list[dict[str, Any]] = list(rec.get("replies") or ())
        if rec.get("complete"):
            if len(reps) != len(reqs):
                failures.append(
                    CheckFailure(
                        check="check_rough_complete",
                        workbook=None,
                        message=f"Rough {action} expected {len(reqs)} replies, got {len(reps)}",
                        relevant_lines=[rec],
                    )
                )
                continue
            for idx, (req, rep) in enumerate(zip(reqs, reps)):
                if rep.get("closed") or not rep.get("well_formed"):
                    failures.append(
                        CheckFailure(
                            check="check_rough_complete",
                            workbook=None,
                            message=(
                                f"Rough {action} reply[{idx}] for {req.get('route')} was not well-formed "
                                f"(closed={rep.get('closed')}, status={rep.get('status')}, error={rep.get('error')})"
                            ),
                            relevant_lines=[rec],
                        )
                    )
                    break
                status = int(rep.get("status", 0))
                # With OCR on, the rough picture has no image part so /v1/vision answers 400 (or 503 when full) with the id.
                if 400 <= status <= 499 and not (ocr and req.get("route") == "/v1/vision" and status == 400):
                    failures.append(
                        CheckFailure(
                            check="check_rough_complete",
                            workbook=None,
                            message=(
                                f"Rough {action} reply[{idx}] for {req.get('route')} returned HTTP {status}"
                            ),
                            relevant_lines=[rec],
                        )
                    )
                    break
                if req.get("expects_id"):
                    if rep.get("id") != req.get("req_id"):
                        failures.append(
                            CheckFailure(
                                check="check_rough_complete",
                                workbook=None,
                                message=(
                                    f"Rough {action} reply[{idx}] id mismatch: "
                                    f"got {rep.get('id')!r}, expected {req.get('req_id')!r}"
                                ),
                                relevant_lines=[rec],
                            )
                        )
                        break
                elif req.get("route") == "/health":
                    if rep.get("json_status") != "healthy":
                        failures.append(
                            CheckFailure(
                                check="check_rough_complete",
                                workbook=None,
                                message=(
                                    f"Rough {action} reply[{idx}] for /health had json_status={rep.get('json_status')!r}"
                                ),
                                relevant_lines=[rec],
                            )
                        )
                        break
                elif req.get("route") == "/v1/vision":
                    got_id = rep.get("id")
                    if got_id != req.get("req_id") and (got_id is not None or status != 501):
                        failures.append(
                            CheckFailure(
                                check="check_rough_complete",
                                workbook=None,
                                message=(
                                    f"Rough {action} reply[{idx}] for /v1/vision unexpected reply: "
                                    f"status={status}, got id={got_id!r}, expected {req.get('req_id')!r}"
                                ),
                                relevant_lines=[rec],
                            )
                        )
                        break
                # Only require ~5 MB on ok replies; a concurrent worker kill legitimately produces an error reply.
                if (
                    action == "slow_large_read"
                    and rep.get("json_status") == "ok"
                    and int(rep.get("body_len", 0)) < _LARGE_REPLY_MIN_BYTES
                ):
                    failures.append(
                        CheckFailure(
                            check="check_rough_complete",
                            workbook=None,
                            message=(
                                f"Rough slow_large_read body too small: {rep.get('body_len')} < {_LARGE_REPLY_MIN_BYTES}"
                            ),
                            relevant_lines=[rec],
                        )
                    )
                    break
        else:
            if action == "silent_burst" and int(rec.get("errors", 0)) != 0:
                failures.append(
                    CheckFailure(
                        check="check_rough_incomplete",
                        workbook=None,
                        message=f"Rough silent_burst had {rec.get('errors')} connect error(s)",
                        relevant_lines=[rec],
                    )
                )
            elif action == "poll_hangup" and rec.get("sync_status") != 200:
                failures.append(
                    CheckFailure(
                        check="check_rough_incomplete",
                        workbook=None,
                        message=f"Rough poll_hangup setup sync failed with status={rec.get('sync_status')!r}",
                        relevant_lines=[rec],
                    )
                )
            for idx, rep in enumerate(reps):
                expected_id = reqs[idx].get("req_id") if idx < len(reqs) else None
                got_id = rep.get("id")
                if got_id is not None and got_id != expected_id:
                    failures.append(
                        CheckFailure(
                            check="check_rough_incomplete",
                            workbook=None,
                            message=f"Rough {action} reply[{idx}] id mismatch: got {got_id!r}, expected {expected_id!r}",
                            relevant_lines=[rec],
                        )
                    )
                    break
                if not rep.get("closed"):
                    status = int(rep.get("status", 0))
                    is_error = bool(rep.get("well_formed")) and (status >= 400 or rep.get("json_status") == "error")
                    if not is_error:
                        failures.append(
                            CheckFailure(
                                check="check_rough_incomplete",
                                workbook=None,
                                message=(
                                    f"Rough {action} reply[{idx}] expected error or closed connection, "
                                    f"got HTTP {status} (well_formed={rep.get('well_formed')}, json_status={rep.get('json_status')!r})"
                                ),
                                relevant_lines=[rec],
                            )
                        )
                        break

    for rec in probe_recs:
        results = list(rec.get("results") or ())
        if len(results) != _ROUGH_PROBE_COUNT:
            failures.append(
                CheckFailure(
                    check="check_rough_probe",
                    workbook=None,
                    message=f"Post-rough probe expected {_ROUGH_PROBE_COUNT} results, got {len(results)}",
                    relevant_lines=[rec],
                )
            )
            continue
        bad = [r for r in results if not r.get("ok")]
        if bad:
            failures.append(
                CheckFailure(
                    check="check_rough_probe",
                    workbook=None,
                    message=f"Post-rough concurrent probe had {len(bad)} failed/slow replies: {bad}",
                    relevant_lines=[rec],
                )
            )
    return failures


def _check_vision_records(records: list[dict[str, Any]], *, ocr: bool = False) -> list[CheckFailure]:
    """Check /v1/vision replies, 503 timing/non-execution, duplicate converts, final plain pictures, and sync latency."""
    failures: list[CheckFailure] = []
    vision_reqs: dict[str, dict[str, Any]] = {}
    vision_reps: list[dict[str, Any]] = []
    convert_counts: Counter[str] = Counter()
    has_ocr_log = False

    for rec in records:
        kind = rec.get("kind")
        if kind == "req" and rec.get("route") == "/v1/vision":
            vision_reqs[str(rec["req_id"])] = rec
        elif kind == "reply" and rec.get("route") == "/v1/vision":
            vision_reps.append(rec)
        elif kind == "ocr_log":
            has_ocr_log = True
            for ev in rec.get("events") or ():
                if ev.get("event") == "convert":
                    convert_counts[str(ev.get("name") or "")] += 1

    if not ocr and not vision_reqs and not vision_reps and not has_ocr_log:
        return failures

    dupes = {name: count for name, count in sorted(convert_counts.items()) if count > 1}
    if dupes:
        failures.append(
            CheckFailure(
                check="check_vision_no_duplicate",
                workbook=None,
                message=f"Picture ran more than once in OCR worker: {dupes}",
                relevant_lines=[{"dupes": dupes}],
            )
        )

    final_plain_ok = 0
    for rep in vision_reps:
        rid = str(rep["req_id"])
        req = vision_reqs.get(rid)
        rbody = rep.get("reply")
        rel = [r for r in (req, rep) if r is not None]
        if rep.get("cut"):
            if isinstance(rbody, dict) and rbody.get("error"):
                failures.append(
                    CheckFailure(
                        check="check_vision_cut",
                        workbook=None,
                        message=f"Cut /v1/vision request {rid} failed to send: {rbody['error']!r}",
                        relevant_lines=rel,
                    )
                )
            continue
        meta = (req.get("body") or {}) if req is not None else {}
        name = str(meta.get("name") or "")
        op = str(meta.get("op") or "")
        big_bytes = int(meta.get("big_bytes") or 0)
        final_plain = bool(req.get("final_plain")) if req is not None else False
        status = int(rep.get("status", 0))
        duration = float(rep.get("duration_sec", 0.0))
        got_id = rbody.get("id") if isinstance(rbody, dict) else None
        code = str(rbody.get("code") or "") if isinstance(rbody, dict) else ""

        if got_id != rid:
            failures.append(
                CheckFailure(
                    check="check_vision_reply",
                    workbook=None,
                    message=f"/v1/vision reply id mismatch for {rid}: got {got_id!r}",
                    relevant_lines=rel,
                )
            )

        if status == 503:
            err_msg = str(rbody.get("error") or "") if isinstance(rbody, dict) else ""
            # Permit rejections fail fast with timeout=0 (_gated); a request that holds one of the
            # vision_permits waits up to its timeout_ms for a worker lease (VisionProcessPool.execute),
            # where a spawn or pipe failure can also end with 503 after the wait.
            is_post_permit_503 = (
                err_msg == "All vision workers are currently busy and request timed out waiting for worker lease."
                or code in (ec.WORKER_SPAWN_FAILED, ec.WORKER_PIPE_BROKEN)
            )
            req_timeout = float(req["timeout_sec"]) if req is not None else float(_OCR_TIMEOUT_SEC)
            limit_503 = req_timeout + _OCR_503_LIMIT_SEC if is_post_permit_503 else _OCR_503_LIMIT_SEC
            if duration > limit_503:
                failures.append(
                    CheckFailure(
                        check="check_vision_503",
                        workbook=None,
                        message=f"/v1/vision 503 for {rid} took {duration:.3f}s > {limit_503:.1f}s",
                        relevant_lines=rel,
                    )
                )
            if name and convert_counts.get(name, 0) > 0:
                failures.append(
                    CheckFailure(
                        check="check_vision_503",
                        workbook=None,
                        message=f"/v1/vision 503 picture {name!r} ({rid}) actually ran in worker",
                        relevant_lines=rel,
                    )
                )

        is_ok = status == 200 and isinstance(rbody, dict) and rbody.get("status") == "ok"
        if is_ok:
            full_text = str(rbody.get("full_text") or "")
            if op and op not in _OCR_OK_OPS:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"/v1/vision fault op {op!r} ({rid}) unexpectedly succeeded",
                        relevant_lines=rel,
                    )
                )
            elif name and name not in full_text:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"/v1/vision reply for {rid} lost its text {name!r}",
                        relevant_lines=rel,
                    )
                )
            elif op == "big_text" and big_bytes and len(full_text) < big_bytes:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"/v1/vision big_text reply for {rid} truncated: {len(full_text)} < {big_bytes}",
                        relevant_lines=rel,
                    )
                )
            elif ocr and name and convert_counts.get(name, 0) == 0:
                failures.append(
                    CheckFailure(
                        check="check_vision_no_duplicate",
                        workbook=None,
                        message=f"/v1/vision ok picture {name!r} ({rid}) has no convert line in ocr_log",
                        relevant_lines=rel,
                    )
                )
            elif final_plain and got_id == rid:
                final_plain_ok += 1
        else:
            err_text = str((rbody.get("error") or "") if isinstance(rbody, dict) else "").strip()
            if not err_text:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"/v1/vision error reply for {rid} (status={status}) had no error text",
                        relevant_lines=rel,
                    )
                )
            elif rbody.get("status") != "error" or 400 <= status <= 499 or status == 501 or code == ec.INTERNAL_ERROR:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"/v1/vision unexpected error for {rid}: status={status}, json_status={rbody.get('status')!r}, code={code!r}, error={err_text!r}",
                        relevant_lines=rel,
                    )
                )
            elif final_plain:
                failures.append(
                    CheckFailure(
                        check="check_vision_reply",
                        workbook=None,
                        message=f"Final plain /v1/vision picture {rid} failed: status={status}, error={err_text!r}",
                        relevant_lines=rel,
                    )
                )

    if ocr:
        if final_plain_ok < _OCR_FINAL_PLAIN_COUNT:
            failures.append(
                CheckFailure(
                    check="check_vision_reply",
                    workbook=None,
                    message=f"Expected {_OCR_FINAL_PLAIN_COUNT} final plain pictures to succeed, got {final_plain_ok}",
                    relevant_lines=[],
                )
            )
        for rec in records:
            if rec.get("kind") == "reply" and rec.get("route") == "/v1/session/sync":
                dur = float(rec.get("duration_sec", 0.0))
                if dur > _OCR_SYNC_LIMIT_SEC:
                    failures.append(
                        CheckFailure(
                            check="check_vision_sync_latency",
                            workbook=rec.get("workbook") if isinstance(rec.get("workbook"), str) else None,
                            message=(
                                f"/v1/session/sync {rec.get('req_id')} took {dur:.3f}s > "
                                f"{_OCR_SYNC_LIMIT_SEC:.1f}s while OCR was active"
                            ),
                            relevant_lines=[rec],
                        )
                    )

    return failures


def _check_quiet_match(
    st: _WorkbookCheckState,
    wb: str,
    label: str,
    *,
    quiet: bool,
    elapsed: float,
) -> list[CheckFailure]:
    if not quiet or elapsed > _QUIET_LIMIT_SEC:
        return [
            CheckFailure(
                check="check2_answers_and_seq",
                workbook=wb,
                message=f"{label} did not settle within {_QUIET_LIMIT_SEC:.0f}s (quiet={quiet}, elapsed={elapsed:.3f}s)",
                relevant_lines=list(st.recent_lines[-_MAX_FAILURE_LINES:]),
            )
        ]
    missing = [pos for pos in sorted(st.cells) if pos not in st.values]
    if missing:
        return [
            CheckFailure(
                check="check2_answers_and_seq",
                workbook=wb,
                message=f"{label} left cells missing an answer: {missing}",
                relevant_lines=list(st.recent_lines[-_MAX_FAILURE_LINES:]),
            )
        ]
    expected = plain_run(
        st.cells,
        st.init_script,
        eval_cell=eval_real_cell,
        encode_data=encode_real_dep_data,
    )
    for pos in sorted(st.cells):
        cell_status, got = st.values[pos]
        if cell_status != "ok" or got != expected[pos]:
            return [
                CheckFailure(
                    check="check1_plain_run",
                    workbook=wb,
                    message=f"{label} cell {pos} mismatch: status={cell_status!r}, got={got!r}, expected={expected[pos]!r}",
                    relevant_lines=list(st.recent_lines[-_MAX_FAILURE_LINES:]),
                )
            ]
    return []


def _check_proc_leftovers(proc_by_phase: dict[str, dict[str, Any]]) -> list[CheckFailure]:
    """Check 6: idle workers, open fds, and threads stay near start; zero workers remain after stop."""
    failures: list[CheckFailure] = []
    start_proc = proc_by_phase.get("start")
    idle_proc = proc_by_phase.get("idle")
    stopped_proc = proc_by_phase.get("stopped")
    if start_proc is not None and idle_proc is not None:
        if int(idle_proc["workers"]) > int(start_proc["workers"]):
            failures.append(
                CheckFailure(
                    check="check6_nothing_left_over",
                    workbook=None,
                    message=f"Idle worker count grew: {idle_proc['workers']} > baseline {start_proc['workers']}",
                    relevant_lines=[start_proc, idle_proc],
                )
            )
        if "vision_workers" in start_proc and "vision_workers" in idle_proc:
            if int(idle_proc["vision_workers"]) > int(start_proc["vision_workers"]):
                failures.append(
                    CheckFailure(
                        check="check6_nothing_left_over",
                        workbook=None,
                        message=(
                            f"Idle vision worker count grew: "
                            f"{idle_proc['vision_workers']} > baseline {start_proc['vision_workers']}"
                        ),
                        relevant_lines=[start_proc, idle_proc],
                    )
                )
        if int(idle_proc["fds"]) > int(start_proc["fds"]) + _PROC_SLACK:
            failures.append(
                CheckFailure(
                    check="check6_nothing_left_over",
                    workbook=None,
                    message=f"Idle open fds grew: {idle_proc['fds']} > baseline {start_proc['fds']} + {_PROC_SLACK}",
                    relevant_lines=[start_proc, idle_proc],
                )
            )
        if int(idle_proc["threads"]) > int(start_proc["threads"]) + _PROC_SLACK:
            failures.append(
                CheckFailure(
                    check="check6_nothing_left_over",
                    workbook=None,
                    message=f"Idle thread count grew: {idle_proc['threads']} > baseline {start_proc['threads']} + {_PROC_SLACK}",
                    relevant_lines=[start_proc, idle_proc],
                )
            )
    if stopped_proc is not None and int(stopped_proc.get("workers", 0)) > 0:
        failures.append(
            CheckFailure(
                check="check6_nothing_left_over",
                workbook=None,
                message=f"Worker processes left after stop: {stopped_proc['workers']} (pids={stopped_proc.get('remaining_pids')})",
                relevant_lines=[stopped_proc],
            )
        )
    if stopped_proc is not None and int(stopped_proc.get("vision_workers", 0)) > 0:
        failures.append(
            CheckFailure(
                check="check6_nothing_left_over",
                workbook=None,
                message=(
                    f"Vision worker processes left after stop: {stopped_proc['vision_workers']} "
                    f"(pids={stopped_proc.get('vision_remaining_pids')})"
                ),
                relevant_lines=[stopped_proc],
            )
        )
    return failures


def check_record(path: Path | str) -> list[CheckFailure]:
    """Read a JSONL mix record from *path* and run all six checks purely against the record."""
    records: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))

    failures: list[CheckFailure] = []
    shared_session = _SHARED_SESSION
    ocr = False
    if records and records[0].get("kind") == "header":
        shared_session = str(records[0].get("shared_session") or _SHARED_SESSION)
        ocr = bool(records[0].get("ocr", False))

    open_reqs: dict[str, dict[str, Any]] = {}
    wb_states: dict[str, _WorkbookCheckState] = {}
    exec_reqs: dict[str, dict[str, Any]] = {}
    session_exec_calls: list[_SharedCall] = []
    kill_windows: list[tuple[int, int]] = []
    open_kill_start: int | None = None
    proc_by_phase: dict[str, dict[str, Any]] = {}

    for rec in records:
        kind = rec.get("kind")
        counter = int(rec.get("counter", 0))

        if kind == "req":
            rid = str(rec["req_id"])
            open_reqs[rid] = rec
            route = rec.get("route")
            wb = rec.get("workbook")
            if route == "/v1/execute" and isinstance(wb, str) and wb:
                exec_reqs[rid] = rec
            elif isinstance(wb, str) and wb and route in ("/v1/session/sync", "/v1/session/results"):
                st = wb_states.setdefault(wb, _WorkbookCheckState())
                st.remember(rec)
                if route == "/v1/session/sync":
                    st.pending_syncs[rid] = rec
                else:
                    st.pending_polls[rid] = rec

        elif kind == "reply":
            rid = str(rec["req_id"])
            req = open_reqs.pop(rid, None)
            route = rec.get("route")
            wb = rec.get("workbook")
            status = int(rec.get("status", 0))
            duration = float(rec["duration_sec"])
            limit = float(req["timeout_sec"]) if req is not None else 30.0
            if not rec.get("cut") and (status == 0 or duration > limit + _REPLY_SLACK_SEC):
                failures.append(
                    CheckFailure(
                        check="check5_reply_timing",
                        workbook=wb if isinstance(wb, str) else None,
                        message=(
                            f"Request {rid} on {route} missed reply deadline: "
                            f"status={status}, duration={duration:.3f}s, limit={limit + _REPLY_SLACK_SEC:.1f}s"
                        ),
                        relevant_lines=[r for r in (req, rec) if r is not None],
                    )
                )

            if route == "/v1/session/reset" and rid.startswith("quiet-reset-") and status != 200:
                failures.append(
                    CheckFailure(
                        check="check_quiet_reset",
                        workbook=wb if isinstance(wb, str) else None,
                        message=f"Quiet-point reset {rid} returned status={status}",
                        relevant_lines=[r for r in (req, rec) if r is not None],
                    )
                )

            if route == "/v1/execute" and rid in exec_reqs:
                ereq = exec_reqs.pop(rid)
                ebody = ereq.get("body") or {}
                rbody = rec.get("reply")
                is_ok = status == 200 and isinstance(rbody, dict) and rbody.get("status") == "ok"
                raw_res = rbody.get("result") if is_ok and isinstance(rbody, dict) else None
                seen = {str(x) for x in raw_res} if isinstance(raw_res, list) else set()
                sess_reset = bool(isinstance(rbody, dict) and rbody.get("session_reset"))
                session_exec_calls.append(
                    _SharedCall(
                        req_rec=ereq,
                        rep_rec=rec,
                        req_counter=int(ereq.get("counter", 0)),
                        rep_counter=counter,
                        workbook=str(ereq["workbook"]),
                        defined_name=cell_var_name(str(ebody.get("code") or "")),
                        http_status=status,
                        ok=is_ok,
                        seen_names=seen,
                        session_reset=sess_reset,
                    )
                )

            if isinstance(wb, str) and wb in wb_states and route == "/v1/session/sync":
                st = wb_states[wb]
                st.remember(rec)
                sreq = st.pending_syncs.pop(rid, None)
                rbody = rec.get("reply")
                if status == 200 and isinstance(rbody, dict):
                    rstatus = rbody.get("status")
                    if rstatus == "ok" and sreq is not None:
                        _apply_sync_to_state(st, sreq.get("body") or {})
                    elif rstatus == "unknown_session":
                        st.highest_seq = 0
                        st.full_resend_floor = 0
                        st.seq_history.clear()
                        st.values.clear()

            elif isinstance(wb, str) and wb in wb_states and route == "/v1/session/results":
                st = wb_states[wb]
                st.remember(rec)
                preq = st.pending_polls.pop(rid, None)
                rbody = rec.get("reply")
                if status != 200 or not isinstance(rbody, dict) or preq is None:
                    continue
                rstatus = rbody.get("status")
                if rstatus == "unknown_session":
                    st.highest_seq = 0
                    st.full_resend_floor = 0
                    st.seq_history.clear()
                    st.values.clear()
                    continue
                if rstatus == "out_of_order":
                    st.values.clear()
                    continue

                req_after = int((preq.get("body") or {}).get("after", 0))
                items = rbody.get("results") or []
                prev_in_reply = 0
                for item in items:
                    seq = int(item["seq"])
                    pass_id = int(item["pass_id"])
                    bad_seq_reason: str | None = None
                    if seq <= prev_in_reply:
                        bad_seq_reason = f"seq {seq} not strictly greater than previous entry {prev_in_reply} in reply"
                    elif seq <= req_after:
                        bad_seq_reason = f"seq {seq} <= request after={req_after}"
                    elif seq <= st.full_resend_floor:
                        bad_seq_reason = f"seq {seq} <= full-resend floor {st.full_resend_floor}"
                    elif seq <= st.highest_seq:
                        prev_pass = st.seq_history.get(seq)
                        if prev_pass is None or prev_pass != pass_id:
                            bad_seq_reason = f"seq {seq} reused with pass_id={pass_id} != prior {prev_pass}"
                    if bad_seq_reason is not None:
                        failures.append(
                            CheckFailure(
                                check="check2_answers_and_seq",
                                workbook=wb,
                                message=bad_seq_reason,
                                relevant_lines=list(st.recent_lines[-_MAX_FAILURE_LINES:]),
                            )
                        )
                    prev_in_reply = seq
                    st.seq_history[seq] = pass_id
                    if seq > st.highest_seq:
                        st.highest_seq = seq

                if rec.get("dropped"):
                    continue

                for item in items:
                    pos = _to_pos(item["cell"])
                    cell_status = str(item["status"])
                    if cell_status == "ok":
                        st.values[pos] = ("ok", item.get("result"))
                    else:
                        st.values[pos] = (cell_status, item.get("error"))

        elif kind == "trouble":
            action = rec.get("action")
            if action == "kill":
                phase = rec.get("phase")
                if phase == "start":
                    open_kill_start = counter
                elif phase == "done":
                    start_c = open_kill_start if open_kill_start is not None else counter
                    kill_windows.append((start_c, counter))
                    open_kill_start = None

        elif kind == "client_error":
            wb = rec.get("workbook")
            if isinstance(wb, str) and wb:
                st = wb_states.setdefault(wb, _WorkbookCheckState())
                st.remember(rec)
                rel_lines = list(st.recent_lines[-_MAX_FAILURE_LINES:])
            else:
                wb = None
                rel_lines = [rec]
            failures.append(
                CheckFailure(
                    check="client_error",
                    workbook=wb,
                    message=str(rec.get("error") or "Workbook client raised an exception"),
                    relevant_lines=rel_lines,
                )
            )

        elif kind == "quiet_start":
            wb = str(rec["workbook"])
            st = wb_states.setdefault(wb, _WorkbookCheckState())
            st.remember(rec)
            st.quiet_starts[int(rec["quiet_id"])] = float(rec["t"])

        elif kind == "quiet_probe_end":
            wb = str(rec["workbook"])
            qp = int(rec["quiet_id"])
            probe = int(rec.get("probe", 0))
            st = wb_states.setdefault(wb, _WorkbookCheckState())
            st.remember(rec)
            failures.extend(
                _check_quiet_match(
                    st,
                    wb,
                    f"Quiet point {qp} reset probe {probe}",
                    quiet=bool(rec.get("quiet", True)),
                    elapsed=float(rec.get("duration_sec", 0.0)),
                )
            )

        elif kind == "quiet_end":
            wb = str(rec["workbook"])
            qp = int(rec["quiet_id"])
            st = wb_states.setdefault(wb, _WorkbookCheckState())
            st.remember(rec)
            start_t = st.quiet_starts.get(qp, float(rec["t"]))
            elapsed = float(rec["t"]) - start_t
            failures.extend(
                _check_quiet_match(
                    st,
                    wb,
                    f"Quiet point {qp}",
                    quiet=bool(rec.get("quiet", True)),
                    elapsed=elapsed,
                )
            )

        elif kind == "health":
            probes_total = int(rec.get("probes_total", 0))
            probes_failed = int(rec.get("probes_failed", 0))
            max_ms = float(rec.get("max_ms", 0.0))
            if probes_total == 0 or probes_failed > 0 or max_ms > HEALTH_LIMIT_MS:
                failures.append(
                    CheckFailure(
                        check="check5_reply_timing",
                        workbook=None,
                        message=(
                            f"/health monitor violation: probes_total={probes_total}, "
                            f"probes_failed={probes_failed}, max_ms={max_ms:.1f}ms (limit {HEALTH_LIMIT_MS:.0f}ms)"
                        ),
                        relevant_lines=[rec],
                    )
                )

        elif kind == "proc":
            phase = str(rec.get("phase") or "")
            if phase:
                proc_by_phase[phase] = rec

    if open_kill_start is not None:
        kill_windows.append((open_kill_start, records[-1]["counter"] if records else open_kill_start))

    for rid, req in open_reqs.items():
        failures.append(
            CheckFailure(
                check="check5_reply_timing",
                workbook=req.get("workbook") if isinstance(req.get("workbook"), str) else None,
                message=f"Request {rid} on {req.get('route')} never received a reply",
                relevant_lines=[req],
            )
        )

    failures.extend(_check_shared_names(session_exec_calls, shared_session, kill_windows))
    failures.extend(_check_503_never_ran(session_exec_calls))
    failures.extend(_check_proc_leftovers(proc_by_phase))
    failures.extend(_check_rough_records(records, ocr=ocr))
    failures.extend(_check_vision_records(records, ocr=ocr))
    return failures


def format_failure(failure: CheckFailure, record_path: Path | str) -> str:
    """Format one :class:`CheckFailure` with check name, workbook, up to 40 record lines, and record path."""
    header = (
        f"FAILED {failure.check} (workbook={failure.workbook})\n"
        f"Reason: {failure.message}\n"
        f"Record: {record_path}\n"
        f"Relevant lines ({min(len(failure.relevant_lines), _MAX_FAILURE_LINES)}):"
    )
    body = "\n".join(
        f"  {json.dumps(line, separators=(',', ':'))}"
        for line in failure.relevant_lines[-_MAX_FAILURE_LINES:]
    )
    return f"{header}\n{body}" if body else header


def format_summary(summary: MixSummary) -> str:
    """Render a compact one-screen summary of a mix run."""
    routes = ", ".join(f"{k}={v}" for k, v in summary.requests_per_route.items()) or "none"
    troubles = ", ".join(f"{k}={v}" for k, v in summary.trouble_per_kind.items()) or "none"
    lines = [
        f"compute_mix: seed={summary.seed} seconds={summary.seconds:.1f} workbooks={summary.workbooks}",
        f"record: {summary.record_path}",
        f"requests: {routes} (http_503={summary.http_503_count})",
        f"trouble: {troubles}",
    ]
    if summary.rough_per_kind:
        rough_str = ", ".join(f"{k}={v}" for k, v in summary.rough_per_kind.items())
        lines.append(f"rough: {rough_str}")
    if summary.ocr_per_op:
        ocr_str = ", ".join(f"{k}={v}" for k, v in summary.ocr_per_op.items())
        lines.append(f"ocr: {ocr_str} (ocr_503={summary.ocr_503_count})")
    stopped_str = f"after_stop(w={summary.workers_after_stop}"
    if summary.ocr_per_op:
        stopped_str += f", vw={summary.vision_workers_after_stop}"
    stopped_str += ")"
    lines.extend(
        [
            f"quiet_points: {summary.quiet_points_checked}  health: {summary.health_probes} probes (max {summary.health_max_ms:.1f}ms)",
            (
                f"proc: start(w={summary.proc_start.get('workers')}, fd={summary.proc_start.get('fds')}, th={summary.proc_start.get('threads')}) "
                f"idle(w={summary.proc_idle.get('workers')}, fd={summary.proc_idle.get('fds')}, th={summary.proc_idle.get('threads')}) "
                f"{stopped_str} worker_pids_seen={summary.distinct_worker_pids}"
            ),
            f"failures: {len(summary.failures)}",
        ]
    )
    for fail in summary.failures:
        lines.append(format_failure(fail, summary.record_path))
    return "\n".join(lines)


# =============================================================================
# Record-to-Scheduler Replay
# =============================================================================


@dataclass(frozen=True)
class _ReplayEvent:
    offset_sec: float
    kind: str  # "sync", "reset", "kill"
    body: dict[str, Any] | None = None


def _resolve_workbook_id(records: list[dict[str, Any]], workbook: str | int) -> str:
    wb_str = str(workbook)
    known = {
        str(r["workbook"])
        for r in records
        if r.get("kind") == "req"
        and r.get("route") == "/v1/session/sync"
        and isinstance(r.get("workbook"), str)
        and r.get("workbook")
    }
    if wb_str in known:
        return wb_str
    candidate = f"wb-{wb_str}"
    if candidate in known:
        return candidate
    raise ValueError(f"no recorded syncs for workbook {wb_str!r}; record has {sorted(known)}")


def _extract_replay_events(records: list[dict[str, Any]], wb: str, cutoff_counter: int | None) -> list[_ReplayEvent]:
    raw_events: list[tuple[float, str, dict[str, Any] | None]] = []
    for rec in records:
        counter = int(rec.get("counter", 0))
        if cutoff_counter is not None and counter > cutoff_counter:
            break
        kind = rec.get("kind")
        t = float(rec.get("t", 0.0))
        if kind == "req" and rec.get("workbook") == wb and rec.get("route") == "/v1/session/sync":
            raw_events.append((t, "sync", rec.get("body") or {}))
        elif kind == "req" and rec.get("workbook") == wb and rec.get("route") == "/v1/session/reset":
            raw_events.append((t, "reset", None))
        elif kind == "trouble" and rec.get("action") in ("kill", "self_kill") and rec.get("phase") in (None, "start"):
            raw_events.append((t, "kill", None))
    if not raw_events:
        return []
    t0 = raw_events[0][0]
    return [_ReplayEvent(offset_sec=max(0.0, t - t0), kind=k, body=b) for t, k, b in raw_events]


def _run_replay_once(
    events: list[_ReplayEvent],
    wb: str,
    seed: int,
    *,
    workers: int,
) -> None:
    span = events[-1].offset_sec if events else 0.0
    max_virtual = max(60.0, span + 30.0)
    max_steps = max(20_000, len(events) * 400)
    sync_events = [e for e in events if e.kind == "sync"]
    trouble_events = [e for e in events if e.kind in ("reset", "kill")]
    last_run_idx = max(
        (i for i, e in enumerate(events) if e.kind == "sync" and bool((e.body or {}).get("run", False))),
        default=-1,
    )
    kill_after_last_run = any(e.kind == "kill" for e in events[last_run_idx + 1 :])

    with Scheduler(random_chooser(seed), max_steps=max_steps, max_virtual_sec=max_virtual) as sched:
        # Workers busy when a kill arrived, with their tasks_executed at that moment. FakeWorker.kill()
        # rejects a busy worker, so the cell it is running reports the crash instead. The count
        # drops a mark left by a reset_session action, which finishes without asking the fault picker.
        pending_kills: dict[FakeWorker, int] = {}

        def _fault_picker(worker: FakeWorker, _payload: dict[str, Any]) -> str | None:
            return ec.WORKER_CRASHED if pending_kills.pop(worker, None) == worker.tasks_executed else None

        with simulated_service(sched, lambda wid: FakeWorker(sched, wid, fault_picker=_fault_picker, eval_cell=eval_real_cell)) as created_workers:
            settings_obj = ComputeSettings(workers=workers, results_poll_sec=0.05, idle_worker_ttl_sec=0)
            pool = FormulaProcessPool(settings=settings_obj)
            manager = GeometricSessionManager(lambda: pool, settings_obj)
            client = SheetClient(
                sched.choose,
                lambda: sched.now,
                DirectSheetTransport(manager, wb),
                sched.threading_facade().Lock(),
                make_code=make_real_cell_code,
                encode_data=encode_real_dep_data,
                eval_cell=eval_real_cell,
                quiet_limit_sec=_QUIET_LIMIT_SEC,
                fault_quiet_limit_sec=_QUIET_LIMIT_SEC,
            )

            def poller() -> None:
                while not client.poll_once(drop_reply=False):
                    pass

            def trouble_actor(ev: _ReplayEvent) -> None:
                if ev.offset_sec > 0:
                    sched.sleep(ev.offset_sec)
                if ev.kind == "reset":
                    pool.reset_session(wb, deadline=Deadline(5.0))
                elif ev.kind == "kill":
                    for w in created_workers:
                        if w.is_busy:
                            pending_kills[w] = w.tasks_executed
                        elif w.is_alive():
                            w.kill()

            def driver() -> None:
                trouble_handles = [
                    sched.spawn(lambda e=ev: trouble_actor(e), f"replay-{ev.kind}-{idx}")
                    for idx, ev in enumerate(trouble_events)
                ]
                prev_offset = 0.0
                poller_handle = None
                for idx, ev in enumerate(sync_events):
                    dt = ev.offset_sec - prev_offset
                    if dt > 0:
                        sched.sleep(dt)
                    prev_offset = ev.offset_sec
                    assert ev.body is not None
                    client.apply_recorded_sync(ev.body)
                    if idx == 0:
                        poller_handle = sched.spawn(poller, "replay-poller")

                for h in trouble_handles:
                    h.join()

                if kill_after_last_run:
                    # A kill after the last recorded run: true can leave crash errors until recalculation;
                    # run one closing recovery pass (cancelling any still-running pass) before comparing.
                    client.send_recovery_run()
                else:
                    with client.lock:
                        client.editor_done = True
                        client.last_edit_time = sched.now

                # In a cut-off record, the pass waits cell_wait_sec for each announced cell whose code never arrives.
                with client.lock:
                    client.last_edit_time += settings_obj.cell_wait_sec * sum(not cell.code for cell in client.cells.values())

                if poller_handle is not None:
                    poller_handle.join()

                # A record cut off before send_late leaves announced cells with empty code.
                client.drop_late()
                client.check_matches_plain_run()
                manager.shutdown(wait=True, timeout=5.0)
                pool.shutdown()

            sched.spawn(driver, "replay-driver")
            sched.run()


def replay_record(
    record_path: Path | str,
    workbook: str | int,
    *,
    max_orders: int = 500,
) -> tuple[int | None, str | None]:
    """Replay one workbook's recorded syncs, resets, and kills on :class:`Scheduler` for up to *max_orders* seeds.

    Returns ``(first_failing_seed, failure_message)`` or ``(None, None)`` if all orders pass.
    """
    records: list[dict[str, Any]] = []
    with Path(record_path).open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                records.append(json.loads(stripped))

    wb = _resolve_workbook_id(records, workbook)
    workers = _WORKERS
    if records and records[0].get("kind") == "header":
        workers = int(records[0].get("workers", _WORKERS))

    # Stop at the first failure on this workbook if the record already failed check_record.
    cutoff: int | None = None
    for fail in check_record(record_path):
        if fail.workbook == wb and fail.relevant_lines:
            cutoff = max(int(line.get("counter", 0)) for line in fail.relevant_lines)
            break

    events = _extract_replay_events(records, wb, cutoff)

    for seed in range(max_orders):
        try:
            _run_replay_once(events, wb, seed, workers=workers)
        except Exception as exc:
            return seed, f"{type(exc).__name__}: {exc}"
    return None, None


# =============================================================================
# CLI Entry Point
# =============================================================================


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Random mixed-workload fuzzer and replay tool for the real compute service.")
    parser.add_argument("--seconds", type=float, default=30.0, help="Duration of the live mix in seconds (default: 30)")
    parser.add_argument("--workbooks", type=int, default=4, help="Number of concurrent workbook threads (default: 4)")
    parser.add_argument("--seed", type=int, default=7, help="RNG seed for the mix (default: 7)")
    parser.add_argument("--rough", action="store_true", help="Enable two rough client threads with slow and broken connections")
    parser.add_argument("--ocr", action="store_true", help="Enable 12 OCR picture threads against fake Docling")
    parser.add_argument("--out", dest="out_dir", default=None, help="Output directory for record.jsonl")
    parser.add_argument("--replay", dest="replay_path", default=None, help="Path to a recorded JSONL file to replay")
    parser.add_argument("--workbook", default="0", help="Workbook index or session_id to replay (default: 0)")
    parser.add_argument("--max-orders", type=int, default=500, help="Maximum random scheduler orders for --replay (default: 500)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.replay_path is not None:
        try:
            seed, err = replay_record(args.replay_path, args.workbook, max_orders=args.max_orders)
        except ValueError as exc:
            parser.error(str(exc))
        if seed is None:
            print(f"Replay clean: no failing seed found in {args.max_orders} orders for workbook={args.workbook} ({args.replay_path})")
            return 0
        print(f"Replay failed on seed={seed} for workbook={args.workbook} ({args.replay_path}): {err}")
        return 1

    if args.workbooks < 1:
        parser.error("--workbooks must be at least 1")

    summary = run_mix(
        seconds=args.seconds,
        workbooks=args.workbooks,
        seed=args.seed,
        out_dir=args.out_dir,
        rough=args.rough,
        ocr=args.ocr,
    )
    print(format_summary(summary))
    return 0 if not summary.failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
