# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for async_stream core drain loop and basic worker."""

import queue
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.async_stream import DrainOutcome, StreamQueue, _format_agent_tool_stream_line, run_stream_drain_loop
from plugin.framework.worker_pool import run_in_background
from plugin.framework.send_cancellation import SendCancellation
from tests.framework.stream_test_helpers import DummyToolkit, _drain
from plugin.tests.testing_utils import cancelled_scope


def test_run_async_worker_with_drain_next_tool_keeps_pumping():
    """NEXT_TOOL must not end the generic worker drain before later items."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    q = StreamQueue()
    q.put((StreamQueueKind.NEXT_TOOL,))
    q.put((StreamQueueKind.CHUNK, "kept"))
    q.put((StreamQueueKind.STREAM_DONE, "end"))
    seen = []
    applied = []

    def worker(worker_q):
        del worker_q

    def on_done(item):
        seen.append(item[0] if isinstance(item, tuple) else item)

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(
            ctx,
            worker,
            lambda text, is_thinking: applied.append((text, is_thinking)),
            on_done,
            None,
            q=q,
        )

    assert StreamQueueKind.NEXT_TOOL in seen
    assert StreamQueueKind.STREAM_DONE in seen
    assert ("kept", False) in applied


def test_run_stream_drain_loop_next_tool_false_keeps_pumping():
    """A false NEXT_TOOL return is the tool loop's keep-pumping signal."""
    q = queue.Queue()
    q.put((StreamQueueKind.NEXT_TOOL,))
    q.put((StreamQueueKind.CHUNK, "still"))
    q.put((StreamQueueKind.STREAM_DONE, None))
    seen = []
    applied = []

    def on_stream_done(item):
        seen.append(item[0])
        return item[0] == StreamQueueKind.STREAM_DONE

    run_stream_drain_loop(
        q,
        None,
        DrainOutcome(),
        lambda text, is_thinking: applied.append((text, is_thinking)),
        on_stream_done=on_stream_done,
        on_stopped=lambda: None,
        on_error=lambda err: None,
    )
    assert seen == [StreamQueueKind.NEXT_TOOL, StreamQueueKind.STREAM_DONE]
    assert ("still", False) in applied


def test_run_async_worker_with_drain_none_apply_chunk():
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    done_calls = []

    def worker(q):
        q.put((StreamQueueKind.CHUNK, "hello"))
        q.put((StreamQueueKind.STREAM_DONE, "ok"))

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(
            ctx,
            worker,
            None,
            lambda item: done_calls.append(item) or True,
            None,
        )

    assert done_calls == [(StreamQueueKind.STREAM_DONE, "ok")]


@pytest.mark.parametrize("toolkit_factory", [DummyToolkit, lambda: None], ids=["with-toolkit", "toolkit-none"])
def test_run_stream_drain_loop_basic(toolkit_factory):
    outcome, applied, _errors, _stopped, _done = _drain(
        [(StreamQueueKind.CHUNK, "hello"), (StreamQueueKind.STREAM_DONE, None)],
        toolkit=toolkit_factory(),
    )
    assert outcome.done is True
    assert ("hello", False) in applied


def test_run_stream_drain_loop_thinking():
    q = queue.Queue()
    q.put((StreamQueueKind.THINKING, "hmmm"))
    q.put((StreamQueueKind.STREAM_DONE, None))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()

    applied = []
    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=lambda i: True, on_stopped=lambda: None, on_error=lambda e: None
    )

    assert outcome.done is True
    assert ("[Thinking] ", True) in applied
    assert ("hmmm", True) in applied
    assert (" /thinking\n", True) in applied


def test_run_stream_drain_loop_error():
    q = queue.Queue()
    q.put((StreamQueueKind.ERROR, ValueError("test error")))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()

    errors = []
    def on_error(e):
        errors.append(e)

    run_stream_drain_loop(
        q, toolkit, outcome, lambda t, is_thinking: None,
        on_stream_done=lambda i: True, on_stopped=lambda: None, on_error=on_error
    )

    assert outcome.done is True
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)


def test_ui_thread_graceful_recovery():
    """Chunks queued before an ERROR item still drain before on_error fires."""
    q = queue.Queue()
    toolkit = DummyToolkit()
    outcome = DrainOutcome()
    applied = []
    applied_before_error = []
    errors = []

    def on_error(err):
        applied_before_error.extend(applied)
        errors.append(err)

    q.put((StreamQueueKind.CHUNK, "hello"))
    q.put((StreamQueueKind.CHUNK, "world"))
    q.put((StreamQueueKind.ERROR, ValueError("worker thread crashed due to JSON error")))

    run_stream_drain_loop(
        q,
        toolkit,
        outcome,
        lambda t, is_thinking: applied.append((t, is_thinking)),
        on_stream_done=lambda i: True,
        on_stopped=lambda: None,
        on_error=on_error,
    )

    assert outcome.done is True
    assert applied_before_error == [("helloworld", False)]
    assert applied == [("helloworld", False)]
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)


def test_run_stream_drain_loop_error_on_error_true_drops_batch_tail():
    """Recovered ERROR keeps the drain, but items already pulled are the failed attempt."""
    q = queue.Queue()
    q.put((StreamQueueKind.ERROR, ValueError("recoverable")))
    q.put((StreamQueueKind.CHUNK, "stale"))
    q.put((StreamQueueKind.STREAM_DONE, "stale-done"))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()
    applied = []
    errors = []
    done = []

    def on_error(e):
        errors.append(e)
        q.put((StreamQueueKind.CHUNK, "after retry"))
        q.put((StreamQueueKind.STREAM_DONE, "replacement"))
        return True

    def stream_done(item):
        done.append(item)
        return True

    run_stream_drain_loop(
        q,
        toolkit,
        outcome,
        lambda t, is_thinking: applied.append(t),
        on_stream_done=stream_done,
        on_stopped=lambda: None,
        on_error=on_error,
    )

    assert outcome.done is True
    assert len(errors) == 1
    assert "stale" not in applied
    assert "after retry" in applied
    assert done[0][1] == "replacement"


def test_worker_exception_on_error_true_still_applies_later_chunk():
    """Wrapper must not queue STREAM_DONE after ERROR when recovery continues."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    shared: StreamQueue = StreamQueue()
    applied = []
    errors = []

    def worker(_worker_q):
        raise RuntimeError("boom")

    def on_error(e):
        errors.append(e)
        shared.put((StreamQueueKind.CHUNK, "after retry"))
        shared.put((StreamQueueKind.STREAM_DONE, None))
        return True

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(
            ctx,
            worker,
            lambda text, _is_thinking: applied.append(text),
            lambda _item: None,
            on_error,
            q=shared,
        )

    assert len(errors) == 1
    assert "after retry" in applied


def test_closed_over_queue_error_skips_wrapper_stream_done():
    """Puts on a closed-over raw queue must still set saw_terminal (send_handlers)."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    shared: StreamQueue = StreamQueue()
    applied = []
    done_payloads = []
    errors = []

    def worker(_worker_q):
        # Ignore the passed queue; put on the closed-over one.
        shared.put((StreamQueueKind.ERROR, {"message": "fail", "code": "X"}))

    def on_error(e):
        errors.append(e)
        shared.put((StreamQueueKind.CHUNK, "recovered"))
        shared.put((StreamQueueKind.STREAM_DONE, "ok"))
        return True

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(
            ctx,
            worker,
            lambda text, _is_thinking: applied.append(text),
            lambda item: done_payloads.append(item),
            on_error,
            q=shared,
        )

    assert len(errors) == 1
    assert "recovered" in applied
    # on_done receives the STREAM_DONE item; payload must be our "ok", not a
    # wrapper None that would have ended the drain before "recovered".
    assert any(p == "ok" or (isinstance(p, tuple) and p[-1] == "ok") for p in done_payloads)


def test_worker_error_put_then_raise_queues_single_error(caplog):
    """If the worker puts ERROR and then raises, only one ERROR must be queued."""
    import logging
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    shared: StreamQueue = StreamQueue()
    applied = []
    errors = []

    def worker(worker_q):
        worker_q.put((StreamQueueKind.ERROR, {"message": "first error"}))
        raise RuntimeError("boom after error put")

    def on_error(err):
        errors.append(err)
        shared.put((StreamQueueKind.CHUNK, "recovered"))
        shared.put((StreamQueueKind.STREAM_DONE, None))
        return True

    with caplog.at_level(logging.ERROR, logger="plugin.framework.async_stream"):
        with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
            run_async_worker_with_drain(
                ctx,
                worker,
                lambda text, _is_thinking: applied.append(text),
                lambda _item: None,
                on_error,
                q=shared,
            )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if any(r.exc_info is not None for r in caplog.records):
                break
            time.sleep(0.01)

    assert any(r.exc_info is not None for r in caplog.records)
    assert len(errors) == 1
    assert errors[0] == {"message": "first error"}
    assert "recovered" in applied
    assert shared.empty()


def test_non_tuple_terminal_skips_wrapper_stream_done():
    """A list or bare kind is terminal, so the wrapper must not add STREAM_DONE."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    def _run(terminal):
        ctx = MagicMock()
        toolkit = DummyToolkit()
        shared: StreamQueue = StreamQueue()
        done = []

        def worker(worker_q):
            worker_q.put(terminal)

        with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
            run_async_worker_with_drain(
                ctx,
                worker,
                lambda _text, _is_thinking: None,
                lambda item: done.append(item),
                lambda _err: None,
                q=shared,
            )

        assert shared.empty()
        assert done == [terminal]

    _run([StreamQueueKind.STREAM_DONE, "from-list"])
    _run(StreamQueueKind.STREAM_DONE)


def test_run_async_worker_with_drain_toolkit_none_still_runs():
    """No-toolkit path runs normally without error."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    errors = []
    done_calls = []

    def worker(q):
        q.put((StreamQueueKind.STREAM_DONE, {"ok": True}))

    with patch("plugin.framework.async_stream.get_toolkit", return_value=None):
        run_async_worker_with_drain(
            ctx,
            worker,
            None,
            on_done_fn=lambda item: done_calls.append(item),
            on_error_fn=lambda err: errors.append(err),
            name="test-worker",
        )

    assert errors == []
    assert len(done_calls) == 1
    assert done_calls[0] == (StreamQueueKind.STREAM_DONE, {"ok": True})


def test_run_async_worker_with_drain_failed_event_arm_does_not_start_worker():
    """When event arm fails, on_error_fn is called and the worker is never started."""
    from plugin.framework.async_stream import run_async_worker_with_drain, set_drain_scheduler_override
    from plugin.framework.async_drain_guard import reset_sentry_state

    class _FailingPostRearm:
        def __init__(self) -> None:
            self.closed = 0

        def post(self, fn: object) -> None:
            raise RuntimeError("arm boom")

        def post_after(self, delay: float, fn: object, on_fail: object) -> None:
            del delay, fn, on_fail

        def close(self) -> None:
            self.closed += 1

    worker_started = [False]
    errors = []
    prev_override = set_drain_scheduler_override(lambda: _FailingPostRearm())
    reset_sentry_state()
    try:
        run_async_worker_with_drain(
            MagicMock(),
            lambda _q: worker_started.__setitem__(0, True),
            None,
            None,
            on_error_fn=lambda err: errors.append(err),
            name="failing-arm-worker",
        )
        assert worker_started[0] is False
        assert len(errors) == 1
    finally:
        set_drain_scheduler_override(prev_override)
        reset_sentry_state()


def test_on_done_body_type_error_mentioning_positional_argument_is_not_retried():
    """A TypeError inside on_done must not be treated as the wrong arity."""
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    calls = []
    errors = []

    def worker(worker_q):
        worker_q.put((StreamQueueKind.STREAM_DONE, {"ok": True}))

    def on_done(item=None):
        calls.append(item)
        raise TypeError("helper() takes 1 positional argument but 2 were given")

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(ctx, worker, None, on_done, errors.append)

    assert len(calls) == 1
    assert calls[0][0] is StreamQueueKind.STREAM_DONE
    assert errors


def test_stream_completion_zero_arg_on_done_is_called_once():
    from plugin.framework.async_stream import run_stream_completion_async

    client = MagicMock()
    client.stream_completion.return_value = "stop"
    calls = []
    errors = []

    with patch("plugin.framework.async_stream.get_toolkit", return_value=DummyToolkit()):
        run_stream_completion_async(MagicMock(), client, "p", "s", 10, None, lambda: calls.append("go"), errors.append)

    assert calls == ["go"]
    assert errors == []


def test_on_done_internal_type_error_is_not_retried_as_zero_arg():
    from plugin.framework.async_stream import run_async_worker_with_drain

    ctx = MagicMock()
    toolkit = DummyToolkit()
    calls = []

    def worker(worker_q):
        worker_q.put((StreamQueueKind.STREAM_DONE, {"ok": True}))

    def on_done(*args):
        calls.append(args)
        if args:
            raise TypeError("'NoneType' object is not subscriptable")

    with patch("plugin.framework.async_stream.get_toolkit", return_value=toolkit):
        run_async_worker_with_drain(ctx, worker, None, on_done, lambda _e: None)

    assert len(calls) == 1
    assert calls[0][0][0] is StreamQueueKind.STREAM_DONE
    assert calls[0][0][1] == {"ok": True}


def test_run_stream_drain_loop_stop_checker_mid_batch():
    q = queue.Queue()
    q.put((StreamQueueKind.CHUNK, "first "))
    q.put((StreamQueueKind.CHUNK, "second "))
    q.put((StreamQueueKind.CHUNK, "third "))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()
    stopped_called = [False]
    applied = []
    cancel = SendCancellation()
    items_seen = [0]

    def is_cancelled() -> bool:
        items_seen[0] += 1
        return items_seen[0] > 2

    cancel.is_cancelled = is_cancelled  # type: ignore

    def apply_chunk(t, is_thinking):
        applied.append(t)

    def on_stopped():
        stopped_called[0] = True

    # To prevent the while loop in run_stream_drain_loop from hanging, we need to return True for stop_checker on the first run after setting `stop_flag` to True.
    # But since there is no `stream_done` at the end of the batch, the loop would just block on `q.get()`.
    # Actually `q.put((StreamQueueKind.STREAM_DONE, None))` might not be executed when `stop_checker` flips mid stream.
    # We should add a `stream_done` to break the loop normally if `stop_checker` somehow didn't stop the loop.
    q.put((StreamQueueKind.STREAM_DONE, None))

    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=lambda i: True, on_stopped=on_stopped, on_error=lambda e: None, cancel=cancel
    )

    assert stopped_called[0] is True
    assert outcome.done is True
    # The first chunk is handled before Stop. CHUNK items already pulled
    # into the rest of the batch are still applied. STREAM_DONE is not.
    assert "".join(applied) == "first second third "


def test_run_stream_drain_loop_callback_raises():
    q = queue.Queue()
    q.put((StreamQueueKind.CHUNK, "hello"))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()

    def apply_chunk(t, is_thinking):
        raise RuntimeError("apply_chunk error")

    def on_error(e):
        raise RuntimeError("on_error error")

    # It should not hang, but gracefully mark job_done as True
    # and swallow the exception in the catch-all.
    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=lambda i: True, on_stopped=lambda: None, on_error=on_error
    )

    assert outcome.done is True


def test_run_stream_drain_loop_tool_done_continue():
    q = queue.Queue()
    q.put((StreamQueueKind.TOOL_DONE, "call_123", "web_search", '{"q": "answer"}', '{"status": "ok"}'))
    q.put((StreamQueueKind.CHUNK, "next chunk"))

    toolkit = None
    outcome = DrainOutcome()
    applied = []
    tools_done = []

    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    def on_stream_done(item):
        if item[0] == StreamQueueKind.TOOL_DONE:
            tools_done.append(item)
            return False # Continue the loop!
        elif item[0] == StreamQueueKind.STREAM_DONE:
            return True
        return False

    def noop(*args, **kwargs):
        pass

    q.put((StreamQueueKind.STREAM_DONE, None))

    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=on_stream_done, on_stopped=noop, on_error=noop
    )

    assert outcome.done is True
    assert len(tools_done) == 1
    assert tools_done[0][1] == "call_123"
    assert ("next chunk", False) in applied


def test_run_stream_drain_loop_stopped():
    q = queue.Queue()
    q.put((StreamQueueKind.STOPPED,))

    toolkit = DummyToolkit()
    outcome = DrainOutcome()
    stopped_called = [False]

    def on_stopped():
        stopped_called[0] = True

    run_stream_drain_loop(
        q, toolkit, outcome, lambda t, is_thinking: None,
        on_stream_done=lambda i: True, on_stopped=on_stopped, on_error=lambda e: None
    )

    assert stopped_called[0] is True
    assert outcome.done is True


def test_run_stream_drain_loop_tool_thinking():
    q = queue.Queue()
    q.put((StreamQueueKind.TOOL_THINKING, "Searching google..."))
    q.put((StreamQueueKind.STREAM_DONE, None))

    outcome = DrainOutcome()

    applied = []
    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    def stream_done(item):
        return True

    def noop(*args, **kwargs):
        pass

    # With show_search_thinking=True, it should apply the chunk
    run_stream_drain_loop(
        q, None, outcome, apply_chunk,
        on_stream_done=stream_done, on_stopped=noop, on_error=noop, show_search_thinking=True
    )

    assert outcome.done is True
    assert ("Searching google...", True) in applied

    # With show_search_thinking=False, it should NOT apply the chunk
    q2 = queue.Queue()
    q2.put((StreamQueueKind.TOOL_THINKING, "Searching bing..."))
    q2.put((StreamQueueKind.STREAM_DONE, None))

    outcome2 = DrainOutcome()
    applied2 = []
    def apply_chunk2(t, is_thinking):
        applied2.append((t, is_thinking))

    run_stream_drain_loop(
        q2, None, outcome2, apply_chunk2,
        on_stream_done=stream_done, on_stopped=noop, on_error=noop, show_search_thinking=False
    )

    assert outcome2.done is True
    assert len(applied2) == 0


def test_run_stream_drain_loop_complex_interleaving():
    # Test a realistic stream involving thinking, chunking, status, tool_done, and final_done
    q = queue.Queue()
    q.put((StreamQueueKind.STATUS, "Searching..."))
    q.put((StreamQueueKind.THINKING, "I need to check the web."))
    q.put((StreamQueueKind.THINKING, " Looking up..."))
    q.put((StreamQueueKind.CHUNK, "Based on my research, "))
    q.put((StreamQueueKind.STATUS, "Writing..."))
    q.put((StreamQueueKind.CHUNK, "the answer is 42."))
    q.put((StreamQueueKind.TOOL_DONE, "call_123", "web_search", '{"q": "answer"}', '{"status": "ok"}'))
    q.put((StreamQueueKind.FINAL_DONE, " That is all."))

    toolkit = None
    outcome = DrainOutcome()

    applied = []
    statuses = []
    tools_done = []

    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    def on_status(s):
        statuses.append(s)

    def stream_done(item):
        kind = item[0] if isinstance(item, tuple) else item
        if kind == StreamQueueKind.TOOL_DONE:
            tools_done.append(item)
            return True # stop the loop for testing purposes
        if kind == StreamQueueKind.FINAL_DONE:
            applied.append((item[1], False))
            return True
        return False

    def noop(*args, **kwargs):
        pass

    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=stream_done, on_stopped=noop, on_error=noop, on_status_fn=on_status
    )

    assert outcome.done is True

    # Assert specific sequence of flushes
    assert statuses == ["Searching...", "Writing..."]

    # Check what was applied to the UI in order
    assert applied[0] == ("[Thinking] ", True)
    assert applied[1] == ("I need to check the web. Looking up...", True)
    assert applied[2] == (" /thinking\n", True)
    # The batching combines consecutive content chunks into a single flush
    assert applied[3] == ("Based on my research, the answer is 42.", False)

    assert len(tools_done) == 1
    assert tools_done[0][1] == "call_123"

    assert len(applied) == 4


def test_run_stream_drain_loop_next_tool_and_approval():
    q = queue.Queue()
    q.put((StreamQueueKind.APPROVAL_REQUIRED, "Do you allow file access?", "read_file", '{"path": "test.txt"}', "req_1"))
    q.put((StreamQueueKind.NEXT_TOOL,))
    # NEXT_TOOL must not set job_done; otherwise this tail would be dropped.
    q.put((StreamQueueKind.CHUNK, "after-next"))
    q.put((StreamQueueKind.STREAM_DONE, "end"))

    toolkit = None
    outcome = DrainOutcome()

    applied = []
    approvals = []
    stream_done_items = []

    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    def stream_done(item):
        stream_done_items.append(item)
        if item[0] == StreamQueueKind.NEXT_TOOL:
            return True
        if item[0] == StreamQueueKind.STREAM_DONE:
            return True
        return False

    def on_stopped():
        pass

    def on_approval(item):
        approvals.append(item)

    run_stream_drain_loop(
        q, toolkit, outcome, apply_chunk,
        on_stream_done=stream_done, on_stopped=on_stopped, on_error=lambda e: None,
        on_approval_required=on_approval
    )

    assert outcome.done is True
    assert [item[0] for item in stream_done_items] == [
        StreamQueueKind.NEXT_TOOL,
        StreamQueueKind.STREAM_DONE,
    ]
    assert ("after-next", False) in applied

    assert len(approvals) == 1
    assert approvals[0] == (
        StreamQueueKind.APPROVAL_REQUIRED,
        "Do you allow file access?",
        "read_file",
        '{"path": "test.txt"}',
        "req_1",
    )


def test_run_stream_drain_loop_connection_drop():
    q = queue.Queue()
    outcome = DrainOutcome()
    toolkit = DummyToolkit()

    chunks_received = []
    error_received = []
    status_received = []
    first_chunk_delivered = threading.Event()
    second_chunk_delivered = threading.Event()

    def apply_chunk_fn(text, is_thinking=False):
        chunks_received.append((text, is_thinking))
        if text == "Hello ":
            first_chunk_delivered.set()
        elif text == "world":
            second_chunk_delivered.set()

    def on_stream_done(response):
        return True

    def on_stopped():
        pass

    def on_error(err):
        error_received.append(err)

    def on_status_fn(text):
        status_received.append(text)

    # Wait for the drain loop to deliver each chunk before queueing the next
    # item so chunks are not coalesced into one batch under scheduling delay.
    def worker():
        try:
            q.put((StreamQueueKind.CHUNK, "Hello "))
            assert first_chunk_delivered.wait(timeout=5.0), "Timed out waiting for first chunk delivery"
            q.put((StreamQueueKind.CHUNK, "world"))
            assert second_chunk_delivered.wait(timeout=5.0), "Timed out waiting for second chunk delivery"
            # Simulate a connection drop halfway
            raise ConnectionError("Connection dropped unexpectedly")
        except Exception as e:
            q.put((StreamQueueKind.ERROR, e))

    t = run_in_background(worker, dedicated=True)

    # Run the drain loop in the main thread (simulated)
    # The loop should terminate when outcome.done becomes True, which happens on error
    run_stream_drain_loop(
        q,
        toolkit,
        outcome,
        apply_chunk_fn,
        on_stream_done,
        on_stopped,
        on_error,
        on_status_fn,
    )

    t.join(timeout=5.0)
    assert not t.is_alive(), "Worker thread should have finished"

    # Verify that the error was caught and propagated (checked first so a wait
    # timeout in the worker surfaces directly instead of as a chunk mismatch)
    assert len(error_received) == 1
    assert isinstance(error_received[0], ConnectionError), error_received[0]
    assert str(error_received[0]) == "Connection dropped unexpectedly"

    # Verify that each chunk was delivered separately and in order
    assert chunks_received == [("Hello ", False), ("world", False)]

    # Verify that the job was marked as done
    assert outcome.done is True


def test_run_stream_drain_loop_rejects_string_kind():
    """First tuple element must be StreamQueueKind, not a bare str matching the value."""
    outcome, _applied, errors, _stopped, _done = _drain([("chunk", "bad")])
    assert outcome.done is True
    assert len(errors) == 1


def test_invalid_tag_on_error_raise_is_not_called_twice():
    """A raising on_error for a bare string tag is invoked once."""
    errors: list[object] = []

    def on_error(payload: object) -> None:
        errors.append(payload)
        raise RuntimeError("on_error error")

    outcome, *_ = _drain([("chunk", "bad")], on_error=on_error)
    assert outcome.done is True
    assert len(errors) == 1


def test_stopped_item_on_stopped_raise_is_not_an_error():
    """A raising on_stopped for a STOPPED item does not call on_error."""
    stopped: list[bool] = []

    def on_stopped() -> None:
        stopped.append(True)
        raise RuntimeError("stop handler failed")

    outcome, _applied, errors, _stopped, _done = _drain(
        [(StreamQueueKind.STOPPED, None)],
        on_stopped=on_stopped,
    )
    assert outcome.done is True
    assert stopped == [True]
    assert errors == []


def test_stop_checker_on_stopped_raise_is_not_an_error():
    """A raising on_stopped from the stop checker does not call on_error."""
    stopped: list[bool] = []

    def on_stopped() -> None:
        stopped.append(True)
        raise RuntimeError("stop handler failed")

    outcome, _applied, errors, _stopped, _done = _drain(
        [(StreamQueueKind.CHUNK, "hello")],
        on_stopped=on_stopped,
        cancel=cancelled_scope(),
    )
    assert outcome.done is True
    assert stopped == [True]
    assert errors == []


def test_run_stream_drain_loop_tool_call_and_tool_result():
    q = queue.Queue()
    payload_call = {"type": "tool_call", "name": "read_file"}
    payload_result = {"type": "tool_result", "content": "ok"}
    q.put((StreamQueueKind.TOOL_CALL, payload_call))
    q.put((StreamQueueKind.TOOL_RESULT, payload_result))
    q.put((StreamQueueKind.STREAM_DONE, None))

    outcome = DrainOutcome()
    applied = []

    def apply_chunk(t, is_thinking):
        applied.append((t, is_thinking))

    run_stream_drain_loop(
        q,
        None,
        outcome,
        apply_chunk,
        on_stream_done=lambda i: True,
        on_stopped=lambda: None,
        on_error=lambda e: None,
    )

    assert outcome.done is True
    assert any("[Tool call]" in t for t, th in applied if th)
    assert any("[Tool result]" in t for t, th in applied if th)
    assert any(payload_call["name"] in t for t, th in applied if th)


def test_stream_queue_terminal_subscribers_are_independent():
    """Verify StreamQueue per-drain subscriber event independence and lifecycle."""
    import threading

    q = StreamQueue()
    cell1 = q.subscribe_terminal()
    cell2 = q.subscribe_terminal()
    assert isinstance(cell1, threading.Event)
    assert not cell1.is_set()
    assert not cell2.is_set()
    assert cell1 is not cell2

    q.put((StreamQueueKind.STREAM_DONE, None))
    assert cell1.is_set()
    assert cell2.is_set()

    q.unsubscribe_terminal(cell1)
    assert cell2.is_set()

    cell3 = q.subscribe_terminal()
    assert not cell3.is_set()

    q.put((StreamQueueKind.FINAL_DONE, None))
    assert cell3.is_set()

    # A different Event that is not the same instance is not removed by unsubscribe_terminal
    other_event = threading.Event()
    cell4 = q.subscribe_terminal()
    assert not cell4.is_set()
    q.unsubscribe_terminal(other_event)
    assert cell4 in q._terminal_events

    # Non-terminal kinds do not set a fresh event
    cell5 = q.subscribe_terminal()
    assert not cell5.is_set()
    q.put((StreamQueueKind.CHUNK, "x"))
    assert not cell5.is_set()
    q.put((StreamQueueKind.TOOL_DONE, None))
    assert not cell5.is_set()

    # After the last unsubscribe, put of a terminal does not change old events
    q.unsubscribe_terminal(cell2)
    q.unsubscribe_terminal(cell3)
    q.unsubscribe_terminal(cell4)
    q.unsubscribe_terminal(cell5)
    assert len(q._terminal_events) == 0

    cell5.clear()
    q.put((StreamQueueKind.ERROR, None))
    assert not cell5.is_set()


@pytest.mark.verification
def test_format_agent_tool_stream_line_basic() -> None:
    res = _format_agent_tool_stream_line("TOOL:", {"arg": 1})
    assert '"arg": 1' in res


def test_format_agent_tool_stream_line_caps_long_payload() -> None:
    body = "x" * 600
    res = _format_agent_tool_stream_line("[Tool result]", {"rawOutput": body})
    assert body not in res
    assert res.endswith("...\n")


@pytest.mark.verification
@given(
    prefix=st.text(alphabet=st.characters(blacklist_categories=("Cs",), max_codepoint=127), min_size=1, max_size=10),
    data=st.one_of(st.text(max_size=20), st.integers(), st.dictionaries(st.text(max_size=5), st.integers())),
)
@settings(max_examples=50)
def test_hypothesis_format_agent_tool_stream_line_invariants(prefix: str, data: Any) -> None:
    res = _format_agent_tool_stream_line(prefix, data)
    assert isinstance(res, str)
    assert res.startswith("\n") and res.endswith("\n")
    assert prefix in res


def test_run_stream_drain_loop_error_handler():
    from plugin.framework.errors import format_error_payload

    q = queue.Queue()
    outcome = DrainOutcome()
    test_error = ValueError("Simulation error")
    formatted_error = format_error_payload(test_error)
    q.put((StreamQueueKind.ERROR, formatted_error))
    error_received = []

    def on_error(e):
        error_received.append(e)

    run_stream_drain_loop(
        q,
        DummyToolkit(),
        outcome,
        (lambda c, t: None),
        on_error=on_error,
        on_stream_done=(lambda x: True),
        on_stopped=(lambda: None),
    )
    assert outcome.done
    assert len(error_received) == 1
    assert error_received[0]["status"] == "error"
    assert error_received[0]["message"] == "Simulation error"


@pytest.mark.parametrize("locked", [True, False], ids=["locked", "unlocked"])
def test_stop_during_unlock_prompt_stops_and_sends_nothing(fake_keystore, locked: bool) -> None:
    import threading
    from plugin.chatbot.selection import create_validated_client
    from plugin.framework import config as fw_config, keystore
    from plugin.framework.async_stream import run_stream_completion_async

    endpoint = "https://openrouter.ai/api"
    fw_config.save({"endpoint": endpoint, "text_model": "vendor/model"})
    fw_config.save({"api_keys_by_endpoint": {endpoint: "sk-1"}})
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = locked

    scope = SendCancellation()
    release = threading.Event()
    threads: list[threading.Thread] = []

    def _on_get(_name: str) -> None:
        scope.cancel()
        release.wait(timeout=5)

    fake_keystore.on_get = _on_get

    client = create_validated_client(MagicMock(), "Edit")
    assert client is not None

    events: list[str] = []

    def _spawn(fn: Any, **_kwargs: Any) -> threading.Thread:
        t = threading.Thread(target=fn, daemon=True)
        threads.append(t)
        t.start()
        return t

    with (
        patch("plugin.framework.async_stream.get_toolkit", return_value=DummyToolkit()),
        patch("plugin.framework.async_stream.run_in_background", side_effect=_spawn),
        patch.object(client._transport, "send") as mock_send,
    ):
        run_stream_completion_async(
            MagicMock(),
            client,
            "hi",
            "sys",
            64,
            lambda *_a: None,
            lambda: events.append("done"),
            lambda _e: events.append("error"),
            cancel=scope,
            on_stopped_fn=lambda: events.append("stopped"),
        )
        assert events == ["stopped"]
        release.set()
        for t in threads:
            t.join(timeout=5)
            assert not t.is_alive()

    assert mock_send.call_count == 0
    assert events == ["stopped"]
    assert fake_keystore.last_cancel is scope
