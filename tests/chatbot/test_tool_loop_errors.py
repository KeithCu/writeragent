import dataclasses
import pytest
import json
from contextlib import ExitStack, contextmanager
import queue
from typing import Any
from unittest.mock import MagicMock, patch

from plugin.framework.stream_batch import BatchingStreamQueue, StreamQueueKind
from plugin.chatbot.chat_session import ChatSession
from plugin.chatbot.compaction import messages_for_llm
from plugin.chatbot.tool_loop_actions import (
    assign_send_outcome,
    begin_send_turn,
    build_tool_execute_fn,
    current_turn,
    send_outcome_is_error,
    send_outcome_terminal_display,
    take_stop_partial,
)
from plugin.framework.errors import NetworkError, format_error_payload
from plugin.chatbot.panel import SendButtonListener
from plugin.chatbot.tool_loop import (
    StreamErrorOutcome,
    SttFallbackResult,
    ToolCallingMixin,
    finish_native_audio_stt_fallback,
    stream_error_keeps_drain,
)
from plugin.chatbot.tool_loop_state import ToolLoopState
from plugin.chatbot.send_state import SendButtonState, SendMode
from plugin.chatbot.sidebar_state import SidebarCompositeState
from plugin.tests.testing_utils import DisposedException

class MockSession:
    def __init__(self):
        self.messages = [{"role": "system", "content": "test"}]
        self.document_context = ""
        self.db = None
        self.session_id: str | None = None
        self.compaction = None
        self.refresh_calls: list[tuple[Any, Any, Any]] = []

    def set_system_context(self, base_prompt, doc_text=""):
        self.document_context = doc_text
        self.messages[0]["content"] = base_prompt

    def messages_for_request(self):
        return list(self.messages)

    def refresh_document_context(self, model, ctx, selection=None):
        self.refresh_calls.append((model, ctx, selection))
        self.set_system_context("base", "doc text")

    def add_user_message(self, text):
        self.messages.append({"role": "user", "content": text})

    def save_last_user_content(self, content):
        pass

    def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None):
        pass

class MockDummyToolCallingClass(ToolCallingMixin):
    def __init__(self):
        self._tool_calling = self  # fake panel plays the composed ToolCallingMixin role
        self.ctx = MagicMock()
        self.session = MockSession()
        self.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, False),
            tool_loop=None,
        )
        self.model_selector = None
        self.image_model_selector = None
        self.client = None
        self.audio_wav_path = None
        self.stop_requested = False
        self._send_cancellation = None
        self.get_document_model = MagicMock(return_value=None)
        self.responses = []
        self.statuses = []
        self.restored_queries = []
        self._orphan_send_outcome = None
        self.rich_text_widget = None
        self.response_control = None
        self.status_control = None
        self.cached_doc_type = None
        self.cached_uno_services = None


    def _append_response(self, text, is_thinking=False, role="assistant"):
        self.responses.append(text)

    def _set_status(self, text):
        self.statuses.append(text)

    def _restore_query_text(self, text):
        self.restored_queries.append(text)

    _fail_send = SendButtonListener._fail_send

    def rerender_rich_text_session(self) -> bool:
        return False

    def _run_rich_ui(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

@pytest.fixture
def mock_get_tools(monkeypatch):
    with patch("plugin.app.get_tools", create=True) as mock_gt:
        registry = MagicMock()
        mock_gt.return_value = registry
        yield registry

@pytest.fixture
def test_instance():
    instance = MockDummyToolCallingClass()

    # Mock some configs used in the main logic to avoid full system dependency
    with patch("plugin.chatbot.tool_loop.get_config") as mock_get_config, \
         patch("plugin.chatbot.tool_loop.get_api_config") as mock_get_api_config, \
         patch("plugin.chatbot.tool_loop.validate_api_config") as mock_validate_api_config:

        mock_get_config.side_effect = lambda key: 10 if "tokens" in key or "context" in key else "test"
        mock_get_api_config.return_value = {"endpoint": "http://localhost:11434", "chat_max_tool_rounds": 1}
        mock_validate_api_config.return_value = (True, "")

        turn = begin_send_turn(instance)
        turn.model = MagicMock()
        yield instance

def test_tool_execution_error_handling(test_instance, mock_get_tools):
    # Setup mock to simulate a tool returning error dicts when execute is called
    registry = mock_get_tools
    registry.get_schemas.return_value = [{"name": "test_tool"}]
    execute_fn = build_tool_execute_fn(test_instance, "writer")

    err_payload = {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "Specific tool error"}
    registry.execute.return_value = err_payload

    res = execute_fn("test_tool", {"arg": "val"}, None, test_instance.ctx)

    assert json.loads(res) == err_payload

def test_document_context_error_handling(test_instance, mock_get_tools):
    """Send fails closed when refreshing the live document snapshot fails.

    tool_loop calls ChatSession.refresh_document_context (it does not import
    get_document_context_for_chat). UnoObjectError and other failures both
    set the terminal status; disposal is reported as closed, anything else
    as a document-context error.
    """
    from plugin.framework.errors import UnoObjectError

    mock_get_tools.get_schemas.return_value = [{"name": "test_tool"}]

    with patch.object(test_instance.session, "refresh_document_context") as mock_refresh:
        mock_refresh.side_effect = UnoObjectError("Document dead")

        test_instance._do_send_chat_with_tools("test", "test_model", "writer")

        assert send_outcome_terminal_display(test_instance) == "Error"
        assert any("[Document closed or unavailable.]" in r for r in test_instance.responses)

        test_instance.responses.clear()
        assign_send_outcome(test_instance, None)
        mock_refresh.side_effect = RuntimeError("Something bad")

        test_instance._do_send_chat_with_tools("test", "test_model", "writer")

        assert send_outcome_terminal_display(test_instance) == "Error"
        assert any("[Error reading document: Something bad]" in r for r in test_instance.responses)

        class MockRuntimeException(Exception):
            pass
        MockRuntimeException.__name__ = "RuntimeException"

        class LiveDoc:
            def getImplementationName(self):
                return "SwXTextDocument"

        class DeadDoc:
            def getImplementationName(self):
                raise DisposedException("doc gone")

        # RuntimeException against live doc -> reading-error, not closed
        test_instance.responses.clear()
        assign_send_outcome(test_instance, None)
        mock_refresh.side_effect = MockRuntimeException("bridge broke")
        test_instance._do_send_chat_with_tools("test", LiveDoc(), "writer")

        assert send_outcome_terminal_display(test_instance) == "Error"
        assert any("[Error reading document: bridge broke]" in r for r in test_instance.responses)
        assert not any("[Document closed or unavailable.]" in r for r in test_instance.responses)

        # RuntimeException against dead doc is still a reading error; only DisposedException means closed
        test_instance.responses.clear()
        assign_send_outcome(test_instance, None)
        mock_refresh.side_effect = MockRuntimeException("bridge broke")
        test_instance._do_send_chat_with_tools("test", DeadDoc(), "writer")

        assert send_outcome_terminal_display(test_instance) == "Error"
        assert any("[Error reading document: bridge broke]" in r for r in test_instance.responses)

def test_audio_handling_error(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.return_value = [{"name": "test_tool"}]
    test_instance._start_tool_calling_async = MagicMock()

    with patch("plugin.chatbot.tool_loop.agent_log"):

        begin_send_turn(test_instance)
        test_instance.audio_wav_path = "/fake/path/audio.wav"

        # Override open to throw IOError
        with patch("builtins.open", side_effect=IOError("Disk full")):
            test_instance._do_send_chat_with_tools("test", "test_model", "writer")

            # The error shouldn't crash the loop
            assert test_instance.audio_wav_path is None
            assert any("test" in r for r in test_instance.responses)
            assert not send_outcome_is_error(test_instance) # Should not terminate on audio error
            assert test_instance._start_tool_calling_async.call_count == 1

        begin_send_turn(test_instance)
        test_instance.audio_wav_path = "/fake/path/audio.wav"
        with patch("builtins.open", side_effect=TypeError("Bad arguments")):
            test_instance._do_send_chat_with_tools("test", "test_model", "writer")

            # The error shouldn't crash the loop
            assert test_instance.audio_wav_path is None
            assert any("test" in r for r in test_instance.responses)
            assert not send_outcome_is_error(test_instance)
            assert test_instance._start_tool_calling_async.call_count == 2


def test_stream_error_stt_fallback_does_not_reenter_send(test_instance):
    import dataclasses

    test_instance.audio_wav_path = "/fake/path/audio.wav"
    live = current_turn(test_instance)
    live.active_query_text = "hello"
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    live.model = MagicMock()
    test_instance.session.messages.append({"role": "user", "content": [{"type": "input_audio"}]})
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )
    test_instance.spawn_llm_worker = MagicMock()
    test_instance._do_send_chat_with_tools = MagicMock()
    test_instance._start_tool_calling_async = MagicMock()
    test_instance._voice = MagicMock()
    test_instance._voice.start_stt_worker = MagicMock(return_value=True)

    with (
        patch("plugin.chatbot.tool_loop.get_text_model", return_value="chat-model"),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://example"),
        patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
        patch("plugin.chatbot.tool_loop.set_native_audio_support") as mock_cache,
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
    ):
        recovered = test_instance._handle_stream_error("unsupported modality: audio")

    assert recovered is StreamErrorOutcome.SPAWNED
    test_instance._voice.start_stt_worker.assert_called_once()
    wav_arg, model_arg, deliver_cb = test_instance._voice.start_stt_worker.call_args.args
    assert wav_arg == "/fake/path/audio.wav"
    assert model_arg == "stt-model"
    assert callable(deliver_cb)
    test_instance._voice.transcribe_audio.assert_not_called()
    test_instance.spawn_llm_worker.assert_not_called()
    test_instance._do_send_chat_with_tools.assert_not_called()
    test_instance._start_tool_calling_async.assert_not_called()
    mock_cache.assert_called_once_with("chat-model", "https://example", supported=False)

    deliver_cb(None, "spoken words", None)
    queued_kind, queued_payload = live.queue.get_nowait()
    assert queued_kind is StreamQueueKind.ERROR
    assert queued_payload == SttFallbackResult("spoken words", None)

    recovered_after = test_instance._handle_stream_error(queued_payload)
    assert recovered_after is StreamErrorOutcome.SPAWNED
    test_instance.spawn_llm_worker.assert_called_once()
    test_instance._do_send_chat_with_tools.assert_not_called()
    test_instance._start_tool_calling_async.assert_not_called()
    assert test_instance.session.messages[-1]["role"] == "user"
    assert test_instance.session.messages[-1]["content"] == "hello\nspoken words"


def test_stream_error_empty_stt_ends_the_drain(test_instance):
    """Empty speech shows the banner and returns END so the drain stops.

    SPAWNED would keep the drain waiting for a worker that was never spawned.
    """
    import dataclasses

    live = current_turn(test_instance)
    live.active_query_text = ""
    live.queue = MagicMock()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    test_instance.spawn_llm_worker = MagicMock()
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )

    recovered = test_instance._handle_stream_error(SttFallbackResult("   ", None))

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assert any("No speech detected" in text for text in test_instance.responses)
    assert send_outcome_terminal_display(test_instance) == ""


def test_stream_error_empty_stt_persists_assistant_row(test_instance):
    """Empty STT fallback stores the banner as an assistant row in session and history_db."""
    import dataclasses

    session = ChatSession(system_prompt="Sys")
    session.db = MagicMock()
    session.add_user_message("[Voice message]")
    session.db.reset_mock()
    test_instance.session = session
    live = begin_send_turn(test_instance)
    live.active_query_text = ""
    live.queue = MagicMock()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    # Simulate _append_response folding into _open_transcript before empty STT completes.
    assert live.fold_chunk(test_instance, "[Model does not support audio. Falling back to STT...]")
    test_instance.spawn_llm_worker = MagicMock()
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )

    recovered = test_instance._handle_stream_error(SttFallbackResult("   ", None))

    expected = "[Model does not support audio. Falling back to STT...]\n[No speech detected.]"
    assert recovered is StreamErrorOutcome.END
    assistant_rows = [m for m in session.messages if m.get("role") == "assistant"]
    assert len(assistant_rows) == 1
    assert assistant_rows[0]["content"] == expected
    assert "_open_transcript" not in assistant_rows[0]
    assert any(
        m.get("role") == "assistant" and m.get("content") == expected
        for m in messages_for_llm(session)
    )
    session.db.add_message.assert_called_once_with("assistant", expected)


def test_stt_fallback_error_result_ends_drain(test_instance):
    test_instance.spawn_llm_worker = MagicMock()

    recovered = test_instance._handle_stream_error(SttFallbackResult("", RuntimeError("x")))

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assert any("[Transcription error:" in text and "x" in text for text in test_instance.responses)


def test_stt_fallback_error_persists_assistant_row_and_sets_error_outcome(test_instance):
    """STT fallback error stores the banner as an assistant row and records outcome 'error'."""
    import dataclasses

    session = ChatSession(system_prompt="Sys")
    session.db = MagicMock()
    session.add_user_message("[Voice message]")
    session.db.reset_mock()
    test_instance.session = session
    live = begin_send_turn(test_instance)
    live.active_query_text = ""
    live.queue = MagicMock()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    assert live.fold_chunk(test_instance, "[Model does not support audio. Falling back to STT...]")
    test_instance.spawn_llm_worker = MagicMock()
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )

    recovered = test_instance._handle_stream_error(SttFallbackResult("", RuntimeError("boom")))

    expected = "[Model does not support audio. Falling back to STT...]\n[Transcription error: boom]"
    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assistant_rows = [m for m in session.messages if m.get("role") == "assistant"]
    assert len(assistant_rows) == 1
    assert assistant_rows[0]["content"] == expected
    assert "_open_transcript" not in assistant_rows[0]
    assert any(
        m.get("role") == "assistant" and m.get("content") == expected
        for m in messages_for_llm(session)
    )
    session.db.add_message.assert_called_once_with("assistant", expected)
    assert live.outcome == "error"
    assert send_outcome_is_error(test_instance) is True


def test_stt_fallback_start_refused_ends_drain(test_instance):
    test_instance.audio_wav_path = "/fake/path/audio.wav"
    live = current_turn(test_instance)
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    test_instance.spawn_llm_worker = MagicMock()
    test_instance._voice = MagicMock()
    test_instance._voice.start_stt_worker = MagicMock(return_value=False)

    with (
        patch("plugin.chatbot.tool_loop.get_text_model", return_value="chat-model"),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://example"),
        patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
        patch("plugin.chatbot.tool_loop.set_native_audio_support"),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
    ):
        recovered = test_instance._handle_stream_error("unsupported modality: audio")

    assert recovered is StreamErrorOutcome.END
    test_instance._voice.start_stt_worker.assert_called_once()
    test_instance.spawn_llm_worker.assert_not_called()


@pytest.mark.parametrize(
    ("transcript", "expect_done", "expect_spawn"),
    [
        pytest.param("spoken words", False, True, id="transcript_keeps_drain_and_respawns"),
        pytest.param("  ", True, False, id="empty_transcript_ends_drain"),
    ],
)
def test_event_drain_stt_fallback_through_slice(test_instance, transcript, expect_done, expect_spawn):
    import dataclasses
    from plugin.framework.async_stream import DrainOutcome, run_stream_drain_loop
    from tests.framework.stream_test_helpers import DummyToolkit, _RecordingRearm, _clear_event_drain

    test_instance.audio_wav_path = "/fake/path/audio.wav"
    live = current_turn(test_instance)
    live.active_query_text = "hello"
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    test_instance.session.messages.append({"role": "user", "content": [{"type": "input_audio"}]})
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )
    test_instance.spawn_llm_worker = MagicMock()
    captured_cb: list[Any] = []

    def _capture_start(_wav, _model, on_done):
        captured_cb.append(on_done)
        return True

    test_instance._voice = MagicMock()
    test_instance._voice.start_stt_worker = MagicMock(side_effect=_capture_start)

    rearm = _RecordingRearm()
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            live.queue,
            DummyToolkit(),
            outcome,
            lambda _text, _thinking: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=test_instance._on_stream_error_keeps_drain,
            rearm=rearm,
        )
        live.queue.put((StreamQueueKind.ERROR, {"message": "unsupported modality: audio"}))
        with (
            patch("plugin.chatbot.tool_loop.get_text_model", return_value="chat-model"),
            patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://example"),
            patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
            patch("plugin.chatbot.tool_loop.set_native_audio_support"),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
        ):
            rearm.pump()

        assert outcome.done is False
        test_instance._voice.start_stt_worker.assert_called_once()
        test_instance._voice.transcribe_audio.assert_not_called()
        test_instance.spawn_llm_worker.assert_not_called()
        assert len(captured_cb) == 1

        captured_cb[0](None, transcript, None)
        rearm.pump()

        assert outcome.done is expect_done
        assert test_instance.spawn_llm_worker.called is expect_spawn
    finally:
        _clear_event_drain()


def test_event_drain_stt_fallback_stop_ends_drain_before_delivery(test_instance):
    """Stop during fallback STT ends the event drain on the next slice while STT is still pending."""
    import dataclasses
    from plugin.chatbot.tool_loop_actions import abort_turn
    from plugin.framework.async_stream import DrainOutcome, run_stream_drain_loop
    from plugin.framework.send_cancellation import SendCancellation
    from tests.framework.stream_test_helpers import DummyToolkit, _RecordingRearm, _clear_event_drain

    test_instance.audio_wav_path = "/fake/path/audio.wav"
    live = current_turn(test_instance)
    live.active_query_text = "hello"
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    test_instance.session.messages.append({"role": "user", "content": [{"type": "input_audio"}]})
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )
    test_instance.spawn_llm_worker = MagicMock()
    captured_cb: list[Any] = []

    def _capture_start(_wav, _model, on_done):
        captured_cb.append(on_done)
        return True

    test_instance._voice = MagicMock()
    test_instance._voice.start_stt_worker = MagicMock(side_effect=_capture_start)

    scope = SendCancellation()
    on_stopped = MagicMock()
    rearm = _RecordingRearm()
    outcome = DrainOutcome()
    try:
        run_stream_drain_loop(
            live.queue,
            DummyToolkit(),
            outcome,
            lambda _text, _thinking: None,
            on_stream_done=lambda _item: True,
            on_stopped=on_stopped,
            on_error=test_instance._on_stream_error_keeps_drain,
            cancel=scope,
            rearm=rearm,
        )
        live.queue.put((StreamQueueKind.ERROR, {"message": "unsupported modality: audio"}))
        with (
            patch("plugin.chatbot.tool_loop.get_text_model", return_value="chat-model"),
            patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://example"),
            patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
            patch("plugin.chatbot.tool_loop.set_native_audio_support"),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
        ):
            rearm.pump()

        assert outcome.done is False
        assert len(captured_cb) == 1

        scope.cancel()
        abort_turn(test_instance)
        rearm.pump()

        assert outcome.done is True
        assert outcome.reason == "stopped"
        on_stopped.assert_called_once()
        test_instance.spawn_llm_worker.assert_not_called()

        captured_cb[0](None, "spoken words", None)
        assert live.queue.empty()
        assert rearm.pending == []
        test_instance.spawn_llm_worker.assert_not_called()
    finally:
        _clear_event_drain()


def test_each_send_creates_fresh_llm_client_registered_on_its_scope(test_instance, mock_get_tools):
    """Stop on send 2+ cancels send 2's fresh LlmClient without reusing send 1's."""
    from plugin.framework.send_cancellation import SendCancellation, agent_session

    mock_get_tools.get_schemas.return_value = []
    scope1 = SendCancellation()
    scope2 = SendCancellation()
    test_instance._start_tool_calling_async = MagicMock()

    with (
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.chatbot.tool_loop.get_config", return_value=128),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
    ):
        with agent_session(scope1):
            test_instance._do_send_chat_with_tools("first", MagicMock(), "writer")
        client1 = test_instance.client
        assert client1 is not None
        scope1.cancel()
        assert client1.stopped() is True

        begin_send_turn(test_instance)
        with agent_session(scope2):
            test_instance._do_send_chat_with_tools("second", MagicMock(), "writer")
        client2 = test_instance.client

    assert client2 is not None
    assert client2 is not client1
    assert client2.stopped() is False
    scope2.cancel()
    assert client2.stopped() is True


def test_send_setup_does_not_pump_vcl_or_run_queued_work(test_instance, mock_get_tools):
    """Send setup must not re-enter VCL or run other queued main-thread work.

    An unbounded processEventsToIdle here stalled a send for 75 s with AI grammar on.
    """
    import plugin.framework.queue_executor as queue_executor

    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    toolkit = MagicMock()

    with (
        patch("plugin.chatbot.tool_loop.get_toolkit", return_value=toolkit),
        patch.object(queue_executor.main, "process_queue") as pq,
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "writer")

    toolkit.processEventsToIdle.assert_not_called()
    pq.assert_not_called()
    test_instance._start_tool_calling_async.assert_called_once()


def test_handle_stream_error_payload_dict(test_instance):
    """Drain ERROR items are format_error_payload dicts, not Exception."""
    payload = {
        "status": "error",
        "code": "HTTP_ERROR",
        "message": "HTTP Error 500 from AI Provider: Internal Server Error. mock LLM soak failure",
    }
    recovered = test_instance._handle_stream_error(payload)
    assert recovered is StreamErrorOutcome.END
    joined = "".join(test_instance.responses)
    assert "[API error:" in joined
    assert "500" in joined
    assert "mock LLM soak failure" in joined
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_handle_stream_error_payload_dict_missing_message(test_instance):
    payload = {"status": "error", "code": "HTTP_ERROR"}
    recovered = test_instance._handle_stream_error(payload)
    assert recovered is StreamErrorOutcome.END
    joined = "".join(test_instance.responses)
    assert "[API error:" in joined
    assert "HTTP_ERROR" in joined
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_handle_stream_error_llama_overflow_plain_sentence(test_instance):
    """Issue #570: do not dump the HTTP 500 payload dict into the sidebar."""
    from plugin.framework.client.errors import local_model_overflow_message

    payload = {
        "status": "error",
        "code": "HTTP_ERROR",
        "message": (
            "HTTP Error 500 from AI Provider: Internal Server Error. "
            "llama-server process has terminated: exit status 0xc0000005"
        ),
        "details": {"url": "/v1/chat/completions", "status": 500},
    }
    recovered = test_instance._handle_stream_error(payload)
    assert recovered is StreamErrorOutcome.END
    joined = "".join(test_instance.responses)
    assert local_model_overflow_message() in joined
    assert "[API error:" not in joined
    assert "{'status'" not in joined
    assert "0xc0000005" not in joined
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_handle_stream_error_keeps_named_window_sentence(test_instance):
    named = (
        "The local Ollama/llama.cpp process crashed because the prompt "
        "overflowed a 4K context window."
    )
    payload = {"status": "error", "code": "HTTP_ERROR", "message": named}
    test_instance._handle_stream_error(payload)
    joined = "".join(test_instance.responses)
    assert named in joined
    assert "[API error:" not in joined


def _prime_active_tool_loop(instance):
    import dataclasses

    live = current_turn(instance)
    live.queue = MagicMock()
    live.batcher = None
    live.overflow_compact_attempts = 0
    live.last_compact_reason = None
    live.last_compact_tokens_before = None
    live.last_compact_tokens_after = None
    live.active_client = MagicMock()
    live.active_max_tokens = 128
    live.active_tools = []
    live.active_query_text = "hello"
    instance.sidebar_state = dataclasses.replace(
        instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=0, pending_tools=[], max_rounds=8),
    )


def _overflow_payload(message="prompt is too long"):
    return {"status": "error", "code": "HTTP_ERROR", "message": message}


def _handle_stream_error(instance, payload, compaction_enabled=True):
    with patch("plugin.chatbot.tool_loop.get_config", return_value=compaction_enabled):
        return instance._handle_stream_error(payload)


def test_overflow_respawns_worker_with_force_compact(test_instance):
    """Prompt-too-large respawns the worker; drain thread never calls compact_session."""
    _prime_active_tool_loop(test_instance)
    test_instance.spawn_final_stream = MagicMock()
    with (
        patch("plugin.chatbot.tool_loop.run_in_background") as mock_bg,
        patch("plugin.chatbot.tool_loop.compact_session") as mock_compact,
    ):
        recovered = _handle_stream_error(test_instance, _overflow_payload())

    assert recovered is StreamErrorOutcome.SPAWNED
    mock_bg.assert_called_once()
    test_instance.spawn_final_stream.assert_not_called()
    mock_compact.assert_not_called()
    assert current_turn(test_instance).overflow_compact_attempts == 1
    assert "Compacting conversation..." in test_instance.statuses
    assert not any(str(s).startswith("Thinking") for s in test_instance.statuses)
    assert send_outcome_terminal_display(test_instance) == ""
    joined = "".join(test_instance.responses)
    assert "[API error:" not in joined
    from plugin.framework.client.errors import local_model_overflow_message

    assert local_model_overflow_message() not in joined


def test_final_stream_overflow_respawns_final_stream_with_force_compact(test_instance):
    """Overflow on the wrap-up stream must retry spawn_final_stream, not re-enable tools."""
    _prime_active_tool_loop(test_instance)
    live = current_turn(test_instance)
    live.active_tools = [{"type": "function", "function": {"name": "lookup"}}]
    test_instance.sidebar_state = dataclasses.replace(
        test_instance.sidebar_state,
        tool_loop=ToolLoopState(round_num=2, pending_tools=[], max_rounds=2),
    )
    test_instance.spawn_llm_worker = MagicMock()
    test_instance.spawn_final_stream = MagicMock()

    recovered = _handle_stream_error(test_instance, _overflow_payload())

    assert recovered is StreamErrorOutcome.SPAWNED
    test_instance.spawn_llm_worker.assert_not_called()
    test_instance.spawn_final_stream.assert_called_once()
    assert test_instance.spawn_final_stream.call_args.kwargs["tools"] == live.active_tools
    assert test_instance.spawn_final_stream.call_args.kwargs["force_compact"] is True
    assert live.overflow_compact_attempts == 1


def test_overflow_attempt_3_falls_through(test_instance):
    _prime_active_tool_loop(test_instance)
    current_turn(test_instance).overflow_compact_attempts = 3
    test_instance.spawn_llm_worker = MagicMock()

    recovered = _handle_stream_error(test_instance, _overflow_payload())

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assert "[API error:" in "".join(test_instance.responses)
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_process_death_does_not_retry_overflow(test_instance):
    _prime_active_tool_loop(test_instance)
    test_instance.spawn_llm_worker = MagicMock()
    payload = {
        "status": "error",
        "code": "HTTP_ERROR",
        "message": (
            "HTTP Error 500 from AI Provider: Internal Server Error. "
            "llama-server process has terminated: exit status 0xc0000005"
        ),
    }

    recovered = _handle_stream_error(test_instance, payload)

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    from plugin.framework.client.errors import local_model_overflow_message

    assert local_model_overflow_message() in "".join(test_instance.responses)
    assert send_outcome_terminal_display(test_instance) == "Error"


@pytest.mark.parametrize(
    "reason,tokens_before,tokens_after",
    [
        ("nothing_to_compact", 1000, 1000),
        ("no_window", 1000, 1000),
        ("failed", 1000, 900),
        ("aborted", 1000, 900),
        ("ok", 1000, 950),  # exact 5% is not a shrink
        ("ok", 1000, 960),
        ("ok", 1000, 951),
    ],
)
def test_overflow_does_not_retry_after_failed_or_tiny_shrink(
    test_instance, reason, tokens_before, tokens_after
):
    _prime_active_tool_loop(test_instance)
    current_turn(test_instance).last_compact_reason = reason
    current_turn(test_instance).last_compact_tokens_before = tokens_before
    current_turn(test_instance).last_compact_tokens_after = tokens_after
    test_instance.spawn_llm_worker = MagicMock()

    recovered = _handle_stream_error(test_instance, _overflow_payload())

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_compaction_flag_false_does_not_respawn(test_instance):
    _prime_active_tool_loop(test_instance)
    test_instance.spawn_llm_worker = MagicMock()

    recovered = _handle_stream_error(
        test_instance,
        _overflow_payload(
            "HTTP Error 500 from AI Provider: Internal Server Error. "
            "truncating input prompt"
        ),
        compaction_enabled=False,
    )

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    from plugin.framework.client.errors import local_model_overflow_message

    assert local_model_overflow_message() in "".join(test_instance.responses)
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_force_compact_skips_host_thinking_status(test_instance):
    with patch("plugin.chatbot.tool_loop.run_in_background"):
        test_instance.spawn_llm_worker(
            MagicMock(), MagicMock(), 128, [], 0, force_compact=True
        )
    assert not any(str(s).startswith("Thinking") for s in test_instance.statuses)

    test_instance.statuses.clear()
    with patch("plugin.chatbot.tool_loop.run_in_background"):
        test_instance.spawn_llm_worker(
            MagicMock(), MagicMock(), 128, [], 0, force_compact=False
        )
    assert any(str(s).startswith("Thinking") for s in test_instance.statuses)


class _NoopLane:
    def __init__(self, *args, **kwargs):
        del args, kwargs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _worker_env(
    *,
    auto_compact: bool | None = True,
    compact_result: Any = None,
    compact_side_effect: Any = None,
    lane_side_effect: Any = _NoopLane,
):
    """Patch worker background/lane/compaction deps; auto_compact=None leaves get_config unpatched."""
    from plugin.chatbot.compaction import CompactResult

    captured: dict[str, Any] = {}

    def capture_run(fn, name=None, dedicated=False):
        del name, dedicated
        captured["fn"] = fn

    client = MagicMock()
    # MagicMock attributes are truthy. Use stopped.return_value so send_stopped
    # does not treat an idle client as Stop before compact runs.
    client.stopped.return_value = False
    client.stream_request_with_tools.return_value = {"content": "ok"}
    client.config = {"api_key": "test-key"}

    compact_kw: dict[str, Any] = {}
    if compact_side_effect is not None:
        compact_kw["side_effect"] = compact_side_effect
    elif compact_result is not None:
        compact_kw["return_value"] = compact_result
    else:
        compact_kw["return_value"] = CompactResult(False, "below_threshold", 10, 10)

    with ExitStack() as stack:
        stack.enter_context(patch("plugin.chatbot.tool_loop.run_in_background", side_effect=capture_run))
        stack.enter_context(patch("plugin.chatbot.tool_loop.llm_request_lane", side_effect=lane_side_effect))
        if auto_compact is not None:
            stack.enter_context(patch("plugin.chatbot.tool_loop.get_config", return_value=auto_compact))
        mock_compact = stack.enter_context(patch("plugin.chatbot.tool_loop.compact_session", **compact_kw))
        stack.enter_context(patch("plugin.chatbot.tool_loop.resolve_context_window", return_value=8192))
        yield captured, client, mock_compact


def test_llm_worker_run_compacts_inside_lane_and_sends_view(test_instance):
    from plugin.chatbot.compaction import CompactResult

    q = MagicMock()
    view = [{"role": "system", "content": "view"}]
    current_turn(test_instance).queue = q
    current_turn(test_instance).session.messages_for_request = MagicMock(return_value=view)
    compact_inside_lane = {"value": False}

    class _TrackingLane(_NoopLane):
        def __enter__(self):
            compact_inside_lane["in"] = True
            return self

        def __exit__(self, *exc):
            compact_inside_lane["in"] = False
            return False

    def fake_compact(*args, **kwargs):
        del args, kwargs
        compact_inside_lane["value"] = compact_inside_lane.get("in", False)
        return CompactResult(False, "below_threshold", 10, 10)

    with _worker_env(compact_side_effect=fake_compact, lane_side_effect=_TrackingLane) as (captured, client, mock_compact):
        test_instance.spawn_llm_worker(q, client, 128, [{"name": "t"}], 0)
        # Host Thinking is expected on the caller; the background run must not UNO.
        test_instance._set_status = MagicMock()
        captured["fn"]()

    test_instance._set_status.assert_not_called()
    mock_compact.assert_called_once()
    assert mock_compact.call_args.kwargs["force"] is False
    assert mock_compact.call_args.kwargs["max_tokens"] == 128
    assert mock_compact.call_args.kwargs["tools"] == [{"name": "t"}]
    assert compact_inside_lane["value"] is True
    client.stream_request_with_tools.assert_called_once()
    assert client.stream_request_with_tools.call_args[0][0] is view
    assert client.stream_request_with_tools.call_args.kwargs["cache_session_id"] is None
    q.put.assert_any_call((StreamQueueKind.STREAM_DONE, {"content": "ok"}))


@pytest.mark.parametrize(
    "spawn_fn, get_stream_fn",
    [
        pytest.param(
            lambda inst, q, client: inst.spawn_llm_worker(q, client, 128, [{"name": "t"}], 0),
            lambda client: client.stream_request_with_tools,
            id="llm_worker",
        ),
        pytest.param(
            lambda inst, q, client: inst.spawn_final_stream(q, client, 256),
            lambda client: client.stream_chat_response,
            id="final_stream",
        ),
    ],
)
def test_worker_spawn_passes_session_id_cache_routing_key(test_instance, spawn_fn, get_stream_fn):
    view = [{"role": "system", "content": "view"}]
    turn = current_turn(test_instance)
    turn.queue = MagicMock()
    turn.session.session_id = "doc-1"
    turn.session.messages_for_request = MagicMock(return_value=view)

    with _worker_env() as (captured, client, _mock_compact):
        spawn_fn(test_instance, MagicMock(), client)
        captured["fn"]()

    stream_fn = get_stream_fn(client)
    stream_fn.assert_called_once()
    assert stream_fn.call_args.kwargs["cache_session_id"] == "doc-1"


def test_llm_worker_run_force_compact_and_aborted_stops(test_instance):
    from plugin.chatbot.compaction import CompactResult

    q = MagicMock()
    current_turn(test_instance).queue = q
    current_turn(test_instance).session.messages_for_request = MagicMock(return_value=[])
    with _worker_env(compact_result=CompactResult(False, "aborted", 10, 10)) as (captured, client, mock_compact):
        test_instance.spawn_llm_worker(q, client, 128, [], 1, force_compact=True)
        assert not any(str(s).startswith("Thinking") for s in test_instance.statuses)
        test_instance._set_status = MagicMock()
        captured["fn"]()

    test_instance._set_status.assert_not_called()
    assert mock_compact.call_args.kwargs["force"] is True
    client.stream_request_with_tools.assert_not_called()
    q.put.assert_called_with((StreamQueueKind.STOPPED,))


def test_llm_worker_skips_compact_when_flag_false(test_instance):
    view = [{"role": "user", "content": "hi"}]
    current_turn(test_instance).session.messages_for_request = MagicMock(return_value=view)
    with _worker_env(auto_compact=False) as (captured, client, mock_compact):
        test_instance.spawn_llm_worker(MagicMock(), client, 64, [], 0)
        captured["fn"]()

    mock_compact.assert_not_called()
    assert client.stream_request_with_tools.call_args[0][0] is view


def test_final_stream_compacts_then_sends_view(test_instance):
    from plugin.chatbot.compaction import CompactResult

    view = [{"role": "system", "content": "final-view"}]
    current_turn(test_instance).session.messages_for_request = MagicMock(return_value=view)
    with _worker_env(compact_result=CompactResult(False, "below_threshold", 4, 4)) as (captured, client, mock_compact):
        test_instance.spawn_final_stream(MagicMock(), client, 256)
        test_instance._set_status = MagicMock()
        captured["fn"]()

    test_instance._set_status.assert_not_called()
    mock_compact.assert_called_once()
    assert mock_compact.call_args.kwargs["force"] is False
    assert mock_compact.call_args.kwargs["max_tokens"] == 256
    client.stream_chat_response.assert_called_once()
    assert client.stream_chat_response.call_args[0][0] is view
    assert client.stream_chat_response.call_args.kwargs["tool_choice"] == "none"


def test_final_stream_done_and_stop_partial(test_instance):
    def fake_stream(messages, max_tokens, append_c, append_t, cancel=None, status_callback=None, **kwargs):
        append_c("ab")
        append_c("c")

    view = [{"role": "system", "content": "final-view"}]
    turn = current_turn(test_instance)
    assert turn is not None
    turn.session.messages_for_request = MagicMock(return_value=view)
    q1: queue.Queue[Any] = queue.Queue()
    b1 = BatchingStreamQueue(q1, batch_interval=10)
    turn.queue = q1
    turn.batcher = b1

    with _worker_env(auto_compact=False) as (captured, client, _mock_compact):
        client.stream_chat_response.side_effect = fake_stream
        test_instance.spawn_final_stream(b1, client, 256)
        original_set_status = test_instance._set_status
        mock_set_status = MagicMock()
        test_instance._set_status = mock_set_status
        captured["fn"]()
        test_instance._set_status = original_set_status
    b1._timer.stop()

    mock_set_status.assert_not_called()
    assert "\nAI: " in test_instance.responses
    assert "Finishing..." in test_instance.statuses
    client.stream_request_with_tools.assert_not_called()

    items1: list[Any] = []
    while not q1.empty():
        items1.append(q1.get_nowait())

    assert (StreamQueueKind.CHUNK, "abc") in items1
    assert items1[-1] == (StreamQueueKind.FINAL_DONE, "abc")
    assert not any(item[0] == StreamQueueKind.STREAM_DONE for item in items1)

    # 2. Second run on a fresh queue: aborted mid-stream
    q2: queue.Queue[Any] = queue.Queue()
    b2 = BatchingStreamQueue(q2, batch_interval=10)
    turn.queue = q2
    turn.batcher = b2

    def fake_stream_abort(messages, max_tokens, append_c, append_t, cancel=None, status_callback=None, **kwargs):
        append_c("ab")
        client2.stopped.return_value = True

    with _worker_env(auto_compact=False) as (captured2, client2, _mock_compact2):
        client2.stream_chat_response.side_effect = fake_stream_abort
        test_instance.spawn_final_stream(b2, client2, 256)
        captured2["fn"]()
    b2._timer.stop()

    items2: list[Any] = []
    while not q2.empty():
        items2.append(q2.get_nowait())

    assert (StreamQueueKind.CHUNK, "ab") in items2
    assert items2[-1] == (StreamQueueKind.STOPPED,)
    assert not any(item[0] == StreamQueueKind.FINAL_DONE for item in items2)
    assert take_stop_partial(current_turn(test_instance)) == "ab"

    # 3. Stop pressed before the final stream starts: no lane, no request.
    q3: queue.Queue[Any] = queue.Queue()
    b3 = BatchingStreamQueue(q3, batch_interval=10)
    turn.queue = q3
    turn.batcher = b3
    mock_lane = MagicMock()
    with _worker_env(auto_compact=False, lane_side_effect=mock_lane) as (captured3, client3, _mock_compact3):
        client3.stopped.return_value = True
        test_instance.spawn_final_stream(b3, client3, 256)
        captured3["fn"]()
        mock_lane.assert_not_called()
        client3.stream_chat_response.assert_not_called()
    b3._timer.stop()

    assert q3.get_nowait() == (StreamQueueKind.STOPPED,)


def test_overflow_does_not_retry_when_stop_requested(test_instance):
    _prime_active_tool_loop(test_instance)
    test_instance.stop_requested = True
    test_instance.spawn_llm_worker = MagicMock()

    recovered = _handle_stream_error(test_instance, _overflow_payload())

    assert recovered is StreamErrorOutcome.END
    test_instance.spawn_llm_worker.assert_not_called()
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_stream_error_on_dead_turn_still_deletes_wav(test_instance, tmp_path):
    wav = tmp_path / "rec.wav"
    wav.write_bytes(b"RIFF")
    test_instance.audio_wav_path = str(wav)
    current_turn(test_instance).abort()

    assert _handle_stream_error(test_instance, _overflow_payload("boom")) is StreamErrorOutcome.END
    assert test_instance.audio_wav_path is None
    assert not wav.exists()


def test_stream_error_cleans_failed_image_from_history(test_instance):
    """When an image request fails with image-unsupported error, the image is stripped from history."""
    test_instance.session.messages.append({
        "role": "user",
        "content": [
            {"type": "text", "text": "describe the image"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        ],
    })
    test_instance.session.db = MagicMock()

    with (
        patch.object(test_instance.session, "save_last_user_content", wraps=test_instance.session.save_last_user_content) as mock_save,
        patch("plugin.chatbot.tool_loop.get_text_model", return_value="gpt-oss-20b:nitro"),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://openrouter.ai/api"),
        patch("plugin.chatbot.tool_loop.set_native_vision_support") as mock_set_vision,
    ):
        payload = {"message": "No endpoints found that support image input"}
        recovered = test_instance._handle_stream_error(payload)

    assert recovered is StreamErrorOutcome.END
    mock_set_vision.assert_called_once_with("gpt-oss-20b:nitro", "https://openrouter.ai/api", supported=False)
    # The image block was stripped from user message content in session
    user_msgs = [m for m in test_instance.session.messages if m.get("role") == "user"]
    assert user_msgs[-1]["content"] == "describe the image"
    assert not any(isinstance(m.get("content"), list) for m in test_instance.session.messages)
    # And persisted DB content was updated through save_last_user_content
    mock_save.assert_called_once_with("describe the image")


def test_text_send_without_wav_stamps_turn_model(test_instance, mock_get_tools):
    """A text send with no recording still stamps the chat model on the turn.

    Round 0 and image_get read turn.text_model. An empty id makes
    has_native_vision return False, which strips every image. The stamp
    used to run only after a WAV attached.
    """
    assert test_instance.audio_wav_path is None
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "google/gemini-3.8-flash",
        "api_key": "test-key",
        "chat_max_tool_rounds": 1,
    }
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "writer")

    turn = current_turn(test_instance)
    assert turn is not None
    assert turn.text_model == "google/gemini-3.8-flash"
    assert turn.endpoint == "https://openrouter.ai/api"
    assert test_instance.audio_wav_path is None


def test_text_only_model_does_not_attach_image(test_instance, mock_get_tools):
    """A text-only model like gpt-oss-20b:nitro does not attach selected image."""
    test_instance.get_document_model = MagicMock()
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()

    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "gpt-oss-20b:nitro",
        "api_key": "test-key",
        "chat_max_tool_rounds": 1,
    }
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
        patch("plugin.writer.images.image_tools.get_selected_image_base64") as mock_get_img,
    ):
        test_instance._do_send_chat_with_tools("describe the image", MagicMock(), "writer")

    # Image should not be extracted or attached because model lacks vision
    mock_get_img.assert_not_called()
    user_msgs = [m for m in test_instance.session.messages if m.get("role") == "user"]
    assert user_msgs[-1]["content"] == "describe the image"


def test_ui_thread_send_never_calls_fetch_for_cold_model(test_instance, mock_get_tools):
    """UI thread send captures selected image when vision is None without calling HTTP."""
    test_instance.get_document_model = MagicMock()
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()

    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "google/gemini-3.8-flash",
        "api_key": "test-key",
        "chat_max_tool_rounds": 1,
    }
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=True),
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.requests.sync_request") as mock_sync,
        patch("plugin.framework.client.model_fetcher.fetch_available_models") as mock_fetch,
        patch("plugin.writer.images.image_tools.get_selected_image_base64", return_value="FAKE_B64") as mock_get_img,
    ):
        test_instance._do_send_chat_with_tools("describe the image", MagicMock(), "writer")

    # UI thread must not do HTTP:
    mock_sync.assert_not_called()
    mock_fetch.assert_not_called()
    # But because vision is None (not False), it captures the selected image:
    mock_get_img.assert_called_once()
    user_msgs = [m for m in test_instance.session.messages if m.get("role") == "user"]
    content = user_msgs[-1]["content"]
    assert isinstance(content, list)
    assert any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)


def test_first_send_cold_model_real_lookup_sends_image(test_instance, mock_get_tools):
    """Cold uncatalogued vision model: the UI thread does no HTTP, the first request still has the image."""
    import plugin.framework.client.model_fetcher as mf
    from plugin.chatbot.compaction import CompactResult

    endpoint = "https://openrouter.ai/api"
    model_id = "vendor/cold-vision-model"
    for key in list(mf._catalog_memos):
        if "openrouter.ai" in key:
            mf._catalog_memos.pop(key, None)
    test_instance.get_document_model = MagicMock()
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    api_config = {"endpoint": endpoint, "model": model_id, "api_key": "test-key", "chat_max_tool_rounds": 1}
    catalog = {"data": [{"id": model_id, "architecture": {"input_modalities": ["text", "image"]}}]}

    class _Lane:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *exc): return False

    captured = {}

    def capture_run(fn, name=None, dedicated=False):
        captured["fn"] = fn

    client = MagicMock()
    client.stream_request_with_tools.return_value = {"content": "ok"}
    client.stopped.return_value = False
    client.config = {"api_key": "test-key"}
    with (
        patch("plugin.framework.client.model_fetcher.get_config", return_value={}),
        patch("plugin.framework.client.model_fetcher.get_api_key_for_endpoint", return_value="test-key"),
        patch("plugin.framework.client.requests.sync_request", return_value=catalog) as mock_sync,
    ):
        # UI thread: cold model, no HTTP, the selection is captured.
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=True),
            patch("plugin.framework.client.model_fetcher.run_in_background"),
            patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
            patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
            patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
            patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
            patch("plugin.writer.images.image_tools.get_selected_image_base64", return_value="FAKE_B64"),
        ):
            test_instance._do_send_chat_with_tools("describe the image", MagicMock(), "writer")
        mock_sync.assert_not_called()
        mf._vision_in_flight.clear()
        turn = current_turn(test_instance)
        turn.text_model = model_id
        turn.endpoint = endpoint

        # Send worker, round 0: resolves the cold model before building the request.
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=False),
            patch("plugin.chatbot.tool_loop.run_in_background", side_effect=capture_run),
            patch("plugin.chatbot.tool_loop.llm_request_lane", side_effect=_Lane),
            patch("plugin.chatbot.tool_loop.compact_session", return_value=CompactResult(False, "below_threshold", 10, 10)),
            patch("plugin.chatbot.tool_loop.resolve_context_window", return_value=8192),
        ):
            test_instance.spawn_llm_worker(MagicMock(), client, 128, [], 0)
            captured["fn"]()
        assert mock_sync.call_count == 1

    payload = client.stream_request_with_tools.call_args[0][0]
    user_payload = [m for m in payload if m.get("role") == "user"][-1]
    assert any(isinstance(p, dict) and p.get("type") == "image_url" for p in user_payload["content"])


@pytest.mark.parametrize(
    ("vision_result", "expect_image"),
    [
        (True, True),
        (False, False),
        (None, False),
    ],
)
def test_first_send_cold_model_worker_vision_image_handling(test_instance, vision_result, expect_image):
    """When worker resolves has_native_vision, image_url is kept iff True while text and audio survive."""
    q = MagicMock()
    test_instance.session.messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "describe the image"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            {"type": "input_audio", "input_audio": {"data": "wav_data", "format": "wav"}},
        ],
    }]
    test_instance.session.db = MagicMock()

    with _worker_env(auto_compact=None) as (captured, client, _mock_compact), \
         patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=vision_result) as mock_vision:
        test_instance.spawn_llm_worker(q, client, 128, [], 0)
        captured["fn"]()

    mock_vision.assert_called_once()
    client.stream_request_with_tools.assert_called_once()
    payload = client.stream_request_with_tools.call_args[0][0]
    user_payload = [m for m in payload if m.get("role") == "user"][-1]
    parts = user_payload["content"]
    assert isinstance(parts, list)
    assert any(isinstance(p, dict) and p.get("type") == "image_url" for p in parts) is expect_image
    assert any(isinstance(p, dict) and p.get("type") == "text" and p.get("text") == "describe the image" for p in parts)
    assert any(isinstance(p, dict) and p.get("type") == "input_audio" for p in parts)


def _make_audio_fallback_host(text_model="chat-model", endpoint="https://example"):
    session = ChatSession(system_prompt="Sys")
    session.db = MagicMock()
    host = MagicMock()
    host.audio_wav_path = "/fake/a.wav"
    host.session = session
    host._orphan_send_outcome = None
    turn = begin_send_turn(host)
    turn.batcher = None
    turn.queue = MagicMock()
    turn.text_model = text_model
    turn.endpoint = endpoint
    turn.active_query_text = "typed query"
    turn.active_client = MagicMock()
    turn.active_max_tokens = 100
    turn.active_tools = []
    assign_send_outcome(host, "ready")
    host._append_response.side_effect = (
        lambda text, is_thinking=False, role="assistant": turn.fold_chunk(host, text, role)
    )
    return host


@contextmanager
def _audio_fallback_patches(cfg_model="chat-model", cfg_endpoint="https://example"):
    with (
        patch("plugin.chatbot.tool_loop.get_text_model", return_value=cfg_model),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value=cfg_endpoint),
        patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
        patch("plugin.chatbot.tool_loop.set_native_audio_support") as mock_set_support,
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
    ):
        yield mock_set_support


@pytest.mark.parametrize(
    ("turn_model", "turn_ep", "cfg_model", "cfg_ep"),
    [
        pytest.param("chat-model", "https://example", "chat-model", "https://example", id="same_model_replaces_db_row"),
        pytest.param(
            "turn-captured-model",
            "https://captured-endpoint",
            "newly-selected-model",
            "https://new-endpoint",
            id="mid_turn_model_change",
        ),
    ],
)
def test_native_audio_stt_fallback_replaces_db_row_and_uses_turn_model(turn_model, turn_ep, cfg_model, cfg_ep):
    """Fallback STT marks the turn's model unsupported on start, and replaces the audio DB row on completion."""
    from plugin.chatbot.tool_loop import try_native_audio_stt_fallback

    host = _make_audio_fallback_host(text_model=turn_model, endpoint=turn_ep)
    audio_msg = {"role": "user", "content": [{"type": "text", "text": "typed query"}, {"type": "input_audio"}]}
    host.session.messages.append(audio_msg)
    host._voice.start_stt_worker.return_value = True

    with _audio_fallback_patches(cfg_model=cfg_model, cfg_endpoint=cfg_ep) as mock_set_support:
        started = try_native_audio_stt_fallback(host, "unsupported modality: audio")

    assert started is StreamErrorOutcome.SPAWNED
    mock_set_support.assert_called_once_with(turn_model, turn_ep, supported=False)
    host._voice.start_stt_worker.assert_called_once()

    with patch.object(host.session, "save_last_user_content", wraps=host.session.save_last_user_content) as mock_save:
        finished = finish_native_audio_stt_fallback(host, SttFallbackResult("spoken words", None))
    assert finished is StreamErrorOutcome.SPAWNED
    user_rows = [m for m in host.session.messages if m.get("role") == "user"]
    assert len(user_rows) == 1
    assert user_rows[0]["content"] == "typed query\nspoken words"
    assert "input_audio" not in str(host.session.messages)
    mock_save.assert_called_once_with("typed query\nspoken words")
    host.session.db.add_message.assert_not_called()
    host._tool_calling.spawn_llm_worker.assert_called_once()


def test_native_audio_stt_fallback_keeps_attached_image():
    """Fallback STT drops input_audio but keeps an attached image_url part on the user row and in DB history."""
    from plugin.chatbot.tool_loop import try_native_audio_stt_fallback

    host = _make_audio_fallback_host()
    image_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
    audio_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "typed query"},
            image_part,
            {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
        ],
    }
    host.session.messages.append(audio_msg)
    host._voice.start_stt_worker.return_value = True

    with _audio_fallback_patches():
        started = try_native_audio_stt_fallback(host, "unsupported modality: audio")

    assert started is StreamErrorOutcome.SPAWNED

    with patch.object(host.session, "save_last_user_content", wraps=host.session.save_last_user_content) as mock_save:
        finished = finish_native_audio_stt_fallback(host, SttFallbackResult("spoken words", None))
    assert finished is StreamErrorOutcome.SPAWNED
    user_rows = [m for m in host.session.messages if m.get("role") == "user"]
    assert len(user_rows) == 1
    expected_content = [{"type": "text", "text": "typed query\nspoken words"}, image_part]
    assert user_rows[0]["content"] == expected_content
    assert "input_audio" not in str(host.session.messages)
    mock_save.assert_called_once_with(expected_content)
    host.session.db.add_message.assert_not_called()
    host._tool_calling.spawn_llm_worker.assert_called_once()


def test_native_audio_stt_fallback_stop_does_not_spawn_chat():
    """Stop during fallback STT aborts the turn so late delivery drops the result and does not spawn."""
    from plugin.chatbot.tool_loop import try_native_audio_stt_fallback
    from plugin.chatbot.tool_loop_actions import TurnController, abort_turn

    host = MagicMock()
    host.audio_wav_path = "/fake/a.wav"
    turn = TurnController(host.session)
    turn.alive = True
    turn.session = host.session
    turn.same_messages = MagicMock(return_value=True)
    turn.batcher = None
    turn.queue = queue.Queue()
    turn.text_model = "chat-model"
    turn.endpoint = "https://example"
    turn.active_query_text = "hello"
    turn.active_client = MagicMock()
    turn.active_max_tokens = 100
    turn.active_tools = []
    host._turn = turn

    captured_cb: list[Any] = []

    def _capture(_path, _model, on_done):
        captured_cb.append(on_done)
        return True

    host._voice.start_stt_worker.side_effect = _capture
    with _audio_fallback_patches():
        started = try_native_audio_stt_fallback(host, "unsupported modality: audio")

    assert started is StreamErrorOutcome.SPAWNED
    assert len(captured_cb) == 1
    abort_turn(host)
    captured_cb[0](None, "spoken words", None)

    assert turn.queue.empty()
    host._tool_calling.spawn_llm_worker.assert_not_called()
    texts = [str(call.args[0]) for call in host._append_response.call_args_list]
    assert any("Falling back to STT" in text for text in texts)
    assert not any("No speech detected" in text for text in texts)


def test_native_audio_stt_fallback_does_not_write_after_session_swap(test_instance):
    from plugin.chatbot.tool_loop_actions import abort_turn, current_turn

    test_instance.audio_wav_path = "/fake/path/audio.wav"
    old_session = test_instance.session
    audio_content = [{"type": "input_audio"}]
    old_session.messages.append({"role": "user", "content": audio_content})

    live = current_turn(test_instance)
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_query_text = "hello"
    test_instance.spawn_llm_worker = MagicMock()
    test_instance._voice = MagicMock()
    test_instance._voice.start_stt_worker = MagicMock(return_value=True)

    new_session = MockSession()
    new_snapshot = list(new_session.messages)

    with (
        patch("plugin.chatbot.tool_loop.get_text_model", return_value="chat-model"),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://example"),
        patch("plugin.chatbot.tool_loop.get_stt_model", return_value="stt-model"),
        patch("plugin.chatbot.tool_loop.set_native_audio_support"),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
    ):
        started = test_instance._handle_stream_error("unsupported modality: audio")

    assert started is StreamErrorOutcome.SPAWNED
    test_instance.session = new_session
    abort_turn(test_instance)

    res = test_instance._handle_stream_error(SttFallbackResult("spoken words", None))

    assert res is StreamErrorOutcome.END
    assert new_session.messages == new_snapshot
    assert old_session.messages[-1]["content"] == audio_content
    test_instance.spawn_llm_worker.assert_not_called()


@pytest.mark.parametrize("reason", ["messages_replaced", "closed_by_document"])
def test_finish_native_audio_stt_fallback_exits_when_live_turn_cannot_write(test_instance, reason):
    """finish_native_audio_stt_fallback guards via running_turn even when the turn is still alive."""
    old_session = test_instance.session
    audio_content = [{"type": "input_audio"}]
    old_session.messages.append({"role": "user", "content": audio_content})
    before = list(old_session.messages)

    live = current_turn(test_instance)
    live.queue = queue.Queue()
    live.batcher = None
    live.active_client = MagicMock()
    live.active_query_text = "hello"
    test_instance.spawn_llm_worker = MagicMock()

    if reason == "messages_replaced":
        old_session.messages = list(old_session.messages)
    else:
        live.closed_by_document = True

    assert live.alive is True
    res = finish_native_audio_stt_fallback(test_instance, SttFallbackResult("spoken words", None))

    assert res is StreamErrorOutcome.END
    assert old_session.messages == before
    test_instance.spawn_llm_worker.assert_not_called()


def test_stream_error_image_strip_uses_turn_session(test_instance):
    old_session = test_instance.session
    old_image_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "describe the image"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }
    old_session.messages.append(old_image_msg)
    old_session.db = MagicMock()

    new_session = MockSession()
    new_image_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "new describe the image"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}},
        ],
    }
    new_session.messages.append(new_image_msg)
    new_session.db = MagicMock()

    test_instance.session = new_session

    with (
        patch.object(old_session, "save_last_user_content", wraps=old_session.save_last_user_content) as mock_old_save,
        patch.object(new_session, "save_last_user_content", wraps=new_session.save_last_user_content) as mock_new_save,
        patch("plugin.chatbot.tool_loop.get_text_model", return_value="gpt-oss-20b:nitro"),
        patch("plugin.chatbot.tool_loop.get_current_endpoint", return_value="https://openrouter.ai/api"),
        patch("plugin.chatbot.tool_loop.set_native_vision_support") as mock_set_vision,
    ):
        payload = {"message": "No endpoints found that support image input"}
        recovered = test_instance._handle_stream_error(payload)

    assert recovered is StreamErrorOutcome.END
    mock_set_vision.assert_called_once_with("gpt-oss-20b:nitro", "https://openrouter.ai/api", supported=False)
    assert old_session.messages[-1]["content"] == "describe the image"
    mock_old_save.assert_called_once_with("describe the image")
    assert isinstance(new_session.messages[-1]["content"], list)
    mock_new_save.assert_not_called()


def test_do_send_skip_append_user_does_not_append_audio_row(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    test_instance.audio_wav_path = "/fake/path/audio.wav"
    test_instance.session.refresh_document_context(MagicMock(), test_instance.ctx)

    msg_count_before = len(test_instance.session.messages)
    last_msg_before = dict(test_instance.session.messages[-1])

    test_instance._do_send_chat_with_tools("peer body", MagicMock(), "writer", skip_append_user=True)

    assert len(test_instance.session.messages) == msg_count_before
    assert test_instance.session.messages[-1] == last_msg_before
    assert not any("peer body" in r for r in test_instance.responses)
    assert test_instance.audio_wav_path == "/fake/path/audio.wav"


def test_slash_sidebar_only_sends_empty_tool_list(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.return_value = [{"function": {"name": "apply_content"}}]
    captured: list[list] = []

    turn = current_turn(test_instance)
    assert turn is not None
    turn.slash_sidebar_only = True

    def mock_drain(*_args, **kwargs):
        kwargs["on_drain_started"]()

    def capture_spawn(_q, _client, _max_tokens, tools, _round_num):
        captured.append(tools)

    with (
        patch("plugin.chatbot.tool_loop.run_stream_drain_loop", side_effect=mock_drain),
        patch.object(test_instance, "spawn_llm_worker", side_effect=capture_spawn),
    ):
        test_instance._do_send_chat_with_tools("translate", MagicMock(), "writer")

    mock_get_tools.get_schemas.assert_not_called()
    assert captured == [[]]


def test_do_send_computes_tool_schemas_once_at_start(test_instance, mock_get_tools):
    schemas = [{"function": {"name": "apply_content"}}]
    mock_get_tools.get_schemas.return_value = schemas
    test_instance.cached_doc_type = "writer"
    test_instance.cached_uno_services = frozenset({"com.sun.star.text.TextDocument"})
    turn = current_turn(test_instance)
    assert turn is not None
    captured: list[list] = []

    def mock_drain(*_args, **kwargs):
        kwargs["on_drain_started"]()

    def capture_spawn(_q, _client, _max_tokens, tools, _round_num):
        captured.append(tools)

    with (
        patch("plugin.chatbot.tool_loop.run_stream_drain_loop", side_effect=mock_drain),
        patch.object(test_instance, "spawn_llm_worker", side_effect=capture_spawn),
    ):
        test_instance._do_send_chat_with_tools("hello", turn.model, "writer")

    mock_get_tools.get_schemas.assert_called_once_with(
        "openai",
        doc_type="writer",
        uno_services_supported=frozenset({"com.sun.star.text.TextDocument"}),
        ctx=test_instance.ctx,
        doc=turn.model,
    )
    assert captured == [schemas]


def test_do_send_aborts_when_initial_schema_fetch_fails(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.side_effect = RuntimeError("boom")
    turn = current_turn(test_instance)
    assert turn is not None
    msgs_before = list(test_instance.session.messages)

    with (
        patch("plugin.chatbot.tool_loop.run_stream_drain_loop") as mock_drain,
        patch.object(test_instance, "spawn_llm_worker") as mock_spawn,
    ):
        test_instance._do_send_chat_with_tools("hello", turn.model, "writer")

    mock_drain.assert_not_called()
    mock_spawn.assert_not_called()
    assert any("Failed to load tools" in r for r in test_instance.responses)
    assert send_outcome_terminal_display(test_instance) == "Error"
    assert test_instance.session.messages == msgs_before


def test_refresh_active_tools_keeps_previous_list_on_error(test_instance, mock_get_tools):
    previous = [{"function": {"name": "apply_content"}}]
    turn = current_turn(test_instance)
    assert turn is not None
    turn.active_tools = previous
    mock_get_tools.get_schemas.side_effect = RuntimeError("boom")

    test_instance.refresh_active_tools_for_session()

    assert turn.active_tools == previous


def test_slash_sidebar_only_refresh_keeps_empty_tools(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.return_value = [{"function": {"name": "apply_content"}}]

    turn = current_turn(test_instance)
    assert turn is not None
    turn.slash_sidebar_only = True
    turn.active_tools = []

    test_instance.refresh_active_tools_for_session()

    mock_get_tools.get_schemas.assert_not_called()
    assert turn.active_tools == []


def test_stream_error_keeps_drain_only_for_spawned():
    assert stream_error_keeps_drain(StreamErrorOutcome.SPAWNED) is True
    assert stream_error_keeps_drain(StreamErrorOutcome.NOT_HANDLED) is False
    assert stream_error_keeps_drain(StreamErrorOutcome.END) is False


def test_connection_lost_after_tokens_history_row(test_instance):
    with patch("plugin.chatbot.tool_loop.get_config", return_value=False):
        payload = format_error_payload(NetworkError("Connection lost", code="CONNECTION_LOST"))

        # Tokens: fold_chunk "Hello " then "world"
        session = ChatSession(system_prompt="Sys")
        test_instance.session = session
        turn = begin_send_turn(test_instance)
        assert turn.fold_chunk(test_instance, "Hello ")
        assert turn.fold_chunk(test_instance, "world")
        session.db = MagicMock()

        test_instance._handle_stream_error(payload)

        assistant_rows = [m for m in session.messages if m.get("role") == "assistant"]
        assert len(assistant_rows) == 1
        committed = assistant_rows[0]
        assert committed["content"] == "Hello world\n[API error: Connection lost]"
        assert "_open_transcript" not in committed
        assert "tool_calls" not in committed
        assert any(m.get("content") == "Hello world\n[API error: Connection lost]" for m in messages_for_llm(session))
        assert not any(m.get("content") == "Hello world" for m in session.messages)
        session.db.add_message.assert_called_once_with("assistant", "Hello world\n[API error: Connection lost]")
        assert any("[API error: Connection lost]" in r for r in test_instance.responses)


def test_connection_lost_stripper_tail_history_row(test_instance):
    with patch("plugin.chatbot.tool_loop.get_config", return_value=False):
        payload = format_error_payload(NetworkError("Connection lost", code="CONNECTION_LOST"))

        # Stripper: leftover unclosed tag in stripper before error
        session = ChatSession(system_prompt="Sys")
        test_instance.session = session
        turn = begin_send_turn(test_instance)
        shown = turn.stripper.feed("Hello <b")
        assert shown == "Hello "
        turn.fold_chunk(test_instance, shown)
        test_instance._handle_stream_error(payload)
        assistant_rows = [m for m in session.messages if m.get("role") == "assistant"]
        assert len(assistant_rows) == 1
        assert assistant_rows[0]["content"] == "Hello <b\n[API error: Connection lost]"


def test_production_loop_zero_tool_edit_reply_ends_turn(test_instance):
    from plugin.chatbot.tool_loop_actions import ToolLoopEffectInterpreter
    from plugin.framework.async_stream import StreamQueueKind

    query = "Rewrite this paragraph to be concise."
    session = ChatSession(system_prompt="Sys")
    session.add_user_message(query)
    test_instance.session = session
    test_instance.cached_doc_type = "writer"
    test_instance._tool_loop_interpreter = ToolLoopEffectInterpreter(test_instance)
    begin_send_turn(test_instance)
    _prime_active_tool_loop(test_instance)
    turn = current_turn(test_instance)
    turn.active_tools = [{"type": "function", "function": {"name": "apply_content"}}]
    turn.active_query_text = query
    test_instance._sm_state = ToolLoopState(
        round_num=0,
        pending_tools=[],
        max_rounds=8,
    )
    test_instance._tool_calling.spawn_llm_worker = MagicMock()
    test_instance._tool_calling.refresh_active_tools_for_session = MagicMock()

    exit_loop = test_instance._tool_calling._handle_stream_completion(
        (StreamQueueKind.STREAM_DONE, {"content": "<p>Concise text.</p>", "tool_calls": None})
    )

    assert exit_loop is True
    test_instance._tool_calling.spawn_llm_worker.assert_not_called()
    assert test_instance._sm_state.round_num == 0
    assert [
        (m["role"], m.get("content")) for m in session.messages if m["role"] != "system"
    ] == [("user", query), ("assistant", "<p>Concise text.</p>")]


def test_do_send_pins_writer_selection(test_instance, mock_get_tools):
    from plugin.framework.tool import SelectionPin

    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "google/gemini-3.8-flash",
        "api_key": "test-key",
        "chat_max_tool_rounds": 1,
    }
    snap = MagicMock()
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
        patch("plugin.doc.text_helpers.selection_cursor_snapshot", return_value=snap),
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "writer")

    turn = current_turn(test_instance)
    assert isinstance(turn.selection_pin, SelectionPin)
    assert turn.selection_pin.range is snap
    assert test_instance.session.refresh_calls[-1][2] is snap


def test_do_send_calc_has_no_pin(test_instance, mock_get_tools):
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()
    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "google/gemini-3.8-flash",
        "api_key": "test-key",
        "chat_max_tool_rounds": 1,
    }
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch("plugin.framework.client.model_fetcher.has_native_vision", return_value=False),
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "calc")

    turn = current_turn(test_instance)
    assert turn.selection_pin is None
    assert test_instance.session.refresh_calls[-1][2] is None


def _send_with_keystore(test_instance, mock_get_tools, fake_keystore, *, locked: bool, on_get=None):
    import threading
    from plugin.framework import config as fw_config, keystore
    from plugin.framework.client import model_fetcher
    from plugin.framework.queue_executor import main

    url = "https://openrouter.ai/api"
    fw_config.save({"endpoint": url, "text_model": "vendor/cold-vision-model"})
    fw_config.save({"api_keys_by_endpoint": {url: "sk-1"}})
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = locked

    reads: list[bool] = []

    def record_get(name: str) -> None:
        reads.append(main.is_current())
        if on_get is not None:
            on_get(name)

    fake_keystore.on_get = record_get
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()

    real_get_config = fw_config.get_config

    def get_config_wrapper(key: str) -> Any:
        if key == "chatbot.max_tool_rounds":
            return 8
        return real_get_config(key)

    with (
        patch("plugin.chatbot.tool_loop.get_api_config", side_effect=fw_config.get_api_config),
        patch("plugin.framework.config.get_config", side_effect=get_config_wrapper),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        patch.object(model_fetcher, "run_in_background") as bg_lookup,
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "writer")

    assert bg_lookup.call_count == 0
    assert reads == []

    q: queue.Queue[Any] = queue.Queue()
    batched = BatchingStreamQueue(q, 0.05)
    with _worker_env(auto_compact=False) as (captured, client, _mock_compact):
        client.config = test_instance.client.config
        current_turn(test_instance).queue = q
        test_instance.spawn_llm_worker(batched, client, 128, [], 0)
        worker_fn = captured["fn"]
        t = threading.Thread(target=worker_fn)
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()

    items: list[Any] = []
    while not q.empty():
        items.append(q.get_nowait())
    return reads, items, client


def test_send_reads_locked_keyring_once_off_main_thread(test_instance, mock_get_tools, fake_keystore):
    from plugin.framework.send_cancellation import SendCancellation

    scope = SendCancellation()
    test_instance._send_cancellation = scope
    reads, items, client = _send_with_keystore(test_instance, mock_get_tools, fake_keystore, locked=True)
    assert reads == [False]
    assert fake_keystore.last_cancel is scope
    assert client.stream_request_with_tools.call_count == 0
    errors = [item for item in items if item and item[0] == StreamQueueKind.ERROR]
    assert len(errors) == 1
    assert errors[0][1]["code"] == "keyring_locked"


def test_send_reads_unlocked_keyring_once_off_main_thread(test_instance, mock_get_tools, fake_keystore):
    from plugin.framework.send_cancellation import SendCancellation

    scope = SendCancellation()
    test_instance._send_cancellation = scope
    reads, items, client = _send_with_keystore(test_instance, mock_get_tools, fake_keystore, locked=False)
    assert reads == [False]
    assert fake_keystore.last_cancel is scope
    assert client.stream_request_with_tools.call_count == 1
    assert client.config["api_key"] == "sk-1"


def test_stop_during_unlock_prompt_ends_turn_stopped(test_instance, mock_get_tools, fake_keystore):
    import threading
    from plugin.framework import config as fw_config, keystore

    url = "https://openrouter.ai/api"
    fw_config.save({"endpoint": url, "text_model": "vendor/cold-vision-model"})
    fw_config.save({"api_keys_by_endpoint": {url: "sk-1"}})
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = True

    stop_flag = {"stopped": False}

    def stop_during_prompt(_name: str) -> None:
        stop_flag["stopped"] = True

    fake_keystore.on_get = stop_during_prompt
    mock_get_tools.get_schemas.return_value = []
    test_instance._start_tool_calling_async = MagicMock()

    real_get_config = fw_config.get_config

    def get_config_wrapper(key: str) -> Any:
        if key == "chatbot.max_tool_rounds":
            return 8
        return real_get_config(key)

    with (
        patch("plugin.chatbot.tool_loop.get_api_config", side_effect=fw_config.get_api_config),
        patch("plugin.framework.config.get_config", side_effect=get_config_wrapper),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
    ):
        test_instance._do_send_chat_with_tools("hello", MagicMock(), "writer")

    q: queue.Queue[Any] = queue.Queue()
    batched = BatchingStreamQueue(q, 0.05)
    with _worker_env(auto_compact=False) as (captured, client, _mock_compact):
        client.config = test_instance.client.config
        client.stopped.side_effect = lambda: stop_flag["stopped"]
        current_turn(test_instance).queue = q
        test_instance.spawn_llm_worker(batched, client, 128, [], 0)
        t = threading.Thread(target=captured["fn"])
        t.start()
        t.join(timeout=10)
        assert not t.is_alive()

    items: list[Any] = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items == [(StreamQueueKind.STOPPED,)]
    assert client.stream_request_with_tools.call_count == 0


def test_early_setup_errors_restore_query_unless_peer(test_instance, mock_get_tools):
    from plugin.framework.errors import UnoObjectError

    # 1. Bad API settings
    with patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(False, "Missing API key")):
        test_instance._do_send_chat_with_tools("my question", MagicMock(), "writer")
    assert test_instance.restored_queries == ["my question"]

    # 2. Failed tool schema fetch (slash command restores command text, not expanded prompt)
    test_instance.restored_queries.clear()
    mock_get_tools.get_schemas.side_effect = RuntimeError("boom")
    test_instance._do_send_chat_with_tools(
        "expanded prompt",
        MagicMock(),
        "writer",
        user_transcript_text="/summarize",
    )
    assert test_instance.restored_queries == ["/summarize"]

    # 3. Document closed (UnoObjectError)
    test_instance.restored_queries.clear()
    mock_get_tools.get_schemas.side_effect = None
    mock_get_tools.get_schemas.return_value = [{"name": "test_tool"}]
    with patch.object(test_instance.session, "refresh_document_context", side_effect=UnoObjectError("closed")):
        test_instance._do_send_chat_with_tools("read me", MagicMock(), "writer")
    assert test_instance.restored_queries == ["read me"]

    # 4. Generic document read error
    test_instance.restored_queries.clear()
    with patch.object(test_instance.session, "refresh_document_context", side_effect=RuntimeError("disk err")):
        test_instance._do_send_chat_with_tools("read me too", MagicMock(), "writer")
    assert test_instance.restored_queries == ["read me too"]

    # Peer sends (skip_append_user=True) never cleared Ask, so must not restore into it.
    test_instance.restored_queries.clear()
    with patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(False, "Missing API key")):
        test_instance._do_send_chat_with_tools(
            "peer body",
            MagicMock(),
            "writer",
            skip_append_user=True,
        )
    assert test_instance.restored_queries == []


def test_missing_api_key_for_hosted_provider_restores_query_before_user_row(
    test_instance, mock_get_tools, monkeypatch
):
    from plugin.framework import config as fw_config

    url = "https://openrouter.ai/api"
    fw_config.save({"endpoint": url, "text_model": "openai/gpt-4o", "api_keys_by_endpoint": {url: ""}})
    test_instance._start_tool_calling_async = MagicMock()
    monkeypatch.setattr(
        fw_config,
        "get_api_key_for_endpoint",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("keystore read on UI thread")),
    )

    real_get_config = fw_config.get_config

    def get_config_wrapper(key: str) -> Any:
        if key == "chatbot.max_tool_rounds":
            return 8
        return real_get_config(key)

    # First block uses the real get_api_config and unpatched has_api_key_for_endpoint.
    with (
        patch("plugin.chatbot.tool_loop.get_api_config", side_effect=fw_config.get_api_config),
        patch("plugin.framework.config.get_config", side_effect=get_config_wrapper),
        patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
        patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
    ):
        test_instance._do_send_chat_with_tools("my question", MagicMock(), "writer")

    assert test_instance.restored_queries == ["my question"]
    assert send_outcome_terminal_display(test_instance) == "Error"
    assert any("openrouter" in r.lower() and "no api key configured" in r.lower() for r in test_instance.responses)
    assert [m for m in test_instance.session.messages if m.get("role") == "user"] == []
    test_instance._start_tool_calling_async.assert_not_called()

    def _send_without_key(cfg: dict[str, Any], query: str, **kwargs: Any) -> None:
        test_instance.restored_queries.clear()
        with (
            patch("plugin.chatbot.tool_loop.get_api_config", return_value=cfg),
            patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
            patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=False),
            patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
        ):
            test_instance._do_send_chat_with_tools(query, MagicMock(), "writer", **kwargs)

    api_config = {
        "endpoint": url,
        "model": "openai/gpt-4o",
        "is_openwebui": False,
        "is_openrouter": True,
        "chat_max_tool_rounds": 1,
    }
    # Slash command restores typed command text, not expanded prompt.
    _send_without_key(api_config, "expanded prompt", user_transcript_text="/summarize")
    assert test_instance.restored_queries == ["/summarize"]

    # Peer sends (skip_append_user=True) never cleared Ask, so must not restore into it.
    _send_without_key(api_config, "peer body", skip_append_user=True)
    assert test_instance.restored_queries == []

    # Explicit is_openrouter proxy with no key also restores the query.
    proxy_config = {
        "endpoint": "https://proxy.example/v1",
        "model": "openai/gpt-4o",
        "is_openwebui": False,
        "is_openrouter": True,
        "chat_max_tool_rounds": 1,
    }
    _send_without_key(proxy_config, "proxy question")
    assert test_instance.restored_queries == ["proxy question"]


@pytest.mark.parametrize(
    "case",
    ["bad_config", "missing_key", "no_tools", "uno_error", "doc_error"],
)
def test_peer_setup_errors_persist_single_assistant_reply(test_instance, mock_get_tools, case):
    from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, fold_transcript_chunk
    from plugin.framework.errors import UnoObjectError

    session = ChatSession("peer-err-session")
    db = MagicMock()
    session.db = db
    session.add_user_message("peer body")
    test_instance.session = session
    begin_send_turn(test_instance)

    # Simulate the rich-text sidebar folding the error banner into an open row
    # during _fail_send so persist_assistant_on_turn replaces it instead of
    # leaving a duplicate assistant row.
    def _append_and_fold(text, is_thinking=False, role="assistant", *, literal=False):
        test_instance.responses.append(text)
        fold_transcript_chunk(session, text, role)

    test_instance._append_response = _append_and_fold

    api_config = {
        "endpoint": "https://openrouter.ai/api",
        "model": "openai/gpt-4o",
        "is_openwebui": False,
        "is_openrouter": True,
        "chat_max_tool_rounds": 1,
    }
    with ExitStack() as stack:
        stack.enter_context(patch("plugin.chatbot.tool_loop.get_api_config", return_value=api_config))
        stack.enter_context(patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None))
        if case == "bad_config":
            stack.enter_context(
                patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(False, "Bad API config"))
            )
            expected = "[Bad API config]"
        elif case == "missing_key":
            stack.enter_context(patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")))
            stack.enter_context(patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=False))
            expected = "No API key configured"
        elif case == "no_tools":
            stack.enter_context(patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")))
            stack.enter_context(patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True))
            mock_get_tools.get_schemas.side_effect = RuntimeError("tool load failed")
            expected = "[Failed to load tools.]"
        elif case == "uno_error":
            stack.enter_context(patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")))
            stack.enter_context(patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True))
            mock_get_tools.get_schemas.return_value = [{"name": "test_tool"}]
            stack.enter_context(
                patch.object(session, "refresh_document_context", side_effect=UnoObjectError("closed"))
            )
            expected = "[Document closed or unavailable.]"
        else:
            stack.enter_context(patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")))
            stack.enter_context(patch("plugin.chatbot.tool_loop.has_api_key_for_endpoint", return_value=True))
            mock_get_tools.get_schemas.return_value = [{"name": "test_tool"}]
            stack.enter_context(
                patch.object(session, "refresh_document_context", side_effect=RuntimeError("disk err"))
            )
            expected = "[Error reading document: disk err]"

        test_instance._do_send_chat_with_tools("peer body", MagicMock(), "writer", skip_append_user=True)

    assert test_instance.restored_queries == []
    assert [m["role"] for m in session.messages] == ["system", "user", "assistant"]
    reply = session.messages[-1]
    assert not reply.get(OPEN_TRANSCRIPT)
    assert expected in reply["content"]
    assert db.add_message.call_args_list == [
        (("user", "peer body"),),
        (("assistant", reply["content"]),),
    ]
    assert len(test_instance.responses) == 1
    assert send_outcome_terminal_display(test_instance) == "Error"


def test_normal_setup_error_does_not_persist_assistant_reply(test_instance):
    session = ChatSession("normal-err-session")
    db = MagicMock()
    session.db = db
    test_instance.session = session
    begin_send_turn(test_instance)

    with patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(False, "Bad API config")):
        test_instance._do_send_chat_with_tools("user draft", MagicMock(), "writer")

    assert test_instance.restored_queries == ["user draft"]
    assert [m["role"] for m in session.messages] == ["system"]
    db.add_message.assert_not_called()
