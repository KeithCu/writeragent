import json
import queue
from unittest.mock import Mock, MagicMock, patch

import pytest

from plugin.framework.stream_batch import BatchingStreamQueue, StreamQueueKind
from plugin.chatbot.panel import SendButtonListener
from plugin.chatbot.tool_loop import ToolCallingMixin
from plugin.chatbot.send_state import SendButtonState, SendMode
from plugin.chatbot.sidebar_state import SidebarCompositeState
from plugin.chatbot.tool_loop_actions import (
    ToolLoopEffectInterpreter,
    current_turn,
    send_outcome_terminal_display,
)
from plugin.chatbot.tool_loop_state import ToolLoopState

class MockSession:
    def __init__(self):
        self.messages = []
        self.document_context = ""
        self.db = None
        self.session_id: str | None = None

    def set_system_context(self, base_prompt, doc_text=""):
        self.document_context = doc_text
        if not self.messages or self.messages[0]["role"] != "system":
            self.messages.insert(0, {"role": "system", "content": base_prompt})
        else:
            self.messages[0]["content"] = base_prompt

    def messages_for_request(self):
        return list(self.messages)

    def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None):
        msg = {"role": "assistant"}
        if content:
            msg["content"] = content
        if tool_calls:
            msg["tool_calls"] = tool_calls
        if reasoning_replay:
            msg.update(reasoning_replay)
        self.messages.append(msg)

    def add_tool_result(self, call_id, result):
        self.messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": result
        })

class FakePanel(ToolCallingMixin):
    """A minimal mock implementation of the Chatbot panel that uses ToolCallingMixin."""
    def __init__(self, ctx, session):
        self._tool_calling = self  # fake panel plays the composed ToolCallingMixin role
        self.ctx = ctx
        self.session = session
        self.sidebar_state = SidebarCompositeState(
            send=SendButtonState(
                SendMode.IDLE, False, False, False,
            ),
            tool_loop=None,
        )
        self.stop_requested = False
        self._stop_requested_fallback = False
        self._send_cancellation = None
        self._orphan_send_outcome = None
        self.audio_wav_path = None
        self.image_model_selector = Mock()
        self._append_response = Mock()
        self._set_status = Mock()
        self._restore_query_text = Mock()
        self.spawn_llm_worker = Mock()
        self.spawn_final_stream = Mock()
        self.get_document_model = Mock(return_value=None)
        self.rich_text_widget = None
        self.response_control = None
        self.status_control = None
        self.cached_doc_type = None
        self.cached_uno_services = None

    def rerender_rich_text_session(self) -> bool:
        return False

    def _run_rich_ui(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    _fail_send = SendButtonListener._fail_send


def setup_mock_panel():
    ctx = MagicMock()
    # Mock Toolkit for the UI dependency check inside _start_tool_calling_async()
    mock_toolkit = MagicMock()
    mock_sm = MagicMock()
    mock_sm.createInstanceWithContext.return_value = mock_toolkit
    ctx.getServiceManager = lambda: mock_sm

    session = MockSession()
    panel = FakePanel(ctx, session)
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    begin_send_turn(panel)
    return panel, session


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_stream_done_no_tools(mock_get_config, mock_drain_loop):
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    panel, session = setup_mock_panel()
    begin_send_turn(panel)

    results = []
    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        res = on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "Hello World", "tool_calls": []}))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is True

    # It should have updated the session and the UI
    assert len(session.messages) == 1
    assert session.messages[0] == {"role": "assistant", "content": "Hello World"}

    panel._append_response.assert_called_with("\n")
    panel._set_status.assert_called_with("Ready")


@patch("plugin.chatbot.tool_loop.run_stream_drain_loop")
@patch("plugin.chatbot.tool_loop.get_config")
def test_kickoff_uses_sm_state_round_num(mock_get_config, mock_drain_loop):
    """First LLM worker spawn takes round_num from ToolLoopState, not a host mirror."""
    panel, _session = setup_mock_panel()
    mock_drain_loop.side_effect = lambda *a, **k: k.get("on_drain_started") and k["on_drain_started"]()

    panel._start_tool_calling_async(Mock(), model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert panel.spawn_llm_worker.call_count >= 1
    # args: q, client, max_tokens, tools, round_num, …
    assert panel.spawn_llm_worker.call_args[0][4] == 0


@patch("plugin.chatbot.tool_loop.run_stream_drain_loop")
@patch("plugin.chatbot.tool_loop.get_config")
def test_control_state_on_sm_state(mock_get_config, mock_drain_loop):
    """After STREAM_DONE with tools, pending/round live on _sm_state."""
    panel, _session = setup_mock_panel()
    tool_calls = [
        {"id": "call_abc", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
    ]
    seen = {}

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "checking", "tool_calls": tool_calls}))
        seen["round_num"] = panel._sm_state.round_num
        seen["pending_tools"] = list(panel._sm_state.pending_tools)

    mock_drain_loop.side_effect = mock_drain_impl

    panel._start_tool_calling_async(Mock(), model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert seen["round_num"] == 0
    assert len(seen["pending_tools"]) == 1
    assert seen["pending_tools"][0]["id"] == "call_abc"


@patch("plugin.chatbot.tool_loop.run_stream_drain_loop")
@patch("plugin.chatbot.tool_loop.get_config")
def test_handle_stream_stopped_stores_partial_text(mock_get_config, mock_drain_loop):
    from plugin.chatbot.tool_loop_actions import begin_send_turn, note_stop_partial

    panel, session = setup_mock_panel()
    turn = begin_send_turn(panel)
    note_stop_partial(turn, {"content": "kept tokens", "tool_calls": None})

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, on_stopped=None, **kwargs):
        on_stopped()

    mock_drain_loop.side_effect = mock_drain_impl
    panel._start_tool_calling_async(Mock(), model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)
    assert session.messages[-2]["role"] == "assistant"
    assert session.messages[-2]["content"] == "kept tokens"
    assert session.messages[-1]["role"] == "assistant"
    assert "[Stopped by user]" in session.messages[-1]["content"]


def test_handle_stream_error_persists_banner():
    from plugin.chatbot.tool_loop import StreamErrorOutcome
    panel, session = setup_mock_panel()
    with patch("plugin.chatbot.tool_loop.try_native_audio_stt_fallback", return_value=StreamErrorOutcome.NOT_HANDLED), \
         patch("plugin.chatbot.tool_loop.get_config", return_value=False), \
         patch("plugin.chatbot.tool_loop.clear_pending_audio_wav"):
        result = panel._handle_stream_error({"message": "boom"})
    assert result is StreamErrorOutcome.END
    assert session.messages[-1]["content"] == "[API error: boom]"


@patch("plugin.chatbot.tool_loop.run_stream_drain_loop")
@patch("plugin.chatbot.tool_loop.get_config")
def test_handle_stream_stopped_sets_sm_state(mock_get_config, mock_drain_loop):
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    panel, _session = setup_mock_panel()
    begin_send_turn(panel)

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, on_stopped=None, **kwargs):
        on_stopped()
        assert panel._sm_state.is_stopped is True

    mock_drain_loop.side_effect = mock_drain_impl

    panel._start_tool_calling_async(Mock(), model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_stream_done_with_tools(mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    captured_q = None
    results = []
    tool_calls = [
        {"id": "call_abc", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
    ]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        nonlocal captured_q
        captured_q = q
        res = on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "Let me check.", "tool_calls": tool_calls}))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is False

    # Session should have the assistant message with tool calls
    assert len(session.messages) == 1
    assert session.messages[0]["content"] == "Let me check."
    assert session.messages[0]["tool_calls"] == tool_calls

    panel._append_response.assert_called_with("\n")

    # It should have enqueued NEXT_TOOL to dispatch the first tool
    assert not captured_q.empty()
    queued_item = captured_q.get()
    assert queued_item == (StreamQueueKind.NEXT_TOOL,)


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_stream_done_persisted_assistant_tool_calls_contain_no_parsed_args(mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()
    tool_calls = [
        {"id": "call_abc", "type": "function", "function": {"name": "get_weather", "arguments": '{"location": "Paris"}'}}
    ]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "Checking weather", "tool_calls": tool_calls}))

    mock_drain_loop.side_effect = mock_drain_impl
    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert len(session.messages) == 1
    persisted_msg = session.messages[0]
    assert persisted_msg["role"] == "assistant"
    persisted_tool_calls = persisted_msg.get("tool_calls")
    assert persisted_tool_calls is not None
    assert len(persisted_tool_calls) == 1
    # Persisted assistant tool_calls must contain no parsed_args key
    for tc in persisted_tool_calls:
        assert "parsed_args" not in tc
        func = tc.get("function", {})
        assert "parsed_args" not in func
    # The original tool_calls dict must not be mutated
    assert "parsed_args" not in tool_calls[0]
    assert "parsed_args" not in tool_calls[0]["function"]


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_next_tool_advances_round(mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    results = []
    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        res = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is False
    # When pending_tools is empty, it advances the round and spawns another worker
    panel._set_status.assert_called_with("Sending results to AI...")
    panel.spawn_llm_worker.assert_called()

@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
@patch('plugin.chatbot.tool_loop.update_activity_state')
def test_next_tool_executes_tool(mock_update_activity, mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    captured_q = None
    results = []
    tool_calls = [
        {"id": "call_abc", "type": "function", "function": {"name": "apply_content", "arguments": '{"content": "hi"}'}}
    ]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        nonlocal captured_q
        captured_q = q
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": None, "tool_calls": tool_calls}))

        item = q.get()
        assert item == (StreamQueueKind.NEXT_TOOL,)

        res = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res)
        # The drain is still inside this send, so the turn is alive and the
        # worker can enqueue. After _start returns, abort drops a late put.
        results.append(q.get(timeout=2))

    mock_drain_loop.side_effect = mock_drain_impl

    execute_tool_mock = Mock()
    execute_tool_mock.return_value = '{"success": true}'

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=execute_tool_mock, max_tool_rounds=10)

    assert results[0] is False

    panel._set_status.assert_called_with("Running: apply_content")
    panel._append_response.assert_called_with("[Running tool: apply_content...]\n")

    # The tool runs on a worker so the drain can keep pumping. The result
    # was taken while that drain was still inside the send.
    queued_item = results[1]
    execute_tool_mock.assert_called_once()

    assert queued_item[0] == StreamQueueKind.TOOL_DONE
    assert queued_item[1] == "call_abc"
    assert queued_item[2] == "apply_content"
    assert queued_item[4] == '{"success": true}'


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
@patch('plugin.chatbot.tool_loop.update_activity_state')
def test_multiple_tool_calls_ordering_and_ids(mock_update_activity, mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    captured_q = None
    results = []
    tool_calls = [
        {"id": "call_1", "type": "function", "function": {"name": "tool_one", "arguments": '{"arg": 1}'}},
        {"id": "call_2", "type": "function", "function": {"name": "tool_two", "arguments": '{"arg": 2}'}}
    ]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        nonlocal captured_q
        captured_q = q

        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "Calling tools", "tool_calls": tool_calls}))
        assert len(session.messages) == 1

        item = q.get()
        assert item == (StreamQueueKind.NEXT_TOOL,)

        res1 = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res1)

        tool_done_item1 = q.get()
        res2 = on_stream_done(tool_done_item1)
        results.append(res2)

        item = q.get()
        res3 = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res3)

        tool_done_item2 = q.get()
        res4 = on_stream_done(tool_done_item2)
        results.append(res4)

    mock_drain_loop.side_effect = mock_drain_impl

    execution_order = []
    def mock_execute_tool(name, args, doc, ctx, **kwargs):
        execution_order.append(name)
        return '{"result": "ok", "tool": "%s"}' % name

    execute_tool_mock = Mock(side_effect=mock_execute_tool)

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=execute_tool_mock, max_tool_rounds=10)

    assert len(results) == 4
    assert execution_order == ["tool_one", "tool_two"]

    # Verify it added tool result to session
    assert len(session.messages) == 3
    assert session.messages[1]["tool_call_id"] == "call_1"
    assert session.messages[2]["role"] == "tool"
    assert session.messages[2]["tool_call_id"] == "call_2"

@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
@patch('plugin.chatbot.tool_loop.update_activity_state')
def test_stop_requested_mid_round(mock_update_activity, mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    results = []
    tool_calls = [
        {"id": "call_1", "type": "function", "function": {"name": "apply_content", "arguments": '{"content": "hi"}'}}
    ]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": None, "tool_calls": tool_calls}))
        item = q.get()
        assert item == (StreamQueueKind.NEXT_TOOL,)

        # Kickoff already spawned the first worker. The stop must not spawn another.
        panel.spawn_llm_worker.reset_mock()
        panel.spawn_final_stream.reset_mock()
        panel.stop_requested = True
        res = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    execute_tool_mock = Mock()

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=execute_tool_mock, max_tool_rounds=10)

    assert results[0] is True

    # Stop skips the pending tool and does not start another model round.
    execute_tool_mock.assert_not_called()
    panel.spawn_llm_worker.assert_not_called()
    panel.spawn_final_stream.assert_not_called()


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
@patch('plugin.chatbot.tool_loop.update_activity_state')
def test_malformed_tool_calls_handling(mock_update_activity, mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    captured_q = None
    results = []
    tool_calls = [{
        "type": "function",
        "function": { "arguments": 'not-valid-json' }
    }]

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        nonlocal captured_q
        captured_q = q
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": None, "tool_calls": tool_calls}))
        q.get()
        res = on_stream_done((StreamQueueKind.NEXT_TOOL,))
        results.append(res)
        # Malformed calls still run on a worker. Take TOOL_DONE before
        # _start_tool_calling_async returns and abort drops later puts.
        results.append(q.get(timeout=2))

    mock_drain_loop.side_effect = mock_drain_impl

    executed_args = {}
    def mock_execute_tool(name, args, doc, ctx, **kwargs):
        executed_args['name'] = name
        executed_args['args'] = args
        return '{"result": "ok"}'

    execute_tool_mock = Mock(side_effect=mock_execute_tool)

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=execute_tool_mock, max_tool_rounds=10)

    assert results[0] is False

    tool_done_item = results[1]
    assert executed_args['name'] == 'unnamed_tool'
    assert executed_args['args'] == {}
    assert tool_done_item[0] == StreamQueueKind.TOOL_DONE
    assert isinstance(tool_done_item[1], str) and tool_done_item[1].startswith("call_")
    assert tool_done_item[2] == "unnamed_tool"
    assert tool_done_item[3] == "not-valid-json" # Should be the original string
    assert tool_done_item[4] == '{"result": "ok"}'


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
@patch('plugin.chatbot.tool_loop.update_activity_state')
def test_max_tool_rounds_exhausted(mock_update_activity, mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        tool_calls_1 = [{"id": "call_1", "type": "function", "function": {"name": "dummy", "arguments": "{}"}}]
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "step 1", "tool_calls": tool_calls_1}))
        q.get()  # next_tool
        on_stream_done((StreamQueueKind.NEXT_TOOL,))

        # Simulate tool execution result
        on_stream_done((StreamQueueKind.TOOL_DONE, "call_1", "dummy", "{}", '{"ok": true}', False))
        q.get()  # next_tool
        on_stream_done((StreamQueueKind.NEXT_TOOL,))

        # Round 1
        tool_calls_2 = [{"id": "call_2", "type": "function", "function": {"name": "dummy", "arguments": "{}"}}]
        on_stream_done((StreamQueueKind.STREAM_DONE, {"content": "step 2", "tool_calls": tool_calls_2}))
        q.get()  # next_tool
        on_stream_done((StreamQueueKind.NEXT_TOOL,))

        on_stream_done((StreamQueueKind.TOOL_DONE, "call_2", "dummy", "{}", '{"ok": true}', False))
        q.get()  # next_tool
        on_stream_done((StreamQueueKind.NEXT_TOOL,))

    mock_drain_loop.side_effect = mock_drain_impl
    execute_tool_mock = Mock()

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=execute_tool_mock, max_tool_rounds=2)

    panel.spawn_llm_worker.assert_called()
    panel.spawn_final_stream.assert_called()

@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_final_done_handling(mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    results = []
    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        res = on_stream_done((StreamQueueKind.FINAL_DONE, 'This is the final word.'))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is True # Return true means exit loop
    assert send_outcome_terminal_display(panel) == "Ready"
    assert len(session.messages) == 1
    assert session.messages[0]["content"] == "This is the final word."


@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_final_done_empty_content_shows_out_of_tool_rounds_message(mock_get_config, mock_drain_loop):
    from plugin.framework.i18n import _

    panel, session = setup_mock_panel()

    results = []
    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        res = on_stream_done((StreamQueueKind.FINAL_DONE, ''))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is True
    assert send_outcome_terminal_display(panel) == "Ready"
    expected = _("Reached the maximum number of tool rounds.")
    panel._append_response.assert_any_call(expected + "\n")
    assert len(session.messages) == 1
    assert session.messages[0]["content"] == expected

@patch('plugin.chatbot.tool_loop.run_stream_drain_loop')
@patch('plugin.chatbot.tool_loop.get_config')
def test_error_handling_in_loop(mock_get_config, mock_drain_loop):
    panel, session = setup_mock_panel()

    results = []
    exc = Exception("Network failure")

    def mock_drain_impl(q, toolkit, thinking_open, append_fn, on_stream_done=None, **kwargs):
        res = on_stream_done((StreamQueueKind.ERROR, exc))
        results.append(res)

    mock_drain_loop.side_effect = mock_drain_impl

    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert results[0] is True # Should exit loop


def test_refresh_active_tools_for_session(monkeypatch):
    """Patch plugin.app.get_tools without importing plugin.main."""
    fake_registry = MagicMock()
    fake_registry.get_schemas.return_value = [{"function": {"name": "fresh"}}]
    monkeypatch.setattr("plugin.app.get_tools", MagicMock(return_value=fake_registry))
    panel, session = setup_mock_panel()
    panel.cached_doc_type = "writer"
    panel.cached_uno_services = frozenset({"com.sun.star.text.TextDocument"})
    from plugin.chatbot.tool_loop_actions import begin_send_turn, current_turn

    turn = begin_send_turn(panel)
    turn.active_tools = [{"function": {"name": "stale"}}]

    panel.refresh_active_tools_for_session()

    fake_registry.get_schemas.assert_called_once_with(
        "openai",
        doc_type="writer",
        uno_services_supported=frozenset({"com.sun.star.text.TextDocument"}),
        ctx=panel.ctx,
        doc=None,
    )
    assert current_turn(panel).active_tools == [{"function": {"name": "fresh"}}]

from plugin.framework.config import get_config as _real_get_config


def _compaction_off_config(key):
    if key == "chat_compaction_enabled":
        return False
    return _real_get_config(key)


def _compaction_on_config(key):
    if key == "chat_compaction_enabled":
        return True
    return _real_get_config(key)


def _run_captured_llm_worker(spawn):
    """Spawn on the send thread, then run the body after the panel field moves."""
    import queue

    from plugin.chatbot.tool_loop_actions import current_turn
    from plugin.framework.send_cancellation import SendCancellation

    panel, _session = setup_mock_panel()
    turn = current_turn(panel)
    q = queue.Queue()
    turn.queue = q
    batched = BatchingStreamQueue(q, batch_interval=10)
    turn.batcher = batched
    old = SendCancellation()
    new = SendCancellation()
    panel._send_cancellation = old
    panel._stop_requested_fallback = False
    client = MagicMock()
    client.stopped.return_value = False
    seen = {}

    def during_stream(*_args, **kwargs):
        seen["scope"] = kwargs["cancel"]
        assert kwargs["cancel"] is old
        old.cancel()
        panel._send_cancellation = new
        panel._stop_requested_fallback = False
        client.stopped.return_value = False
        return {"content": "should-not-finish", "tool_calls": []}

    client.stream_request_with_tools.side_effect = during_stream
    client.stream_chat_response.side_effect = during_stream
    started = []

    def capture(func, *_args, **_kwargs):
        started.append(func)
        return MagicMock()

    with (
        patch("plugin.chatbot.tool_loop.run_in_background", side_effect=capture),
        patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_off_config),
    ):
        spawn(panel, batched, client)
        assert len(started) == 1
        started[0]()

    assert seen["scope"] is old
    assert old.is_cancelled()
    assert new.is_cancelled() is False
    item = q.get(timeout=1)
    assert item[0] == StreamQueueKind.STOPPED
    assert q.empty()
    batched.discard()


def test_llm_worker_keeps_spawn_scope_after_next_send():
    def spawn(panel, q, client):
        ToolCallingMixin.spawn_llm_worker(panel, q, client, 100, [], 0)

    _run_captured_llm_worker(spawn)


def test_final_stream_keeps_spawn_scope_after_next_send():
    def spawn(panel, q, client):
        ToolCallingMixin.spawn_final_stream(panel, q, client, 100)

    _run_captured_llm_worker(spawn)

def test_toolkit_none_starts_drain_and_first_worker():
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    panel, session = setup_mock_panel()
    begin_send_turn(panel)

    recorded_kwargs = {}
    def mock_drain(*args, **kwargs):
        recorded_kwargs.update(kwargs)
        if len(args) > 1:
            recorded_kwargs["toolkit"] = args[1]
        cb = kwargs.get("on_drain_started")
        if cb is not None:
            cb()

    with patch("plugin.chatbot.tool_loop.get_toolkit", return_value=None), \
         patch("plugin.chatbot.tool_loop.get_config", return_value=False), \
         patch("plugin.chatbot.tool_loop.run_stream_drain_loop", side_effect=mock_drain), \
         patch.object(panel, "spawn_llm_worker", MagicMock()) as mock_spawn:
        panel._start_tool_calling_async(Mock(), model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)

    assert recorded_kwargs.get("toolkit") is None
    mock_spawn.assert_called_once()
    assert not any(
        msg.get("role") == "assistant" and "Toolkit unavailable" in str(msg.get("content"))
        for msg in session.messages
    )


def _drain_items(q):
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    return items


def test_retry_status_restored_on_first_chunk():
    import queue
    from plugin.chatbot.tool_loop_actions import current_turn

    panel, _session = setup_mock_panel()
    turn = current_turn(panel)
    q = queue.Queue()
    turn.queue = q
    batched = BatchingStreamQueue(q, batch_interval=10)
    turn.batcher = batched
    client = MagicMock()
    client.stopped.return_value = False

    def fake_stream(*_args, **kwargs):
        kwargs["status_callback"]("Provider busy, retrying in 0.4s…")
        kwargs["append_callback"]("Hello")
        return {"content": "Hello", "tool_calls": []}

    client.stream_request_with_tools.side_effect = fake_stream
    started = []

    with (
        patch("plugin.chatbot.tool_loop.run_in_background", side_effect=lambda fn, **kw: started.append(fn)),
        patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_off_config),
    ):
        ToolCallingMixin.spawn_llm_worker(panel, batched, client, 100, [], 0)
        started[0]()
    batched.discard()

    items = _drain_items(q)
    assert [item[0] for item in items] == [
        StreamQueueKind.STATUS,
        StreamQueueKind.STATUS,
        StreamQueueKind.CHUNK,
        StreamQueueKind.STREAM_DONE,
    ]
    assert items[0] == (StreamQueueKind.STATUS, "Provider busy, retrying in 0.4s…")
    assert items[1] == (StreamQueueKind.STATUS, "Thinking...")
    assert items[2] == (StreamQueueKind.CHUNK, "Hello")


def test_retry_status_restored_on_first_chunk_final_stream():
    import queue
    from plugin.chatbot.tool_loop_actions import current_turn

    panel, _session = setup_mock_panel()
    turn = current_turn(panel)
    q = queue.Queue()
    turn.queue = q
    batched = BatchingStreamQueue(q, batch_interval=10)
    turn.batcher = batched
    client = MagicMock()
    client.stopped.return_value = False

    def fake_stream(messages, max_tokens, append_c, append_t, **kwargs):
        kwargs["status_callback"]("Provider busy, retrying in 0.4s…")
        append_c("World")

    client.stream_chat_response.side_effect = fake_stream
    started = []

    with (
        patch("plugin.chatbot.tool_loop.run_in_background", side_effect=lambda fn, **kw: started.append(fn)),
        patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_off_config),
    ):
        ToolCallingMixin.spawn_final_stream(panel, batched, client, 100)
        started[0]()
    batched.discard()

    items = _drain_items(q)
    assert [item[0] for item in items] == [
        StreamQueueKind.STATUS,
        StreamQueueKind.STATUS,
        StreamQueueKind.CHUNK,
        StreamQueueKind.FINAL_DONE,
    ]
    assert items[0] == (StreamQueueKind.STATUS, "Provider busy, retrying in 0.4s…")
    assert items[1] == (StreamQueueKind.STATUS, "Finishing...")
    assert items[2] == (StreamQueueKind.CHUNK, "World")
    assert client.stream_chat_response.call_args.kwargs["tool_choice"] == "none"


def test_spawn_final_stream_passes_active_tools_and_tool_choice_none():
    import queue

    panel, session = setup_mock_panel()
    q = queue.Queue()
    batched = BatchingStreamQueue(q, batch_interval=10)
    client = MagicMock()
    client.stopped.return_value = False
    tools = [{"type": "function", "function": {"name": "test_tool"}}]

    started = []
    with (
        patch("plugin.chatbot.tool_loop.run_in_background", side_effect=lambda fn, **kw: started.append(fn)),
        patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_off_config),
    ):
        ToolCallingMixin.spawn_final_stream(panel, batched, client, 100, tools=tools)
        started[0]()
    batched.discard()

    client.stream_chat_response.assert_called_once()
    assert client.stream_chat_response.call_args.kwargs["tools"] == tools
    assert client.stream_chat_response.call_args.kwargs["tool_choice"] == "none"
    client.stream_request_with_tools.assert_not_called()


def test_spawn_final_stream_force_compact_skips_prefix_and_forces_compact():
    """Overflow retry of the wrap-up stream must not add a second AI: or flash Finishing."""
    import queue
    from plugin.chatbot.compaction import CompactResult

    panel, _session = setup_mock_panel()
    q = queue.Queue()
    batched = BatchingStreamQueue(q, batch_interval=10)
    client = MagicMock()
    client.stopped.return_value = False
    client.config = {"api_key": "test-key"}

    started = []
    mock_compact = MagicMock(return_value=CompactResult(False, "below_threshold", 4, 4))

    class _Lane:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with (
        patch("plugin.chatbot.tool_loop.run_in_background", side_effect=lambda fn, **kw: started.append(fn)),
        patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_on_config),
        patch("plugin.chatbot.tool_loop.compact_session", mock_compact),
        patch("plugin.chatbot.tool_loop.resolve_context_window", return_value=8192),
        patch("plugin.chatbot.tool_loop.llm_request_lane", return_value=_Lane()),
    ):
        ToolCallingMixin.spawn_final_stream(panel, batched, client, 100, force_compact=True)
        panel._append_response.assert_not_called()
        assert not any(call.args and call.args[0] == "Finishing..." for call in panel._set_status.call_args_list)
        started[0]()
    batched.discard()

    mock_compact.assert_called_once()
    assert mock_compact.call_args.kwargs["force"] is True



def test_bind_spawn_without_live_turn_has_no_session():
    # current_turn can be None; _bind_spawn must still return usable callbacks.
    host = Mock()
    cancelled = Mock(is_cancelled=lambda: True)
    host._panel = Mock(_turn=None, _send_cancellation=cancelled)
    turn, session, bound_scope, emit, stopped_cb = ToolCallingMixin._bind_spawn(host, Mock())
    assert turn is None and session is None
    assert bound_scope is cancelled
    emit("x")  # no live turn: put_for_turn drops the item instead of raising
    assert stopped_cb() is True


def test_chunk_callbacks_post_resume_status_after_retry():
    import queue
    from plugin.chatbot.tool_loop import _chunk_callbacks

    raw_q = queue.Queue()
    batched = BatchingStreamQueue(raw_q, batch_interval=10)
    status_cb, content_cb, _thinking_cb = _chunk_callbacks(None, batched, batched.put, "Thinking...")
    status_cb("Retrying...")
    content_cb("hi")
    content_cb("there")
    batched.flush()
    batched.discard()
    emitted = []
    while not raw_q.empty():
        emitted.append(raw_q.get_nowait())
    assert emitted == [
        (StreamQueueKind.STATUS, "Retrying..."),
        (StreamQueueKind.STATUS, "Thinking..."),
        (StreamQueueKind.CHUNK, "hithere"),
    ]


def test_compact_bound_session_tolerates_missing_turn():
    from plugin.chatbot.tool_loop import _compact_bound_session

    result = Mock(reason="ok", tokens_before=1, tokens_after=1)
    with patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_on_config), \
         patch("plugin.chatbot.tool_loop.resolve_context_window", return_value=1000), \
         patch("plugin.chatbot.tool_loop.compact_session", return_value=result):
        assert _compact_bound_session(Mock(), Mock(), None, tools=None, max_tokens=None, cancel=None, force=False, status_cb=Mock()) is True


def test_compact_bound_session_disabled_skips_compact():
    from plugin.chatbot.tool_loop import _compact_bound_session

    with patch("plugin.chatbot.tool_loop.get_config", side_effect=_compaction_off_config), \
         patch("plugin.chatbot.tool_loop.compact_session") as mock_compact:
        assert _compact_bound_session(Mock(), Mock(), None, tools=None, max_tokens=None, cancel=None, force=True, status_cb=Mock()) is True
        mock_compact.assert_not_called()


def test_tool_loop_lane_status_callback_queues_status() -> None:
    import queue
    from contextlib import contextmanager
    from types import SimpleNamespace
    from typing import Any

    from plugin.chatbot.tool_loop_actions import TurnController, put_for_turn
    from tests.framework.lane_probe import assert_lane_callback_safe

    turn = TurnController(SimpleNamespace(messages=[]))
    turn.queue = queue.Queue()
    turn.batcher = None

    def emit(item: Any) -> bool:
        return put_for_turn(turn, item)

    bound = (turn, SimpleNamespace(messages=[]), None, emit, lambda: False)

    captured: dict[str, Any] = {}

    @contextmanager
    def fake_llm_request_lane(*, status_callback: Any = None, resume_status: Any = None, **kwargs: Any) -> Any:
        captured["status_callback"] = status_callback
        captured["resume_status"] = resume_status
        yield

    raw_q = queue.Queue()
    batched = BatchingStreamQueue(raw_q, batch_interval=10.0)
    try:
        with (
            patch("plugin.chatbot.tool_loop.llm_request_lane", fake_llm_request_lane),
            patch("plugin.chatbot.tool_loop.get_config", return_value=False),
        ):
            ToolCallingMixin()._run_stream_worker(
                bound,
                batched=batched,
                client=MagicMock(),
                max_tokens=1000,
                resume_status="Thinking...",
                stream_call=lambda session, content_cb, thinking_cb, status_cb, bound_scope: "ok",
                done_kind=StreamQueueKind.STREAM_DONE,
                error_log_msg="x",
                strip_round_0_image=False,
            )
    finally:
        batched.discard()

    assert captured["resume_status"] == "Thinking..."
    assert callable(captured["status_callback"])
    assert_lane_callback_safe(captured["status_callback"], "lane-probe")
    queued_items = list(turn.queue.queue)
    assert (StreamQueueKind.STATUS, "lane-probe") in queued_items


@pytest.mark.parametrize(
    ("func_name", "func_args_str", "expect_refresh"),
    [
        ("web_research", '{"query": "x"}', False),
        ("delegate_to_subagent", '{"domain": "web_research", "task": "x"}', False),
        ("delegate_to_subagent", '{"domain": "document_research", "task": "x"}', False),
        ("delegate_to_subagent", '{"domain": "tables", "task": "x"}', True),
        ("apply_content", '{"content": "hi", "target": "end"}', True),
    ],
)
def test_tool_done_refreshes_document_context_only_for_mutating_calls(
    func_name: str,
    func_args_str: str,
    expect_refresh: bool,
) -> None:
    from plugin.chatbot.tool_loop_state import ToolLoopState, UpdateDocumentContextEffect, next_state
    from plugin.chatbot.web_research import WebResearchTool
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.doc.specialized_base import DelegateToSubagent

    tools_map = {
        "web_research": WebResearchTool(),
        "delegate_to_subagent": DelegateToSubagent(),
        "apply_content": ApplyDocumentContent(),
    }
    registry_stub = MagicMock()
    registry_stub.get.side_effect = tools_map.get

    panel, _session = setup_mock_panel()
    item = (StreamQueueKind.TOOL_DONE, "c1", func_name, func_args_str, '{"status": "ok"}')
    with patch("plugin.app.get_tools", return_value=registry_stub):
        event = ToolCallingMixin._create_event_from_stream_item(panel, item)

    assert event is not None
    state = ToolLoopState(round_num=0, pending_tools=[], max_rounds=5)
    tr = next_state(state, event)

    assert any(isinstance(e, UpdateDocumentContextEffect) for e in tr.effects) is expect_refresh


def test_apply_failed_refresh_queues_no_next_tool() -> None:
    """When UpdateDocumentContextEffect returns True, _apply stops before TriggerNextToolEffect."""
    import queue

    from plugin.chatbot.tool_loop_actions import ToolLoopEffectInterpreter, begin_send_turn
    from plugin.chatbot.tool_loop_state import EventKind, ToolLoopEvent, ToolLoopState

    panel, _session = setup_mock_panel()
    panel.get_document_model = MagicMock(return_value=None)
    turn = begin_send_turn(panel)
    raw_q: queue.Queue = queue.Queue()
    turn.queue = raw_q
    turn.batcher = None
    panel._tool_loop_interpreter = ToolLoopEffectInterpreter(panel)
    panel._sm_state = ToolLoopState(round_num=0, pending_tools=[], max_rounds=5)

    event = ToolLoopEvent(
        kind=EventKind.TOOL_RESULT,
        data={
            "call_id": "c1",
            "func_name": "apply_content",
            "func_args_str": "{}",
            "func_args": {},
            "result": '{"status": "ok"}',
            "result_data": {"status": "ok"},
            "mutates_document": True,
        },
    )

    assert panel._apply(event) is True
    assert list(raw_q.queue) == []


def test_spawn_llm_worker_uses_bound_session_not_panel_session() -> None:
    """spawn_llm_worker tolerates panel.session is None by logging the turn's bound session."""
    from plugin.chatbot.tool_loop_actions import TurnController

    panel, bound_session = setup_mock_panel()
    bound_session.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    panel._turn = TurnController(bound_session)
    panel.session = None

    with patch("plugin.chatbot.tool_loop.run_in_background") as mock_bg:
        ToolCallingMixin.spawn_llm_worker(panel, MagicMock(), MagicMock(), 128, [], round_num=0)
        assert mock_bg.call_count == 1
        # Also tolerate a turn whose bound session is None.
        panel._turn = TurnController(None)
        ToolCallingMixin.spawn_llm_worker(panel, MagicMock(), MagicMock(), 128, [], round_num=1)
        assert mock_bg.call_count == 2


def test_tool_loop_translates_status_and_notice_strings(monkeypatch):
    monkeypatch.setattr("plugin.chatbot.tool_loop._", lambda s: f"T:{s}")
    monkeypatch.setattr("plugin.framework.i18n._", lambda s: f"T:{s}")
    panel, session = setup_mock_panel()
    panel.model_selector = None
    session.refresh_document_context = MagicMock()
    session.document_context = ""
    session.add_user_message = MagicMock()
    mixin = ToolCallingMixin()
    mixin._panel = panel
    mixin._start_tool_calling_async = MagicMock()

    fake_config = {
        "max_tokens": 100,
        "chat_max_tool_rounds": 3,
        "model": "gpt-4",
    }
    fake_client = MagicMock()
    fake_client.endpoint.return_value = "https://example.invalid"

    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=fake_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop._ensure_llm_client", return_value=fake_client),
        patch("plugin.chatbot.tool_loop.model_fetcher.has_native_vision", return_value=False),
    ):
        mixin._do_send_chat_with_tools("hi", MagicMock(), "calc")

    panel._set_status.assert_any_call("T:Reading document...")
    panel._set_status.assert_any_call("T:Connecting to AI (tools=True)...")

    session.refresh_document_context.side_effect = RuntimeError("disk err")
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=fake_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop._ensure_llm_client", return_value=fake_client),
        patch("plugin.chatbot.tool_loop.is_disposal", return_value=False),
    ):
        mixin._do_send_chat_with_tools("hi", MagicMock(), "calc")

    panel._append_response.assert_any_call("\nT:[Error reading document: disk err]\n")
    panel._set_status.assert_any_call("T:Error")

    with (
        patch("plugin.chatbot.tool_loop.run_in_background") as mock_bg,
        patch.object(ToolCallingMixin, "_run_stream_worker") as mock_worker,
    ):
        mixin.spawn_final_stream(MagicMock(), fake_client, 100)
        panel._set_status.assert_any_call("T:Finishing...")
        mock_bg.call_args.args[0]()
        assert mock_worker.call_args.kwargs["resume_status"] == "T:Finishing..."


def test_spawn_llm_worker_translates_thinking_status(monkeypatch) -> None:
    from plugin.chatbot.tool_loop_actions import TurnController

    monkeypatch.setattr("plugin.chatbot.tool_loop._", lambda s: f"T:{s}")
    panel, bound_session = setup_mock_panel()
    bound_session.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    panel._turn = TurnController(bound_session)

    with patch("plugin.chatbot.tool_loop.run_in_background"):
        ToolCallingMixin.spawn_llm_worker(panel, MagicMock(), MagicMock(), 128, [], round_num=1)

    panel._set_status.assert_called_with("T:Thinking (round 2)...")


def test_stream_done_classifies_concurrent_ok() -> None:
    panel, _session = setup_mock_panel()
    item = (
        StreamQueueKind.STREAM_DONE,
        {
            "content": "",
            "tool_calls": [
                {"id": "c1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "a"}'}},
                {"id": "c2", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "b"}'}},
                {"id": "c3", "function": {"name": "apply_content", "arguments": '{"content": "x"}'}},
            ],
        },
    )
    event = ToolCallingMixin._create_event_from_stream_item(panel, item)
    assert event is not None and event.data is not None
    assert event.data["concurrent_ok"] == [True, True, False]


def _setup_concurrent_loop(execute_fn=None, *, group_cap: int = 1):
    panel, session = setup_mock_panel()
    turn = current_turn(panel)
    assert turn is not None
    q: queue.Queue = queue.Queue()
    turn.queue = q
    turn.batcher = None
    turn.active_execute_tool_fn = execute_fn or (
        lambda name, args, *_a, **_k: json.dumps({"status": "ok", "task": args.get("task")})
    )
    panel._tool_loop_interpreter = ToolLoopEffectInterpreter(panel)
    panel._sm_state = ToolLoopState(
        round_num=0,
        pending_tools=[],
        max_rounds=5,
        async_tools=frozenset({"delegate_to_subagent"}),
        group_cap=group_cap,
    )
    return panel, session, turn, q


def test_concurrent_web_researches_overlap_and_append_in_arrival_order() -> None:
    panel, session, _turn, q = _setup_concurrent_loop()
    started: list = []

    def capture(func, *args, **kwargs):
        started.append(func)
        return Mock()

    stream_done = (
        StreamQueueKind.STREAM_DONE,
        {
            "content": "",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "first"}'}},
                {"id": "call_2", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "second"}'}},
            ],
        },
    )
    with (
        patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=capture),
        patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://api.openai.com/v1"),
        patch("plugin.chatbot.tool_loop.research_group_cap", return_value=2),
    ):
        assert panel._handle_stream_completion(stream_done) is False
        next_item = q.get_nowait()
        assert next_item == (StreamQueueKind.NEXT_TOOL,)
        assert panel._handle_stream_completion(next_item) is False

    # Both workers were spawned before either executed.
    assert len(started) == 2

    # Run second worker first and feed its TOOL_DONE: no NEXT_TOOL queued yet.
    started[1]()
    done_2 = q.get_nowait()
    assert done_2[0] == StreamQueueKind.TOOL_DONE
    assert done_2[1] == "call_2"
    assert panel._handle_stream_completion(done_2) is False
    assert q.empty()

    # Run first worker and feed its TOOL_DONE: NEXT_TOOL is now queued.
    started[0]()
    done_1 = q.get_nowait()
    assert done_1[0] == StreamQueueKind.TOOL_DONE
    assert done_1[1] == "call_1"
    assert panel._handle_stream_completion(done_1) is False
    assert q.get_nowait() == (StreamQueueKind.NEXT_TOOL,)

    # History has the assistant row followed by tool rows in arrival order.
    assert session.messages[0]["role"] == "assistant"
    tool_rows = [m for m in session.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_rows] == ["call_2", "call_1"]


def test_next_tool_caps_group_when_approval_enabled_after_reply() -> None:
    panel, _session, _turn, q = _setup_concurrent_loop(group_cap=2)
    started: list = []
    cfg: dict[str, object] = {
        "chatbot.prompt_for_web_research": False,
        "chatbot.deep_research_concurrency": 2,
    }
    stream_done = (
        StreamQueueKind.STREAM_DONE,
        {
            "content": "",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "first"}'}},
                {"id": "call_2", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "second"}'}},
            ],
        },
    )
    with (
        patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=lambda fn, *_a, **_k: started.append(fn) or Mock()),
        patch("plugin.chatbot.tool_loop_actions.get_config", side_effect=cfg.__getitem__),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://api.openai.com/v1"),
    ):
        assert panel._handle_stream_completion(stream_done) is False
        next_item = q.get_nowait()
        assert next_item == (StreamQueueKind.NEXT_TOOL,)
        cfg["chatbot.prompt_for_web_research"] = True
        assert panel._handle_stream_completion(next_item) is False

    assert len(started) == 1


def test_next_tool_caps_group_when_endpoint_switched_to_local() -> None:
    panel, _session, _turn, q = _setup_concurrent_loop(group_cap=2)
    started: list = []
    cfg: dict[str, object] = {
        "chatbot.prompt_for_web_research": False,
        "chatbot.deep_research_concurrency": 2,
    }
    endpoint = ["https://api.openai.com/v1"]
    stream_done = (
        StreamQueueKind.STREAM_DONE,
        {
            "content": "",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "first"}'}},
                {"id": "call_2", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "second"}'}},
            ],
        },
    )
    with (
        patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=lambda fn, *_a, **_k: started.append(fn) or Mock()),
        patch("plugin.chatbot.tool_loop_actions.get_config", side_effect=cfg.__getitem__),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", side_effect=lambda: endpoint[0]),
    ):
        assert panel._handle_stream_completion(stream_done) is False
        next_item = q.get_nowait()
        assert next_item == (StreamQueueKind.NEXT_TOOL,)
        endpoint[0] = "http://127.0.0.1:8080/v1"
        assert panel._handle_stream_completion(next_item) is False

    assert len(started) == 1


def test_next_tool_caps_group_after_mcp_call_sets_approval() -> None:
    panel, _session, turn, q = _setup_concurrent_loop(group_cap=2)

    def execute_fn(_name, args, *_a, **_k):
        if args.get("domain") == "mcp":
            turn.external_mcp_result_seen = True
        return json.dumps({"status": "ok"})

    turn.active_execute_tool_fn = execute_fn
    started: list = []
    cfg: dict[str, object] = {
        "chatbot.prompt_for_web_research": False,
        "chatbot.deep_research_concurrency": 2,
    }
    stream_done = (
        StreamQueueKind.STREAM_DONE,
        {
            "content": "",
            "tool_calls": [
                {"id": "call_mcp", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "mcp", "task": "fetch"}'}},
                {"id": "call_1", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "first"}'}},
                {"id": "call_2", "function": {"name": "delegate_to_subagent", "arguments": '{"domain": "web_research", "task": "second"}'}},
            ],
        },
    )
    with (
        patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=lambda fn, *_a, **_k: started.append(fn) or Mock()),
        patch("plugin.chatbot.tool_loop_actions.get_config", side_effect=cfg.__getitem__),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://api.openai.com/v1"),
    ):
        assert panel._handle_stream_completion(stream_done) is False
        assert panel._handle_stream_completion(q.get_nowait()) is False
        assert len(started) == 1

        # Running the mcp delegation marks external_mcp_result_seen before TOOL_DONE.
        started.pop()()
        mcp_done = q.get_nowait()
        assert mcp_done[0] == StreamQueueKind.TOOL_DONE
        assert panel._handle_stream_completion(mcp_done) is False

        next_item = q.get_nowait()
        assert next_item == (StreamQueueKind.NEXT_TOOL,)
        assert panel._handle_stream_completion(next_item) is False

    assert len(started) == 1


def test_do_send_chat_with_tools_marks_untitled_doc_modified():
    panel, session = setup_mock_panel()
    panel.model_selector = None
    session.session_id = "doc-chat-1"
    session.refresh_document_context = MagicMock()
    session.document_context = ""
    session.add_user_message = MagicMock()
    mixin = ToolCallingMixin()
    mixin._panel = panel
    mixin._start_tool_calling_async = MagicMock()

    fake_config = {
        "max_tokens": 100,
        "chat_max_tool_rounds": 3,
        "model": "gpt-4",
    }
    fake_client = MagicMock()
    fake_client.endpoint.return_value = "https://example.invalid"

    untitled = MagicMock()
    untitled.getURL.return_value = ""
    untitled.isModified.return_value = False
    saved = MagicMock()
    saved.getURL.return_value = "file:///tmp/existing.odt"
    saved.isModified.return_value = False

    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=fake_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop._ensure_llm_client", return_value=fake_client),
        patch("plugin.chatbot.tool_loop.model_fetcher.has_native_vision", return_value=False),
    ):
        mixin._do_send_chat_with_tools("hi", untitled, "writer")
        mixin._do_send_chat_with_tools("hi", saved, "writer")

    untitled.setModified.assert_called_once_with(True)
    saved.setModified.assert_not_called()


def test_ensure_llm_client_isolates_consecutive_sends_after_stop() -> None:
    """Stop + immediate send 2 must isolate transport, config, and cancellation scope."""
    from plugin.chatbot.tool_loop import _ensure_llm_client
    from plugin.framework.send_cancellation import SendCancellation, send_scope

    panel, _session = setup_mock_panel()
    scope1 = SendCancellation()
    scope2 = SendCancellation()
    config1 = {"endpoint": "https://api.openai.com/v1", "model": "gpt-4o", "api_key": "sk-send-1"}
    config2 = {"endpoint": "https://api.openai.com/v1", "model": "gpt-4o-mini"}

    with send_scope(scope1):
        client1 = _ensure_llm_client(panel, config1)

    scope1.cancel()
    assert client1.stopped() is True

    with send_scope(scope2):
        client2 = _ensure_llm_client(panel, config2)

    assert client1 is not client2
    assert client1._transport is not client2._transport
    assert client1.config is config1
    assert client1.config["api_key"] == "sk-send-1"
    assert client2.config is config2
    assert client1.stopped() is True
    assert client2.stopped() is False

    # Unwinding worker 1 closing client1's connection must not touch client2's live socket.
    conn2 = MagicMock()
    client2._transport._persistent_conn = conn2
    client1.close_connection()
    conn2.close.assert_not_called()
    assert client2._transport._persistent_conn is conn2

    scope2.cancel()
    assert client2.stopped() is True


def test_ensure_llm_client_carries_anthropic_message_ids_snapshot() -> None:
    """Fresh per-send clients keep Anthropic diagnostics continuity without sharing a dict."""
    from plugin.chatbot.tool_loop import _ensure_llm_client

    panel, _session = setup_mock_panel()
    cfg = {
        "provider": "anthropic",
        "endpoint": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
        "api_key": "sk-ant-1",
    }

    client1 = _ensure_llm_client(panel, dict(cfg))
    client1.remember_anthropic_message_id("sess-1", "msg_turn1")

    client2 = _ensure_llm_client(panel, dict(cfg))
    assert client2 is not client1
    assert client2.anthropic_previous_message_id("sess-1") == "msg_turn1"

    client2.remember_anthropic_message_id("sess-1", "msg_turn2")
    client1.remember_anthropic_message_id("sess-1", "msg_late_from_send1")
    assert client2.anthropic_previous_message_id("sess-1") == "msg_turn2"


@patch("plugin.chatbot.tool_loop.run_stream_drain_loop")
@patch("plugin.chatbot.tool_loop.get_config")
def test_start_tool_calling_async_closes_client_connection_when_drain_ends(mock_get_config, mock_drain_loop) -> None:
    """Ending a send's drain closes that send's keep-alive connection."""
    panel, _session = setup_mock_panel()
    mock_drain_loop.side_effect = lambda q, toolkit, out, append_fn, on_stream_done=None, **kw: on_stream_done(
        (StreamQueueKind.STREAM_DONE, {"content": "Done", "tool_calls": []})
    )
    client = Mock()
    panel._start_tool_calling_async(client, model="mock-model", max_tokens=100, execute_tool_fn=Mock(), max_tool_rounds=10)
    client.close_connection.assert_called_once_with()


def test_spawn_llm_worker_passes_panel_owner_and_control() -> None:
    import plugin.framework.logging as logging_mod

    panel_a, _ = setup_mock_panel()
    panel_a.status_control = Mock(name="status_a")
    panel_b, _ = setup_mock_panel()
    panel_b.status_control = Mock(name="status_b")
    shared = logging_mod._shared()
    try:
        logging_mod.set_waiting_for_user(True, owner=id(panel_b))
        with patch("plugin.chatbot.tool_loop.run_in_background"):
            ToolCallingMixin.spawn_llm_worker(panel_a, MagicMock(), MagicMock(), 128, [], round_num=0)
        act = shared["activity"]
        assert act["owner"] == id(panel_a)
        assert act["status_control"] is panel_a.status_control
        assert id(panel_b) in act["waiting_for_user"]
    finally:
        logging_mod.set_waiting_for_user(False, owner=id(panel_b))
        logging_mod.update_activity_state("")
