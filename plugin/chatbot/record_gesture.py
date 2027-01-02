# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Press / hold / release decisions for hands-free sidebar Record.

The Send button is one control whose label is Record, Stop Rec, or Send.
A normal click is mousePressed, ActionEvent, then mouseReleased. Hands-free
mode is a ~2s hold. The mouse path swallows the in-press ActionEvent and
dispatches ``RECORD_CLICKED`` on release (or when the hold timer fires), so a
long press can stay distinct from a click and a cancelled press cannot start
capture.

Sticky lives here, not in ``send_state.next_state``. The FSM stays free of
timers. Silence auto-stop is still ``STOP_REC_CLICKED``; this module only
decides when the panel should set or clear the flag and when to arm Record
again after the reply.

Stop during a take steps down one level per click: a locked take becomes a
one-shot take (still recording, so Stop Rec or silence sends it once), and a
one-shot take is cancelled. Stop Rec always means send.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from enum import Enum, auto

from plugin.framework.i18n import _

# Hold Record this long to arm hands-free. A shorter release is a normal click.
RECORD_HOLD_MS = 2000

# UI-thread poll gap while TTS is still speaking. Not a silence threshold.
STICKY_TTS_POLL_MS = 200

# Consecutive "[No speech detected.]" takes that end hands-free. Noise can
# trip silence auto-stop, and each empty take re-arms Record, so without a
# cap a loud room loops forever.
EMPTY_TAKES_EXIT = 2


def hands_free_status_text() -> str:
    """Sidebar status while a sticky take is capturing."""
    return _("Hands-free recording...")


def hands_free_silence_text(silence_ms: int) -> str:
    """Silence-progress status during a sticky take (keeps the mode visible)."""
    return _("Hands-free… (%d ms silence)") % silence_ms


class RecordPhase(Enum):
    IDLE = auto()
    SUPPRESS_ACTION = auto()
    DOWN = auto()
    DOWN_ACTION_SEEN = auto()
    FIRED = auto()
    FIRED_ACTION_SEEN = auto()


@dataclass(frozen=True)
class RecordGesture:
    """One Send-button press, plus the sticky flag that outlives it.

    ``holding`` is true from mousePressed on Record until mouseReleased.
    ``fired`` means this press already dispatched ``RECORD_CLICKED`` (the
    hold timer). The DOWN_ACTION_SEEN / FIRED_ACTION_SEEN phases mean VCL
    clicked the button while it was down, so release finishes a real click
    rather than a cancelled one.
    """

    phase: RecordPhase = RecordPhase.IDLE
    sticky: bool = False

    @property
    def holding(self) -> bool:
        return self.phase in (
            RecordPhase.DOWN,
            RecordPhase.DOWN_ACTION_SEEN,
            RecordPhase.FIRED,
            RecordPhase.FIRED_ACTION_SEEN,
        )

    @property
    def fired(self) -> bool:
        return self.phase in (RecordPhase.FIRED, RecordPhase.FIRED_ACTION_SEEN)


@dataclass(frozen=True)
class GestureStep:
    gesture: RecordGesture
    dispatch_record: bool = False
    start_timer: bool = False
    cancel_timer: bool = False
    swallowed_action: bool = False


def gesture_press(gesture: RecordGesture, *, label_is_record: bool) -> GestureStep:
    """mousePressed. Starts the hold timer only when the label is Record.

    Every mousePressed is a new press. If label_is_record, returns DOWN with
    start_timer=True. If not label_is_record and holding, returns IDLE with
    cancel_timer=True so the old timer cannot fire.
    """
    if label_is_record:
        return GestureStep(
            dataclasses.replace(gesture, phase=RecordPhase.DOWN),
            start_timer=True,
        )
    return GestureStep(
        dataclasses.replace(gesture, phase=RecordPhase.IDLE),
        cancel_timer=gesture.holding,
    )


def gesture_hold_elapsed(gesture: RecordGesture) -> GestureStep:
    """Hold timer fired. Arm sticky and start Record once, if still held."""
    if not gesture.holding or gesture.fired:
        return GestureStep(gesture)
    new_phase = (
        RecordPhase.FIRED_ACTION_SEEN
        if gesture.phase == RecordPhase.DOWN_ACTION_SEEN
        else RecordPhase.FIRED
    )
    return GestureStep(
        dataclasses.replace(gesture, phase=new_phase, sticky=True),
        dispatch_record=True,
    )


def gesture_release(gesture: RecordGesture) -> GestureStep:
    """mouseReleased. End the press; record only if VCL clicked it.

    ImplHandleMouseEvent (vcl/source/window/winproc.cxx) calls EndTracking()
    before ImplNotifyKeyMouseCommandEventListeners, and both queue through
    VCLXWindowImpl::callBackAsync (toolkit/source/awt/vclxwindow.cxx), so a
    click's ActionEvent always precedes mouseReleased. A release that saw no
    ActionEvent (DOWN or FIRED) is a cancelled click (drag-off, Escape, or
    focus loss): it returns to IDLE without dispatching or setting
    SUPPRESS_ACTION. Release ends SUPPRESS_ACTION for the same reason.
    """
    if gesture.phase == RecordPhase.IDLE:
        return GestureStep(gesture)
    return GestureStep(
        dataclasses.replace(gesture, phase=RecordPhase.IDLE),
        dispatch_record=gesture.phase == RecordPhase.DOWN_ACTION_SEEN,
        cancel_timer=True,
    )


def gesture_lost_release(gesture: RecordGesture) -> GestureStep:
    """Drop a hold whose mouse-up VCL will not deliver.

    A grey button does not get mouseReleased, and a cancelled press sends no
    ActionEvent either. Leaving DOWN, FIRED, or SUPPRESS_ACTION set would
    make gesture_action swallow the next keyboard Record or Send.
    """
    if gesture.phase == RecordPhase.IDLE:
        return GestureStep(gesture)
    return GestureStep(
        dataclasses.replace(gesture, phase=RecordPhase.IDLE),
        cancel_timer=True,
    )


def gesture_action(gesture: RecordGesture) -> GestureStep:
    """ActionEvent on the Send button, whatever the label says now.

    Swallow when this click already dispatched, or when the button is still
    down (release or the hold timer will dispatch). Keyboard activation has
    neither flag, so the caller handles Record / Stop Rec / Send as before.
    """
    if gesture.phase == RecordPhase.SUPPRESS_ACTION:
        return GestureStep(
            dataclasses.replace(gesture, phase=RecordPhase.IDLE),
            swallowed_action=True,
        )
    if gesture.holding:
        new_phase = {
            RecordPhase.DOWN: RecordPhase.DOWN_ACTION_SEEN,
            RecordPhase.FIRED: RecordPhase.FIRED_ACTION_SEEN,
        }.get(gesture.phase, gesture.phase)
        return GestureStep(
            dataclasses.replace(gesture, phase=new_phase),
            swallowed_action=True,
        )
    return GestureStep(gesture)


def exit_sticky(gesture: RecordGesture) -> RecordGesture:
    """Leave hands-free. Swallow an in-flight Record click so it cannot re-arm.

    Stop, Clear, cancel, and an aborting error use this. Stop Rec does not:
    that send should still restart Record when the reply finishes. Stop
    during a locked take uses this too, and leaves the take recording.
    """
    swallow = gesture.phase != RecordPhase.IDLE
    new_phase = RecordPhase.SUPPRESS_ACTION if swallow else RecordPhase.IDLE
    return RecordGesture(phase=new_phase, sticky=False)
