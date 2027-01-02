# WriterAgent - Compute Service Restart Test
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Restart the real compute service under mixed HTTP load via SIGTERM, SIGINT, and SIGKILL.

Drives three ``SheetClient`` workbooks and four one-shot ``/v1/execute`` threads (quick,
1-second sleep, and endless cells with a 2-second limit) across six restarts on the same
port. Set ``WRITERAGENT_COMPUTE_SEED=<seed>`` to pick the seed for the client and signal
schedule.
"""

from __future__ import annotations

from collections import Counter
import http.client
import json
from pathlib import Path
import random
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from compute_service.json_forward import (
    CellPos,
    CellResult,
    CellsResultsReply,
    CellsResultsRequest,
    CellsSyncReply,
    CellsSyncRequest,
    SetCell,
)
from scripts.benchmark_compute_service import ManagedBenchmarkServer
from tests.harness.compute_mix import (
    HttpSheetTransport,
    RecordedHttpClient,
    RecordWriter,
    alive_formula_worker_pids,
    encode_real_dep_data,
    eval_real_cell,
    formula_worker_pids,
    make_real_cell_code,
)
from tests.harness.compute_raw_client import parse_base_url
from tests.harness.compute_sim import SheetClient, eval_fake_cell
from tests.harness.order_runs import COMPUTE_SEED_ENV, kill_live_pids, resolve_seeds

_WORKERS = 3
_WORKBOOKS = 3
_PROBE_WB = "wb-probe"
_ONESHOT_THREADS = 4
_RESTARTS = 6
_MAX_WORKBOOK_CELLS = 8
_QUIET_LIMIT_SEC = 20.0
_STOP_TIMEOUT_SEC = 20.0
_WORKER_EXIT_TIMEOUT_SEC = 5.0
_REPLY_SLACK_SEC = 10.0
_SIGNAL_WAIT_RANGE = (0.2, 3.0)
_DOUBLE_SIGTERM_DELAY_RANGE = (0.05, 0.2)
_SLEEP_1_CODE = "import time\ntime.sleep(1)\nresult = 1\n"
_ENDLESS_CODE = "while True:\n    pass\n"
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGKILL)


class _RestartHttpClient(RecordedHttpClient):
    """HTTP client that records exchanges via ``RecordedHttpClient`` and flags bad replies.

    Connection errors, a missing ``Content-Length`` header, and a body cut short of its
    ``Content-Length`` count as broken connections; empty bodies with ``Content-Length: 0``,
    invalid JSON, non-object JSON, malformed HTTP replies, and silent timeouts are recorded
    as protocol errors.
    """

    def __init__(self, base_url: str, writer: RecordWriter) -> None:
        super().__init__(base_url, writer)
        self._host, self._port = parse_base_url(base_url)
        self._state_lock = threading.Lock()
        self.protocol_errors: list[str] = []
        self.unknown_session_count: Counter[str] = Counter()
        self.full_sync_count: Counter[str] = Counter()
        self.full_resend_after_unknown: Counter[str] = Counter()
        self._awaiting_full_resend: dict[str, bool] = {}

    def _record_error(self, message: str) -> None:
        with self._state_lock:
            self.protocol_errors.append(message)

    def _send_json(
        self,
        path: str,
        payload: bytes,
        *,
        timeout_sec: float,
        req_id: str,
    ) -> tuple[int, dict[str, Any] | None]:
        route = path.split("?", 1)[0]
        headers = {"Content-Type": "application/json", "Connection": "close"}
        socket_timeout = timeout_sec + _REPLY_SLACK_SEC
        t0 = time.monotonic()
        conn = http.client.HTTPConnection(self._host, self._port, timeout=socket_timeout)
        try:
            conn.request("POST", path, body=payload, headers=headers)
            resp = conn.getresponse()
            # ComputeServerHandler.cleanup_headers (compute_service/wsgi_server.py:154-159)
            # asserts Content-Length on every reply, so its absence means the headers were cut.
            if resp.getheader("Content-Length") is None:
                return 0, {"error": "missing Content-Length header"}
            raw = resp.read()
            status = int(resp.status)
        except (ConnectionError, http.client.IncompleteRead) as exc:
            # IncompleteRead means TCP closed before Content-Length bytes arrived.
            return 0, {"error": f"{type(exc).__name__}: {exc}"}
        except TimeoutError as exc:
            elapsed = round(time.monotonic() - t0, 6)
            self._record_error(f"{req_id} {route}: silence / timed out after {elapsed:.2f}s (limit={socket_timeout:.1f}s)")
            return 0, {"error": f"{type(exc).__name__}: {exc}"}
        except http.client.HTTPException as exc:
            self._record_error(f"{req_id} {route}: malformed HTTP response ({type(exc).__name__}: {exc})")
            return 0, {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            conn.close()

        if not raw:
            msg = f"empty body on HTTP {status}"
            self._record_error(f"{req_id} {route}: {msg}")
            return 0, {"error": msg}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"invalid/truncated JSON on HTTP {status}: {exc}; prefix={raw[:120]!r}"
            self._record_error(f"{req_id} {route}: {msg}")
            return 0, {"error": msg}
        if not isinstance(parsed, dict):
            msg = f"non-object JSON on HTTP {status}: {type(parsed).__name__}"
            self._record_error(f"{req_id} {route}: {msg}")
            return 0, {"error": msg}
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
        status, parsed, elapsed = super().post_json(
            route,
            body,
            workbook=workbook,
            timeout_sec=timeout_sec,
            req_id=req_id,
            dropped=dropped,
        )
        if workbook is not None and status == 200 and isinstance(parsed, dict):
            reply_status = parsed.get("status")
            if route in ("/v1/session/sync", "/v1/session/results") and reply_status == "unknown_session":
                with self._state_lock:
                    self.unknown_session_count[workbook] += 1
                    self._awaiting_full_resend[workbook] = True
            elif route == "/v1/session/sync" and body.get("partial") is False and reply_status == "ok":
                with self._state_lock:
                    self.full_sync_count[workbook] += 1
                    if self._awaiting_full_resend.get(workbook):
                        self.full_resend_after_unknown[workbook] += 1
                        self._awaiting_full_resend[workbook] = False
        return status, parsed, elapsed


def _build_restart_plan(rng: random.Random) -> list[tuple[float, signal.Signals, float | None]]:
    plan: list[tuple[float, signal.Signals, float | None]] = []
    for _idx in range(_RESTARTS):
        wait_sec = round(rng.uniform(*_SIGNAL_WAIT_RANGE), 3)
        sig = rng.choice(_SIGNALS)
        second_delay = (
            round(rng.uniform(*_DOUBLE_SIGTERM_DELAY_RANGE), 3)
            if sig == signal.SIGTERM and rng.randrange(5) == 0
            else None
        )
        plan.append((wait_sec, sig, second_delay))
    return plan


def _signal_label(sig: signal.Signals, second_delay: float | None) -> str:
    return sig.name if second_delay is None else f"{sig.name}+{sig.name}(+{second_delay:.3f}s)"


def _allowed_exit_codes(sig: signal.Signals, second_delay: float | None) -> frozenset[int]:
    if sig == signal.SIGKILL:
        return frozenset({-signal.SIGKILL})
    if second_delay is not None:
        # A second SIGTERM arriving while the service is already exiting can terminate
        # it with -SIGTERM instead of reaching _handle_shutdown (which calls os._exit(1)).
        return frozenset({0, 1, -signal.SIGTERM})
    return frozenset({0})


def _format_plan(plan: list[tuple[float, signal.Signals, float | None]]) -> str:
    parts = [f"{_signal_label(sig, second_delay)}@{wait_sec:.3f}s" for wait_sec, sig, second_delay in plan]
    return "[" + ", ".join(parts) + "]"


def _send_signal_and_wait(
    proc: subprocess.Popen[bytes],
    sig: signal.Signals,
    second_delay: float | None,
) -> None:
    try:
        proc.send_signal(sig)
    except ProcessLookupError:
        pass
    if second_delay is not None:
        time.sleep(second_delay)
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
    proc.wait(timeout=_STOP_TIMEOUT_SEC)


def _make_sheet_client(
    http: _RestartHttpClient,
    wb: str,
    wb_rng: random.Random,
) -> SheetClient:
    return SheetClient(
        lambda n, _kind, r=wb_rng: r.randrange(n),
        time.monotonic,
        HttpSheetTransport(http, wb),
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


def _recover_and_check(client: SheetClient, wb: str) -> None:
    deadline = time.monotonic() + _QUIET_LIMIT_SEC

    def _send() -> bool:
        # A full resend omits code for cells still awaiting late code, so flush them before
        # running or the recovery pass leaves them without code (status='skipped').
        return client.send_late() and client.send_recovery_run()

    sent = _send()
    while not sent and time.monotonic() < deadline:
        time.sleep(0.1)
        sent = _send()
    assert sent, f"{wb}: recovery run was never accepted within {_QUIET_LIMIT_SEC:.1f}s"
    while not client.poll_once(drop_reply=False):
        assert time.monotonic() < deadline, f"{wb}: did not go quiet within {_QUIET_LIMIT_SEC:.1f}s"
    client.check_matches_plain_run()


def test_recover_and_check_flushes_late_code_before_recovery_run() -> None:
    """Late code announced before shutdown is retried and resent before the recovery run."""

    class _ScriptedTransport:
        def __init__(self) -> None:
            self.reqs: list[CellsSyncRequest] = []
            self.dropped_late = False
            self.sent_code: dict[CellPos, str] = {}

        def sync(self, req: CellsSyncRequest) -> CellsSyncReply | None:
            self.reqs.append(req)
            if not self.dropped_late and req.ops:
                self.dropped_late = True
                return None
            for op in req.ops:
                if isinstance(op, SetCell):
                    self.sent_code[op.cell] = op.code
            return {"status": "ok", "pass_id": 2 if req.run else 1, "started": req.run, "missing": []}

        def results(self, req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            del req, drop_reply
            items: list[CellResult] = [
                {
                    "seq": seq,
                    "pass_id": 2,
                    "cell": list(pos),
                    "status": "ok",
                    "result": eval_fake_cell(self.sent_code[pos], None, None, {}),
                }
                for seq, pos in enumerate(sorted(self.sent_code), start=1)
            ]
            return {"status": "ok", "pass_id": 2, "running": False, "results": items}

    transport = _ScriptedTransport()
    client = SheetClient(
        lambda _n, _kind: 0,
        time.monotonic,
        transport,
        threading.Lock(),
        allow_transport_retry=True,
        fast_quiet=True,
    )
    with client.lock:
        client.announce_late_locked()
    (pos,) = tuple(client.cells)

    _recover_and_check(client, "wb-test")

    assert transport.sent_code == {pos: client.cells[pos].code}
    assert len(transport.reqs) == 4
    # reqs[1] is the dropped late send; reqs[2] is the retry full resend carrying the cell's code
    # before reqs[3] runs recovery.
    assert transport.reqs[1].partial and any(isinstance(op, SetCell) and op.cell == pos for op in transport.reqs[1].ops)
    assert not transport.reqs[2].partial and any(
        isinstance(op, SetCell) and op.cell == pos for op in transport.reqs[2].ops
    )
    assert transport.reqs[3].run and transport.reqs[3].ops == ()


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.timeout(180)
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="uses POSIX signals and /proc worker inspection")
def test_server_restart_under_load(tmp_path: Path) -> None:
    """Stop and restart the compute service six times under mixed load and verify recovery."""
    seed = resolve_seeds(1)[0]
    rng = random.Random(seed)
    plan = _build_restart_plan(rng)
    context = f"{COMPUTE_SEED_ENV}={seed} signals={_format_plan(plan)}"

    wb_ids = [f"wb-{idx}" for idx in range(_WORKBOOKS)]
    server = ManagedBenchmarkServer(workers=_WORKERS)
    writer = RecordWriter(tmp_path / "restart.jsonl")
    stop_event = threading.Event()
    load_threads: list[threading.Thread] = []
    client_errors: list[str] = []
    error_lock = threading.Lock()
    quick_ok_count = 0
    quick_lock = threading.Lock()
    all_seen_worker_pids: set[int] = set()
    http: _RestartHttpClient | None = None

    def _note_client_error(label: str, exc: Exception) -> None:
        with error_lock:
            client_errors.append(f"{label}: {type(exc).__name__}: {exc}")

    try:
        base_url = server.__enter__()
        http = _RestartHttpClient(base_url, writer)

        clients: dict[str, SheetClient] = {}
        wb_rngs: dict[str, random.Random] = {}
        for idx, wb in enumerate(wb_ids):
            wb_rng = random.Random(seed * 1009 + idx + 1)
            wb_rngs[wb] = wb_rng
            client = _make_sheet_client(http, wb, wb_rng)
            clients[wb] = client
            client.start_initial_snapshot()
        # Kept idle across the restarts so its next partial sync always sees unknown_session
        # rather than proactively resending after a downtime transport error.
        probe_client = _make_sheet_client(http, _PROBE_WB, random.Random(seed * 1009 + _WORKBOOKS + 1))
        probe_client.start_initial_snapshot()

        def workbook_loop(wb: str) -> None:
            client = clients[wb]
            wb_rng = wb_rngs[wb]
            while not stop_event.is_set():
                try:
                    client.do_edit_step(allow_poll=True)
                except Exception as exc:
                    _note_client_error(wb, exc)
                    return
                stop_event.wait(wb_rng.uniform(0.01, 0.06))

        def oneshot_loop(worker_idx: int) -> None:
            nonlocal quick_ok_count
            assert http is not None
            shot_rng = random.Random(seed * 2003 + worker_idx + 1)
            seq = 0
            while not stop_event.is_set():
                seq += 1
                kind = shot_rng.choice(("quick", "sleep1", "endless"))
                expected_sum: int | None = None
                if kind == "quick":
                    a = shot_rng.randrange(1, 1000)
                    b = shot_rng.randrange(1, 1000)
                    expected_sum = a + b
                    body: dict[str, Any] = {"code": f"result = {a} + {b}", "timeout_ms": 5000}
                    timeout_sec = 5.0
                elif kind == "sleep1":
                    body = {"code": _SLEEP_1_CODE, "timeout_ms": 5000}
                    timeout_sec = 5.0
                else:
                    body = {"code": _ENDLESS_CODE, "timeout_ms": 2000}
                    timeout_sec = 2.0
                try:
                    status, parsed, _elapsed = http.post_json(
                        "/v1/execute",
                        body,
                        workbook=None,
                        timeout_sec=timeout_sec,
                        req_id=f"oneshot-{worker_idx}-{seq}",
                    )
                    if expected_sum is not None and status == 200 and isinstance(parsed, dict) and parsed.get("status") == "ok":
                        assert parsed.get("result") == expected_sum, (
                            f"oneshot-{worker_idx}-{seq}: got {parsed.get('result')!r}, expected {expected_sum}"
                        )
                        with quick_lock:
                            quick_ok_count += 1
                except Exception as exc:
                    _note_client_error(f"oneshot-{worker_idx}", exc)
                    return
                stop_event.wait(shot_rng.uniform(0.02, 0.08))

        load_threads = [
            *(threading.Thread(target=workbook_loop, args=(wb,), name=f"restart-{wb}") for wb in wb_ids),
            *(
                threading.Thread(target=oneshot_loop, args=(idx,), name=f"restart-oneshot-{idx}")
                for idx in range(_ONESHOT_THREADS)
            ),
        ]
        for t in load_threads:
            t.start()

        for idx, (wait_sec, sig, second_delay) in enumerate(plan):
            time.sleep(wait_sec)
            proc = server.proc
            assert proc is not None, f"Restart {idx + 1}: server process handle is missing"
            old_pid = proc.pid
            label = _signal_label(sig, second_delay)
            assert proc.poll() is None, (
                f"Restart {idx + 1} ({label}): service pid={old_pid} exited early with code {proc.returncode}"
            )
            pids_before = set(formula_worker_pids(old_pid))
            assert pids_before, f"Restart {idx + 1} ({label}): no formula worker pids found for service pid={old_pid}"
            all_seen_worker_pids.update(pids_before)

            writer.write(
                "signal",
                restart=idx + 1,
                signal=label,
                wait_sec=wait_sec,
                pid=old_pid,
                worker_pids=sorted(pids_before),
            )
            # Check 1: service ends within 20 seconds of the signal with the expected exit code.
            try:
                _send_signal_and_wait(proc, sig, second_delay)
            except subprocess.TimeoutExpired as exc:
                raise AssertionError(
                    f"Restart {idx + 1} ({label}): service pid={old_pid} did not exit within {_STOP_TIMEOUT_SEC:.1f}s"
                ) from exc
            allowed_codes = _allowed_exit_codes(sig, second_delay)
            assert proc.returncode in allowed_codes, (
                f"Restart {idx + 1} ({label}): unexpected exit code {proc.returncode}, allowed {sorted(allowed_codes)}"
            )
            server.proc = None

            # Check 2: 5 seconds later none of its worker processes is left, after SIGKILL too.
            worker_deadline = time.monotonic() + _WORKER_EXIT_TIMEOUT_SEC
            remaining = alive_formula_worker_pids(pids_before, old_pid)
            while remaining and time.monotonic() < worker_deadline:
                time.sleep(0.05)
                remaining = alive_formula_worker_pids(pids_before, old_pid)
            assert not remaining, (
                f"Restart {idx + 1} ({label}): worker pid(s) {remaining} still alive "
                f"{_WORKER_EXIT_TIMEOUT_SEC:.1f}s after signal (recorded before signal: {sorted(pids_before)})"
            )

            # Check 3: starts again on the same port.
            restarted_url = server.__enter__()
            assert restarted_url == base_url, (
                f"Restart {idx + 1} ({label}): restarted on {restarted_url!r}, expected {base_url!r}"
            )
            writer.write(
                "restart",
                restart=idx + 1,
                url=restarted_url,
                pid=server.proc.pid if server.proc is not None else None,
            )

        stop_event.set()
        for t in load_threads:
            t.join()

        assert not client_errors, f"Load thread error(s): {client_errors}"
        assert quick_ok_count > 0, "No quick one-shot cell was answered ok"

        # Check 5: each sheet goes quiet and equals a plain run; new service returns unknown_session
        # and the client sends the whole sheet.
        for wb in wb_ids:
            _recover_and_check(clients[wb], wb)
            assert http.full_sync_count[wb] > 1, (
                f"{wb}: expected at least one full resend after restarts, got {http.full_sync_count[wb]}"
            )
        _recover_and_check(probe_client, _PROBE_WB)
        assert http.unknown_session_count[_PROBE_WB] > 0, (
            f"{_PROBE_WB}: expected unknown_session from restarted service "
            f"(unknown_session={dict(http.unknown_session_count)}, full_sync={dict(http.full_sync_count)})"
        )
        assert http.full_resend_after_unknown[_PROBE_WB] > 0, (
            f"{_PROBE_WB}: expected full sheet resend after unknown_session "
            f"(unknown_session={dict(http.unknown_session_count)}, "
            f"full_resend_after_unknown={dict(http.full_resend_after_unknown)})"
        )

        # Check 4: whole answer or broken connection, never half a JSON text and never silence.
        # Checked last so that it covers the recovery requests too.
        assert not http.protocol_errors, f"Check 4 failure(s) ({len(http.protocol_errors)})"
    except BaseException as exc:
        errors = list(http.protocol_errors) if http is not None else []
        if errors:
            context = f"{context}\nprotocol_errors ({len(errors)}): {errors[:10]}"
        if isinstance(exc, AssertionError):
            raise AssertionError(f"{context}\n{exc}") from exc
        print(context, file=sys.stderr)
        raise
    finally:
        stop_event.set()
        # Stop the service before joining so threads blocked on a hung socket break immediately.
        server.__exit__(None, None, None)
        for t in load_threads:
            t.join()
        kill_live_pids(alive_formula_worker_pids(all_seen_worker_pids, -1))
        writer.close()
