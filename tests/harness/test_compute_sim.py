# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for the compute-service simulation harness."""

from __future__ import annotations

import json
import threading
from typing import Any, cast

import pytest

from compute_service import error_codes as ec
from compute_service import formula_mirror, formula_pool, worker_base
from compute_service.config import ComputeSettings
from compute_service.formula_pool import FormulaProcessPool
from compute_service.json_forward import CellsResultsReply, CellsResultsRequest, CellsSyncReply, CellsSyncRequest, MoveCell
from plugin.framework import child_runtime
from plugin.framework.child_runtime import Deadline
from tests.harness.compute_sim import (
    DIRECT_VAR_PREFIX,
    MADE_BY,
    RETIRE_AFTER_RUN,
    SOFT_EXECUTION_TIMEOUT,
    ClientCell,
    DirectSheetTransport,
    FakeWorker,
    SheetClient,
    cell_var_name,
    eval_fake_cell,
    simulated_service,
)
from tests.harness.order_runs import (
    COMPUTE_ORDERS_ENV,
    COMPUTE_SEED_ENV,
    OrderFailure,
    OrderRun,
    planted,
    resolve_seeds,
    run_orders,
)
from tests.harness.thread_scheduler import Scheduler, random_chooser


def _decode_result(reply: dict[str, Any]) -> Any:
    return json.loads(reply["result_json"].decode("utf-8"))["result"]


def test_fake_worker_namespace_reset_init_and_kill() -> None:
    with Scheduler(random_chooser(1), max_steps=200, max_virtual_sec=60.0) as sched:
        results: list[dict[str, Any]] = []

        def driver() -> None:
            w = FakeWorker(sched, 1)
            assert w.is_alive()
            r1 = w.execute({"code": "a = 1", "session_id": "s1"}, timeout_sec=5.0)
            r2 = w.execute({"code": "b = 2", "session_id": "s1", "expect_namespace": True}, timeout_sec=5.0)
            # reset_to_init clears names without reporting namespace_created.
            r3 = w.execute({"code": "b = 2", "session_id": "s1", "reset_to_init": True, "expect_namespace": True}, timeout_sec=5.0)
            # Changed init_script starts a new table and reports namespace_created + session_reset.
            r4 = w.execute({"code": "b = 2", "session_id": "s1", "init_script": "X = 1", "expect_namespace": True}, timeout_sec=5.0)
            # action: reset_session drops the session table.
            reset_res = w.execute({"action": "reset_session", "session_id": "s1"}, timeout_sec=5.0)
            assert reset_res["status"] == "ok"
            r5 = w.execute({"code": "b = 2", "session_id": "s1", "expect_namespace": True}, timeout_sec=5.0)
            # Killing drops the child; next execute creates a fresh empty child.
            old_child = w.child
            assert old_child is not None
            w.kill()
            assert not w.is_alive()
            assert not old_child.managed.is_alive()
            r6 = w.execute({"code": "b = 2", "session_id": "s1", "expect_namespace": True}, timeout_sec=5.0)
            assert w.child is not None and w.child is not old_child
            results.extend([r1, r2, r3, r4, r5, r6])

        sched.spawn(driver, "driver")
        sched.run()

    r1, r2, r3, r4, r5, r6 = results
    assert r1["namespace_created"] is True and r1["session_reset"] is False
    assert r2["namespace_created"] is False and r2["session_reset"] is False
    assert r3["namespace_created"] is False and r3["session_reset"] is False
    # b=2 with "a" in table (r2) differs from b=2 with empty table (r3).
    assert _decode_result(r2) != _decode_result(r3)
    assert r4["namespace_created"] is True and r4["session_reset"] is True
    assert _decode_result(r4) != _decode_result(r3)
    assert r5["namespace_created"] is True and r5["session_reset"] is True
    assert _decode_result(r5) == _decode_result(r3)
    assert r6["namespace_created"] is True and r6["session_reset"] is True
    assert _decode_result(r6) == _decode_result(r3)

    # Matches eval_fake_cell directly.
    table: dict[str, str] = {}
    assert eval_fake_cell("a = 1", None, None, table) == _decode_result(r1)
    assert eval_fake_cell("b = 2", None, None, table) == _decode_result(r2)


def test_fake_worker_fault_kills_child_and_omits_result_json() -> None:
    with Scheduler(random_chooser(2), max_steps=100, max_virtual_sec=60.0) as sched:
        replies: list[dict[str, Any]] = []

        def driver() -> None:
            codes = iter([ec.WORKER_CRASHED, ec.EXECUTION_TIMEOUT])
            w = FakeWorker(sched, 1, fault_picker=lambda _w, _p: next(codes, None))
            r1 = w.execute({"code": "a = 1", "session_id": "s1"}, timeout_sec=5.0)
            assert not w.is_alive()
            r2 = w.execute({"code": "a = 1", "session_id": "s1"}, timeout_sec=5.0)
            assert not w.is_alive()
            r3 = w.execute({"code": "a = 1", "session_id": "s1"}, timeout_sec=5.0)
            assert w.is_alive()
            replies.extend([r1, r2, r3])

        sched.spawn(driver, "driver")
        sched.run()

    assert replies[0]["code"] == ec.WORKER_CRASHED and "result_json" not in replies[0]
    assert replies[1]["code"] == ec.EXECUTION_TIMEOUT and "result_json" not in replies[1]
    assert replies[2]["status"] == "ok" and "result_json" in replies[2]


def test_fake_worker_soft_timeout_retire_and_direct_var_prefix() -> None:
    with Scheduler(random_chooser(4), max_steps=100, max_virtual_sec=60.0) as sched:
        replies: list[dict[str, Any]] = []

        def driver() -> None:
            faults = iter([None, SOFT_EXECUTION_TIMEOUT, None, RETIRE_AFTER_RUN])
            w = FakeWorker(sched, 1, fault_picker=lambda _w, _p: next(faults, None))
            r1 = w.execute({"code": "a = 1", "session_id": "s1"}, timeout_sec=5.0)
            child_before = w.child
            r2 = w.execute({"code": "b = 2", "session_id": "s1", "expect_namespace": True}, timeout_sec=5.0)
            assert w.is_alive() and w.child is child_before
            # Direct variable is stored on the session but ignored when hashing later cells.
            r3 = w.execute({"code": f"{DIRECT_VAR_PREFIX}0 = 99", "session_id": "s1"}, timeout_sec=5.0)
            r4 = w.execute({"code": "b = 2", "session_id": "s1"}, timeout_sec=5.0)
            assert w.pending_exit is True
            replies.extend([r1, r2, r3, r4])

        sched.spawn(driver, "driver")
        sched.run()

    r1, r2, _r3, r4 = replies
    assert r2["code"] == ec.EXECUTION_TIMEOUT and r2["status"] == "error"
    assert "result_json" in r2 and json.loads(r2["result_json"].decode("utf-8"))["code"] == ec.EXECUTION_TIMEOUT
    assert r2["namespace_created"] is False and r2["session_reset"] is False
    table: dict[str, str] = {}
    assert eval_fake_cell("a = 1", None, None, table) == _decode_result(r1)
    assert eval_fake_cell("b = 2", None, None, table) == _decode_result(r4)


def test_fake_worker_asserts_single_thread_and_kill_safety() -> None:
    # Concurrent execute raises AssertionError.
    with pytest.raises(AssertionError, match="Concurrent execute"):
        with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:
            w = FakeWorker(sched, 1)
            sched.spawn(lambda: w.execute({"code": "a = 1"}, 5.0), "t1")
            sched.spawn(lambda: w.execute({"code": "b = 2"}, 5.0), "t2")
            sched.run()

    # Killing while another thread is inside execute without shutdown raises AssertionError.
    with pytest.raises(AssertionError, match="killed while another thread is inside"):
        with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:
            w = FakeWorker(sched, 1)

            def killer() -> None:
                sched.sleep(0.005)
                w.kill()

            sched.spawn(lambda: w.execute({"code": "a = 1"}, 5.0), "exec")
            sched.spawn(killer, "killer")
            sched.run()

    # Killing during shutdown while execute is in flight is allowed.
    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:
        w = FakeWorker(sched, 1)
        out: list[dict[str, Any]] = []

        def stop() -> None:
            sched.sleep(0.005)
            w.request_shutdown()
            w.kill()

        sched.spawn(lambda: out.append(w.execute({"code": "a = 1"}, 5.0)), "exec")
        sched.spawn(stop, "stop")
        sched.run()
        assert out[0]["code"] == ec.SERVICE_SHUTDOWN


def test_simulated_service_patches_and_restores_all_modules() -> None:
    orig_mirror_time = formula_mirror.time
    orig_pool_time = formula_pool.time
    orig_base_worker = worker_base.BaseProcessWorker
    orig_child_time = child_runtime.time

    with Scheduler(random_chooser(3), max_steps=200, max_virtual_sec=60.0) as sched:
        with simulated_service(sched) as created:
            assert formula_mirror.time is not orig_mirror_time
            assert formula_pool.time is not orig_pool_time
            assert child_runtime.time is not orig_child_time
            assert worker_base.BaseProcessWorker is not orig_base_worker

            pool = FormulaProcessPool(settings=ComputeSettings(workers=1, idle_worker_ttl_sec=0))
            assert len(created) == 1

            out: list[dict[str, Any]] = []

            def driver() -> None:
                out.append(pool.execute("a = 1", session_id="wb", deadline=Deadline(5.0)))
                pool.shutdown()

            sched.spawn(driver, "driver")
            sched.run()
            assert out[0]["status"] == "ok"

    assert formula_mirror.time is orig_mirror_time
    assert formula_pool.time is orig_pool_time
    assert worker_base.BaseProcessWorker is orig_base_worker
    assert child_runtime.time is orig_child_time


def test_planted_replaces_restores_and_checks_exact_match() -> None:
    class _Target:
        def compute(self, x: int) -> int:
            base = x + 1
            return base

    obj = _Target()
    assert obj.compute(3) == 4

    with planted(_Target, "compute", "base = x + 1", "base = x + 10"):
        assert obj.compute(3) == 13

    assert obj.compute(3) == 4

    # Missing snippet fails with a message naming owner, method, and fault.
    with pytest.raises(AssertionError, match=r"_Target\.compute.*nonexistent_snippet"):
        with planted(_Target, "compute", "nonexistent_snippet", "pass"):
            pass

    # Duplicate snippet fails with a message naming the fault.
    with pytest.raises(AssertionError, match=r"_Target\.compute.*base.*found 2 times"):
        with planted(_Target, "compute", "base", "other"):
            pass


def test_run_orders_diagnostics_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(COMPUTE_SEED_ENV, raising=False)
    monkeypatch.delenv(COMPUTE_ORDERS_ENV, raising=False)
    assert resolve_seeds(4) == [0, 1, 2, 3]

    monkeypatch.setenv(COMPUTE_ORDERS_ENV, "6")
    assert resolve_seeds(4) == [0, 1, 2, 3, 4, 5]

    monkeypatch.setenv(COMPUTE_SEED_ENV, "17")
    assert resolve_seeds(4) == [17]
    assert resolve_seeds(4, respect_env=False) == [0, 1, 2, 3]

    monkeypatch.delenv(COMPUTE_SEED_ENV, raising=False)
    monkeypatch.delenv(COMPUTE_ORDERS_ENV, raising=False)

    seen_seeds: list[int] = []

    def scenario(run: OrderRun) -> None:
        seen_seeds.append(run.seed)
        with Scheduler(random_chooser(run.seed), max_steps=100, max_virtual_sec=60.0) as sched:
            run.scheduler = sched
            run.record(f"sync(seed={run.seed}) -> ok")

            def worker() -> None:
                sched.sleep(0.01)
                if run.seed == 2:
                    raise AssertionError("checksum mismatch on (0, 1, 0)")

            sched.spawn(worker, "worker")
            sched.run()

    with pytest.raises(OrderFailure) as exc_info:
        run_orders(scenario, range(10), replay="pytest tests/harness/test_compute_sim.py::test_x")

    assert seen_seeds == [0, 1, 2]
    msg = str(exc_info.value)
    assert "seed=2" in msg
    assert "checksum mismatch on (0, 1, 0)" in msg
    assert "sync(seed=2) -> ok" in msg
    assert "worker @ time.sleep" in msg
    assert f"{COMPUTE_SEED_ENV}=2 pytest tests/harness/test_compute_sim.py::test_x" in msg


def test_full_resend_resets_highest_seq_only_for_new_session() -> None:
    class _StubTransport:
        def __init__(self) -> None:
            self.sync_replies: list[CellsSyncReply] = []
            self.result_replies: list[CellsResultsReply] = []

        def sync(self, _req: CellsSyncRequest) -> CellsSyncReply | None:
            return self.sync_replies.pop(0)

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            del drop_reply
            return self.result_replies.pop(0)

    def _sync_reply(pass_id: int) -> CellsSyncReply:
        return {"status": "ok", "pass_id": pass_id, "started": True, "missing": []}

    def _poll_reply(seq: int, pass_id: int) -> CellsResultsReply:
        entry = {"seq": seq, "pass_id": pass_id, "cell": [0, 0, 0], "status": "ok", "result": f"v{seq}"}
        return cast("CellsResultsReply", {"status": "ok", "pass_id": pass_id, "running": False, "results": [entry]})

    transport = _StubTransport()
    client = SheetClient(lambda _n, _k: 0, lambda: 0.0, transport, threading.Lock())

    transport.sync_replies.append(_sync_reply(1))
    client.start_chain_snapshot(1)
    transport.result_replies.append(_poll_reply(3, 1))
    client.poll_once()
    assert client.highest_seq == 3

    # Within one live session (pass_id >= 2), a backwards seq must still fail.
    transport.sync_replies.append(_sync_reply(2))
    client.full_resend()
    assert client.highest_seq == 3
    transport.result_replies.append(_poll_reply(1, 2))
    with pytest.raises(AssertionError, match="seq did not strictly increase: got 1 after 3"):
        client.poll_once()

    # After session expiry, a full resend starts a new session (pass_id == 1) and seq=1 is accepted.
    transport.sync_replies.append(_sync_reply(1))
    client.full_resend()
    assert client.highest_seq == 0
    transport.result_replies.append(_poll_reply(1, 1))
    client.poll_once()
    assert client.highest_seq == 1


def test_eval_fake_cell_data_only_and_made_by_check() -> None:
    ns_empty: dict[str, str] = {}
    ns_other: dict[str, str] = {"v0": "abc"}
    q_empty = eval_fake_cell("q1 = 1", b"[1]", None, ns_empty)
    q_other = eval_fake_cell("q1 = 1", b"[1]", None, ns_other)
    assert q_empty == q_other
    assert MADE_BY[q_empty] == "q1"

    v_empty = eval_fake_cell("v1 = 2", b"[1]", None, {"q1": q_empty})
    v_other = eval_fake_cell("v1 = 2", b"[1]", None, {"q1": q_empty, "v0": "abc"})
    assert v_empty != v_other
    assert MADE_BY[v_empty] == "v1"

    class _WrongDigestTransport:
        def sync(self, _req: CellsSyncRequest) -> CellsSyncReply:
            return {"status": "ok", "pass_id": 1, "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply:
            del drop_reply
            entry = {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": v_empty}
            return cast("CellsResultsReply", {"status": "ok", "pass_id": 1, "running": False, "results": [entry]})

    client = SheetClient(lambda _n, _k: 0, lambda: 0.0, _WrongDigestTransport(), threading.Lock())
    client.start_chain_snapshot(1)
    with pytest.raises(AssertionError, match=r"received value made by 'v1'"):
        client.poll_once()


def test_apply_recorded_sync_deletes_before_moves() -> None:
    class _RecordingTransport:
        def __init__(self) -> None:
            self.last_req: CellsSyncRequest | None = None

        def sync(self, req: CellsSyncRequest) -> CellsSyncReply:
            self.last_req = req
            return {"status": "ok", "pass_id": 1, "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            del drop_reply
            return None

    transport = _RecordingTransport()
    client = SheetClient(lambda _n, _k: 0, lambda: 0.0, transport, threading.Lock())
    client.start_chain_snapshot(2)
    old_row0_code = client.cells[(0, 0, 0)].code

    body = {
        "partial": True,
        "ops": [
            {"op": "delete", "cell": [0, 1, 0]},
            {"op": "move", "from": [0, 0, 0], "to": [0, 1, 0]},
        ],
        "init_script": None,
        "run": False,
        "reset": False,
    }
    assert client.apply_recorded_sync(body) is True
    assert list(client.cells) == [(0, 1, 0)]
    assert client.cells[(0, 1, 0)].code == old_row0_code
    assert transport.last_req is not None
    assert [type(op).__name__ for op in transport.last_req.ops] == ["DeleteCell", "MoveCell"]


def test_simulated_service_catches_wait_cell_timeout_with_code() -> None:
    with pytest.raises(AssertionError, match="_wait_cell_unlocked hit cell_wait_sec limit"):
        with Scheduler(random_chooser(0), max_steps=1000, max_virtual_sec=60.0) as sched:
            with simulated_service(sched):
                settings_obj = ComputeSettings(workers=1, results_poll_sec=0.05, idle_worker_ttl_sec=0, cell_wait_sec=0.1)
                pool = FormulaProcessPool(settings=settings_obj)
                manager = formula_mirror.GeometricSessionManager(lambda: pool, settings_obj)
                client = SheetClient(
                    sched.choose,
                    lambda: sched.now,
                    DirectSheetTransport(manager, "wb"),
                    sched.threading_facade().Lock(),
                )

                def driver() -> None:
                    try:
                        client.start_chain_snapshot(2)
                        # Sleep past cell_wait_sec without polling so cell 1 stays unready with its code present.
                        sched.sleep(0.2)
                    finally:
                        manager.shutdown(wait=True, timeout=5.0)
                        pool.shutdown()

                sched.spawn(driver, "driver")
                sched.run()


def test_made_by_skips_stale_reply_after_delete_and_refill() -> None:
    old_digest = eval_fake_cell("v0 = 1", None, None, {})

    class _DeleteRefillTransport:
        def __init__(self) -> None:
            self.client: SheetClient | None = None

        def sync(self, _req: CellsSyncRequest) -> CellsSyncReply:
            return {"status": "ok", "pass_id": 1, "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply:
            del drop_reply
            assert self.client is not None
            self.client.delete_cell()
            with self.client.lock:
                self.client.cells[(0, 0, 0)] = ClientCell(code="v9 = 9", deps=())
                self.client.sync_version += 1
            entry = {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": old_digest}
            return cast("CellsResultsReply", {"status": "ok", "pass_id": 1, "running": True, "results": [entry]})

    transport = _DeleteRefillTransport()
    client = SheetClient(lambda _n, _k: 0, lambda: 0.0, transport, threading.Lock())
    transport.client = client
    client.start_chain_snapshot(2)
    client.poll_once()
    assert cell_var_name(client.cells[(0, 0, 0)].code) == "v9"
    assert MADE_BY[old_digest] == "v0"


def test_choose_zero_moves_delete_line_swap_and_batch() -> None:
    class _CaptureTransport:
        def __init__(self) -> None:
            self.last_req: CellsSyncRequest | None = None

        def sync(self, req: CellsSyncRequest) -> CellsSyncReply:
            self.last_req = req
            return {"status": "ok", "pass_id": 1, "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            del drop_reply
            return None

    def _run_op(action: str) -> CellsSyncRequest:
        transport = _CaptureTransport()
        client = SheetClient(lambda _n, _k: 0, lambda: 0.0, transport, threading.Lock())
        client.start_chain_snapshot(3)
        transport.last_req = None
        getattr(client, action)()
        assert transport.last_req is not None
        return transport.last_req

    del_req = _run_op("delete_line")
    assert [type(op).__name__ for op in del_req.ops] == ["DeleteCell", "MoveCell", "MoveCell", "SetCell"]

    swap_req = _run_op("swap")
    assert [type(op).__name__ for op in swap_req.ops] == ["MoveCell", "MoveCell", "SetCell"]
    swap_moves = [(op.src, op.dst) for op in swap_req.ops if isinstance(op, MoveCell)]
    assert swap_moves == [((0, 0, 0), (0, 1, 0)), ((0, 1, 0), (0, 0, 0))]

    batch_req = _run_op("batch")
    assert [type(op).__name__ for op in batch_req.ops] == ["DeleteCell", "DeleteCell", "MoveCell", "SetCell"]

    move_req = _run_op("move_down")
    move_ops = [op for op in move_req.ops if isinstance(op, MoveCell)]
    assert [(op.src, op.dst) for op in move_ops] == [
        ((0, 0, 0), (0, 1, 0)),
        ((0, 1, 0), (0, 2, 0)),
        ((0, 2, 0), (0, 3, 0)),
    ]


def test_apply_recorded_sync_preserves_announced_cells_across_move() -> None:
    recorded_replies: list[tuple[bool, bool, list[str], str, list[list[int]]]] = []
    bodies: list[dict[str, Any]] = [
        {
            "partial": False,
            "cells": [[0, 0, 0], [0, 1, 0]],
            "ops": [
                {"op": "set", "cell": [0, 0, 0], "code": "v0 = 1", "waits_on": [], "seen": 0},
                {"op": "set", "cell": [0, 1, 0], "code": "v1 = 2", "waits_on": [], "seen": 0},
            ],
            "init_script": None,
            "run": False,
            "reset": False,
        },
        {
            "partial": True,
            "cells": [[0, 0, 0], [0, 1, 0], [0, 2, 0]],
            "ops": [],
            "init_script": None,
            "run": False,
            "reset": False,
        },
        {
            "partial": True,
            "ops": [{"op": "move", "from": [0, 2, 0], "to": [0, 3, 0]}],
            "init_script": None,
            "run": False,
            "reset": False,
        },
        {
            "partial": True,
            "ops": [{"op": "set", "cell": [0, 3, 0], "code": "v2 = 3", "waits_on": [], "seen": 0}],
            "init_script": None,
            "run": False,
            "reset": False,
        },
    ]

    with Scheduler(random_chooser(0), max_steps=1000, max_virtual_sec=60.0) as sched:
        with simulated_service(sched):
            settings_obj = ComputeSettings(workers=1, results_poll_sec=0.05, idle_worker_ttl_sec=0)
            pool = FormulaProcessPool(settings=settings_obj)
            manager = formula_mirror.GeometricSessionManager(lambda: pool, settings_obj)
            inner = DirectSheetTransport(manager, "wb")

            class _SpyTransport:
                def sync(self, req: CellsSyncRequest) -> CellsSyncReply | None:
                    reply = inner.sync(req)
                    assert reply is not None
                    recorded_replies.append(
                        (
                            req.partial,
                            req.cells is not None,
                            [type(op).__name__ for op in req.ops],
                            reply["status"],
                            reply["missing"],
                        )
                    )
                    return reply

                def results(self, req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
                    return inner.results(req, drop_reply=drop_reply)

            client = SheetClient(
                sched.choose,
                lambda: sched.now,
                _SpyTransport(),
                sched.threading_facade().Lock(),
            )

            def driver() -> None:
                try:
                    for idx, body in enumerate(bodies):
                        assert client.apply_recorded_sync(body) is True
                        if idx == 1:
                            assert (0, 2, 0) in client.cells
                    # Verify drop_late removes announced cells if a replay stops before their code arrives.
                    client.apply_recorded_sync(
                        {
                            "partial": True,
                            "cells": [[0, 0, 0], [0, 1, 0], [0, 3, 0], [0, 4, 0]],
                            "ops": [],
                            "init_script": None,
                            "run": False,
                            "reset": False,
                        }
                    )
                    assert (0, 4, 0) in client.cells
                    client.drop_late()
                    assert (0, 4, 0) not in client.cells
                finally:
                    manager.shutdown(wait=True, timeout=5.0)
                    pool.shutdown()

            sched.spawn(driver, "driver")
            sched.run()

    assert recorded_replies[:4] == [
        (False, True, ["SetCell", "SetCell"], "ok", []),
        (True, True, [], "ok", [[0, 2, 0]]),
        (True, False, ["MoveCell"], "ok", [[0, 3, 0]]),
        (True, False, ["SetCell"], "ok", []),
    ]


@pytest.mark.parametrize("flag", ["run", "reset"])
def test_batch_without_ops_still_sends_run_or_reset(flag: str) -> None:
    sent: list[CellsSyncRequest] = []

    class _Transport:
        def sync(self, req: CellsSyncRequest) -> CellsSyncReply:
            sent.append(req)
            return {"status": "ok", "pass_id": len(sent), "started": True, "missing": []}

        def results(self, _req: CellsResultsRequest, *, drop_reply: bool = False) -> CellsResultsReply | None:
            return None

    # Every pick but the flag's declines, so the batch selects no delete, move or edit.
    client = SheetClient(lambda n, kind: 0 if kind == f"batch_{flag}" else n - 1, lambda: 0.0, _Transport(), threading.Lock())
    client.cells[(0, 0, 0)] = ClientCell(code="v0 = 1", deps=())
    client.batch()
    assert [(req.ops, req.run, req.reset) for req in sent] == [((), flag == "run", flag == "reset")]
