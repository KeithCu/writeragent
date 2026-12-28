# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the deterministic cooperative thread scheduler."""

from __future__ import annotations

from contextvars import ContextVar
import queue
import threading
import time
import types
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from tests.harness.thread_scheduler import (
    Deadlock,
    Scheduler,
    SchedulerError,
    StepLimitError,
    VirtualTimeLimitError,
    patched,
    random_chooser,
)


class _RacyCounter:
    """Counter that drops its lock between read and write."""

    def __init__(self, lock: Any) -> None:
        self._lock = lock
        self.n = 0

    def inc_racy(self) -> None:
        with self._lock:
            val = self.n
        with self._lock:
            self.n = val + 1

    def inc_locked(self) -> None:
        with self._lock:
            val = self.n
            self.n = val + 1


class _UnlockedCounter:
    """Counter with a two-line increment and no lock, for ``line_files`` tests."""

    def __init__(self) -> None:
        self.n = 0

    def inc(self) -> None:
        x = self.n
        self.n = x + 1


def _run_counter_once(choose: Any, *, locked: bool) -> int:
    with Scheduler(choose, max_steps=200, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        counter = _RacyCounter(tf.Lock())
        target = counter.inc_locked if locked else counter.inc_racy
        sched.spawn(target, "w1")
        sched.spawn(target, "w2")
        sched.run()
        return counter.n


def _alive_thread_names() -> set[str]:
    return {t.name for t in threading.enumerate() if t.is_alive()}


def test_same_seed_gives_same_trace_twice() -> None:
    def _run_scenario(seed: int) -> list[tuple[float, str, str]]:
        with Scheduler(random_chooser(seed), max_steps=200, max_virtual_sec=60.0) as sched:
            tf = sched.threading_facade()
            lock = tf.Lock()
            state: list[str] = []

            def worker(tag: str) -> None:
                with lock:
                    state.append(f"{tag}-1")
                sched.sleep(0.25)
                with lock:
                    state.append(f"{tag}-2")

            sched.spawn(lambda: worker("a"), "worker-a")
            sched.spawn(lambda: worker("b"), "worker-b")
            sched.spawn(lambda: worker("c"), "worker-c")
            sched.run()
            return list(sched.trace)

    seen_traces: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in range(20):
        t1 = _run_scenario(seed)
        t2 = _run_scenario(seed)
        assert t1 == t2
        assert t1
        seen_traces.add(tuple(t1))
    assert len(seen_traces) > 1


def test_racy_counter_loses_update_and_locked_counter_never_does() -> None:
    racy_results = [_run_counter_once(random_chooser(seed), locked=False) for seed in range(100)]
    assert any(result < 2 for result in racy_results)

    locked_results = [_run_counter_once(random_chooser(seed), locked=True) for seed in range(100)]
    assert all(result == 2 for result in locked_results)


def test_lock_order_inversion_detected_as_deadlock() -> None:
    deadlock_msg: str | None = None
    for seed in range(100):
        with Scheduler(random_chooser(seed), max_steps=200, max_virtual_sec=60.0) as sched:
            tf = sched.threading_facade()
            lock_a = tf.Lock()
            lock_b = tf.Lock()

            def first() -> None:
                with lock_a:
                    with lock_b:
                        pass

            def second() -> None:
                with lock_b:
                    with lock_a:
                        pass

            sched.spawn(first, "alpha")
            sched.spawn(second, "beta")
            try:
                sched.run()
            except Deadlock as exc:
                deadlock_msg = str(exc)
                break
    assert deadlock_msg is not None
    assert "alpha@Lock.acquire" in deadlock_msg
    assert "beta@Lock.acquire" in deadlock_msg


def test_self_reacquire_of_lock_is_deadlock() -> None:
    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        lock = tf.Lock()

        def self_lock() -> None:
            with lock:
                with lock:
                    pass

        sched.spawn(self_lock, "self-locker")
        with pytest.raises(Deadlock, match="self-locker@Lock.acquire"):
            sched.run()


def test_notify_before_wait_without_predicate_loop_is_deadlock() -> None:
    deadlock_msg: str | None = None
    completed = False
    for seed in range(50):
        with Scheduler(random_chooser(seed), max_steps=100, max_virtual_sec=60.0) as sched:
            tf = sched.threading_facade()
            cond = tf.Condition(tf.Lock())

            def notifier() -> None:
                with cond:
                    cond.notify()

            def waiter() -> None:
                with cond:
                    cond.wait()

            sched.spawn(notifier, "notifier")
            sched.spawn(waiter, "waiter")
            try:
                sched.run()
                completed = True
            except Deadlock as exc:
                deadlock_msg = str(exc)
    assert deadlock_msg is not None
    assert "waiter@Condition.wait" in deadlock_msg
    assert completed


def test_wait_timeout_and_hour_sleep_use_virtual_clock() -> None:
    with Scheduler(random_chooser(1), max_steps=100, max_virtual_sec=7200.0) as sched:
        tf = sched.threading_facade()
        tm = sched.time_facade()
        ev = tf.Event()
        cond = tf.Condition(tf.Lock())
        times: dict[str, tuple[bool, float]] = {}

        def wait_event() -> None:
            res = ev.wait(timeout=7.5)
            times["event"] = (res, tm.monotonic())

        def wait_cond() -> None:
            with cond:
                res = cond.wait(timeout=12.25)
            times["cond"] = (res, tm.perf_counter())

        def sleep_hour() -> None:
            start = tm.time()
            tm.sleep(3600.0)
            times["sleep"] = (True, tm.time() - start)

        sched.spawn(wait_event, "ev-waiter")
        sched.spawn(wait_cond, "cond-waiter")
        sched.spawn(sleep_hour, "sleeper")
        sched.run()

        assert times["event"] == (False, 7.5)
        assert times["cond"] == (False, 12.25)
        assert times["sleep"] == (True, 3600.0)
        assert sched.now == 3600.0


def test_condition_on_rlock_restores_all_recursion_levels() -> None:
    with Scheduler(random_chooser(3), max_steps=100, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        rlock = tf.RLock()
        cond = tf.Condition(rlock)
        ready = False
        probe_after_first_release: list[bool] = []
        probe_after_second_release: list[bool] = []
        first_release_done = tf.Event()
        second_release_done = tf.Event()
        probe1_done = tf.Event()

        def waiter() -> None:
            rlock.acquire()
            rlock.acquire()
            try:
                while not ready:
                    cond.wait()
            finally:
                rlock.release()
                first_release_done.set()
                probe1_done.wait()
                rlock.release()
                second_release_done.set()

        def notifier_and_prober() -> None:
            nonlocal ready
            # Wait until waiter is parked in cond.wait(), proving both levels were released.
            sched.sleep(1.0)
            with cond:
                ready = True
                cond.notify()
            first_release_done.wait()
            acquired_mid = rlock.acquire(blocking=False)
            probe_after_first_release.append(acquired_mid)
            if acquired_mid:
                rlock.release()
            probe1_done.set()
            second_release_done.wait()
            acquired_end = rlock.acquire(blocking=False)
            probe_after_second_release.append(acquired_end)
            if acquired_end:
                rlock.release()

        sched.spawn(waiter, "waiter")
        sched.spawn(notifier_and_prober, "prober")
        sched.run()

        assert probe_after_first_release == [False]
        assert probe_after_second_release == [True]


def test_condition_waiters_distinguished_by_identity() -> None:
    """Timing out a second waiter must remove it, not the first waiter."""
    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        cond = tf.Condition(tf.Lock())
        w1_woke = False
        w2_result: list[bool] = []

        def first_waiter() -> None:
            nonlocal w1_woke
            with cond:
                w1_woke = cond.wait()

        def second_waiter() -> None:
            # Enter cond.wait after first_waiter is already queued.
            sched.sleep(0.5)
            with cond:
                w2_result.append(cond.wait(timeout=1.0))

        def notifier() -> None:
            # Notify after second_waiter has timed out at t=1.5.
            sched.sleep(3.0)
            with cond:
                cond.notify()

        sched.spawn(first_waiter, "w1")
        sched.spawn(second_waiter, "w2")
        sched.spawn(notifier, "notifier")
        sched.run()

        assert w2_result == [False]
        assert w1_woke is True


def test_hypothesis_as_chooser_finds_lost_update() -> None:
    @given(st.data())
    @settings(max_examples=80, deadline=None, database=None, derandomize=True)
    def check(data: st.DataObject) -> None:
        result = _run_counter_once(lambda n, _kind: data.draw(st.integers(0, n - 1)), locked=False)
        assert result == 2

    with pytest.raises(AssertionError):
        check()


def test_choose_runs_on_controller_thread() -> None:
    controller_ident = threading.get_ident()
    caller_idents: list[int] = []

    def tracking_chooser(n: int, _kind: str) -> int:
        caller_idents.append(threading.get_ident())
        return n - 1

    picked: list[int] = []
    with Scheduler(tracking_chooser, max_steps=50, max_virtual_sec=60.0) as sched:

        def worker() -> None:
            picked.append(sched.choose(4, "op"))
            picked.append(sched.choose(1, "trivial"))

        sched.spawn(worker, "worker")
        sched.run()

    assert picked == [3, 0]
    assert caller_idents
    assert all(ident == controller_ident for ident in caller_idents)


def test_hypothesis_choose_from_controlled_thread() -> None:
    @given(st.data())
    @settings(max_examples=10, deadline=None, database=None, derandomize=True)
    def check(data: st.DataObject) -> None:
        seen: list[int] = []
        with Scheduler(lambda n, _kind: data.draw(st.integers(0, n - 1)), max_steps=50, max_virtual_sec=60.0) as sched:

            def worker() -> None:
                seen.append(sched.choose(5, "branch"))

            sched.spawn(worker, "w")
            sched.run()
        assert len(seen) == 1
        assert 0 <= seen[0] < 5

    check()


def test_line_files_finds_unlocked_lost_update() -> None:
    results: list[int] = []
    for seed in range(50):
        with Scheduler(
            random_chooser(seed),
            max_steps=200,
            max_virtual_sec=60.0,
            line_files=(__file__,),
            line_share=0.5,
            line_seed=seed,
        ) as sched:
            counter = _UnlockedCounter()
            sched.spawn(counter.inc, "u1")
            sched.spawn(counter.inc, "u2")
            sched.run()
            results.append(counter.n)
    assert any(result < 2 for result in results)


def test_exception_in_controlled_thread_propagates_from_run() -> None:
    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        ev = tf.Event()

        def failing() -> None:
            raise ValueError("worker exploded")

        def bystander() -> None:
            ev.wait()

        sched.spawn(failing, "failer")
        sched.spawn(bystander, "bystander")
        with pytest.raises(ValueError, match="worker exploded"):
            sched.run()


def test_close_stops_all_threads_after_deadlock_and_lock_in_finally() -> None:
    tag = "sched-close-test"
    names = {f"{tag}-a", f"{tag}-b", f"{tag}-c"}
    sched = Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0)
    tf = sched.threading_facade()
    lock_x = tf.Lock()
    lock_fin = tf.Lock()
    cond = tf.Condition(tf.Lock())
    # Hold lock_fin on the controller so the finally block's lock is contended too.
    assert lock_fin.acquire(blocking=False)

    def self_deadlock_with_finally() -> None:
        try:
            with lock_x:
                with lock_x:
                    pass
        finally:
            with lock_fin:
                pass

    def parked_in_event() -> None:
        try:
            tf.Event().wait()
        finally:
            with lock_fin:
                pass

    def parked_in_condition() -> None:
        try:
            with cond:
                cond.wait()
        finally:
            with lock_fin:
                pass

    h_a = sched.spawn(self_deadlock_with_finally, f"{tag}-a")
    h_b = sched.spawn(parked_in_event, f"{tag}-b")
    h_c = sched.spawn(parked_in_condition, f"{tag}-c")
    try:
        with pytest.raises(Deadlock):
            sched.run()
    finally:
        sched.close()

    assert not h_a.is_alive()
    assert not h_b.is_alive()
    assert not h_c.is_alive()
    assert not (names & _alive_thread_names())


def test_step_limit_and_virtual_time_limit_are_distinct_errors() -> None:
    with Scheduler(random_chooser(0), max_steps=10, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        lock = tf.Lock()

        def spinner() -> None:
            while True:
                with lock:
                    pass

        sched.spawn(spinner, "spinner")
        with pytest.raises(StepLimitError, match="spinner@Lock.acquire"):
            sched.run()

    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=10.0) as sched:

        def long_sleeper() -> None:
            sched.sleep(25.0)

        sched.spawn(long_sleeper, "long-sleeper")
        with pytest.raises(VirtualTimeLimitError, match="long-sleeper@time.sleep"):
            sched.run()


def test_early_jump_only_jumps_deadlines_under_one_second() -> None:
    # Deadline 0.5s away: with early_jump=1.0, clock jumps before the ready thread finishes.
    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0, early_jump=1.0) as sched:
        tf = sched.threading_facade()
        lock = tf.Lock()
        ev = tf.Event()
        timed_out_at: list[tuple[bool, float]] = []
        ready_saw_now: list[float] = []

        def waiter() -> None:
            timed_out_at.append((ev.wait(timeout=0.5), sched.now))

        def busy_ready() -> None:
            for _step in range(5):
                with lock:
                    ready_saw_now.append(sched.now)

        sched.spawn(waiter, "short-waiter")
        sched.spawn(busy_ready, "busy")
        sched.run()
        assert timed_out_at == [(False, 0.5)]
        assert any(t >= 0.5 for t in ready_saw_now)

    # Deadline 10.0s away: even with early_jump=1.0, must NEVER jump past the ready thread.
    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0, early_jump=1.0) as sched:
        tf = sched.threading_facade()
        lock = tf.Lock()
        ev = tf.Event()
        ready_saw_now = []

        def long_waiter() -> None:
            ev.wait(timeout=10.0)

        def busy_ready() -> None:
            for _step in range(5):
                with lock:
                    ready_saw_now.append(sched.now)

        sched.spawn(long_waiter, "long-waiter")
        sched.spawn(busy_ready, "busy")
        sched.run()
        assert all(t == 0.0 for t in ready_saw_now)
        assert sched.now == 10.0


def test_patched_swaps_existing_names_and_restores_on_error() -> None:
    orig_bg = object()
    mod_full = types.SimpleNamespace(threading=threading, time=time, run_in_background=orig_bg, extra=42)
    mod_partial = types.SimpleNamespace(time=time, extra="keep")

    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        with pytest.raises(RuntimeError, match="boom"):
            with patched(sched, [mod_full, mod_partial]):
                assert mod_full.threading is not threading
                assert mod_full.time is not time
                assert mod_full.run_in_background == sched.run_in_background
                assert mod_full.extra == 42
                assert not hasattr(mod_partial, "threading")
                assert not hasattr(mod_partial, "run_in_background")
                assert mod_partial.time is not time
                raise RuntimeError("boom")

        assert mod_full.threading is threading
        assert mod_full.time is time
        assert mod_full.run_in_background is orig_bg
        assert mod_partial.time is time
        assert not hasattr(mod_partial, "threading")


def test_run_in_background_handle_and_semaphore_and_get_ident() -> None:
    with Scheduler(random_chooser(2), max_steps=200, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        sem = tf.Semaphore(1)
        idents: list[int] = []
        errors: list[Any] = []
        handle_checks: dict[str, bool] = {}

        def main_worker() -> None:
            idents.append(tf.get_ident())
            assert sem.acquire(blocking=False)
            assert not sem.acquire(blocking=False)

            def bg_job(x: int, *, mult: int) -> None:
                idents.append(tf.get_ident())
                handle_checks["inside_is_current"] = bg_handle.is_current_thread()
                assert not sem.acquire(timeout=2.0)
                assert x * mult == 6

            bg_handle = sched.run_in_background(bg_job, 2, name="bg-job", dedicated=True, mult=3)
            handle_checks["outside_is_current"] = bg_handle.is_current_thread()
            handle_checks["alive_before_join"] = bg_handle.is_alive()
            bg_handle.join()
            handle_checks["alive_after_join"] = bg_handle.is_alive()
            sem.release()

            def failing_job() -> None:
                raise KeyError("bad")

            err_handle = sched.run_in_background(
                failing_job,
                name="err-job",
                error_callback=errors.append,
            )
            err_handle.join()

        sched.spawn(main_worker, "main")
        sched.run()

        assert len(set(idents)) == 2
        assert handle_checks == {
            "outside_is_current": False,
            "inside_is_current": True,
            "alive_before_join": True,
            "alive_after_join": False,
        }
        assert len(errors) == 1
        assert "err-job" in str(errors[0])


def test_close_raises_when_thread_leaves_scheduler_and_joins_on_retry() -> None:
    real_ev = threading.Event()
    sched = Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0, close_join_sec=0.5)
    fake_ev = sched.threading_facade().Event()

    def stuck() -> None:
        try:
            fake_ev.wait()
        except BaseException:
            real_ev.wait()

    handle = sched.spawn(stuck, "stuck")
    bystanders = [sched.spawn(fake_ev.wait, f"bystander-{idx}") for idx in range(3)]
    try:
        with pytest.raises(Deadlock):
            sched.run()
        with pytest.raises(SchedulerError, match="stuck@Event.wait") as excinfo:
            sched.close()
        assert "bystander" not in str(excinfo.value)
    finally:
        real_ev.set()
        sched.close()

    assert not handle.is_alive()
    assert all(not bystander.is_alive() for bystander in bystanders)


def test_controller_blocking_primitives_follow_block_rule() -> None:
    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        ev = tf.Event()
        handle = sched.spawn(lambda: None, "worker")

        with pytest.raises(Deadlock, match=r"controller@join\(worker\)"):
            handle.join()
        with pytest.raises(Deadlock, match="controller@Event.wait"):
            ev.wait()
        assert ev.wait(timeout=2.0) is False
        assert sched.now == 2.0

        sched.run()
        handle.join()


def test_choose_loop_hits_step_limit() -> None:
    with Scheduler(lambda _n, _kind: 1, max_steps=10, max_virtual_sec=60.0) as sched:

        def chooser_loop() -> None:
            while sched.choose(2, "again"):
                pass

        sched.spawn(chooser_loop, "chooser-loop")
        with pytest.raises(StepLimitError, match="chooser-loop"):
            sched.run()


def test_run_in_background_without_error_callback_raises_from_run() -> None:
    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:

        def boom() -> None:
            raise KeyError("bad")

        def launcher() -> None:
            handle = sched.run_in_background(boom, name="bg-boom", dedicated=True)
            handle.join()

        sched.spawn(launcher, "launcher")
        with pytest.raises(KeyError, match="bad"):
            sched.run()


def test_early_jump_fractional_probability_sometimes_jumps_and_sometimes_waits() -> None:
    jumped_early = False
    stayed_at_zero = False
    for seed in range(50):
        with Scheduler(random_chooser(seed), max_steps=100, max_virtual_sec=60.0, early_jump=0.5) as sched:
            tf = sched.threading_facade()
            lock = tf.Lock()
            ev = tf.Event()
            ready_saw_now: list[float] = []

            def waiter() -> None:
                ev.wait(timeout=0.5)

            def busy_ready() -> None:
                for _step in range(5):
                    with lock:
                        ready_saw_now.append(sched.now)

            sched.spawn(waiter, "short-waiter")
            sched.spawn(busy_ready, "busy")
            sched.run()
            if any(t >= 0.5 for t in ready_saw_now):
                jumped_early = True
            if all(t == 0.0 for t in ready_saw_now):
                stayed_at_zero = True
            if jumped_early and stayed_at_zero:
                break
    assert jumped_early
    assert stayed_at_zero


def test_lock_acquire_timeout_and_condition_notify_all() -> None:
    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:
        tf = sched.threading_facade()
        lock = tf.Lock()
        cond = tf.Condition(tf.Lock())
        go = False
        timed_out: list[tuple[bool, float]] = []
        woke: list[str] = []

        def holder() -> None:
            with lock:
                sched.sleep(5.0)

        def contender() -> None:
            sched.sleep(0.5)
            acquired = lock.acquire(timeout=2.0)
            timed_out.append((acquired, sched.now))
            if acquired:
                lock.release()

        def waiter(label: str) -> None:
            with cond:
                while not go:
                    cond.wait()
                woke.append(label)

        def notifier() -> None:
            nonlocal go
            sched.sleep(1.0)
            with cond:
                go = True
                cond.notify_all()

        sched.spawn(holder, "holder")
        sched.spawn(contender, "contender")
        sched.spawn(lambda: waiter("w1"), "w1")
        sched.spawn(lambda: waiter("w2"), "w2")
        sched.spawn(lambda: waiter("w3"), "w3")
        sched.spawn(notifier, "notifier")
        sched.run()

        assert timed_out == [(False, 2.5)]
        assert sorted(woke) == ["w1", "w2", "w3"]


def test_threading_facade_passthrough_and_event_class() -> None:
    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        tf_default = sched.threading_facade()
        for name in ("current_thread", "main_thread", "Thread", "_DummyThread", "local", "Barrier"):
            with pytest.raises(AttributeError):
                getattr(tf_default, name)

        tf_pass = sched.threading_facade(passthrough=True)
        assert tf_pass.current_thread is threading.current_thread
        assert tf_pass.main_thread is threading.main_thread
        assert tf_pass.Thread is threading.Thread
        assert tf_pass._DummyThread is threading._DummyThread
        assert tf_pass.local is threading.local
        with pytest.raises(AttributeError):
            getattr(tf_pass, "Barrier")

        assert isinstance(tf_default.Event, type)
        assert tf_default.Event is tf_pass.Event
        ev = tf_default.Event()
        assert isinstance(ev, tf_default.Event)
        assert isinstance(ev, tf_pass.Event)
        ev.approved = True
        ev.query_override = "refined"
        assert ev.approved is True
        assert ev.query_override == "refined"

        mod = types.SimpleNamespace(threading=threading, queue=queue)
        with patched(sched, [mod]):
            assert not hasattr(mod.threading, "current_thread")
            assert mod.queue is queue
        with patched(sched, [mod], passthrough_threading=True, patch_queue=True):
            assert mod.threading.current_thread is threading.current_thread
            assert mod.queue is not queue
            assert mod.queue.Empty is queue.Empty
        assert mod.threading is threading
        assert mod.queue is queue


def test_queue_facade_blocking_timeout_and_deadlock() -> None:
    with Scheduler(random_chooser(1), max_steps=200, max_virtual_sec=60.0) as sched:
        qf = sched.queue_facade()
        assert qf.Empty is queue.Empty
        with pytest.raises(TypeError):
            qf.Queue(maxsize=1)
        q = qf.Queue()
        assert isinstance(q, qf.Queue)
        assert q.empty()
        assert q.qsize() == 0

        with pytest.raises(queue.Empty):
            q.get_nowait()
        with pytest.raises(queue.Empty):
            q.get(block=False)
        with pytest.raises(queue.Empty):
            q.get(timeout=0.0)
        with pytest.raises(ValueError, match="non-negative"):
            q.get(timeout=-1.0)

        results: dict[str, Any] = {}
        pushed_second = sched.threading_facade().Event()

        def producer() -> None:
            sched.sleep(1.5)
            q.put("first")
            q.put("second")
            pushed_second.set()

        def blocking_consumer() -> None:
            results["first"] = (q.get(), sched.now)
            pushed_second.wait()
            results["size_after_first"] = q.qsize()
            results["empty_after_first"] = q.empty()
            results["second"] = q.get_nowait()
            results["empty_after_second"] = q.empty()

        def timeout_consumer() -> None:
            try:
                q.get(timeout=0.5)
            except queue.Empty:
                results["timeout_at"] = sched.now

        sched.spawn(producer, "producer")
        sched.spawn(blocking_consumer, "consumer")
        sched.spawn(timeout_consumer, "waiter")
        sched.run()

        assert results == {
            "first": ("first", 1.5),
            "size_after_first": 1,
            "empty_after_first": False,
            "second": "second",
            "empty_after_second": True,
            "timeout_at": 0.5,
        }

    with Scheduler(random_chooser(0), max_steps=50, max_virtual_sec=60.0) as sched:
        q = sched.queue_facade().Queue()
        sched.spawn(q.get, "stuck-consumer")
        with pytest.raises(Deadlock, match="stuck-consumer@Condition.wait"):
            sched.run()


def test_run_in_background_copies_caller_contextvars() -> None:
    tag_var: ContextVar[str] = ContextVar("scheduler_test_tag", default="unset")
    seen: dict[str, str] = {}

    with Scheduler(random_chooser(0), max_steps=100, max_virtual_sec=60.0) as sched:

        def launcher() -> None:
            token = tag_var.set("parent-scope")
            try:
                def worker() -> None:
                    seen["worker_initial"] = tag_var.get()
                    tag_var.set("worker-mutated")
                    seen["worker_after"] = tag_var.get()

                def failing_worker() -> None:
                    raise RuntimeError("boom")

                def on_error(_err: Any) -> None:
                    seen["error_cb"] = tag_var.get()

                h1 = sched.run_in_background(worker, name="bg-ctx")
                h2 = sched.run_in_background(failing_worker, name="bg-err", error_callback=on_error)
                # Mutating the caller's context after launch must not affect already-launched tasks.
                tag_var.set("parent-changed")
                h1.join()
                h2.join()
                seen["launcher_after"] = tag_var.get()
            finally:
                tag_var.reset(token)

        sched.spawn(launcher, "launcher")
        sched.run()

    assert seen == {
        "worker_initial": "parent-scope",
        "worker_after": "worker-mutated",
        "error_cb": "parent-scope",
        "launcher_after": "parent-changed",
    }
    assert tag_var.get() == "unset"
