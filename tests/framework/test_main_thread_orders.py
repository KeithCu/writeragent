# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order concurrency fuzz tests for :class:`MainThread`.

Runs :mod:`plugin.framework.queue_executor` and :mod:`plugin.framework.send_cancellation`
on :class:`tests.harness.thread_scheduler.Scheduler` with a pretend VCL callback loop,
a fake service manager that can fail before succeeding, early or late ``set_context``,
three background-tagged workers issuing mixed ``post`` / ``call`` operations under
optional :class:`SendCancellation` scopes, and a fourth thread cancelling zero, one,
or both scopes.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
import threading
from typing import Any

import pytest

from plugin.framework import queue_executor, send_cancellation, thread_guard, uno_context
from plugin.framework.queue_executor import MainThread, Policy
from plugin.framework.send_cancellation import (
    SendCancellation,
    SendCancelled,
    get_current_send_cancellation,
    send_scope,
)
from tests.harness.order_runs import (
    CHAT_ORDERS_ENV,
    CHAT_SEED_ENV,
    OrderFailure,
    OrderRun,
    planted,
    run_orders,
)
from tests.harness.thread_scheduler import Scheduler, patched, random_chooser

_DEFAULT_ORDERS = 300
_LINE_FILES = (
    os.path.realpath(queue_executor.__file__),
    os.path.realpath(send_cancellation.__file__),
)
_VCL_DELAYS_SEC = (0.0, 0.0, 0.020, 0.200)
_WORK_DELAYS_SEC = (0.0, 0.0, 0.1, 0.5)
_WORKER_PAUSES_SEC = (0.0, 0.005, 0.015, 0.040)
_LATE_CTX_DELAYS_SEC = (0.0, 0.010, 0.050, 0.250)
_STOP_DELAYS_SEC = (0.0, 0.010, 0.030, 0.080, 0.250)
_CALL_TIMEOUTS_SEC = (30.0, 0.3, 0.05)


class _OpError(RuntimeError):
    """Distinct exception raised by a work item so callers can verify identity."""

    def __init__(self, work_id: int) -> None:
        super().__init__(f"op-{work_id} failed")
        self.work_id = work_id


@dataclass
class _OpRecord:
    """Lifecycle record for one posted or called work item."""

    work_id: int
    submitter: str
    seq: int
    kind: str  # "post" or "call"
    scope: SendCancellation | None
    behavior: str  # "ok", "raise", or "repost"
    timeout: float | None = None
    started_at: float = 0.0
    ended_at: float = 0.0
    context_ready_at_start: bool = False
    smgr_failed_during_call: bool = False
    outcome: str = "pending"
    returned_value: Any = None
    returned_error: BaseException | None = None
    runs: list[tuple[int, SendCancellation | None]] = field(default_factory=list)


class _FakeCallback:
    """Minimal stand-in for UNO ``XCallback``."""

    def __init__(self, fn: Callable[[], None]) -> None:
        self._fn = fn

    def notify(self, aData: Any = None) -> None:
        del aData
        self._fn()


class _FakeVclLoop:
    """Pretend LibreOffice VCL event loop backed by the scheduler."""

    def __init__(self, sched: Scheduler) -> None:
        self._sched = sched
        tf = sched.threading_facade()
        self._cond = tf.Condition(tf.Lock())
        self.callbacks: deque[tuple[Any, Any]] = deque()
        self._closed = False

    def addCallback(self, callback: Any, data: Any) -> None:
        with self._cond:
            self.callbacks.append((callback, data))
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def pump(self) -> None:
        MainThread.designated = threading.current_thread()
        while True:
            with self._cond:
                while not self.callbacks and not self._closed:
                    self._cond.wait()
                if not self.callbacks:
                    return
                callback, data = self.callbacks.popleft()
            delay = _VCL_DELAYS_SEC[self._sched.choose(len(_VCL_DELAYS_SEC), "vcl_delay")]
            if delay > 0.0:
                self._sched.sleep(delay)
            callback.notify(data)


class _FakeServiceManager:
    """Fake UNO ServiceManager returning the pretend AsyncCallback service."""

    def __init__(self, expected_ctx: object, vcl: _FakeVclLoop) -> None:
        self._expected_ctx = expected_ctx
        self._vcl = vcl

    def createInstanceWithContext(self, name: str, ctx: Any) -> Any:
        assert name == "com.sun.star.awt.AsyncCallback", f"unexpected service {name!r}"
        assert ctx is self._expected_ctx, "unexpected component context"
        return self._vcl


def _scope_label(scope: SendCancellation | None, scope_a: SendCancellation, scope_b: SendCancellation) -> str:
    if scope is None:
        return "none"
    if scope is scope_a:
        return "scope_a"
    if scope is scope_b:
        return "scope_b"
    return "unknown"


def _check_invariants(
    ops: list[_OpRecord],
    stopped_scopes: set[SendCancellation],
    cancel_done_at: dict[SendCancellation, float],
    vcl: _FakeVclLoop,
    executor: MainThread,
    scope_a: SendCancellation,
    scope_b: SendCancellation,
) -> None:
    by_submitter: dict[str, list[_OpRecord]] = {}

    for op in ops:
        by_submitter.setdefault(op.submitter, []).append(op)
        label = _scope_label(op.scope, scope_a, scope_b)

        # Check 1: A function runs at most once.
        assert len(op.runs) <= 1, f"op {op.work_id} ({op.kind}, {label}) ran {len(op.runs)} times"

        # Check 7: Inside the function, the current send is the one it was handed in with.
        for _run_seq, seen_scope in op.runs:
            assert seen_scope is op.scope, (
                f"op {op.work_id} expected send {label}, saw {_scope_label(seen_scope, scope_a, scope_b)}"
            )

        if op.kind == "call":
            if op.outcome == "call_ok":
                # Check 2: A call that returns has run once and gives back its own value.
                assert len(op.runs) == 1, f"call {op.work_id} returned ok but ran {len(op.runs)} times"
                assert op.behavior != "raise", f"call {op.work_id} should have raised, returned {op.returned_value!r}"
                assert op.returned_value == ("ok", op.work_id), (
                    f"call {op.work_id} returned wrong value {op.returned_value!r}"
                )
            elif op.outcome == "call_error":
                # Check 2: A call that raises its function's error has run once and gives back its own error.
                assert len(op.runs) == 1, f"call {op.work_id} raised error but ran {len(op.runs)} times"
                assert op.behavior == "raise", f"call {op.work_id} unexpectedly raised {op.returned_error!r}"
                assert isinstance(op.returned_error, _OpError) and op.returned_error.work_id == op.work_id, (
                    f"call {op.work_id} got wrong error {op.returned_error!r}"
                )
            elif op.outcome == "call_timeout":
                # Check 3: A call that timed out has not run, and doesn't run later.
                assert len(op.runs) == 0, f"timed-out call {op.work_id} still ran {len(op.runs)} times"
                assert op.timeout is not None
                waited = op.ended_at - op.started_at
                assert waited >= op.timeout - 1e-6, (
                    f"call {op.work_id} timed out early: waited {waited:.4f}s of {op.timeout}s"
                )
                if op.scope is not None and op.scope in cancel_done_at:
                    deadline = op.started_at + op.timeout
                    assert cancel_done_at[op.scope] >= deadline - 1e-6, (
                        f"call {op.work_id} timed out at {op.ended_at:.4f}s although its send ({label}) "
                        f"was stopped at {cancel_done_at[op.scope]:.4f}s before deadline {deadline:.4f}s"
                    )
            elif op.outcome == "call_cancelled":
                # Check 3 & 4: A cancelled call has not run, and only says cancelled when its own send was stopped.
                assert len(op.runs) == 0, f"cancelled call {op.work_id} still ran {len(op.runs)} times"
                assert op.scope is not None and op.scope in stopped_scopes, (
                    f"call {op.work_id} was cancelled although its send ({label}) was not stopped"
                )
            elif op.outcome == "call_unavailable":
                assert len(op.runs) == 0, f"refused call {op.work_id} still ran {len(op.runs)} times"
                assert not op.context_ready_at_start or op.smgr_failed_during_call, (
                    f"call {op.work_id} refused as unavailable although context was set and service did not fail"
                )
            else:
                raise AssertionError(f"call {op.work_id} ended in unexpected state {op.outcome!r}")
        else:
            if op.outcome == "post_accepted":
                # Check 5: A post that was accepted runs, unless its send was stopped.
                if op.scope is None or op.scope not in stopped_scopes:
                    assert len(op.runs) == 1, f"accepted post {op.work_id} ({label}) did not run"
            elif op.outcome == "post_timeout":
                assert len(op.runs) == 0, f"timed-out post {op.work_id} still ran {len(op.runs)} times"
                waited = op.ended_at - op.started_at
                assert waited >= queue_executor._PENDING_POST_WAIT_SEC - 1e-6, (
                    f"post {op.work_id} timed out early: waited {waited:.4f}s of {queue_executor._PENDING_POST_WAIT_SEC}s"
                )
            else:
                raise AssertionError(f"post {op.work_id} ended in unexpected state {op.outcome!r}")

    # Check 6: The work of one thread runs in the order it was handed in.
    for submitter, thread_ops in by_submitter.items():
        ran = [op for op in sorted(thread_ops, key=lambda o: o.seq) if op.runs]
        run_order = [op.runs[0][0] for op in ran]
        assert run_order == sorted(run_order), (
            f"{submitter} work ran out of submission order: "
            f"{[(op.work_id, op.seq, op.runs[0][0]) for op in ran]}"
        )

    # Check 8: At the end nothing waits: no callback, no item, no pending post.
    assert len(vcl.callbacks) == 0, f"{len(vcl.callbacks)} VCL callback(s) still queued"
    assert executor.pending_work_count() == 0, f"{executor.pending_work_count()} work item(s) still queued"
    assert len(executor._pending_posts) == 0, f"{len(executor._pending_posts)} pending post(s) still waiting"


@contextmanager
def _patched_queue_modules(sched: Scheduler) -> Generator[None, None, None]:
    """Patch queue_executor and send_cancellation onto *sched*, including the module-level lock."""
    orig_agent_lock = send_cancellation._AGENT_ACTIVE_LOCK
    with patched(sched, (queue_executor, send_cancellation), passthrough_threading=True, patch_queue=True):
        send_cancellation._AGENT_ACTIVE_LOCK = sched.threading_facade().Lock()
        try:
            yield
        finally:
            send_cancellation._AGENT_ACTIVE_LOCK = orig_agent_lock


def run_main_thread_order(
    choose: Callable[[int, str], int],
    run: OrderRun,
    *,
    line_trace: bool | None = None,
    early_jump: float = 0.0,
) -> list[tuple[float, str, str]]:
    """Run one seeded random thread-order scenario against :class:`MainThread`."""
    use_line_trace = (run.seed % 2 == 1) if line_trace is None else line_trace
    line_files = _LINE_FILES if use_line_trace else ()
    line_share = 0.05 if use_line_trace else 0.0
    line_seed = run.seed if use_line_trace else 0

    orig_policy = MainThread._policy
    orig_designated = MainThread.designated
    orig_poke = MainThread.poke
    orig_cap = queue_executor._PENDING_POST_CAP
    orig_make_xcallback = queue_executor.make_xcallback
    orig_get_smgr = uno_context.get_service_manager

    try:
        with Scheduler(
            choose,
            max_steps=10_000,
            max_virtual_sec=600.0,
            line_files=line_files,
            line_share=line_share,
            line_seed=line_seed,
            early_jump=early_jump,
        ) as sched:
            run.scheduler = sched
            pending_cap = (2, 4)[sched.choose(2, "pending_cap")]
            late_context = sched.choose(2, "late_context") == 1
            initial_failures = 0 if sched.choose(2, "service_fails") == 0 else 1 + sched.choose(3, "service_fail_count")
            run.record(
                f"config: cap={pending_cap} late_ctx={late_context} "
                f"smgr_fails={initial_failures} line_trace={use_line_trace}"
            )

            vcl = _FakeVclLoop(sched)
            fake_ctx = object()
            smgr = _FakeServiceManager(fake_ctx, vcl)
            failures_left = initial_failures
            service_failed = False
            context_set = False
            active_calls: dict[str, _OpRecord] = {}

            def fake_get_service_manager(ctx: Any) -> Any:
                nonlocal failures_left, service_failed
                assert ctx is fake_ctx, "unexpected component context"
                if failures_left > 0:
                    failures_left -= 1
                    service_failed = True
                    caller_op = active_calls.get(thread_guard.get_background_task_name() or "")
                    if caller_op is not None:
                        caller_op.smgr_failed_during_call = True
                    run.record(f"t={sched.now:.3f} get_service_manager -> fail (left={failures_left})")
                    raise RuntimeError("fake service manager unavailable")
                run.record(f"t={sched.now:.3f} get_service_manager -> ok")
                return smgr

            MainThread.install(Policy.production, designated=None, poke=None)
            queue_executor._PENDING_POST_CAP = pending_cap
            queue_executor.make_xcallback = _FakeCallback
            uno_context.get_service_manager = fake_get_service_manager

            with _patched_queue_modules(sched):
                executor = MainThread()
                scope_a = SendCancellation()
                scope_b = SendCancellation()
                stopped_scopes: set[SendCancellation] = set()
                cancel_done_at: dict[SendCancellation, float] = {}
                ops: list[_OpRecord] = []
                next_work_id = 0
                next_run_seq = 0
                next_vcl_seq = 0

                def new_op(submitter: str, seq: int, kind: str, scope: SendCancellation | None, behavior: str) -> _OpRecord:
                    nonlocal next_work_id
                    op = _OpRecord(
                        work_id=next_work_id,
                        submitter=submitter,
                        seq=seq,
                        kind=kind,
                        scope=scope,
                        behavior=behavior,
                    )
                    next_work_id += 1
                    ops.append(op)
                    return op

                def make_fn(op: _OpRecord) -> Callable[[], Any]:
                    def _work() -> Any:
                        nonlocal next_run_seq, next_vcl_seq
                        work_delay = _WORK_DELAYS_SEC[sched.choose(len(_WORK_DELAYS_SEC), "work_delay")]
                        if work_delay > 0.0:
                            sched.sleep(work_delay)
                        run_seq = next_run_seq
                        next_run_seq += 1
                        seen = get_current_send_cancellation()
                        op.runs.append((run_seq, seen))
                        run.record(
                            f"t={sched.now:.3f} run op={op.work_id} ({op.submitter}#{op.seq} {op.kind}) "
                            f"seen={_scope_label(seen, scope_a, scope_b)}"
                        )
                        if op.behavior == "repost":
                            child_seq = next_vcl_seq
                            next_vcl_seq += 1
                            child = new_op("vcl", child_seq, "post", op.scope, "ok")
                            child.started_at = sched.now
                            executor.post(make_fn(child))
                            child.ended_at = sched.now
                            child.outcome = "post_accepted"
                            run.record(
                                f"t={sched.now:.3f} repost op={op.work_id} -> child={child.work_id} "
                                f"scope={_scope_label(child.scope, scope_a, scope_b)}"
                            )
                        if op.behavior == "raise":
                            raise _OpError(op.work_id)
                        return ("ok", op.work_id)

                    return _work

                def worker(worker_idx: int) -> None:
                    name = f"worker-{worker_idx}"
                    thread_guard.set_background_task(name)
                    try:
                        n_ops = 1 + sched.choose(4, f"w{worker_idx}_ops")
                        for seq in range(n_ops):
                            pause = _WORKER_PAUSES_SEC[sched.choose(len(_WORKER_PAUSES_SEC), "worker_pause")]
                            if pause > 0.0:
                                sched.sleep(pause)
                            kind = "post" if sched.choose(3, "op_kind") < 2 else "call"
                            scope = (None, scope_a, scope_b)[sched.choose(3, "op_scope")]
                            beh_pick = sched.choose(6, "op_behavior")
                            behavior = "raise" if beh_pick == 0 else ("repost" if beh_pick == 1 else "ok")
                            op = new_op(name, seq, kind, scope, behavior)
                            label = _scope_label(scope, scope_a, scope_b)
                            fn = make_fn(op)
                            if kind == "post":
                                op.started_at = sched.now
                                with send_scope(scope):
                                    try:
                                        executor.post(fn)
                                    except TimeoutError:
                                        op.outcome = "post_timeout"
                                    else:
                                        op.outcome = "post_accepted"
                                op.ended_at = sched.now
                                run.record(
                                    f"t={sched.now:.3f} {name} post op={op.work_id} "
                                    f"scope={label} beh={behavior} -> {op.outcome}"
                                )
                            else:
                                timeout = _CALL_TIMEOUTS_SEC[sched.choose(len(_CALL_TIMEOUTS_SEC), "call_timeout")]
                                op.timeout = timeout
                                op.context_ready_at_start = context_set
                                op.started_at = sched.now
                                active_calls[name] = op
                                try:
                                    with send_scope(scope):
                                        try:
                                            val = executor.call(fn, timeout=timeout)
                                        except _OpError as err:
                                            op.outcome = "call_error"
                                            op.returned_error = err
                                        except SendCancelled:
                                            op.outcome = "call_cancelled"
                                        except TimeoutError:
                                            op.outcome = "call_timeout"
                                        except RuntimeError as err:
                                            if "AsyncCallback unavailable" in str(err):
                                                op.outcome = "call_unavailable"
                                            else:
                                                raise
                                        else:
                                            op.outcome = "call_ok"
                                            op.returned_value = val
                                finally:
                                    active_calls.pop(name, None)
                                    op.ended_at = sched.now
                                run.record(
                                    f"t={sched.now:.3f} {name} call op={op.work_id} "
                                    f"scope={label} timeout={timeout} beh={behavior} -> {op.outcome}"
                                )
                    finally:
                        thread_guard.set_background_task(None)

                def stopper() -> None:
                    stop_mask = sched.choose(4, "stop_mask")
                    targets: list[SendCancellation] = []
                    if stop_mask == 1:
                        targets = [scope_a]
                    elif stop_mask == 2:
                        targets = [scope_b]
                    elif stop_mask == 3:
                        targets = [scope_a, scope_b] if sched.choose(2, "stop_order") == 0 else [scope_b, scope_a]
                    for target in targets:
                        delay = _STOP_DELAYS_SEC[sched.choose(len(_STOP_DELAYS_SEC), "stop_delay")]
                        if delay > 0.0:
                            sched.sleep(delay)
                        stopped_scopes.add(target)
                        run.record(f"t={sched.now:.3f} stop {_scope_label(target, scope_a, scope_b)}")
                        target.cancel()
                        cancel_done_at[target] = sched.now

                def late_set_context() -> None:
                    nonlocal context_set
                    delay = _LATE_CTX_DELAYS_SEC[sched.choose(len(_LATE_CTX_DELAYS_SEC), "late_ctx_delay")]
                    if delay > 0.0:
                        sched.sleep(delay)
                    run.record(f"t={sched.now:.3f} set_context(late)")
                    executor.set_context(fake_ctx)
                    context_set = True

                def recovery_post() -> None:
                    thread_guard.set_background_task("recovery")
                    try:
                        op = new_op("recovery", 0, "post", None, "ok")
                        op.started_at = sched.now
                        executor.post(make_fn(op), bound_scope=None)
                        op.ended_at = sched.now
                        op.outcome = "post_accepted"
                        run.record(f"t={sched.now:.3f} recovery post op={op.work_id}")
                    finally:
                        thread_guard.set_background_task(None)

                def driver() -> None:
                    nonlocal failures_left, context_set
                    vcl_handle = sched.spawn(vcl.pump, "vcl")
                    if not late_context:
                        run.record(f"t={sched.now:.3f} set_context(start)")
                        executor.set_context(fake_ctx)
                        context_set = True

                    worker_handles = [sched.spawn(lambda idx=idx: worker(idx), f"worker-{idx}") for idx in range(3)]
                    stop_handle = sched.spawn(stopper, "stopper")
                    late_handle = sched.spawn(late_set_context, "late-ctx") if late_context else None

                    for handle in worker_handles:
                        handle.join()
                    stop_handle.join()
                    if late_handle is not None:
                        late_handle.join()

                    # When the service failed at first, a later post has to rediscover it and flush pending posts.
                    # Clear remaining failures so the recovery post does not itself go pending with nothing left to flush it.
                    if service_failed:
                        failures_left = 0
                        rec_handle = sched.spawn(recovery_post, "recovery")
                        rec_handle.join()

                    vcl.close()
                    vcl_handle.join()

                sched.spawn(driver, "driver")
                sched.run()

                _check_invariants(ops, stopped_scopes, cancel_done_at, vcl, executor, scope_a, scope_b)

            return list(sched.trace)
    finally:
        MainThread.install(orig_policy, designated=orig_designated, poke=orig_poke)
        queue_executor._PENDING_POST_CAP = orig_cap
        queue_executor.make_xcallback = orig_make_xcallback
        uno_context.get_service_manager = orig_get_smgr


def _run_chat_orders(orders: int, *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_main_thread_order(random_chooser(run.seed), run),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
    )


def test_main_thread_orders() -> None:
    _run_chat_orders(_DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7, 14):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_main_thread_order(random_chooser(seed), r1)
        t2 = run_main_thread_order(random_chooser(seed), r2)
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_line_traced_is_agent_active_does_not_hang_on_module_lock() -> None:
    turn = 0

    def round_robin(n: int, _kind: str) -> int:
        nonlocal turn
        turn += 1
        return turn % n

    with Scheduler(round_robin, max_steps=500, max_virtual_sec=60.0, line_files=_LINE_FILES, line_share=1.0) as sched:
        with _patched_queue_modules(sched):
            sched.spawn(send_cancellation.is_agent_active, "a")
            sched.spawn(send_cancellation.is_agent_active, "b")
            sched.run()


def test_planted_wait_for_result_missing_cancel() -> None:
    with planted(MainThread, "_wait_for_result", "item.cancelled = True", "pass"):
        with pytest.raises(OrderFailure, match="timed-out call"):
            _run_chat_orders(50)


def test_planted_cancel_pending_work_ignores_scope() -> None:
    with planted(
        MainThread,
        "cancel_pending_work",
        "if scope is not None and item.scope is not scope:",
        "if False:",
    ):
        with pytest.raises(OrderFailure, match=r"(not stopped|did not run)"):
            _run_chat_orders(200)


def test_planted_flush_pending_posts_reversed() -> None:
    with planted(
        MainThread,
        "_flush_pending_posts",
        "for fn, args, kwargs, scope, work_tag in pending:",
        "for fn, args, kwargs, scope, work_tag in reversed(pending):",
    ):
        with pytest.raises(OrderFailure, match="out of submission order"):
            _run_chat_orders(100)


def test_planted_process_queue_no_repoke() -> None:
    with planted(
        MainThread,
        "_process_one",
        "if work_tag is None and not self._work_queue.empty():",
        "if False:",
    ):
        with pytest.raises(OrderFailure, match=r"(work item\(s\) still queued|did not run)"):
            _run_chat_orders(100)


def test_planted_set_context_skips_pending_init() -> None:
    with planted(MainThread, "set_context", "if has_pending:", "if False:"):
        with pytest.raises(OrderFailure, match=r"(pending post\(s\) still waiting|did not run)"):
            _run_chat_orders(400)


def test_planted_call_always_refused() -> None:
    with planted(
        MainThread,
        "call",
        "self.policy is not Policy.test_marshal and self._get_async_callback() is None",
        "True",
    ):
        with pytest.raises(OrderFailure, match="refused as unavailable although context was set"):
            _run_chat_orders(50)


def test_planted_post_always_timeout_when_pending() -> None:
    with planted(
        MainThread,
        "_await_pending_slot_locked",
        "deadline = time.monotonic() + _PENDING_POST_WAIT_SEC",
        "deadline = time.monotonic()",
    ):
        with pytest.raises(OrderFailure, match=r"post \d+ timed out early"):
            _run_chat_orders(50)


def test_planted_call_instant_timeout() -> None:
    with planted(
        MainThread,
        "_wait_for_result",
        "if not item.event.wait(timeout):",
        "if not item.event.wait(0.0):",
    ):
        with pytest.raises(OrderFailure, match=r"call \d+ timed out early"):
            _run_chat_orders(50)


def test_planted_abandon_does_not_wake() -> None:
    with planted(MainThread, "_abandon_unstarted", "item.event.set()", "pass"):
        with pytest.raises(OrderFailure, match="before deadline"):
            _run_chat_orders(50)


def test_planted_inflight_call_raises_timeout() -> None:
    with planted(MainThread, "_wait_for_result", "claimed = item._claimed", "claimed = False"):
        with pytest.raises(OrderFailure, match="timed-out call"):
            _run_chat_orders(100)
