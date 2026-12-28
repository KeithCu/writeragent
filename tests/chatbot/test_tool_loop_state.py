
import json
from enum import StrEnum

from plugin.chatbot.tool_loop_actions import (
    _describe_empty_response_tool_calls,
    format_empty_model_response_debug,
    format_replaced_zero_debug_line,
    format_tool_result_chat_text,
    format_tool_running_ui,
    is_replaced_zero_result,
)
from plugin.chatbot.tool_loop_state import (
    AddMessageEffect,
    CleanupAudioEffect,
    EventKind,
    ExitLoopEffect,
    SpawnFinalStreamEffect,
    SpawnLLMWorkerEffect,
    SpawnToolWorkerEffect,
    ToolLoopEvent,
    ToolLoopState,
    ToolLoopUIEffect,
    TriggerNextToolEffect,
    MessageRole,
    UIEffectKind,
    UpdateActivityStateEffect,
    UpdateDocumentContextEffect,
    format_running_tool_line,
    next_state,
    object_dict_or_empty,
    pending_tool_call_fields,
    stopped_effects_exclude_tool_spawns,
)

# --- Helpers ---
def create_base_state(
    round_num=0,
    pending_tools=None,
    max_rounds=5,
    is_stopped=False,
    in_flight=0,
    group_cap=1,
    async_tools=None,
):
    return ToolLoopState(
        round_num=round_num,
        pending_tools=pending_tools or [],
        max_rounds=max_rounds,
        is_stopped=is_stopped,
        async_tools=async_tools if async_tools is not None else frozenset(["web_research", "image_generate"]),
        in_flight=in_flight,
        group_cap=group_cap,
    )

def create_event(kind: EventKind, **kwargs):
    if kind == EventKind.STREAM_DONE:
        if "parsed_tool_args" not in kwargs:
            resp = kwargs.get("response")
            parsed_args = []
            if isinstance(resp, dict):
                calls = resp.get("tool_calls")
                if isinstance(calls, list):
                    for tc in calls:
                        if isinstance(tc, dict):
                            func = tc.get("function")
                            raw_args = func.get("arguments") if isinstance(func, dict) else None
                            if isinstance(raw_args, str) and raw_args.strip():
                                try:
                                    loaded = json.loads(raw_args)
                                    parsed_args.append(loaded if isinstance(loaded, dict) else {})
                                except Exception:
                                    parsed_args.append({})
                            elif isinstance(raw_args, dict):
                                parsed_args.append(raw_args)
                            else:
                                parsed_args.append({})
                        else:
                            parsed_args.append({})
            kwargs["parsed_tool_args"] = parsed_args
        if "concurrent_ok" not in kwargs:
            kwargs["concurrent_ok"] = [False] * len(kwargs["parsed_tool_args"])
        if "used_ids" not in kwargs:
            kwargs["used_ids"] = frozenset()
    elif kind == EventKind.TOOL_RESULT:
        if "result_data" not in kwargs:
            res_str = kwargs.get("result")
            if isinstance(res_str, str) and res_str.strip():
                try:
                    loaded = json.loads(res_str)
                    kwargs["result_data"] = loaded if isinstance(loaded, dict) else {}
                except Exception:
                    kwargs["result_data"] = {}
            else:
                kwargs["result_data"] = {}
        if "func_args" not in kwargs:
            args_str = kwargs.get("func_args_str")
            if isinstance(args_str, str) and args_str.strip():
                try:
                    loaded_args = json.loads(args_str)
                    kwargs["func_args"] = loaded_args if isinstance(loaded_args, dict) else {}
                except Exception:
                    kwargs["func_args"] = {}
            else:
                kwargs["func_args"] = {}
    return ToolLoopEvent(kind=kind, data=kwargs)

# --- Tests ---

def test_stop_requested():
    state = create_base_state()
    event = create_event(EventKind.STOP_REQUESTED)
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects

    assert new_state.is_stopped is True

    assert any(isinstance(e, ExitLoopEffect) for e in effects)
    assert not any(isinstance(e, AddMessageEffect) for e in effects)
    assert any(
        isinstance(e, ToolLoopUIEffect) and e.kind == "status" and e.outcome == "stopped"
        for e in effects
    )
    assert not any(isinstance(e, ToolLoopUIEffect) and e.kind == "append" for e in effects)


def test_stop_requested_does_not_emit_transcript_rows():
    """The turn writes the open row, cancelled tool rows, and the stop line."""
    state = create_base_state()
    tr = next_state(state, create_event(EventKind.STOP_REQUESTED, content="  partial answer  "))
    assert not any(isinstance(e, AddMessageEffect) for e in tr.effects)
    assert tr.state.is_stopped is True


def test_stop_requested_leaves_pending_tools_for_the_turn_to_close():
    pending = [
        {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
        {"id": "call_2", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
    ]
    state = create_base_state(pending_tools=pending)
    tr = next_state(state, create_event(EventKind.STOP_REQUESTED, content="ignored while tools are open"))
    assert not any(isinstance(e, AddMessageEffect) for e in tr.effects)
    assert tr.state.pending_tools == pending
    assert tr.state.is_stopped is True

def test_final_done():
    state = create_base_state()
    event = create_event(EventKind.FINAL_DONE, content="Final words")
    tr = next_state(state, event)
    effects = tr.effects

    ready_status = next(
        e for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.STATUS and e.outcome == "ready"
    )
    assert ready_status.outcome == "ready"
    assert any(isinstance(e, ExitLoopEffect) for e in effects)

    msg_effect = next(e for e in effects if isinstance(e, AddMessageEffect))
    assert msg_effect.content == "Final words"
    assert msg_effect.role == "assistant"


def test_final_done_empty_content_shows_out_of_tool_rounds_message():
    from plugin.framework.i18n import _

    expected_msg = _("Reached the maximum number of tool rounds.")

    state = create_base_state()
    tr = next_state(state, create_event(EventKind.FINAL_DONE, content=""))
    assert any(isinstance(e, ExitLoopEffect) for e in tr.effects)
    msg_effect = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg_effect.content == expected_msg
    assert msg_effect.role == "assistant"
    ui_effect = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.APPEND)
    assert ui_effect.text == expected_msg + "\n"
    assert tr.effects.index(ui_effect) < tr.effects.index(msg_effect)

    tr_missing = next_state(state, create_event(EventKind.FINAL_DONE))
    assert any(isinstance(e, ExitLoopEffect) for e in tr_missing.effects)
    msg_effect2 = next(e for e in tr_missing.effects if isinstance(e, AddMessageEffect))
    assert msg_effect2.content == expected_msg


def test_stream_done_with_audio_emits_cleanup_audio():
    state = create_base_state()
    event = create_event(
        EventKind.STREAM_DONE,
        response={"finish_reason": "stop", "content": "hi"},
        has_audio=True,
    )
    tr = next_state(state, event)
    assert any(isinstance(e, CleanupAudioEffect) for e in tr.effects)
    assert any(isinstance(e, ExitLoopEffect) for e in tr.effects)


def test_error_event():
    state = create_base_state()
    event = create_event(EventKind.ERROR, error=Exception("Something broke"))
    tr = next_state(state, event)
    effects = tr.effects

    assert any(isinstance(e, ExitLoopEffect) for e in effects)

def test_stream_done_finish_reasons():
    state = create_base_state()

    # finish_reason="length"
    event_len = create_event(EventKind.STREAM_DONE, response={"finish_reason": "length", "content": None})
    tr_len = next_state(state, event_len)
    effects_len = tr_len.effects
    assert any(isinstance(e, ExitLoopEffect) for e in effects_len)
    assert any(isinstance(e, ToolLoopUIEffect) and "out of tokens" in e.text for e in effects_len)
    msg_len = next(e for e in effects_len if isinstance(e, AddMessageEffect))
    assert "out of tokens" in msg_len.content

    # finish_reason="content_filter"
    event_filt = create_event(EventKind.STREAM_DONE, response={"finish_reason": "content_filter", "content": None})
    tr_filt = next_state(state, event_filt)
    _new_state_filt, effects_filt = tr_filt.state, tr_filt.effects
    assert any(isinstance(e, ToolLoopUIEffect) and "Content filter" in e.text for e in effects_filt)
    msg_filt = next(e for e in effects_filt if isinstance(e, AddMessageEffect))
    assert "Content filter" in msg_filt.content

def test_stream_done_no_text_includes_debug_sidebar():
    state = create_base_state(round_num=2)
    response = {"finish_reason": "stop", "content": None, "usage": {"completion_tokens": 0}}
    event = create_event(EventKind.STREAM_DONE, response=response)
    tr = next_state(state, event)
    effects = tr.effects

    append_texts = [e.text for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == "append"]
    assert any("No text from model" in t for t in append_texts)
    debug_eff = next(e for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.EMPTY_MODEL_DEBUG)
    assert debug_eff.round_num == 2
    assert debug_eff.response == response
    debug_line = format_empty_model_response_debug(debug_eff.round_num, debug_eff.response)
    assert "finish_reason='stop'" in debug_line
    assert "round=2" in debug_line
    assert "completion_tokens" in debug_line
    msg = next(e for e in effects if isinstance(e, AddMessageEffect))
    assert msg.round_num == 2
    assert msg.response == response


def test_stream_done_whitespace_only_content_shows_empty_banner():
    state = create_base_state(round_num=1)
    response = {"finish_reason": "stop", "content": "   \n\t  "}
    event = create_event(EventKind.STREAM_DONE, response=response)
    tr = next_state(state, event)
    effects = tr.effects

    append_texts = [e.text for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.APPEND]
    assert any("No text from model" in t for t in append_texts)
    assert any(isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.EMPTY_MODEL_DEBUG for e in effects)
    msg = next(e for e in effects if isinstance(e, AddMessageEffect))
    assert msg.content is None
    assert msg.response == response


def test_stream_done_whitespace_only_content_shows_truncation_banner():
    state = create_base_state(round_num=0)
    response = {"finish_reason": "length", "content": "  \n "}
    event = create_event(EventKind.STREAM_DONE, response=response)
    tr = next_state(state, event)
    effects = tr.effects

    assert any(isinstance(e, ToolLoopUIEffect) and "out of tokens" in e.text for e in effects)
    msg = next(e for e in effects if isinstance(e, AddMessageEffect))
    assert msg.content is not None and "out of tokens" in msg.content


def test_format_empty_model_response_debug_round_formatting():
    assert "round=10001" in format_empty_model_response_debug(10_001, {})
    assert "round=10000" in format_empty_model_response_debug(10_000, {})


def test_format_empty_model_response_debug_content_empty_vs_none():
    none_note = format_empty_model_response_debug(0, {"content": None})
    assert "content=None" in none_note
    empty_note = format_empty_model_response_debug(0, {"content": ""})
    assert "content=empty" in empty_note


def test_stream_done_empty_tool_calls():
    state = create_base_state()
    # explicitly testing empty list
    event = create_event(EventKind.STREAM_DONE, response={"tool_calls": [], "content": "I couldn't figure it out."})
    tr = next_state(state, event)
    effects = tr.effects

    assert any(isinstance(e, ExitLoopEffect) for e in effects)
    msg_eff = next((e for e in effects if isinstance(e, AddMessageEffect)), None)
    assert msg_eff is not None
    assert msg_eff.content == "I couldn't figure it out."
    assert msg_eff.tool_calls is None

def test_stream_done_with_tool_calls():
    state = create_base_state()
    tool_calls = [{"id": "1", "function": {"name": "test"}}]
    event = create_event(EventKind.STREAM_DONE, response={"tool_calls": tool_calls, "content": "Let me test."})
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects

    assert len(new_state.pending_tools) == 1
    assert any(isinstance(e, TriggerNextToolEffect) for e in effects)
    msg_eff = next((e for e in effects if isinstance(e, AddMessageEffect)), None)
    assert msg_eff is not None
    assert msg_eff.content == "Let me test."
    assert msg_eff.tool_calls == tool_calls
    assert msg_eff.tool_calls is not None
    assert "parsed_args" not in msg_eff.tool_calls[0]
    assert "parsed_args" not in msg_eff.tool_calls[0].get("function", {})


def test_stream_done_with_tool_calls_preserves_reasoning_replay():
    state = create_base_state()
    tool_calls = [{"id": "1", "function": {"name": "apply_content"}}]
    response = {
        "tool_calls": tool_calls,
        "content": "Updating doc.",
        "reasoning": "I will replace the section.",
    }
    event = create_event(EventKind.STREAM_DONE, response=response)
    tr = next_state(state, event)
    msg_eff = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg_eff.reasoning_replay == {"reasoning": "I will replace the section."}


def test_next_tool_advances_round_and_handles_max_rounds():
    # Regular advance
    state = create_base_state(round_num=3, max_rounds=5)
    event = create_event(EventKind.NEXT_TOOL)
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects

    assert new_state.round_num == 4
    spawn_eff = next((e for e in effects if isinstance(e, SpawnLLMWorkerEffect)), None)
    assert spawn_eff is not None
    assert spawn_eff.round_num == 4
    status_eff = next(e for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.STATUS)
    assert status_eff.text == "Sending results to AI..."
    assert status_eff.outcome is None
    assert not any(isinstance(e, SpawnFinalStreamEffect) for e in effects)

    # Exhausted advance
    state_exhausted = create_base_state(round_num=4, max_rounds=5)
    tr_ex = next_state(state_exhausted, event)
    new_state_ex, effects_ex = tr_ex.state, tr_ex.effects
    assert new_state_ex.round_num == 5
    assert not any(isinstance(e, SpawnLLMWorkerEffect) for e in effects_ex)
    assert any(isinstance(e, SpawnFinalStreamEffect) for e in effects_ex)

def test_next_tool_invalid_max_rounds():
    # If round_num somehow exceeds max_rounds, it caps to current round_num to prevent going back
    state = create_base_state(round_num=5, max_rounds=2)
    event = create_event(EventKind.NEXT_TOOL)
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects
    assert new_state.round_num == 5
    assert any(isinstance(e, SpawnFinalStreamEffect) for e in effects)

def test_next_tool_upsert_memory_shows_key_and_value_in_chat_line():
    tool_calls = [
        {
            "id": "call_1",
            "function": {
                "name": "memory_upsert",
                "arguments": '{"key": "my_key", "content": "my_val"}',
            },
            "parsed_args": {"key": "my_key", "content": "my_val"},
        }
    ]
    state = create_base_state(pending_tools=tool_calls)
    tr = next_state(state, create_event(EventKind.NEXT_TOOL))
    effects = tr.effects
    running_eff = next(
        e for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RUNNING
    )
    assert running_eff.func_name == "memory_upsert"
    _status, append_text = format_tool_running_ui(running_eff.func_name, running_eff.func_args or {})
    assert "my_key" in append_text
    assert "my_val" in append_text
    assert "Memory update" in append_text


def test_next_tool_with_pending_tools_and_action_state():
    tool_calls = [{"id": "call_1", "function": {"name": "test_tool", "arguments": "{}"}, "parsed_args": {}}]
    state = create_base_state(pending_tools=tool_calls)
    event = create_event(EventKind.NEXT_TOOL)
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects

    # Consumed 1 tool
    assert len(new_state.pending_tools) == 0

    spawn_eff = next(e for e in effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn_eff.func_name == "test_tool"

    # Check activity state effect
    activity_eff = next(e for e in effects if isinstance(e, UpdateActivityStateEffect))
    assert activity_eff.phase == "tool_execute"
    assert activity_eff.tool_name == "test_tool"

def test_next_tool_malformed_arguments_and_missing_func():
    # If we have a pending tool with malformed arguments, it should parse as empty dict
    tool_calls = [{"id": "call_1", "type": "function", "function": {"arguments": "invalid-json"}, "parsed_args": {}}]
    state = create_base_state(pending_tools=tool_calls)
    event = create_event(EventKind.NEXT_TOOL)
    tr = next_state(state, event)
    new_state, effects = tr.state, tr.effects

    assert len(new_state.pending_tools) == 0

    spawn_eff = next(e for e in effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn_eff.func_name == "unnamed_tool" # Missing name defaults to unnamed_tool
    assert spawn_eff.func_args == {}  # Handled parsing failure
    assert spawn_eff.func_args_str == "invalid-json"

def test_truncate_delegate_task_accepts_long_ascii_and_unicode():
    """Chat preview truncates; long / Unicode tasks must not PreContract-fail."""
    from plugin.chatbot.tool_loop_actions import (
        DELEGATE_TASK_CHAT_MAX,
        _truncate_delegate_task,
        format_delegate_running_chat_line,
    )
    from plugin.framework.deal_shim import DEAL_MAX_SOURCE

    long_ascii = "Fix the chart legend and axis labels. " * 80
    assert DELEGATE_TASK_CHAT_MAX < len(long_ascii) <= DEAL_MAX_SOURCE
    preview = _truncate_delegate_task(long_ascii)
    assert preview.endswith("...")
    assert len(preview) == DELEGATE_TASK_CHAT_MAX
    assert long_ascii.startswith(preview[:-3])

    unicode_task = "Réécrire le titre — 标题 " * 100
    assert len(unicode_task) > DELEGATE_TASK_CHAT_MAX
    u_preview = _truncate_delegate_task(unicode_task)
    assert u_preview.endswith("...")
    assert len(u_preview) == DELEGATE_TASK_CHAT_MAX
    # Headed probe: a 2048 pre still rejected a ~2.2k Unicode GMP task.
    gmp_like = "é" * 2200
    assert 2048 < len(gmp_like) <= DEAL_MAX_SOURCE
    assert len(_truncate_delegate_task(gmp_like)) == DELEGATE_TASK_CHAT_MAX
    assert _truncate_delegate_task("café") == "café"
    assert _truncate_delegate_task("a\nb\rc") == "a b c"

    line = format_delegate_running_chat_line({"domain": "styles", "task": unicode_task})
    assert line.startswith("[Running delegate (styles):")
    assert "..." in line
    assert unicode_task not in line


def test_next_tool_delegate_keeps_full_task_on_spawn():
    """Sidebar line is a 120-char preview; SpawnToolWorkerEffect keeps the full task."""

    from plugin.chatbot.tool_loop_actions import DELEGATE_TASK_CHAT_MAX

    task = "Réécrire les styles — " + ("x" * 2200)
    tool_calls = [
        {
            "id": "call_delegate",
            "function": {
                "name": "delegate_to_subagent",
                "arguments": json.dumps({"domain": "styles", "task": task}, ensure_ascii=False),
            },
            "parsed_args": {"domain": "styles", "task": task},
        }
    ]
    state = create_base_state(pending_tools=tool_calls)
    tr = next_state(state, create_event(EventKind.NEXT_TOOL))
    spawn_eff = next(e for e in tr.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn_eff.func_args["task"] == task
    running_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RUNNING)
    _status, run_line = format_tool_running_ui(running_eff.func_name, running_eff.func_args or {})
    assert task not in run_line
    assert "..." in run_line
    assert "Réécrire les styles" in run_line
    preview_start = run_line.find("Réécrire")
    preview = run_line[preview_start:].rstrip("]\n")
    assert len(preview) <= DELEGATE_TASK_CHAT_MAX


def test_truncate_delegate_task_past_source_cap_truncates():
    """A specialize task longer than DEAL_MAX_SOURCE is previewed, not a contract error."""
    from plugin.chatbot.tool_loop_actions import DELEGATE_TASK_CHAT_MAX, _truncate_delegate_task
    from plugin.framework.deal_shim import DEAL_MAX_SOURCE

    preview = _truncate_delegate_task("A" * (DEAL_MAX_SOURCE + 1))
    assert preview.endswith("...")
    assert len(preview) == DELEGATE_TASK_CHAT_MAX


def test_next_tool_delegate_gateway_shows_domain_and_task():
    long_task = "Fix the chart legend and axis labels. " * 20
    tool_calls = [
        {
            "id": "call_delegate",
            "function": {
                "name": "delegate_to_subagent",
                "arguments": '{"domain": "styles", "task": "' + long_task.replace('"', '\\"') + '"}',
            },
            "parsed_args": {"domain": "styles", "task": long_task},
        }
    ]
    state = create_base_state(pending_tools=tool_calls)
    tr = next_state(state, create_event(EventKind.NEXT_TOOL))
    effects = tr.effects
    running_eff = next(e for e in effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RUNNING)
    status_text, run_line = format_tool_running_ui(running_eff.func_name, running_eff.func_args or {})
    assert "delegate (styles)" in run_line
    assert "Fix the chart legend" in run_line
    assert "..." in run_line
    assert "delegate_to_subagent" not in run_line
    assert status_text == "Running: delegate (styles)"


def test_tool_result_clears_tool_execute_phase_before_ui_effects():
    tool_calls = [{"id": "call_1", "function": {"name": "test_tool", "arguments": "{}"}, "parsed_args": {}}]
    state = create_base_state(pending_tools=tool_calls, round_num=2)
    tr_tool = next_state(state, create_event(EventKind.NEXT_TOOL))
    act_tool = next(e for e in tr_tool.effects if isinstance(e, UpdateActivityStateEffect))
    assert act_tool.phase == "tool_execute"
    assert act_tool.tool_name == "test_tool"
    assert act_tool.round_num == 2

    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_1",
        func_name="test_tool",
        result="done",
    )
    tr_res = next_state(tr_tool.state, event)
    first_eff = tr_res.effects[0]
    assert isinstance(first_eff, UpdateActivityStateEffect)
    assert first_eff.phase == "tool_result"
    assert first_eff.round_num == 2
    assert first_eff.tool_name is None

    ui_result_idx = next(
        idx for idx, e in enumerate(tr_res.effects)
        if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT
    )
    act_idx = tr_res.effects.index(first_eff)
    assert act_idx < ui_result_idx


def test_tool_result_delegate_gateway_shows_done():
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_delegate",
        func_name="delegate_to_subagent",
        func_args_str='{"domain": "styles", "task": "Update heading styles"}',
        result='{"status": "ok", "message": "Specialized task complete. Normal toolset restored."}',
        mutates_document=False,
    )
    tr = next_state(state, event)
    res_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    text = format_tool_result_chat_text(res_eff.func_name, res_eff.func_args or {}, res_eff.result_data or {})
    assert text == "[delegate (styles): done]\n"
    assert "Normal toolset restored" not in text


def test_tool_result_delegate_gateway_error():
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_delegate",
        func_name="delegate_to_subagent",
        func_args_str='{"domain": "charts", "task": "Add a chart"}',
        result='{"status": "error", "message": "No specialized tools found for domain \'charts\'."}',
        mutates_document=False,
    )
    tr = next_state(state, event)
    res_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    text = format_tool_result_chat_text(res_eff.func_name, res_eff.func_args or {}, res_eff.result_data or {})
    assert text.startswith("[delegate (charts) failed:")
    assert "No specialized tools found" in text


def test_tool_result_delegate_gateway_incomplete():
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_delegate",
        func_name="delegate_to_subagent",
        func_args_str='{"domain": "structural", "task": "Find page count"}',
        result='{"status": "incomplete", "code": "SPECIALIZED_WORKFLOW_INCOMPLETE", "message": "Could not determine page."}',
        mutates_document=True,
    )
    tr = next_state(state, event)
    res_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    text = format_tool_result_chat_text(res_eff.func_name, res_eff.func_args or {}, res_eff.result_data or {})
    assert text == "[delegate (structural) incomplete: Could not determine page.]\n"
    # An incomplete hop does not refresh document context even if mutates_document was flagged.
    assert not any(isinstance(e, UpdateDocumentContextEffect) for e in tr.effects)
    # The outer tool loop still continues.
    assert any(isinstance(e, TriggerNextToolEffect) for e in tr.effects)


def test_apply_document_content_debug_uses_structured_replaced_count():
    # replaced_count == 0 but the message does NOT start with "Replaced 0 occurrence";
    # only the structured field should trigger the debug-params line (proves the consumer
    # reads replaced_count, not the message string).
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="c1",
        func_name="apply_content",
        func_args_str='{"target": "search", "old_content": "zzz"}',
        result='{"status": "error", "message": "old_content not found in document.", "replaced_count": 0}',
        mutates_document=True,
    )
    tr = next_state(state, event)
    res_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    assert res_eff.func_name == "apply_content"
    assert is_replaced_zero_result(res_eff.result_data)
    debug_line = format_replaced_zero_debug_line(res_eff.func_args_str)
    assert debug_line.startswith("[Debug: params")


def test_apply_document_content_search_miss_skips_doc_context_refresh():
    # Core anti silent-failure case: mutating tool + search no-op must not refresh [DOCUMENT CONTENT].
    # status="error" (not ok) blocks UpdateDocumentContextEffect even when mutates_document=True.
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="c1b",
        func_name="apply_content",
        func_args_str='{"target": "search", "old_content": "zzz", "content": "BAR"}',
        result='{"status": "error", "message": "old_content not found in document.", "replaced_count": 0}',
        mutates_document=True,
    )
    tr = next_state(state, event)
    assert not any(isinstance(e, UpdateDocumentContextEffect) for e in tr.effects)


def test_apply_document_content_no_debug_when_replaced():
    state = create_base_state()
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="c2",
        func_name="apply_content",
        func_args_str='{"target": "search", "old_content": "foo"}',
        result='{"status": "ok", "message": "Replaced 2 occurrence(s).", "replaced_count": 2}',
        mutates_document=True,
    )
    tr = next_state(state, event)
    res_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    assert not is_replaced_zero_result(res_eff.result_data)


def test_stopped_effects_exclude_tool_spawns_predicate():
    spawn = SpawnToolWorkerEffect(
        call_id="c1",
        func_name="noop",
        func_args_str="{}",
        func_args={},
        is_async=False,
    )
    running = create_base_state(is_stopped=False)
    stopped = create_base_state(is_stopped=True)
    assert stopped_effects_exclude_tool_spawns(running, [spawn]) is True
    assert stopped_effects_exclude_tool_spawns(stopped, [spawn]) is False
    assert stopped_effects_exclude_tool_spawns(stopped, []) is True
    llm = SpawnLLMWorkerEffect(round_num=1)
    final = SpawnFinalStreamEffect()
    assert stopped_effects_exclude_tool_spawns(running, [llm, final]) is True
    assert stopped_effects_exclude_tool_spawns(stopped, [llm]) is False
    assert stopped_effects_exclude_tool_spawns(stopped, [final]) is False


def test_next_tool_when_stopped():
    # Stop must leave the loop. Another LLM or final stream is a wasted HTTP round.
    state = create_base_state(round_num=4, max_rounds=5, is_stopped=True)
    event = create_event(EventKind.NEXT_TOOL)
    tr = next_state(state, event)

    assert tr.state.round_num == 4
    assert tr.state.is_stopped is True
    assert any(isinstance(e, ExitLoopEffect) for e in tr.effects)
    assert not any(isinstance(e, ToolLoopUIEffect) and e.kind == "status" for e in tr.effects)
    assert not any(isinstance(e, (SpawnLLMWorkerEffect, SpawnFinalStreamEffect, SpawnToolWorkerEffect)) for e in tr.effects)


def test_next_tool_when_stopped_with_pending_does_not_spawn_tool():
    """Stopped-latched pending tools never spawn.

    Deleting ``or state.is_stopped`` from NEXT_TOOL fails this. STREAM_DONE after
    STOP may still append pending and emit TriggerNextToolEffect (see
    test_stream_done_after_stop_may_append_and_trigger_next); that is allowed.
    """
    tool_calls = [{"id": "call_1", "function": {"name": "test_tool", "arguments": "{}"}}]
    state = create_base_state(round_num=4, max_rounds=5, pending_tools=tool_calls, is_stopped=True)
    tr = next_state(state, create_event(EventKind.NEXT_TOOL))
    assert not any(isinstance(e, SpawnToolWorkerEffect) for e in tr.effects)
    assert not any(isinstance(e, (SpawnLLMWorkerEffect, SpawnFinalStreamEffect)) for e in tr.effects)
    assert any(isinstance(e, ExitLoopEffect) for e in tr.effects)
    assert tr.state.pending_tools == tool_calls
    assert tr.state.round_num == 4
    assert tr.state.is_stopped is True


def test_stream_done_after_stop_may_append_and_trigger_next():
    """After STOP, STREAM_DONE with tool_calls may append + TriggerNextToolEffect.

    The interpreter queues NEXT_TOOL; the FSM must still not emit SpawnToolWorkerEffect.
    """
    state = create_base_state(is_stopped=True)
    tool_calls = [{"id": "1", "function": {"name": "test", "arguments": "{}"}}]
    tr = next_state(
        state,
        create_event(EventKind.STREAM_DONE, response={"tool_calls": tool_calls, "content": "x"}),
    )
    assert tr.state.is_stopped is True
    assert len(tr.state.pending_tools) == 1
    assert any(isinstance(e, TriggerNextToolEffect) for e in tr.effects)
    assert not any(isinstance(e, SpawnToolWorkerEffect) for e in tr.effects)

def test_tool_result_parsing():
    state = create_base_state()

    # Valid JSON tool result
    event_valid = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_x",
        func_name="test_tool",
        func_args_str="{}",
        result='{"success": true, "message": "done"}',
        mutates_document=True
    )
    tr_valid = next_state(state, event_valid)
    _new_state, effects = tr_valid.state, tr_valid.effects
    assert any(isinstance(e, TriggerNextToolEffect) for e in effects)
    assert any(isinstance(e, UpdateDocumentContextEffect) for e in effects)  # is_success=True and mutates=True

    msg_eff = next(e for e in effects if isinstance(e, AddMessageEffect))
    assert msg_eff.role == "tool"
    assert msg_eff.call_id == "call_x"
    assert msg_eff.content == '{"success": true, "message": "done"}'

    # apply_content edge case output
    event_adc = create_event(
        EventKind.TOOL_RESULT,
        call_id="call_y",
        func_name="apply_content",
        func_args_str='{"content": "' + ("A" * 1000) + '"}',
        result='{"message": "Replaced 0 occurrences", "replaced_count": 0}',
        mutates_document=False
    )
    tr_adc = next_state(state, event_adc)
    _new_state_adc, effects_adc = tr_adc.state, tr_adc.effects

    res_eff = next(e for e in effects_adc if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.TOOL_RESULT)
    debug_line = format_replaced_zero_debug_line(res_eff.func_args_str)
    assert "[Debug: params" in debug_line
    # the 1000 'A's should be truncated to 800 + "..."
    assert "..." in debug_line
    assert not any(isinstance(e, UpdateDocumentContextEffect) for e in effects_adc)  # mutates_document=False


def test_tool_result_missing_data():
    state = create_base_state()
    # None fields from a bad TOOL_RESULT event become safe defaults.
    event = create_event(
        EventKind.TOOL_RESULT,
        call_id="c1",
        func_name=None,
        func_args_str=None,
        result=None,
        mutates_document=None,
    )
    tr = next_state(state, event)
    msg_eff = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg_eff.role == "tool"
    assert msg_eff.call_id == "c1"
    assert msg_eff.content == ""


def test_stream_done_fills_missing_tool_call_ids():
    state = create_base_state()
    calls = [
        {"id": "", "function": {"name": "a", "arguments": "{}"}},
        {"function": {"name": "b", "arguments": "{}"}},
        {"id": "keep", "function": {"name": "c", "arguments": "{}"}},
    ]
    event = create_event(EventKind.STREAM_DONE, response={"content": "", "tool_calls": calls, "finish_reason": "tool_calls"})
    tr = next_state(state, event)
    msg = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    ids = [tc["id"] for tc in msg.tool_calls]
    assert all(isinstance(cid, str) and cid.strip() for cid in ids)
    assert len(set(ids)) == 3
    assert ids[2] == "keep"
    # The pending list uses the same ids, so each tool reply matches its call.
    assert [tc["id"] for tc in tr.state.pending_tools] == ids
    assert calls[0]["id"] == ""  # input is not mutated


def test_missing_ids_across_turns_do_not_collide_under_compaction():
    from plugin.chatbot.chat_session import ChatSession
    from plugin.chatbot.compaction import CompactionState, messages_for_llm

    call_1 = {"id": "", "function": {"name": "get_content", "arguments": "{}"}}
    tr1 = next_state(
        create_base_state(round_num=0),
        create_event(EventKind.STREAM_DONE, response={"content": "", "tool_calls": [call_1]}),
    )
    msg1 = next(e for e in tr1.effects if isinstance(e, AddMessageEffect))
    id1 = msg1.tool_calls[0]["id"]

    call_2 = {"id": "", "function": {"name": "get_content", "arguments": "{}"}}
    tr2 = next_state(
        create_base_state(round_num=0),
        create_event(EventKind.STREAM_DONE, response={"content": "", "tool_calls": [call_2]}),
    )
    msg2 = next(e for e in tr2.effects if isinstance(e, AddMessageEffect))
    id2 = msg2.tool_calls[0]["id"]

    assert id1 != id2

    session = ChatSession()
    session.messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "", "tool_calls": msg1.tool_calls},
        {"role": "tool", "tool_call_id": id1, "content": "old doc text"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "", "tool_calls": msg2.tool_calls},
        {"role": "tool", "tool_call_id": id2, "content": "fresh doc text"},
    ]
    session.compaction = CompactionState(
        summary="summary",
        first_kept_index=2,
        kept_message_id=id(session.messages[2]),
        stubbed_tool_call_ids=(id1,),
    )
    view = messages_for_llm(session)
    tool_rows = [m for m in view if m.get("role") == "tool"]
    assert len(tool_rows) == 2
    assert tool_rows[0]["tool_call_id"] == id1
    assert tool_rows[0]["content"] != "old doc text"
    assert tool_rows[1]["tool_call_id"] == id2
    assert tool_rows[1]["content"] == "fresh doc text"


def test_stream_done_unnamed_call_keeps_error_tool_row():
    from plugin.chatbot.compaction import sanitize_tool_pairs
    from plugin.framework.client.responses_shim import responses_input

    raw_call = {"id": "c1", "function": {"name": "  ", "arguments": "{}"}}
    tr1 = next_state(
        create_base_state(round_num=0),
        create_event(EventKind.STREAM_DONE, response={"content": "", "tool_calls": [raw_call]}),
    )
    asst_eff = next(e for e in tr1.effects if isinstance(e, AddMessageEffect))
    assert asst_eff.tool_calls[0]["function"]["name"] == "unnamed_tool"
    assert raw_call["function"]["name"] == "  "  # input is not mutated

    tr2 = next_state(tr1.state, create_event(EventKind.NEXT_TOOL))
    spawn = next(e for e in tr2.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn.func_name == "unnamed_tool"

    err_json = json.dumps({"status": "error", "code": "UNKNOWN_TOOL", "message": "Unknown tool: unnamed_tool"})
    tr3 = next_state(
        tr2.state,
        create_event(
            EventKind.TOOL_RESULT,
            call_id=spawn.call_id,
            func_name=spawn.func_name,
            func_args_str=spawn.func_args_str,
            func_args=spawn.func_args,
            result=err_json,
            result_data={"status": "error", "code": "UNKNOWN_TOOL"},
            mutates_document=False,
        ),
    )
    tool_eff = next(e for e in tr3.effects if isinstance(e, AddMessageEffect))

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": asst_eff.tool_calls},
        {"role": "tool", "tool_call_id": tool_eff.call_id, "content": tool_eff.content},
    ]
    cleaned = sanitize_tool_pairs(messages)
    _, items = responses_input(cleaned, model_name="gpt-5")
    assert items[-1] == {"type": "function_call_output", "call_id": "c1", "output": err_json}


def test_object_dict_or_empty():
    from collections import UserDict

    d = {"a": 1}
    assert object_dict_or_empty(d) is d
    assert object_dict_or_empty(None) == {}
    assert object_dict_or_empty("x") == {}
    assert object_dict_or_empty([1]) == {}
    assert object_dict_or_empty(UserDict({"a": 1})) == {}


def test_pending_tool_call_fields():
    assert pending_tool_call_fields({"id": "c1", "function": {"name": "foo", "arguments": "{}"}}) == ("foo", "{}", "c1")
    assert pending_tool_call_fields(None) == ("unnamed_tool", "{}", "")
    assert pending_tool_call_fields({"id": "c2"}) == ("unnamed_tool", "{}", "c2")
    assert pending_tool_call_fields({"function": "bad"}) == ("unnamed_tool", "{}", "")


def test_format_replaced_zero_debug_line():
    line = format_replaced_zero_debug_line('{"target": "doc"}')
    assert line == '[Debug: params {"target": "doc"}]\n'
    long_line = format_replaced_zero_debug_line("A" * 1000)
    assert long_line.endswith("...]\n")
    assert len(long_line) <= 820


def test_format_tool_running_ui():
    status, line = format_tool_running_ui("read_range", {})
    assert status == "Running: read_range"
    assert line == "[Running tool: read_range...]\n"

    status, line = format_tool_running_ui("delegate_to_subagent", {"domain": "charts", "task": "plot"})
    assert "delegate (charts)" in status
    assert line.startswith("[Running delegate (charts):")
    assert line.endswith("\n")

    status, line = format_tool_running_ui("memory_upsert", {"key": "k", "content": "v"})
    assert status == "Running: memory_upsert"
    assert "Memory update" in line
    assert line.endswith("\n")


def test_format_running_tool_line_translates(monkeypatch):
    monkeypatch.setattr("plugin.chatbot.tool_loop_state._", lambda s: f"T:{s}")

    assert format_running_tool_line("read_range") == "T:[Running tool: read_range...]\n"
    assert format_running_tool_line("fetch_url", "{'url': 'x'}") == "T:Running tool: fetch_url with {'url': 'x'}\n"


def test_format_tool_result_chat_text_error_does_not_mutate_details():
    details = {"code": 1, "traceback": "Traceback (most recent call last):\n  File x\n"}
    result_data = {"status": "error", "message": "boom", "details": details}
    text = format_tool_result_chat_text("my_tool", {}, result_data)
    assert "[my_tool failed: boom]" in text
    assert "Details:" in text
    assert "Traceback:" in text
    assert "traceback" in details  # not popped from caller's dict
    assert details["code"] == 1


def test_format_tool_result_chat_text_success_and_delegate():
    assert format_tool_result_chat_text("my_tool", {}, {"status": "ok", "message": "done"}) == "[my_tool: done]\n"
    text = format_tool_result_chat_text(
        "delegate_to_subagent",
        {"domain": "styles"},
        {"status": "ok"},
    )
    assert text == "[delegate (styles): done]\n"


def test_is_replaced_zero_result():
    assert is_replaced_zero_result({"replaced_count": 0}) is True
    assert is_replaced_zero_result({"status": "ok", "replaced_count": 0}) is False
    assert is_replaced_zero_result({"message": "Replaced 0 occurrences"}) is False
    assert is_replaced_zero_result({"replaced_count": 2}) is False
    assert is_replaced_zero_result({}) is False
    # False == 0, but a boolean is not a replacement count.
    assert is_replaced_zero_result({"replaced_count": False}) is False


def test_format_empty_model_response_debug_non_list_tool_calls():
    for raw in ({"id": "x"}, "not-a-list", "oops"):
        note = format_empty_model_response_debug(0, {"tool_calls": raw, "content": None})
        assert "tool_calls=present" in note


def test_stream_done_non_list_tool_calls_emits_empty_banner():
    state = create_base_state()
    event = create_event(EventKind.STREAM_DONE, response={"tool_calls": {"id": "x"}, "content": None, "finish_reason": "stop"})
    tr = next_state(state, event)
    append_texts = [e.text for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == "append"]
    assert any("No text from model" in t for t in append_texts)
    debug_eff = next(e for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == UIEffectKind.EMPTY_MODEL_DEBUG)
    debug_text = format_empty_model_response_debug(debug_eff.round_num, debug_eff.response)
    assert "tool_calls=present" in debug_text


def test_stream_done_non_dict_response_is_empty_model():
    state = create_base_state()
    tr = next_state(state, create_event(EventKind.STREAM_DONE, response=None))
    append_texts = [e.text for e in tr.effects if isinstance(e, ToolLoopUIEffect) and e.kind == "append"]
    assert any("No text from model" in t for t in append_texts)


def test_format_tool_result_chat_text_null_message_uses_fallback():
    assert format_tool_result_chat_text("my_tool", {}, {"status": "ok", "message": None}) == "[my_tool: ok]\n"
    assert format_tool_result_chat_text("my_tool", {}, {"status": "error", "message": None}) == "[my_tool failed: Unknown error]\n"
    assert format_tool_result_chat_text("my_tool", {}, {"message": None}) == "[my_tool: done]\n"
    delegate = format_tool_result_chat_text(
        "delegate_to_subagent",
        {"domain": "styles"},
        {"status": "error", "message": None},
    )
    assert delegate == "[delegate (styles) failed: Unknown error]\n"


def test_describe_empty_response_tool_calls_handles_all_shapes() -> None:
    """Formatter handles None, list, dict, and strings gracefully without contract errors."""
    assert _describe_empty_response_tool_calls(None) == "none"
    assert _describe_empty_response_tool_calls([{"id": 1}]) == "1"
    assert _describe_empty_response_tool_calls("not-a-list") == "present"
    assert _describe_empty_response_tool_calls({"k": 1}) == "present"
    assert _describe_empty_response_tool_calls(["not-a-dict"]) == "1"


def _pending_call(call_id: str, name: str, args: dict, *, concurrent_ok: bool) -> dict:
    return {
        "id": call_id,
        "function": {"name": name, "arguments": json.dumps(args)},
        "parsed_args": args,
        "concurrent_ok": concurrent_ok,
    }


def test_concurrent_group_web_web_edit_lifecycle() -> None:
    pending = [
        _pending_call("c1", "delegate_to_subagent", {"domain": "web_research", "task": "a"}, concurrent_ok=True),
        _pending_call("c2", "delegate_to_subagent", {"domain": "web_research", "task": "b"}, concurrent_ok=True),
        _pending_call("c3", "apply_content", {"content": "x"}, concurrent_ok=False),
    ]
    state = create_base_state(
        pending_tools=pending,
        group_cap=2,
        async_tools=frozenset({"delegate_to_subagent", "web_research"}),
    )

    tr1 = next_state(state, create_event(EventKind.NEXT_TOOL))
    spawns1 = [e for e in tr1.effects if isinstance(e, SpawnToolWorkerEffect)]
    assert [s.call_id for s in spawns1] == ["c1", "c2"]
    assert [s.stream_thinking for s in spawns1] == [True, False]
    assert tr1.state.in_flight == 2
    assert [tc["id"] for tc in tr1.state.pending_tools] == ["c3"]
    act1 = next(e for e in tr1.effects if isinstance(e, UpdateActivityStateEffect))
    assert act1 == UpdateActivityStateEffect(phase="tool_execute", round_num=0, tool_name="delegate_to_subagent x2")

    # First sibling finishes: adds tool row, does not trigger NEXT_TOOL, restores tool_execute activity.
    tr2 = next_state(
        tr1.state,
        create_event(
            EventKind.TOOL_RESULT,
            call_id="c2",
            func_name="delegate_to_subagent",
            func_args_str='{"domain": "web_research", "task": "b"}',
            result='{"status": "ok"}',
        ),
    )
    assert tr2.state.in_flight == 1
    assert any(isinstance(e, AddMessageEffect) and e.call_id == "c2" for e in tr2.effects)
    assert not any(isinstance(e, TriggerNextToolEffect) for e in tr2.effects)
    assert tr2.effects[-1] == UpdateActivityStateEffect(phase="tool_execute", round_num=0, tool_name="delegate_to_subagent")

    # Second sibling finishes: in_flight hits 0 and triggers NEXT_TOOL.
    tr3 = next_state(
        tr2.state,
        create_event(
            EventKind.TOOL_RESULT,
            call_id="c1",
            func_name="delegate_to_subagent",
            func_args_str='{"domain": "web_research", "task": "a"}',
            result='{"status": "ok"}',
        ),
    )
    assert tr3.state.in_flight == 0
    assert any(isinstance(e, TriggerNextToolEffect) for e in tr3.effects)

    # Next NEXT_TOOL spawns the serial edit alone.
    tr4 = next_state(tr3.state, create_event(EventKind.NEXT_TOOL))
    spawns4 = [e for e in tr4.effects if isinstance(e, SpawnToolWorkerEffect)]
    assert [s.call_id for s in spawns4] == ["c3"]
    assert spawns4[0].stream_thinking is False
    assert tr4.state.in_flight == 1
    assert tr4.state.pending_tools == []
    act4 = next(e for e in tr4.effects if isinstance(e, UpdateActivityStateEffect))
    assert act4 == UpdateActivityStateEffect(phase="tool_execute", round_num=0, tool_name="apply_content")


def test_serial_head_precedes_concurrent_group() -> None:
    pending = [
        _pending_call("c1", "apply_content", {"content": "x"}, concurrent_ok=False),
        _pending_call("c2", "delegate_to_subagent", {"domain": "web_research", "task": "a"}, concurrent_ok=True),
        _pending_call("c3", "delegate_to_subagent", {"domain": "web_research", "task": "b"}, concurrent_ok=True),
    ]
    state = create_base_state(pending_tools=pending, group_cap=2, async_tools=frozenset({"delegate_to_subagent"}))

    tr1 = next_state(state, create_event(EventKind.NEXT_TOOL))
    spawns1 = [e for e in tr1.effects if isinstance(e, SpawnToolWorkerEffect)]
    assert [s.call_id for s in spawns1] == ["c1"]
    assert tr1.state.in_flight == 1

    tr2 = next_state(
        tr1.state,
        create_event(EventKind.TOOL_RESULT, call_id="c1", func_name="apply_content", func_args_str="{}", result='{"status": "ok"}'),
    )
    assert tr2.state.in_flight == 0

    tr3 = next_state(tr2.state, create_event(EventKind.NEXT_TOOL))
    spawns3 = [e for e in tr3.effects if isinstance(e, SpawnToolWorkerEffect)]
    assert [s.call_id for s in spawns3] == ["c2", "c3"]
    assert tr3.state.in_flight == 2


def test_concurrent_group_respects_group_cap() -> None:
    pending = [
        _pending_call("c1", "delegate_to_subagent", {"domain": "web_research", "task": "a"}, concurrent_ok=True),
        _pending_call("c2", "delegate_to_subagent", {"domain": "web_research", "task": "b"}, concurrent_ok=True),
        _pending_call("c3", "delegate_to_subagent", {"domain": "web_research", "task": "c"}, concurrent_ok=True),
    ]

    tr_cap2 = next_state(create_base_state(pending_tools=pending, group_cap=2), create_event(EventKind.NEXT_TOOL))
    assert [e.call_id for e in tr_cap2.effects if isinstance(e, SpawnToolWorkerEffect)] == ["c1", "c2"]
    assert [tc["id"] for tc in tr_cap2.state.pending_tools] == ["c3"]

    tr_after = next_state(
        create_base_state(pending_tools=tr_cap2.state.pending_tools, group_cap=2),
        create_event(EventKind.NEXT_TOOL),
    )
    assert [e.call_id for e in tr_after.effects if isinstance(e, SpawnToolWorkerEffect)] == ["c3"]

    tr_cap1 = next_state(create_base_state(pending_tools=pending, group_cap=1), create_event(EventKind.NEXT_TOOL))
    assert [e.call_id for e in tr_cap1.effects if isinstance(e, SpawnToolWorkerEffect)] == ["c1"]
    assert tr_cap1.state.in_flight == 1


def test_next_tool_noop_while_in_flight_even_with_empty_pending() -> None:
    state = create_base_state(pending_tools=[], in_flight=1, group_cap=2)
    tr = next_state(state, create_event(EventKind.NEXT_TOOL))
    assert tr.state == state
    assert not any(isinstance(e, (SpawnLLMWorkerEffect, SpawnFinalStreamEffect, SpawnToolWorkerEffect)) for e in tr.effects)


def test_stop_with_two_in_flight_exits_without_spawning() -> None:
    pending = [_pending_call("c3", "apply_content", {"content": "x"}, concurrent_ok=False)]
    state = create_base_state(pending_tools=pending, in_flight=2, group_cap=2)
    stopped = next_state(state, create_event(EventKind.STOP_REQUESTED)).state
    tr = next_state(stopped, create_event(EventKind.NEXT_TOOL))
    assert any(isinstance(e, ExitLoopEffect) for e in tr.effects)
    assert not any(isinstance(e, SpawnToolWorkerEffect) for e in tr.effects)


def test_stream_done_carries_concurrent_ok_only_on_pending_not_history() -> None:
    tool_calls = [
        {"id": "c1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research"}'}},
        {"id": "c2", "function": {"name": "apply_content", "arguments": "{}"}},
    ]
    tr = next_state(
        create_base_state(group_cap=2),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None},
            concurrent_ok=[True, False],
        ),
    )
    assert [tc["concurrent_ok"] for tc in tr.state.pending_tools] == [True, False]
    msg = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg.tool_calls is not None
    assert all("concurrent_ok" not in tc for tc in msg.tool_calls)


def test_stream_done_deduplicates_tool_call_ids() -> None:
    tool_calls = [
        {"id": "dup", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "a"}'}},
        {"id": "dup", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "b"}'}},
    ]
    tr = next_state(
        create_base_state(round_num=0),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None},
            parsed_tool_args=[{"domain": "web_research", "task": "a"}, {"domain": "web_research", "task": "b"}],
            concurrent_ok=[True, True],
        ),
    )
    msg = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg.tool_calls is not None
    ids = [tc["id"] for tc in msg.tool_calls]
    assert ids[0] == "dup"
    assert all(isinstance(cid, str) and cid.strip() for cid in ids)
    assert len(set(ids)) == 2
    assert [tc["id"] for tc in tr.state.pending_tools] == ids


def test_with_ids_and_names_avoids_used_ids() -> None:
    from plugin.chatbot.tool_loop_state import with_ids_and_names

    calls = [{"id": "call_0", "function": {"name": "doc_edit", "arguments": "{}"}}]
    out = with_ids_and_names(calls, used_ids=frozenset({"call_0"}))
    assert out[0]["id"] != "call_0"
    assert out[0]["id"].startswith("call_")
    assert calls[0]["id"] == "call_0"


def test_stream_done_length_marks_only_cut_last_tool_call() -> None:
    tool_calls = [
        {"id": "c1", "function": {"name": "apply_content", "arguments": '{"content": "ok"}'}},
        {"id": "c2", "function": {"name": "apply_content", "arguments": '{"target": "full_document", "content": "Clause 1'}},
    ]
    tr = next_state(
        create_base_state(),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None, "finish_reason": "length"},
        ),
    )
    assert tr.state.pending_tools[0].get("cut_off") is not True
    assert tr.state.pending_tools[1].get("cut_off") is True
    msg = next(e for e in tr.effects if isinstance(e, AddMessageEffect))
    assert msg.tool_calls is not None
    assert all("cut_off" not in tc for tc in msg.tool_calls)
    assert msg.tool_calls[0]["function"]["arguments"] == '{"content": "ok"}'
    assert msg.tool_calls[1]["function"]["arguments"] == "{}"
    assert tool_calls[1]["function"]["arguments"] == '{"target": "full_document", "content": "Clause 1'

    # First call spawns normally; second spawns with cut_off=True.
    tr1 = next_state(tr.state, create_event(EventKind.NEXT_TOOL))
    spawn1 = next(e for e in tr1.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn1.call_id == "c1"
    assert spawn1.cut_off is False

    tr_done1 = next_state(tr1.state, create_event(EventKind.TOOL_RESULT, call_id="c1", func_name="apply_content", result='{"status": "ok"}'))
    tr2 = next_state(tr_done1.state, create_event(EventKind.NEXT_TOOL))
    spawn2 = next(e for e in tr2.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn2.call_id == "c2"
    assert spawn2.cut_off is True


def test_stream_done_length_empty_arguments_is_cut_off() -> None:
    tool_calls = [{"id": "c1", "function": {"name": "apply_content", "arguments": ""}}]
    tr = next_state(
        create_base_state(),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None, "finish_reason": "length"},
        ),
    )
    assert tr.state.pending_tools[0].get("cut_off") is True
    tr_next = next_state(tr.state, create_event(EventKind.NEXT_TOOL))
    spawn = next(e for e in tr_next.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn.cut_off is True


def test_stream_done_content_filter_cut_tool_call_is_cut_off() -> None:
    tool_calls = [
        {"id": "c1", "function": {"name": "apply_content", "arguments": '{"target": "full_document", "content": "Clause 1'}},
    ]
    tr = next_state(
        create_base_state(),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None, "finish_reason": "content_filter"},
        ),
    )
    assert tr.state.pending_tools[0]["cut_off"] is True
    tr_next = next_state(tr.state, create_event(EventKind.NEXT_TOOL))
    spawn = next(e for e in tr_next.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn.cut_off is True


def test_stream_done_length_complete_arguments_still_run() -> None:
    for args in ('{"content": "done"}', {"content": "done"}):
        tool_calls = [{"id": "c1", "function": {"name": "apply_content", "arguments": args}}]
        tr = next_state(
            create_base_state(),
            create_event(
                EventKind.STREAM_DONE,
                response={"tool_calls": tool_calls, "content": None, "finish_reason": "length"},
            ),
        )
        assert tr.state.pending_tools[0].get("cut_off") is not True
        tr_next = next_state(tr.state, create_event(EventKind.NEXT_TOOL))
        spawn = next(e for e in tr_next.effects if isinstance(e, SpawnToolWorkerEffect))
        assert spawn.cut_off is False


def test_stream_done_tool_calls_broken_json_still_runs() -> None:
    tool_calls = [{"id": "c1", "function": {"name": "apply_content", "arguments": '{"content": "ok",}'}}]
    tr = next_state(
        create_base_state(),
        create_event(
            EventKind.STREAM_DONE,
            response={"tool_calls": tool_calls, "content": None, "finish_reason": "tool_calls"},
        ),
    )
    assert tr.state.pending_tools[0].get("cut_off") is not True
    tr_next = next_state(tr.state, create_event(EventKind.NEXT_TOOL))
    spawn = next(e for e in tr_next.effects if isinstance(e, SpawnToolWorkerEffect))
    assert spawn.cut_off is False


def test_ui_effect_kind_and_message_role_stringify_as_values() -> None:
    """LibreOffice 25.2 Python 3.10 has no enum.StrEnum; members stay plain strings."""
    assert not issubclass(UIEffectKind, StrEnum)
    assert not issubclass(MessageRole, StrEnum)
    assert isinstance(UIEffectKind.APPEND, str)
    assert isinstance(MessageRole.ASSISTANT, str)
    assert UIEffectKind.APPEND == "append"
    assert MessageRole.TOOL == "tool"
    assert str(UIEffectKind.APPEND) == "append"
    assert str(MessageRole.ASSISTANT) == "assistant"
    assert f"{UIEffectKind.STATUS}" == "status"
    assert f"{MessageRole.TOOL}" == "tool"
