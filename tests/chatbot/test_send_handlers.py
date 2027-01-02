from contextlib import contextmanager
import threading
from unittest.mock import MagicMock, patch

from plugin.chatbot.chat_sidebar_mode import (
    CHAT_MODE_BRAINSTORMING,
    CHAT_MODE_CHAT,
    CHAT_MODE_LIBRARIAN,
    CHAT_MODE_PPT_MASTER,
    CHAT_MODE_WRITING_PLAN,
    SidebarModeController,
    SidebarModeFlags,
)
from plugin.framework.stream_batch import StreamQueueKind
from plugin.framework.async_stream import StreamQueue
from plugin.framework.send_cancellation import SendCancellation
from plugin.chatbot.panel_events import PanelEventsController
from plugin.chatbot.send_handlers import SendHandlersMixin
from plugin.chatbot.send_state import ButtonAction
from plugin.chatbot.tool_loop_actions import abort_turn, assign_send_outcome, send_outcome_terminal_display
from plugin.tests.testing_utils import MockContext, MockDocument
import pytest
pytest.importorskip("requests")
from plugin.contrib.smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole

class DummyChatbotPanel(SendHandlersMixin):
    def __init__(self):
        self._send_handlers = self  # fake panel plays the composed SendHandlersMixin role
        self.ctx = MockContext()
        setattr(self.ctx, "getServiceManager", MagicMock())
        self.stop_requested = False
        self._send_cancellation = None
        self._active_mode = ""
        self._mode_topic = ""
        self._librarian_suggested_user_name_fetched = False
        self.cached_doc_type = None
        self.cached_uno_services = None
        self._acp_backend = None
        self._acp_backend_id = None
        self._mcp_off_notice_shown = False
        self.frame = None
        self.responses = []
        self.thinking_flags = []
        self.status_history = []
        self.restored_queries = []
        self._orphan_send_outcome = None
        self._panel_teardown = False
        self._turn = None
        self._approval_event = None
        self._approval_on_done = None
        self._approval_query_for_engine = None
        self._approval_ui_backup = None
        self._button_action = ButtonAction.SEND
        self._stop_button_action = ButtonAction.IGNORE
        self._clear_button_action = ButtonAction.IGNORE
        self.send_control = None
        self.stop_control = None
        self.clear_control = None
        self.status_control = None
        self._button_mnemonics = {}
        self._events = PanelEventsController(self)
        from plugin.chatbot.panel_voice import PanelVoiceController
        self._voice = PanelVoiceController(self)
        self.audio_wav_path = None
        self._stt_inflight = False
        self._stt_kill = None
        setattr(self, "session", MagicMock(messages=[]))
        setattr(self, "response_control", MagicMock())
        self._sidebar_mode = MagicMock()
        self.sidebar_mode_flags = SidebarModeFlags()
        self.chat_mode_selector = MagicMock()
        self.apply_sidebar_mode = MagicMock()

        # UI Mocks
        self.aspect_ratio_selector = MagicMock()
        self.aspect_ratio_selector.getText.return_value = "Landscape (16:9)"

        self.image_model_selector = MagicMock()
        self.image_model_selector.getText.return_value = "dall-e-3"

        self.base_size_input = MagicMock()
        self.base_size_input.getText.return_value = "1024"


    def _append_response(self, text, is_thinking=False, role="assistant", *, literal=False):
        self.responses.append(text)
        self.thinking_flags.append(bool(is_thinking))

    def _set_status(self, text):
        self.status_history.append(text)

    def _restore_query_text(self, text):
        self.restored_queries.append(text)

    def _mnemonic_cache(self):
        return self._button_mnemonics

    def rerender_rich_text_session(self):
        pass


def test_get_mcp_url_uses_schema_keys_only():
    """Agent backends must not read mcp.host (not in module.yaml)."""
    panel = DummyChatbotPanel()

    def _mcp_cfg(key):
        if key == "mcp.mcp_enabled":
            return "true"
        if key == "mcp.mcp_port":
            return 18765
        raise AssertionError(f"unexpected key {key!r}")

    with patch("plugin.chatbot.send_handlers.get_config", side_effect=_mcp_cfg) as mock_cfg:
        url = panel._get_mcp_url()  # type: ignore
    mock_cfg.assert_any_call("mcp.mcp_port")
    assert url == "http://localhost:18765/mcp"

def test_get_mcp_url_returns_none_when_disabled():
    panel = DummyChatbotPanel()
    with patch("plugin.chatbot.send_handlers.get_config", return_value="false"):
        url = panel._get_mcp_url()  # type: ignore
    assert url is None


def test_agent_backend_prompt_omits_mcp_when_server_stopped():
    panel = DummyChatbotPanel()
    panel._get_mcp_url = lambda: "http://localhost:18765/mcp"  # type: ignore
    adapter = MagicMock()
    adapter.is_available.return_value = True
    status_texts: list[str] = []

    def fake_drain(q, run_agent, *args, **kwargs):
        run_agent()
        while not q.empty():
            item = q.get()
            if item[0] == StreamQueueKind.STATUS:
                status_texts.append(item[1])

    panel._run_unified_worker_drain_loop = fake_drain  # type: ignore
    with (
        patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        patch("plugin.chatbot.send_handlers.get_config", return_value="builtin"),
    ):
        panel._execute_agent_backend_effect("hello", MagicMock(), "writer")

    adapter.send.assert_called_once()
    assert adapter.send.call_args.kwargs["mcp_url"] is None
    system_prompt = adapter.send.call_args.kwargs["system_prompt"]
    assert "X-Document-URL" not in system_prompt
    assert status_texts == []

    notice_panel = DummyChatbotPanel()
    with (
        patch.object(notice_panel, "_execute_agent_backend_effect"),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
    ):
        notice_panel._do_send_via_agent_backend("hello", MagicMock(), "writer")
        notice_panel._do_send_via_agent_backend("again", MagicMock(), "writer")
    mcp_notices = [text for text in notice_panel.responses if "MCP" in text]
    assert len(mcp_notices) == 1

    running_panel = DummyChatbotPanel()
    with (
        patch.object(running_panel, "_execute_agent_backend_effect"),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=True),
    ):
        running_panel._do_send_via_agent_backend("hello", MagicMock(), "writer")
    assert not any("MCP" in text for text in running_panel.responses)

    off_on_off = DummyChatbotPanel()
    mcp_on = {"value": False}
    with (
        patch.object(off_on_off, "_execute_agent_backend_effect"),
        patch("plugin.mcp_server.is_mcp_server_running", side_effect=lambda: mcp_on["value"]),
    ):
        off_on_off._do_send_via_agent_backend("hello", MagicMock(), "writer")
        mcp_on["value"] = True
        off_on_off._do_send_via_agent_backend("again", MagicMock(), "writer")
        mcp_on["value"] = False
        off_on_off._do_send_via_agent_backend("third", MagicMock(), "writer")
    mcp_notices = [text for text in off_on_off.responses if "MCP" in text]
    assert len(mcp_notices) == 2


class _CallbackLaneHold:
    """Lane hold for tests that invoke the approval callback without a live worker."""

    def __init__(self, **_kwargs: object) -> None:
        pass

    def __enter__(self) -> "_CallbackLaneHold":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def pause(self) -> int:
        return 1

    def resume(self, pause_no: int) -> None:
        return None


def test_agent_backend_lane_status_callback_queues_status() -> None:
    from typing import Any

    from tests.framework.lane_probe import assert_lane_callback_safe

    panel = DummyChatbotPanel()
    panel._get_mcp_url = lambda: "http://localhost:18765/mcp"  # type: ignore
    adapter = MagicMock()
    adapter.is_available.return_value = True

    saved_callback: list[Any] = []

    class FakeHold(_CallbackLaneHold):
        def __init__(self, *, status_callback: Any = None, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            if status_callback is not None:
                saved_callback.append(status_callback)

    captured_drain_q: list[Any] = []

    def fake_drain(q: Any, run_agent: Any, *args: Any, **kwargs: Any) -> None:
        captured_drain_q.append(q)
        run_agent()
        assert len(saved_callback) == 1
        assert_lane_callback_safe(saved_callback[0], "lane-probe")

    panel._run_unified_worker_drain_loop = fake_drain  # type: ignore
    with (
        patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        patch("plugin.chatbot.send_handlers.get_config", return_value="builtin"),
        patch("plugin.chatbot.send_handlers.LlmRequestLaneHold", FakeHold),
    ):
        panel._execute_agent_backend_effect("hello", MagicMock(), "writer")

    adapter.send.assert_called_once()
    drain_q = captured_drain_q[0]
    drain_items: list[Any] = []
    while not drain_q.empty():
        drain_items.append(drain_q.get())
    assert (StreamQueueKind.STATUS, "lane-probe") in drain_items


def _agent_cfg(key, *_args, **_kwargs):
    if key == "agent_backend.backend_id":
        return "hermes"
    if key == "additional_instructions":
        return ""
    if key == "mcp.mcp_enabled":
        return False
    if key == "agent_backend.prompt_for_permission":
        return True
    return None


def _drive_agent_permission_drain(q, run_agent, *_args, on_approval_callback=None, on_card_open=None, **_kwargs):
    worker = threading.Thread(target=run_agent, name="agent-permission-worker")
    worker.start()
    try:
        while True:
            item = q.get(timeout=5)
            kind = item[0]
            if kind == StreamQueueKind.APPROVAL_REQUIRED and on_approval_callback is not None:
                on_approval_callback(item)
                if on_card_open is not None:
                    on_card_open(item)
            elif kind in (StreamQueueKind.STREAM_DONE, StreamQueueKind.ERROR, StreamQueueKind.STOPPED):
                break
    finally:
        worker.join(timeout=5)
        assert not worker.is_alive()


def test_agent_permission_wait_releases_llm_lane() -> None:
    """An open ACP inline approval card must not keep the process-wide LLM lane."""
    from plugin.framework.llm_lanes import llm_request_lane

    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    card_open = threading.Event()
    submitted = threading.Event()
    other_got_lane = threading.Event()
    other_failed = threading.Event()

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool", "shell", {}, 7))
        submitted.wait(5)
        other_got_lane.wait(5)
        queue.put((StreamQueueKind.STREAM_DONE, None))

    adapter.send.side_effect = send
    adapter.submit_approval.side_effect = lambda *_a, **_k: submitted.set()

    def other_chat() -> None:
        card_open.wait(5)
        try:
            with llm_request_lane(timeout=1.0):
                other_got_lane.set()
        except TimeoutError:
            other_failed.set()

    def on_card_open(_item) -> None:
        assert panel._approval_event is not None
        card_open.set()
        other_got_lane.wait(5)
        panel._events.finish_inline_web_approval(True)

    other = threading.Thread(target=other_chat, name="other-doc-chat")
    panel._run_unified_worker_drain_loop = lambda *a, **kw: _drive_agent_permission_drain(*a, on_card_open=on_card_open, **kw)  # type: ignore
    other.start()
    try:
        with (
            patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
            patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
            patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
            patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
            patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        ):
            panel._execute_agent_backend_effect("hello", model, "writer")
    finally:
        card_open.set()
        other_got_lane.set()
        other.join(timeout=5)
        assert not other.is_alive()

    assert other_got_lane.is_set()
    assert not other_failed.is_set()
    adapter.submit_approval.assert_called_once_with(7, True)


def test_agent_permission_answer_retakes_llm_lane() -> None:
    """After the permission answer, the continuing ACP turn holds the lane again."""
    from plugin.framework.llm_lanes import _LLM_REQUEST_LOCK, llm_request_lane

    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    submitted = threading.Event()
    send_continue = threading.Event()
    other_blocked = threading.Event()

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool", "shell", {}, 7))
        submitted.wait(5)
        send_continue.wait(5)
        queue.put((StreamQueueKind.STREAM_DONE, None))

    adapter.send.side_effect = send
    adapter.submit_approval.side_effect = lambda *_a, **_k: submitted.set()

    def other_chat() -> None:
        submitted.wait(5)
        try:
            with llm_request_lane(timeout=0.4):
                pass
        except TimeoutError:
            other_blocked.set()
        send_continue.set()

    other = threading.Thread(target=other_chat, name="other-doc-chat-after-approval")
    panel._run_unified_worker_drain_loop = lambda *a, **kw: _drive_agent_permission_drain(  # type: ignore
        *a,
        on_card_open=lambda _item: panel._events.finish_inline_web_approval(True),
        **kw,
    )
    other.start()
    try:
        with (
            patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
            patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
            patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
            patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
            patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        ):
            panel._execute_agent_backend_effect("hello", model, "writer")
    finally:
        send_continue.set()
        other.join(timeout=5)
        assert not other.is_alive()

    assert other_blocked.is_set()
    assert not _LLM_REQUEST_LOCK.locked()
    adapter.submit_approval.assert_called_once_with(7, True)


def test_agent_permission_stop_during_retake_does_not_submit() -> None:
    """Stop while the retake waits must not send the approval."""
    from plugin.framework.i18n import _
    from plugin.framework.llm_lanes import _LLM_REQUEST_LOCK, llm_request_lane
    from plugin.framework.send_cancellation import SendCancellation, send_scope
    from plugin.framework.worker_pool import run_in_background as real_run_in_background

    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    scope = SendCancellation()
    panel._send_cancellation = scope

    card_open = threading.Event()
    other_holding = threading.Event()
    release_other = threading.Event()
    waiting = threading.Event()
    send_done = threading.Event()
    retake_handles: list[object] = []

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool", "shell", {}, 7))
        send_done.wait(5)
        queue.put((StreamQueueKind.STOPPED, None))

    adapter.send.side_effect = send

    def other_chat() -> None:
        card_open.wait(5)
        with llm_request_lane(timeout=2.0):
            other_holding.set()
            release_other.wait(5)

    def drain(q, run_agent, *_args, on_approval_callback=None, **_kwargs):
        worker = threading.Thread(target=run_agent, name="agent-permission-stop-worker")
        worker.start()
        try:
            with send_scope(scope):
                while True:
                    item = q.get(timeout=5)
                    kind = item[0]
                    if kind == StreamQueueKind.STATUS and item[1] == _("Waiting for another document's reply..."):
                        waiting.set()
                    elif kind == StreamQueueKind.APPROVAL_REQUIRED and on_approval_callback is not None:
                        on_approval_callback(item)
                        card_open.set()
                        other_holding.wait(5)
                        # Button clicks run outside the send ContextVar scope.
                        with send_scope(None):
                            panel._events.finish_inline_web_approval(True)
                    elif kind in (StreamQueueKind.STREAM_DONE, StreamQueueKind.ERROR, StreamQueueKind.STOPPED):
                        break
        finally:
            worker.join(timeout=5)
            assert not worker.is_alive()

    def capture_run(func, *args, **kwargs):
        handle = real_run_in_background(func, *args, **kwargs)
        if kwargs.get("name") == "acp-permission-lane":
            retake_handles.append(handle)
        return handle

    def stop_when_waiting() -> None:
        waiting.wait(5)
        scope.cancel()
        send_done.set()

    other = threading.Thread(target=other_chat, name="other-doc-chat-stop")
    stopper = threading.Thread(target=stop_when_waiting, name="stop-during-retake")
    panel._run_unified_worker_drain_loop = drain  # type: ignore
    other.start()
    stopper.start()
    try:
        with (
            patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
            patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
            patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
            patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
            patch("plugin.chatbot.send_handlers.run_in_background", side_effect=capture_run),
            patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        ):
            panel._execute_agent_backend_effect("hello", model, "writer")
        for handle in retake_handles:
            handle.join(timeout=5)
            assert not handle.is_alive()
        adapter.submit_approval.assert_not_called()
    finally:
        card_open.set()
        send_done.set()
        release_other.set()
        other.join(timeout=5)
        stopper.join(timeout=5)
        assert not other.is_alive()
        assert not stopper.is_alive()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass


def test_agent_permission_retake_timeout_still_submits() -> None:
    """A retake timeout still submits the approval and restores Thinking."""
    from plugin.framework.i18n import _
    from plugin.framework.llm_lanes import _LLM_REQUEST_LOCK, llm_request_lane
    import plugin.framework.llm_lanes as llm_lanes

    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    card_open = threading.Event()
    other_holding = threading.Event()
    release_other = threading.Event()
    submitted = threading.Event()
    statuses: list[str] = []

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool", "shell", {}, 7))
        submitted.wait(5)
        queue.put((StreamQueueKind.STREAM_DONE, None))

    adapter.send.side_effect = send
    adapter.submit_approval.side_effect = lambda *_a, **_k: submitted.set()

    def other_chat() -> None:
        card_open.wait(5)
        with llm_request_lane(timeout=2.0):
            other_holding.set()
            release_other.wait(5)

    def drain(q, run_agent, *_args, on_approval_callback=None, **_kwargs):
        worker = threading.Thread(target=run_agent, name="agent-permission-timeout-worker")
        worker.start()
        try:
            while True:
                item = q.get(timeout=5)
                kind = item[0]
                if kind == StreamQueueKind.STATUS:
                    statuses.append(item[1])
                elif kind == StreamQueueKind.APPROVAL_REQUIRED and on_approval_callback is not None:
                    on_approval_callback(item)
                    card_open.set()
                    other_holding.wait(5)
                    panel._events.finish_inline_web_approval(True)
                elif kind in (StreamQueueKind.STREAM_DONE, StreamQueueKind.ERROR, StreamQueueKind.STOPPED):
                    break
        finally:
            worker.join(timeout=5)
            assert not worker.is_alive()

    real_get_config = llm_lanes.config.get_config

    def short_timeout(key):
        if key == "request_timeout":
            return 0.3
        return real_get_config(key)

    other = threading.Thread(target=other_chat, name="other-doc-chat-timeout")
    panel._run_unified_worker_drain_loop = drain  # type: ignore
    other.start()
    try:
        with (
            patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
            patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
            patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
            patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
            patch("plugin.framework.llm_lanes.config.get_config", side_effect=short_timeout),
            patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        ):
            panel._execute_agent_backend_effect("hello", model, "writer")
    finally:
        card_open.set()
        release_other.set()
        other.join(timeout=5)
        assert not other.is_alive()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass

    adapter.submit_approval.assert_called_once_with(7, True)
    assert _("Thinking...") in statuses


def test_agent_permission_two_boxes_submit_both_answers() -> None:
    """Queued approval bumps pause number so answer 1 submits while another caller holds the lane."""
    from plugin.framework.llm_lanes import _LLM_REQUEST_LOCK, llm_request_lane
    from plugin.framework.worker_pool import run_in_background as real_run_in_background

    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    both_queued = threading.Event()
    other_in_lane = threading.Event()
    other_holding = threading.Event()
    release_other = threading.Event()
    answer1_submitted = threading.Event()
    answer2_submitted = threading.Event()
    answer1_while_other_held = threading.Event()
    answer2_after_other_left = threading.Event()
    seen_items = 0
    retake_handles: list[object] = []

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool 1", "shell", {}, 7))
        queue.put((StreamQueueKind.APPROVAL_REQUIRED, "run tool 2", "shell", {}, 8))
        answer1_submitted.wait(5)
        answer2_submitted.wait(5)
        queue.put((StreamQueueKind.STREAM_DONE, None))

    adapter.send.side_effect = send

    def on_submit(request_id, approved):
        if request_id == 7 and approved is True:
            if other_in_lane.is_set():
                answer1_while_other_held.set()
            answer1_submitted.set()
        elif request_id == 8 and approved is True:
            if not other_in_lane.is_set():
                answer2_after_other_left.set()
            answer2_submitted.set()

    adapter.submit_approval.side_effect = on_submit

    def other_chat() -> None:
        both_queued.wait(5)
        with llm_request_lane(timeout=2.0):
            other_in_lane.set()
            other_holding.set()
            answer1_submitted.wait(5)
            release_other.wait(5)
            other_in_lane.clear()

    def on_card_open(_item) -> None:
        nonlocal seen_items
        seen_items += 1
        if seen_items == 2:
            both_queued.set()
            other_holding.wait(5)
            # Answer card 1 while Doc B holds the lane; card 2 becomes active.
            panel._events.finish_inline_web_approval(True)
            assert panel._approval_event is not None
            assert answer1_submitted.wait(5)
            release_other.set()
            # Answer card 2 after Doc B releases the lane.
            panel._events.finish_inline_web_approval(True)

    def capture_run(func, *args, **kwargs):
        handle = real_run_in_background(func, *args, **kwargs)
        if kwargs.get("name") == "acp-permission-lane":
            retake_handles.append(handle)
        return handle

    other = threading.Thread(target=other_chat, name="other-doc-chat-two-boxes")
    panel._run_unified_worker_drain_loop = lambda *a, **kw: _drive_agent_permission_drain(*a, on_card_open=on_card_open, **kw)  # type: ignore
    other.start()
    try:
        with (
            patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
            patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
            patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
            patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
            patch("plugin.chatbot.send_handlers.run_in_background", side_effect=capture_run),
            patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
        ):
            panel._execute_agent_backend_effect("hello", model, "writer")
        for handle in retake_handles:
            handle.join(timeout=5)
            assert not handle.is_alive()
    finally:
        both_queued.set()
        release_other.set()
        answer1_submitted.set()
        answer2_submitted.set()
        other.join(timeout=5)
        assert not other.is_alive()
        if _LLM_REQUEST_LOCK.locked():
            try:
                _LLM_REQUEST_LOCK.release()
            except RuntimeError:
                pass

    assert answer1_while_other_held.is_set()
    assert answer2_after_other_left.is_set()
    adapter.submit_approval.assert_any_call(7, True)
    adapter.submit_approval.assert_any_call(8, True)


def test_acp_pending_permission_does_not_block_other_document_ui_callbacks() -> None:
    """An unanswered ACP approval card returns from the drain slice immediately."""
    from types import SimpleNamespace

    from plugin.framework.async_stream import DrainOutcome, _DrainState, _EventDrain

    class _BtnModel:
        def __init__(self, label: str, enabled: bool = True) -> None:
            self.Label = label
            self.Enabled = enabled

    class _Btn:
        def __init__(self, label: str, enabled: bool = True) -> None:
            self.model = _BtnModel(label, enabled)

        def getModel(self):
            return self.model

        def getPeer(self):
            return None

        def getPosSize(self):
            return SimpleNamespace(X=0, Y=0, Width=80, Height=24)

        def setPosSize(self, *_args):
            pass

    panel_a = DummyChatbotPanel()
    panel_a.send_control = _Btn("Send", True)
    panel_a.stop_control = _Btn("Stop", True)
    panel_a.clear_control = _Btn("Clear", True)
    panel_a.session.refresh_document_context = MagicMock()
    panel_a.session.document_context = "doc"
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/docA.odt"

    submitted = threading.Event()
    adapter = MagicMock()
    adapter.is_available.return_value = True
    adapter.submit_approval.side_effect = lambda *_a, **_k: submitted.set()

    scheduled: list = []

    class _FakeRearm:
        def post(self, fn):
            scheduled.append(fn)

        def post_after(self, _delay, fn, _on_err):
            scheduled.append(fn)

        def close(self):
            pass

    drain_holder: list[_EventDrain] = []

    def capture_drain(q, _run_agent, *_args, on_approval_callback=None, **_kwargs):
        state = _DrainState(
            q=q,
            apply_chunk_fn=lambda *_a, **_k: None,
            on_stream_done=lambda _item: True,
            on_stopped=lambda: None,
            on_error=lambda _e: False,
            on_status_fn=panel_a._set_status,
            on_approval_required=on_approval_callback,
            show_search_thinking=True,
            outcome=DrainOutcome(),
        )
        drain = _EventDrain(state, _FakeRearm(), None, None)
        drain_holder.append(drain)
        q.put((StreamQueueKind.APPROVAL_REQUIRED, "run command", "shell", {}, 7))
        drain.start()

    panel_a._run_unified_worker_drain_loop = capture_drain  # type: ignore
    with (
        patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
        patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
        patch("plugin.chatbot.send_handlers.LlmRequestLaneHold", _CallbackLaneHold),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
    ):
        panel_a._execute_agent_backend_effect("hello", model, "writer")

    doc_b_ran: list[str] = []

    def doc_b_callback() -> None:
        doc_b_ran.append("doc_b_chunk")

    scheduled.append(doc_b_callback)
    # Run Doc A's drain slice followed by Doc B's queued UI callback on the same thread.
    scheduled.pop(0)()
    assert panel_a._approval_event is not None
    assert panel_a.send_control.model.Label == "Accept"
    assert panel_a.stop_control.model.Label == "Stop"
    assert panel_a.clear_control.model.Label == "Reject"
    assert any("run command" in text and "shell" in text for text in panel_a.responses)
    adapter.submit_approval.assert_not_called()

    scheduled.pop(0)()
    assert doc_b_ran == ["doc_b_chunk"]

    try:
        panel_a._events.finish_inline_web_approval(True)
        assert submitted.wait(5)
        adapter.submit_approval.assert_called_once_with(7, True)
        assert panel_a.send_control.model.Label == "Send"
        assert panel_a.stop_control.model.Label == "Stop"
        assert panel_a.clear_control.model.Label == "Clear"
    finally:
        drain_holder[0]._finish()


def test_acp_stop_drops_queued_inline_approvals() -> None:
    """Stop while card 1 is open drops queued card 2 without opening or submitting."""
    from plugin.framework.send_cancellation import SendCancellation

    panel = DummyChatbotPanel()
    scope = SendCancellation()
    panel._send_cancellation = scope
    adapter = MagicMock()
    cb_capture = []

    def capture_drain(_q, _run_agent, _handler_type, on_approval_callback=None, **_kwargs):
        cb_capture.append(on_approval_callback)

    panel._run_unified_worker_drain_loop = capture_drain  # type: ignore
    with (
        patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.chatbot.send_handlers.LlmRequestLaneHold", _CallbackLaneHold),
        patch("plugin.chatbot.send_handlers.get_config", side_effect=_agent_cfg),
    ):
        panel._execute_agent_backend_effect("hello", MagicMock(), "writer")

    cb = cb_capture[0]
    cb(("approval_required", "first", "shell", {}, 1))
    cb(("approval_required", "second", "shell", {}, 2))
    assert panel._approval_event is not None

    # Matches StopSendEffect order: mark Stop, abort turn, cancel scope, then dismiss card.
    panel._stop_requested_fallback = True
    abort_turn(panel)
    scope.cancel()
    panel._events.finish_inline_web_approval(False)

    assert panel._approval_event is None
    adapter.submit_approval.assert_not_called()


def test_agent_backend_prompt_includes_mcp_when_server_running():
    panel = DummyChatbotPanel()
    panel._get_mcp_url = lambda: "http://localhost:18765/mcp"  # type: ignore
    adapter = MagicMock()
    adapter.is_available.return_value = True
    status_texts: list[str] = []

    def fake_drain(q, run_agent, *args, **kwargs):
        run_agent()
        while not q.empty():
            item = q.get()
            if item[0] == StreamQueueKind.STATUS:
                status_texts.append(item[1])

    panel._run_unified_worker_drain_loop = fake_drain  # type: ignore
    with (
        patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=True),
        patch("plugin.chatbot.send_handlers.get_config", return_value="builtin"),
    ):
        panel._execute_agent_backend_effect("hello", MagicMock(), "writer")

    adapter.send.assert_called_once()
    assert adapter.send.call_args.kwargs["mcp_url"] == "http://localhost:18765/mcp"
    system_prompt = adapter.send.call_args.kwargs["system_prompt"]
    assert "X-Document-URL" not in system_prompt
    assert status_texts == []



def _collecting_drain(kinds=None, stop_on_terminal=False):
    def _drain(q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
        if kwargs.get("on_drain_started"):
            kwargs["on_drain_started"]()
        while not q.empty():
            item = q.get()
            if kinds is not None:
                kinds.append(item[0])
            kind = item[0]
            if kind == StreamQueueKind.CHUNK:
                apply_chunk(item[1], False)
            elif kind == StreamQueueKind.THINKING:
                apply_chunk(item[1], True)
            elif kind == StreamQueueKind.STREAM_DONE:
                on_stream_done(item)
                if stop_on_terminal:
                    outcome.done = True
                    return
            elif kind == StreamQueueKind.STATUS:
                if on_status_fn is not None:
                    on_status_fn(item[1])
            elif kind == StreamQueueKind.ERROR:
                on_error(item[1])
                if stop_on_terminal:
                    outcome.done = True
                    return
            elif kind == StreamQueueKind.STOPPED:
                on_stopped()
                if stop_on_terminal:
                    outcome.done = True
                    return
        outcome.done = True

    return _drain


def _make_tool_registry(execute_return=None, execute_side_effect=None):
    mock_registry = MagicMock()
    mock_registry.services = MagicMock()
    if execute_side_effect is not None:
        mock_registry.execute.side_effect = execute_side_effect
    else:
        mock_registry.execute.return_value = execute_return
    return mock_registry


def _run_specialized_with(registry, mode="web_research", query="What is X?", panel=None, model=None):
    """Drive ``panel._run_specialized`` synchronously with mocked tools and drain loop."""
    if panel is None:
        panel = DummyChatbotPanel()
    if model is None:
        model = MockDocument()
    getattr(panel.ctx, "getServiceManager")().createInstanceWithContext.return_value = MagicMock()
    with patch("plugin.app.get_tools", return_value=registry):
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=_collecting_drain()):
                panel._run_specialized(query, model, mode=mode)  # type: ignore
    return panel


@contextmanager
def _patch_web_research(panel, registry, *, config: bool = False, kinds: list | None = None, run_worker=None):
    """Patch tool registry, config, and either the drain loop or worker runner for web research."""
    with (
        patch("plugin.app.get_tools", return_value=registry),
        patch("plugin.chatbot.send_handlers.get_config", return_value=config),
    ):
        if run_worker is not None:
            with patch.object(panel, "_run_unified_worker_drain_loop", side_effect=run_worker):
                yield
        else:
            with (
                patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()),
                patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=_collecting_drain(kinds)),
            ):
                yield


def test_run_web_research_stores_raw_answer_and_rerenders():
    panel = DummyChatbotPanel()
    panel.rerender_rich_text_session = MagicMock()
    panel.session = MagicMock()
    mock_registry = _make_tool_registry('{"status": "ok", "result": "<p>HTML answer</p>"}')

    _run_specialized_with(mock_registry, mode="web_research", query="What is X?", panel=panel)

    panel.session.add_assistant_message.assert_called_once_with(
        content="<p>HTML answer</p>", tool_calls=None, reasoning_replay=None
    )
    panel.rerender_rich_text_session.assert_called_once()
    assert "<p>HTML answer</p>\n" in panel.responses
    assert "AI (research):" not in "".join(panel.responses)


def test_run_web_research_tool_context_uses_panel_ctx_not_get_ctx():
    """Sub-agent worker must not call get_ctx() off the main thread."""
    panel = DummyChatbotPanel()
    panel.rerender_rich_text_session = MagicMock()
    panel.session = MagicMock()
    captured_tool_ctx = []

    def capture_execute(_tool_name, tctx, **_kwargs):
        captured_tool_ctx.append(tctx)
        return '{"status": "ok", "result": "answer"}'

    mock_registry = _make_tool_registry(execute_side_effect=capture_execute)
    with patch(
        "plugin.framework.uno_context.get_ctx",
        side_effect=AssertionError("get_ctx must not run on background thread"),
    ):
        _run_specialized_with(mock_registry, mode="web_research", query="What is X?", panel=panel)

    assert len(captured_tool_ctx) == 1
    assert captured_tool_ctx[0].ctx is panel.ctx


def test_do_send_direct_image_tool_context_uses_panel_ctx_not_get_ctx():
    """Direct-image worker must not call get_ctx() off the main thread."""
    panel = DummyChatbotPanel()
    model = MockDocument()
    captured_tool_ctx = []

    def capture_execute(_tool_name, tctx, **_kwargs):
        captured_tool_ctx.append(tctx)
        return {"status": "done", "message": "Image generated successfully"}

    mock_registry = _make_tool_registry(execute_side_effect=capture_execute)
    with patch(
        "plugin.framework.uno_context.get_ctx",
        side_effect=AssertionError("get_ctx must not run on background thread"),
    ):
        _run_direct_image_send(panel, model, None, query="A cute dog", registry=mock_registry)

    assert len(captured_tool_ctx) == 1
    assert captured_tool_ctx[0].ctx is panel.ctx


def test_do_send_direct_image():
    panel = DummyChatbotPanel()
    model = MockDocument()
    mock_registry = _run_direct_image_send(
        panel, model, {"status": "done", "message": "Image generated successfully"}, query="A cute dog"
    )

    panel.session.add_user_message.assert_called_with("A cute dog")
    assert "A cute dog" in panel.responses
    assert "AI: Creating image...\n" in panel.responses
    assert any("image_generate: Image generated successfully" in r for r in panel.responses)

    mock_registry.execute.assert_called_once()
    args, kwargs = mock_registry.execute.call_args
    assert args[0] == "image_generate"
    assert kwargs["prompt"] == "A cute dog"
    assert "source_image" not in kwargs


def _run_direct_image_send(
    panel,
    model,
    execute_return,
    selected_graphic=None,
    query="make it look like a wizard",
    registry=None,
):
    """Drive ``_do_send_direct_image`` with mocked tools and drain loop."""
    mock_registry = registry if registry is not None else _make_tool_registry(execute_return)
    smgr = getattr(panel.ctx, "getServiceManager")()
    smgr.createInstanceWithContext.return_value = MagicMock()

    with patch("plugin.app.get_tools", return_value=mock_registry):
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=_collecting_drain()):
                with patch(
                    "plugin.chatbot.send_handlers.selected_graphic_object",
                    return_value=selected_graphic,
                ):
                    panel._do_send_direct_image(query, model)  # type: ignore

    return mock_registry


def test_direct_image_maps_translated_aspect_label_to_tool_enum():
    """Sidebar combo text is translated; image_generate still receives the English enum."""
    panel = DummyChatbotPanel()
    panel.aspect_ratio_selector.getText.return_value = "横長"

    def fake_canonical(displayed: str) -> str:
        assert displayed == "横長"
        return "Landscape (16:9)"

    model = MockDocument()
    with patch("plugin.chatbot.settings_dialog.canonical_aspect_label", side_effect=fake_canonical):
        mock_registry = _run_direct_image_send(panel, model, {"status": "done", "message": "ok"})
    args, kwargs = mock_registry.execute.call_args
    assert args[0] == "image_generate"
    assert kwargs["aspect_ratio"] == "landscape_16_9"


def test_direct_image_source_arg_none_without_selection():
    from plugin.chatbot.send_handlers import _direct_image_source_arg

    with patch("plugin.chatbot.send_handlers.selected_graphic_object", return_value=None):
        assert _direct_image_source_arg(MockDocument()) is None


def test_direct_image_source_arg_selection_when_graphic_selected():
    from plugin.chatbot.send_handlers import _direct_image_source_arg

    with patch("plugin.chatbot.send_handlers.selected_graphic_object", return_value=object()):
        assert _direct_image_source_arg(MockDocument()) == "selection"


def test_do_send_direct_image_with_selection_passes_source_image():
    panel = DummyChatbotPanel()
    model = MockDocument()
    mock_registry = _run_direct_image_send(
        panel,
        model,
        {"status": "done", "message": "Image edited successfully"},
        selected_graphic=object(),
    )

    mock_registry.execute.assert_called_once()
    args, kwargs = mock_registry.execute.call_args
    assert args[0] == "image_generate"
    assert kwargs["prompt"] == "make it look like a wizard"
    assert kwargs["source_image"] == "selection"


def test_direct_image_success_persists_assistant_note():
    """The [image_generate: …] note is the assistant row, not display-only."""
    panel = DummyChatbotPanel()
    _run_direct_image_send(
        panel,
        MockDocument(),
        {"status": "done", "message": "Image generated successfully"},
    )
    panel.session.add_assistant_message.assert_called_once_with(
        content="[image_generate: Image generated successfully]",
        tool_calls=None,
        reasoning_replay=None,
    )
    assert send_outcome_terminal_display(panel) == "Ready"
    assert any("image_generate: Image generated successfully" in text for text in panel.responses)


def test_direct_image_tool_error_persists_assistant_note():
    """A tool status=error is not the exception path. The note still has to be stored."""
    panel = DummyChatbotPanel()
    _run_direct_image_send(
        panel,
        MockDocument(),
        {"status": "error", "message": "Failed to generate image"},
    )
    panel.session.add_assistant_message.assert_called_once_with(
        content="[image_generate: Failed to generate image]",
        tool_calls=None,
        reasoning_replay=None,
    )
    assert "[image_generate: Failed to generate image]\n" in panel.responses


def test_direct_image_stop_keeps_stopped_status():
    panel = DummyChatbotPanel()
    assign_send_outcome(panel, "ready")

    def fake_drain(q, worker, handler_type, *args, **kwargs):
        assign_send_outcome(panel, "stopped")

    with patch("plugin.chatbot.send_handlers.update_lru_history"):
        with patch.object(panel, "_run_unified_worker_drain_loop", side_effect=fake_drain):
            panel._execute_direct_image_effect("a cat", MagicMock())
    assert send_outcome_terminal_display(panel) == "Stopped"


def test_do_send_direct_image_error():
    panel = DummyChatbotPanel()
    model = MockDocument()
    mock_registry = _run_direct_image_send(
        panel, model, {"status": "error", "message": "Failed to generate image"}, query="A cute dog"
    )

    assert "[image_generate: Failed to generate image]\n" in panel.responses
    mock_registry.execute.assert_called_once()


def _drive_unified_drain(panel, worker_fn, handler_type: str) -> None:
    """Run the send drain on this thread and stop at the first terminal item.

    The send path calls ``begin_send_turn`` before the worker. Tests that
    enter the drain directly do the same so Stop has a turn to close.

    The real drain sets job_done on STREAM_DONE / STOPPED and does not also
    run the wrapper's trailing STREAM_DONE sentinel.
    """
    from plugin.chatbot.tool_loop_actions import begin_send_turn, current_turn

    if current_turn(panel) is None:
        begin_send_turn(panel)
    q: StreamQueue = StreamQueue()

    with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
        with patch(
            "plugin.framework.async_stream.run_stream_drain_loop",
            side_effect=_collecting_drain(stop_on_terminal=True),
        ):
            panel._run_unified_worker_drain_loop(q, lambda: worker_fn(q), handler_type)


def _drive_real_unified_drain(panel, worker_fn, handler_type: str) -> None:
    """Run the send drain with the real ``run_stream_drain_loop`` on this thread."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn, current_turn

    if current_turn(panel) is None:
        begin_send_turn(panel)
    q: StreamQueue = StreamQueue()
    with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
        panel._run_unified_worker_drain_loop(q, lambda: worker_fn(q), handler_type)


def test_agent_error_keeps_text_written_so_far():
    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.CHUNK, "half an answer"))
        q.put((StreamQueueKind.ERROR, {"message": "boom"}))

    _drive_real_unified_drain(panel, worker, "agent")
    content = panel.session.add_assistant_message.call_args.kwargs["content"]
    assert "half an answer" in content
    assert "boom" in content


def test_agent_tool_call_is_not_stored_with_the_answer():
    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.CHUNK, "before"))
        q.put((StreamQueueKind.TOOL_CALL, {"name": "read_file"}))
        q.put((StreamQueueKind.CHUNK, "after"))
        q.put((StreamQueueKind.STREAM_DONE, None))

    _drive_real_unified_drain(panel, worker, "agent")
    content = panel.session.add_assistant_message.call_args.kwargs["content"]
    assert content == "before\n\nafter"
    assert any("[Tool call]" in text and thinking for text, thinking in zip(panel.responses, panel.thinking_flags))


def test_agent_empty_turn_stores_no_text_banner():
    from plugin.chatbot.tool_loop_state import NO_TEXT_FROM_MODEL_BANNER

    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.STREAM_DONE, None))

    _drive_real_unified_drain(panel, worker, "agent")
    content = panel.session.add_assistant_message.call_args.kwargs["content"]
    assert content == NO_TEXT_FROM_MODEL_BANNER
    assert any(NO_TEXT_FROM_MODEL_BANNER in text for text in panel.responses)


def test_agent_stream_persists_visible_text_once_on_done():
    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.THINKING, "hidden"))
        q.put((StreamQueueKind.CHUNK, "Hello "))
        q.put((StreamQueueKind.CHUNK, "world"))
        q.put((StreamQueueKind.STREAM_DONE, {}))

    _drive_unified_drain(panel, worker, "agent")
    panel.session.add_assistant_message.assert_called_once_with(
        content="Hello world", tool_calls=None, reasoning_replay=None
    )


def test_agent_stop_stores_text_not_tool_or_thinking():
    from plugin.chatbot.tool_loop_actions import STOP_LINE, begin_send_turn

    panel = DummyChatbotPanel()
    panel.session = _RecordingSession()
    begin_send_turn(panel)
    _append_recording_turn(panel)

    def worker(q) -> None:
        q.put((StreamQueueKind.CHUNK, "answer"))
        q.put((StreamQueueKind.THINKING, "hmm"))
        q.put((StreamQueueKind.TOOL_RESULT, {"id": "t1", "rawOutput": "secret file body"}))
        q.put((StreamQueueKind.STOPPED, None))

    _drive_real_unified_drain(panel, worker, "agent")
    assert panel.session.stored == ["answer", STOP_LINE]


def test_agent_stop_stores_partial_or_placeholder():
    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.CHUNK, "partial"))
        q.put((StreamQueueKind.STOPPED, None))

    _drive_unified_drain(panel, worker, "agent")
    panel.session.add_assistant_message.assert_any_call(
        content="partial", tool_calls=None, reasoning_replay=None
    )
    assert any(
        "[Stopped by user]" in str(call.kwargs.get("content") or "")
        for call in panel.session.add_assistant_message.call_args_list
    )


def test_agent_stop_with_no_chunks_stores_placeholder():
    panel = DummyChatbotPanel()

    def worker(q) -> None:
        q.put((StreamQueueKind.STOPPED, None))

    _drive_unified_drain(panel, worker, "agent")
    panel.session.add_assistant_message.assert_any_call(
        content="No response.", tool_calls=None, reasoning_replay=None
    )
    assert any(
        "[Stopped by user]" in str(call.kwargs.get("content") or "")
        for call in panel.session.add_assistant_message.call_args_list
    )


def test_brainstorm_finish_runs_on_stream_done():
    panel = DummyChatbotPanel()
    panel._active_mode = CHAT_MODE_BRAINSTORMING

    def worker(q) -> None:
        q.put((StreamQueueKind.STREAM_DONE, {"mode_finished": CHAT_MODE_BRAINSTORMING, "spec_saved": True}))

    _drive_unified_drain(panel, worker, "web")
    panel._sidebar_mode.on_mode_finished.assert_called_once_with(
        CHAT_MODE_BRAINSTORMING, {"mode_finished": CHAT_MODE_BRAINSTORMING, "spec_saved": True}
    )


def test_old_finish_key_does_not_finish_mode():
    panel = DummyChatbotPanel()
    panel._active_mode = CHAT_MODE_BRAINSTORMING

    def worker(q) -> None:
        q.put((StreamQueueKind.STREAM_DONE, {"brainstorming_finished": True}))

    _drive_unified_drain(panel, worker, "web")
    assert panel._active_mode == CHAT_MODE_BRAINSTORMING
    panel._sidebar_mode.on_mode_finished.assert_not_called()



def test_acp_approval_default_and_dead_turn():
    import unittest.mock as mock

    class DummyHost(SendHandlersMixin):
        def __init__(self):
            self._send_handlers = self  # fake host plays the composed SendHandlersMixin role
            self.stop_requested = False
            self._send_cancellation = None
            self._orphan_send_outcome = None
            self.session = None
            self._acp_backend = None
            self._acp_backend_id = None
            self._mcp_off_notice_shown = False
            self._panel_teardown = False
            self._approval_event = None
            self._approval_on_done = None
            self._approval_query_for_engine = None
            self._approval_ui_backup = None
            self._button_action = ButtonAction.SEND
            self._stop_button_action = ButtonAction.IGNORE
            self._clear_button_action = ButtonAction.IGNORE
            self.send_control = None
            self.stop_control = None
            self.clear_control = None
            self.status_control = None
            self._button_mnemonics = {}
            self._events = PanelEventsController(self)
            self.ctx = mock.MagicMock()
            self.frame = mock.MagicMock()
        def _append_response(self, *args, **kwargs):
            pass
        def _set_status(self, text):
            pass
        def _mnemonic_cache(self):
            return self._button_mnemonics

    host = DummyHost()
    adapter = mock.MagicMock()
    turn_session = mock.MagicMock()
    allowed = threading.Event()

    def _on_submit(request_id, approved):
        if request_id == 123 and approved is True:
            allowed.set()

    adapter.submit_approval.side_effect = _on_submit

    with mock.patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter), \
         mock.patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=turn_session), \
         mock.patch("plugin.chatbot.send_handlers.LlmRequestLaneHold", _CallbackLaneHold), \
         mock.patch.object(host, "_run_unified_worker_drain_loop") as mock_loop:

        # DO NOT set_config. We want the true application default.
        host._do_send_via_agent_backend("hello", mock.MagicMock(), "writer")

        cb = mock_loop.call_args.kwargs.get("on_approval_callback")

        # 1. Normal turn opens inline approval card (allow_change=False) and waits for Accept.
        cb(("approval_required", "desc", "tool", {}, 123))
        assert host._approval_event is not None
        host._events.finish_inline_web_approval(True)

        # 2. Dead turn submits False immediately without opening a card.
        host.stop_requested = True
        cb(("approval_required", "desc2", "tool2", {}, 124))
        assert host._approval_event is None

        assert allowed.wait(5)
        adapter.submit_approval.assert_any_call(123, True)
        adapter.submit_approval.assert_any_call(124, False)


def test_acp_approval_auto_approve_when_configured():
    from plugin.framework.config import save
    import unittest.mock as mock

    class DummyHost(SendHandlersMixin):
        def __init__(self):
            self._send_handlers = self  # fake host plays the composed SendHandlersMixin role
            self.stop_requested = False
            self._send_cancellation = None
            self._orphan_send_outcome = None
            self.session = None
            self._acp_backend = None
            self._acp_backend_id = None
            self._mcp_off_notice_shown = False
            self._panel_teardown = False
            self._approval_event = None
            self._approval_on_done = None
            self._events = PanelEventsController(self)
            self.ctx = mock.MagicMock()
            self.frame = mock.MagicMock()
        def _append_response(self, *args, **kwargs):
            pass
        def _set_status(self, text):
            pass

    host = DummyHost()
    adapter = mock.MagicMock()
    turn_session = mock.MagicMock()

    with mock.patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter), \
         mock.patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=turn_session), \
         mock.patch.object(host, "_run_unified_worker_drain_loop") as mock_loop:

        save({"agent_backend.prompt_for_permission": False})

        host._do_send_via_agent_backend("hello", mock.MagicMock(), "writer")
        cb = mock_loop.call_args.kwargs.get("on_approval_callback")

        cb(("approval_required", "desc", "tool", {}, 999))

        assert host._approval_event is None
        adapter.submit_approval.assert_called_once_with(999, True)

def test_unavailable_agent_backend_does_not_store_user_row():
    panel = DummyChatbotPanel()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = ""
    adapter = MagicMock()
    adapter.is_available.return_value = False

    with patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter):
        panel._execute_agent_backend_effect("hello", MockDocument(), "writer")

    panel.session.add_user_message.assert_not_called()
    assert "hello" not in panel.responses
    assert send_outcome_terminal_display(panel) == "Error"
    assert panel.restored_queries == ["hello"]


def _web_research_cfg_get(**overrides):
    defaults = {
        "chatbot.web_cache_max_mb": 0,  # disable SQLite cache (avoids db path issues in tests)
        "chat_max_tokens": 2048,
        "chatbot.deep_research_sub_agent_steps": 10,
        "chatbot.deep_research_max_rounds": 10,
        "chatbot.deep_research_breadth": 10,
        "chatbot.deep_research_concurrency": 10,
        "chatbot.deep_research_max_sub_queries": 10,
        "chatbot.max_tool_rounds": 10,
        "chatbot.max_web_research_steps": 10,
        "chatbot.deep_research_quality_threshold": 0.5,
        "chatbot.web_cache_validity_days": 7,
        "chatbot.web_research_cache_jaccard_percent": 80,
        "chatbot.web_research_cache_embedding_percent": 80,
        "chatbot.web_research_cache_min_overlap": 3,
    }
    defaults.update(overrides)
    return lambda key: defaults.get(key, "false")


def test_web_research_tool():
    # Setup mock context
    ctx = MagicMock()
    ctx.ctx = MockContext()
    # Mock get_config logic inside web_research to avoid KeyError
    setattr(ctx.ctx, "getServiceManager", MagicMock())  # for config
    ctx.status_callback = MagicMock()
    ctx.append_thinking_callback = MagicMock()
    ctx.send_cancellation = None

    # Track the steps of our mock model
    call_count = [0]

    # We will mock WriterAgentSmolModel's generate method to simulate a ReAct loop
    # Step 1: Model decides to call duckduckgo search
    # Step 2: Model decides to visit a webpage
    # Step 3: Model returns final answer

    def mock_generate(self, messages, stop_sequences=None, tools_to_call_from=None, **kwargs):
        call_count[0] += 1

        if call_count[0] == 1:
            # Call web_search tool
            tc = ChatMessageToolCall(
                id="call_1",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="web_search",
                    arguments='{"query": "Latest Python release"}'
                )
            )
            return ChatMessage(role=MessageRole.ASSISTANT, content="", tool_calls=[tc])

        elif call_count[0] == 2:
            # WebResearchToolCallingAgent appends/merges a step-budget line.
            assert messages[-1].role in (MessageRole.USER, MessageRole.TOOL_RESPONSE)
            assert "Step budget" in str(messages[-1].content)
            tool_responses = [m for m in messages if m.role == MessageRole.TOOL_RESPONSE]
            assert tool_responses
            assert tool_responses[-1].role == MessageRole.TOOL_RESPONSE

            # Call visit_webpage tool
            tc = ChatMessageToolCall(
                id="call_2",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="visit_webpage",
                    arguments='{"urls": ["https://python.org/downloads"]}'
                )
            )
            return ChatMessage(role=MessageRole.ASSISTANT, content="", tool_calls=[tc])

        else:
            # Return final answer
            return ChatMessage(
                role=MessageRole.ASSISTANT,
                content="The latest Python release is 3.12.3",
                tool_calls=[]
            )


    with patch("plugin.chatbot.smol_agent.WriterAgentSmolModel.generate", new=mock_generate):
        # We also need to mock requests.get/post that the default tools use under the hood
        # We can just mock the output of the VisitWebpageTool entirely to avoid making HTTP requests.

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.read.return_value = b"""
            <html>
                <body>
                    <a class='result-snippet' href='https://python.org/downloads'>Python 3.12.3 is released</a>
                    <div id="content">Python 3.12.3 is released today</div>
                </body>
            </html>"""
            mock_resp.headers.get_content_charset.return_value = "utf-8"
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            with patch("requests.get") as mock_get:
                mock_get_resp = MagicMock()
                mock_get_resp.status_code = 200
                mock_get_resp.text = "<html><body><h1>Python 3.12.3 is available!</h1></body></html>"
                mock_get.return_value = mock_get_resp

                from plugin.doc.specialized_base import DelegateToSubagent
                tool = DelegateToSubagent()

                with patch("plugin.framework.config.get_config", side_effect=_web_research_cfg_get()):
                        with patch("plugin.framework.config.get_api_config", return_value={}):
                            result = tool.execute(ctx, domain="web_research", task="What is the latest Python release?")

                assert result["status"] == "ok"
                assert "3.12.3" in result["result"]

                assert ctx.status_callback.called
                assert ctx.append_thinking_callback.called

def test_web_research_tool_stop():

    ctx = MagicMock()
    ctx.ctx = MockContext()
    setattr(ctx.ctx, "getServiceManager", MagicMock())  # for config
    scope = SendCancellation()
    scope.cancel()
    ctx.send_cancellation = scope

    with patch("plugin.chatbot.smol_agent.WriterAgentSmolModel.generate", return_value=ChatMessage(role=MessageRole.ASSISTANT, content="")):
        with patch("urllib.request.urlopen"):
            with patch("requests.get"):
                from plugin.doc.specialized_base import DelegateToSubagent
                tool = DelegateToSubagent()

                with patch("plugin.framework.config.get_config", side_effect=_web_research_cfg_get()):
                        with patch("plugin.framework.config.get_api_config", return_value={}):
                            result = tool.execute(ctx, domain="web_research", task="What is the latest Python release?")

                assert result["status"] == "error"
                assert result["message"] == "Web search stopped by user."


def test_web_research_tool_approval():
    # Setup mock context
    ctx = MagicMock()
    ctx.ctx = MockContext()
    setattr(ctx.ctx, "getServiceManager", MagicMock())  # for config
    ctx.status_callback = MagicMock()
    ctx.append_thinking_callback = MagicMock()
    ctx.send_cancellation = None

    # We will provide an approval_callback
    approval_called = []
    def mock_approval(query, tool, args):
        approval_called.append((query, tool))
        return True, None
    ctx.approval_callback = mock_approval

    call_count = [0]
    def mock_generate(self, messages, stop_sequences=None, tools_to_call_from=None, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            tc = ChatMessageToolCall(
                id="call_1",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="web_search",
                    arguments='{"query": "Latest Python release"}'
                )
            )
            return ChatMessage(role=MessageRole.ASSISTANT, content="", tool_calls=[tc])
        else:
            return ChatMessage(role=MessageRole.ASSISTANT, content="Done!")

    with patch("plugin.chatbot.smol_agent.WriterAgentSmolModel.generate", mock_generate):
        with patch("urllib.request.urlopen") as mock_url:
            mock_resp = MagicMock()
            mock_resp.read.return_value = b"<html><body>Search Results</body></html>"
            mock_url.return_value.__enter__.return_value = mock_resp
            with patch("requests.get"):
                from plugin.doc.specialized_base import DelegateToSubagent
                tool = DelegateToSubagent()
                with patch(
                    "plugin.framework.config.get_config",
                    side_effect=_web_research_cfg_get(
                        **{
                            "chatbot.prompt_for_web_research": "true",
                            "agent_backend.prompt_for_permission": "true",
                        }
                    ),
                ):
                        with patch("plugin.framework.config.get_api_config", return_value={}):
                            result = tool.execute(ctx, domain="web_research", task="What is the latest Python release?")

                assert result["status"] == "ok"
                assert "Done!" in result["result"]
                assert approval_called == [("Latest Python release", "web_search")]


def test_run_web_research_invalid_json():
    panel = DummyChatbotPanel()
    setattr(panel, "session", MagicMock())
    setattr(panel, "response_control", MagicMock())
    mock_registry = _make_tool_registry("This is not valid JSON.")

    _run_specialized_with(
        mock_registry, mode="web_research", query="What is the speed of light?", panel=panel
    )

    assert "What is the speed of light?" in panel.responses
    assert "\n[Research error: Invalid JSON from web search tool.]\n" in panel.responses
    assert send_outcome_terminal_display(panel) == "Ready"


def test_run_web_research_uses_session_history_not_response_control():
    from plugin.chatbot.chat_session import ChatSession

    panel = DummyChatbotPanel()
    session = ChatSession(system_prompt="Observe web search.")
    session.messages.append({"role": "user", "content": "price of inception mercury 2?"})
    session.messages.append({"role": "assistant", "content": "about $500"})
    panel.session = session
    panel.response_control.getModel.return_value = MagicMock()

    stale_greeting = (
        "AI: I can edit or translate your document instantly with professional formatting and color. Try me!"
    )
    mock_registry = _make_tool_registry('{"status": "ok", "result": "follows up"}')

    with patch("plugin.chatbot.dialogs.get_control_text", return_value=stale_greeting) as mock_get_text:
        _run_specialized_with(
            mock_registry, mode="web_research", query="you said that earlier", panel=panel
        )

    mock_get_text.assert_not_called()
    mock_registry.execute.assert_called_once()
    kwargs = mock_registry.execute.call_args.kwargs
    assert "inception mercury" in kwargs["history_text"]
    assert stale_greeting not in kwargs["history_text"]
    assert kwargs["query"] == "you said that earlier"


def test_run_librarian_keeps_panel_flag_until_switch():
    mock_registry = _make_tool_registry({"status": "ok", "result": "Still onboarding"})
    with patch("plugin.chatbot.librarian.get_suggested_user_name", return_value="Keith"):
        panel = _run_specialized_with(mock_registry, mode="librarian", query="Hello")

    assert panel._active_mode == CHAT_MODE_LIBRARIAN
    mock_registry.execute.assert_called_once()
    args, kwargs = mock_registry.execute.call_args
    assert args[0] == "librarian_onboarding"
    assert kwargs["query"] == "Hello"
    assert kwargs["suggested_user_name"] == "Keith"


def test_run_librarian_clears_panel_flag_on_switch_mode():
    panel = DummyChatbotPanel()
    panel.apply_sidebar_mode = MagicMock()
    panel._sidebar_mode = SidebarModeController(panel)
    mock_registry = _make_tool_registry({"status": "switch_mode", "result": "Switching now"})

    _run_specialized_with(mock_registry, mode="librarian", query="Done", panel=panel)

    assert panel._active_mode == ""
    mock_registry.execute.assert_called_once()


def test_run_librarian_switch_mode_calls_finished_callback():
    mock_registry = _make_tool_registry({"status": "switch_mode", "result": "Switching now"})
    panel = _run_specialized_with(mock_registry, mode="librarian", query="Done")

    panel._sidebar_mode.on_mode_finished.assert_called_once()
    assert panel._sidebar_mode.on_mode_finished.call_args[0][0] == "librarian"


def test_agent_backend_worker_does_not_call_get_document_type():
    """run_agent must not classify the document (UNO thread violation)."""
    panel = DummyChatbotPanel()
    panel.session.document_context = "doc-ctx"
    panel._get_mcp_url = MagicMock(return_value=None)
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        worker_fn()

    def cfg(key, *_args, **_kwargs):
        if key == "agent_backend.backend_id":
            return "hermes"
        if key == "additional_instructions":
            return ""
        if key == "mcp.mcp_enabled":
            return False
        return None

    with (
        patch("plugin.chatbot.send_handlers.get_config", side_effect=cfg),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch.object(panel, "_run_unified_worker_drain_loop", side_effect=run_worker),
        patch("plugin.framework.doc_type.get_document_type") as mock_gdt,
    ):
        panel._execute_agent_backend_effect("hi", model, "writer")

    adapter.send.assert_called_once()
    mock_gdt.assert_not_called()


class _RecordingSession:
    def __init__(self):
        self.session_id = None
        self.messages = [{"role": "system", "content": "s"}]
        self.stored = []

    def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None):
        self.stored.append(content)
        self.messages.append({"role": "assistant", "content": content or ""})

    def add_user_message(self, content):
        self.messages.append({"role": "user", "content": content})


def _append_recording_turn(panel):
    """Fold assistant chunks into the session, the way the sidebar paints them."""
    from plugin.chatbot.tool_loop_actions import current_turn

    def _append(text, is_thinking=False, role="assistant"):
        panel.responses.append(text)
        panel.thinking_flags.append(bool(is_thinking))
        turn = current_turn(panel)
        if turn is not None and turn.alive and turn.session is not None:
            turn.fold_chunk(panel, text, role)

    panel._append_response = _append


def test_web_and_image_stop_persist_emitted_text():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    for handler_type in ("web", "image"):
        panel = DummyChatbotPanel()
        panel.session = _RecordingSession()
        begin_send_turn(panel)
        _append_recording_turn(panel)

        def worker(q):
            q.put((StreamQueueKind.CHUNK, "partial answer"))
            q.put((StreamQueueKind.STOPPED, None))

        _drive_unified_drain(panel, worker, handler_type)
        assert panel.session.stored[0] == "partial answer"
        assert "[Stopped by user]" in panel.session.stored[1]


def test_web_stop_without_emitted_text_stores_placeholder():
    panel = DummyChatbotPanel()

    def worker(q):
        q.put((StreamQueueKind.STOPPED, None))

    _drive_unified_drain(panel, worker, "web")
    panel.session.add_assistant_message.assert_any_call(
        content="No response.", tool_calls=None, reasoning_replay=None
    )
    assert any(
        "[Stopped by user]" in str(call.kwargs.get("content") or "")
        for call in panel.session.add_assistant_message.call_args_list
    )


def test_specialized_tool_errors_persist_assistant_row():
    """status=error must store the painted note so the user turn is not left open."""
    cases = (
        ("librarian", "[Librarian error: nope]"),
        ("brainstorming", "[Brainstorming error: nope]"),
        ("writing_plan", "[Writing plan error: nope]"),
        ("ppt-master", "[PPT-Master error: nope]"),
        ("deep_research", "[Deep research error: nope]"),
        ("", "[Research error: nope]"),
    )
    for mode, needle in cases:
        panel = DummyChatbotPanel()
        panel.session.messages = []
        mock_registry = MagicMock()
        mock_registry.execute.return_value = {"status": "error", "message": "nope"}
        mock_registry.services = MagicMock()

        with _patch_web_research(panel, mock_registry):
            panel._execute_web_research_effect("query", MagicMock(), mode=mode)

        content = panel.session.add_assistant_message.call_args.kwargs["content"]
        assert content == needle
        assert needle in "".join(panel.responses)
        assert send_outcome_terminal_display(panel) == "Ready"


def test_agent_drain_error_cancels_the_send_scope():
    """A drain error must cancel the agent send so a later permission request cannot hold the lane."""
    panel = DummyChatbotPanel()
    scope = SendCancellation()
    panel._send_cancellation = scope

    def worker(q):
        q.put((StreamQueueKind.ERROR, {"message": "boom"}))

    _drive_unified_drain(panel, worker, "agent")
    assert scope.is_cancelled()


def test_handler_errors_persist_assistant_banner():
    expected = {
        "web": "Research Chat error",
        "agent": "Operation failed",
        "image": "Operation failed"}
    for handler_type, needle in expected.items():
        panel = DummyChatbotPanel()

        def worker(q):
            q.put((StreamQueueKind.ERROR, {"message": "boom"}))

        _drive_unified_drain(panel, worker, handler_type)
        content = panel.session.add_assistant_message.call_args.kwargs["content"]
        assert needle in content
        assert content == "".join(panel.responses)


def test_on_error_after_stopped_or_done_writes_no_history_row():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    for trigger in ("stopped", "done"):
        panel = DummyChatbotPanel()
        begin_send_turn(panel)
        q = StreamQueue()

        def fake_drain_loop(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            if trigger == "stopped":
                on_stopped()
            else:
                on_stream_done({})
            panel.session.add_assistant_message.reset_mock()
            on_error(RuntimeError("late error"))
            outcome.done = True

        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=fake_drain_loop):
                panel._run_unified_worker_drain_loop(q, lambda: None, "web")

        assert panel.session.add_assistant_message.call_count == 0


def test_thinking_chunk_reaches_append_as_thinking():
    panel = DummyChatbotPanel()

    def worker(q):
        q.put((StreamQueueKind.THINKING, "search step"))
        q.put((StreamQueueKind.CHUNK, "answer"))
        q.put((StreamQueueKind.STREAM_DONE, {}))

    _drive_unified_drain(panel, worker, "web")
    assert panel.thinking_flags[:2] == [True, False]
    assert panel.responses[0] == "search step"


def test_image_worker_drops_output_after_abort():
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    panel = DummyChatbotPanel()
    begin_send_turn(panel)

    def execute(_name, tctx, bypass_thread_guard=False, **_kwargs):
        abort_turn(panel)
        tctx.status_callback("after bump")
        return {"status": "done", "message": "late"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()
    kinds: list = []

    def fake_run_bg(func, **kwargs):
        func()

    with patch("plugin.app.get_tools", return_value=mock_registry):
        with patch("plugin.chatbot.send_handlers.update_lru_history"):
            with patch("plugin.framework.async_stream.run_in_background", side_effect=fake_run_bg):
                with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=_collecting_drain(kinds)):
                    panel._execute_direct_image_effect("a cat", MagicMock())

    assert StreamQueueKind.CHUNK not in kinds
    assert StreamQueueKind.STATUS not in kinds
    assert panel.status_history == []
    assert not any("late" in text for text in panel.responses)


def test_web_worker_drops_output_after_abort():
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    panel = DummyChatbotPanel()
    panel.session.messages = []
    begin_send_turn(panel)

    def execute(_name, _tctx, bypass_thread_guard=False, **_kwargs):
        abort_turn(panel)
        _tctx.append_thinking_callback("secret-thought")
        _tctx.chat_append_callback("secret-chunk")
        _tctx.status_callback("still-here")
        raise RuntimeError("nope")

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()
    kinds: list = []

    with _patch_web_research(panel, mock_registry, kinds=kinds):
        panel._execute_web_research_effect("query", MagicMock())

    assert StreamQueueKind.CHUNK not in kinds
    assert StreamQueueKind.THINKING not in kinds
    assert StreamQueueKind.STATUS not in kinds
    assert StreamQueueKind.ERROR not in kinds
    assert panel.status_history == []
    assert panel.responses == []
    panel.session.add_assistant_message.assert_not_called()


def test_agent_backend_drops_output_after_abort():
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    panel = DummyChatbotPanel()
    panel.session = _RecordingSession()
    panel.session.refresh_document_context = MagicMock()
    panel.session.document_context = "doc"
    begin_send_turn(panel)
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(queue, **_kwargs):
        abort_turn(panel)
        queue.put((StreamQueueKind.CHUNK, "late-agent"))
        queue.put((StreamQueueKind.STATUS, "agent-status"))
        queue.put((StreamQueueKind.STOPPED,))

    adapter.send.side_effect = send
    kinds: list = []

    def cfg(key, *_args, **_kwargs):
        if key == "agent_backend.backend_id":
            return "hermes"
        if key == "additional_instructions":
            return ""
        if key == "mcp.mcp_enabled":
            return False
        return None

    def fake_run_bg(func, **kwargs):
        func()

    with (
        patch("plugin.chatbot.send_handlers.get_config", side_effect=cfg),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
        patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
        patch("plugin.framework.async_stream.run_in_background", side_effect=fake_run_bg),
        patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=_collecting_drain(kinds)),
    ):
        panel._execute_agent_backend_effect("hi", model, "writer")

    assert StreamQueueKind.CHUNK not in kinds
    assert StreamQueueKind.STOPPED not in kinds
    assert StreamQueueKind.STATUS not in kinds
    assert panel.status_history == []
    assert not any("agent-status" in text for text in panel.status_history)
    assert not any("late-agent" in text for text in panel.responses)
    assert panel.session.stored == []


def _arm_spawn_scope(panel):

    old = SendCancellation()
    panel._send_cancellation = old
    return old


def _swap_scope_and_run(panel, old, worker_fn):

    new = SendCancellation()
    old.cancel()
    panel._send_cancellation = new
    worker_fn()
    return new


def test_run_search_keeps_spawn_scope_after_next_send():
    """A late run_search body must not bind the send that replaced the panel field."""
    panel = DummyChatbotPanel()
    panel.session.messages = []
    old = _arm_spawn_scope(panel)
    seen = {}
    captured = {}

    def execute(_name, tctx, bypass_thread_guard=False, **_kwargs):
        seen["scope"] = tctx.send_cancellation
        return {"status": "error", "message": "stop-here"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        captured["fn"] = worker_fn

    with _patch_web_research(panel, mock_registry, run_worker=run_worker):
        panel._execute_web_research_effect("query", MagicMock())
        new = _swap_scope_and_run(panel, old, captured["fn"])

    assert seen["scope"] is old
    assert seen["scope"].is_cancelled() is True
    assert not new.is_cancelled()


def test_direct_image_keeps_spawn_scope_after_next_send():
    panel = DummyChatbotPanel()
    old = _arm_spawn_scope(panel)
    seen = {}
    captured = {}

    def execute(_name, tctx, bypass_thread_guard=False, **_kwargs):
        seen["scope"] = tctx.send_cancellation
        return {"status": "done", "message": "ok"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        captured["fn"] = worker_fn

    with patch("plugin.app.get_tools", return_value=mock_registry):
        with patch("plugin.chatbot.send_handlers.update_lru_history"):
            with patch.object(panel, "_run_unified_worker_drain_loop", side_effect=run_worker):
                panel._execute_direct_image_effect("a cat", MagicMock())
                new = _swap_scope_and_run(panel, old, captured["fn"])

    assert seen["scope"] is old
    assert seen["scope"].is_cancelled() is True
    assert not new.is_cancelled()


def test_agent_worker_keeps_spawn_checker_after_next_send():
    panel = DummyChatbotPanel()
    panel.session.messages = []
    panel.session.document_context = "doc"
    panel._get_mcp_url = MagicMock(return_value=None)
    old = _arm_spawn_scope(panel)
    model = MagicMock()
    model.getURL.return_value = "file:///tmp/doc.odt"
    seen = {}
    captured = {}

    adapter = MagicMock()
    adapter.is_available.return_value = True

    def send(**kwargs):
        seen["cancel"] = kwargs["cancel"]

    adapter.send.side_effect = send

    def cfg(key, *_args, **_kwargs):
        if key == "agent_backend.backend_id":
            return "hermes"
        if key == "additional_instructions":
            return ""
        if key == "mcp.mcp_enabled":
            return False
        return None

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        captured["fn"] = worker_fn

    with (
        patch("plugin.chatbot.send_handlers.get_config", side_effect=cfg),
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.chatbot.send_handlers.get_core_directives_for_type", return_value=""),
        patch("plugin.chatbot.send_handlers.full_manual", return_value=""),
        patch.object(panel, "_run_unified_worker_drain_loop", side_effect=run_worker),
    ):
        panel._execute_agent_backend_effect("hi", model, "writer")
        new = _swap_scope_and_run(panel, old, captured["fn"])

    assert seen["cancel"] is old
    assert not new.is_cancelled()


def _run_blocking_now(ctx, func, *args, stop_checker=None, **kwargs):
    """Call the STT body on this thread. Production pumps the UI; tests must not."""
    del ctx
    assert stop_checker is None
    return func(*args, **kwargs)


def test_transcribe_keeps_spawn_stop_after_next_send(tmp_path):
    """Stop on the first scope still aborts STT after the panel field moves."""

    panel = DummyChatbotPanel()
    panel.client = MagicMock()
    panel._stop_requested_fallback = False
    first = SendCancellation()
    panel._send_cancellation = first

    wav = tmp_path / "take.wav"
    wav.write_bytes(b"RIFF")

    def fake_transcribe(_path, **kwargs):
        second = SendCancellation()
        panel._send_cancellation = second
        panel._stop_requested_fallback = False
        proc = MagicMock()
        proc.poll.return_value = None
        kwargs["on_spawn"](proc)
        first.cancel()
        assert not second.is_cancelled()
        return "hello"

    with (
        patch("plugin.chatbot.panel_voice.run_blocking_in_thread", side_effect=_run_blocking_now),
        patch("plugin.audio.stt_service.transcribe", side_effect=fake_transcribe),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing"),
    ):
        result = panel._voice.transcribe_audio(str(wav), "base")

    assert result == "hello"
    assert send_outcome_terminal_display(panel) == "Stopped"
    assert not any("Transcription error" in text for text in panel.responses)
    assert not wav.exists()
    assert panel._stt_inflight is False
    assert panel._stt_kill is None


def test_reentrant_transcribe_keeps_the_first_wav(tmp_path):
    """A second STT call while the first is running must not delete that WAV."""

    panel = DummyChatbotPanel()
    panel.client = MagicMock()
    panel._send_cancellation = SendCancellation()
    outer = tmp_path / "outer.wav"
    inner = tmp_path / "inner.wav"
    outer.write_bytes(b"RIFF")
    inner.write_bytes(b"RIFF")
    nested = {}

    def fake_transcribe(_path, **_kwargs):
        nested["result"] = panel._voice.transcribe_audio(str(inner), "base")
        nested["outer_exists"] = outer.exists()
        nested["inner_exists"] = inner.exists()
        return "hello"

    with (
        patch("plugin.chatbot.panel_voice.run_blocking_in_thread", side_effect=_run_blocking_now),
        patch("plugin.audio.stt_service.transcribe", side_effect=fake_transcribe),
        patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing"),
    ):
        text = panel._voice.transcribe_audio(str(outer), "base")

    assert text == "hello"
    assert nested["result"] == ""
    assert nested["outer_exists"] is True
    assert nested["inner_exists"] is True
    assert not outer.exists()
    assert panel._stt_inflight is False

class TestSTTClientReset:
    def test_transcribe_cancelling_send_scope_does_not_stop_stt_client(self) -> None:

        panel = DummyChatbotPanel()
        scope = SendCancellation()
        panel._send_cancellation = scope
        panel.ctx = MagicMock()

        # Stop effect is intercepted so we just observe the scope
        with (
            patch("plugin.chatbot.panel_voice.get_api_config", return_value={"model": "fake", "provider": "openai"}),
            patch("plugin.framework.client.llm_client.LlmClient.stop") as mock_stop,
            patch("plugin.audio.stt_service.status_for_transcription", return_value="Transcribing..."),
            patch("plugin.chatbot.panel_voice.run_blocking_in_thread", return_value="hello world")
        ):
            panel._voice.transcribe_audio("fake.wav", "stt-model")

        # Cancelling the scope must not call stop on the created LlmClient
        scope.cancel()
        mock_stop.assert_not_called()


    def test_transcribe_builds_fresh_client(self) -> None:
        host = DummyChatbotPanel()
        host.client = MagicMock()
        host.client.api_key = "old-key"

        with (
            patch("plugin.chatbot.panel_voice.get_api_config"),
            patch("plugin.chatbot.panel_voice.LlmClient") as mock_llm_client,
            patch("plugin.chatbot.panel_voice.run_blocking_in_thread"),
        ):
            host._voice.transcribe_audio("fake.wav", "stt-model")
            assert mock_llm_client.called

    def test_local_stt_does_not_build_llm_client(self) -> None:
        host = DummyChatbotPanel()
        host.client = MagicMock()

        with (
            patch("plugin.audio.stt_service.uses_local_stt", return_value=True),
            patch("plugin.chatbot.panel_voice.get_api_config") as mock_get_api_config,
            patch("plugin.chatbot.panel_voice.LlmClient") as mock_llm_client,
            patch("plugin.chatbot.panel_voice.run_blocking_in_thread", side_effect=_run_blocking_now),
            patch("plugin.audio.stt_service.transcribe", return_value="hi"),
        ):
            res = host._voice.transcribe_audio("fake.wav", "stt-model")
            assert res == "hi"
            mock_llm_client.assert_not_called()
            mock_get_api_config.assert_not_called()


def test_direct_image_records_user_message_only_once():
    """Image mode stored the prompt twice: the StartEvent user append folded it,
    then the spawn effect called add_user_message again (Scrolly QA)."""
    from plugin.chatbot.chat_session import fold_transcript_chunk

    messages: list[dict[str, str]] = []
    session = MagicMock()
    session.messages = messages
    session.add_user_message.side_effect = lambda txt: messages.append({"role": "user", "content": txt})

    class FoldingPanel(DummyChatbotPanel):
        def _append_response(self, text, is_thinking=False, role="assistant", *, literal=False):
            super()._append_response(text, is_thinking, role, literal=literal)
            if role == "user":
                fold_transcript_chunk(session, text, role="user")

    panel = FoldingPanel()
    setattr(panel, "session", session)
    with patch.object(panel, "_run_unified_worker_drain_loop"), patch("plugin.chatbot.send_handlers.update_lru_history"):
        panel._do_send_direct_image("draw an apple", MagicMock())  # type: ignore

    assert [m for m in messages if m.get("role") == "user"] == [{"role": "user", "content": "draw an apple"}]


def test_direct_image_stop_finalizes_with_stop_line():
    """Image-mode Stop must draw the stop line like chat and web (Scrolly QA)."""
    panel = DummyChatbotPanel()
    panel.stop_requested = True
    with patch.object(panel, "_run_unified_worker_drain_loop", side_effect=lambda *a, **kw: kw.get("on_finished") and kw["on_finished"]()), patch("plugin.chatbot.send_handlers.update_lru_history"), patch("plugin.chatbot.send_handlers.finalize_sidebar_assistant_response") as fin:
        panel._execute_direct_image_effect("a cat", MagicMock())
    fin.assert_called_once_with(panel, allow_rerender=False)


def test_direct_image_teardown_skips_finalize_on_stop():
    """Image-mode _image_ready skips finalize when the panel is already torn down."""
    panel = DummyChatbotPanel()
    panel.stop_requested = True
    panel._panel_teardown = True
    with patch.object(panel, "_run_unified_worker_drain_loop", side_effect=lambda *a, **kw: kw.get("on_finished") and kw["on_finished"]()), patch("plugin.chatbot.send_handlers.update_lru_history"), patch("plugin.chatbot.send_handlers.finalize_sidebar_assistant_response") as fin:
        panel._execute_direct_image_effect("a cat", MagicMock())
    fin.assert_not_called()

def test_start_event_mode_determines_executed_tool():
    """The mode on StartEvent is the tool name execute is called with."""
    from plugin.chatbot.chat_sidebar_mode import (
        CHAT_MODE_LIBRARIAN,
        CHAT_MODE_BRAINSTORMING,
        CHAT_MODE_DEEP_RESEARCH,
        CHAT_MODE_WEB_RESEARCH,
    )

    expected_tools = {
        CHAT_MODE_LIBRARIAN: "librarian_onboarding",
        CHAT_MODE_BRAINSTORMING: "brainstorming_session",
        CHAT_MODE_WRITING_PLAN: "writing_plan_session",
        CHAT_MODE_PPT_MASTER: "ppt_master_session",
        CHAT_MODE_DEEP_RESEARCH: "deep_research_session",
        CHAT_MODE_WEB_RESEARCH: "web_research",
        "": "web_research"}
    for mode, expected_tool in expected_tools.items():
        panel = DummyChatbotPanel()
        mock_registry = MagicMock()
        mock_registry.execute.return_value = {"status": "ok", "result": "done"}
        mock_registry.services = MagicMock()
        mock_turn = MagicMock()

        def fake_drain(q, run_search, *args, **kwargs):
            run_search()

        panel._run_unified_worker_drain_loop = fake_drain
        with patch("plugin.app.get_tools", return_value=mock_registry):
            with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=mock_turn):
                panel._run_specialized("test query", MagicMock(), mode=mode)
        mock_registry.execute.assert_called_once()
        assert mock_registry.execute.call_args[0][0] == expected_tool


def test_mode_flags_stuck_fix():
    panel = DummyChatbotPanel()
    with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=None):
        panel._run_specialized("query", MagicMock(), mode="librarian")
        assert panel._active_mode == ""
        panel._run_specialized("query", MagicMock(), mode="brainstorming")
        assert panel._active_mode == ""
        panel._run_specialized("query", MagicMock(), mode="writing_plan")
        assert panel._active_mode == ""
        panel._run_specialized("query", MagicMock(), mode="ppt-master")
        assert panel._active_mode == ""

def test_execute_agent_backend_effect_errors():
    panel = DummyChatbotPanel()
    mock_turn = MagicMock()
    mock_turn.refresh_document_context.side_effect = Exception("Doc ctx error")
    with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=mock_turn), \
         patch("plugin.chatbot.send_handlers.defer_until_drain_done") as mock_defer:
        panel._execute_agent_backend_effect("query", MagicMock(), "writer")
    assert send_outcome_terminal_display(panel) == "Error"
    mock_defer.assert_called_once()
    mock_turn.add_user_message.assert_not_called()
    assert panel.restored_queries == ["query"]


def test_approval_dialog_submit_false_on_error():
    panel = DummyChatbotPanel()
    adapter = MagicMock()
    submitted = threading.Event()
    adapter.submit_approval.side_effect = lambda *_a, **_k: submitted.set()

    # We will grab the on_approval_required function by mocking _run_unified_worker_drain_loop
    cb_capture = []
    def capture_drain(q, run_agent, handler_type, status="starting", on_approval_callback=None, **kwargs):
        cb_capture.append(on_approval_callback)

    panel._run_unified_worker_drain_loop = capture_drain

    with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()), \
         patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter), \
         patch("plugin.chatbot.send_handlers.LlmRequestLaneHold", _CallbackLaneHold), \
         patch("plugin.chatbot.send_handlers.get_config", return_value="some_backend"):
         panel._execute_agent_backend_effect("query", MagicMock(), "writer")

    cb = cb_capture[0]
    with patch.object(panel._events, "begin_inline_web_approval", side_effect=Exception("UI Error")), \
         patch("plugin.chatbot.send_handlers.as_bool", return_value=True):
        cb(("approval_required", "desc", "tool", {}, "req_id"))

    assert submitted.wait(5)
    adapter.submit_approval.assert_called_once_with("req_id", False)


def test_tool_error_clearing_mode_flag_runs_session_finished_callback():
    for mode_val in (
        CHAT_MODE_LIBRARIAN,
        CHAT_MODE_BRAINSTORMING,
        CHAT_MODE_WRITING_PLAN,
        CHAT_MODE_PPT_MASTER,
    ):
        panel = DummyChatbotPanel()
        panel._active_mode = mode_val
        panel.sidebar_mode_flags = SidebarModeFlags(include_brainstorming=True, include_writing_plan=True, include_ppt_master=True)
        panel.chat_mode_selector = MagicMock()
        panel.apply_sidebar_mode = MagicMock()
        panel._sidebar_mode = SidebarModeController(panel)

        q = StreamQueue()
        error_payload = {"mode_finished": mode_val, "spec_saved": False, "assistant_content": "[error message]"}

        def worker_fn():
            q.put((StreamQueueKind.STREAM_DONE, error_payload))

        panel._run_unified_worker_drain_loop(q, worker_fn, "web")

        assert panel._active_mode == ""
        panel.apply_sidebar_mode.assert_called_once_with(CHAT_MODE_CHAT)

    # and a brainstorming tool error that includes spec_saved: True still shows chat
    panel = DummyChatbotPanel()
    panel._active_mode = CHAT_MODE_BRAINSTORMING
    panel.sidebar_mode_flags = SidebarModeFlags(include_brainstorming=True, include_writing_plan=True)
    panel.chat_mode_selector = MagicMock()
    panel.apply_sidebar_mode = MagicMock()
    panel._sidebar_mode = SidebarModeController(panel)

    mock_registry = MagicMock()
    mock_registry.execute.return_value = {"status": "error", "message": "fail", "spec_saved": True}
    mock_registry.services = MagicMock()

    with _patch_web_research(panel, mock_registry):
        panel._execute_web_research_effect("query", MagicMock(), mode=CHAT_MODE_BRAINSTORMING)

    assert panel._active_mode == ""
    panel.apply_sidebar_mode.assert_called_once_with(CHAT_MODE_CHAT)


def test_brainstorming_send_replaces_writing_plan_topic():
    from tests.conftest import make_mock_send_button_listener

    send = make_mock_send_button_listener()
    send.cached_doc_type = "writer"
    send.chat_mode_selector = MagicMock()
    send._active_mode = CHAT_MODE_WRITING_PLAN
    send._mode_topic = "Old Writing Plan Topic"
    send._send_handlers._run_specialized = MagicMock()

    with patch("plugin.chatbot.panel.mode_from_selector_with_flags", return_value=CHAT_MODE_BRAINSTORMING), \
         patch("plugin.chatbot.dialogs.get_control_text", return_value="New Brainstorming Query"):
        send._do_send()

    assert send._mode_topic == "New Brainstorming Query"
    send._send_handlers._run_specialized.assert_called_once()


def test_do_send_direct_image_aborted_turn_does_not_spawn_worker():
    """_do_send_direct_image must return early without spawning image worker if turn is aborted."""
    panel = DummyChatbotPanel()
    panel._execute_direct_image_effect = MagicMock()
    with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=None):
        panel._do_send_direct_image("draw a cat", MagicMock())

    panel._execute_direct_image_effect.assert_not_called()


def test_execute_direct_image_effect_aborted_turn_returns_early():
    """_execute_direct_image_effect returns early if turn is aborted before execution."""
    panel = DummyChatbotPanel()
    panel._run_unified_worker_drain_loop = MagicMock()
    with patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=None):
        panel._execute_direct_image_effect("draw a cat", MagicMock())

    panel._run_unified_worker_drain_loop.assert_not_called()


def test_retained_agent_backend_reuses_one_cli_until_the_id_changes():
    """The sidebar keeps the adapter. A new id shuts the old CLI down."""
    panel = DummyChatbotPanel()
    scope = MagicMock()
    order: list[str] = []
    scope.register_on_cancel.side_effect = lambda hook: order.append("register")
    panel._send_cancellation = scope

    hermes = MagicMock()
    hermes.is_available.return_value = True
    claude = MagicMock()
    claude.is_available.return_value = True
    created: list[str] = []

    def get_backend(backend_id, ctx=None):
        created.append(backend_id)
        return hermes if backend_id == "hermes" else claude

    ids = iter(["hermes", "hermes", "claude"])

    def get_config(key, default=None):
        if key == "agent_backend.backend_id":
            return next(ids)
        return "" if default is None else default

    def fake_drain(drain_q, run_agent_fn, *args, **kwargs):
        run_agent_fn()

    panel._run_unified_worker_drain_loop = fake_drain
    with (
        patch("plugin.chatbot.send_handlers.turn_session_or_stop", return_value=MagicMock()),
        patch("plugin.chatbot.send_handlers.get_backend", side_effect=get_backend),
        patch("plugin.chatbot.send_handlers.get_config", side_effect=get_config),
        patch("plugin.mcp_server.is_mcp_server_running", return_value=False),
    ):
        panel._execute_agent_backend_effect("one", MagicMock(), "writer")
        assert order == []
        assert created == ["hermes"]
        assert panel._acp_backend is hermes
        assert panel._acp_backend_id == "hermes"
        send_kwargs = hermes.send.call_args.kwargs
        assert send_kwargs.get("cancel") is scope
        scope.register_on_cancel.assert_not_called()
        order.clear()
        panel._execute_agent_backend_effect("two", MagicMock(), "writer")
        assert created == ["hermes"]
        assert order == []
        hermes.shutdown.assert_not_called()
        assert panel._acp_backend is hermes
        panel._execute_agent_backend_effect("three", MagicMock(), "writer")
    hermes.shutdown.assert_called_once()
    assert created == ["hermes", "claude"]
    assert panel._acp_backend is claude
    assert panel._acp_backend_id == "claude"


@pytest.mark.parametrize(
    "mode,outcome",
    [
        ("librarian", "ok"),
        ("librarian", "leave"),
        ("librarian", "error"),
        ("brainstorming", "ok"),
        ("brainstorming", "leave"),
        ("brainstorming", "error"),
        ("writing_plan", "ok"),
        ("writing_plan", "leave"),
        ("writing_plan", "error"),
        ("ppt-master", "ok"),
        ("ppt-master", "leave"),
        ("ppt-master", "error"),
        ("deep_research", "ok"),
        ("deep_research", "error"),
        ("web_research", "ok"),
        ("web_research", "error"),
    ],
)
def test_specialized_runner_decoder_modes(mode, outcome):
    """Decoder test over every mode x ok / leave / error."""
    panel = DummyChatbotPanel()
    mock_registry = MagicMock()

    if outcome == "ok":
        mock_registry.execute.return_value = {"status": "ok", "result": "good answer"}
    elif outcome == "leave":
        if mode == "librarian":
            mock_registry.execute.return_value = {"status": "switch_mode", "result": "Switching"}
        elif mode == "brainstorming":
            mock_registry.execute.return_value = {"status": "finished", "result": "Done", "spec_saved": True}
        elif mode == "writing_plan":
            mock_registry.execute.return_value = {"status": "finished", "result": "Done"}
        elif mode == "ppt-master":
            mock_registry.execute.return_value = {"status": "finished", "result": "Done"}
    else:  # error
        mock_registry.execute.return_value = {"status": "error", "message": "something failed"}

    mock_registry.services = MagicMock()

    with _patch_web_research(panel, mock_registry):
        panel._execute_web_research_effect("query", MagicMock(), mode=mode)

    content = panel.session.add_assistant_message.call_args.kwargs["content"]
    if outcome == "ok":
        assert "good answer" in content
        panel._sidebar_mode.on_mode_finished.assert_not_called()
    elif outcome == "leave":
        if mode == "librarian":
            assert "Switching" in content
        else:
            assert "Done" in content
        panel._sidebar_mode.on_mode_finished.assert_called_once()
        finished_key, payload = panel._sidebar_mode.on_mode_finished.call_args[0]
        assert finished_key == mode
        assert payload["mode_finished"] == mode
        assert payload["spec_saved"] is (mode == "brainstorming")
    else:
        assert "something failed" in content
        if mode in ("librarian", "brainstorming", "writing_plan", "ppt-master"):
            panel._sidebar_mode.on_mode_finished.assert_called_once()
            finished_key, payload = panel._sidebar_mode.on_mode_finished.call_args[0]
            assert finished_key == mode
            assert payload["mode_finished"] == mode
            assert payload["spec_saved"] is False
        else:
            panel._sidebar_mode.on_mode_finished.assert_not_called()


def test_specialized_runner_empty_mode_defaults_to_web_research():
    panel = DummyChatbotPanel()
    mock_registry = MagicMock()
    mock_registry.execute.return_value = {"status": "ok", "result": "good answer"}
    mock_registry.services = MagicMock()

    with _patch_web_research(panel, mock_registry):
        panel._execute_web_research_effect("query", MagicMock(), mode="")

    mock_registry.execute.assert_called_once()
    assert mock_registry.execute.call_args[0][0] == "web_research"


def test_ui_lines_for_handler_error():
    from plugin.chatbot.send_handlers import _ui_lines_for_handler_error

    web_line = _ui_lines_for_handler_error("web", "network error")
    assert "Research Chat error: network error" in web_line
    assert web_line.endswith("\n")

    img_line = _ui_lines_for_handler_error("image", "failed generation")
    assert "Operation failed: failed generation" in img_line
    assert img_line.endswith("\n")

    agent_line = _ui_lines_for_handler_error("agent", "process died")
    assert "Operation failed: process died" in agent_line
    assert agent_line.endswith("\n")


class TestSendHandlerDirectInlining:
    """Ported behavioural tests for send handling that verify direct method calls."""

    def test_start_image_inlines_effects(self):
        panel = DummyChatbotPanel()
        with patch.object(panel, "_execute_direct_image_effect") as mock_exec:
            panel._do_send_direct_image("draw a cat", MagicMock())
            assert "draw a cat" in panel.responses
            assert "\n[Using image model (direct).]\n" in panel.responses
            assert "AI: Creating image...\n" in panel.responses
            assert "Creating image..." in panel.status_history
            mock_exec.assert_called_once()

    def test_start_web_inlines_effects(self):
        panel = DummyChatbotPanel()
        with patch.object(panel, "_execute_web_research_effect") as mock_exec:
            panel._run_specialized("search python", MagicMock(), mode="")
            assert "search python" in panel.responses
            assert "Starting research..." in panel.status_history
            mock_exec.assert_called_once()

    def test_start_agent_inlines_effects(self):
        panel = DummyChatbotPanel()
        with patch.object(panel, "_execute_agent_backend_effect") as mock_exec:
            panel._do_send_via_agent_backend("format doc", MagicMock(), "writer")
            assert "\n[Using external agent backend.]\n" in panel.responses
            assert "AI: " in panel.responses
            assert "Starting agent..." in panel.status_history
            mock_exec.assert_called_once()

    def test_stream_done_marks_ready(self):
        panel = DummyChatbotPanel()

        def worker(q):
            q.put((StreamQueueKind.STREAM_DONE, {}))

        _drive_unified_drain(panel, worker, "web")
        assert send_outcome_terminal_display(panel) == "Ready"
        assert panel.status_history[-1] == "Ready"

    def test_stop_event_terminates_with_stopped(self):
        panel = DummyChatbotPanel()

        def worker(q):
            q.put((StreamQueueKind.STOPPED,))

        _drive_unified_drain(panel, worker, "agent")
        assert send_outcome_terminal_display(panel) == "Stopped"
        assert panel.status_history[-1] == "Stopped"

    def test_error_event_terminates_with_error(self):
        panel = DummyChatbotPanel()

        def worker(q):
            q.put((StreamQueueKind.ERROR, Exception("network crash")))

        _drive_unified_drain(panel, worker, "web")
        assert send_outcome_terminal_display(panel) == "Error"
        assert panel.status_history[-1] == "Error"
        assert any("Research Chat error:" in r and "network crash" in r for r in panel.responses)

    def test_drain_error_then_chunk_ignored(self):
        panel = DummyChatbotPanel()

        def drain_error_then_chunk(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            on_error(Exception("network crash"))
            apply_chunk("late chunk", False)
            outcome.done = True

        q = StreamQueue()
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=drain_error_then_chunk):
                panel._run_unified_worker_drain_loop(q, lambda: None, "web")

        assert send_outcome_terminal_display(panel) == "Error"
        assert "late chunk" not in panel.responses
        assert sum(1 for r in panel.responses if "Research Chat error:" in r and "network crash" in r) == 1

    def test_chunk_after_stop_ignored(self):
        panel = DummyChatbotPanel()

        def drain_stopped_then_chunk(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            on_stopped()
            # Late chunk arrives after stop
            apply_chunk("late chunk", False)
            outcome.done = True

        q = StreamQueue()
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=drain_stopped_then_chunk):
                panel._run_unified_worker_drain_loop(q, lambda: None, "agent")

        assert "late chunk" not in panel.responses

    def test_error_after_stop_ignored(self):
        panel = DummyChatbotPanel()

        def drain_stopped_then_error(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            on_stopped()
            # Late error arrives after stop
            on_error(Exception("late error"))
            outcome.done = True

        q = StreamQueue()
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=drain_stopped_then_error):
                panel._run_unified_worker_drain_loop(q, lambda: None, "web")

        assert send_outcome_terminal_display(panel) == "Stopped"
        assert not any("Research Chat error" in r for r in panel.responses)

    def test_stop_after_done_is_noop(self):
        panel = DummyChatbotPanel()

        def drain_done_then_stop(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            on_stream_done((StreamQueueKind.STREAM_DONE, {}))
            # Late stop arrives after done
            on_stopped()
            outcome.done = True

        q = StreamQueue()
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=drain_done_then_stop):
                panel._run_unified_worker_drain_loop(q, lambda: None, "web")

        assert send_outcome_terminal_display(panel) == "Ready"

    def test_error_after_done_is_noop(self):
        panel = DummyChatbotPanel()

        def drain_done_then_error(drain_q, toolkit, outcome, apply_chunk, on_stream_done, on_stopped, on_error, on_status_fn=None, cancel=None, **kwargs):
            on_stream_done((StreamQueueKind.STREAM_DONE, {}))
            # Late error arrives after done
            on_error(Exception("late error"))
            outcome.done = True

        q = StreamQueue()
        with patch("plugin.framework.async_stream.run_in_background", side_effect=lambda f, **kw: f()):
            with patch("plugin.framework.async_stream.run_stream_drain_loop", side_effect=drain_done_then_error):
                panel._run_unified_worker_drain_loop(q, lambda: None, "web")

        assert send_outcome_terminal_display(panel) == "Ready"
        assert not any("Research Chat error" in r for r in panel.responses)

    def test_append_keeps_thinking_flag(self):
        panel = DummyChatbotPanel()

        def worker(q):
            q.put((StreamQueueKind.THINKING, "thinking chunk"))
            q.put((StreamQueueKind.CHUNK, "answer chunk"))
            q.put((StreamQueueKind.STREAM_DONE, {}))

        _drive_unified_drain(panel, worker, "web")
        assert "thinking chunk" in panel.responses
        assert "answer chunk" in panel.responses
        idx_thinking = panel.responses.index("thinking chunk")
        idx_answer = panel.responses.index("answer chunk")
        assert panel.thinking_flags[idx_thinking] is True
        assert panel.thinking_flags[idx_answer] is False


def test_web_mode_passes_no_approval_when_prompt_off():
    panel = DummyChatbotPanel()
    panel.session.messages = []
    _arm_spawn_scope(panel)
    seen = {}

    def execute(_name, tctx, bypass_thread_guard=False, **_kwargs):
        seen["approval_callback"] = tctx.approval_callback
        return {"status": "ok", "result": "done"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        worker_fn()

    with _patch_web_research(panel, mock_registry, run_worker=run_worker):
        panel._execute_web_research_effect("query", MagicMock())
    assert seen["approval_callback"] is None


def test_web_mode_approval_on_aborted_turn_does_not_wait():
    panel = DummyChatbotPanel()
    panel.session.messages = []
    scope = _arm_spawn_scope(panel)
    result: list[object] = []
    alive: list[bool] = []

    def execute(_name, tctx, bypass_thread_guard=False, **_kwargs):
        abort_turn(panel)
        thread = threading.Thread(target=lambda: result.append(tctx.approval_callback("q", "web_search", {})))
        thread.start()
        try:
            thread.join(timeout=2)
            alive.append(thread.is_alive())
        finally:
            scope.cancel()
            thread.join(timeout=5)
        return {"status": "ok", "result": "done"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        worker_fn()

    with _patch_web_research(panel, mock_registry, config=True, run_worker=run_worker):
        panel._execute_web_research_effect("query", MagicMock())

    assert alive == [False]
    assert result == [(False, None)]


def test_finished_mode_null_result_uses_finish_message():
    panel = DummyChatbotPanel()
    mock_registry = MagicMock()
    mock_registry.execute.return_value = {"status": "finished", "result": None, "spec_saved": False}
    mock_registry.services = MagicMock()

    with _patch_web_research(panel, mock_registry):
        panel._execute_web_research_effect("query", MagicMock(), mode=CHAT_MODE_BRAINSTORMING)

    content = panel.session.add_assistant_message.call_args.kwargs["content"]
    assert "Brainstorming complete." in content
    assert "None" not in content


def test_web_research_history_uses_turn_session_after_session_swap():
    panel = DummyChatbotPanel()
    turn_session = _RecordingSession()
    turn_session.messages.append({"role": "user", "content": "from turn session"})
    swapped_session = _RecordingSession()
    swapped_session.messages.append({"role": "user", "content": "from swapped session"})
    panel.session = turn_session

    def swap_on_status(_msg):
        panel.session = swapped_session

    panel._set_status = swap_on_status
    seen: dict[str, str] = {}

    def execute(_name, _tctx, bypass_thread_guard=False, **kwargs):
        seen["history_text"] = kwargs.get("history_text", "")
        return {"status": "ok", "result": "done"}

    mock_registry = MagicMock()
    mock_registry.execute.side_effect = execute
    mock_registry.services = MagicMock()

    def run_worker(_q, worker_fn, *_args, **_kwargs):
        worker_fn()

    with _patch_web_research(panel, mock_registry, run_worker=run_worker):
        panel._run_specialized("current query", MagicMock(), mode="")

    assert "from turn session" in seen["history_text"]
    assert "from swapped session" not in seen["history_text"]


def test_send_handlers_translate_status_and_notice_strings(monkeypatch):
    from plugin.chatbot.send_handlers import _fail_handler

    monkeypatch.setattr("plugin.chatbot.send_handlers._", lambda s: f"T:{s}")
    panel = DummyChatbotPanel()
    panel._execute_direct_image_effect = MagicMock()
    panel._execute_agent_backend_effect = MagicMock()
    panel._execute_web_research_effect = MagicMock()

    panel._do_send_direct_image("draw a cat", MagicMock())
    panel._do_send_via_agent_backend("hello", MagicMock(), "writer")
    panel._run_specialized("topic", MagicMock(), mode="web_research")
    _fail_handler(panel, "web", RuntimeError("boom"))

    assert "\nT:[Using image model (direct).]\n" in panel.responses
    assert "T:AI: Creating image...\n" in panel.responses
    assert "\nT:[Using external agent backend.]\n" in panel.responses
    assert "T:Creating image..." in panel.status_history
    assert "T:Starting agent..." in panel.status_history
    assert "T:Starting research..." in panel.status_history
    assert panel.status_history[-1] == "T:Error"

    ready_panel = DummyChatbotPanel()
    _drive_unified_drain(ready_panel, lambda q: q.put((StreamQueueKind.STREAM_DONE, {})), "web")
    assert ready_panel.status_history[-1] == "T:Ready"

    stopped_panel = DummyChatbotPanel()
    _drive_unified_drain(stopped_panel, lambda q: q.put((StreamQueueKind.STOPPED, None)), "web")
    assert stopped_panel.status_history[-1] == "T:Stopped"


def test_ok_mode_null_result_does_not_print_none():
    panel = DummyChatbotPanel()
    panel.session = MagicMock()
    mock_registry = _make_tool_registry({"status": "ok", "result": None})

    _run_specialized_with(mock_registry, mode="web_research", query="What is X?", panel=panel)

    panel.session.add_assistant_message.assert_not_called()
    assert "None" not in "".join(panel.responses)


def test_send_handlers_mark_untitled_doc_modified_except_librarian():
    from plugin.chatbot.chat_sidebar_mode import LIBRARIAN_HISTORY_SESSION_ID

    def _untitled_doc():
        doc = MagicMock()
        doc.getURL.return_value = ""
        doc.isModified.return_value = False
        return doc

    # Direct image send marks an untitled doc modified.
    panel = DummyChatbotPanel()
    panel.session = MagicMock(session_id="doc-1")
    panel._execute_direct_image_effect = MagicMock()
    img_doc = _untitled_doc()
    panel._do_send_direct_image("draw a cat", img_doc)
    img_doc.setModified.assert_called_once_with(True)

    # External agent backend marks an untitled doc modified once the user row is stored.
    panel = DummyChatbotPanel()
    panel.session = MagicMock(session_id="doc-2")
    panel._run_unified_worker_drain_loop = MagicMock()
    adapter = MagicMock()
    adapter.is_available.return_value = True
    agent_doc = _untitled_doc()
    with (
        patch("plugin.chatbot.send_handlers.get_backend", return_value=adapter),
        patch("plugin.chatbot.send_handlers.get_config", return_value="codex"),
    ):
        panel._execute_agent_backend_effect("hello", agent_doc, "writer")
    agent_doc.setModified.assert_called_once_with(True)

    # Document-scoped specialized mode marks an untitled doc modified.
    panel = DummyChatbotPanel()
    panel.session = MagicMock(session_id="doc-3_web")
    panel._execute_web_research_effect = MagicMock()
    web_doc = _untitled_doc()
    panel._run_specialized("topic", web_doc, mode="web_research")
    web_doc.setModified.assert_called_once_with(True)

    # Profile-global Librarian mode must leave an untitled doc unmodified.
    panel = DummyChatbotPanel()
    panel.session = MagicMock(session_id=LIBRARIAN_HISTORY_SESSION_ID)
    panel._librarian_suggested_user_name_fetched = True
    panel._execute_web_research_effect = MagicMock()
    lib_doc = _untitled_doc()
    panel._run_specialized("about me", lib_doc, mode="librarian")
    lib_doc.setModified.assert_not_called()
