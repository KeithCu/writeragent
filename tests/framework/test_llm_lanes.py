# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for LLM request lane and concurrency gates."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import BlockingWaitStopped
import plugin.framework.llm_lanes as lc


def test_llm_request_lane_serializes_callers() -> None:
    order: list[str] = []

    def first() -> None:
        with lc.llm_request_lane():
            order.append('first-enter')
            time.sleep(0.08)
            order.append('first-exit')

    def second() -> None:
        time.sleep(0.01)
        with lc.llm_request_lane():
            order.append('second-enter')

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert order == ['first-enter', 'first-exit', 'second-enter']


@pytest.fixture(autouse=True)
def _reset_grammar_inflight_count() -> None:
    with lc._GRAMMAR_INFLIGHT_CV:
        lc._GRAMMAR_INFLIGHT_COUNT = 0
    yield
    with lc._GRAMMAR_INFLIGHT_CV:
        lc._GRAMMAR_INFLIGHT_COUNT = 0


def test_grammar_llm_request_gate_limit_1_uses_global_lane() -> None:
    with lc.llm_request_lane():
        with pytest.raises(TimeoutError):
            with lc.grammar_llm_request_gate(1, timeout=0.02):
                pass


def test_grammar_llm_request_gate_release_admits_one_waiter() -> None:
    """One release opens one slot. The other waiter stays blocked until that holder leaves."""
    first_in = threading.Event()
    release_first = threading.Event()
    second_in = threading.Event()
    third_in = threading.Event()
    release_rest = threading.Event()

    def holder() -> None:
        with lc.grammar_llm_request_gate(1):
            first_in.set()
            release_first.wait(timeout=2.0)

    def waiter(flag: threading.Event) -> None:
        with lc.grammar_llm_request_gate(1):
            flag.set()
            release_rest.wait(timeout=2.0)

    threads = (
        threading.Thread(target=holder),
        threading.Thread(target=lambda: waiter(second_in)),
        threading.Thread(target=lambda: waiter(third_in)),
    )
    threads[0].start()
    assert first_in.wait(timeout=2.0)
    threads[1].start()
    threads[2].start()
    time.sleep(0.05)
    assert second_in.is_set() is False
    assert third_in.is_set() is False
    release_first.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not (second_in.is_set() or third_in.is_set()):
        time.sleep(0.01)
    assert second_in.is_set() != third_in.is_set()
    time.sleep(0.05)
    assert second_in.is_set() != third_in.is_set()
    release_rest.set()
    for thread in threads:
        thread.join(timeout=2.0)
        assert thread.is_alive() is False


def test_grammar_llm_request_gate_limit_2_allows_parallel() -> None:
    entered = threading.Barrier(2)
    inside: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        with lc.grammar_llm_request_gate(2):
            entered.wait(timeout=2.0)
            with lock:
                inside.append(lc._GRAMMAR_INFLIGHT_COUNT)
            time.sleep(0.05)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert t1.is_alive() is False and t2.is_alive() is False
    assert max(inside) == 2


def test_llm_request_lane_restores_status_after_waiting():
    from plugin.framework.llm_lanes import llm_request_lane, _LLM_REQUEST_LOCK

    # Block the lane
    _LLM_REQUEST_LOCK.acquire()

    status_calls = []
    waiting_notified = threading.Event()
    def status_callback(msg: str):
        status_calls.append(msg)
        if len(status_calls) == 1:
            waiting_notified.set()

    def worker():
        waiting_notified.wait(timeout=2.0)
        _LLM_REQUEST_LOCK.release()

    t = threading.Thread(target=worker)
    t.start()

    with llm_request_lane(timeout=2.0, status_callback=status_callback, resume_status="Thinking..."):
        pass

    t.join()

    assert len(status_calls) == 2
    assert "Waiting for another document's reply..." in status_calls[0]
    assert status_calls[1] == "Thinking..."


def test_llm_request_lane_uncontended_does_not_call_status():
    from plugin.framework.llm_lanes import llm_request_lane, _LLM_REQUEST_LOCK

    # Ensure uncontended
    if _LLM_REQUEST_LOCK.locked():
        _LLM_REQUEST_LOCK.release()

    status_calls = []
    def status_callback(msg: str):
        status_calls.append(msg)

    with llm_request_lane(timeout=2.0, status_callback=status_callback, resume_status="Thinking..."):
        pass

    assert len(status_calls) == 0


def test_llm_request_lane_stop_while_waiting():
    from plugin.framework.llm_lanes import llm_request_lane, _LLM_REQUEST_LOCK

    # Block the lane
    _LLM_REQUEST_LOCK.acquire()
    try:
        class FakeCancellation:
            def is_cancelled(self):
                return True
        with patch('plugin.framework.llm_lanes.get_current_send_cancellation', return_value=FakeCancellation()):
            try:
                with llm_request_lane(timeout=1.0):
                    pass
                assert False, "Should have raised BlockingWaitStopped"
            except BlockingWaitStopped:
                pass
    finally:
        _LLM_REQUEST_LOCK.release()


def test_llm_request_lane_resume_callback_raise_releases_lock() -> None:
    from plugin.framework.llm_lanes import llm_request_lane, _LLM_REQUEST_LOCK
    from plugin.framework.i18n import _

    if _LLM_REQUEST_LOCK.locked():
        _LLM_REQUEST_LOCK.release()

    lock_held = False
    releaser = None
    try:
        assert _LLM_REQUEST_LOCK.acquire(timeout=1.0)
        lock_held = True

        waiting_notified = threading.Event()

        def releaser_target() -> None:
            waiting_notified.wait(timeout=2.0)
            _LLM_REQUEST_LOCK.release()

        releaser = threading.Thread(target=releaser_target, daemon=True)
        releaser.start()
        lock_held = False

        status_calls: list[str] = []

        def cb(msg: str) -> None:
            status_calls.append(msg)
            if len(status_calls) == 1:
                waiting_notified.set()
            elif len(status_calls) == 2:
                raise RuntimeError("status failed")

        inside_body = False
        with pytest.raises(RuntimeError, match="status failed"):
            with llm_request_lane(timeout=2.0, status_callback=cb, resume_status="Thinking..."):
                inside_body = True

        assert not inside_body
        releaser.join(timeout=2.0)
        assert not releaser.is_alive()

        acquired = _LLM_REQUEST_LOCK.acquire(timeout=1.0)
        assert acquired
        lock_held = True
        _LLM_REQUEST_LOCK.release()
        lock_held = False

        assert len(status_calls) == 2
        assert status_calls[0] == _("Waiting for another document's reply...")
        assert status_calls[1] == "Thinking..."
    finally:
        if lock_held:
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass
        if releaser is not None and releaser.is_alive():
            releaser.join(timeout=1.0)


def test_grammar_llm_request_gate_timeout_when_full() -> None:
    from plugin.framework.llm_lanes import grammar_llm_request_gate, _GRAMMAR_INFLIGHT_CV

    with _GRAMMAR_INFLIGHT_CV:
        assert lc._GRAMMAR_INFLIGHT_COUNT == 0
        lc._GRAMMAR_INFLIGHT_COUNT = 2
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match=r"after 0\.2s"):
            with grammar_llm_request_gate(2, timeout=0.2):
                pass
        elapsed = time.monotonic() - t0
        assert 0.15 <= elapsed < 0.8
        with _GRAMMAR_INFLIGHT_CV:
            assert lc._GRAMMAR_INFLIGHT_COUNT == 2
    finally:
        with _GRAMMAR_INFLIGHT_CV:
            lc._GRAMMAR_INFLIGHT_COUNT = 0


def test_grammar_llm_request_gate_wakeup_does_not_restart_timeout() -> None:
    from plugin.framework.llm_lanes import grammar_llm_request_gate, _GRAMMAR_INFLIGHT_CV

    with _GRAMMAR_INFLIGHT_CV:
        assert lc._GRAMMAR_INFLIGHT_COUNT == 0
        lc._GRAMMAR_INFLIGHT_COUNT = 2
    recorded_timeouts: list[float] = []
    now = [100.0]

    def fake_wait(timeout: float | None = None) -> bool:
        assert timeout is not None
        recorded_timeouts.append(timeout)
        if len(recorded_timeouts) == 1:
            now[0] += 0.06
            return True
        now[0] += timeout + 0.01
        return False

    try:
        with patch.object(threading, "_time", side_effect=lambda: now[0]):
            with patch.object(_GRAMMAR_INFLIGHT_CV, "wait", side_effect=fake_wait):
                with pytest.raises(TimeoutError, match=r"after 0\.15s"):
                    with grammar_llm_request_gate(2, timeout=0.15):
                        pass
        assert len(recorded_timeouts) == 2
        assert recorded_timeouts[0] > 0.12
        assert recorded_timeouts[1] < 0.12
    finally:
        with _GRAMMAR_INFLIGHT_CV:
            lc._GRAMMAR_INFLIGHT_COUNT = 0


def test_llm_request_lane_acquire_is_capped_by_remaining() -> None:
    from plugin.framework.llm_lanes import llm_request_lane

    recorded: list[float] = []

    def spy_acquire(blocking: bool = True, timeout: float = -1) -> bool:
        recorded.append(timeout)
        if timeout > 0:
            time.sleep(timeout)
        return False

    mock_lock = MagicMock()
    mock_lock.acquire = spy_acquire

    with patch("plugin.framework.llm_lanes._LLM_REQUEST_LOCK", mock_lock):
        with pytest.raises(TimeoutError):
            with llm_request_lane(timeout=0.30):
                pass

    assert all(t <= 0.25 for t in recorded)
    assert sum(recorded) <= 0.32
    # If the first 0.25s sleep oversleeps past the 0.30s deadline on a busy CI
    # runner, only one 0.25s chunk is recorded; the cap is still respected.
    assert recorded[-1] <= 0.25


def test_llm_request_lane_stop_is_polled_during_acquire() -> None:
    from plugin.framework.llm_lanes import _LLM_REQUEST_LOCK, llm_request_lane

    stop_event = threading.Event()
    in_wait = threading.Event()

    class _FakeCancellation:
        def is_cancelled(self) -> bool:
            return stop_event.is_set()

    fake_cancel = _FakeCancellation()
    thread_exc: list[Exception] = []

    def worker() -> None:
        try:
            with llm_request_lane(timeout=5.0, status_callback=lambda _m: in_wait.set()):
                pass
        except Exception as e:
            thread_exc.append(e)

    if _LLM_REQUEST_LOCK.locked():
        try:
            _LLM_REQUEST_LOCK.release()
        except RuntimeError:
            pass

    assert _LLM_REQUEST_LOCK.acquire(timeout=2.0)
    lock_held = True
    worker_thread = None
    try:
        with patch("plugin.framework.llm_lanes.get_current_send_cancellation", return_value=fake_cancel):
            worker_thread = threading.Thread(target=worker, daemon=True)
            worker_thread.start()
            assert in_wait.wait(2.0)
            stop_event.set()
            worker_thread.join(timeout=1.0)
            assert not worker_thread.is_alive()
            assert len(thread_exc) == 1
            assert isinstance(thread_exc[0], BlockingWaitStopped)
    finally:
        if lock_held:
            _LLM_REQUEST_LOCK.release()
            lock_held = False
        if worker_thread is not None:
            worker_thread.join(timeout=2.0)


def test_llm_request_lane_status_callback_holder_then_own_hold() -> None:
    from plugin.framework.llm_lanes import llm_request_lane, _LLM_REQUEST_LOCK
    from plugin.framework.i18n import _

    if _LLM_REQUEST_LOCK.locked():
        try:
            _LLM_REQUEST_LOCK.release()
        except RuntimeError:
            pass

    holder_owns = threading.Event()
    release_holder = threading.Event()
    holder_dropping = threading.Event()

    def holder_target() -> None:
        _LLM_REQUEST_LOCK.acquire()
        try:
            holder_owns.set()
            release_holder.wait(timeout=5.0)
            holder_dropping.set()
        finally:
            _LLM_REQUEST_LOCK.release()

    holder_thread = threading.Thread(target=holder_target, daemon=True)
    holder_thread.start()
    try:
        assert holder_owns.wait(timeout=2.0)

        records: list[tuple[str, bool, bool, bool]] = []
        body_started = False

        def cb(msg: str) -> None:
            records.append((msg, _LLM_REQUEST_LOCK.locked(), body_started, holder_dropping.is_set()))
            if msg == _("Waiting for another document's reply..."):
                assert _LLM_REQUEST_LOCK.locked()
                assert not holder_dropping.is_set()
                assert not body_started
                release_holder.set()

        with llm_request_lane(timeout=2.0, status_callback=cb, resume_status="Thinking..."):
            body_started = True
            assert _LLM_REQUEST_LOCK.locked()

        assert not _LLM_REQUEST_LOCK.locked()

        assert len(records) == 2
        assert records[0] == (_("Waiting for another document's reply..."), True, False, False)
        assert records[1] == ("Thinking...", True, False, True)
    finally:
        release_holder.set()
        holder_thread.join(timeout=2.0)
        assert not holder_thread.is_alive()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass


def test_lane_hold_pause_lets_another_caller_in() -> None:
    from plugin.framework.llm_lanes import LlmRequestLaneHold, llm_request_lane, _LLM_REQUEST_LOCK

    hold = LlmRequestLaneHold(timeout=1.0)
    other_got = threading.Event()
    hold.acquire()
    try:
        hold.pause()
        assert not _LLM_REQUEST_LOCK.locked()

        def other() -> None:
            with llm_request_lane(timeout=1.0):
                other_got.set()

        t = threading.Thread(target=other)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert other_got.is_set()
        hold.close()
        assert not _LLM_REQUEST_LOCK.locked()
    finally:
        hold.close()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass


def test_lane_hold_close_after_pause_does_not_release_foreign_holder() -> None:
    from plugin.framework.llm_lanes import LlmRequestLaneHold, llm_request_lane, _LLM_REQUEST_LOCK

    hold = LlmRequestLaneHold(timeout=1.0)
    foreign_holding = threading.Event()
    release_foreign = threading.Event()
    hold.acquire()
    hold.pause()

    def foreign() -> None:
        with llm_request_lane(timeout=1.0):
            foreign_holding.set()
            release_foreign.wait(2.0)

    t = threading.Thread(target=foreign)
    t.start()
    try:
        assert foreign_holding.wait(timeout=2.0)
        hold.close()
        assert _LLM_REQUEST_LOCK.locked()
    finally:
        release_foreign.set()
        t.join(timeout=2.0)
        assert not t.is_alive()
        hold.close()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass


def test_lane_hold_resume_retakes_after_pause() -> None:
    from plugin.framework.llm_lanes import LlmRequestLaneHold, _LLM_REQUEST_LOCK

    hold = LlmRequestLaneHold(timeout=1.0)
    hold.acquire()
    try:
        pause_no = hold.pause()
        hold.resume(pause_no)
        assert _LLM_REQUEST_LOCK.locked()
    finally:
        hold.close()
        assert not _LLM_REQUEST_LOCK.locked()


def test_lane_hold_newer_pause_cancels_older_resume() -> None:
    from plugin.framework.i18n import _
    from plugin.framework.llm_lanes import LlmRequestLaneHold, _LLM_REQUEST_LOCK

    status_calls: list[str] = []
    waiting = threading.Event()
    waiting_text = _("Waiting for another document's reply...")

    def status_cb(msg: str) -> None:
        status_calls.append(msg)
        if msg == waiting_text:
            waiting.set()

    hold = LlmRequestLaneHold(timeout=2.0, status_callback=status_cb, resume_status="Thinking...")
    other_holding = threading.Event()
    release_other = threading.Event()
    resume_done = threading.Event()
    hold.acquire()
    pause_no = hold.pause()

    def other() -> None:
        _LLM_REQUEST_LOCK.acquire()
        try:
            other_holding.set()
            release_other.wait(5.0)
        finally:
            _LLM_REQUEST_LOCK.release()

    def retake() -> None:
        hold.resume(pause_no)
        resume_done.set()

    other_thread = threading.Thread(target=other, name="other-lane-holder")
    resume_thread = threading.Thread(target=retake, name="older-lane-retake")
    resume_started = False
    other_thread.start()
    try:
        assert other_holding.wait(timeout=2.0)
        resume_thread.start()
        resume_started = True
        # The second pause starts only after the retake is waiting on the lane.
        assert waiting.wait(timeout=2.0)
        hold.pause()
        # The other holder keeps the lane until the outdated retake has returned.
        resume_thread.join(timeout=2.0)
        assert not resume_thread.is_alive()
        assert resume_done.is_set()
        assert _LLM_REQUEST_LOCK.locked()
        assert waiting_text in status_calls
        assert "Thinking..." in status_calls
        assert status_calls.index("Thinking...") > status_calls.index(waiting_text)
    finally:
        release_other.set()
        other_thread.join(timeout=2.0)
        if resume_started:
            resume_thread.join(timeout=2.0)
        assert not other_thread.is_alive()
        hold.close()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass


def test_lane_hold_resume_after_close_returns_without_lane() -> None:
    from plugin.framework.llm_lanes import LlmRequestLaneHold, _LLM_REQUEST_LOCK

    hold = LlmRequestLaneHold(timeout=2.0)
    other_holding = threading.Event()
    release_other = threading.Event()
    resume_done = threading.Event()
    hold.acquire()
    pause_no = hold.pause()
    hold.close()

    def other() -> None:
        _LLM_REQUEST_LOCK.acquire()
        try:
            other_holding.set()
            release_other.wait(5.0)
        finally:
            _LLM_REQUEST_LOCK.release()

    def retake() -> None:
        hold.resume(pause_no)
        resume_done.set()

    other_thread = threading.Thread(target=other, name="other-lane-holder-closed")
    resume_thread = threading.Thread(target=retake, name="closed-hold-retake")
    resume_started = False
    other_thread.start()
    try:
        assert other_holding.wait(timeout=2.0)
        resume_thread.start()
        resume_started = True
        resume_thread.join(timeout=1.0)
        assert not resume_thread.is_alive()
        assert resume_done.is_set()
        assert _LLM_REQUEST_LOCK.locked()
    finally:
        release_other.set()
        other_thread.join(timeout=2.0)
        if resume_started:
            resume_thread.join(timeout=2.0)
        assert not other_thread.is_alive()
        hold.close()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass
