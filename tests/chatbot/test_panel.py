# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Unit tests for sidebar query Enter-to-send key classification and send dispose."""

import dataclasses
import logging
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock, patch
import pytest

from plugin.chatbot.panel import (
    ClearButtonListener,
    QueryKeyListener,
    QueryTextListener,
    SendButtonListener,
    StopButtonListener,
    attach_record_mouse_listener,
    notify_record_mouse_pressed,
    notify_record_mouse_released,
    notify_stop_mouse_entered,
    notify_stop_mouse_pressed,
    query_enter_triggers_primary_send,
)
from plugin.chatbot.tool_loop_actions import (
    STOP_LINE,
    abort_turn,
    assign_send_outcome,
    begin_send_turn,
    finalize_sidebar_assistant_response,
    send_outcome_terminal_display,
)
from plugin.chatbot.record_gesture import RecordGesture, hands_free_status_text
from plugin.chatbot.send_state import ButtonAction, SendButtonState, SendEvent, SendEventKind, SendMode
from plugin.framework.queue_executor import MainThread
from plugin.chatbot.sidebar_state import SidebarCompositeState
from plugin.chatbot.audio_recorder_state import AudioRecorderState
from plugin.framework.errors import DocumentDisposedError
from plugin.framework.send_cancellation import SendCancellation
from plugin.bootstrap import BootstrapState


class TestQueryEnterSend:
    def test_enter_without_shift_triggers(self):
        assert query_enter_triggers_primary_send(1280, 0)

    @pytest.mark.parametrize(
        "value, value_2",
        [
            pytest.param(1280, 1, id="test_shift_enter_does_not_trigger"),
            pytest.param(1279, 0, id="test_non_return_key_ignored"),
        ],
    )
    def test_shift_enter_does_not_trigger(self, value, value_2):
        assert not (query_enter_triggers_primary_send(value, value_2))

    def test_shift_with_other_modifiers(self):
        assert not (query_enter_triggers_primary_send(1280, 1 | 2))


def _live_bus_callbacks(bus: Any, event: str) -> list[Any]:
    subs = bus._subscribers.get(event) or []
    live: list[Any] = []
    for entry in subs:
        resolved = bus._deref(entry)
        if resolved is not None:
            live.append(resolved)
    return live


def _make_send_listener() -> SendButtonListener:
    with patch("plugin.framework.config.get_config", return_value=""):
        with patch("plugin.chatbot.audio_recorder.AudioRecorder.is_supported", return_value=True):
            session = MagicMock(history_notice="")
            session.messages = [{"role": "system", "content": "test"}]
            listener = SendButtonListener(
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                MagicMock(),
                session,
            )
    # Own queue: another test's leftover thread (e.g. the 1 s settings
    # debounce Timer) can post into main mid-test,
    # adding to ``posted`` or taking process_queue()'s one turn. A mock ctx
    # gives a mock AsyncCallback, so posts queue as they did on main.
    listener.queue_executor = MainThread(MagicMock())
    return listener


class _FakeStatusControl:
    def __init__(self, text: str = "") -> None:
        self._text = text

    def getText(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        self._text = text


class _AskBox:
    """In-memory Ask control for restore and button-label tests."""

    def __init__(self, text: str = "") -> None:
        self._text = text
        self.writes = 0
        self.selection: Any = None

    def getText(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        self.writes += 1
        self._text = text

    def setSelection(self, selection: Any) -> None:
        self.selection = selection

    def getModel(self) -> Any:
        return self

    @property
    def Text(self) -> str:
        return self._text

    @Text.setter
    def Text(self, text: str) -> None:
        self._text = text


class TestGrammarStatusDocType:
    def test_non_writer_sidebar_ignores_grammar_bus(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "calc"
        listener._on_grammar_status(phase="request", preview="Hello", length=5, result="LLM request")
        listener.status_control.setText.assert_not_called()

    def test_writer_sidebar_shows_grammar_status(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        with patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True):
            listener._on_grammar_status(phase="failed", preview="sample", length=6, result="API error")
        listener.status_control.setText.assert_called_once_with("Grammar: failed 'sample' len 6: API error")

    def test_cleared_phase_empties_grammar_status(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.status_control = _FakeStatusControl("Grammar: failed 'sample' len 6: API error")
        listener._on_grammar_status(phase="cleared", preview="", length=0, result="")
        assert listener.status_control.getText() == ""

    def test_cleared_phase_preserves_non_grammar_status(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.status_control = _FakeStatusControl("Ready")
        listener._on_grammar_status(phase="cleared", preview="", length=0, result="")
        assert listener.status_control.getText() == "Ready"

    def test_failed_with_grammar_off_not_shown_and_clears_leftover(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.status_control = _FakeStatusControl("Grammar: checking…")
        with patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=False):
            listener._on_grammar_status(phase="failed", preview="sample", length=6, result="API error")
        assert listener.status_control.getText() == ""

    def test_done_with_grammar_off_not_shown_and_clears_leftover(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.status_control = _FakeStatusControl("Grammar: checking…")
        with patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=False):
            listener._on_grammar_status(phase="done", preview="sample", length=6, result="0 issues")
        assert listener.status_control.getText() == ""

    def test_calc_sidebar_ignores_cleared_phase(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "calc"
        listener.status_control = _FakeStatusControl("Grammar: stale")
        listener._on_grammar_status(phase="cleared", preview="", length=0, result="")
        assert listener.status_control.getText() == "Grammar: stale"

    def test_cleared_phase_while_busy(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.sidebar_state = dataclasses.replace(
            listener.sidebar_state,
            send=dataclasses.replace(listener.sidebar_state.send, mode=SendMode.BUSY),
        )
        listener.status_control = _FakeStatusControl("Grammar: stale")
        listener._on_grammar_status(phase="cleared", preview="", length=0, result="")
        assert listener.status_control.getText() == ""

        listener.status_control = _FakeStatusControl("Connecting to AI (tools=True)...")
        listener._on_grammar_status(phase="cleared", preview="", length=0, result="")
        assert listener.status_control.getText() == "Connecting to AI (tools=True)..."


@pytest.fixture(autouse=False)
def _run_posts_inline():
    with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **k: fn(*a)):
        yield


@pytest.mark.usefixtures("_run_posts_inline")
class TestHttpServerStatusEvents:
    def test_server_started_updates_status_line(self) -> None:
        listener = _make_send_listener()
        listener._events._on_http_server_started(url="http://127.0.0.1:8765/mcp")
        listener.status_control.setText.assert_called_once_with("MCP server started http://127.0.0.1:8765/mcp")

    def test_server_stopped_updates_status_line(self) -> None:
        listener = _make_send_listener()
        listener._events._on_http_server_stopped(reason="shutdown")
        listener.status_control.setText.assert_called_once_with("MCP server stopped")

    def test_server_started_ignored_when_busy(self) -> None:
        listener = _make_send_listener()
        listener.sidebar_state = dataclasses.replace(
            listener.sidebar_state,
            send=dataclasses.replace(listener.sidebar_state.send, mode=SendMode.BUSY),
        )
        listener._events._on_http_server_started(url="http://127.0.0.1:8765/mcp")
        listener.status_control.setText.assert_not_called()

    def test_server_events_ignored_after_teardown(self) -> None:
        listener = _make_send_listener()
        listener._panel_teardown = True
        listener._events._on_http_server_started(url="http://127.0.0.1:8765/mcp")
        listener._events._on_http_server_stopped(reason="shutdown")
        listener.status_control.setText.assert_not_called()


class TestSidebarModeFinishApplies:
    def _listener(self) -> MagicMock:
        from plugin.chatbot.chat_sidebar_mode import (
            CHAT_MODE_BRAINSTORMING,
            SidebarModeController,
            SidebarModeFlags,
        )

        listener = MagicMock()
        listener.sidebar_mode_flags = SidebarModeFlags(include_brainstorming=True, include_writing_plan=True, include_ppt_master=True)
        listener.chat_mode_selector = MagicMock()
        listener.apply_sidebar_mode = MagicMock()
        listener._mode_topic = "Kitchen remodel"
        listener._active_mode = CHAT_MODE_BRAINSTORMING
        listener._sidebar_mode = SidebarModeController(listener)
        return listener

    def test_saved_spec_keeps_topic_and_applies_writing_plan(self) -> None:
        from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_BRAINSTORMING, CHAT_MODE_WRITING_PLAN

        listener = self._listener()
        with patch("plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags") as mock_set:
            listener._sidebar_mode.on_mode_finished(CHAT_MODE_BRAINSTORMING, {"spec_saved": True})
        assert listener._mode_topic == "Implement the saved spec: Kitchen remodel"
        assert listener._active_mode == CHAT_MODE_WRITING_PLAN
        assert mock_set.call_args[0][1] == CHAT_MODE_WRITING_PLAN
        listener.apply_sidebar_mode.assert_called_once_with(CHAT_MODE_WRITING_PLAN)

    def test_brainstorm_without_spec_applies_chat(self) -> None:
        from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_BRAINSTORMING, CHAT_MODE_CHAT

        listener = self._listener()
        with patch("plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags"):
            listener._sidebar_mode.on_mode_finished(CHAT_MODE_BRAINSTORMING, {"spec_saved": False})
        listener.apply_sidebar_mode.assert_called_once_with(CHAT_MODE_CHAT)

    def test_writing_plan_and_ppt_finish_apply_chat(self) -> None:
        from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT, CHAT_MODE_PPT_MASTER, CHAT_MODE_WRITING_PLAN

        for mode_key in (
            CHAT_MODE_WRITING_PLAN,
            CHAT_MODE_PPT_MASTER,
        ):
            listener = self._listener()
            with patch("plugin.chatbot.chat_sidebar_mode.set_selector_mode_with_flags"):
                listener._sidebar_mode.on_mode_finished(mode_key, {})
            listener.apply_sidebar_mode.assert_called_once_with(CHAT_MODE_CHAT)


class TestSendDispose:
    def test_disposing_shuts_down_the_retained_cli(self) -> None:
        listener = _make_send_listener()
        scope = SendCancellation()
        order: list[str] = []
        scope.register_on_cancel(lambda: order.append("cancel"))
        listener._send_cancellation = scope
        backend = MagicMock()
        backend.shutdown.side_effect = lambda: order.append("shutdown")
        listener._acp_backend = backend
        listener._acp_backend_id = "hermes"
        listener.disposing(None)
        assert order == ["cancel", "shutdown"]
        assert listener._acp_backend is None
        assert listener._acp_backend_id is None

    def test_disposing_cancels_in_flight_send(self) -> None:
        listener = _make_send_listener()
        scope = SendCancellation()
        listener._send_cancellation = scope
        assert not (scope.is_cancelled())
        listener.disposing(None)
        assert scope.is_cancelled()
        assert listener._stop_requested_fallback
        assert listener.ctx is None

    def test_disposing_without_active_send_still_latches_stop(self) -> None:
        listener = _make_send_listener()
        listener._send_cancellation = None
        listener.disposing(None)
        assert listener._stop_requested_fallback
        assert listener.ctx is None

    def test_disposing_stops_speech(self) -> None:
        listener = _make_send_listener()
        with patch("plugin.audio.tts_service.stop_speech") as mock_stop_speech:
            listener.disposing(None)
            mock_stop_speech.assert_called_once()

    def test_disposing_stops_the_microphone_and_leaves_stop_rec(self) -> None:
        listener = _make_send_listener()
        listener.audio_recorder = MagicMock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.RECORDING, False, False, True),
            tool_loop=None,
        )
        send_model = MagicMock()
        send_model.Label = "Stop Rec"
        listener.send_control.getModel.return_value = send_model
        listener.disposing(None)
        assert listener._panel_teardown is True
        listener.audio_recorder.cleanup.assert_called()
        assert listener.sidebar_state.send.is_recording is False
        assert send_model.Label != "Stop Rec"
        assert listener.ctx is None

    def test_drain_after_dispose_skips_status_tts_and_sticky(self) -> None:
        listener = _make_send_listener()
        listener._do_send = MagicMock()
        listener.session.messages = [{"role": "assistant", "content": "hello"}]
        assign_send_outcome(listener, "ready")
        listener._panel_teardown = True
        listener._voice._sticky_restart_pending = True
        listener._record_gesture = RecordGesture(sticky=True)
        listener.audio_recorder = MagicMock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        listener.status_control.setText.reset_mock()
        with (
            patch("plugin.audio.tts_service.speak_text_async") as speak,
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
        ):
            listener._run_send_drain()
        speak.assert_not_called()
        listener.audio_recorder.start_recording.assert_not_called()
        listener.status_control.setText.assert_not_called()

    def test_disposing_finishes_pending_inline_approval(self) -> None:
        import threading
        import plugin.framework.logging as logging_mod

        listener = _make_send_listener()
        ev = threading.Event()
        listener._events.begin_inline_web_approval("search query", ev)
        assert listener._approval_event is ev
        assert id(listener) in logging_mod._shared()["activity"]["waiting_for_user"]

        listener.disposing(None)

        assert listener._approval_event is None
        assert listener._approval_ui_backup is None
        assert id(listener) not in logging_mod._shared()["activity"]["waiting_for_user"]
        assert ev.is_set()
        assert ev.approved is False

    def test_stop_send_effect_closes_pending_inline_approval(self) -> None:
        import threading
        import plugin.framework.logging as logging_mod

        listener = _make_send_listener()
        send_model = MagicMock()
        stop_model = MagicMock()
        clear_model = MagicMock()
        listener.send_control.getModel.return_value = send_model
        listener.stop_control.getModel.return_value = stop_model
        listener.clear_control = MagicMock()
        listener.clear_control.getModel.return_value = clear_model
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        ev = threading.Event()
        listener._events.begin_inline_web_approval("search query", ev)
        assert listener._approval_event is ev
        assert id(listener) in logging_mod._shared()["activity"]["waiting_for_user"]

        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))

        assert listener._approval_event is None
        assert listener._approval_ui_backup is None
        assert id(listener) not in logging_mod._shared()["activity"]["waiting_for_user"]
        assert ev.is_set()
        assert ev.approved is False
        assert listener._stop_button_action == ButtonAction.IGNORE
        assert listener._clear_button_action == ButtonAction.IGNORE
        assert send_model.Enabled is False
        assert stop_model.Enabled is True

    def test_stop_mouse_pressed_dispatches_on_acp_card_only(self) -> None:
        """Stop mousePressed still cancels on ACP cards, and skips only web-search Change."""
        import threading
        from plugin.chatbot.panel import notify_stop_mouse_pressed

        listener = _make_send_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        listener.dispatch = MagicMock()

        listener._events.begin_inline_web_approval("run shell", threading.Event(), allow_change=False)
        notify_stop_mouse_pressed(listener)
        listener.dispatch.assert_called_once()
        assert listener.dispatch.call_args[0][0].kind == SendEventKind.STOP_CLICKED

        listener.dispatch.reset_mock()
        listener._events.begin_inline_web_approval("search query", threading.Event(), allow_change=True)
        notify_stop_mouse_pressed(listener)
        listener.dispatch.assert_not_called()

    @pytest.mark.parametrize("before", ["", "I will edit the <style> block. "])
    def test_acp_permission_prompt_keeps_literal_command(self, before: str) -> None:
        """ACP permission prompts keep heredoc and HTML-like text intact through _append_response."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

        cmd = "cat <<EOF\nrm -rf ~/Documents\nEOF"
        listener = _make_send_listener()
        listener.session = ChatSession("sys", session_id="acp-literal")
        listener._send_cancellation = None
        listener._acp_backend = None
        listener._acp_backend_id = None
        listener._mcp_off_notice_shown = False
        listener.rich_text_widget = None
        buf = [""]
        model = MagicMock()
        listener.response_control = MagicMock()
        listener.response_control.getModel.return_value = model
        listener.response_control.getText.side_effect = lambda: buf[0]
        listener.response_control.setText.side_effect = lambda v: buf.__setitem__(0, v)
        listener.response_control.insertText.side_effect = lambda _sel, v: buf.__setitem__(0, buf[0] + v)

        begin_send_turn(listener)
        if before:
            listener._append_response(before)

        cb_capture: list[Any] = []
        listener._send_handlers._run_unified_worker_drain_loop = lambda *_a, on_approval_callback=None, **_kw: cb_capture.append(on_approval_callback)  # type: ignore[method-assign]
        with (
            patch("plugin.chatbot.send_handlers.get_backend", return_value=MagicMock()),
            patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=listener.session),
            patch("plugin.chatbot.send_handlers.get_config", side_effect=lambda k, *_a, **_kw: True if k == "agent_backend.prompt_for_permission" else None),
        ):
            listener._send_handlers._do_send_via_agent_backend("hi", MagicMock(), "writer")

        cb_capture[0](("approval_required", cmd + "\nAllow once\nReject", "execute", {}, 1))
        assert listener._approval_event is not None
        assert cmd in buf[0]
        # Abort before closing the card so on_done does not spawn a lane retake
        # thread for a turn with no worker to close the LlmRequestLaneHold.
        abort_turn(listener)
        listener._events.finish_inline_web_approval(False)

    def test_drain_error_after_dispose_skips_closing_line(self) -> None:
        listener = _make_send_listener()
        listener._panel_teardown = True

        def _boom() -> None:
            raise RuntimeError("boom")

        listener._do_send = _boom
        with patch.object(listener, "_project_closing_line") as mock_project:
            listener._run_send_drain()
        mock_project.assert_not_called()

    def test_peer_drain_after_dispose_skips_status(self) -> None:
        listener = _make_send_listener()
        listener._panel_teardown = True
        listener._do_send_extracted_peer = MagicMock()
        listener._voice._sticky_restart_pending = True
        listener._record_gesture = RecordGesture(sticky=True)
        listener.audio_recorder = MagicMock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        listener.status_control.setText.reset_mock()
        listener.start_extracted_peer_send("hello")
        assert "Ready" not in [call.args[0] for call in listener.status_control.setText.call_args_list if call.args]
        listener.status_control.setText.assert_called_once_with("Starting...")
        listener.audio_recorder.start_recording.assert_not_called()

    def test_is_busy_sees_fsm_turn_and_scope(self) -> None:
        from dataclasses import replace
        from plugin.chatbot.tool_loop_actions import TurnController

        listener = _make_send_listener()
        assert listener.is_busy() is False

        listener.sidebar_state = replace(
            listener.sidebar_state,
            send=replace(listener.sidebar_state.send, mode=SendMode.BUSY),
        )
        assert listener.is_busy() is True
        listener.sidebar_state = replace(
            listener.sidebar_state,
            send=replace(listener.sidebar_state.send, mode=SendMode.IDLE),
        )
        assert listener.is_busy() is False

        listener._send_cancellation = SendCancellation()
        assert listener.is_busy() is True
        listener._send_cancellation = None
        assert listener.is_busy() is False

        turn = TurnController(listener.session)
        turn.queue = MagicMock()
        turn.alive = True
        listener._turn = turn
        assert listener.is_busy() is True
        turn.queue = None
        assert listener.is_busy() is False

    def test_in_chat_mode_true_with_no_selector(self) -> None:
        from plugin.chatbot.chat_sidebar_mode import (
            CHAT_MODE_LIBRARIAN,
            set_selector_mode_with_flags,
        )

        listener = _make_send_listener()
        listener.chat_mode_selector = None
        assert listener.in_chat_mode() is True

        selector = MagicMock()
        set_selector_mode_with_flags(selector, CHAT_MODE_LIBRARIAN, listener.sidebar_mode_flags)
        pos = selector.selectItemPos.call_args[0][0]
        selector.getSelectedItemPos.return_value = pos
        listener.chat_mode_selector = selector
        assert listener.in_chat_mode() is False

    def test_disposing_unsubscribes_mcp_on_the_services_bus(self) -> None:
        from plugin.framework.event_bus import EventBus

        local_bus = EventBus()
        other_bus = EventBus()
        services = MagicMock()
        services.events = local_bus
        tools = MagicMock()
        tools.services = services
        with (
            patch("plugin.app.get_tools", return_value=tools),
            patch("plugin.framework.event_bus.get_event_bus", return_value=other_bus),
        ):
            listener = _make_send_listener()
            assert _live_bus_callbacks(local_bus, "mcp:request")
            assert _live_bus_callbacks(local_bus, "mcp:result")
            assert _live_bus_callbacks(local_bus, "http:server_started")
            assert _live_bus_callbacks(local_bus, "http:server_stopped")
            assert _live_bus_callbacks(local_bus, "http:server_failed")
            assert _live_bus_callbacks(local_bus, "mcp:tunnel_failed")
            assert _live_bus_callbacks(local_bus, "mcp:tunnel_synced")
            assert not _live_bus_callbacks(other_bus, "mcp:result")
            assert _live_bus_callbacks(other_bus, "grammar:status")
            listener.disposing(None)
            assert not _live_bus_callbacks(local_bus, "mcp:request")
            assert not _live_bus_callbacks(local_bus, "mcp:result")
            assert not _live_bus_callbacks(local_bus, "http:server_started")
            assert not _live_bus_callbacks(local_bus, "http:server_stopped")
            assert not _live_bus_callbacks(local_bus, "http:server_failed")
            assert not _live_bus_callbacks(local_bus, "mcp:tunnel_failed")
            assert not _live_bus_callbacks(local_bus, "mcp:tunnel_synced")
            assert not _live_bus_callbacks(other_bus, "grammar:status")

    def test_disposing_unsubscribes_when_mcp_and_grammar_share_a_bus(self) -> None:
        from plugin.framework.event_bus import EventBus

        shared = EventBus()
        services = MagicMock()
        services.events = shared
        tools = MagicMock()
        tools.services = services
        with (
            patch("plugin.app.get_tools", return_value=tools),
            patch("plugin.framework.event_bus.get_event_bus", return_value=shared),
        ):
            listener = _make_send_listener()
            listener.disposing(None)
            assert not _live_bus_callbacks(shared, "mcp:request")
            assert not _live_bus_callbacks(shared, "mcp:result")
            assert not _live_bus_callbacks(shared, "http:server_started")
            assert not _live_bus_callbacks(shared, "http:server_stopped")
            assert not _live_bus_callbacks(shared, "http:server_failed")
            assert not _live_bus_callbacks(shared, "mcp:tunnel_failed")
            assert not _live_bus_callbacks(shared, "mcp:tunnel_synced")
            assert not _live_bus_callbacks(shared, "grammar:status")

    def test_off_main_thread_before_bootstrap_defers_mcp_subscribe(self) -> None:
        """Outside URP dispatch builds the panel on a Dummy thread before bootstrap.

        get_tools() would raise BOOTSTRAP_OFF_THREAD there. The MCP subscription
        must be posted to the main thread instead of called inline.
        """
        from plugin.framework.event_bus import EventBus

        from plugin.chatbot.panel_events import PanelEventsController

        local_bus = EventBus()
        grammar_bus = EventBus()
        services = MagicMock()
        services.events = local_bus
        tools = MagicMock()
        tools.services = services
        posted: list[Any] = []
        get_tools = MagicMock(return_value=tools)
        with (
            patch("plugin.app.get_tools", get_tools),
            patch.object(PanelEventsController, "mcp_subscribe_must_defer", return_value=True),
            patch.object(PanelEventsController, "post_to_main", side_effect=posted.append),
            patch("plugin.framework.event_bus.get_event_bus", return_value=grammar_bus),
        ):
            listener = _make_send_listener()
            get_tools.assert_not_called()
            assert _live_bus_callbacks(grammar_bus, "grammar:status")
            assert not _live_bus_callbacks(local_bus, "mcp:request")
            assert len(posted) == 1
            posted[0]()  # what the main thread runs later
            get_tools.assert_called_once()
            assert _live_bus_callbacks(local_bus, "mcp:request")
            assert _live_bus_callbacks(local_bus, "mcp:result")
            listener.disposing(None)
            assert not _live_bus_callbacks(local_bus, "mcp:request")

    @pytest.mark.parametrize(
        ("bootstrap_state", "py_main", "expected"),
        [
            (BootstrapState.INITIALIZED, False, False),
            (BootstrapState.UNINITIALIZED, True, False),
            (BootstrapState.UNINITIALIZED, False, True),
        ],
    )
    def test_mcp_subscribe_must_defer_decision(
        self, bootstrap_state: BootstrapState, py_main: bool, expected: bool
    ) -> None:
        from plugin.chatbot.panel_events import PanelEventsController

        with (
            patch("plugin.bootstrap.bootstrap_initialized", return_value=(bootstrap_state is BootstrapState.INITIALIZED)),
            patch("plugin.framework.queue_executor.MainThread.on_python_main_thread", return_value=py_main),
        ):
            assert PanelEventsController.mcp_subscribe_must_defer() is expected

    def test_deferred_mcp_subscribe_skipped_after_teardown(self) -> None:
        from plugin.chatbot.panel_events import PanelEventsController

        posted: list[Any] = []
        get_tools = MagicMock()
        with (
            patch("plugin.app.get_tools", get_tools),
            patch.object(PanelEventsController, "mcp_subscribe_must_defer", return_value=True),
            patch.object(PanelEventsController, "post_to_main", side_effect=posted.append),
        ):
            listener = _make_send_listener()
            listener.disposing(None)
            posted[0]()
        get_tools.assert_not_called()

    def test_disposing_clears_audio_auto_stop_callbacks(self) -> None:
        listener = _make_send_listener()
        listener.audio_recorder = MagicMock()
        listener.disposing(None)
        listener.audio_recorder.set_auto_stop_callbacks.assert_called_once_with(
            on_auto_stop=None,
            on_silence_progress=None,
            on_error=None,
            on_device_ready=None,
            on_capture_stopped=None,
        )

    def test_mcp_result_after_teardown_does_not_append(self) -> None:
        listener = _make_send_listener()
        listener._panel_teardown = True
        listener._append_response = MagicMock()
        with patch("plugin.framework.queue_executor.main.post") as post:
            listener._events._on_mcp_result(tool="echo", result_snippet="hi")
        post.assert_not_called()
        listener._append_response.assert_not_called()

    def test_mcp_result_when_ctx_cleared_does_not_append(self) -> None:
        listener = _make_send_listener()
        listener.ctx = None
        listener._append_response = MagicMock()
        listener._events._on_mcp_result(tool="echo", result_snippet="hi")
        listener._append_response.assert_not_called()

    def test_mcp_result_queued_before_teardown_skips_ui(self) -> None:
        from plugin.chatbot.tool_loop_actions import TurnController

        listener = _make_send_listener()
        listener._append_response = MagicMock()
        posted: list[Any] = []

        def _capture(fn: Any, *args: Any, **kwargs: Any) -> None:
            posted.append(fn)

        mock_turn = TurnController(MagicMock(), MagicMock())
        mock_turn.alive = True
        listener._last_mcp_turn = {"": mock_turn}

        with (
            patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=mock_turn),
            patch("plugin.framework.queue_executor.main.is_current", return_value=False),
            patch("plugin.framework.thread_guard.get_background_task_name", return_value="mcp"),
            patch("plugin.framework.queue_executor.main.post", side_effect=_capture),
        ):
            listener._events._on_mcp_result(tool="echo", result_snippet="hi")
        assert len(posted) == 1
        listener._panel_teardown = True
        posted[0]()
        listener._append_response.assert_not_called()

    def test_mcp_result_on_live_panel_appends(self) -> None:
        from plugin.chatbot.tool_loop_actions import TurnController

        listener = _make_send_listener()
        listener._append_response = MagicMock()

        mock_turn = TurnController(MagicMock(), MagicMock())
        mock_turn.alive = True
        listener._last_mcp_turn = {"": mock_turn}

        with (
            patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=mock_turn),
            patch("plugin.framework.queue_executor.main.is_current", return_value=True),
            patch("plugin.framework.thread_guard.get_background_task_name", return_value=None),
        ):
            listener._events._on_mcp_result(tool="echo", result_snippet="hi")
        listener._append_response.assert_called_once()
        assert str(listener._append_response.call_args[0][0]).startswith("[MCP Result]")

    def test_audio_callbacks_after_teardown_do_not_touch_ui(self) -> None:
        listener = _make_send_listener()
        listener._panel_teardown = True
        listener.dispatch = MagicMock()
        listener._append_response = MagicMock()
        listener.status_control.setText.reset_mock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.RECORDING, False, False, True),
            tool_loop=None,
        )
        listener._voice.on_audio_auto_stop()
        listener._voice.on_audio_recorder_error("boom")
        listener._voice.on_audio_silence_progress(100)
        listener.dispatch.assert_not_called()
        listener._append_response.assert_not_called()
        listener.status_control.setText.assert_not_called()

    def test_drain_finally_cleanup_on_tts_on_stop(self) -> None:
        from plugin.chatbot.tool_loop_actions import STOP_LINE


        listener = _make_send_listener()
        assign_send_outcome(listener, "ready")
        listener.ctx = MagicMock()
        listener._panel_teardown = False
        listener._send_cancellation = SendCancellation()

        class MockSession:
            def __init__(self, messages):
                self.messages = messages
        session = MockSession(
            messages=[{"role": "assistant", "content": STOP_LINE}]
        )

        listener.cached_doc_type = "writer"
        listener.get_document_model = MagicMock(return_value=MagicMock())
        listener.query_control = MagicMock()
        listener.query_control.getModel.return_value = MagicMock()

        # Test that `_pump_completion` finally block runs drop_turn even when TTS is empty and enabled.
        with patch("plugin.chatbot.panel.update_activity_state"):
            with patch("plugin.framework.config.get_config", return_value=True):
                with patch("plugin.chatbot.panel_voice.session_for_turn", return_value=session):
                    with patch("plugin.chatbot.panel.drop_turn") as mock_drop:
                        with patch("plugin.doc.peer_message.kick_pending_peer_starts") as mock_kick:
                            with patch.object(listener, "dispatch"):
                                with patch.object(listener, "sync_has_text_from_query"):
                                    with patch.object(listener, "_set_status"):
                                        with patch.object(listener._voice, "speak_reply"):
                                            with patch.object(listener._voice, "flush_sticky_restart") as mock_flush:
                                                with patch("plugin.chatbot.panel.SendButtonListener.sync_has_text_from_query"):
                                                    with patch.object(listener, "_do_send"):
                                                        try:
                                                            with patch(
                                                                "plugin.chatbot.panel.SendButtonListener._set_status",
                                                                side_effect=ValueError("fail"),
                                                            ):
                                                                listener._run_send_drain()
                                                        except ValueError:
                                                            pass
                                                mock_drop.assert_called_once_with(listener)
                                                mock_kick.assert_called_once()
                                                mock_flush.assert_called_once()

    def test_drain_during_dispose_keeps_cancelled_scope(self) -> None:
        listener = _make_send_listener()

        def _dispose_mid_send() -> None:
            listener.disposing(None)

        listener._do_send = _dispose_mid_send
        listener._run_send_drain()
        scope = listener._send_cancellation
        assert scope is not None
        assert scope.is_cancelled()

    def test_live_drain_clears_send_cancellation(self) -> None:
        listener = _make_send_listener()
        listener._do_send = MagicMock()
        assign_send_outcome(listener, "ready")
        listener._panel_teardown = False
        with (
            patch("plugin.audio.tts_service.speak_text_async"),
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
        ):
            listener._run_send_drain()
        assert listener._send_cancellation is None

    def test_send_completed_rereads_ask_box(self) -> None:
        listener = _make_send_listener()
        listener._do_send = MagicMock()
        assign_send_outcome(listener, "ready")
        listener._panel_teardown = False
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, True, False, True),
            tool_loop=None,
        )
        with (
            patch("plugin.audio.tts_service.speak_text_async"),
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value="still typing"),
        ):
            listener._run_send_drain()
        assert listener.sidebar_state.send.is_busy is False
        assert listener.sidebar_state.send.has_text is True

    def test_clear_while_busy_drops_the_in_flight_reply(self) -> None:
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import begin_send_turn, persist_assistant_on_turn

        listener = _make_send_listener()
        session = ChatSession("system prompt")
        session.add_user_message("question")
        listener.session = session
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, True, False, True),
            tool_loop=None,
        )
        begin_send_turn(listener)
        clear = ClearButtonListener(session, None, listener)
        with patch("plugin.audio.tts_service.stop_speech"):
            clear.on_action_performed(MagicMock())
        assert listener._stop_requested_fallback is True
        persist_assistant_on_turn(listener, content="late reply")
        assert all(message.get("role") != "assistant" for message in session.messages)
        assert session.compaction is None
        with patch("plugin.chatbot.dialogs.set_control_text") as set_text:
            listener._append_response("painted after clear")
        set_text.assert_not_called()

    def test_swapped_session_does_not_receive_the_in_flight_reply(self) -> None:
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import begin_send_turn, persist_assistant_on_turn, session_for_turn

        listener = _make_send_listener()
        original = ChatSession("system prompt")
        original.add_user_message("question")
        other = ChatSession("other mode")
        listener.session = original
        begin_send_turn(listener)
        listener.set_session(other)
        assert session_for_turn(listener) is original
        persist_assistant_on_turn(listener, content="answer")
        assert any(message.get("content") == "answer" for message in original.messages)
        assert all(message.get("role") != "assistant" for message in other.messages)

    def test_clear_during_recording_stops_the_microphone(self) -> None:
        listener = _make_send_listener()
        listener.audio_recorder = MagicMock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.RECORDING, False, False, True),
            tool_loop=None,
        )
        send_model = MagicMock()
        send_model.Label = "Stop Rec"
        listener.send_control.getModel.return_value = send_model
        listener.response_control = None
        listener.rich_text_widget = None
        clear = ClearButtonListener(listener.session, listener.status_control, listener)
        with patch("plugin.audio.tts_service.stop_speech"):
            clear.on_action_performed(MagicMock())
        listener.audio_recorder.cleanup.assert_called()
        assert listener.sidebar_state.send.is_recording is False
        assert send_model.Label != "Stop Rec"
        listener.session.clear.assert_called_once()

    def test_start_send_posts_drain_off_action_listener(self) -> None:
        """Send must return from actionPerformed before drain so GTK delivers Stop."""
        listener = _make_send_listener()
        posted: list = []
        listener.queue_executor.post = lambda fn, *a, **k: posted.append(fn)
        listener._do_send = MagicMock()
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        assert len(posted) == 1
        listener._do_send.assert_not_called()
        assert listener.sidebar_state.send.is_busy
        assert listener._send_cancellation is not None
        posted[0]()
        listener._do_send.assert_called_once()

    def test_stop_before_deferred_drain_skips_do_send(self) -> None:
        listener = _make_send_listener()
        posted: list = []
        listener.queue_executor.post = lambda fn, *a, **k: posted.append(fn)
        listener._do_send = MagicMock()
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
        assert listener._stop_requested_fallback
        assert listener._send_cancellation.is_cancelled()
        posted[0]()
        listener._do_send.assert_not_called()
        assert not (listener.sidebar_state.send.is_busy)

    def test_stop_before_drain_does_not_drop_posted_closer(self) -> None:
        """Stop must not cancel_pending_work the posted drain (Send would stay busy)."""
        from plugin.framework import queue_executor as qe

        listener = _make_send_listener()
        listener._do_send = MagicMock()
        qe.main.install(qe.Policy.test_marshal)
        try:
            with patch.object(listener.queue_executor, "_poke_main_thread", lambda: None):
                listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
                listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
                assert listener.sidebar_state.send.is_busy
                assert not (listener.queue_executor._work_queue.empty())
                listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
                assert not (listener.queue_executor._work_queue.empty()), "cancel_pending_work dropped _run_send_drain"
                listener.queue_executor.process_queue()
            listener._do_send.assert_not_called()
            assert not (listener.sidebar_state.send.is_busy)
        finally:
            qe.main.install(qe.Policy.production)
            while not listener.queue_executor._work_queue.empty():
                listener.queue_executor.process_queue()

    def test_do_send_errors_when_stop_rec_has_no_wav(self) -> None:
        """Stop Rec promises audio. A missing WAV must not return with an empty status."""
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = None
        listener.query_control = None
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, True, True),
            tool_loop=None,
        )
        listener._append_response = MagicMock()
        with patch("plugin.framework.uno_context.get_document_from_frame", return_value=MagicMock()):
            listener._do_send()
        assert send_outcome_terminal_display(listener) == "Error"
        text = listener._append_response.call_args[0][0]
        assert "Audio error" in text
        assert "sound file" in text

    def test_do_send_empty_query_without_audio_stays_quiet(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = None
        listener.query_control = None
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        listener._append_response = MagicMock()
        with patch("plugin.framework.uno_context.get_document_from_frame", return_value=MagicMock()):
            listener._do_send()
        assert send_outcome_terminal_display(listener) == "Ready"
        listener._append_response.assert_not_called()

    def test_stt_inflight_keeps_the_first_stop(self) -> None:
        """A second StartSend must not replace the scope that owns the Whisper child."""
        from plugin.chatbot.send_state import StartSendEffect

        listener = _make_send_listener()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *a, **k: posted.append(fn)
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        first = listener._send_cancellation
        assert first is not None
        listener._stt_inflight = True
        killed: list[str] = []
        listener._stt_kill = lambda: killed.append("kill")
        with patch("plugin.audio.tts_service.stop_speech"):
            listener._interpret_effect(StartSendEffect())
        assert listener._send_cancellation is first
        assert len(posted) == 1
        assert not first.is_cancelled()
        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
        assert killed == []
        assert first.is_cancelled()
        assert listener._stop_requested_fallback

    def test_nested_drain_during_stt_does_not_start_another_send(self) -> None:
        listener = _make_send_listener()
        scope = SendCancellation()
        listener._send_cancellation = scope
        listener._stt_inflight = True
        listener._do_send = MagicMock()
        listener._run_send_drain()
        listener._do_send.assert_not_called()
        assert listener._send_cancellation is scope
        assert not scope.is_cancelled()

    def test_do_send_during_stt_does_not_abort_the_turn(self) -> None:
        listener = _make_send_listener()
        listener._stt_inflight = True
        with patch("plugin.chatbot.panel.begin_send_turn") as begin:
            listener._do_send()
        begin.assert_not_called()

    def test_run_turn_drain_parks_close_while_stt_inflight(self) -> None:
        from plugin.framework.async_stream import clear_drain_capture

        clear_drain_capture()
        listener = _make_send_listener()
        on_close = MagicMock()
        listener._run_turn_drain(
            body=lambda: setattr(listener, "_stt_inflight", True),
            on_close=on_close,
        )
        on_close.assert_not_called()
        assert listener._stt_pending_close is not None

        listener._stt_inflight = False
        pending = listener._stt_pending_close
        listener._stt_pending_close = None
        pending(None)
        on_close.assert_called_once()

    def test_do_send_stopped_stt_does_not_post_empty_speech(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = "/tmp/take.wav"
        listener.query_control = None
        listener._append_response = MagicMock()

        def _stopped(_path: str, _model: str) -> str:
            assign_send_outcome(listener, "stopped")
            return ""

        listener._voice.transcribe_audio = _stopped
        with (
            patch("plugin.framework.uno_context.get_document_from_frame", return_value=MagicMock()),
            patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model", return_value=None),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
            patch("plugin.chatbot.panel_voice.get_current_endpoint", return_value="https://example"),
            patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
        ):
            listener._do_send()
        assert send_outcome_terminal_display(listener) == "Stopped"
        for call in listener._append_response.call_args_list:
            assert "No speech detected" not in str(call.args[0])

    def test_disposing_kills_inflight_stt(self) -> None:
        listener = _make_send_listener()
        killed: list[str] = []
        listener._stt_kill = lambda: killed.append("kill")
        with patch("plugin.audio.tts_service.stop_speech"):
            listener.disposing(None)
        assert killed == ["kill"]

    def test_record_start_failure_does_not_leave_stop_rec(self) -> None:
        """Nested ERROR during RECORD_CLICKED does not restore Stop Rec after resetting is_recording."""
        listener = _make_send_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        send_model = MagicMock()
        send_model.Label = "Record"
        listener.send_control.getModel.return_value = send_model
        listener.stop_control.getModel.return_value = MagicMock()
        listener.audio_recorder = MagicMock()
        listener.audio_recorder.start_recording.side_effect = RuntimeError("no microphone")
        listener._append_response = MagicMock()
        listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
        assert not (listener.sidebar_state.send.is_recording)
        assert not (listener.sidebar_state.send.is_busy)
        assert send_model.Label != "Stop Rec"
        listener.audio_recorder.cleanup.assert_called_once()
        assert listener.sidebar_state.send.has_audio is False

    def test_stop_mouse_pressed_cancels_busy_send(self) -> None:
        listener = _make_send_listener()
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.queue_executor.post = lambda fn, *a, **k: None
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        assert listener.sidebar_state.send.is_busy
        assert not (listener._stop_requested_fallback)
        notify_stop_mouse_pressed(listener)
        assert listener._stop_requested_fallback
        assert listener._send_cancellation.is_cancelled()

    def test_stop_mouse_pressed_idle_is_noop(self) -> None:
        listener = _make_send_listener()
        notify_stop_mouse_pressed(listener)
        assert not (listener._stop_requested_fallback)
        assert not (listener.sidebar_state.send.is_busy)

    def test_stop_mouse_pressed_skips_web_search_approval(self) -> None:
        import threading

        listener = _make_send_listener()
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.queue_executor.post = lambda fn, *a, **k: None
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        listener._events.begin_inline_web_approval("search query", threading.Event(), allow_change=True)
        notify_stop_mouse_pressed(listener)
        assert not (listener._stop_requested_fallback)
        listener._events.finish_inline_web_approval(False)

    def test_stop_mouse_entered_stops_query_restore(self) -> None:
        from plugin.framework.frame_session import FrameSession

        listener = _make_send_listener()
        session = FrameSession(listener.frame, "doc-a")
        query = MagicMock()
        session.set_focus_pin(query)
        session.note_user_wants_query()
        listener.frame_session = session
        other = FrameSession(MagicMock(), "doc-b")
        other_query = MagicMock()
        other.set_focus_pin(other_query)
        other.note_user_wants_query()
        notify_stop_mouse_entered(listener)
        # This test is about the per-frame restore flag, not the active-window
        # gate, so treat both frames as active.
        with patch.object(FrameSession, "frame_is_active_window", return_value=True):
            session.restore_focus()
            other.restore_focus()
        query.setFocus.assert_not_called()
        other_query.setFocus.assert_called_once()


def _query_text_event(text: str) -> Any:
    source = MagicMock()
    source.Model.Text = text
    event = MagicMock()
    event.Source = source
    return event


class TestSlashOverlayListeners:
    """Ask text/key listeners delegate to slash_popup; disabled path uses ENABLE_SLASH=False."""

    def test_text_change_skips_overlay_and_still_dispatches(self) -> None:
        send_listener = MagicMock()
        send_listener._panel_teardown = False
        send_listener.slash_popup.on_query_text.return_value = False
        listener = QueryTextListener(send_listener)
        with patch("plugin.chatbot.slash_popup.ENABLE_SLASH", False):
            listener.on_text_changed(_query_text_event("/he"))
        send_listener.slash_popup.on_query_text.assert_called_once_with("/he")
        send_listener.dispatch.assert_called_once()
        event = send_listener.dispatch.call_args[0][0]
        assert event.kind == SendEventKind.TEXT_UPDATED
        assert event.has_text is True

    def test_enabled_slash_prefix_calls_overlay_and_skips_dispatch(self) -> None:
        send_listener = MagicMock()
        send_listener._panel_teardown = False
        send_listener.slash_popup.on_query_text.return_value = True
        listener = QueryTextListener(send_listener)
        listener.on_text_changed(_query_text_event("/he"))
        send_listener.slash_popup.on_query_text.assert_called_once_with("/he")
        send_listener.dispatch.assert_not_called()

    def test_enabled_plain_text_dispatches(self) -> None:
        send_listener = MagicMock()
        send_listener._panel_teardown = False
        send_listener.slash_popup.on_query_text.return_value = False
        listener = QueryTextListener(send_listener)
        listener.on_text_changed(_query_text_event("hello"))
        send_listener.slash_popup.on_query_text.assert_called_once_with("hello")
        send_listener.dispatch.assert_called_once()
        event = send_listener.dispatch.call_args[0][0]
        assert event.kind == SendEventKind.TEXT_UPDATED
        assert event.has_text is True

    def test_text_change_during_teardown_does_not_dispatch(self) -> None:
        send_listener = MagicMock()
        send_listener._panel_teardown = True
        listener = QueryTextListener(send_listener)
        listener.on_text_changed(_query_text_event("hello"))
        send_listener.dispatch.assert_not_called()

    def test_disabled_enter_skips_handle_key_and_still_sends(self) -> None:
        send_listener = MagicMock()
        send_listener._button_action = ButtonAction.SEND
        send_listener.slash_popup.handle_key.return_value = False
        send_model = MagicMock()
        send_model.Enabled = True
        send_model.Label = "Send"
        send_listener.send_control.getModel.return_value = send_model
        listener = QueryKeyListener(send_listener)
        event = type("KeyEvent", (), {"KeyCode": 1280, "Modifiers": 0})()
        with patch("plugin.chatbot.slash_popup.ENABLE_SLASH", False), \
             patch("plugin.framework.config.get_config", return_value=True):
            listener.on_key_pressed(event)
        send_listener.slash_popup.handle_key.assert_called_once_with(1280, 0)
        send_listener.on_action_performed.assert_called_once_with(event)


class TestQueryKeyListenerDispose:
    def test_open_slash_popup_enter_does_not_send(self) -> None:
        send_listener = MagicMock()
        send_listener.slash_popup.handle_key.return_value = True
        listener = QueryKeyListener(send_listener)
        event = type("KeyEvent", (), {"KeyCode": 1280, "Modifiers": 0})()
        listener.on_key_pressed(event)
        send_listener.slash_popup.handle_key.assert_called_once_with(1280, 0)
        send_listener.on_action_performed.assert_not_called()


class TestTtsStopInteraction:
    def test_stop_line_is_not_spoken(self) -> None:
        from plugin.chatbot.panel_voice import PanelVoiceController
        from plugin.chatbot.tool_loop_actions import STOP_LINE, begin_send_turn

        listener = _make_send_listener()
        listener._panel_teardown = False
        assign_send_outcome(listener, "ready")
        listener.session.messages = [{"role": "assistant", "content": "prior"}]
        begin_send_turn(listener)
        voice = PanelVoiceController(listener)

        with (
            patch("plugin.audio.tts_service.speak_text_async") as speak,
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
            patch("plugin.framework.config.get_config", side_effect=lambda k, default=None: True if k == "audio.tts_enabled" else default),
            patch("plugin.chatbot.panel_voice.get_config", side_effect=lambda k, default=None: True if k == "audio.tts_enabled" else default),
        ):
            # No new message since turn start: must not replay the prior reply.
            voice.speak_reply()
            speak.assert_not_called()

            # New assistant message with trailing STOP_LINE: only the reply body is spoken.
            listener.session.messages.append({"role": "assistant", "content": "reply" + STOP_LINE})
            voice.speak_reply()
            speak.assert_called_once()
            assert speak.call_args.args[0] == "reply"

    def test_stop_button_stops_speech_when_speaking(self) -> None:
        send_listener = MagicMock()
        send_listener._approval_event = None
        send_listener._send_busy = False
        send_listener.sidebar_state.send.is_recording = False
        send_listener._voice.stop_during_take.return_value = False
        stop_model = MagicMock()
        stop_model.Enabled = True
        send_listener.stop_control.getModel.return_value = stop_model

        listener = StopButtonListener(send_listener)
        with patch("plugin.audio.tts_service.is_speaking", return_value=True):
            with patch("plugin.audio.tts_service.stop_speech") as mock_stop_speech:
                listener.on_action_performed(MagicMock())
                mock_stop_speech.assert_called_once()
                assert stop_model.Enabled is False
                send_listener.dispatch.assert_not_called()

    def test_notify_stop_mouse_pressed_stops_speech_when_speaking(self) -> None:
        send_listener = MagicMock()
        send_listener._approval_event = None
        send_listener._send_busy = False
        send_listener.sidebar_state.send.is_recording = False
        stop_model = MagicMock()
        stop_model.Enabled = True
        send_listener.stop_control.getModel.return_value = stop_model

        with patch("plugin.audio.tts_service.is_speaking", return_value=True):
            with patch("plugin.audio.tts_service.stop_speech") as mock_stop_speech:
                notify_stop_mouse_pressed(send_listener)
                mock_stop_speech.assert_called_once()
                assert stop_model.Enabled is False
                send_listener.dispatch.assert_not_called()

    def test_clear_stops_speech(self) -> None:
        session = MagicMock(history_notice="")
        listener = ClearButtonListener(session, MagicMock(), _make_send_listener(), "greeting")
        with patch("plugin.audio.tts_service.stop_speech") as mock_stop_speech:
            listener.on_action_performed(MagicMock())
            mock_stop_speech.assert_called_once()
            session.clear.assert_called_once()

    def _speak_ready_reply(self, listener: SendButtonListener, content: str) -> dict[str, Any]:
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener._panel_teardown = False
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        assign_send_outcome(listener, "ready")
        listener.queue_executor.post = lambda fn, *args, **kwargs: fn(*args, **kwargs)
        spoken = MagicMock()
        spoken.messages = []
        listener.session = spoken
        begin_send_turn(listener)
        spoken.messages.append({"role": "assistant", "content": content})
        captured: dict[str, Any] = {}

        def _speak(_text: str, **kwargs: Any) -> None:
            captured.update(kwargs)

        with (
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak),
            patch("plugin.audio.tts_service.is_speaking", return_value=True),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=spoken),
        ):
            listener._voice.speak_reply()
        return captured

    def test_clear_after_speech_disables_stop(self) -> None:
        listener = _make_send_listener()
        stop_model = MagicMock()
        stop_model.Enabled = False
        listener.stop_control.getModel.return_value = stop_model
        captured = self._speak_ready_reply(listener, "Hello there")
        assert stop_model.Enabled is True
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        listener.session = MagicMock(history_notice="")
        listener.session.messages = []
        clear = ClearButtonListener(listener.session, listener.status_control, listener, "greeting")
        with patch("plugin.audio.tts_service.stop_speech"):
            clear.on_action_performed(MagicMock())
        captured["on_complete"]()
        assert stop_model.Enabled is False

    def test_stale_speech_complete_leaves_stop_enabled_for_newer_speech(self) -> None:
        listener = _make_send_listener()
        stop_model = MagicMock()
        stop_model.Enabled = False
        listener.stop_control.getModel.return_value = stop_model
        first = self._speak_ready_reply(listener, "First reply")
        second = self._speak_ready_reply(listener, "Second reply")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        assert stop_model.Enabled is True
        first["on_complete"]()
        assert stop_model.Enabled is True
        second["on_complete"]()
        assert stop_model.Enabled is False

    def test_late_speech_complete_keeps_error_status(self) -> None:
        listener = _make_send_listener()
        stop_model = MagicMock()
        stop_model.Enabled = False
        listener.stop_control.getModel.return_value = stop_model
        listener.status_control = _FakeStatusControl("Ready")
        captured = self._speak_ready_reply(listener, "Hello there")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        listener.status_control.setText("Error")
        captured["on_complete"]()
        assert listener.status_control.getText() == "Error"
        assert stop_model.Enabled is False

    def test_speech_complete_restores_status_when_download_line_still_shows(self) -> None:
        listener = _make_send_listener()
        stop_model = MagicMock()
        stop_model.Enabled = False
        listener.stop_control.getModel.return_value = stop_model
        listener.status_control = _FakeStatusControl("Ready")
        captured = self._speak_ready_reply(listener, "Hello there")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        captured["on_status"]("Downloading voice...")
        assert listener.status_control.getText() == "Downloading voice..."
        captured["on_complete"]()
        assert listener.status_control.getText() == "Ready"
        assert stop_model.Enabled is False

    @pytest.mark.parametrize("sticky", [False, True])
    def test_stop_during_recording_leaves_stop_enabled_while_speech_plays(self, sticky: bool) -> None:
        listener, _send_model = _hands_free_listener()
        if sticky:
            notify_record_mouse_pressed(listener)
            listener._voice._on_record_hold_elapsed()
            listener.on_action_performed(MagicMock())
            notify_record_mouse_released(listener)
        else:
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is sticky
        stop_model = listener.stop_control.getModel()
        stop_model.Enabled = True
        speaking = [True]

        def _stop_speech() -> None:
            speaking[0] = False

        def _click_stop() -> None:
            notify_stop_mouse_pressed(listener)
            StopButtonListener(listener).on_action_performed(MagicMock())

        with (
            patch("plugin.audio.tts_service.is_speaking", side_effect=lambda: speaking[0]),
            patch("plugin.audio.tts_service.stop_speech", side_effect=_stop_speech),
        ):
            _click_stop()
            assert speaking[0] is False
            assert stop_model.Enabled is True
            assert listener.sidebar_state.send.is_recording is True
            assert listener._record_gesture.sticky is sticky
            _click_stop()
        if sticky:
            assert listener._record_gesture.sticky is False
            assert listener.sidebar_state.send.is_recording is True
            listener.audio_recorder.cleanup.assert_not_called()
        else:
            assert listener.sidebar_state.send.is_recording is False
            listener.audio_recorder.cleanup.assert_called_once()

    @pytest.mark.parametrize("via", ["mouse", "action"])
    def test_stop_while_busy_and_speaking_cancels_send(self, via: str) -> None:
        listener = _make_send_listener()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *a, **k: posted.append(fn)
        listener._do_send = MagicMock()
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        assert listener.sidebar_state.send.is_busy
        assert listener._send_cancellation is not None
        speaking = [True]

        def _stop_speech() -> None:
            speaking[0] = False

        with (
            patch("plugin.audio.tts_service.is_speaking", side_effect=lambda: speaking[0]),
            patch("plugin.audio.tts_service.stop_speech", side_effect=_stop_speech),
        ):
            if via == "mouse":
                notify_stop_mouse_pressed(listener)
            else:
                StopButtonListener(listener).on_action_performed(MagicMock())
        assert speaking[0] is False
        assert listener._send_cancellation.is_cancelled()
        assert listener.stop_requested


def _hands_free_listener() -> tuple[SendButtonListener, Any]:
    listener = _make_send_listener()
    listener._button_action = ButtonAction.RECORD
    listener.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.IDLE, False, False, True),
        tool_loop=None,
    )
    send_model = MagicMock()
    send_model.Label = "Record"
    listener.send_control.getModel.return_value = send_model
    listener.stop_control.getModel.return_value = MagicMock()
    listener.audio_recorder = MagicMock()
    listener.audio_recorder.state = AudioRecorderState(status="idle")
    listener._voice._hold_waiter.wait_and_post = MagicMock()
    listener._voice._sticky_waiter.wait_and_post = MagicMock()
    return listener, send_model


def _click_record(listener: SendButtonListener) -> None:
    """One real Send-button click: mousePressed, ActionEvent, then mouseReleased."""
    notify_record_mouse_pressed(listener)
    listener.on_action_performed(MagicMock())
    notify_record_mouse_released(listener)


class TestHandsFreeRecord:
    def test_short_click_records_once_and_ignores_following_action(self) -> None:
        listener, send_model = _hands_free_listener()
        _click_record(listener)
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is False
        assert listener.audio_recorder.start_recording.call_count == 1
        assert send_model.Label == "Stop Rec"
        assert listener.sidebar_state.send.is_busy is False

    def test_long_press_sets_sticky_and_hands_free_status(self) -> None:
        listener, _send_model = _hands_free_listener()
        notify_record_mouse_pressed(listener)
        listener._voice._hold_waiter.wait_and_post.assert_called_once()
        listener._voice._on_record_hold_elapsed()
        assert listener._record_gesture.sticky is True
        assert listener.sidebar_state.send.is_recording
        assert listener.audio_recorder.start_recording.call_count == 1
        listener.status_control.setText.assert_any_call(hands_free_status_text())
        listener.on_action_performed(MagicMock())
        notify_record_mouse_released(listener)
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is True
        assert listener.audio_recorder.start_recording.call_count == 1

    def test_stale_hold_timer_does_not_arm_sticky(self) -> None:
        import threading
        from plugin.chatbot.panel_voice import _CancellableWaiter

        listener, _send_model = _hands_free_listener()
        listener._voice._hold_waiter = _CancellableWaiter()
        posted: list[Any] = []
        listener.queue_executor.post = posted.append
        with patch("plugin.chatbot.panel_voice.run_in_background", side_effect=lambda fn, **kw: fn()):
            with patch.object(threading.Event, "wait", return_value=False):
                notify_record_mouse_pressed(listener)
                notify_record_mouse_pressed(listener)
        assert len(posted) == 2
        posted[0]()
        assert listener._record_gesture.sticky is False
        assert listener.audio_recorder.start_recording.call_count == 0
        posted[1]()
        assert listener._record_gesture.sticky is True
        assert listener.audio_recorder.start_recording.call_count == 1

    def test_keyboard_record_is_not_sticky(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener.on_action_performed(MagicMock())
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is False

    def test_grey_send_drops_hold_so_keyboard_stop_rec_sends(self) -> None:
        """A dropped mouse-up must not swallow the next keyboard Stop Rec."""
        listener, send_model = _hands_free_listener()
        notify_record_mouse_pressed(listener)
        listener._voice._on_record_hold_elapsed()
        assert listener._record_gesture.holding is True
        listener._set_button_states(False, True)
        assert listener._record_gesture.holding is False
        send_model.Label = "Stop Rec"
        listener._button_action = ButtonAction.STOP_REC
        listener.on_action_performed(MagicMock())
        assert listener.sidebar_state.send.is_busy
        assert listener.sidebar_state.send.is_recording is False

    def test_cancelled_release_does_not_record_or_swallow_next_keyboard_action(self) -> None:
        """Releasing Record with no ActionEvent cancels the click without SUPPRESS_ACTION."""
        listener, _send_model = _hands_free_listener()
        attach_record_mouse_listener(listener.send_control, listener)
        rec_mouse = listener.send_control.addMouseListener.call_args[0][0]
        rec_mouse.mousePressed(MagicMock())
        rec_mouse.mouseReleased(MagicMock())
        assert listener.sidebar_state.send.is_recording is False
        assert listener.audio_recorder.start_recording.call_count == 0
        # The hold timer was cancelled, so a late callback must not start recording.
        listener._voice._on_record_hold_elapsed()
        assert listener.sidebar_state.send.is_recording is False
        assert listener._record_gesture.sticky is False
        listener.on_action_performed(MagicMock())
        assert listener.sidebar_state.send.is_recording is True
        assert listener.audio_recorder.start_recording.call_count == 1

    def test_long_press_cancelled_release_lets_keyboard_stop_rec_send(self) -> None:
        """Long press released with no ActionEvent keeps sticky and does not swallow Stop Rec."""
        listener, send_model = _hands_free_listener()
        attach_record_mouse_listener(listener.send_control, listener)
        rec_mouse = listener.send_control.addMouseListener.call_args[0][0]
        rec_mouse.mousePressed(MagicMock())
        listener._voice._on_record_hold_elapsed()
        assert listener._record_gesture.sticky is True
        rec_mouse.mouseReleased(MagicMock())
        assert listener.sidebar_state.send.is_recording is True
        assert listener._record_gesture.sticky is True
        send_model.Label = "Stop Rec"
        listener._button_action = ButtonAction.STOP_REC
        listener.on_action_performed(MagicMock())
        assert listener.sidebar_state.send.is_busy is True
        assert listener.sidebar_state.send.is_recording is False

    def test_real_click_records_once_and_swallows_its_action(self) -> None:
        """A real click (press, ActionEvent, release) swallows its ActionEvent and records once."""
        listener, _send_model = _hands_free_listener()
        attach_record_mouse_listener(listener.send_control, listener)
        rec_mouse = listener.send_control.addMouseListener.call_args[0][0]
        rec_mouse.mousePressed(MagicMock())
        listener.on_action_performed(MagicMock())
        assert listener.sidebar_state.send.is_recording is False
        assert listener.audio_recorder.start_recording.call_count == 0
        rec_mouse.mouseReleased(MagicMock())
        assert listener.sidebar_state.send.is_recording is True
        assert listener.sidebar_state.send.is_busy is False
        assert listener.audio_recorder.start_recording.call_count == 1

    def test_stop_rec_keeps_sticky_for_restart(self) -> None:
        listener, send_model = _hands_free_listener()
        notify_record_mouse_pressed(listener)
        listener._voice._on_record_hold_elapsed()
        listener.on_action_performed(MagicMock())
        notify_record_mouse_released(listener)
        assert send_model.Label == "Stop Rec"
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        _click_record(listener)
        assert listener.sidebar_state.send.is_busy
        assert listener.sidebar_state.send.is_recording is False
        assert listener._record_gesture.sticky is True
        assert listener._voice._sticky_restart_pending is False
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            listener.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
            assert listener._voice._sticky_restart_pending is True
            listener._voice.flush_sticky_restart()
        assert listener._voice._sticky_restart_pending is False
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is True
        assert not (listener.sidebar_state.send.is_busy and listener.sidebar_state.send.is_recording)

    def test_send_completed_without_sticky_does_not_restart(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            listener.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
            listener._voice.flush_sticky_restart()
        assert listener._voice._sticky_restart_pending is False
        assert listener.sidebar_state.send.is_recording is False
        listener._voice._sticky_waiter.wait_and_post.assert_not_called()
        listener.audio_recorder.start_recording.assert_not_called()

    def test_send_completed_with_sticky_waits_for_tts_then_records(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        listener.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
        assert listener._voice._sticky_restart_pending is True
        with patch("plugin.audio.tts_service.is_speaking", return_value=True):
            listener._voice.flush_sticky_restart()
        assert listener.sidebar_state.send.is_recording is False
        listener._voice._sticky_waiter.wait_and_post.assert_called_once()
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            listener._voice._poll_sticky_rerecord()
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is True
        listener.status_control.setText.assert_any_call(hands_free_status_text())

    def test_stop_during_busy_clears_sticky_so_completion_does_not_restart(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        assert listener.sidebar_state.send.is_busy
        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
        assert listener._record_gesture.sticky is False
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            listener.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
            listener._voice.flush_sticky_restart()
        assert listener._voice._sticky_restart_pending is False
        assert listener.sidebar_state.send.is_recording is False

    def test_error_clears_sticky(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, True, False, True),
            tool_loop=None,
        )
        listener.dispatch(SendEvent(SendEventKind.ERROR_OCCURRED))
        assert listener._record_gesture.sticky is False
        assert listener.sidebar_state.send.is_busy is False
        listener._voice.flush_sticky_restart()
        listener.audio_recorder.start_recording.assert_not_called()

    def test_record_start_failure_clears_sticky(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener.audio_recorder.start_recording.side_effect = RuntimeError("no microphone")
        listener._append_response = MagicMock()
        notify_record_mouse_pressed(listener)
        listener._voice._on_record_hold_elapsed()
        assert listener._record_gesture.sticky is False
        assert listener.sidebar_state.send.is_recording is False

    def test_clear_exits_sticky(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener.response_control = None
        listener.status_control = None
        clear = ClearButtonListener(listener.session, None, listener)
        with patch("plugin.audio.tts_service.stop_speech"):
            clear.on_action_performed(MagicMock())
        assert listener._record_gesture.sticky is False

    def test_send_drain_restarts_record_when_sticky(self) -> None:
        """The drain, not the pure FSM, flushes sticky after the reply."""
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener._do_send = MagicMock()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        assert len(posted) == 1
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            posted[0]()
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is True
        assert not (listener.sidebar_state.send.is_busy and listener.sidebar_state.send.is_recording)

    def test_stop_during_playback_clears_sticky_without_cancel(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        with patch("plugin.audio.tts_service.is_speaking", return_value=True):
            with patch("plugin.audio.tts_service.stop_speech"):
                notify_stop_mouse_pressed(listener)
        assert listener._record_gesture.sticky is False
        assert listener._stop_requested_fallback is False
        listener._voice._poll_sticky_rerecord()
        assert listener.sidebar_state.send.is_recording is False


    def _arm_locked_take(self) -> tuple[SendButtonListener, Any]:
        listener, send_model = _hands_free_listener()
        notify_record_mouse_pressed(listener)
        listener._voice._on_record_hold_elapsed()
        listener.on_action_performed(MagicMock())
        notify_record_mouse_released(listener)
        assert listener._record_gesture.sticky is True
        assert listener.sidebar_state.send.is_recording
        return listener, send_model

    def _press_stop(self, listener: SendButtonListener) -> None:
        """One real Stop click: mousePressed, then ActionEvent."""
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            notify_stop_mouse_pressed(listener)
            StopButtonListener(listener).on_action_performed(MagicMock())

    def test_stop_is_enabled_during_a_locked_take(self) -> None:
        listener, send_model = self._arm_locked_take()
        assert send_model.Label == "Stop Rec"
        assert listener.stop_control.getModel().Enabled is True

    def test_stop_during_locked_take_drops_lock_and_keeps_recording(self) -> None:
        listener, send_model = self._arm_locked_take()
        self._press_stop(listener)
        assert listener._record_gesture.sticky is False
        assert listener.sidebar_state.send.is_recording
        assert send_model.Label == "Stop Rec"
        listener.audio_recorder.cleanup.assert_not_called()
        listener.audio_recorder.stop_recording.assert_not_called()
        listener.status_control.setText.assert_called_with("Hands-free off")
        # Stop Rec still sends that take once, and the reply does not re-arm.
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        _click_record(listener)
        assert listener.sidebar_state.send.is_busy
        assert len(posted) == 1
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            listener.dispatch(SendEvent(SendEventKind.SEND_COMPLETED))
            listener._voice.flush_sticky_restart()
        assert listener.sidebar_state.send.is_recording is False
        assert listener.audio_recorder.start_recording.call_count == 1

    def test_stop_during_one_shot_take_cancels_without_send_or_error(self, tmp_path: Any) -> None:
        listener, send_model = _hands_free_listener()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        _click_record(listener)
        assert listener.sidebar_state.send.is_recording
        assert listener._record_gesture.sticky is False
        stale = tmp_path / "take.wav"
        stale.write_bytes(b"RIFF")
        listener.audio_wav_path = str(stale)
        self._press_stop(listener)
        listener.audio_recorder.cleanup.assert_called_once()
        assert listener.sidebar_state.send.is_recording is False
        assert listener.sidebar_state.send.is_busy is False
        assert listener.sidebar_state.send.has_audio is False
        assert send_model.Label == "Record"
        assert posted == []
        assert listener.audio_wav_path is None
        assert not stale.exists()
        statuses = [call.args[0] for call in listener.status_control.setText.call_args_list]
        assert "Error" not in statuses
        assert statuses[-1] == "Recording cancelled"
        assert listener.stop_control.getModel().Enabled is False

    def test_two_stops_from_locked_take_cancel_it(self) -> None:
        listener, _send_model = self._arm_locked_take()
        self._press_stop(listener)
        assert listener.sidebar_state.send.is_recording
        self._press_stop(listener)
        assert listener.sidebar_state.send.is_recording is False
        assert listener.sidebar_state.send.is_busy is False
        listener.audio_recorder.cleanup.assert_called_once()

    def test_stop_mouse_pressed_alone_does_not_step_down(self) -> None:
        """One click is one step: only the ActionEvent path steps down."""
        listener, _send_model = self._arm_locked_take()
        with patch("plugin.audio.tts_service.is_speaking", return_value=False):
            notify_stop_mouse_pressed(listener)
        assert listener._record_gesture.sticky is True
        assert listener.sidebar_state.send.is_recording

    def test_silence_progress_says_hands_free_while_locked(self) -> None:
        listener, _send_model = self._arm_locked_take()
        listener._voice.on_audio_silence_progress(750)
        text = listener.status_control.setText.call_args.args[0]
        assert text.startswith("Hands-free")
        assert "750" in text
        listener._voice.exit_hands_free_record()
        listener._voice.on_audio_silence_progress(500)
        assert listener.status_control.setText.call_args.args[0].startswith("Recording audio")

    def test_speech_finished_does_not_grey_out_stop_during_a_take(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        assign_send_outcome(listener, "ready")
        listener.sync_has_text_from_query = MagicMock()
        listener.queue_executor.post = lambda fn, *args, **kwargs: fn(*args, **kwargs)
        spoken = MagicMock()
        spoken.messages = []
        listener.session = spoken
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        begin_send_turn(listener)
        spoken.messages.append({"role": "assistant", "content": "Hello there"})
        captured: dict[str, Any] = {}

        def _speak(_text: str, **kwargs: Any) -> None:
            captured.update(kwargs)

        with (
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak),
            patch("plugin.audio.tts_service.is_speaking", return_value=True),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=spoken),
            patch("plugin.chatbot.panel.drop_turn"),
            patch("plugin.doc.peer_message.kick_pending_peer_starts"),
        ):
            listener._close_turn_ui(speak=True)
        assert "on_complete" in captured
        # User barges in with Record before playback reports done.
        with patch("plugin.audio.tts_service.stop_speech"):
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
        assert listener.stop_control.getModel().Enabled is True
        assert listener.status_control.setText.call_args.args[0].startswith("Recording")
        captured["on_complete"]()
        assert listener.stop_control.getModel().Enabled is True
        assert listener.status_control.setText.call_args.args[0].startswith("Recording")

    def test_speech_finished_keeps_final_tts_status_and_restores_ordinary_status(self) -> None:
        from plugin.audio.tts_status import notify_tts_status
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener, _send_model = _hands_free_listener()
        current_status = ""
        listener.status_control.setText.side_effect = lambda text: _set_status(text)
        listener.status_control.getText.side_effect = lambda: current_status

        def _set_status(text: str) -> None:
            nonlocal current_status
            current_status = text

        listener.sync_has_text_from_query = MagicMock()
        listener.queue_executor.post = lambda fn, *args, **kwargs: fn(*args, **kwargs)
        spoken = MagicMock()
        spoken.messages = []
        listener.session = spoken

        def _close_turn() -> dict[str, Any]:
            listener.sidebar_state = SidebarCompositeState(
                send=SendButtonState(SendMode.BUSY, False, False, True),
                tool_loop=None,
            )
            assign_send_outcome(listener, "ready")
            begin_send_turn(listener)
            spoken.messages.append({"role": "assistant", "content": "Hello there"})
            captured: dict[str, Any] = {}
            with (
                patch("plugin.framework.config.get_config", return_value=True),
                patch("plugin.chatbot.panel_voice.get_config", return_value=True),
                patch("plugin.audio.tts_service.speak_text_async", side_effect=lambda _t, **kw: captured.update(kw)),
                patch("plugin.audio.tts_service.is_speaking", return_value=True),
                patch("plugin.chatbot.panel_voice.session_for_turn", return_value=spoken),
                patch("plugin.chatbot.panel.drop_turn"),
                patch("plugin.doc.peer_message.kick_pending_peer_starts"),
            ):
                listener._close_turn_ui(speak=True)
            return captured

        final_msg = "Couldn't read this aloud: no working speech program. See Settings → Speech."
        captured = _close_turn()
        notify_tts_status(final_msg, captured["on_status"], final=True)
        # A later ordinary line from the same reply must not replace the final line.
        notify_tts_status("Kokoro didn't work; using OS speech", captured["on_status"])
        assert current_status == final_msg
        captured["on_complete"]()
        assert current_status == final_msg

        # Non-final fallback lines still restore "Ready" when speech completes.
        captured2 = _close_turn()
        notify_tts_status("Kokoro didn't work; using OS speech", captured2["on_status"])
        assert current_status == "Kokoro didn't work; using OS speech"
        captured2["on_complete"]()
        assert current_status == "Ready"

    def test_speech_finished_does_not_overwrite_hands_free_off_during_take(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        assign_send_outcome(listener, "ready")
        listener.sync_has_text_from_query = MagicMock()
        listener.queue_executor.post = lambda fn, *args, **kwargs: fn(*args, **kwargs)
        spoken = MagicMock()
        spoken.messages = []
        listener.session = spoken
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        begin_send_turn(listener)
        spoken.messages.append({"role": "assistant", "content": "Hello there"})
        captured: dict[str, Any] = {}

        def _speak(_text: str, **kwargs: Any) -> None:
            captured.update(kwargs)

        with (
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak),
            patch("plugin.audio.tts_service.is_speaking", return_value=True),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=spoken),
            patch("plugin.chatbot.panel.drop_turn"),
            patch("plugin.doc.peer_message.kick_pending_peer_starts"),
        ):
            listener._close_turn_ui(speak=True)
        assert "on_complete" in captured
        # Armed sticky take is recording, then user clicks Stop to step down out of hands-free.
        listener._record_gesture = RecordGesture(sticky=True)
        with patch("plugin.audio.tts_service.stop_speech"):
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
        assert listener._record_gesture.sticky is True
        assert listener.sidebar_state.send.is_recording is True
        assert listener._voice.stop_during_take() is True
        assert listener._record_gesture.sticky is False
        assert listener.sidebar_state.send.is_recording is True
        assert listener.status_control.setText.call_args.args[0] == "Hands-free off"

        # When playback completes while take is still recording, Hands-free off must not be overwritten with Ready.
        captured["on_complete"]()
        assert listener.status_control.setText.call_args.args[0] == "Hands-free off"

    def _empty_take_send(self, listener: SendButtonListener) -> None:
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = "/tmp/take.wav"
        listener.query_control = None
        assign_send_outcome(listener, "ready")
        with (
            patch("plugin.framework.uno_context.get_document_from_frame", return_value=MagicMock()),
            patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model", return_value=None),
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.framework.client.model_fetcher.get_text_model", return_value="chat"),
            patch("plugin.chatbot.panel_voice.get_current_endpoint", return_value="https://example"),
            patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="whisper-1"),
        ):
            listener._do_send()

    def test_two_empty_transcripts_exit_hands_free(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener._append_response = MagicMock()
        listener._voice.transcribe_audio = lambda _path, _model: ""
        self._empty_take_send(listener)
        assert send_outcome_terminal_display(listener) == "Stopped"
        assert listener._record_gesture.sticky is True
        self._empty_take_send(listener)
        assert listener._record_gesture.sticky is False
        assert any("Hands-free off" in str(call.args[0]) for call in listener._append_response.call_args_list)

    def test_non_empty_transcript_resets_the_empty_count(self) -> None:
        listener, _send_model = _hands_free_listener()
        listener._record_gesture = RecordGesture(sticky=True)
        listener._append_response = MagicMock()
        listener._voice.transcribe_audio = lambda _path, _model: ""
        self._empty_take_send(listener)
        assert listener._voice._empty_take_count == 1
        listener._voice.transcribe_audio = lambda _path, _model: "hello"

        class _ChatPathReached(Exception):
            pass

        # The chat path is not under test; stop right after STT returns.
        with patch("plugin.chatbot.panel.mode_from_selector_with_flags", side_effect=_ChatPathReached):
            with pytest.raises(_ChatPathReached):
                self._empty_take_send(listener)
        assert listener._voice._empty_take_count == 0
        listener._voice.transcribe_audio = lambda _path, _model: ""
        self._empty_take_send(listener)
        assert listener._record_gesture.sticky is True

    def test_stop_before_send_starts_clears_pending_audio(self, tmp_path: Any) -> None:
        listener, _send_model = _hands_free_listener()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        listener._do_send = MagicMock()
        _click_record(listener)  # Record click
        take = tmp_path / "take.wav"
        take.write_bytes(b"RIFF")
        listener.audio_recorder.stop_recording.return_value = str(take)
        _click_record(listener)  # Stop Rec
        assert listener.audio_wav_path == str(take)
        assert len(posted) == 1
        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
        posted[0]()
        listener._do_send.assert_not_called()
        assert listener.audio_wav_path is None
        assert not take.exists()
        assert listener.sidebar_state.send.is_busy is False

    def test_stop_recording_pending_commit_defers_send_drain(self) -> None:
        listener, _send_model = _hands_free_listener()
        posted: list[Any] = []
        listener.queue_executor.post = lambda fn, *args, **kwargs: posted.append(fn)
        _click_record(listener)  # Record click

        listener.audio_recorder.stop_recording.return_value = None
        listener.audio_recorder.stop_deferred = True

        _click_record(listener)  # Stop Rec

        assert listener._wait_for_take is True
        assert listener.audio_wav_path is None
        assert len(posted) == 0

        listener._voice.on_capture_stopped("/tmp/x.wav")
        assert listener._wait_for_take is False
        assert listener.audio_wav_path == "/tmp/x.wav"
        assert len(posted) == 1
        assert posted[0] == listener._run_send_drain

class TestStopPreservesAudioWavPath:
    def test_stop_preserves_audio_wav_path_for_transcription(self) -> None:
        listener = _make_send_listener()
        listener.audio_wav_path = "/tmp/fake.wav"
        # We need the listener to execute StopSendEffect.
        listener.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener.dispatch(SendEvent(SendEventKind.SEND_CLICKED))
        listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))

        # Audio path is preserved so it can be transcribed into the query box.
        assert listener.audio_wav_path == "/tmp/fake.wav"

    @patch("os.remove")
    def test_disposing_clears_audio_wav_path(self, mock_remove) -> None:
        listener = _make_send_listener()
        listener.audio_wav_path = "/tmp/fake.wav"
        listener.disposing()

        assert listener.audio_wav_path is None
        # Another test's TTS thread may unlink its own temp while os.remove is patched.
        mock_remove.assert_any_call("/tmp/fake.wav")

    @patch("os.remove")
    def test_error_occurred_clears_audio_wav_path(self, mock_remove) -> None:
        listener = _make_send_listener()
        listener.audio_wav_path = "/tmp/fake.wav"
        # Simulate Error terminal status which should clear WAV in the drain finally block
        assign_send_outcome(listener, "error")
        listener._panel_teardown = False

        # We can just call _run_send_drain directly, mocking _do_send to not change terminal_status
        with patch.object(listener, "_do_send"):
            listener._run_send_drain()

        assert listener.audio_wav_path is None
        # Another test's TTS thread may unlink its own temp while os.remove is patched.
        mock_remove.assert_any_call("/tmp/fake.wav")

    def test_clear_pending_audio_wav_clears_path_on_permission_error(self) -> None:
        from plugin.chatbot.tool_loop_actions import clear_pending_audio_wav

        listener = _make_send_listener()
        listener.audio_wav_path = "/tmp/held.wav"
        with patch("os.remove", side_effect=PermissionError(13, "used by another process")):
            clear_pending_audio_wav(listener)
        assert listener.audio_wav_path is None

class TestStoppedTTS:
    def test_do_send_stopped_stt_does_not_invoke_tts(self) -> None:
        listener = _make_send_listener()
        assign_send_outcome(listener, "stopped")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )

        with (
            patch("plugin.chatbot.panel_voice.session_for_turn") as mock_session,
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak
        ):
            mock_session.return_value.messages = [{"role": "assistant", "content": "I shouldn't say this."}]
            listener._run_send_drain()
            mock_speak.assert_not_called()

    def test_session_messages_has_no_input_audio_after_turn_finishes(self) -> None:
        """Audio parts are stripped from the session message so they are not resent."""
        listener = _make_send_listener()
        assign_send_outcome(listener, None)
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )

        # Give the session a message that has input_audio
        audio_part = {"type": "input_audio", "input_audio": {"data": "YmFzZTY0", "format": "wav"}}
        text_part = {"type": "text", "text": "hello"}
        listener.session.messages = [{"role": "user", "content": [text_part, audio_part]}]

        with (
            patch.object(listener, "_do_send"),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=listener.session),
            patch("plugin.chatbot.panel.drop_turn"),
            patch("plugin.doc.peer_message.kick_pending_peer_starts")
        ):
            listener._run_send_drain()

            # The message should retain the text part but drop the audio part
            assert listener.session.messages[-1]["content"] == [text_part]

    def test_session_messages_has_no_input_audio_preserves_images(self) -> None:
        """Audio parts are stripped but image parts are kept."""
        listener = _make_send_listener()
        assign_send_outcome(listener, None)
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )

        audio_part = {"type": "input_audio"}
        image_part = {"type": "image_url", "image_url": {"url": "..."}}
        listener.session.messages = [{"role": "user", "content": [image_part, audio_part]}]

        with (
            patch.object(listener, "_do_send"),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=listener.session),
            patch("plugin.chatbot.panel.drop_turn"),
            patch("plugin.doc.peer_message.kick_pending_peer_starts")
        ):
            listener._run_send_drain()

            # The message should retain the image part
            assert listener.session.messages[-1]["content"] == [image_part]

    def test_do_send_empty_stt_does_not_invoke_tts(self) -> None:
        listener = _make_send_listener()
        # Not "Ready" and not "Stopped"
        assign_send_outcome(listener, "error")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )

        with (
            patch("plugin.chatbot.panel_voice.session_for_turn") as mock_session,
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak
        ):
            mock_session.return_value.messages = [{"role": "assistant", "content": "I shouldn't say this either."}]
            listener._run_send_drain()
            mock_speak.assert_not_called()

    def test_send_completed_speaks_from_session_when_turn_aborted(self) -> None:
        listener = _make_send_listener()
        assign_send_outcome(listener, None)
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )

        fake_session = MagicMock()
        fake_session.messages = []
        listener.session = fake_session

        def _simulate_do_send():
            from plugin.chatbot.tool_loop_actions import begin_send_turn

            begin_send_turn(listener)
            fake_session.messages.append({"role": "assistant", "content": "Spoken reply text."})

        with (
            patch.object(listener, "_do_send", side_effect=_simulate_do_send),
            patch("plugin.chatbot.panel_voice.session_for_turn", return_value=fake_session),
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak,
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
        ):
            listener._run_send_drain()
            mock_speak.assert_called_once()
            assert "Spoken reply text." in mock_speak.call_args[0][0]


class TestClearButtonAndPeerDrain:
    def test_clear_greeting_uses_document_model(self) -> None:
        session = MagicMock()
        send_listener = MagicMock()
        mock_doc = MagicMock()
        send_listener.get_document_model.return_value = mock_doc
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None

        listener = ClearButtonListener(session, MagicMock(), send_listener, "")
        with patch("plugin.audio.tts_service.stop_speech"):
            with patch("plugin.chatbot.panel.abort_turn"):
                with patch("plugin.framework.prompts.get_greeting_for_document") as mock_get_greeting:
                    mock_get_greeting.return_value = "Doc Greeting"
                    listener.on_action_performed(MagicMock())

                    send_listener.render_session_messages.assert_called_once_with(session, greeting="Doc Greeting")

    def test_clear_greeting_disposed_document_uses_writer_fallback(self) -> None:
        session = MagicMock()
        send_listener = MagicMock()
        mock_doc = MagicMock()
        send_listener.get_document_model.return_value = mock_doc
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None

        listener = ClearButtonListener(session, MagicMock(), send_listener, "")

        def _get_greeting(model: Any) -> str:
            if model is mock_doc:
                raise DocumentDisposedError("disposed", object_type="document")
            return "WRITER_FALLBACK"

        with (
            patch("plugin.audio.tts_service.stop_speech"),
            patch("plugin.chatbot.panel.abort_turn"),
            patch("plugin.framework.prompts.get_greeting_for_document", side_effect=_get_greeting),
        ):
            listener.on_action_performed(MagicMock())

            send_listener.render_session_messages.assert_called_once_with(session, greeting="WRITER_FALLBACK")

    def test_clear_disposed_status_control_does_not_raise(self) -> None:
        from plugin.tests.testing_utils import DisposedException

        session = MagicMock()
        send_listener = MagicMock()
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None
        status_control = MagicMock()
        status_control.setText.side_effect = DisposedException("gone")

        listener = ClearButtonListener(session, status_control, send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"), patch("plugin.chatbot.panel.abort_turn"):
            listener.on_action_performed(MagicMock())

        status_control.setText.assert_called_once_with("")

    def test_clear_preserves_history_notice_in_painted_items(self) -> None:
        """Clear on a session with a history warning repaints the notice through paint_session."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.framework.errors import WriterAgentException

        with patch("plugin.chatbot.chat_session.get_chat_history", side_effect=WriterAgentException("db down")):
            session = ChatSession(session_id="failed-db")

        send_listener = _make_send_listener()
        send_listener.rich_text_widget = MagicMock()

        listener = ClearButtonListener(session, MagicMock(), send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"):
            listener.on_action_performed(MagicMock())

        send_listener.rich_text_widget.paint_session.assert_called_once_with(session, "Welcome")

    def test_clear_with_plain_control_includes_history_notice(self) -> None:
        """Clear on a plain transcript control renders both the greeting and history notice."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.framework.errors import WriterAgentException

        with patch("plugin.chatbot.chat_session.get_chat_history", side_effect=WriterAgentException("db down")):
            session = ChatSession(session_id="failed-db")

        send_listener = _make_send_listener()
        send_listener.rich_text_widget = None
        listener = ClearButtonListener(session, MagicMock(), send_listener, "Welcome")
        with (
            patch("plugin.audio.tts_service.stop_speech"),
            patch("plugin.chatbot.dialogs.set_control_text") as mock_set_text,
        ):
            listener.on_action_performed(MagicMock())

        mock_set_text.assert_called_once()
        text = mock_set_text.call_args[0][1]
        assert "Welcome" in text
        assert session.history_notice in text

    def test_clear_forgets_the_kept_acp_session(self) -> None:
        """Clear empties the chat and drops the agent's session so the next message starts fresh."""
        session = MagicMock()
        send_listener = MagicMock()
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None
        backend = MagicMock()
        send_listener._acp_backend = backend
        send_listener._acp_turn_session = session
        send_listener.session = session
        send_listener._mcp_off_notice_shown = True
        listener = ClearButtonListener(session, MagicMock(), send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"), patch("plugin.chatbot.panel.abort_turn"):
            listener.on_action_performed(MagicMock())
        backend.forget_session.assert_called_once_with()
        session.clear.assert_called_once_with()
        assert send_listener._mcp_off_notice_shown is False

    def test_clear_on_another_session_keeps_the_agent_session(self) -> None:
        """Clear on Web Research or Librarian must not drop the Chat agent's session."""
        chat = MagicMock()
        web = MagicMock()
        send_listener = MagicMock()
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None
        backend = MagicMock()
        send_listener._acp_backend = backend
        send_listener._acp_turn_session = chat
        send_listener.session = chat
        send_listener._mcp_off_notice_shown = True
        listener = ClearButtonListener(web, MagicMock(), send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"), patch("plugin.chatbot.panel.abort_turn"):
            listener.on_action_performed(MagicMock())
        backend.forget_session.assert_not_called()
        web.clear.assert_called_once_with()
        chat.clear.assert_not_called()
        assert send_listener._mcp_off_notice_shown is True

    def test_clear_on_the_session_the_agent_answers_drops_it(self) -> None:
        """Clear of the transcript the agent answers starts the next message in a new session."""
        session = MagicMock()
        send_listener = MagicMock()
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None
        backend = MagicMock()
        send_listener._acp_backend = backend
        send_listener._acp_turn_session = session
        listener = ClearButtonListener(session, MagicMock(), send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"), patch("plugin.chatbot.panel.abort_turn"):
            listener.on_action_performed(MagicMock())
        backend.forget_session.assert_called_once_with()
        session.clear.assert_called_once_with()

    def test_clear_without_an_acp_backend_still_clears(self) -> None:
        session = MagicMock()
        send_listener = MagicMock()
        send_listener.sidebar_state = MagicMock()
        send_listener.sidebar_state.send = MagicMock()
        send_listener.sidebar_state.send.is_busy = False
        send_listener._approval_event = None
        send_listener._acp_backend = None
        listener = ClearButtonListener(session, MagicMock(), send_listener, "Welcome")
        with patch("plugin.audio.tts_service.stop_speech"), patch("plugin.chatbot.panel.abort_turn"):
            listener.on_action_performed(MagicMock())
        session.clear.assert_called_once_with()

    def test_render_session_messages_writes_plain_text_when_rich_paint_fails(self) -> None:
        """A failed rich paint logs the greeting and leaves the plain transcript in the rich control."""
        listener = _make_send_listener()
        widget = MagicMock()
        widget.paint_session.side_effect = RuntimeError("render boom")
        listener.rich_text_widget = widget

        with (
            patch("plugin.chatbot.panel.log") as panel_log,
            patch("plugin.chatbot.rich_text_paste.plain_transcript_text", return_value="plain") as plain,
            patch("plugin.chatbot.dialogs.set_control_text") as mock_set_text,
        ):
            listener.render_session_messages(listener.session, greeting="Hello there")

        panel_log.exception.assert_called_once()
        assert panel_log.exception.call_args.args[1:] == ("Hello there",)
        plain.assert_called_once_with(listener.session, "Hello there")
        mock_set_text.assert_called_once_with(widget.control, "plain")

    def test_extracted_peer_drain_finally_runs(self) -> None:
        listener = _make_send_listener()
        orig_dispatch = listener.dispatch

        def _dispatch(event: Any) -> None:
            if getattr(event, "kind", None) == SendEventKind.EXTRACTED_SEND:
                orig_dispatch(event)
                return
            raise RuntimeError("dispatch error")

        with patch.object(listener, "_do_send_extracted_peer"):
            with patch.object(listener, "dispatch", side_effect=_dispatch):
                with patch("plugin.chatbot.panel.drop_turn") as mock_drop_turn:
                    with patch("plugin.doc.peer_message.kick_pending_peer_starts") as mock_kick:
                        with patch("plugin.chatbot.panel.agent_session") as mock_session:
                            mock_cancel_scope = MagicMock()
                            mock_cancel_scope.is_cancelled.return_value = False
                            mock_session.return_value.__enter__.return_value = mock_cancel_scope

                            with pytest.raises(RuntimeError, match="dispatch error"):
                                listener.start_extracted_peer_send("query")

                            mock_drop_turn.assert_called_once_with(listener)
                            mock_kick.assert_called_once()

    def test_start_extracted_peer_send_clears_busy_when_effect_raises(self) -> None:
        listener = _make_send_listener()

        def _raise_effect(*unused_args: Any, **unused_kwargs: Any) -> None:
            raise RuntimeError("effect failed")

        listener._interpret_effect = _raise_effect  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="effect failed"):
            listener.start_extracted_peer_send("hello")
        assert listener.sidebar_state.send.is_busy is False


def test_do_send_restores_query_text_on_error() -> None:
    listener = _make_send_listener()
    listener.query_control = MagicMock()
    listener.query_control.getModel.return_value = MagicMock()
    listener.query_control.getModel().Text = "hello text"

    with patch("plugin.chatbot.dialogs.get_control_text", return_value="hello text"), patch.object(listener, "_restore_query_text") as mock_set, \
         patch("plugin.audio.stt_service.uses_local_stt", return_value=True), \
         patch("plugin.framework.client.model_fetcher.get_text_model", return_value="model"), \
         patch("plugin.framework.client.model_fetcher.get_stt_model", return_value="stt"), \
         patch("plugin.chatbot.panel_voice.get_current_endpoint", return_value="endpoint"):
        listener.get_document_model = MagicMock()
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = "test.wav"
        listener._voice.transcribe_audio = MagicMock(side_effect=Exception("Test Exception"))
        listener._do_send()

        # _restore_query_text should be called on error
        assert mock_set.call_count == 1
        assert mock_set.call_args_list[0][0][0] == "hello text"


def test_normal_turn_end_does_not_set_focus() -> None:
    listener = _make_send_listener()
    listener.frame_session = MagicMock()
    listener.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.BUSY, False, False, True),
        tool_loop=None,
    )
    with patch.object(listener, "_do_send") as mock_do_send:
        listener._run_send_drain()
    mock_do_send.assert_called_once()
    assert listener.sidebar_state.send.mode == SendMode.IDLE
    listener.frame_session.restore_focus.assert_not_called()

class TestPanelR3Fixes:
    """Targeted unit tests for Cursor review R3 panel fixes."""

    def test_stop_before_drain_with_tts_skips_tts_and_sets_stopped(self) -> None:
        listener = _make_send_listener()
        listener.session.messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Prior assistant answer"},
        ]
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        listener._stop_requested_fallback = True

        with (
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak,
            patch.object(listener, "_do_send") as mock_do_send,
        ):
            listener._run_send_drain()
            mock_do_send.assert_not_called()
            mock_speak.assert_not_called()
            assert send_outcome_terminal_display(listener) == "Stopped"

    def test_whitespace_send_skips_tts_and_sets_ready(self) -> None:
        listener = _make_send_listener()
        listener.cached_doc_type = "writer"
        listener.audio_wav_path = None
        listener.query_control = MagicMock()
        listener.query_control.getModel.return_value = MagicMock()
        listener.session.messages = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Prior assistant answer"},
        ]
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        listener._append_response = MagicMock()
        listener._set_status = MagicMock()

        with (
            patch("plugin.chatbot.dialogs.get_control_text", return_value="   \t\n  "),
            patch("plugin.framework.uno_context.get_document_from_frame", return_value=MagicMock()),
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak,
        ):
            listener._run_send_drain()
            mock_speak.assert_not_called()
            assert send_outcome_terminal_display(listener) == "Ready"
            listener._set_status.assert_called_with("Ready")

    def test_enter_key_only_triggers_when_label_is_send(self) -> None:
        send_listener = MagicMock()
        send_model = MagicMock()
        send_model.Enabled = True
        send_listener.send_control.getModel.return_value = send_model
        listener = QueryKeyListener(send_listener)
        event = type("KeyEvent", (), {"KeyCode": 1280, "Modifiers": 0})()

        with patch("plugin.framework.config.get_config", return_value=True):
            for action in (ButtonAction.RECORD, ButtonAction.STOP_REC, ButtonAction.ACCEPT, ButtonAction.CHANGE, ButtonAction.REJECT):
                send_listener._button_action = action
                listener.on_key_pressed(event)
                send_listener.on_action_performed.assert_not_called()

            send_listener._button_action = ButtonAction.SEND
            send_model.Label = "Send"
            listener.on_key_pressed(event)
            send_listener.on_action_performed.assert_called_once_with(event)

    def test_typing_during_approval_preserves_accept_button(self) -> None:
        import threading
        listener = _make_send_listener()
        listener._approval_event = threading.Event()
        send_model = MagicMock()
        send_model.Label = "Accept"
        send_model.Enabled = True
        listener.send_control.getModel.return_value = send_model

        # UpdateUIEffect does not overwrite Accept or grey it out
        from plugin.chatbot.send_state import UpdateUIEffect
        listener._interpret_effect(
            UpdateUIEffect(send_enabled=False, stop_enabled=True, send_label="Send", status_text="")
        )
        assert send_model.Label == "Accept"
        assert send_model.Enabled is True

    def test_clear_resets_mode_topics(self) -> None:
        listener = _make_send_listener()
        listener._active_mode = "brainstorming"
        listener._mode_topic = "Write a sci-fi outline"

        clear = ClearButtonListener(listener.session, None, listener)
        clear.on_action_performed(MagicMock())

        assert listener._mode_topic == ""
        assert listener._active_mode == "brainstorming"

    def test_stop_tts_helper(self) -> None:
        from plugin.chatbot.panel import stop_tts

        with patch("plugin.audio.tts_service.stop_speech", side_effect=RuntimeError("audio err")) as mock_stop:
            stop_tts()  # must not raise
        assert mock_stop.called

    def test_mouse_listeners_removed_on_dispose(self) -> None:
        from plugin.chatbot.panel import attach_record_mouse_listener, attach_stop_mouse_listener

        stop_ctrl = MagicMock()
        send_ctrl = MagicMock()
        listener = _make_send_listener()
        listener.stop_control = stop_ctrl
        listener.send_control = send_ctrl

        attach_stop_mouse_listener(stop_ctrl, listener)
        attach_record_mouse_listener(send_ctrl, listener)

        stop_mouse = stop_ctrl.addMouseListener.call_args[0][0]
        rec_mouse = send_ctrl.addMouseListener.call_args[0][0]

        listener.disposing(None)

        stop_ctrl.removeMouseListener.assert_called_once_with(stop_mouse)
        send_ctrl.removeMouseListener.assert_called_once_with(rec_mouse)


def test_query_text_without_model_does_not_dispatch() -> None:
    send_listener = MagicMock()
    listener = QueryTextListener(send_listener)

    event1 = MagicMock()
    event1.Source = MagicMock()
    event1.Source.Model = None
    event1.Source.getModel.return_value = None
    listener.on_text_changed(event1)
    send_listener.dispatch.assert_not_called()

    event2 = MagicMock()
    event2.Source = None
    listener.on_text_changed(event2)
    send_listener.dispatch.assert_not_called()


def test_mcp_turn_mutations_hold_the_lock() -> None:
    from plugin.chatbot.tool_loop_actions import TurnController
    from plugin.framework.event_bus import EventBus

    listener = _make_send_listener()

    class _Guarded(dict):
        def items(self):
            assert listener._mcp_turn_lock.locked()
            return super().items()

        def pop(self, *args, **kwargs):
            assert listener._mcp_turn_lock.locked()
            return super().pop(*args, **kwargs)

        def clear(self):
            assert listener._mcp_turn_lock.locked()
            return super().clear()

    turn = TurnController(session=MagicMock())
    turn.alive = True
    listener._last_mcp_turn = _Guarded({"orig": turn})

    with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=turn):
        listener._events._on_mcp_request(tool="echo", args={}, req_id="n")

    listener._last_mcp_turn = _Guarded({"a": turn})
    with (
        patch("plugin.framework.queue_executor.main.is_current", return_value=False),
        patch("plugin.framework.thread_guard.get_background_task_name", return_value="mcp"),
        patch("plugin.framework.queue_executor.main.post", lambda *args, **kwargs: None),
    ):
        listener._events._on_mcp_result(tool="echo", result_snippet="x", req_id="a")
    assert "a" not in listener._last_mcp_turn

    listener._last_mcp_turn = _Guarded({"z": turn})
    local_bus = EventBus()
    other_bus = EventBus()
    services = MagicMock()
    services.events = local_bus
    tools = MagicMock()
    tools.services = services
    with (
        patch("plugin.app.get_tools", return_value=tools),
        patch("plugin.framework.event_bus.get_event_bus", return_value=other_bus),
    ):
        listener.disposing(None)
    assert not listener._last_mcp_turn


def test_mcp_request_after_teardown_does_not_store() -> None:
    listener = _make_send_listener()
    listener._panel_teardown = True
    listener._events._on_mcp_request(tool="echo", args={}, req_id="late")
    assert listener._last_mcp_turn == {}


def test_mcp_request_waits_then_sees_teardown() -> None:
    import threading
    from plugin.chatbot.tool_loop_actions import TurnController

    listener = _make_send_listener()
    listener._panel_teardown = False
    listener._mcp_turn_lock.acquire()

    finished = threading.Event()
    turn = TurnController(session=MagicMock())
    turn.alive = True

    def target() -> None:
        with patch("plugin.chatbot.tool_loop_actions.current_turn", return_value=turn):
            listener._events._on_mcp_request(tool="echo", args={}, req_id="late")
        finished.set()

    thread = threading.Thread(target=target)
    thread.start()

    assert finished.wait(0.5) is False
    listener._panel_teardown = True
    listener._mcp_turn_lock.release()
    thread.join()

    assert "late" not in listener._last_mcp_turn


def test_get_document_model_without_frame_returns_none(caplog: pytest.LogCaptureFixture) -> None:
    listener = _make_send_listener()
    listener.frame = None
    with caplog.at_level(logging.ERROR, logger="plugin.chatbot.panel"):
        assert listener.get_document_model() is None
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_do_send_sets_error_on_missing_document(caplog: pytest.LogCaptureFixture) -> None:
    listener = _make_send_listener()
    listener.frame = None
    with caplog.at_level(logging.ERROR, logger="plugin.chatbot.panel"):
        listener._do_send()
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    assert send_outcome_terminal_display(listener) == "Error"


def test_do_send_missing_document_keeps_ask_text() -> None:
    listener = _make_send_listener()
    listener.frame = None
    listener.query_control = MagicMock()
    listener.query_control.getModel.return_value = MagicMock()
    with patch("plugin.chatbot.dialogs.get_control_text", return_value="keep this"), patch.object(
        listener, "_read_and_clear_query"
    ) as mock_read_clear:
        listener._do_send()
    mock_read_clear.assert_not_called()


def test_do_send_local_slash_skips_begin_send() -> None:
    listener = _make_send_listener()
    listener.query_control = MagicMock()
    with patch("plugin.chatbot.dialogs.get_control_text", return_value="/help"), patch.object(
        listener, "_begin_send"
    ) as mock_begin, patch("plugin.chatbot.slash_commands.record_slash_lru"):
        listener._do_send()
    mock_begin.assert_not_called()


def test_do_send_answer_slash_calls_begin_send_then_chat() -> None:
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_send_listener()
    listener.query_control = MagicMock()
    listener._require_send_document = MagicMock(return_value=(MagicMock(), "writer"))
    listener._tool_calling = MagicMock()
    listener._voice.resolve_voice_query = MagicMock(side_effect=lambda q: (q, False))
    real_begin = listener._begin_send
    with patch("plugin.chatbot.dialogs.get_control_text", return_value="/summarize budget"), patch(
        "plugin.chatbot.dialogs.set_control_text"
    ), patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model"), patch(
        "plugin.chatbot.panel.dispatch_sidebar_send", return_value=False
    ), patch(
        "plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_CHAT
    ), patch("plugin.framework.config.get_config", return_value=None), patch(
        "plugin.acp.registry.normalize_backend_id", return_value="builtin"
    ), patch.object(listener, "_begin_send", wraps=real_begin) as mock_begin:
        listener._do_send()
    mock_begin.assert_called_once()
    listener._tool_calling._do_send_chat_with_tools.assert_called_once()
    sent_query = listener._tool_calling._do_send_chat_with_tools.call_args[0][0]
    assert "budget" in sent_query


def test_extracted_peer_send_sets_error_on_missing_document(caplog: pytest.LogCaptureFixture) -> None:
    listener = _make_send_listener()
    listener.frame = None
    listener._append_response = MagicMock()
    with caplog.at_level(logging.ERROR, logger="plugin.chatbot.panel"):
        listener._do_send_extracted_peer("hello from peer")
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    assert "hello from peer" in listener._append_response.call_args[0][0]
    listener.session.add_user_message.assert_not_called()
    assert send_outcome_terminal_display(listener) == "Error"


def test_extracted_peer_send_shows_message_when_not_in_chat_mode() -> None:
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_LIBRARIAN

    listener = _make_send_listener()
    listener._require_send_document = MagicMock(return_value=(MagicMock(), "calc"))
    listener._tool_calling = MagicMock()
    listener._append_response = MagicMock()
    with patch("plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_LIBRARIAN):
        listener._do_send_extracted_peer("hello from peer")
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()
    listener._append_response.assert_called_once()
    assert "hello from peer" in listener._append_response.call_args[0][0]
    listener.session.add_user_message.assert_not_called()
    assert send_outcome_terminal_display(listener) == "Error"


@pytest.mark.parametrize("exit_kind", ["missing_document", "wrong_mode"])
def test_extracted_peer_send_keeps_angle_bracket_text_on_early_exit(exit_kind: str) -> None:
    from plugin.chatbot.chat_session import ChatSession
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_LIBRARIAN

    listener = _make_send_listener()
    listener.session = ChatSession()
    listener.rich_text_widget = None
    listener._tool_calling = MagicMock()
    msg = "Mark rows with A1<B1 in red"
    if exit_kind == "missing_document":
        listener.frame = None
    else:
        listener._require_send_document = MagicMock(return_value=(MagicMock(), "calc"))
    with (
        patch("plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_LIBRARIAN),
        patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
        patch("plugin.chatbot.dialogs.set_control_text"),
    ):
        listener._do_send_extracted_peer(msg)
    assert msg in listener.session.messages[-1]["content"]


def test_extracted_peer_send_starts_one_chat_turn() -> None:
    # A second _do_send_chat_with_tools started a second drain; the first never
    # finished and kept the "stream" drain owner, stalling queued peer turns.
    from plugin.chatbot.chat_session import ChatSession
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_send_listener()
    listener.session = ChatSession()
    listener._append_response = MagicMock()
    listener._require_send_document = MagicMock(return_value=(MagicMock(), "calc"))
    listener._tool_calling = MagicMock()
    at_start: list[str] = []
    listener._tool_calling._do_send_chat_with_tools.side_effect = lambda *unused_args, **unused_kwargs: at_start.extend(
        m["content"] for m in listener.session.messages if m["role"] == "user"
    )
    with patch("plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_CHAT):
        listener._do_send_extracted_peer("hello")
    listener._tool_calling._do_send_chat_with_tools.assert_called_once_with("hello", ANY, "calc", skip_append_user=True)
    assert at_start == ["hello"]
    listener._append_response.assert_called_once_with("hello", role="user")


def test_clear_greeting_lookup_does_not_log_missing_document(caplog: pytest.LogCaptureFixture) -> None:
    listener = _make_send_listener()
    listener.frame = None
    clear_listener = ClearButtonListener(listener.session, listener.status_control, listener, greeting="")
    with (
        patch("plugin.framework.prompts.get_greeting_for_document", return_value="Hi"),
        caplog.at_level(logging.ERROR, logger="plugin.chatbot.panel"),
    ):
        clear_listener.on_action_performed(None)
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


class TestAudioRecorderErrorCallback:
    def test_recorder_error_while_recording_ends_the_take(self) -> None:
        listener = _make_send_listener()
        send_model = MagicMock()
        send_model.Label = "Stop Rec"
        listener.send_control.getModel.return_value = send_model
        listener.stop_control.getModel.return_value = MagicMock()
        recorder = MagicMock()
        recorder.state = AudioRecorderState(status="recording")
        recorder.apply_recording_error = MagicMock()
        listener.audio_recorder = recorder
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.RECORDING, False, False, True),
            tool_loop=None,
        )
        listener._append_response = MagicMock()
        listener._record_gesture = RecordGesture(sticky=True)

        listener._voice.on_audio_recorder_error("boom")

        recorder.apply_recording_error.assert_called_once_with("boom")
        assert listener.sidebar_state.send.is_recording is False
        assert listener.sidebar_state.send.is_busy is False
        assert listener._record_gesture.sticky is False
        assert send_model.Label != "Stop Rec"

    def test_recorder_error_during_send_does_not_clear_busy(self) -> None:
        listener = _make_send_listener()
        recorder = MagicMock()
        recorder.state = AudioRecorderState(status="idle")
        recorder.apply_recording_error = MagicMock()
        listener.audio_recorder = recorder
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, True, True, True),
            tool_loop=None,
        )
        listener._record_gesture = RecordGesture(sticky=True)
        assign_send_outcome(listener, "ready")
        listener._start_local_error_turn = MagicMock()

        listener._voice.on_audio_recorder_error("late")

        recorder.apply_recording_error.assert_called_once_with("late")
        listener._start_local_error_turn.assert_not_called()
        assert listener.sidebar_state.send.is_busy is True
        assert listener.sidebar_state.send.has_audio is True
        assert listener.sidebar_state.send.has_text is True
        assert listener._record_gesture.sticky is True
        assert send_outcome_terminal_display(listener) == "Ready"

    def test_recorder_error_while_idle_does_not_paint_error(self) -> None:
        listener = _make_send_listener()
        recorder = MagicMock()
        recorder.state = AudioRecorderState(status="idle")
        recorder.apply_recording_error = MagicMock()
        listener.audio_recorder = recorder
        initial_state = SendButtonState(SendMode.IDLE, True, False, True)
        listener.sidebar_state = SidebarCompositeState(
            send=initial_state,
            tool_loop=None,
        )
        listener._start_local_error_turn = MagicMock()

        listener._voice.on_audio_recorder_error("late")

        recorder.apply_recording_error.assert_called_once_with("late")
        listener._start_local_error_turn.assert_not_called()
        assert listener.sidebar_state.send == initial_state


class TestPanelR14Fixes:
    """Targeted unit tests for R14 sidebar panel fixes."""

    def test_project_closing_line_folds_into_the_owning_turn(self) -> None:
        from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn, current_turn

        listener = _make_send_listener()
        listener.session.messages = []
        turn = begin_send_turn(listener)
        abort_turn(listener)
        assert current_turn(listener) is turn
        listener._project_closing_line("\n\n[Error: boom]\n", turn)
        assert any("Error: boom" in str(m.get("content", "")) for m in listener.session.messages)
        assert current_turn(listener) is turn

    def test_project_closing_line_skips_a_replacement_turn(self) -> None:
        from plugin.chatbot.tool_loop_actions import begin_send_turn, current_turn

        listener = _make_send_listener()
        listener.session.messages = []
        owner = begin_send_turn(listener)
        second_turn = begin_send_turn(listener)
        assert current_turn(listener) is second_turn
        listener._project_closing_line("\n\n[Error: boom]\n", owner)
        assert not any("Error: boom" in str(m.get("content", "")) for m in listener.session.messages)
        assert current_turn(listener) is second_turn

    def test_project_closing_line_skips_when_the_list_was_replaced(self) -> None:
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener = _make_send_listener()
        old_list: list[dict[str, Any]] = []
        listener.session.messages = old_list
        turn = begin_send_turn(listener)
        new_list: list[dict[str, Any]] = []
        listener.session.messages = new_list
        listener._project_closing_line("\n\n[Error: boom]\n", turn)
        assert new_list == []
        assert not any("Error: boom" in str(m.get("content", "")) for m in old_list)

    def test_project_closing_line_without_a_turn_starts_a_local_error(self) -> None:
        from plugin.chatbot.tool_loop_actions import current_turn

        listener = _make_send_listener()
        listener.session.messages = []
        assert current_turn(listener) is None
        listener._project_closing_line("\n\n[Error: boom]\n", None)
        assert any("Error: boom" in str(m.get("content", "")) for m in listener.session.messages)
        assert current_turn(listener) is None

    def test_project_closing_line_does_not_write_a_foreign_live_turn(self) -> None:
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener = _make_send_listener()
        listener.session.messages = [{"role": "system", "content": "s"}]
        initial_len = len(listener.session.messages)
        begin_send_turn(listener)
        listener._project_closing_line("\n\n[Error: boom]\n", None)
        assert len(listener.session.messages) == initial_len

    def test_run_send_drain_passes_the_turn_captured_in_the_except(self) -> None:
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener = _make_send_listener()
        created_turn: list[Any] = []
        captured: list[tuple[str, Any]] = []

        def _fake_do_send() -> None:
            turn = begin_send_turn(listener)
            created_turn.append(turn)
            raise RuntimeError("boom")

        def _fake_project_closing_line(text: str, owner: Any) -> None:
            captured.append((text, owner))

        with (
            patch.object(listener, "_do_send", side_effect=_fake_do_send),
            patch.object(listener, "_project_closing_line", side_effect=_fake_project_closing_line),
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
        ):
            listener._run_send_drain()

        assert len(captured) == 1
        text, owner = captured[0]
        assert owner is created_turn[0]
        assert owner is not None
        assert "boom" in text
        assert send_outcome_terminal_display(listener) == "Error"

    def test_tts_speaks_only_the_assistant_row_appended_after_the_snapshot(self) -> None:
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener = _make_send_listener()
        listener.session.messages = [{"role": "assistant", "content": "prior"}]

        def _fake_do_send() -> None:
            begin_send_turn(listener)
            listener.session.messages.append({"role": "assistant", "content": "new reply"})

        with (
            patch.object(listener, "_do_send", side_effect=_fake_do_send),
            patch("plugin.framework.config.get_config", return_value=True),
            patch("plugin.chatbot.panel_voice.get_config", return_value=True),
            patch("plugin.audio.tts_service.speak_text_async") as mock_speak,
            patch("plugin.audio.tts_service.is_speaking", return_value=False),
        ):
            listener._run_send_drain()

        mock_speak.assert_called_once()
        spoken_text = mock_speak.call_args[0][0]
        assert "new reply" in spoken_text
        assert "prior" not in spoken_text

    def test_ask_text_not_restored_after_user_row_committed(self) -> None:
        from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

        listener = _make_send_listener()
        listener.session = MagicMock()
        listener.session.messages = []
        listener.query_control = MagicMock()
        listener.query_control.getModel.return_value = MagicMock()

        def _fake_chat_with_tools(
            query: str,
            model: Any,
            doc_type: str,
            skip_append_user: bool = False,
            *,
            user_transcript_text: str | None = None,
        ) -> None:
            display = user_transcript_text if user_transcript_text else query
            listener.session.messages.append({"role": "user", "content": display})
            raise RuntimeError("after commit")

        with (
            patch("plugin.chatbot.dialogs.get_control_text", return_value="some text"),
            patch("plugin.chatbot.dialogs.set_control_text"),
            patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model", return_value=None),
            patch("plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_CHAT),
            patch("plugin.framework.config.get_config", return_value="builtin"),
            patch.object(listener._tool_calling, "_do_send_chat_with_tools", side_effect=_fake_chat_with_tools),
            patch.object(listener, "_restore_query_text") as mock_restore,
        ):
            listener.get_document_model = MagicMock(return_value=MagicMock())
            listener.cached_doc_type = "writer"
            listener.audio_wav_path = None
            listener._stt_inflight = False
            listener.sidebar_state = SidebarCompositeState(
                send=SendButtonState(SendMode.BUSY, False, False, True),
                tool_loop=None,
            )

            with pytest.raises(RuntimeError, match="after commit"):
                listener._do_send()

            mock_restore.assert_not_called()

    def test_record_start_oserror_resets_recording(self) -> None:
        listener = _make_send_listener()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.IDLE, False, False, True),
            tool_loop=None,
        )
        send_model = MagicMock()
        send_model.Label = "Record"
        listener.send_control.getModel.return_value = send_model
        listener.send_control.getPosSize.return_value = None
        listener.stop_control.getModel.return_value = MagicMock()
        listener.audio_recorder = MagicMock()
        listener.audio_recorder.start_recording.side_effect = OSError("device busy")
        listener._append_response = MagicMock()

        with patch("plugin.chatbot.panel.log.exception") as mock_log_exc:
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
            assert mock_log_exc.called
            mock_log_exc.assert_any_call("start_recording failed")

        assert not listener.sidebar_state.send.is_recording
        assert not listener.sidebar_state.send.is_busy
        assert send_model.Label != "Stop Rec"

    def test_idle_sm_state_read_raises(self) -> None:
        from plugin.chatbot.tool_loop_state import ToolLoopState

        listener = _make_send_listener()
        assert listener.sidebar_state.tool_loop is None

        with pytest.raises(RuntimeError, match="without active session"):
            _ = listener._tool_calling._sm_state

        tl = ToolLoopState(
            round_num=0,
            pending_tools=[],
            max_rounds=1,
            async_tools=frozenset(),
        )
        listener._tool_calling._sm_state = tl
        assert listener.sidebar_state.tool_loop is tl
        assert listener._tool_calling._sm_state.round_num == 0

        listener._tool_calling._sm_state = None
        assert listener.sidebar_state.tool_loop is None


class TestJ02Regression:
    def test_non_english_control_label_dispatch(self) -> None:
        """With the control label set to a non-English string while _button_action is
        SEND / RECORD / ACCEPT / CHANGE, the click dispatches the same event as the English label did."""
        listener = _make_send_listener()
        listener.dispatch = MagicMock()
        send_model = MagicMock()
        send_model.Enabled = True
        listener.send_control.getModel.return_value = send_model

        # SEND with non-English label (e.g. "Envoyer")
        send_model.Label = "Envoyer"
        listener._button_action = ButtonAction.SEND
        listener.on_action_performed(MagicMock())
        assert listener.dispatch.call_args[0][0].kind == SendEventKind.SEND_CLICKED

        # RECORD with non-English label (e.g. "Enregistrer")
        send_model.Label = "Enregistrer"
        listener._button_action = ButtonAction.RECORD
        listener.on_action_performed(MagicMock())
        assert listener.dispatch.call_args[0][0].kind == SendEventKind.RECORD_CLICKED

        # ACCEPT with non-English label (e.g. "Accepter")
        send_model.Label = "Accepter"
        listener._button_action = ButtonAction.ACCEPT
        with patch.object(listener._events, "finish_inline_web_approval") as mock_finish:
            listener.on_action_performed(MagicMock())
            mock_finish.assert_called_once_with(True)

    def test_accept_double_click_ignores_second_queued_approval(self) -> None:
        from plugin.chatbot.panel_events import APPROVAL_CLICK_GUARD_SEC

        listener = _make_send_listener()
        send_model = MagicMock()
        send_model.Enabled = True
        send_model.Label = "Send"
        listener.send_control.getModel.return_value = send_model

        now = [100.0]
        ev1 = threading.Event()
        ev2 = threading.Event()

        def on_done_1(_approved: bool) -> None:
            listener._events.begin_inline_web_approval("cmd 2", ev2, allow_change=False)

        with patch("plugin.chatbot.panel_events.time.monotonic", side_effect=lambda: now[0]):
            listener._events.begin_inline_web_approval("cmd 1", ev1, allow_change=False, on_done=on_done_1)
            now[0] += APPROVAL_CLICK_GUARD_SEC + 0.2
            notify_record_mouse_pressed(listener)
            listener.on_action_performed(MagicMock())
            notify_record_mouse_released(listener)
            assert ev1.is_set() and getattr(ev1, "approved", None) is True
            assert listener._approval_event is ev2

            now[0] += 0.05
            notify_record_mouse_pressed(listener)
            listener.on_action_performed(MagicMock())
            notify_record_mouse_released(listener)
            assert not ev2.is_set()
            assert listener._approval_event is ev2

            now[0] += APPROVAL_CLICK_GUARD_SEC
            notify_record_mouse_pressed(listener)
            listener.on_action_performed(MagicMock())
            notify_record_mouse_released(listener)
            assert ev2.is_set() and getattr(ev2, "approved", None) is True

    def test_sticky_record_clicked_status_path(self) -> None:
        """Test that a sticky RECORD_CLICKED effect takes the hands-free status path
        via recording_status and a non-sticky one does not."""
        from plugin.chatbot.send_state import UpdateUIEffect

        listener = _make_send_listener()
        listener.send_control.getPosSize.return_value = SimpleNamespace(X=0, Y=0, Width=100, Height=30)
        listener._set_status = MagicMock()
        listener._record_gesture = RecordGesture(sticky=True)

        sticky_effect = UpdateUIEffect(
            send_enabled=True,
            stop_enabled=True,
            send_label="Stop Rec",
            status_text="Recording audio...",
            recording_status=True,
        )
        listener._interpret_effect(sticky_effect)
        listener._set_status.assert_called_with(hands_free_status_text())

        listener._set_status.reset_mock()
        listener._record_gesture = RecordGesture(sticky=False)
        listener._interpret_effect(sticky_effect)
        assert listener._set_status.call_args[0][0] != hands_free_status_text()

    def test_nested_reenter_replay_and_reraise_on_effect_failure(self) -> None:
        """Stub _interpret_effect for StartCaptureEffect appends SendEvent(SendEventKind.ERROR_OCCURRED)
        to _dispatch_reenter and raises. The exception propagates, reenter drains, and sidebar_state.send is not recording."""
        from plugin.chatbot.send_state import StartCaptureEffect

        listener = _make_send_listener()
        orig_interpret = listener._interpret_effect

        def _bad_interpret(effect: Any) -> None:
            if isinstance(effect, StartCaptureEffect):
                if listener._dispatch_reenter is not None:
                    listener._dispatch_reenter.append(SendEvent(SendEventKind.ERROR_OCCURRED))
                raise RuntimeError("Failed to start capture")
            orig_interpret(effect)

        listener._interpret_effect = _bad_interpret
        with pytest.raises(RuntimeError, match="Failed to start capture"):
            listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))

        assert listener.sidebar_state.send.is_recording is False

    def test_plain_transcript_appends_delta_and_scrolls(self) -> None:
        """Plain transcript view appends delta chunk and scrolls to end without calling render_session_messages."""
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        listener = _make_send_listener()
        listener.session = MagicMock()
        listener.session.messages = []
        begin_send_turn(listener)
        resp_model = MagicMock()
        listener.response_control = MagicMock()
        listener.response_control.getModel.return_value = resp_model
        listener.response_control.getText.return_value = "Existing: "
        listener.rich_text_widget = None

        with patch.object(listener, "render_session_messages") as mock_render:
            listener._append_response("Hello delta")
            mock_render.assert_not_called()
            listener.response_control.setText.assert_called_once_with("Existing: Hello delta")
            listener.response_control.setSelection.assert_called_once()

    def test_append_response_paints_stop_tail_until_close(self) -> None:
        """Stop abort still lets the drain fold the flushed batcher tail once."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

        listener = _make_send_listener()
        session = ChatSession("sys", session_id="stop-tail")
        session.add_user_message("q")
        listener.session = session
        listener.rich_text_widget = None
        listener.response_control = MagicMock()
        listener.response_control.getModel.return_value = MagicMock()
        listener.response_control.getText.return_value = "Hello "
        turn = begin_send_turn(listener)
        turn.fold_chunk(listener, "Hello ")
        listener._stop_requested_fallback = True
        abort_turn(listener)
        with patch("plugin.chatbot.dialogs.get_control_text", return_value="Hello "), patch(
            "plugin.chatbot.dialogs.set_control_text"
        ) as mock_set:
            listener._append_response("world!")
            mock_set.assert_called_once_with(listener.response_control, "Hello world!")
        assert turn.open_text() == "Hello world!"
        turn.close_stopped(listener, None)
        with patch("plugin.chatbot.dialogs.set_control_text") as mock_late:
            listener._append_response(" late")
        mock_late.assert_not_called()

    def test_append_response_paints_stop_tail_on_rich_widget_until_close(self) -> None:
        """Stop abort still lets the rich sidebar fold the flushed batcher tail once."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

        listener = _make_send_listener()
        session = ChatSession("sys", session_id="stop-tail-rich")
        session.add_user_message("q")
        listener.session = session
        widget = MagicMock()
        listener.rich_text_widget = widget
        turn = begin_send_turn(listener)
        turn.fold_chunk(listener, "Hello ")
        listener._stop_requested_fallback = True
        abort_turn(listener)
        with patch.object(listener, "_run_rich_ui", side_effect=lambda fn, *a, **k: fn(*a, **k)):
            listener._append_response("world!")
        widget.stream_session.assert_called_once_with(session)
        assert turn.open_text() == "Hello world!"
        turn.close_stopped(listener, None)
        widget.stream_session.reset_mock()
        with patch.object(listener, "_run_rich_ui", side_effect=lambda fn, *a, **k: fn(*a, **k)):
            listener._append_response(" late")
        widget.stream_session.assert_not_called()

    def test_append_response_refuses_chunk_after_non_stop_abort(self) -> None:
        """A handler finish that aborts without Stop must not paint or add a row."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

        listener = _make_send_listener()
        session = ChatSession("sys", session_id="non-stop-abort")
        session.add_user_message("q")
        listener.session = session
        listener.rich_text_widget = None
        listener.response_control = MagicMock()
        listener.response_control.getModel.return_value = MagicMock()
        listener.response_control.getText.return_value = "Answer."
        turn = begin_send_turn(listener)
        turn.fold_chunk(listener, "Answer.")
        abort_turn(listener)
        with patch("plugin.chatbot.dialogs.set_control_text") as mock_set:
            listener._append_response(" late")
        mock_set.assert_not_called()
        assert turn.open_text() == "Answer."

    def test_do_send_early_returns_restore_ask_text(self) -> None:
        """_do_send restores Ask text if an exception occurs before committing the user message."""
        listener = _make_send_listener()
        ask = _AskBox("Draft message")
        listener.query_control = ask
        listener.session = MagicMock()
        listener.session.messages = []

        with patch.object(listener, "_require_send_document", return_value=(MagicMock(), "writer")), \
             patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                listener._do_send()
            assert ask.getText() == "Draft message"

    def test_api_error_empty_ask_shows_record(self) -> None:
        listener = _make_send_listener()
        send_model = MagicMock()
        send_model.Label = "Send"
        listener.send_control.getModel.return_value = send_model
        listener.query_control = _AskBox("")
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, True, False, True),
            tool_loop=None,
        )
        assign_send_outcome(listener, "error")
        with (
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.panel.drop_turn"),
            patch("plugin.doc.peer_message.kick_pending_peer_starts"),
        ):
            listener._close_turn_ui(speak=False)
        assert listener.sidebar_state.send.has_text is False
        assert send_model.Label == "Record"

    def test_disposing_unsubscribes_subscriptions(self) -> None:
        """disposing loops and unsubscribes all (bus, event_name, handler) tuples in self._subscriptions."""
        listener = _make_send_listener()
        bus1 = MagicMock()
        bus2 = MagicMock()
        h1 = MagicMock()
        h2 = MagicMock()
        listener._subscribe(bus1, "evt1", h1)
        listener._subscribe(bus2, "evt2", h2)

        listener.disposing(None)
        bus1.unsubscribe.assert_called_once_with("evt1", h1)
        bus2.unsubscribe.assert_called_once_with("evt2", h2)
        assert len(listener._subscriptions) == 0





@pytest.mark.parametrize("in_tool_loop", [False, True], ids=["idle", "during_tool_loop"])
def test_append_output_persists_slash_local_on_session(in_tool_loop: bool):
    from plugin.chatbot.chat_session import SLASH_LOCAL

    session = SimpleNamespace(messages=[], history_notice="")
    turn = SimpleNamespace(session=session) if in_tool_loop else None
    listener = _make_send_listener()
    listener.session = session
    widget = MagicMock()
    listener.rich_text_widget = widget
    with patch.object(listener, "_run_rich_ui", side_effect=lambda fn, *a, **k: fn(*a, **k)), patch("plugin.chatbot.panel.running_turn", return_value=turn):
        listener.append_output("\nSlash commands:\n")
    assert session.messages[-1][SLASH_LOCAL] is True
    if in_tool_loop:
        widget.stream_session.assert_called_once_with(session)
    else:
        widget.paint_session.assert_called_once_with(session)


def test_append_output_falls_back_to_response_control_without_session():
    listener = _make_send_listener()
    listener.session = None
    response = MagicMock()
    listener.response_control = response
    with patch("plugin.chatbot.dialogs.get_control_text", return_value=""), patch("plugin.chatbot.dialogs.set_control_text") as set_text, patch.object(listener, "_scroll_response_to_bottom"):
        listener.append_output("\n/help line\n")
    set_text.assert_called_once_with(response, "\n/help line\n")


def test_on_capture_stopped_when_stop_requested_clears_busy_in_real_fsm(tmp_path):
    """Stop during reap ends the send cleanly and clears is_busy on the real send FSM."""
    import os

    listener = _make_send_listener()
    wav_path = str(tmp_path / "test.wav")
    with open(wav_path, "wb") as f:
        f.write(b"fake-wav")

    # Start recording
    listener.dispatch(SendEvent(SendEventKind.RECORD_CLICKED))
    assert listener.sidebar_state.send.is_recording is True

    # User clicks Stop Rec: triggers stop, sets _wait_for_take
    listener.audio_recorder = MagicMock()
    listener.audio_recorder.stop_recording.return_value = None
    listener.audio_recorder.stop_deferred = True

    listener.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))
    assert listener._wait_for_take is True
    assert listener.sidebar_state.send.is_busy is True

    # While child is exiting, user clicks Stop: latches stop_requested
    listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
    assert listener.stop_requested is True
    assert listener.sidebar_state.send.is_busy is True

    # Now background stop job completes and delivers the WAV path
    listener._voice.on_capture_stopped(wav_path)

    # Must clear _wait_for_take and clear is_busy on the real FSM
    assert listener._wait_for_take is False
    assert listener.sidebar_state.send.is_busy is False
    assert not os.path.exists(wav_path)


from plugin.framework.deal_shim import DEAL_MAX_HTML_CHUNK


@pytest.mark.parametrize(
    "chunks, role, expected",
    [
        pytest.param(
            ["Hello <st", "rong>World</str", "ong>!"],
            "assistant",
            "Current: Hello World!",
            id="streaming_split_tags",
        ),
        pytest.param(
            ["<p>Hello</p>"],
            "user",
            "Current: Hello",
            id="direct_non_assistant_html",
        ),
        pytest.param(
            ["<p>" + ("y" * (DEAL_MAX_HTML_CHUNK + 1)) + "</p>"],
            "assistant",
            "Current: " + ("y" * (DEAL_MAX_HTML_CHUNK + 1)),
            id="long_assistant_chunk_over_deal_limit",
        ),
    ],
)
def test_append_response_plain_text_strips_tags(chunks, role, expected):
    import threading

    from plugin.chatbot.tool_loop_actions import begin_send_turn
    from tests.conftest import make_mock_send_button_listener

    send = make_mock_send_button_listener()
    send.rich_text_widget = None
    send.response_control = MagicMock()
    send.response_control.getModel.return_value = MagicMock()
    send.session = MagicMock()
    send.session.messages = []
    send._scroll_response_to_bottom = MagicMock()
    begin_send_turn(send)
    text_buf = ["Current: "]

    with (
        patch("plugin.chatbot.dialogs.get_control_text", side_effect=lambda _ctrl: text_buf[0]),
        patch("plugin.chatbot.dialogs.set_control_text", side_effect=lambda _ctrl, val: text_buf.__setitem__(0, val)),
        patch("plugin.chatbot.panel.threading.current_thread", return_value=threading.main_thread()),
    ):
        for chunk in chunks:
            send._append_response(chunk, role=role)

    assert text_buf[0] == expected


def _make_do_send_listener() -> SimpleNamespace:
    """Build a SimpleNamespace listener for _do_send routing tests only."""
    import types
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags
    from plugin.chatbot.panel_voice import PanelVoiceController

    query_control = MagicMock()
    query_control.getModel.return_value = True

    send_handlers = SimpleNamespace(
        _run_specialized=MagicMock(),
        _do_send_direct_image=MagicMock(),
        _do_send_via_agent_backend=MagicMock(),
    )
    tool_calling = SimpleNamespace(
        _do_send_chat_with_tools=MagicMock(),
    )

    send_initial = SendButtonState(
        mode=SendMode.IDLE,
        has_text=False,
        has_audio=False,
        audio_supported=True,
    )
    sidebar_state = SidebarCompositeState(send=send_initial, tool_loop=None)

    listener = SimpleNamespace(
        ctx=MagicMock(),
        frame_session=None,
        session=None,
        sidebar_mode_flags=SidebarModeFlags(),
        sidebar_state=sidebar_state,
        _record_gesture=RecordGesture(),
        _empty_take_count=0,
        ensure_path_fn=None,
        initial_doc_type=None,
        cached_doc_type="writer",
        cached_uno_services=frozenset({"com.sun.star.text.TextDocument"}),
        audio_wav_path=None,
        chat_mode_selector=MagicMock(),
        model_selector=MagicMock(),
        status_control=None,
        query_control=query_control,
        _active_mode="",
        _mode_topic="",
        _stt_inflight=False,
        queue_executor=None,
        _set_status=MagicMock(),
        get_document_model=MagicMock(return_value=object()),
        _append_response=MagicMock(),
        _restore_query_text=MagicMock(),
        _send_handlers=send_handlers,
        _tool_calling=tool_calling,
        _orphan_send_outcome=None,
    )
    listener._require_send_document = types.MethodType(SendButtonListener._require_send_document, listener)
    listener._fail_send = types.MethodType(SendButtonListener._fail_send, listener)
    listener._read_and_clear_query = types.MethodType(SendButtonListener._read_and_clear_query, listener)
    listener._begin_send = types.MethodType(SendButtonListener._begin_send, listener)
    listener._selector_mode = types.MethodType(SendButtonListener._selector_mode, listener)
    listener._set_query = types.MethodType(SendButtonListener._set_query, listener)
    listener._voice = PanelVoiceController(listener)
    return listener


def _patch_do_send(listener, *, sidebar_mode: str):
    from plugin.chatbot.chat_sidebar_mode import SidebarModeFlags

    listener.sidebar_mode_flags = SidebarModeFlags(include_brainstorming=True, include_writing_plan=True)
    return (
        patch("plugin.chatbot.panel.update_activity_state"),
        patch("plugin.chatbot.dialogs.get_control_text", return_value="Hello"),
        patch("plugin.chatbot.dialogs.set_control_text"),
        patch("plugin.framework.config.get_config", return_value=None),
        patch("plugin.acp.registry.normalize_backend_id", return_value="builtin"),
        patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model"),
        patch(
            "plugin.chatbot.panel.mode_from_selector_with_flags",
            return_value=sidebar_mode,
        ),
    )


def test_do_send_enters_librarian_when_selector_is_librarian():
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_LIBRARIAN

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_LIBRARIAN)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._run_specialized.assert_called_once()
    assert listener._send_handlers._run_specialized.call_args.kwargs.get("mode") == CHAT_MODE_LIBRARIAN
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()


def test_do_send_writer_writing_plan_uses_subagent():
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_WRITING_PLAN

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_WRITING_PLAN)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._run_specialized.assert_called_once()
    assert listener._send_handlers._run_specialized.call_args.kwargs.get("mode") == CHAT_MODE_WRITING_PLAN
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()


def test_do_send_calc_writing_plan_stays_on_chat_tools():
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_WRITING_PLAN

    listener = _make_do_send_listener()
    listener.cached_doc_type = "calc"
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_WRITING_PLAN)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._run_specialized.assert_not_called()
    listener._tool_calling._do_send_chat_with_tools.assert_called_once()


def test_do_send_chat_even_when_user_memory_missing():
    """Dropdown is the door: Chat + empty USER.md must not intercept (#346)."""
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_CHAT)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patch(
        "plugin.chatbot.memory.MemoryStore"
    ) as mock_store:
        mock_store.return_value.read.return_value = ""
        SendButtonListener._do_send(listener)

    listener._send_handlers._run_specialized.assert_not_called()
    listener._tool_calling._do_send_chat_with_tools.assert_called_once()
    mock_store.assert_not_called()


def test_do_send_uses_document_chat_when_selector_is_chat():
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_CHAT)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._run_specialized.assert_not_called()
    listener._tool_calling._do_send_chat_with_tools.assert_called_once()


def test_do_send_agent_backend_exception_does_not_start_builtin():
    """A failed external agent must not continue into the builtin chat turn."""
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_do_send_listener()
    listener._send_handlers._do_send_via_agent_backend.side_effect = RuntimeError("acp down")
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_CHAT)
    with patches[0], patches[1], patches[2], patches[3], patch(
        "plugin.acp.registry.normalize_backend_id", return_value="hermes"
    ), patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._do_send_via_agent_backend.assert_called_once()
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()
    assert send_outcome_terminal_display(listener) == "Error"
    assert listener._set_status.call_args[0][0] == "Error"
    shown = listener._append_response.call_args[0][0]
    assert "Agent backend error" in shown
    assert "acp down" in shown


def test_do_send_agent_backend_lookup_exception_does_not_start_builtin():
    """An exception while reading the agent backend must not start builtin chat."""
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_CHAT)
    with patches[0], patches[1], patches[2], patch(
        "plugin.framework.config.get_config", side_effect=RuntimeError("config boom")
    ), patches[4], patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._do_send_via_agent_backend.assert_not_called()
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()
    assert send_outcome_terminal_display(listener) == "Error"
    shown = listener._append_response.call_args[0][0]
    assert "config boom" in shown


def test_do_send_agent_backend_success_skips_builtin():
    """A completed external-agent send stays on that path."""
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_do_send_listener()
    patches = _patch_do_send(listener, sidebar_mode=CHAT_MODE_CHAT)
    with patches[0], patches[1], patches[2], patches[3], patch(
        "plugin.acp.registry.normalize_backend_id", return_value="hermes"
    ), patches[5], patches[6]:
        SendButtonListener._do_send(listener)

    listener._send_handlers._do_send_via_agent_backend.assert_called_once()
    listener._tool_calling._do_send_chat_with_tools.assert_not_called()
    listener._append_response.assert_not_called()


def test_skip_legacy_assistant_stream_chunk_preserves_chat_model_text():
    from plugin.chatbot.panel import skip_legacy_assistant_stream_chunk

    assert skip_legacy_assistant_stream_chunk("[Using chat model.]") is False


class TestStopDuringSetup:
    """Stop pressed after storing the user row and before streaming starts."""

    @staticmethod
    def _make_panel_with_widget() -> tuple[SendButtonListener, list[str], _FakeStatusControl]:
        from plugin.chatbot.chat_session import ChatSession

        listener = _make_send_listener()
        listener.session = ChatSession("system prompt")
        listener.send_control = None
        status = _FakeStatusControl()
        listener.status_control = status
        appended: list[str] = []

        class _FakeRichWidget:
            def append_chunk(self, text: str) -> None:
                appended.append(text)

            def stream_session(self, session: Any) -> None:
                pass

        listener.rich_text_widget = _FakeRichWidget()
        listener.query_control = MagicMock()
        listener.query_control.getModel.return_value = MagicMock()
        listener.sidebar_state = SidebarCompositeState(
            send=SendButtonState(SendMode.BUSY, False, False, True),
            tool_loop=None,
        )
        return listener, appended, status

    def test_stop_during_setup_writes_stop_row_and_clears_tool_loop(self) -> None:
        listener, appended, status = self._make_panel_with_widget()
        begin_send_turn(listener)

        def _body_with_stop_during_setup() -> None:
            listener.session.add_user_message("Hello")
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._tool_calling._start_tool_calling_async(
                MagicMock(), MagicMock(), 100, MagicMock(), 3, query_text="Hello"
            )

        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener._run_turn_drain(
                body=_body_with_stop_during_setup,
                on_close=lambda: listener._close_turn_ui(speak=True),
                stop_before_body=True,
            )

        stop_rows = [
            msg
            for msg in listener.session.messages
            if msg.get("role") == "assistant" and msg.get("content") == STOP_LINE
        ]
        assert len(stop_rows) == 1
        assert appended.count(STOP_LINE) == 1
        assert status.getText() == "Stopped"
        assert listener.sidebar_state.tool_loop is None

    def test_stop_after_committed_answer_keeps_answer_and_ready_status(self) -> None:
        listener, appended, status = self._make_panel_with_widget()
        listener._send_cancellation = SendCancellation()
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")
        listener.session.add_user_message("Hello")
        listener.session.add_assistant_message("The full answer.")

        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._close_turn_ui(speak=True)

        assert [
            (msg.get("role"), msg.get("content")) for msg in listener.session.messages
        ] == [
            ("system", "system prompt"),
            ("user", "Hello"),
            ("assistant", "The full answer."),
        ]
        assert appended == []
        assert status.getText() == "Ready"

    def test_stop_after_open_row_still_closes_stopped(self) -> None:
        listener, appended, status = self._make_panel_with_widget()
        listener._send_cancellation = SendCancellation()
        begin_send_turn(listener)
        listener.session.add_user_message("Hello")
        listener._append_response("\n[Using image model (direct).]\n")

        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._close_turn_ui(speak=True)

        assert [
            (msg.get("role"), msg.get("content")) for msg in listener.session.messages
        ] == [
            ("system", "system prompt"),
            ("user", "Hello"),
            ("assistant", "[Using image model (direct).]"),
            ("assistant", STOP_LINE),
        ]
        assert appended.count(STOP_LINE) == 1
        assert status.getText() == "Stopped"

    def test_close_after_stream_stop_adds_no_second_stop_row(self) -> None:
        listener, appended, status = self._make_panel_with_widget()
        listener._send_cancellation = SendCancellation()
        turn = begin_send_turn(listener)
        listener.session.add_user_message("Hello")

        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            turn.close_stopped(listener)
            assign_send_outcome(listener, "stopped")
            finalize_sidebar_assistant_response(listener, allow_rerender=False)
            listener._close_turn_ui(speak=True)

        stop_rows = [
            msg
            for msg in listener.session.messages
            if msg.get("role") == "assistant" and msg.get("content") == STOP_LINE
        ]
        assert len(stop_rows) == 1
        assert appended.count(STOP_LINE) == 1
        assert status.getText() == "Stopped"
        assert listener.sidebar_state.tool_loop is None

    def test_stop_during_setup_returns_to_idle_when_history_write_fails(self) -> None:
        listener, appended, status = self._make_panel_with_widget()
        listener._send_cancellation = SendCancellation()
        begin_send_turn(listener)
        listener.session.add_user_message("Hello")
        listener.session.db = MagicMock()
        listener.session.db.add_message.side_effect = OSError("disk full")

        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", return_value=""),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._close_turn_ui(speak=True)

        assert not listener.sidebar_state.send.is_busy
        assert appended.count(STOP_LINE) == 1
        assert status.getText() == "Stopped"

    @staticmethod
    def _make_panel_with_query(initial: str) -> tuple[SendButtonListener, dict[str, str], list[str], _FakeStatusControl]:
        listener, appended, status = TestStopDuringSetup._make_panel_with_widget()
        listener.image_model_selector = None
        listener._send_cancellation = SendCancellation()
        ask = {"text": initial}
        listener._set_query = lambda text: ask.__setitem__("text", text)  # type: ignore[method-assign]
        return listener, ask, appended, status

    @staticmethod
    def _drain(listener: SendButtonListener, ask: dict[str, str], body: Any) -> None:
        with (
            patch("plugin.framework.config.get_config", return_value=False),
            patch("plugin.chatbot.panel_voice.get_config", return_value=False),
            patch("plugin.chatbot.dialogs.get_control_text", side_effect=lambda *_a, **_k: ask["text"]),
            patch("plugin.chatbot.panel.stop_tts"),
        ):
            listener._run_turn_drain(
                body=body,
                on_close=lambda: listener._close_turn_ui(speak=True),
                stop_before_body=True,
            )

    def test_stop_before_chat_setup_restores_ask_and_shows_stopped(self) -> None:
        listener, ask, appended, status = self._make_panel_with_query("Summarize this doc")
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")

        def _body() -> None:
            asked = listener._read_and_clear_query()
            assert asked == "Summarize this doc"
            assert ask["text"] == ""
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._tool_calling._do_send_chat_with_tools(asked, MagicMock(), "writer")

        self._drain(listener, ask, _body)

        assert ask["text"] == "Summarize this doc"
        assert status.getText() == "Stopped"
        assert appended == []
        assert len(listener.session.messages) == 1
        assert listener.sidebar_state.send.has_text is True

    def test_stop_before_chat_setup_keeps_newer_draft_in_ask(self) -> None:
        listener, ask, appended, status = self._make_panel_with_query("Summarize this doc")
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")

        def _body() -> None:
            asked = listener._read_and_clear_query()
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            ask["text"] = "a newer draft"
            listener._tool_calling._do_send_chat_with_tools(asked, MagicMock(), "writer")

        self._drain(listener, ask, _body)

        assert ask["text"] == "Summarize this doc\na newer draft"
        assert status.getText() == "Stopped"
        assert appended == []
        assert len(listener.session.messages) == 1
        assert listener.sidebar_state.send.has_text is True

    def test_stop_during_client_setup_restores_ask_and_shows_stopped(self) -> None:
        listener, ask, appended, status = self._make_panel_with_query("Expanded prompt")
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")

        def _stop_on_ensure(panel: Any, _cfg: Any) -> MagicMock:
            panel.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            return MagicMock()

        def _body() -> None:
            asked = listener._read_and_clear_query()
            assert asked == "Expanded prompt"
            listener._tool_calling._do_send_chat_with_tools(
                asked,
                MagicMock(),
                "writer",
                user_transcript_text="/summarize",
            )

        with (
            patch("plugin.chatbot.tool_loop.build_tool_execute_fn", return_value=MagicMock()),
            patch("plugin.chatbot.tool_loop.sync_sidebar_text_model", return_value=None),
            patch("plugin.chatbot.tool_loop.get_config", return_value=1024),
            patch("plugin.chatbot.tool_loop.get_api_config", return_value={"model": "m"}),
            patch("plugin.chatbot.tool_loop.validate_api_config", return_value=(True, "")),
            patch("plugin.chatbot.tool_loop._ensure_llm_client", side_effect=_stop_on_ensure),
        ):
            self._drain(listener, ask, _body)

        assert ask["text"] == "/summarize"
        assert status.getText() == "Stopped"
        assert appended == []
        assert len(listener.session.messages) == 1
        assert listener.sidebar_state.send.has_text is True

    def test_stop_before_peer_setup_keeps_ask_and_closes_stopped(self) -> None:
        listener, ask, appended, status = self._make_panel_with_query("User draft")
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")

        def _body() -> None:
            listener.session.add_user_message("peer body")
            listener.dispatch(SendEvent(SendEventKind.STOP_CLICKED))
            listener._tool_calling._do_send_chat_with_tools(
                "peer body", MagicMock(), "writer", skip_append_user=True
            )

        self._drain(listener, ask, _body)

        assert ask["text"] == "User draft"
        assert status.getText() == "Stopped"
        assert appended.count(STOP_LINE) == 1

    def test_mode_switch_before_chat_setup_restores_ask_without_stopped_status(self) -> None:
        from plugin.chatbot.chat_session import ChatSession

        listener, ask, appended, status = self._make_panel_with_query("Draft before switch")
        begin_send_turn(listener)
        assign_send_outcome(listener, "ready")

        def _body() -> None:
            asked = listener._read_and_clear_query()
            assert asked == "Draft before switch"
            listener.set_session(ChatSession("other mode"))
            listener._tool_calling._do_send_chat_with_tools(asked, MagicMock(), "writer")

        self._drain(listener, ask, _body)

        assert ask["text"] == "Draft before switch"
        assert status.getText() == "Ready"
        assert appended == []
        assert listener.sidebar_state.send.has_text is True


def test_text_updated_while_speaking_keeps_stop_enabled() -> None:
    listener_a = _make_send_listener()
    stop_model_a = MagicMock()
    stop_model_a.Enabled = True
    listener_a.send_control.getModel.return_value = MagicMock()
    listener_a.stop_control.getModel.return_value = stop_model_a
    listener_a.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.IDLE, False, False, True),
        tool_loop=None,
    )
    listener_a._voice.speaking = True

    listener_b = _make_send_listener()
    stop_model_b = MagicMock()
    stop_model_b.Enabled = False
    listener_b.send_control.getModel.return_value = MagicMock()
    listener_b.stop_control.getModel.return_value = stop_model_b
    listener_b.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.IDLE, False, False, True),
        tool_loop=None,
    )

    with patch("plugin.audio.tts_service.is_speaking", return_value=True):
        listener_a.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))
        listener_b.dispatch(SendEvent(SendEventKind.TEXT_UPDATED, has_text=True))

    assert stop_model_a.Enabled is True
    assert stop_model_b.Enabled is False


def test_slash_send_early_exception_restores_command_not_expanded_prompt() -> None:
    from plugin.chatbot.panel import _continue_do_send
    from plugin.chatbot.slash_commands import SlashRun, parse_slash_text

    listener = _make_send_listener()
    listener.get_document_model = MagicMock(return_value=MagicMock())
    listener.cached_doc_type = "writer"
    listener.query_control = MagicMock()
    listener.query_control.getModel.return_value = MagicMock()
    listener.query_control.getModel().Text = "/summarize"
    listener.frame_session = MagicMock()
    restored: list[str] = []
    listener._restore_query_text = restored.append  # type: ignore[assignment]
    parsed = parse_slash_text("/summarize")
    assert parsed is not None
    cmd, _arg = parsed

    with (
        patch("plugin.chatbot.dialogs.get_control_text", return_value="/summarize"),
        patch("plugin.chatbot.panel.parse_slash_text", return_value=(cmd, "")),
        patch("plugin.chatbot.panel.plan_slash", return_value=SlashRun.ANSWER),
        patch("plugin.chatbot.panel.slash_run_needs_send", return_value=True),
        patch("plugin.chatbot.panel.build_slash_answer_query", return_value="LONG EXPANDED PROMPT"),
        patch("plugin.chatbot.panel.slash_answer_is_local_only", return_value=False),
        patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model", side_effect=RuntimeError("boom")),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            listener._do_send()

    assert restored == ["/summarize"]

    # Voice take with no STT model must restore the command, not the built prompt.
    restored.clear()
    listener.audio_wav_path = "take.wav"
    with (
        patch("plugin.chatbot.dialogs.get_control_text", return_value="/summarize"),
        patch("plugin.chatbot.panel.parse_slash_text", return_value=(cmd, "")),
        patch("plugin.chatbot.panel.plan_slash", return_value=SlashRun.ANSWER),
        patch("plugin.chatbot.panel.slash_run_needs_send", return_value=True),
        patch("plugin.chatbot.panel.build_slash_answer_query", return_value="LONG EXPANDED PROMPT"),
        patch("plugin.audio.stt_service.uses_local_stt", return_value=False),
        patch("plugin.framework.client.model_fetcher.get_text_model", return_value="text-only"),
        patch("plugin.framework.client.model_fetcher.has_native_audio", return_value=False),
        patch("plugin.framework.client.model_fetcher.get_stt_model", return_value=""),
        patch("plugin.chatbot.panel_voice.get_current_endpoint", return_value="https://example.invalid"),
    ):
        listener._do_send()

    assert restored == ["/summarize"]

    # Raising inside build_slash_answer_query must still restore the command.
    restored.clear()
    listener.audio_wav_path = None
    with (
        patch("plugin.chatbot.dialogs.get_control_text", return_value="/summarize"),
        patch("plugin.chatbot.panel.parse_slash_text", return_value=(cmd, "")),
        patch("plugin.chatbot.panel.plan_slash", return_value=SlashRun.ANSWER),
        patch("plugin.chatbot.panel.slash_run_needs_send", return_value=True),
        patch("plugin.chatbot.panel.build_slash_answer_query", side_effect=RuntimeError("disposed")),
    ):
        with pytest.raises(RuntimeError, match="disposed"):
            listener._do_send()

    assert restored == ["/summarize"]

    restored.clear()
    with (
        patch("plugin.chatbot.panel.dispatch_sidebar_send", return_value=False),
        patch("plugin.acp.registry.normalize_backend_id", side_effect=RuntimeError("acp boom")),
    ):
        _continue_do_send(listener, "LONG EXPANDED PROMPT", MagicMock(), "writer", "/summarize")

    assert restored == ["/summarize"]


def test_slash_send_unavailable_agent_backend_restores_command_not_expanded_prompt() -> None:
    from plugin.chatbot.slash_commands import SlashRun, parse_slash_text

    listener = _make_send_listener()
    listener.get_document_model = MagicMock(return_value=MagicMock())
    listener.cached_doc_type = "writer"
    ask = _AskBox("/summarize")
    listener.query_control = ask
    listener.frame_session = MagicMock()
    parsed = parse_slash_text("/summarize")
    assert parsed is not None
    cmd, _arg = parsed
    adapter = MagicMock()
    adapter.is_available.return_value = False
    adapter.display_name = "Hermes"

    with (
        patch("plugin.chatbot.panel.parse_slash_text", return_value=(cmd, "")),
        patch("plugin.chatbot.panel.plan_slash", return_value=SlashRun.ANSWER),
        patch("plugin.chatbot.panel.slash_run_needs_send", return_value=True),
        patch("plugin.chatbot.panel.build_slash_answer_query", return_value="LONG EXPANDED PROMPT"),
        patch("plugin.chatbot.panel.slash_answer_is_local_only", return_value=False),
        patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model"),
        patch("plugin.acp.registry.normalize_backend_id", return_value="hermes"),
        patch("plugin.chatbot.send_handlers.normalize_backend_id", return_value="hermes"),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=True),
    ):
        listener._do_send()

    assert ask.getText() == "/summarize"

    # An already aborted turn still puts the typed command back in Ask.
    ask.setText("")
    begin_send_turn(listener)
    abort_turn(listener)
    listener._send_handlers._execute_agent_backend_effect(
        "LONG EXPANDED PROMPT", MagicMock(), "writer", user_transcript_text="/summarize"
    )
    assert ask.getText() == "/summarize"


def test_slash_explain_with_async_voice_keeps_send_time_selection() -> None:
    from plugin.chatbot import panel, panel_voice
    from plugin.framework.doc_type import DocumentType

    listener = _make_send_listener()
    listener.cached_doc_type = "writer"
    listener.get_document_model = MagicMock(return_value=MagicMock())
    listener.query_control = _AskBox("/explain")
    listener.audio_wav_path = "take.wav"
    listener.queue_executor.is_marshal_ready = lambda: True

    held: dict[str, Any] = {}

    def _start_stt(_wav: str, _model: str, on_done: Any) -> bool:
        held["on_done"] = on_done
        return True

    listener._voice.start_stt_worker = _start_stt  # type: ignore[method-assign]
    sel = {"text": "SELECTED AT SEND"}
    sent: list[tuple[str, str | None]] = []

    def _capture(_host: Any, prompt: str, _model: Any, _label: str, line: str | None) -> None:
        sent.append((prompt, line))

    elig = panel_voice._SttEligibility(True, False, "whisper", "m")
    with (
        patch.object(panel_voice, "_check_stt_eligibility", return_value=elig),
        patch("plugin.chatbot.config_ui_helpers.sync_sidebar_text_model"),
        patch("plugin.chatbot.slash_commands.get_document_type", return_value=DocumentType.WRITER),
        patch("plugin.chatbot.slash_commands._writer_selection_text", side_effect=lambda _m: sel["text"]),
        patch("plugin.chatbot.slash_commands._writer_has_selection", side_effect=lambda _m: bool(sel["text"])),
        patch.object(listener, "slash_document_model", return_value=MagicMock(), create=True),
        patch.object(panel, "_continue_do_send", side_effect=_capture),
    ):
        listener._do_send()
        assert "on_done" in held
        sel["text"] = "CLICKED DURING STT"
        held["on_done"](None, "SPOKEN", None)

    assert len(sent) == 1
    prompt, transcript_line = sent[0]
    assert "SELECTED AT SEND" in prompt
    assert "CLICKED DURING STT" not in prompt
    assert prompt.endswith("SPOKEN")
    assert transcript_line == "/explain\nSPOKEN"


def test_do_send_extracted_peer_marks_untitled_doc_modified() -> None:
    from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_CHAT

    listener = _make_send_listener()
    listener.cached_doc_type = "writer"
    listener._selector_mode = MagicMock(return_value=CHAT_MODE_CHAT)  # type: ignore[method-assign]
    listener.session = MagicMock(session_id="doc-peer-1")
    listener._append_response = MagicMock()  # type: ignore[method-assign]
    listener._tool_calling = MagicMock()
    untitled = MagicMock()
    untitled.getURL.return_value = ""
    untitled.isModified.return_value = False
    listener._begin_send = MagicMock(return_value=(untitled, "writer"))  # type: ignore[method-assign]

    listener._do_send_extracted_peer("hello from peer")

    untitled.setModified.assert_called_once_with(True)
