"""Press / hold / release decisions for hands-free Record."""

from plugin.chatbot.record_gesture import (
    RecordGesture,
    RecordPhase,
    exit_sticky,
    gesture_action,
    gesture_hold_elapsed,
    gesture_lost_release,
    gesture_press,
    gesture_release,
    hands_free_silence_text,
)
import pytest


def _run(events: list[str], *, start_sticky: bool = False) -> tuple[RecordGesture, int]:
    gesture = RecordGesture(sticky=start_sticky)
    records = 0
    for event in events:
        if event == "press":
            step = gesture_press(gesture, label_is_record=True)
        elif event == "press-other":
            step = gesture_press(gesture, label_is_record=False)
        elif event == "release":
            step = gesture_release(gesture)
        elif event == "hold":
            step = gesture_hold_elapsed(gesture)
        elif event == "action":
            step = gesture_action(gesture)
        elif event == "exit":
            gesture = exit_sticky(gesture)
            continue
        else:
            raise AssertionError(event)
        gesture = step.gesture
        if step.dispatch_record:
            records += 1
    return gesture, records


def test_action_before_release_records_once() -> None:
    gesture, records = _run(["press", "action", "release"])
    assert records == 1
    assert gesture.sticky is False
    assert gesture.phase == RecordPhase.IDLE
    assert gesture.holding is False


def test_long_press_sets_sticky_and_records_once() -> None:
    gesture, records = _run(["press", "hold", "action", "release"])
    assert records == 1
    assert gesture.sticky is True
    assert gesture.holding is False
    assert gesture.phase == RecordPhase.IDLE


@pytest.mark.parametrize(
    "value, value_2, value_3, expected, expected_2",
    [
        pytest.param("action", "hold", "release", 1, True, id="test_long_press_action_before_timer_records_once"),
        pytest.param("exit", "release", "action", 0, False, id="test_exit_clears_sticky_and_swallows_in_flight_hold"),
    ],
)
def test_long_press_action_before_timer_records_once(value, value_2, value_3, expected, expected_2) -> None:
    gesture, records = _run(["press", value, value_2, value_3])
    assert records == expected
    assert gesture.sticky is expected_2


def test_second_hold_does_not_dispatch_again() -> None:
    _gesture, records = _run(["press", "hold", "hold", "action", "release"])
    assert records == 1


def test_keyboard_action_does_not_dispatch_from_the_helper() -> None:
    """No mouse press: ActionEvent is the caller's Record / Stop Rec / Send path."""
    gesture, records = _run(["action"])
    assert records == 0
    assert gesture.sticky is False
    step = gesture_action(RecordGesture())
    assert step.swallowed_action is False


def test_release_without_press_is_noop() -> None:
    gesture, records = _run(["release"])
    assert records == 0
    assert gesture == RecordGesture()


def test_press_on_stop_rec_does_not_start_a_hold() -> None:
    step = gesture_press(RecordGesture(sticky=True), label_is_record=False)
    assert step.start_timer is False
    assert step.dispatch_record is False
    assert step.gesture.sticky is True
    assert step.gesture.holding is False

def test_exit_while_idle_sticky_does_not_swallow_the_next_action() -> None:
    gesture = exit_sticky(RecordGesture(sticky=True))
    assert gesture.sticky is False
    assert gesture.phase == RecordPhase.IDLE
    step = gesture_action(gesture)
    assert step.swallowed_action is False


def test_exit_lock_keeps_the_next_stop_rec_click() -> None:
    """Stop on a settled locked take must not swallow the Stop Rec that sends it."""
    gesture, _records = _run(["press", "hold", "action", "release", "exit"])
    assert gesture.sticky is False
    assert gesture.phase == RecordPhase.IDLE


def test_hands_free_silence_text_keeps_mode_visible() -> None:
    text = hands_free_silence_text(750)
    assert text.startswith("Hands-free")
    assert "750" in text


def test_press_no_release_then_press_again() -> None:
    g0 = RecordGesture()
    s1 = gesture_press(g0, label_is_record=True)
    assert s1.start_timer is True
    assert s1.gesture.phase == RecordPhase.DOWN
    # Press again without release:
    s2 = gesture_press(s1.gesture, label_is_record=True)
    assert s2.start_timer is True
    assert s2.gesture.phase == RecordPhase.DOWN


def test_lost_release_lets_the_next_action_through() -> None:
    """A grey button drops mouse-up; the next keyboard Record or Send must run."""
    gesture, records = _run(["press", "hold"])
    assert gesture.holding is True
    step = gesture_lost_release(gesture)
    assert step.cancel_timer is True
    assert step.gesture.holding is False
    assert step.gesture.sticky is True
    action = gesture_action(step.gesture)
    assert action.swallowed_action is False
    idle = gesture_lost_release(RecordGesture())
    assert idle.gesture == RecordGesture()
    assert idle.cancel_timer is False
    assert records == 1
    # Held Record, start fails: exit_sticky leaves SUPPRESS_ACTION. A grey
    # button must clear that phase so the next keyboard action still runs.
    suppressed = exit_sticky(RecordGesture(phase=RecordPhase.FIRED, sticky=True))
    assert suppressed.phase == RecordPhase.SUPPRESS_ACTION
    lost = gesture_lost_release(suppressed)
    assert lost.gesture.phase == RecordPhase.IDLE
    assert gesture_action(lost.gesture).swallowed_action is False


def test_release_without_action_does_not_dispatch_or_suppress_next_action() -> None:
    """A release with no ActionEvent (drag-off, Escape, focus loss) returns to IDLE."""
    down = gesture_press(RecordGesture(), label_is_record=True).gesture
    short_step = gesture_release(down)
    assert short_step.dispatch_record is False
    assert short_step.cancel_timer is True
    assert short_step.gesture.phase == RecordPhase.IDLE
    assert short_step.gesture.sticky is False
    assert gesture_action(short_step.gesture).swallowed_action is False

    fired = gesture_hold_elapsed(down).gesture
    long_step = gesture_release(fired)
    assert long_step.dispatch_record is False
    assert long_step.cancel_timer is True
    assert long_step.gesture.phase == RecordPhase.IDLE
    assert long_step.gesture.sticky is True
    assert gesture_action(long_step.gesture).swallowed_action is False


def test_exit_sticky_while_held_then_release_clears_suppress_action() -> None:
    """A press ended by exit_sticky and then released with no ActionEvent returns to IDLE."""
    down = gesture_press(RecordGesture(), label_is_record=True).gesture
    fired = gesture_hold_elapsed(down).gesture
    suppressed = exit_sticky(fired)
    assert suppressed.phase == RecordPhase.SUPPRESS_ACTION
    released = gesture_release(suppressed)
    assert released.dispatch_record is False
    assert released.cancel_timer is True
    assert released.gesture.phase == RecordPhase.IDLE
    assert gesture_action(released.gesture).swallowed_action is False


def test_press_while_holding_when_not_record_is_noop() -> None:
    g0 = RecordGesture()
    s1 = gesture_press(g0, label_is_record=True)
    assert s1.gesture.phase == RecordPhase.DOWN
    # Press while holding when label is not Record cancels hold timer and returns IDLE
    s2 = gesture_press(s1.gesture, label_is_record=False)
    assert s2.start_timer is False
    assert s2.dispatch_record is False
    assert s2.cancel_timer is True
    assert s2.gesture.phase == RecordPhase.IDLE
