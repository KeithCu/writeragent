# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hypothesis strategies for chat / MCP pure FSMs (light in verify, deep via make vhs)."""

from __future__ import annotations

from hypothesis import strategies as st

from plugin.chatbot.audio_recorder_state import (
    AudioRecorderState,
    DeviceReadyEvent,
    ErrorOccurredEvent,
    StartRequestedEvent,
    StopRequestedEvent as AudioStopRequestedEvent,
    _VALID_AUDIO_STATUSES,
)
from plugin.chatbot.send_state import SendButtonState, SendEvent, SendEventKind, SendMode
from plugin.chatbot.tool_loop_state import EventKind as ToolEventKind
from plugin.chatbot.tool_loop_state import ToolLoopEvent, ToolLoopState
from tests.harness.vhs_budget import vhs_extensive

_FSM_HYP_LIGHT = {
    "send": 80,
    "audio": 60,
    "tool_loop": 60,
    "sequences": 40,
}
_FSM_HYP_EXTENSIVE = {
    "send": 800,
    "audio": 600,
    "tool_loop": 600,
    "sequences": 400,
}


def fsm_hypothesis_max_examples() -> dict[str, int]:
    """Hypothesis max_examples per FSM fuzz test (light in make verify, heavy via make vhs)."""
    if vhs_extensive():
        return dict(_FSM_HYP_EXTENSIVE)
    return dict(_FSM_HYP_LIGHT)


@st.composite
def send_button_states(draw):
    return SendButtonState(
        mode=draw(st.sampled_from((SendMode.IDLE, SendMode.RECORDING, SendMode.BUSY))),
        has_text=draw(st.booleans()),
        has_audio=draw(st.booleans()),
        audio_supported=draw(st.booleans()),
    )


@st.composite
def send_events(draw):
    kind = draw(st.sampled_from(list(SendEventKind)))
    if kind == SendEventKind.TEXT_UPDATED:
        return SendEvent(kind, has_text=draw(st.booleans()))
    return SendEvent(kind)


@st.composite
def audio_recorder_states(draw):
    return AudioRecorderState(status=draw(st.sampled_from(_VALID_AUDIO_STATUSES)))


@st.composite
def audio_recorder_events(draw):
    kind = draw(st.sampled_from(("start", "ready", "stop", "error")))
    if kind == "start":
        return StartRequestedEvent()
    if kind == "ready":
        return DeviceReadyEvent()
    if kind == "stop":
        return AudioStopRequestedEvent()
    return ErrorOccurredEvent(error_message=draw(st.sampled_from(("boom", "device", ""))))


def pending_tool_call() -> st.SearchStrategy[dict]:
    """One OpenAI-shaped tool_call dict matching ``pending_tool_call_fields``."""
    return st.fixed_dictionaries(
        {
            "id": st.sampled_from(("c1", "c2", "c3")),
            "parsed_args": st.just({}),
            "concurrent_ok": st.booleans(),
            "function": st.fixed_dictionaries(
                {
                    "name": st.sampled_from(("noop", "web_search")),
                    "arguments": st.just("{}"),
                }
            ),
        }
    )


def pending_tool_call_list(*, min_size: int = 0, max_size: int = 3) -> st.SearchStrategy[list]:
    return st.lists(pending_tool_call(), min_size=min_size, max_size=max_size)


@st.composite
def tool_loop_states(draw):
    max_rounds = draw(st.integers(min_value=1, max_value=8))
    round_num = draw(st.integers(min_value=0, max_value=max_rounds))
    is_stopped = draw(st.booleans())
    # st.lists(min_size=0) is empty-heavy; one_of keeps leftover pending visible
    # under the light verify budget (60). When stopped, extra nonempty draws so
    # NEXT_TOOL hits the spawn-exclusion hole instead of mostly pending=[].
    nonempty = pending_tool_call_list(min_size=1, max_size=3)
    if is_stopped:
        pending = draw(st.one_of(st.just([]), nonempty, nonempty))
    else:
        pending = draw(st.one_of(st.just([]), nonempty))
    return ToolLoopState(
        round_num=round_num,
        pending_tools=pending,
        max_rounds=max_rounds,
        is_stopped=is_stopped,
        in_flight=draw(st.integers(min_value=0, max_value=2)),
        group_cap=draw(st.integers(min_value=1, max_value=3)),
    )


@st.composite
def tool_loop_events(draw):
    # Prefer kinds with simple data; STREAM_DONE / TOOL_RESULT use minimal payloads.
    kind = draw(
        st.sampled_from(
            (
                ToolEventKind.STOP_REQUESTED,
                ToolEventKind.FINAL_DONE,
                ToolEventKind.ERROR,
                ToolEventKind.NEXT_TOOL,
                ToolEventKind.STREAM_DONE,
                ToolEventKind.TOOL_RESULT,
            )
        )
    )
    if kind == ToolEventKind.FINAL_DONE:
        return ToolLoopEvent(kind, {"content": draw(st.sampled_from(("", "done", None)))})
    if kind == ToolEventKind.ERROR:
        return ToolLoopEvent(kind, {"message": draw(st.sampled_from(("err", "")))})
    if kind == ToolEventKind.STREAM_DONE:
        tool_calls = draw(st.one_of(st.just([]), pending_tool_call_list(min_size=1, max_size=2)))
        return ToolLoopEvent(
            kind,
            {
                "response": {"tool_calls": tool_calls, "content": "", "finish_reason": "stop"},
                "parsed_tool_args": [{} for _ in tool_calls],
                "concurrent_ok": draw(st.lists(st.booleans(), min_size=len(tool_calls), max_size=len(tool_calls))),
                "used_ids": frozenset(),
            },
        )
    if kind == ToolEventKind.TOOL_RESULT:
        return ToolLoopEvent(
            kind,
            {
                "call_id": "c1",
                "func_name": "noop",
                "func_args_str": "{}",
                "func_args": {},
                "result": '{"status": "ok"}',
                "result_data": {"status": "ok"},
            },
        )
    return ToolLoopEvent(kind, {})
