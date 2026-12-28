# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pure state machine and effect definitions for the tool-calling loop.

``next_state`` contains only pure state transitions and effect descriptions:
no UNO calls, no I/O, no UI formatting, and only a strict JSON check for
cut-off tool arguments, except that ``with_ids_and_names`` generates random
UUID4 ids when a tool call has a blank or duplicate id, including an id
already used on this session's tool rows. ``as_dict`` and
``format_running_tool_line`` are helpers for callers (the latter lives here to
avoid a cycle between ``tool_loop_actions`` and ``memory``). Other UI
formatting and side effects are performed by the action interpreter in
plugin.chatbot.tool_loop_actions.
"""

from __future__ import annotations

import dataclasses
import uuid
from enum import Enum, auto
from typing import Any, Dict, List, Literal, Optional, NamedTuple, TypeVar, cast

from plugin.framework.client.stream_normalizer import reasoning_replay_from_assistant_response
from plugin.framework.deal_shim import deal
from plugin.framework.i18n import N_, _
from plugin.framework.json_utils import safe_json_loads
from plugin.framework.service import BaseState, FsmTransition

SendOutcome = Literal["ready", "error", "stopped"]

OUTCOME_STATUS_TEXT: dict[SendOutcome, str] = {
    "ready": N_("Ready"),
    "error": N_("Error"),
    "stopped": N_("Stopped"),
}


def format_running_tool_line(name: object, args: str | None = None) -> str:
    """Translated chat or thinking line when a tool starts running.

    Lives here so memory, tool_loop_actions, and the side-agent modules share
    it without an import cycle (tool_loop_actions imports memory).
    """
    # crosshair: off
    if args is None:
        return _("[Running tool: %s...]") % (name,) + "\n"
    return _("Running tool: %(name)s with %(args)s") % {"name": name, "args": args} + "\n"


def object_dict_or_empty(value: object) -> dict[str, Any]:
    """Return *value* when it is a dict; otherwise ``{}`` (post-JSON coerce)."""
    # crosshair: off
    # Plain dict only — CrossHair AttrDict is isinstance(dict) but .get/items can crash.
    return cast("dict[str, Any]", value) if type(value) is dict else {}


def as_dict(value: object) -> dict[str, Any]:
    """Return *value* if a dict, or parsed from a JSON string of a dict; otherwise ``{}``."""
    # crosshair: off
    if type(value) is dict:
        return cast("dict[str, Any]", value)
    if isinstance(value, (str, bytes)):
        parsed = safe_json_loads(value)
        if type(parsed) is dict:
            return cast("dict[str, Any]", parsed)
    return {}


def _non_blank_name(value: object) -> str:
    return value if isinstance(value, str) and value.strip() else "unnamed_tool"


def pending_tool_call_fields(tc: object) -> tuple[str, str, str]:
    """Normalize a pending tool-call entry to ``(func_name, func_args_str, call_id)``."""
    # crosshair: off
    tc_dict = object_dict_or_empty(tc)
    func_data = object_dict_or_empty(tc_dict.get("function"))
    func_name = _non_blank_name(func_data.get("name"))
    func_args_str = func_data.get("arguments", "{}")
    if not isinstance(func_args_str, str):
        func_args_str = "{}"
    call_id = tc_dict.get("id", "")
    if type(call_id) is not str:
        call_id = ""
    return func_name, func_args_str, call_id


def next_tool_group(pending: List[Any], cap: int) -> List[Any]:
    """The calls the next NEXT_TOOL starts: the head alone, or the run of
    concurrent-safe calls at the head, at most *cap*."""
    # crosshair: off
    size = 1
    if object_dict_or_empty(pending[0]).get("concurrent_ok") is True:
        while size < min(cap, len(pending)) and object_dict_or_empty(pending[size]).get("concurrent_ok") is True:
            size += 1
    return pending[:size]


def with_ids_and_names(tool_calls: List[Any], used_ids: frozenset[str] = frozenset()) -> List[Any]:
    """Copy *tool_calls*, giving each dict a unique non-blank id and a non-blank function.name.

    Generated ids use UUID4 because compaction shortens old results by id
    (``_apply_tail_stubs``), so an id must stay unique across questions, not
    only within one reply. *used_ids* are the ids already on this session's
    tool rows.
    """
    # crosshair: off
    seen: set[str] = set(used_ids)
    out: List[Any] = []
    for tc in tool_calls:
        if type(tc) is dict:
            call_id = tc.get("id")
            if not (isinstance(call_id, str) and call_id.strip()) or call_id in seen:
                call_id = f"call_{uuid.uuid4().hex}"
                tc = {**tc, "id": call_id}
            seen.add(call_id)
            func = object_dict_or_empty(tc.get("function"))
            name = func.get("name")
            safe_name = _non_blank_name(name)
            if safe_name != name:
                tc = {**tc, "function": {**func, "name": safe_name}}
        out.append(tc)
    return out


@dataclasses.dataclass(frozen=True)
class ToolLoopState(BaseState):
    round_num: int
    pending_tools: List[Dict[str, Any]]
    max_rounds: int
    is_stopped: bool = False
    async_tools: frozenset[str] = frozenset()
    in_flight: int = 0   # tool calls spawned and not yet answered
    group_cap: int = 1   # most concurrent-safe calls one NEXT_TOOL starts


# --- Events ---
# Background threads enqueue tuples whose first element is StreamQueueKind
# (see plugin.framework.async_stream); ToolCallingMixin turns them into
# ToolLoopEvent / EventKind via _create_event_from_stream_item.
class EventKind(Enum):
    STOP_REQUESTED = auto()
    STREAM_DONE = auto()
    NEXT_TOOL = auto()
    TOOL_RESULT = auto()
    FINAL_DONE = auto()
    ERROR = auto()


class ToolLoopEvent(NamedTuple):
    kind: EventKind
    # The omitted value is None. ``data: Dict[str, Any] = {}`` is one dict
    # shared by every event that omits data (NEXT_TOOL), because NamedTuple
    # evaluates that default once. typing.NamedTuple rejects a custom
    # ``__new__``. ``next_state`` treats None as {}.
    data: Optional[Dict[str, Any]] = None


# --- Effects ---
# Control-flow and UI effects use frozen dataclasses (interpreted in tool_loop_actions.ToolLoopEffectInterpreter).


class UIEffectKind(str, Enum):
    APPEND = "append"
    STATUS = "status"
    DEBUG = "debug"
    TOOL_RUNNING = "tool_running"
    TOOL_RESULT = "tool_result"
    EMPTY_MODEL_DEBUG = "empty_model_debug"

    def __str__(self) -> str:
        # Python 3.11+ Enum.__str__ is Class.MEMBER; print and format must stay the value.
        return str.__str__(self)


class MessageRole(str, Enum):
    ASSISTANT = "assistant"
    TOOL = "tool"

    def __str__(self) -> str:
        # Python 3.11+ Enum.__str__ is Class.MEMBER; print and format must stay the value.
        return str.__str__(self)


@dataclasses.dataclass(frozen=True)
class ExitLoopEffect:
    pass


@dataclasses.dataclass(frozen=True)
class TriggerNextToolEffect:
    pass


@dataclasses.dataclass(frozen=True)
class SpawnFinalStreamEffect:
    pass


@dataclasses.dataclass(frozen=True)
class UpdateDocumentContextEffect:
    pass


@dataclasses.dataclass(frozen=True)
class SpawnLLMWorkerEffect:
    round_num: int


@dataclasses.dataclass(frozen=True)
class SpawnToolWorkerEffect:
    call_id: str
    func_name: str
    func_args_str: str
    func_args: Dict[str, Any]
    is_async: bool
    stream_thinking: bool = False
    cut_off: bool = False


@dataclasses.dataclass(frozen=True)
class ToolLoopUIEffect:
    kind: UIEffectKind
    text: str = ""
    func_name: str = ""
    func_args: Optional[Dict[str, Any]] = None
    func_args_str: str = ""
    result_data: Optional[Dict[str, Any]] = None
    round_num: int = 0
    response: Optional[Dict[str, Any]] = None
    # When set, the interpreter sets the status bar from OUTCOME_STATUS_TEXT; text is for progress-only STATUS.
    outcome: SendOutcome | None = None


@dataclasses.dataclass(frozen=True)
class LogAgentEffect:
    location: str
    message: str
    data: Dict[str, Any]


@dataclasses.dataclass(frozen=True)
class AddMessageEffect:
    role: MessageRole
    content: Optional[str] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    call_id: Optional[str] = None
    reasoning_replay: Optional[Dict[str, Any]] = None
    round_num: int = 0
    response: Optional[Dict[str, Any]] = None


@dataclasses.dataclass(frozen=True)
class UpdateActivityStateEffect:
    phase: str
    round_num: Optional[int] = None
    tool_name: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class CleanupAudioEffect:
    pass


def stopped_effects_exclude_tool_spawns(state: object, effects: object) -> bool:
    """True unless *state* is stopped and *effects* start more loop work.

    NEXT_TOOL while ``is_stopped`` must not emit ``SpawnToolWorkerEffect``,
    ``SpawnLLMWorkerEffect``, or ``SpawnFinalStreamEffect``. STREAM_DONE after
    stop may still append pending and emit ``TriggerNextToolEffect`` — the
    interpreter queues NEXT_TOOL; that NEXT_TOOL exits instead of spawning.
    """
    # crosshair: off
    if not getattr(state, "is_stopped", False):
        return True
    if type(effects) is not list and type(effects) is not tuple:
        return True
    banned = (SpawnToolWorkerEffect, SpawnLLMWorkerEffect, SpawnFinalStreamEffect)
    return not any(isinstance(e, banned) for e in effects)


def _transition_invariants(state: ToolLoopState, event: ToolLoopEvent, result: FsmTransition[ToolLoopState]) -> bool:
    """Stop latch, pending monotonicity, spawn exclusion, in-flight group rules, and the round bound."""
    # crosshair: off
    if result.state.round_num < 0:
        return False
    if result.state.round_num > max(state.round_num + 1, state.max_rounds):
        return False
    if result.state.in_flight < 0:
        return False
    spawns = [effect for effect in result.effects if isinstance(effect, SpawnToolWorkerEffect)]
    if spawns:
        if state.in_flight != 0 or result.state.in_flight != len(spawns):
            return False
        if len(spawns) > 1:
            if len(spawns) > state.group_cap:
                return False
            if not all(object_dict_or_empty(tc).get("concurrent_ok") is True for tc in state.pending_tools[: len(spawns)]):
                return False
    if event.kind == EventKind.TOOL_RESULT:
        has_trigger = any(isinstance(effect, TriggerNextToolEffect) for effect in result.effects)
        if has_trigger != (result.state.in_flight == 0):
            return False
    if event.kind == EventKind.STOP_REQUESTED:
        if not result.state.is_stopped:
            return False
        if not any(isinstance(effect, ExitLoopEffect) for effect in result.effects):
            return False
    if state.is_stopped:
        if not result.state.is_stopped:
            return False
        if len(result.state.pending_tools) < len(state.pending_tools):
            return False
        if event.kind == EventKind.NEXT_TOOL and not any(isinstance(effect, ExitLoopEffect) for effect in result.effects):
            return False
    return stopped_effects_exclude_tool_spawns(result.state, result.effects)


_TRUNCATION_BANNERS: dict[str, str] = {
    "length": "[Response truncated -- the model ran out of tokens...]",
    "content_filter": "[Content filter: response was truncated.]",
}
TOOL_CALL_CUT_OFF_CODE = "TOOL_CALL_CUT_OFF"
TOOL_CALL_CUT_OFF_MESSAGE = (
    "The reply was cut off inside this call (by the token limit or a content filter), "
    "so its arguments are incomplete and it was not run. This call changed nothing. "
    "Send the content again in several smaller calls."
)
NO_TEXT_FROM_MODEL_BANNER = "[No text from model; any tool changes were still applied.]"


def is_cut_off_tool_args(finish_reason: object, raw_args: object) -> bool:
    """Return True when a truncated reply ended with incomplete tool-call arguments.

    The check is strict because the lenient parser repairs truncated JSON and cannot
    tell a cut call from a complete one; a complete call in non-standard JSON that
    ends exactly at the cut-off is refused on purpose.
    """
    # crosshair: off
    if finish_reason not in _TRUNCATION_BANNERS:
        return False
    return type(raw_args) is not dict and type(safe_json_loads(raw_args, strict=True)) is not dict

_T = TypeVar("_T")


def _field(data: dict[str, Any], key: str, typ: type[_T], default: _T) -> _T:
    # CrossHair asserts on type[TypeVar] parameters.
    # crosshair: off
    val = data.get(key)
    return val if isinstance(val, typ) else default


def _ready_transition(state: ToolLoopState, effects: List[Any]) -> FsmTransition[ToolLoopState]:
    effects.append(ToolLoopUIEffect(kind=UIEffectKind.STATUS, outcome="ready"))
    effects.append(ExitLoopEffect())
    return FsmTransition(state, effects)


def _assistant_text_effects(content: str, payload: dict[str, Any]) -> list[Any]:
    # An Any payload dict uses up the whole medium cover wall.
    # crosshair: off
    return [
        AddMessageEffect(
            role=MessageRole.ASSISTANT,
            content=content,
            reasoning_replay=reasoning_replay_from_assistant_response(payload),
        ),
        ToolLoopUIEffect(kind=UIEffectKind.APPEND, text="\n"),
    ]


# --- State Machine Transition ---
@deal.pre(lambda state, event: isinstance(state.max_rounds, int) and state.max_rounds > 0 and state.round_num >= 0)
@deal.ensure(_transition_invariants)
def next_state(state: ToolLoopState, event: ToolLoopEvent) -> FsmTransition[ToolLoopState]:
    """Pure transition function for the tool-calling loop."""
    # crosshair: off
    # Omitted event data is None. Reads below need a dict.
    event_data = event.data if event.data is not None else {}
    effects: List[Any] = []

    match event.kind:
        case EventKind.STOP_REQUESTED:
            # Stop mid-stream. The turn commits the open row, closes tool
            # calls that have no result, and writes the stop line. This
            # transition only latches the loop. Partial tool_calls never
            # reach this event: the worker does not enqueue them.
            effects.append(ToolLoopUIEffect(kind=UIEffectKind.STATUS, outcome="stopped"))
            effects.append(ExitLoopEffect())
            return FsmTransition(dataclasses.replace(state, is_stopped=True), effects)

        case EventKind.FINAL_DONE:
            content = event_data.get("content")
            if content and str(content).strip():
                effects.extend(_assistant_text_effects(str(content), event_data))
            else:
                # Backends may finish with tool calls only and no text. Show a localized
                # message instead of an empty assistant bubble.
                msg = _("Reached the maximum number of tool rounds.")
                # Paint first so the open row holds this text; AddMessageEffect
                # then replaces that row. Committing first leaves the paint as a
                # leftover open transcript after the turn ends.
                effects.append(ToolLoopUIEffect(kind=UIEffectKind.APPEND, text=msg + "\n"))
                effects.append(
                    AddMessageEffect(
                        role=MessageRole.ASSISTANT,
                        content=msg,
                        reasoning_replay=reasoning_replay_from_assistant_response(event_data),
                    )
                )
            return _ready_transition(state, effects)

        case EventKind.ERROR:
            # The caller handles rendering the actual error message
            effects.append(ExitLoopEffect())
            return FsmTransition(state, effects)

        case EventKind.STREAM_DONE:
            # A non-dict payload is an empty response. ``dict.get`` returns
            # None when the key is present and null, and ``response.get``
            # would then raise inside this pure function. The drain reports
            # that as a stream error.
            response = object_dict_or_empty(event_data.get("response"))
            has_audio = event_data.get("has_audio", False)
            tool_calls = response.get("tool_calls")
            content = response.get("content")
            finish_reason = response.get("finish_reason")

            if not isinstance(tool_calls, list):
                tool_calls = None

            if has_audio:
                effects.append(CleanupAudioEffect())

            effects.append(
                LogAgentEffect(
                    location="tool_loop_state.py:tool_round",
                    message="Tool loop round response",
                    data={
                        "round": state.round_num,
                        "has_tool_calls": bool(tool_calls),
                        "num_tool_calls": len(tool_calls) if tool_calls else 0,
                    },
                )
            )

            if not tool_calls:
                effects.append(
                    LogAgentEffect(
                        location="tool_loop_state.py:exit_no_tools",
                        message="Exiting loop: no tool_calls",
                        data={"round": state.round_num},
                    )
                )
                if content and str(content).strip():
                    effects.append(ToolLoopUIEffect(kind=UIEffectKind.DEBUG, text="Tool loop: Adding assistant message to session"))
                    effects.extend(_assistant_text_effects(str(content), response))
                elif finish_reason in _TRUNCATION_BANNERS:
                    banner = _TRUNCATION_BANNERS[finish_reason]
                    effects.append(ToolLoopUIEffect(kind=UIEffectKind.APPEND, text="\n" + banner + "\n"))
                    effects.append(AddMessageEffect(role=MessageRole.ASSISTANT, content=banner))
                else:
                    banner = NO_TEXT_FROM_MODEL_BANNER
                    effects.append(ToolLoopUIEffect(kind=UIEffectKind.APPEND, text="\n" + banner + "\n"))
                    effects.append(
                        ToolLoopUIEffect(
                            kind=UIEffectKind.EMPTY_MODEL_DEBUG,
                            round_num=state.round_num,
                            response=response,
                        )
                    )
                    effects.append(
                        AddMessageEffect(
                            role=MessageRole.ASSISTANT,
                            round_num=state.round_num,
                            response=response,
                        )
                    )

                return _ready_transition(state, effects)

            else:
                # Some providers send tool calls with missing or duplicate ids,
                # or a whitespace-only function name (the client has already
                # merged or dropped empty ones). Each tool reply pairs with its
                # call by id, and the Responses API conversion drops calls with
                # whitespace-only names together with their error results, so
                # fill them in here before the assistant message and the
                # pending list are built from them.
                used_ids = event_data["used_ids"]
                tool_calls = with_ids_and_names(tool_calls, used_ids=used_ids)
                last_cut_off = False
                last_tc = object_dict_or_empty(tool_calls[-1])
                last_func = object_dict_or_empty(last_tc.get("function"))
                if is_cut_off_tool_args(finish_reason, last_func.get("arguments")):
                    # Only the last call can be cut mid-arguments when the reply is cut off
                    # by the token limit or a content filter.
                    last_cut_off = True
                    # Store "{}" so providers keep this call and its TOOL_CALL_CUT_OFF
                    # error on the next round instead of dropping the pair on invalid JSON
                    # (anthropic_shim.py omits non-JSON tool_use blocks). "{}" is paired
                    # with an explicit error result, so the shim's rule against
                    # substituting "{}" for bad JSON stays unchanged.
                    tool_calls[-1] = {**last_tc, "function": {**last_func, "arguments": "{}"}}
                effects.append(
                    AddMessageEffect(
                        role=MessageRole.ASSISTANT,
                        content=content,
                        tool_calls=tool_calls,
                        reasoning_replay=reasoning_replay_from_assistant_response(response),
                    )
                )
                if content:
                    effects.append(ToolLoopUIEffect(kind=UIEffectKind.APPEND, text="\n"))

                raw_parsed = event_data.get("parsed_tool_args")
                assert raw_parsed is not None, f"STREAM_DONE event missing parsed_tool_args: {event_data!r}"
                assert len(raw_parsed) == len(tool_calls), (
                    f"STREAM_DONE parsed_tool_args length mismatch: {len(raw_parsed)} != {len(tool_calls)}"
                )
                raw_concurrent = event_data.get("concurrent_ok")
                assert raw_concurrent is not None, f"STREAM_DONE event missing concurrent_ok: {event_data!r}"
                assert len(raw_concurrent) == len(tool_calls), (
                    f"STREAM_DONE concurrent_ok length mismatch: {len(raw_concurrent)} != {len(tool_calls)}"
                )
                parsed_tools: List[Dict[str, Any]] = [
                    {**tc, "parsed_args": parsed, "concurrent_ok": ok}
                    if isinstance(tc, dict)
                    else {"parsed_args": parsed, "concurrent_ok": ok}
                    for tc, parsed, ok in zip(tool_calls, raw_parsed, raw_concurrent)
                ]
                if last_cut_off:
                    parsed_tools[-1]["cut_off"] = True
                new_pending_tools = list(state.pending_tools) + parsed_tools
                effects.append(TriggerNextToolEffect())
                return FsmTransition(dataclasses.replace(state, pending_tools=new_pending_tools), effects)

        case EventKind.NEXT_TOOL:
            if state.is_stopped:
                # Leave. Do not bump the round or touch pending tools.
                effects.append(ExitLoopEffect())
                return FsmTransition(state, effects)

            if state.in_flight > 0:
                # Calls of the running group have not all answered; the TOOL_RESULT that
                # brings in_flight to 0 queues the next NEXT_TOOL.
                return FsmTransition(state, effects)

            if not state.pending_tools:
                effects.append(ToolLoopUIEffect(kind=UIEffectKind.STATUS, text="Sending results to AI..."))

                new_round_num = state.round_num + 1
                if new_round_num >= state.max_rounds:
                    effects.append(
                        LogAgentEffect(
                            location="tool_loop_state.py:exit_exhausted",
                            message="Exiting loop: exhausted max_tool_rounds",
                            data={"rounds": state.max_rounds},
                        )
                    )
                    effects.append(SpawnFinalStreamEffect())
                    capped_round_num = max(state.round_num, state.max_rounds)
                    return FsmTransition(dataclasses.replace(state, round_num=capped_round_num), effects)
                else:
                    effects.append(SpawnLLMWorkerEffect(round_num=new_round_num))
                    return FsmTransition(dataclasses.replace(state, round_num=new_round_num), effects)

            else:
                group = next_tool_group(state.pending_tools, state.group_cap)
                first_func_name = pending_tool_call_fields(group[0])[0]
                label = first_func_name if len(group) == 1 else f"{first_func_name} x{len(group)}"
                effects.append(
                    UpdateActivityStateEffect(
                        phase="tool_execute",
                        round_num=state.round_num,
                        tool_name=label,
                    )
                )

                for index, entry in enumerate(group):
                    func_name, func_args_str, call_id = pending_tool_call_fields(entry)
                    tc_dict = object_dict_or_empty(entry)
                    func_args = tc_dict.get("parsed_args")
                    assert isinstance(func_args, dict), f"Pre-parsed arguments missing from pending tool call: {entry!r}"

                    effects.append(
                        ToolLoopUIEffect(
                            kind=UIEffectKind.TOOL_RUNNING,
                            func_name=func_name,
                            func_args=func_args,
                        )
                    )
                    effects.append(
                        LogAgentEffect(
                            location="tool_loop_state.py:tool_execute",
                            message="Executing tool",
                            data={"tool": func_name, "round": state.round_num},
                        )
                    )
                    effects.append(ToolLoopUIEffect(kind=UIEffectKind.DEBUG, text=f"Tool call: {func_name}({func_args_str})"))

                    is_async = func_name in state.async_tools
                    effects.append(
                        SpawnToolWorkerEffect(
                            call_id=call_id,
                            func_name=func_name,
                            func_args_str=func_args_str,
                            func_args=func_args,
                            is_async=is_async,
                            stream_thinking=is_async and index == 0,
                            cut_off=tc_dict.get("cut_off") is True,
                        )
                    )

                # The spawned group is consumed and now in flight.
                return FsmTransition(
                    dataclasses.replace(state, pending_tools=state.pending_tools[len(group) :], in_flight=len(group)),
                    effects,
                )

        case EventKind.TOOL_RESULT:
            in_flight = max(state.in_flight - 1, 0)
            # The tool has returned; what follows is the drain writing the result into the
            # sidebar, so a Hung line from here on must name that, not the tool.
            effects.append(
                UpdateActivityStateEffect(
                    phase="tool_result",
                    round_num=state.round_num,
                    tool_name=None,
                )
            )

            # Unpack tool result fields explicitly without assuming non-None values.
            result = _field(event_data, "result", str, "")
            func_name = _non_blank_name(event_data.get("func_name"))
            func_args_str = _field(event_data, "func_args_str", str, "")
            call_id = _field(event_data, "call_id", str, "")
            mutates_document = bool(event_data.get("mutates_document", False))

            result_data = _field(event_data, "result_data", dict, {})
            func_args = _field(event_data, "func_args", dict, {})

            effects.append(ToolLoopUIEffect(kind=UIEffectKind.DEBUG, text=f"Tool result: {result}"))
            effects.append(
                ToolLoopUIEffect(
                    kind=UIEffectKind.TOOL_RESULT,
                    func_name=func_name,
                    func_args=func_args,
                    func_args_str=func_args_str,
                    result_data=result_data,
                )
            )

            effects.append(AddMessageEffect(role=MessageRole.TOOL, call_id=call_id, content=result))

            is_success = result_data.get("success") is True or result_data.get("status") == "ok"
            if is_success and mutates_document:
                effects.append(UpdateDocumentContextEffect())

            if in_flight == 0:
                effects.append(TriggerNextToolEffect())
            else:
                # Siblings in the group are still running; restore the execute phase
                # so a hung sibling is not reported as the drain's tool_result phase.
                effects.append(
                    UpdateActivityStateEffect(
                        phase="tool_execute",
                        round_num=state.round_num,
                        tool_name=func_name,
                    )
                )
            return FsmTransition(dataclasses.replace(state, in_flight=in_flight), effects)

    # Closed enum. A new EventKind must fail here instead of a no-op transition.
    raise AssertionError(f"Unhandled EventKind: {event.kind!r}")
