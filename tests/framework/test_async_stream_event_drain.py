# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for async_stream event drain, re-arm schedulers, and idle thread."""

import gc
import queue
import weakref
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.async_stream import DrainOutcome, StreamQueue, run_stream_drain_loop
from plugin.framework.send_cancellation import SendCancellation, agent_session, get_current_send_cancellation
from tests.framework.stream_test_helpers import (
    DummyToolkit,
    _RecordingRearm,
    _clear_event_drain,
    _start_event_drain,
)


def test_nested_drain_closes_rearm_scheduler():
    """A refused start closes a re-arm that _finish will never see."""
    from plugin.framework.async_drain_guard import drain_owner_scope

    class _ClosableRearm:
        def __init__(self) -> None:
            self.closed = 0

        def post(self, fn: object) -> None:
            del fn

        def post_after(self, delay: float, fn: object, on_fail: object) -> None:
            del delay, fn, on_fail

        def close(self) -> None:
            self.closed += 1

    class _BareRearm:
        def post(self, fn: object) -> None:
            del fn

        def close(self) -> None:
            pass

        def post_after(self, delay: float, fn: object, on_fail: object) -> None:
            del delay, fn, on_fail

    _clear_event_drain()
    closable = _ClosableRearm()
    bare = _BareRearm()
    try:
        with drain_owner_scope("mcp"):
            errors: list[object] = []
            outcome = DrainOutcome()
            run_stream_drain_loop(
                queue.Queue(),
                None,
                outcome,
                lambda _text, _is_thinking: None,
                on_stream_done=lambda _item: True,
                on_stopped=lambda: None,
                on_error=lambda payload: errors.append(payload),
                rearm=closable,
            )
            assert outcome.done is True
            assert closable.closed == 1
            assert len(errors) == 1

            bare_errors: list[object] = []
            bare_outcome = DrainOutcome()
            run_stream_drain_loop(
                queue.Queue(),
                None,
                bare_outcome,
                lambda _text, _is_thinking: None,
                on_stream_done=lambda _item: True,
                on_stopped=lambda: None,
                on_error=lambda payload: bare_errors.append(payload),
                rearm=bare,
            )
            assert bare_outcome.done is True
            assert len(bare_errors) == 1
    finally:
        _clear_event_drain()


def test_defer_until_drain_done_runs_immediately_when_blocking() -> None:
    from plugin.framework.async_stream import defer_until_drain_done

    seen: list[str] = []
    defer_until_drain_done(lambda: seen.append("now"))
    assert seen == ["now"]


def test_event_drain_caps_back_to_back_immediate_rearms(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework import async_stream

    q: queue.Queue = queue.Queue()
    outcome = DrainOutcome()

    scheduler = _RecordingRearm()

    drain = async_stream._EventDrain(
        async_stream._DrainState(
            q=q,
            apply_chunk_fn=lambda _text, _thinking: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _e: None,
            on_status_fn=None,
            on_approval_required=None,
            show_search_thinking=False,
            outcome=outcome
        ),
        scheduler,
        None,
        None
    )

    drain.start()

    # start() schedules the first slice via immediate post.
    assert len(scheduler.pending) == 1
    assert scheduler.pending[0][0] == "now"

    # Cap is 3 immediate re-arms. We mock q.qsize() since _drain_ready drains it all.
    with monkeypatch.context() as m:
        m.setattr(q, "qsize", lambda: 1)

        # 1-3. First three slices -> pending > 0 -> post (streaks 1-3)
        for _unused in range(3):
            scheduler.pump()
            assert len(scheduler.pending) == 1
            assert scheduler.pending[0][0] == "now"

        # 4. Fourth slice -> pending > 0 -> streak >= 3 -> post_after (gap)
        scheduler.pump()
        assert len(scheduler.pending) == 1
        assert scheduler.pending[0][0] == "later"
        assert scheduler.pending[0][1] == async_stream._DRAIN_YIELD_GAP_SEC

        # 5. Fifth slice -> pending > 0 -> post (streak 1 again)
        scheduler.pump()
        assert len(scheduler.pending) == 1
        assert scheduler.pending[0][0] == "now"


def test_async_callback_rearm_breaks_reference_cycles(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework import async_stream

    # Stub the internal factory to a class that keeps a strong reference to fn
    class FakeSliceCallback:
        def __init__(self, fn):
            self.fn = fn

        def notify(self):
            self.fn()

    monkeypatch.setattr(async_stream, "make_xcallback", FakeSliceCallback)

    class FakeService:
        def __init__(self):
            self.calls = []

        def addCallback(self, cb, data):
            self.calls.append((cb, data))

    service = FakeService()

    q: queue.Queue = queue.Queue()
    q.put((async_stream.StreamQueueKind.STREAM_DONE, "test"))

    outcome = DrainOutcome()

    def run_drain():
        rearm = async_stream._AsyncCallbackRearm(service)
        drain = async_stream._EventDrain(
            async_stream._DrainState(
                q=q,
                apply_chunk_fn=MagicMock(),
                on_stream_done=lambda _item: True,
                on_stopped=lambda: None,
                on_error=lambda _e: None,
                on_status_fn=None,
                on_approval_required=None,
                show_search_thinking=False,
                outcome=outcome
            ),
            rearm,
            None,
            None
        )
        drain.start()

        # Test drive notify
        if service.calls:
            cb, _ = service.calls.pop(0)
            cb.notify()

        return weakref.ref(drain), weakref.ref(rearm), cb

    # Global clear
    async_stream._event_drain = None

    # Disable GC so cyclic references aren't automatically collected
    gc.disable()
    try:
        drain_ref, rearm_ref, retained_cb = run_drain()

        # Late notify after close does nothing.
        retained_cb.notify()

        # Now clear retained_cb so that FakeSliceCallback's strong reference to
        # the bound _notify method (which holds the _AsyncCallbackRearm instance)
        # is dropped.
        retained_cb = None

        # The locals have dropped. They should be dead due to breaking the cycle.
        assert drain_ref() is None
        assert rearm_ref() is None

    finally:
        gc.enable()


def test_async_callback_rearm_runs_both_queued_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two slices queued before either notify both run. A fire after close does not."""
    from plugin.framework import async_stream

    class FakeSliceCallback:
        def __init__(self, fn):
            self.fn = fn

        def notify(self, _aData=None):
            self.fn()

    monkeypatch.setattr(async_stream, "make_xcallback", FakeSliceCallback)

    class FakeService:
        def __init__(self) -> None:
            self.calls: list[FakeSliceCallback] = []

        def addCallback(self, cb, _data):
            self.calls.append(cb)

    service = FakeService()
    rearm = async_stream._AsyncCallbackRearm(service)
    ran: list[str] = []
    try:
        rearm.post(lambda: ran.append("a"))
        rearm.post(lambda: ran.append("b"))
        for _step in range(8):
            if not service.calls:
                break
            service.calls.pop(0).notify()
        else:
            raise AssertionError("rearm kept scheduling")
        assert ran == ["a", "b"]
        rearm.close()
        rearm._enqueue(lambda: ran.append("late"))
        assert ran == ["a", "b"]
        assert service.calls == []
    finally:
        rearm.close()


def test_async_callback_for_drain_rearm_keeps_testing_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock-sidebar soffice sets WRITERAGENT_TESTING. Re-arm must still be possible."""
    from plugin.framework import queue_executor as qe

    sentinel = object()
    executor = qe.main
    previous_service = executor._async_callback_service
    previous_ctx = executor._ctx
    executor._async_callback_service = sentinel
    try:
        qe.main.install(qe.Policy.test_inline)
        assert qe.async_callback_for_drain_rearm() is sentinel
        saved_policy = qe.main.policy
        qe.main.install(qe.Policy.test_marshal)
        try:
            assert qe.async_callback_for_drain_rearm() is None
        finally:
            qe.main.install(saved_policy)
    finally:
        executor._async_callback_service = previous_service
        executor._ctx = previous_ctx


def test_drain_scheduler_override_none_uses_blocking_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A None hook selects _run_stream_drain_blocking (pumps idle before return).

    Counting global ``pump_ui_idle`` calls mixes leftover drain depth and queued
    main work from other tests on the same xdist worker. Spy the blocking loop
    directly, use a private executor, reset the drain guard, and surface
    ``on_error``. Depth gating belongs in ``test_pump_ui_idle_*``.
    """
    from plugin.framework import async_stream as stream_mod
    from plugin.framework import queue_executor as qe
    from plugin.framework.async_drain_guard import reset_sentry_state

    blocking_calls: list[object] = []
    real_blocking = stream_mod._run_stream_drain_blocking

    def spy_blocking(state, toolkit_arg, stop_checker, flush_pending, *args, **kwargs):
        blocking_calls.append(toolkit_arg)
        return real_blocking(state, toolkit_arg, stop_checker, flush_pending, *args, **kwargs)

    private_executor = qe.MainThread()
    pumps: list[object] = []
    real_pump = stream_mod.pump_ui_idle

    def spy_pump(toolkit_arg, **kwargs):
        pumps.append(toolkit_arg)
        kwargs.setdefault("executor", private_executor)
        return real_pump(toolkit_arg, **kwargs)

    monkeypatch.setattr(stream_mod, "_run_stream_drain_blocking", spy_blocking)
    monkeypatch.setattr(stream_mod, "pump_ui_idle", spy_pump)
    reset_sentry_state()
    previous = stream_mod.set_drain_scheduler_override(lambda: None)
    try:
        q: queue.Queue = queue.Queue()
        q.put((StreamQueueKind.CHUNK, "hello"))
        q.put((StreamQueueKind.STREAM_DONE, "end"))
        toolkit = DummyToolkit()
        outcome = DrainOutcome()
        applied: list[str] = []
        errors: list[object] = []

        run_stream_drain_loop(
            q,
            toolkit,
            outcome,
            lambda text, is_thinking: applied.append(text),
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=errors.append,
        )

        assert errors == []
        assert blocking_calls == [toolkit]
        assert applied == ["hello"]
        assert outcome.done is True
        assert pumps, "blocking drain returned without pump_ui_idle"
        assert all(tk is toolkit for tk in pumps)
    finally:
        stream_mod.set_drain_scheduler_override(previous)
        reset_sentry_state()


def test_event_drain_batches_one_slice_and_stops_on_terminal() -> None:
    """Ready items are one batch. STREAM_DONE ends the session and does not re-arm."""
    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    q.put((StreamQueueKind.CHUNK, "a"))
    q.put((StreamQueueKind.STATUS, "s"))
    q.put((StreamQueueKind.CHUNK, "b"))
    q.put((StreamQueueKind.STREAM_DONE, "end"))
    applied: list[str] = []
    statuses: list[str] = []
    done: list[object] = []
    epilogue: list[str] = []
    outcome = DrainOutcome()
    toolkit = DummyToolkit()
    try:
        from plugin.framework.async_stream import defer_until_drain_done

        run_stream_drain_loop(
            q,
            toolkit,
            outcome,
            lambda text, _thinking: applied.append(text),
            on_stream_done=lambda item: done.append(item) or True,
            on_stopped=lambda: None,
            on_error=lambda _e: None,
            on_status_fn=statuses.append,
            rearm=rearm,
        )
        assert outcome.done is False
        assert applied == []
        defer_until_drain_done(lambda: epilogue.append("after"))
        assert epilogue == []
        kind, delay = rearm.pump()
        assert (kind, delay) == ("now", None)
        assert statuses == ["s"]
        assert applied == ["ab"]
        assert done and done[0][0] == StreamQueueKind.STREAM_DONE
        assert epilogue == ["after"]
        assert outcome.done is True
        assert rearm.pending == []
        assert toolkit.idle_calls == 0
    finally:
        _clear_event_drain()


def test_event_drain_rearms_idle_then_next_batch() -> None:
    """An empty queue waits ~100 ms. The next slice keeps order."""
    from plugin.framework.async_stream import _DRAIN_IDLE_REARM_SEC

    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    applied: list[str] = []
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            q,
            DummyToolkit(),
            outcome,
            lambda text, _thinking: applied.append(text),
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _e: None,
            rearm=rearm,
        )
        assert rearm.pump() == ("now", None)
        assert applied == []
        kind, delay = rearm.pending[0][0], rearm.pending[0][1]
        assert kind == "later"
        assert delay == _DRAIN_IDLE_REARM_SEC
        q.put((StreamQueueKind.CHUNK, "one"))
        rearm.pump()
        assert applied == ["one"]
        q.put((StreamQueueKind.CHUNK, "two"))
        q.put((StreamQueueKind.STREAM_DONE, None))
        rearm.pump()
        assert applied == ["one", "two"]
        assert outcome.done is True
        assert rearm.pending == []
    finally:
        _clear_event_drain()


def test_event_drain_recovered_error_rearms_and_fatal_error_does_not() -> None:
    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    q.put((StreamQueueKind.ERROR, {"message": "boom"}))
    q.put((StreamQueueKind.CHUNK, "tail"))
    errors: list[object] = []
    applied: list[str] = []
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            q,
            None,
            outcome,
            lambda text, _thinking: applied.append(text),
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda payload: errors.append(payload) or True,
            rearm=rearm,
        )
        rearm.pump()
        assert errors
        assert applied == []
        assert outcome.done is False
        assert rearm.pending and rearm.pending[0][0] == "later"
        q.put((StreamQueueKind.STREAM_DONE, "ok"))
        rearm.pump()
        assert outcome.done is True
    finally:
        _clear_event_drain()

    rearm = _RecordingRearm()
    q = queue.Queue()
    q.put((StreamQueueKind.ERROR, {"message": "fatal"}))
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            q,
            None,
            outcome,
            lambda _t, _th: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _payload: False,
            rearm=rearm,
        )
        rearm.pump()
        assert outcome.done is True
        assert rearm.pending == []
    finally:
        _clear_event_drain()


def test_event_drain_stop_drops_control_tail_and_closed_slice_drops_late_chunks() -> None:
    """Stop still shows queued text and does not dispatch STREAM_DONE.

    A slice that fires after the session closed must not apply a chunk from
    a stopped or replaced turn.
    """
    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    applied: list[str] = []
    done: list[object] = []
    stopped: list[bool] = []
    stop_scope = SendCancellation()
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            q,
            DummyToolkit(),
            outcome,
            lambda text, _thinking: applied.append(text),
            on_stream_done=lambda item: done.append(item) or True,
            on_stopped=lambda: stopped.append(True),
            on_error=lambda _e: None,
            cancel=stop_scope,
            rearm=rearm,
        )
        rearm.pump()
        assert rearm.pending[0][0] == "later"
        stale = rearm.pending[0][2]
        stop_scope.cancel()
        q.put((StreamQueueKind.CHUNK, "tail"))
        q.put((StreamQueueKind.STREAM_DONE, "nope"))
        rearm.pump()
        assert applied == ["tail"]
        assert done == []
        assert stopped == [True]
        assert outcome.done is True
        q.put((StreamQueueKind.CHUNK, "next-turn"))
        stale()
        assert applied == ["tail"]
        assert done == []
    finally:
        _clear_event_drain()


def test_overlapping_event_drains_keep_the_pump_owner_until_both_finish() -> None:
    """Two documents' drains overlap and the first one started finishes first.

    The owner went back to None while the second drain still held the pump,
    so a different owner (MCP) could start under it.
    """
    from plugin.framework.async_drain_guard import NestedDrainOwnerError, get_drain_depth, get_drain_owner, drain_owner_scope

    # xdist can leave drain depth from an earlier test on this worker; without
    # a clean slate both releases leave owner="stream" and the final assert flakes.
    _clear_event_drain()
    rearm_a, rearm_b = _RecordingRearm(), _RecordingRearm()
    q_a: queue.Queue = queue.Queue()
    q_b: queue.Queue = queue.Queue()
    done_a, done_b = DrainOutcome(), DrainOutcome()
    try:
        _start_event_drain(q_a, rearm_a, done_a, [])
        _start_event_drain(q_b, rearm_b, done_b, [])
        q_a.put((StreamQueueKind.STREAM_DONE, "a"))
        rearm_a.pump()
        assert done_a.done is True
        assert get_drain_owner() == "stream"
        with pytest.raises(NestedDrainOwnerError):
            with drain_owner_scope("mcp"):
                pass
        q_b.put((StreamQueueKind.STREAM_DONE, "b"))
        rearm_b.pump()
        assert done_b.done is True
        assert get_drain_owner() is None
        assert get_drain_depth() == 0
    finally:
        _clear_event_drain()


def test_idle_drain_survives_gc_while_another_document_streams() -> None:
    """Doc A waits for its next slice while doc B starts streaming; a collection must not free A's drain."""
    _clear_event_drain()
    q_a: queue.Queue = queue.Queue()
    outcome_a = DrainOutcome()
    rearm_a = _RecordingRearm()
    # The idle timer thread holds only a weak reference to its re-arm.
    rearm_a_ref = weakref.ref(rearm_a)
    try:
        _start_event_drain(q_a, rearm_a, outcome_a, [])
        del rearm_a
        _start_event_drain(queue.Queue(), _RecordingRearm(), DrainOutcome(), [])
        gc.collect()
        waiting = rearm_a_ref()
        assert waiting is not None
        q_a.put((StreamQueueKind.STREAM_DONE, "a"))
        waiting.pump()
        assert outcome_a.done is True
        del waiting
        gc.collect()
        assert rearm_a_ref() is None
    finally:
        _clear_event_drain()


def test_deferral_after_clear_does_not_attach_to_another_documents_drain() -> None:
    """Doc B's send returned without a drain; its completion must not wait for doc A."""
    from plugin.framework.async_stream import clear_drain_capture, defer_until_drain_done

    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    outcome = DrainOutcome()
    seen: list[str] = []
    try:
        _start_event_drain(q, rearm, outcome, [])
        defer_until_drain_done(lambda: seen.append("a-epilogue"))
        # Doc B's send callback starts here.
        clear_drain_capture()
        defer_until_drain_done(lambda: seen.append("b-now"))
        assert seen == ["b-now"]
        q.put((StreamQueueKind.STREAM_DONE, "a"))
        rearm.pump()
        assert seen == ["b-now", "a-epilogue"]
    finally:
        _clear_event_drain()


def test_nested_owner_refusal_clears_drain_capture() -> None:
    """Nested-owner refusal in run_async_worker_with_drain must not attach later deferrals to doc A."""
    from plugin.framework.async_stream import defer_until_drain_done, run_async_worker_with_drain

    rearm = _RecordingRearm()
    q_a: queue.Queue = queue.Queue()
    outcome_a = DrainOutcome()
    seen: list[str] = []
    errors: list[object] = []
    worker_started = False

    def _worker(_q, _cancel):
        nonlocal worker_started
        worker_started = True

    try:
        _start_event_drain(q_a, rearm, outcome_a, [])
        defer_until_drain_done(lambda: seen.append("a-epilogue"))

        run_async_worker_with_drain(
            None,
            _worker,
            None,
            None,
            errors.append,
        )
        defer_until_drain_done(lambda: seen.append("b-now"))

        assert worker_started is False
        assert len(errors) == 1
        assert seen == ["b-now"]
        q_a.put((StreamQueueKind.STREAM_DONE, "a"))
        rearm.pump()
        assert seen == ["b-now", "a-epilogue"]
    finally:
        _clear_event_drain()


def test_new_drain_owns_deferrals_made_after_it_starts() -> None:
    from plugin.framework.async_stream import defer_until_drain_done

    rearm_a, rearm_b = _RecordingRearm(), _RecordingRearm()
    q_a: queue.Queue = queue.Queue()
    q_b: queue.Queue = queue.Queue()
    seen: list[str] = []
    outcome_a, outcome_b = DrainOutcome(), DrainOutcome()
    try:
        _start_event_drain(q_a, rearm_a, outcome_a, [])
        _start_event_drain(q_b, rearm_b, outcome_b, [])
        defer_until_drain_done(lambda: seen.append("b"))
        q_a.put((StreamQueueKind.STREAM_DONE, "a"))
        rearm_a.pump()
        assert seen == []
        q_b.put((StreamQueueKind.STREAM_DONE, "b"))
        rearm_b.pump()
        assert seen == ["b"]
    finally:
        _clear_event_drain()


def test_on_drain_started_runs_only_after_first_slice_is_armed() -> None:
    rearm = _RecordingRearm()
    q: queue.Queue = queue.Queue()
    started = []
    outcome = DrainOutcome()
    applied: list[str] = []
    try:
        run_stream_drain_loop(
            q,
            DummyToolkit(),
            outcome,
            lambda text, _thinking: applied.append(text),
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _e: None,
            rearm=rearm,
            on_drain_started=lambda: started.append(1),
        )
        assert started == [1]
        assert len(rearm.pending) == 1
        assert rearm.pending[0][0] == "now"
        q.put((StreamQueueKind.STREAM_DONE, None))
        rearm.pump()
        assert outcome.done is True
    finally:
        _clear_event_drain()


def test_failed_arm_does_not_call_on_drain_started() -> None:
    class _FailingPostRearm:
        def __init__(self) -> None:
            self.closed = 0

        def post(self, fn: object) -> None:
            raise RuntimeError("arm boom")

        def post_after(self, delay: float, fn: object, on_fail: object) -> None:
            del delay, fn, on_fail

        def close(self) -> None:
            self.closed += 1

    rearm = _FailingPostRearm()
    q: queue.Queue = queue.Queue()
    started = []
    outcome = DrainOutcome()
    errors: list[object] = []
    try:
        run_stream_drain_loop(
            q,
            None,
            outcome,
            lambda _text, _thinking: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda payload: errors.append(payload),
            rearm=rearm,
            on_drain_started=lambda: started.append(1),
        )
        assert started == []
        assert outcome.done is True
        assert len(errors) == 1
        assert rearm.closed == 1
    finally:
        _clear_event_drain()


def test_finish_runs_epilogues_when_idle_callback_raises_recursion_error() -> None:
    from plugin.framework import async_stream
    from plugin.framework.async_drain_guard import (
        add_drain_idle_callback,
        remove_drain_idle_callback,
        get_drain_owner,
        reset_sentry_state,
    )

    q: queue.Queue = queue.Queue()
    outcome = DrainOutcome()

    scheduler = _RecordingRearm()

    drain = async_stream._EventDrain(
        async_stream._DrainState(
            q=q,
            apply_chunk_fn=lambda _text, _thinking: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _e: None,
            on_status_fn=None,
            on_approval_required=None,
            show_search_thinking=False,
            outcome=outcome,
        ),
        scheduler,
        None,
        None,
    )

    def failing_cb() -> None:
        raise RecursionError("failing idle cb")

    add_drain_idle_callback(failing_cb)
    epilogues_ran: list[int] = []

    try:
        drain.start()
        drain.epilogues.append(lambda: epilogues_ran.append(1))
        drain._finish()

        assert epilogues_ran == [1]
        assert get_drain_owner() is None
        assert drain.closed is True
    finally:
        remove_drain_idle_callback(failing_cb)
        _clear_event_drain()
        reset_sentry_state()


def test_enqueue_rolls_back_slice_when_poke_raises():
    from plugin.framework.async_stream import _AsyncCallbackRearm

    def other() -> None:
        pass

    def fn() -> None:
        pass

    class RaisingService:
        def addCallback(self, cb, data):
            rearm._pending.append(other)
            raise RuntimeError("poke failed")

    rearm = _AsyncCallbackRearm(RaisingService())
    with pytest.raises(RuntimeError, match="poke failed"):
        rearm._enqueue(fn)

    # _pending is the direct observable that failed-poke rollback pops fn while keeping foreign entries.
    assert rearm._pending == [other]


def test_idle_rearm_addcallback_failure_fails_drain_on_main_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework import async_stream
    from plugin.framework.async_drain_guard import get_drain_owner, reset_sentry_state
    from plugin.framework.queue_executor import SCOPE_UNSET

    class FakeSliceCallback:
        def __init__(self, fn) -> None:
            self.fn = fn

        def notify(self) -> None:
            self.fn()

    class MainRecorder:
        def __init__(self) -> None:
            self.posts: list[tuple[object, tuple[object, ...], object]] = []

        def post(self, fn, *args, bound_scope=SCOPE_UNSET) -> None:
            self.posts.append((fn, args, bound_scope))

    class FlakyService:
        def __init__(self) -> None:
            self.calls: list[tuple[FakeSliceCallback, object]] = []
            self.fail = False

        def addCallback(self, cb: FakeSliceCallback, data: object) -> None:
            if self.fail:
                raise RuntimeError("addCallback boom")
            self.calls.append((cb, data))

    reset_sentry_state()
    main_recorder = MainRecorder()
    monkeypatch.setattr(async_stream, "make_xcallback", FakeSliceCallback)
    monkeypatch.setattr(async_stream, "main", main_recorder)

    service = FlakyService()
    rearm = async_stream._AsyncCallbackRearm(service)
    rearm._timer.stop()

    errors: list[object] = []
    epilogues: list[str] = []
    outcome = DrainOutcome()
    drain = async_stream._EventDrain(
        async_stream._DrainState(
            q=queue.Queue(),
            apply_chunk_fn=MagicMock(),
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=errors.append,
            on_status_fn=None,
            on_approval_required=None,
            show_search_thinking=False,
            outcome=outcome,
        ),
        rearm,
        None,
        None,
    )

    try:
        drain.start()
        async_stream.defer_until_drain_done(lambda: epilogues.append("ran"))
        cb, _ = service.calls.pop(0)
        cb.notify()

        service.fail = True
        rearm._on_idle_fire()

        assert not drain.closed
        assert get_drain_owner() == "stream"
        assert len(main_recorder.posts) == 1
        fn, args, bound_scope = main_recorder.posts[0]
        assert bound_scope is None

        fn(*args)  # type: ignore[operator]
        assert outcome.done is True
        assert outcome.reason == "error"
        assert len(errors) == 1
        assert epilogues == ["ran"]
        assert get_drain_owner() is None
        assert drain.closed is True
        assert async_stream._event_drain is None

        fn(*args)  # type: ignore[operator]
        assert len(errors) == 1
    finally:
        _clear_event_drain()




def test_blocking_drain_suspends_automatic_gc_and_restores_it() -> None:
    """The blocking fallback holds SolarMutex between pumps; keep worker GC from freeing PyUNO there."""

    from plugin.framework import async_stream as stream_mod
    from plugin.framework.async_drain_guard import reset_sentry_state

    reset_sentry_state()
    was = gc.isenabled()
    gc.enable()
    seen: list[bool] = []
    q: queue.Queue = queue.Queue()
    q.put((StreamQueueKind.CHUNK, "hello"))
    q.put((StreamQueueKind.STREAM_DONE, "end"))
    outcome = DrainOutcome()

    def on_done(_item):
        outcome.done = True
        return True

    state = stream_mod._DrainState(
        q=q,
        apply_chunk_fn=lambda _text, _thinking=False: seen.append(gc.isenabled()),
        on_stream_done=on_done,
        on_stopped=lambda: None,
        on_error=lambda payload: pytest.fail("unexpected drain error: %r" % (payload,)),
        on_status_fn=None,
        on_approval_required=None,
        show_search_thinking=False,
        outcome=outcome,
    )
    try:
        stream_mod._run_stream_drain_blocking(state, None, None, None)
        assert seen and not any(seen)
        assert gc.isenabled()
    finally:
        if not was:
            gc.disable()


def _open_send(rearm: _RecordingRearm, seen: list[Any]) -> tuple[Any, SendCancellation, StreamQueue]:
    scope = SendCancellation()
    session = agent_session(scope)
    session.__enter__()
    q = StreamQueue()
    run_stream_drain_loop(
        q,
        None,
        DrainOutcome(),
        lambda _t, _k: None,
        on_stream_done=lambda _i: seen.append(get_current_send_cancellation()) or True,
        on_stopped=lambda: None,
        on_error=lambda _e: None,
        cancel=scope,
        rearm=rearm,
    )
    return session, scope, q


def test_slice_runs_under_its_own_send_while_another_document_streams() -> None:
    first, second = _RecordingRearm(), _RecordingRearm()
    seen: list[Any] = []
    session_a, scope_a, queue_a = _open_send(first, seen)
    session_b, _scope_b, _q = _open_send(second, seen)
    try:
        queue_a.put((StreamQueueKind.STREAM_DONE, None))
        first.pump()
        assert seen == [scope_a]
    finally:
        _clear_event_drain()
        session_b.__exit__(None, None, None)
        session_a.__exit__(None, None, None)


def test_arm_failed_runs_under_the_drains_own_send() -> None:
    class _FailRearm(_RecordingRearm):
        def __init__(self) -> None:
            super().__init__()
            self.fails: list[Any] = []

        def post_after(self, delay: float, fn: Any, on_fail: Any) -> None:
            self.fails.append(on_fail)
            super().post_after(delay, fn, on_fail)

    rearm = _FailRearm()
    seen: list[Any] = []
    scope = SendCancellation()
    try:
        with agent_session(scope):
            run_stream_drain_loop(
                StreamQueue(),
                None,
                DrainOutcome(),
                lambda _t, _k: None,
                on_stream_done=lambda _i: True,
                on_stopped=lambda: None,
                on_error=lambda _e: seen.append(get_current_send_cancellation()),
                cancel=scope,
                rearm=rearm,
            )
        assert get_current_send_cancellation() is None
        rearm.pump()
        assert len(rearm.fails) == 1
        rearm.fails[0](RuntimeError("addCallback failed"))
        assert seen == [scope]
        assert get_current_send_cancellation() is None
    finally:
        _clear_event_drain()


def test_event_drain_ends_on_listener_boundary_from_batch() -> None:
    from plugin.framework import async_stream
    from plugin.framework.async_drain_guard import get_drain_owner
    from plugin.framework.uno_listeners import ListenerBoundary

    rearm = _RecordingRearm()
    q: StreamQueue = StreamQueue()
    q.put((StreamQueueKind.STATUS, "refresh"))
    outcome = DrainOutcome()
    errors: list[Any] = []
    epilogues: list[str] = []

    def _raise_boundary(_msg: str) -> None:
        raise ListenerBoundary("disposed", RuntimeError("Frame disposed"))

    try:
        run_stream_drain_loop(
            q,
            None,
            outcome,
            lambda _t, _k: None,
            on_stream_done=lambda _i: True,
            on_stopped=lambda: None,
            on_error=errors.append,
            on_status_fn=_raise_boundary,
            rearm=rearm,
        )
        async_stream.defer_until_drain_done(lambda: epilogues.append("ran"))
        rearm.pump()

        assert outcome.done is True
        assert outcome.reason == "error"
        assert len(errors) == 1
        assert errors[0]["details"]["type"] == "ListenerBoundary"
        assert get_drain_owner() is None
        assert epilogues == ["ran"]
        assert async_stream._event_drain is None
        assert rearm.pending == []
    finally:
        _clear_event_drain()


def test_event_drain_ends_on_listener_boundary_from_slice_stop() -> None:
    from plugin.framework import async_stream
    from plugin.framework.async_drain_guard import get_drain_owner
    from plugin.framework.uno_listeners import ListenerBoundary

    rearm = _RecordingRearm()
    scope = SendCancellation()
    scope.cancel()
    outcome = DrainOutcome()
    errors: list[Any] = []
    epilogues: list[str] = []

    def _raise_boundary() -> None:
        raise ListenerBoundary("disposed", RuntimeError("Frame disposed"))

    try:
        run_stream_drain_loop(
            StreamQueue(),
            None,
            outcome,
            lambda _t, _k: None,
            on_stream_done=lambda _i: True,
            on_stopped=lambda: None,
            on_error=errors.append,
            cancel=scope,
            flush_pending=_raise_boundary,
            rearm=rearm,
        )
        async_stream.defer_until_drain_done(lambda: epilogues.append("ran"))
        rearm.pump()

        assert outcome.done is True
        assert outcome.reason == "error"
        assert len(errors) == 1
        assert errors[0]["details"]["type"] == "ListenerBoundary"
        assert get_drain_owner() is None
        assert epilogues == ["ran"]
        assert async_stream._event_drain is None
        assert rearm.pending == []
    finally:
        _clear_event_drain()


def test_run_async_worker_with_drain_busy_owner_reports_friendly_message() -> None:
    from plugin.framework.async_drain_guard import acquire_drain_owner, release_drain_owner
    from plugin.framework.async_stream import run_async_worker_with_drain

    _clear_event_drain()
    errors: list[Any] = []
    acquire_drain_owner("stream")
    try:
        run_async_worker_with_drain(
            None,
            lambda _q: None,
            None,
            None,
            errors.append,
            name="test-nested",
        )
    finally:
        release_drain_owner()
        _clear_event_drain()

    assert len(errors) == 1
    assert errors[0]["message"] == "Another request is already running. Wait for it to finish and try again."
    assert "Nested stream drain" not in errors[0]["message"]
