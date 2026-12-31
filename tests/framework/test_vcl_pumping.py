from __future__ import annotations

from collections.abc import Callable
import threading
import time
from unittest.mock import MagicMock, patch

import pytest


def test_focus_preserved_restores_focus_window():
    from plugin.framework.vcl_pumping import focus_preserved

    focus_window = MagicMock()
    toolkit = MagicMock()
    toolkit.getFocusWindow.return_value = focus_window

    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        with focus_preserved(MagicMock()):
            pass

    focus_window.setFocus.assert_called_once()


def test_focus_preserved_prefers_explicit_query_over_toolkit():
    from plugin.framework.vcl_pumping import focus_preserved

    query = MagicMock()
    send_btn = MagicMock()
    toolkit = MagicMock()
    toolkit.getFocusWindow.return_value = send_btn
    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        with focus_preserved(MagicMock(), query):
            pass

    query.setFocus.assert_called_once()
    send_btn.setFocus.assert_not_called()


def test_focus_preserved_with_restore_focus():
    from plugin.framework.vcl_pumping import focus_preserved

    callback = MagicMock()
    with focus_preserved(MagicMock(), restore_focus=callback):
        pass
    callback.assert_called_once()


def test_focus_preserved_with_restore_object():
    from plugin.framework.vcl_pumping import focus_preserved

    field = MagicMock()
    with focus_preserved(MagicMock(), restore=field):
        pass
    field.setFocus.assert_called_once()


def test_focus_preserved_swallows_restore_exceptions():
    from plugin.framework.vcl_pumping import focus_preserved

    failing_callback = MagicMock(side_effect=RuntimeError("Focus restore failed"))
    with focus_preserved(MagicMock(), restore_focus=failing_callback):
        pass  # must not raise
    failing_callback.assert_called_once()


def test_focus_preserved_routes_through_restore_focus_callback():
    """With a session callback, focus_preserved never calls setFocus itself."""
    from plugin.framework.vcl_pumping import focus_preserved

    query = MagicMock()
    restore_focus = MagicMock()
    with patch("plugin.framework.vcl_pumping.get_toolkit") as mock_tk:
        with focus_preserved(MagicMock(), query, restore_focus=restore_focus):
            pass

    restore_focus.assert_called_once_with()
    query.setFocus.assert_not_called()
    mock_tk.assert_not_called()


def test_focus_preserved_callback_runs_when_block_raises():
    from plugin.framework.vcl_pumping import focus_preserved

    restore_focus = MagicMock()
    try:
        with focus_preserved(MagicMock(), restore_focus=restore_focus):
            raise ValueError("boom")
    except ValueError:
        pass
    restore_focus.assert_called_once_with()


def test_pump_vcl_events():
    from plugin.framework.vcl_pumping import pump_vcl_events

    assert pump_vcl_events(None) is False

    no_pe2i = object()
    assert pump_vcl_events(no_pe2i) is False

    toolkit = MagicMock()
    assert pump_vcl_events(toolkit) is True
    toolkit.processEventsToIdle.assert_called_once()

    failing_toolkit = MagicMock()
    failing_toolkit.processEventsToIdle.side_effect = RuntimeError("VCL error")
    assert pump_vcl_events(failing_toolkit) is False


@pytest.mark.parametrize("raises", [False, True])
def test_pump_vcl_events_clears_send_scope(raises: bool):
    from plugin.framework.send_cancellation import agent_session, get_current_send_cancellation
    from plugin.framework.vcl_pumping import pump_vcl_events

    seen: list[object] = []

    class FakeToolkit:
        def processEventsToIdle(self) -> None:
            seen.append(get_current_send_cancellation())
            if raises:
                raise RuntimeError("VCL error")

    with agent_session() as scope:
        assert get_current_send_cancellation() is scope
        result = pump_vcl_events(FakeToolkit())
        assert result is (not raises)
        assert seen == [None]
        assert get_current_send_cancellation() is scope

    assert get_current_send_cancellation() is None


def test_process_events_to_idle_calls_toolkit():
    from plugin.framework.vcl_pumping import process_events_to_idle

    toolkit = MagicMock()
    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        assert process_events_to_idle(MagicMock(), rounds=3) is True

    assert toolkit.processEventsToIdle.call_count == 3


def test_process_events_to_idle_suppressed_under_drain_owner():
    from plugin.framework.async_drain_guard import drain_owner_scope
    from plugin.framework.vcl_pumping import process_events_to_idle

    toolkit = MagicMock()
    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        with drain_owner_scope("stream"):
            assert process_events_to_idle(MagicMock(), rounds=2) is False

    assert toolkit.processEventsToIdle.call_count == 0


def test_process_events_to_idle_force_under_drain_owner():
    from plugin.framework.async_drain_guard import drain_owner_scope
    from plugin.framework.vcl_pumping import process_events_to_idle

    toolkit = MagicMock()
    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        with drain_owner_scope("stream"):
            assert process_events_to_idle(MagicMock(), rounds=2, force=True) is True

    assert toolkit.processEventsToIdle.call_count == 2


def test_process_events_to_idle_skips_nested_pump_inside_own_pump():
    from plugin.framework.vcl_pumping import process_events_to_idle, vcl_pump_active

    ctx = MagicMock()
    toolkit = MagicMock()
    nested_result: list[bool] = []

    def on_pe2i():
        assert vcl_pump_active() is True
        nested_result.append(process_events_to_idle(ctx))

    toolkit.processEventsToIdle.side_effect = on_pe2i

    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        res = process_events_to_idle(ctx)

    assert res is True
    assert nested_result == [False]
    assert toolkit.processEventsToIdle.call_count == 1
    assert vcl_pump_active() is False


def test_process_events_to_idle_force_still_pumps_when_nested():
    from plugin.framework.vcl_pumping import process_events_to_idle, vcl_pump_active

    ctx = MagicMock()
    toolkit = MagicMock()
    nested_result: list[bool] = []
    nested_entered = False

    def on_pe2i():
        nonlocal nested_entered
        assert vcl_pump_active() is True
        if not nested_entered:
            nested_entered = True
            nested_result.append(process_events_to_idle(ctx, force=True))

    toolkit.processEventsToIdle.side_effect = on_pe2i

    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        res = process_events_to_idle(ctx)

    assert res is True
    assert nested_result == [True]
    assert toolkit.processEventsToIdle.call_count == 2
    assert vcl_pump_active() is False


def test_wait_while_pumping_returns_true_when_event_set():
    from plugin.framework.vcl_pumping import wait_while_pumping

    done = threading.Event()
    pumps: list[bool] = []

    def _pe2i(_ctx: object, rounds: int = 1, force: bool = False) -> bool:
        del rounds
        pumps.append(force)
        done.set()
        return True

    with patch("plugin.framework.vcl_pumping.process_events_to_idle", side_effect=_pe2i):
        assert wait_while_pumping(done, MagicMock(), timeout=1.0) is True
    assert pumps
    assert all(force is False for force in pumps)


def test_wait_while_pumping_timeout_returns_false():
    from plugin.framework.vcl_pumping import wait_while_pumping

    done = threading.Event()
    with patch("plugin.framework.vcl_pumping.process_events_to_idle", return_value=False):
        assert wait_while_pumping(done, MagicMock(), timeout=0.05, poll_sec=0.01) is False
    assert not done.is_set()


def test_wait_while_pumping_swallows_pe2i_errors():
    from plugin.framework.vcl_pumping import wait_while_pumping

    done = threading.Event()
    n = {"i": 0}

    def _pe2i(_ctx: object, rounds: int = 1, force: bool = False) -> bool:
        del rounds, force
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("no toolkit")
        done.set()
        return True

    with patch("plugin.framework.vcl_pumping.process_events_to_idle", side_effect=_pe2i):
        assert wait_while_pumping(done, MagicMock(), timeout=1.0) is True


def test_wait_while_pumping_under_drain_owner_still_waits():
    from plugin.framework.async_drain_guard import drain_owner_scope
    from plugin.framework.vcl_pumping import wait_while_pumping

    done = threading.Event()
    toolkit = MagicMock()

    def _set_done() -> None:
        time.sleep(0.02)
        done.set()

    worker = threading.Thread(target=_set_done)
    with patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
        with drain_owner_scope("stream"):
            worker.start()
            assert wait_while_pumping(done, MagicMock(), timeout=1.0, poll_sec=0.01) is True
            worker.join()
    toolkit.processEventsToIdle.assert_not_called()


def _run_off_main(fn: Callable[[], None], name: str = "Dummy-21") -> None:
    """Run ``fn`` on a worker thread and re-raise any exception after joining."""
    err: BaseException | None = None

    def _runner() -> None:
        nonlocal err
        try:
            fn()
        except BaseException as exc:
            err = exc

    t = threading.Thread(target=_runner, name=name)
    t.start()
    t.join(timeout=2.0)
    assert not t.is_alive()
    if err is not None:
        raise err


def test_wait_while_pumping_off_main_only_waits():
    """A posted processEventsToIdle can hang LibreOffice while another thread closes a document.

    The main thread is free during an off-main wait, so nothing may be posted to it.
    """
    from plugin.framework.vcl_pumping import wait_while_pumping

    done = threading.Event()
    result: dict[str, bool] = {}

    def _waiter() -> None:
        with (
            patch("plugin.framework.vcl_pumping.process_events_to_idle") as pe2i,
            patch("plugin.framework.queue_executor.main.post") as post,
        ):
            result["timed_out"] = not wait_while_pumping(done, MagicMock(), timeout=0.05, poll_sec=0.01)
            done.set()
            result["ok"] = wait_while_pumping(done, MagicMock(), timeout=1.0, poll_sec=0.01)
            pe2i.assert_not_called()
            post.assert_not_called()

    _run_off_main(_waiter)
    assert result == {"timed_out": True, "ok": True}


def test_focus_preserved_preserves_pyuno_exception_and_restores_focus():
    from plugin.framework.vcl_pumping import focus_preserved
    from tests.uno_fakes import PyUnoSimulatedException

    restore_focus = MagicMock()
    err = PyUnoSimulatedException("paint boom")

    with pytest.raises(PyUnoSimulatedException) as caught:
        with focus_preserved(MagicMock(), restore_focus=restore_focus):
            raise err

    assert caught.value is err
    restore_focus.assert_called_once_with()
