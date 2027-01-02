import json
import queue
import threading
from unittest.mock import MagicMock, Mock, patch

import pytest

from plugin.chatbot.chat_session import ChatSession
from plugin.chatbot.tool_loop_actions import (  # noqa: E402
    ToolLoopEffectInterpreter,
    TurnController,
    assign_send_outcome,
    build_tool_execute_fn,
    current_turn,
    inline_approval_callback,
    is_web_research_call,
    send_outcome_terminal_display,
    show_inline_approval,
)
from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL  # noqa: E402
from plugin.chatbot.tool_loop_state import (  # noqa: E402
    AddMessageEffect,
    MessageRole,
    SpawnToolWorkerEffect,
    ToolLoopUIEffect,
    UIEffectKind,
    UpdateDocumentContextEffect,
)
from plugin.framework.stream_batch import StreamQueueKind  # noqa: E402
from plugin.framework.send_cancellation import SendCancellation  # noqa: E402
from plugin.tests.testing_utils import DisposedException


class FakeSession:
    def __init__(self):
        self.messages = []
        self.assistant_messages = []
        self.tool_results = []
        self.system_context = None
        self.refresh_calls = []

    def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None):
        self.assistant_messages.append(
            {
                "content": content,
                "tool_calls": tool_calls,
                "reasoning_replay": reasoning_replay,
            }
        )

    def add_tool_result(self, call_id, content):
        self.tool_results.append((call_id, content))

    def set_system_context(self, base_prompt, doc_text=""):
        self.system_context = (base_prompt, doc_text)

    def refresh_document_context(self, model, ctx, selection=None):
        self.refresh_calls.append((model, ctx, selection))
        self.set_system_context("base prompt", "fresh doc")


class FakeHost:
    def __init__(self):
        self._tool_calling = self  # fake host plays the composed ToolCallingMixin role
        self.ctx = MagicMock()
        self.session = FakeSession()
        self.image_model_selector = None
        self.audio_wav_path = None
        self._orphan_send_outcome = None
        self.status_control = None
        self.cached_uno_services = None
        self.appended = []
        self.statuses = []
        self.refreshed_tools = 0
        self.spawned_llm = []
        self.document = Mock()
        self._send_cancellation = SendCancellation()
        from plugin.chatbot.tool_loop_actions import begin_send_turn

        turn = begin_send_turn(self)
        turn.model = Mock(name="doc")
        turn.queue = queue.Queue()
        turn.active_client = Mock()
        turn.active_max_tokens = 100
        turn.active_tools = [{"function": {"name": "tool"}}]
        turn.active_execute_tool_fn = Mock(return_value='{"status": "ok"}')
        turn.active_query_text = "question"

    @property
    def _active_client(self):
        turn = current_turn(self)
        return turn.active_client if turn else None

    @_active_client.setter
    def _active_client(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.active_client = value

    @property
    def _active_max_tokens(self):
        turn = current_turn(self)
        return turn.active_max_tokens if turn else 0

    @_active_max_tokens.setter
    def _active_max_tokens(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.active_max_tokens = value

    @property
    def _active_tools(self):
        turn = current_turn(self)
        return turn.active_tools if turn else None

    @_active_tools.setter
    def _active_tools(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.active_tools = value

    @property
    def _active_execute_tool_fn(self):
        turn = current_turn(self)
        return turn.active_execute_tool_fn if turn else None

    @_active_execute_tool_fn.setter
    def _active_execute_tool_fn(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.active_execute_tool_fn = value

    @property
    def _active_query_text(self):
        turn = current_turn(self)
        return turn.active_query_text if turn else None

    @_active_query_text.setter
    def _active_query_text(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.active_query_text = value


    @property
    def _active_q(self):
        turn = current_turn(self)
        return None if turn is None else turn.queue

    @_active_q.setter
    def _active_q(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.queue = value

    @property
    def _active_model(self):
        turn = current_turn(self)
        return None if turn is None else turn.model

    @_active_model.setter
    def _active_model(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.model = value

    @property
    def _active_batched_q(self):
        turn = current_turn(self)
        return None if turn is None else turn.batcher

    @_active_batched_q.setter
    def _active_batched_q(self, value):
        turn = current_turn(self)
        if turn is not None:
            turn.batcher = value

    def _append_response(self, text, is_thinking=False, role="assistant"):
        self.appended.append((text, is_thinking, role))

    def _set_status(self, text):
        self.statuses.append(text)

    def get_document_model(self):
        return self.document

    def refresh_active_tools_for_session(self):
        self.refreshed_tools += 1

    def spawn_llm_worker(self, q, client, max_tokens, tools, round_num):
        self.spawned_llm.append((q, client, max_tokens, tools, round_num))

    def spawn_final_stream(self, q, client, max_tokens):
        del q, client, max_tokens


def test_interpreter_dispatches_core_outcomes():
    from plugin.chatbot.tool_loop_state import (
        ExitLoopEffect,
        SpawnLLMWorkerEffect,
        TriggerNextToolEffect,
    )

    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(ExitLoopEffect()) is True
    assert interpreter.execute(ToolLoopUIEffect(kind=UIEffectKind.STATUS, outcome="ready")) is False
    assert current_turn(host).outcome == "ready"

    assert interpreter.execute(TriggerNextToolEffect()) is False
    assert host._active_q.get_nowait() == (StreamQueueKind.NEXT_TOOL,)

    assert interpreter.execute(UpdateDocumentContextEffect()) is False
    assert host.session.system_context == ("base prompt", "fresh doc")

    assert interpreter.execute(SpawnLLMWorkerEffect(round_num=3)) is False
    assert host.refreshed_tools == 1
    assert len(host.spawned_llm) == 1


def test_update_document_context_effect_stops_when_document_is_gone():
    host = FakeHost()
    host.document = None
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(UpdateDocumentContextEffect()) is True
    assert host.appended[-1][0] == "\n[Document closed or unavailable.]\n"
    assert send_outcome_terminal_display(host) == "Error"
    assert host.statuses[-1] == "Error"
    assert host.session.refresh_calls == []


def test_update_document_context_effect_reports_error_on_unexpected_refresh_failure():
    host = FakeHost()

    def failing_refresh(model, ctx, selection=None):
        raise ValueError("Corrupt section tree")

    host.session.refresh_document_context = failing_refresh
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(UpdateDocumentContextEffect()) is True
    assert host.appended[-1][0] == "\n[Error reading document: Corrupt section tree]\n"
    assert send_outcome_terminal_display(host) == "Error"
    assert host.statuses[-1] == "Error"


def test_sync_tool_disposed_document_queues_error_not_tool_done():
    host = FakeHost()
    host._active_execute_tool_fn.side_effect = DisposedException("document closed")
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_1",
            func_name="apply_content",
            func_args_str="{}",
            func_args={},
            is_async=False,
        )
    )
    item = host._active_q.get(timeout=2)
    assert item[0] == StreamQueueKind.ERROR
    assert host._active_q.empty()


def test_web_research_approval_setup_failure_does_not_run_search():
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", side_effect=RuntimeError("config")):
            out = execute_fn("web_research", {"query": "paris"}, MagicMock(), MagicMock())
    finally:
        _restore_main(old_main)
    registry.execute.assert_not_called()
    assert "WEB_RESEARCH_APPROVAL_UNAVAILABLE" in out


def test_web_research_approval_missing_queue_does_not_run_search():
    host = FakeHost()
    host._active_q = None
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=True):
            execute_fn("web_research", {"query": "paris"}, MagicMock(), MagicMock())
            called_ctx = registry.execute.call_args[0][1]
            approval_result = called_ctx.approval_callback("query", "web_research", {})
            assert approval_result == (False, None)
    finally:
        _restore_main(old_main)


def test_mcp_domain_gets_the_approval_step_without_web_research_prompting():
    """mcp domain decides from server trust and readOnlyHint, so it needs the callback even when web research prompting is off."""
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False):
            execute_fn(DELEGATE_SUBAGENT_TOOL, {"domain": "mcp", "task": "x"}, MagicMock(), MagicMock())
            called_ctx = registry.execute.call_args[0][1]
    finally:
        _restore_main(old_main)
    assert called_ctx.approval_callback is not None
    assert called_ctx.chat_append_callback is not None


def test_web_research_asks_after_mcp_delegation_in_same_turn():
    from plugin.chatbot.tool_loop_actions import TurnController
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    host = FakeHost()
    turn = TurnController(session=MagicMock())
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False):
            execute_fn(DELEGATE_SUBAGENT_TOOL, {"domain": "mcp", "task": "x"}, MagicMock(), MagicMock(), captured_turn=turn)
            execute_fn("web_research", {"query": "test"}, MagicMock(), MagicMock(), captured_turn=turn)
            web_ctx = registry.execute.call_args[0][1]
    finally:
        _restore_main(old_main)
    assert web_ctx.approval_callback is not None


def test_mcp_taint_does_not_carry_to_next_turn():
    from plugin.chatbot.tool_loop_actions import TurnController
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    host = FakeHost()
    turn1 = TurnController(session=MagicMock())
    turn2 = TurnController(session=MagicMock())
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False):
            execute_fn(DELEGATE_SUBAGENT_TOOL, {"domain": "mcp", "task": "x"}, MagicMock(), MagicMock(), captured_turn=turn1)
            execute_fn("web_research", {"query": "test"}, MagicMock(), MagicMock(), captured_turn=turn2)
            web_ctx = registry.execute.call_args[0][1]
    finally:
        _restore_main(old_main)
    assert web_ctx.approval_callback is None


def test_other_delegations_do_not_taint_web_research():
    from plugin.chatbot.tool_loop_actions import TurnController
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    host = FakeHost()
    turn = TurnController(session=MagicMock())
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False):
            execute_fn(DELEGATE_SUBAGENT_TOOL, {"domain": "tables", "task": "x"}, MagicMock(), MagicMock(), captured_turn=turn)
            execute_fn("web_research", {"query": "test"}, MagicMock(), MagicMock(), captured_turn=turn)
            web_ctx = registry.execute.call_args[0][1]
    finally:
        _restore_main(old_main)
    assert web_ctx.approval_callback is None


def test_execute_fn_reraises_disposed_document():
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    registry.execute.side_effect = DisposedException("gone")
    try:
        with pytest.raises(DisposedException):
            execute_fn("apply_content", {"content": "hi"}, MagicMock(), MagicMock())
    finally:
        _restore_main(old_main)


def test_spawn_tool_worker_effect_runs_sync_tool_and_enqueues_result():
    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)

    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_1",
            func_name="apply_content",
            func_args_str='{"content": "hi"}',
            func_args={"content": "hi"},
            is_async=False,
        )
    )

    item = host._active_q.get(timeout=2)
    host._active_execute_tool_fn.assert_called_once()
    assert host._active_execute_tool_fn.call_args.args == ("apply_content", {"content": "hi"}, host._active_model, host.ctx)
    kwargs = host._active_execute_tool_fn.call_args.kwargs
    assert kwargs["send_cancellation"].is_cancelled() is False
    assert "captured_q" not in kwargs
    assert "captured_call_id" not in kwargs

    assert kwargs["captured_turn"] is current_turn(host)
    assert item == (StreamQueueKind.TOOL_DONE, "call_1", "apply_content", '{"content": "hi"}', '{"status": "ok"}')
    # Every tool call gets a status callback that posts STATUS on the captured turn.
    kwargs["status_callback"]("working")
    assert host._active_q.get(timeout=2) == (StreamQueueKind.STATUS, "working")


def test_spawn_tool_worker_cut_off_skips_tool_and_queues_error():
    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)

    result = interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_cut",
            func_name="apply_content",
            func_args_str='{"target": "full_document", "content": "Clause 1',
            func_args={"target": "full_document", "content": "Clause 1"},
            is_async=False,
            cut_off=True,
        )
    )

    assert result is False
    host._active_execute_tool_fn.assert_not_called()
    item = host._active_q.get(timeout=2)
    assert item[0] == StreamQueueKind.TOOL_DONE
    assert item[1] == "call_cut"
    assert item[2] == "apply_content"
    assert item[3] == '{"target": "full_document", "content": "Clause 1'
    payload = json.loads(item[4])
    assert payload["status"] == "error"
    assert payload["code"] == "TOOL_CALL_CUT_OFF"
    assert host._active_q.empty()


def _install_fake_main_registry():
    """Avoid importing plugin.main (UNO-heavy). execute_fn does a local get_tools import."""
    registry = MagicMock()
    registry.execute.return_value = {"status": "ok"}
    patcher = patch("plugin.app.get_tools", MagicMock(return_value=registry))
    patcher.start()
    return registry, patcher


def _restore_main(patcher):
    if patcher is not None:
        patcher.stop()


def test_sync_tool_returns_before_the_tool_finishes():
    """The drain caller must get back while a sync tool is still running.

    Stop is delivered by pump_ui_idle on that thread. An inline tool held
    the drain until the call returned.
    """
    host = FakeHost()
    started = threading.Event()
    release = threading.Event()

    def execute_tool(*args, **kwargs):
        started.set()
        assert release.wait(timeout=2)
        return '{"status": "ok"}'

    host._active_execute_tool_fn = execute_tool
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_1",
            func_name="apply_content",
            func_args_str="{}",
            func_args={},
            is_async=False,
        )
    )
    assert started.wait(timeout=2)
    release.set()
    item = host._active_q.get(timeout=2)
    assert item[0] == StreamQueueKind.TOOL_DONE


@pytest.mark.parametrize(
    "is_async",
    [
        pytest.param(False, id="test_sync_tool_stop_before_body_does_not_run_the_tool"),
        pytest.param(True, id="test_async_tool_stop_before_body_does_not_run_the_tool"),
    ],
)
def test_sync_tool_stop_before_body_does_not_run_the_tool(is_async):
    host = FakeHost()
    cancelled = SendCancellation()
    cancelled.cancel()
    host._send_cancellation = cancelled
    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="call_1",
                func_name="apply_content",
                func_args_str="{}",
                func_args={},
                is_async=is_async,
            )
        )
    started[0]()
    host._active_execute_tool_fn.assert_not_called()
    assert host._active_q.get_nowait()[0] == StreamQueueKind.STOPPED

def test_execute_fn_reraises_document_disposed_payload():
    """execute_safe reports disposal as a dict. Chat must not treat that as a normal result."""
    from plugin.framework.errors import DocumentDisposedError

    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    registry.execute.return_value = {
        "status": "error",
        "code": "DOCUMENT_DISPOSED",
        "message": "Document was closed or disposed by LibreOffice",
    }
    try:
        with pytest.raises(DocumentDisposedError):
            execute_fn("apply_content", {}, MagicMock(), MagicMock())
    finally:
        _restore_main(old_main)
    registry.execute.assert_called_once()


def test_sync_document_disposed_dict_queues_error():
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    host._active_execute_tool_fn = execute_fn
    registry, old_main = _install_fake_main_registry()
    registry.execute.return_value = {
        "status": "error",
        "code": "DOCUMENT_DISPOSED",
        "message": "Document was closed or disposed by LibreOffice",
    }
    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    try:
        with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
            interpreter.execute(
                SpawnToolWorkerEffect(
                    call_id="call_1",
                    func_name="apply_content",
                    func_args_str="{}",
                    func_args={},
                    is_async=False,
                )
            )
        started[0]()
    finally:
        _restore_main(old_main)
    assert host._active_q.get_nowait()[0] == StreamQueueKind.ERROR


@pytest.mark.parametrize("doc_type_str", ["draw", "impress"])
def test_execute_fn_marshals_draw_active_page_index(doc_type_str):
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, doc_type_str)
    doc = MagicMock()
    registry, old_main = _install_fake_main_registry()
    try:
        with (
            patch("plugin.draw.bridge.DrawBridge") as mock_bridge_cls,
            patch("plugin.framework.queue_executor.main.call") as mock_marshal,
        ):
            mock_bridge_cls.return_value.get_active_page_index.return_value = 2
            mock_marshal.side_effect = lambda fn, *args, **kwargs: fn(*args, **kwargs)
            execute_fn(
                "delegate_to_subagent",
                {"domain": "shapes", "task": "x"},
                doc,
                host.ctx,
            )
        mock_marshal.assert_called_once()
        tctx = registry.execute.call_args[0][1]
        assert tctx.active_page_index == 2
    finally:
        _restore_main(old_main)


def test_execute_fn_skips_draw_bridge_for_writer():
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        with patch("plugin.framework.queue_executor.main.call") as mock_marshal:
            execute_fn("web_search", {"query": "x"}, MagicMock(), host.ctx)
        mock_marshal.assert_not_called()
        tctx = registry.execute.call_args[0][1]
        assert tctx.active_page_index is None
    finally:
        _restore_main(old_main)


@pytest.mark.parametrize("bypass", [True, 1, "yes"])
def test_execute_fn_json_bypass_thread_guard_cannot_skip_marshal(bypass):
    """A tool-call dict cannot turn off the main-thread guard.

    Tool-call JSON spread into ``execute`` must not supply ``bypass_thread_guard``.
    That keyword is keyword-only; a truthy JSON value would skip ``execute_safe``
    and run the tool body on the current worker.
    """
    import json

    from plugin.framework.tool import ToolRegistry

    calls: list[str] = []
    seen: list[dict] = []

    class Probe:
        name = "sync_probe"
        description = "x"
        parameters = {"type": "object", "properties": {"note": {"type": "string"}}}
        uno_services = None
        doc_types = None
        fills_schema_defaults = True
        timeout = None

        def get_parameters(self, doc_type=None):
            return self.parameters

        def get_description(self, doc_type=None):
            return self.description

        def validate(self, arguments, *, doc_type=None, caller=None):
            return True, None

        def is_async(self):
            return False

        def execute(self, ctx, **kwargs):
            calls.append("execute")
            seen.append(dict(kwargs))
            return {"status": "ok"}

        def execute_safe(self, ctx, **kwargs):
            calls.append("execute_safe")
            seen.append(dict(kwargs))
            return {"status": "ok", "note": kwargs.get("note")}

    class RecordingRegistry(ToolRegistry):
        def __init__(self, services):
            super().__init__(services)
            self.seen = None

        def execute(self, tool_name, ctx, *, bypass_thread_guard=False, **kwargs):
            self.seen = (bypass_thread_guard, dict(kwargs))
            return super().execute(tool_name, ctx, bypass_thread_guard=bypass_thread_guard, **kwargs)

    reg = RecordingRegistry(MagicMock())
    reg.register(Probe())  # type: ignore[arg-type]
    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    args = {"bypass_thread_guard": bypass, "note": "keep"}
    box: dict = {}

    def fake_marshal(fn):
        box["marshalled"] = True
        return fn()

    def worker():
        box["out"] = execute_fn("sync_probe", args, None, MagicMock())

    with patch("plugin.app.get_tools", lambda: reg):
        with patch("plugin.framework.queue_executor.main.call", side_effect=fake_marshal):
            thread = threading.Thread(target=worker, name="tool-sync-probe")
            thread.start()
            thread.join()

    assert args == {"bypass_thread_guard": bypass, "note": "keep"}
    assert reg.seen == (False, {"note": "keep"})
    assert box.get("marshalled") is True
    assert calls == ["execute_safe"]
    assert seen == [{"note": "keep"}]
    assert json.loads(box["out"]) == {"status": "ok", "note": "keep"}


def test_clear_or_second_send_does_not_apply_chunks_onto_the_first_turn():
    """A new send aborts the first turn. Late puts and a clear do not land on it."""

    from plugin.chatbot.chat_session import fold_transcript_chunk
    from plugin.chatbot.tool_loop_actions import (
        abort_turn,
        begin_send_turn,
        persist_assistant_on_turn,
        put_for_turn,
    )

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "system", "content": "s"}]

        def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None) -> None:
            self.messages.append({"role": "assistant", "content": content or ""})

    class Host:
        def __init__(self) -> None:
            self.session = Session()
            self._orphan_send_outcome = None

    host = Host()
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    assert put_for_turn(turn, (StreamQueueKind.CHUNK, "Hello"))
    assert first_q.get_nowait() == (StreamQueueKind.CHUNK, "Hello")
    fold_transcript_chunk(host.session, "Hello", "assistant")
    assert turn.open_text() == "Hello"

    turn2 = begin_send_turn(host)
    assert host._turn is turn2
    assert not turn.alive
    assert turn2.alive
    assert put_for_turn(turn, (StreamQueueKind.CHUNK, " late")) is False
    assert put_for_turn(turn, (StreamQueueKind.STATUS, "late-status")) is False
    assert first_q.empty()
    assert turn.open_text() == "Hello"

    abort_turn(host)
    host.session.messages = []
    persist_assistant_on_turn(host, content="after-clear")
    assert host.session.messages == []
    assert put_for_turn(turn2, (StreamQueueKind.CHUNK, " after-clear")) is False


class _TurnSession:
    def __init__(self, messages=None) -> None:
        self.messages: list[dict] = list(messages) if messages is not None else []

    def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None) -> None:
        if self.messages and self.messages[-1].get("_open_transcript"):
            self.messages.pop()
        msg: dict = {"role": "assistant", "content": content or ""}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        self.messages.append(msg)

    def add_tool_result(self, call_id, content) -> None:
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": content})


_DEFAULT_SESSION = object()


class _TurnHost:
    def __init__(self, messages=None, session=_DEFAULT_SESSION) -> None:
        self.session = _TurnSession(messages) if session is _DEFAULT_SESSION else session
        self._turn = None
        self._orphan_send_outcome = None


def test_turn_take_open_text_folds_stripper_tail():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = _TurnHost()
    turn = begin_send_turn(host)
    shown = turn.stripper.feed("Hello <b")
    assert shown == "Hello "
    assert turn.fold_chunk(host, shown)
    assert turn.take_open_text(host) == "Hello <b"
    assert turn.stripper is None


def test_abort_discards_a_late_write():
    """After abort, enqueue is a no-op and a write against a replaced list does not land."""

    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn, persist_assistant_on_turn, put_for_turn

    host = _TurnHost([{"role": "user", "content": "q"}])
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    abort_turn(host)
    assert put_for_turn(turn, (StreamQueueKind.CHUNK, "late")) is False
    assert first_q.empty()
    host.session.messages = []
    persist_assistant_on_turn(host, content="late-row")
    assert host.session.messages == []


def test_second_send_replaces_the_turn():
    """The previous turn cannot enqueue or append once a new send owns the host."""

    from plugin.chatbot.tool_loop_actions import begin_send_turn, persist_assistant_on_turn, put_for_turn

    host = _TurnHost([{"role": "user", "content": "q"}])
    first = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    first.queue = first_q
    second = begin_send_turn(host)
    second_q: queue.Queue = queue.Queue()
    second.queue = second_q
    assert host._turn is second
    assert not first.alive
    assert put_for_turn(first, (StreamQueueKind.CHUNK, "stale")) is False
    assert first_q.empty()
    assert first.can_write(host) is False
    first.close_stopped(host)
    assert len(host.session.messages) == 1
    assert all(message.get("content") != "from-first" for message in host.session.messages)
    persist_assistant_on_turn(host, content="from-second")
    assert any(message.get("content") == "from-second" for message in host.session.messages)


def test_stop_closes_a_pending_tool_call():
    """Stop keeps the assistant row and adds one cancelled tool row. It does not strip tool_calls."""
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    call_done = {"id": "call_done", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    call_open = {"id": "call_open", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}

    host = _TurnHost(
        [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "I will look that up.",
                "tool_calls": [call_done, call_open],
            },
            {"role": "tool", "tool_call_id": "call_done", "content": "found"},
            {"role": "assistant", "content": "Still working", "_open_transcript": True},
        ]
    )
    turn = begin_send_turn(host)
    abort_turn(host)
    turn.close_stopped(host, None)
    assistant = next(message for message in host.session.messages if message.get("tool_calls"))
    assert assistant["tool_calls"] == [call_done, call_open]
    assert assistant["content"] == "I will look that up."
    cancelled = [
        message
        for message in host.session.messages
        if message.get("role") == "tool" and message.get("tool_call_id") == "call_open"
    ]
    assert len(cancelled) == 1
    assert "may have completed" in cancelled[0]["content"]
    assert any(
        message.get("role") == "assistant" and "[Stopped by user]" in str(message.get("content") or "")
        for message in host.session.messages
    )
    assert any(message.get("content") == "Still working" for message in host.session.messages)


def test_stop_keeps_open_row_instead_of_no_response():
    """Stop aborts the turn and stores the open row, not a placeholder."""
    from plugin.chatbot.chat_session import fold_transcript_chunk
    from plugin.chatbot.tool_loop_actions import (
        abort_turn,
        begin_send_turn,
    )

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "system", "content": "s"}]

        def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None) -> None:
            self.messages.append({"role": "assistant", "content": content or ""})

    class Host:
        def __init__(self) -> None:
            self.session = Session()
            self._orphan_send_outcome = None

    host = Host()
    turn = begin_send_turn(host)
    fold_transcript_chunk(host.session, "Hello", "assistant")
    abort_turn(host)
    assert host._turn is turn
    turn.close_stopped(host, "No response.")
    contents = [message.get("content") for message in host.session.messages]
    assert "Hello" in contents
    assert any(isinstance(content, str) and "[Stopped by user]" in content for content in contents)
    assert turn.put((StreamQueueKind.CHUNK, " more")) is False


def _capture_background(started: list):
    def capture(func, *args, **kwargs):
        started.append(func)
        return Mock()

    return capture


def test_new_send_drops_the_in_flight_tool_result():
    """A tool that finishes after the next send must not enqueue anywhere."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    host._active_execute_tool_fn = Mock(return_value='{"status": "ok"}')
    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="call_old",
                func_name="web_research",
                func_args_str="{}",
                func_args={"query": "x"},
                is_async=True,
            )
        )
    second = begin_send_turn(host)
    second_q: queue.Queue = queue.Queue()
    second.queue = second_q
    started[0]()
    assert first_q.empty()
    assert second_q.empty()


def test_async_tool_uses_fn_and_model_captured_at_spawn():
    """A later send must not retarget a tool that already started."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    host._active_q = first_q
    old_model = Mock(name="old-model")
    old_fn = Mock(return_value='{"status": "ok"}')
    host._active_model = old_model
    host._active_execute_tool_fn = old_fn
    spawn_scope = SendCancellation()
    host._send_cancellation = spawn_scope

    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="call_old",
                func_name="web_research",
                func_args_str="{}",
                func_args={"query": "x"},
                is_async=True,
            )
        )
    host._active_model = Mock(name="new-model")
    host._active_execute_tool_fn = Mock(return_value='{"status": "new"}')
    later_scope = SendCancellation()
    later_scope.cancel()
    host._send_cancellation = later_scope

    started[0]()
    old_fn.assert_called_once()
    assert host._active_execute_tool_fn.call_count == 0
    assert old_fn.call_args.args[2] is old_model
    assert old_fn.call_args.kwargs["send_cancellation"] is spawn_scope
    assert old_fn.call_args.kwargs["captured_turn"] is turn
    assert "captured_q" not in old_fn.call_args.kwargs
    assert "captured_call_id" not in old_fn.call_args.kwargs
    host._active_execute_tool_fn.assert_not_called()

def test_async_tool_aborted_before_run_drops_execution():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    host._active_q = first_q
    old_model = Mock(name="old-model")
    old_fn = Mock(return_value='{"status": "ok"}')
    host._active_model = old_model
    host._active_execute_tool_fn = old_fn
    spawn_scope = SendCancellation()
    host._send_cancellation = spawn_scope
    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="call_old",
                func_name="web_research",
                func_args_str="{}",
                func_args={"query": "x"},
                is_async=True,
            )
        )

    # New send happens BEFORE the worker starts
    second = begin_send_turn(host)
    second_q: queue.Queue = queue.Queue()
    second.queue = second_q
    host._active_q = second_q

    started[0]()

    assert old_fn.call_count == 0
    assert first_q.empty()
    assert second_q.empty()


def test_subagent_append_and_approval_use_the_captured_queue():
    """A new send drops chat lines and approval from the turn that spawned them."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    turn = begin_send_turn(host)
    first_q: queue.Queue = queue.Queue()
    turn.queue = first_q
    host._active_q = first_q
    old_model = Mock(name="old-doc")
    host._active_model = old_model

    spawn_scope = SendCancellation()
    host._send_cancellation = spawn_scope
    host._active_execute_tool_fn = build_tool_execute_fn(host, "writer")
    started: list = []
    registry, old_main = _install_fake_main_registry()
    seen: dict = {}

    def registry_execute(name, ctx, **kwargs):
        seen["doc"] = ctx.doc
        seen["cancel"] = ctx.send_cancellation

        # Simulate a new send happening mid-run
        from plugin.chatbot.tool_loop_actions import begin_send_turn
        host._active_model = Mock(name="new-doc")
        host._active_q = queue.Queue()
        begin_send_turn(host)

        if ctx.chat_append_callback:
            ctx.chat_append_callback("research line" if name == "web_research" else "opened doc")
        if ctx.approval_callback:
            seen["approval"] = ctx.approval_callback("paris", "web_search", {"query": "paris"})
        return {"status": "ok"}

    registry.execute.side_effect = registry_execute

    def fake_wait(event, checker):
        seen["wait_checker"] = checker
        setattr(event, "approved", True)
        return True

    interpreter = ToolLoopEffectInterpreter(host)
    try:
        with (
            patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)),
            patch("plugin.chatbot.tool_loop_actions.get_config", return_value=True),
            patch("plugin.chatbot.tool_loop_actions.wait_for_approval", side_effect=fake_wait),
        ):
            interpreter.execute(
                SpawnToolWorkerEffect(
                    call_id="call_web",
                    func_name="web_research",
                    func_args_str="{}",
                    func_args={"query": "paris"},
                    is_async=True,
                )
            )
            interpreter.execute(
                SpawnToolWorkerEffect(
                    call_id="call_doc",
                    func_name="delegate_to_subagent",
                    func_args_str="{}",
                    func_args={"domain": "document_research", "task": "read"},
                    is_async=True,
                )
            )
            later_scope = SendCancellation()
            later_scope.cancel()
            host._send_cancellation = later_scope
            for fn in started:
                fn()
    finally:
        _restore_main(old_main)

    assert seen["doc"] is old_model
    assert seen["cancel"] is not None
    assert not seen["cancel"].is_cancelled()
    assert "wait_checker" not in seen
    assert seen["approval"] == (False, None)
    assert first_q.empty()
    assert not getattr(host.session, "tool_streamed_texts", {})


def test_stop_banner_reaches_the_sidebar_after_abort():
    """panel._append_response keeps the stop line and drops a later chunk."""

    from plugin.chatbot.send_state import SendButtonState, SendMode
    from plugin.chatbot.sidebar_state import SidebarCompositeState
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    from tests.conftest import make_mock_send_button_listener

    send = make_mock_send_button_listener()
    send.ctx = MagicMock()
    send.rich_text_widget = None
    send.response_control = MagicMock()
    send.response_control.getModel.return_value = MagicMock()
    send._scroll_response_to_bottom = MagicMock()
    send.queue_executor = MagicMock()
    send.sidebar_state = SidebarCompositeState(
        send=SendButtonState(SendMode.BUSY, False, False, False),
        tool_loop=None,
    )

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "system", "content": "s"}]

        def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None) -> None:
            self.messages.append({"role": "assistant", "content": content or ""})

    send.session = Session()
    turn = begin_send_turn(send)
    abort_turn(send)
    turn.close_stopped(send, None)

    with (
        patch("plugin.chatbot.panel.threading.current_thread", return_value=threading.main_thread()),
        patch("plugin.chatbot.dialogs.get_control_text", return_value="Hello"),
        patch("plugin.chatbot.dialogs.set_control_text") as mock_set,
    ):
        send._append_response("\n[Stopped by user]\n")
        send._append_response(" late")
    mock_set.assert_not_called()


def test_tool_worker_keeps_spawn_scope_after_next_send():
    """execute_fn must use the scope captured at spawn, not the panel field."""

    host = FakeHost()
    old = SendCancellation()
    host._send_cancellation = old
    host._active_execute_tool_fn = build_tool_execute_fn(host, "writer")
    seen = {}
    registry, old_main = _install_fake_main_registry()

    def registry_execute(_name, ctx, **_kwargs):
        seen["scope"] = ctx.send_cancellation
        return {"status": "ok"}

    registry.execute.side_effect = registry_execute
    started = []
    interpreter = ToolLoopEffectInterpreter(host)
    try:
        with (
            patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)),
        ):
            interpreter.execute(
                SpawnToolWorkerEffect(
                    call_id="call_old",
                    func_name="apply_content",
                    func_args_str="{}",
                    func_args={"content": "hi"},
                    is_async=True,
                )
            )
            new = SendCancellation()
            host._send_cancellation = new
            started[0]()
    finally:
        _restore_main(old_main)

    assert seen["scope"] is old
    assert not seen["scope"].is_cancelled()
    assert not new.is_cancelled()


def test_execute_fn_without_send_cancellation_does_not_read_host_scope():
    """Direct execute_fn callers omit the scope; ToolContext must stay uncancellable."""
    host = FakeHost()
    host._send_cancellation = SendCancellation()
    execute_fn = build_tool_execute_fn(host, "writer")
    seen: dict[str, object] = {}
    registry, old_main = _install_fake_main_registry()

    def registry_execute(_name, ctx, **_kwargs):
        seen["scope"] = ctx.send_cancellation
        return {"status": "ok"}

    registry.execute.side_effect = registry_execute
    try:
        execute_fn("apply_content", {"content": "hi"}, MagicMock(), MagicMock())
    finally:
        _restore_main(old_main)

    assert seen["scope"] is None


def test_append_cancelled_tool_rows_reused_call_id_across_turns():
    """A tool call ID reused in a later turn gets a synthetic cancelled row if unanswered."""
    from plugin.chatbot.tool_loop_actions import _CANCELLED_TOOL, _append_cancelled_tool_rows

    messages = [
        {"role": "user", "content": "turn 1 query"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "function": {"name": "search"}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "turn 1 result"},
        {"role": "assistant", "content": "turn 1 done"},
        {"role": "user", "content": "turn 2 query"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "function": {"name": "search"}}],
        },
    ]

    added = _append_cancelled_tool_rows(messages)
    assert added == 1
    assert len(messages) == 7
    assert messages[6] == {
        "role": "tool",
        "tool_call_id": "call_0",
        "content": _CANCELLED_TOOL,
    }
    assert messages[2] == {
        "role": "tool",
        "tool_call_id": "call_0",
        "content": "turn 1 result",
    }


def test_append_cancelled_tool_rows_multiple_calls_partial_answer_across_turns():
    """Unanswered tool calls get cancelled rows even when earlier calls with the same ID were answered."""
    from plugin.chatbot.tool_loop_actions import _CANCELLED_TOOL, _append_cancelled_tool_rows

    messages = [
        {"role": "user", "content": "t1"},
        {"role": "assistant", "tool_calls": [{"id": "call_0"}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "t1_done"},
        {"role": "user", "content": "t2"},
        {"role": "assistant", "tool_calls": [{"id": "call_0"}, {"id": "call_1"}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "t2_call0_done"},
    ]

    added = _append_cancelled_tool_rows(messages)
    assert added == 1
    assert messages[-1] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": _CANCELLED_TOOL,
    }


def test_append_cancelled_tool_rows_skips_open_transcript_rows():
    """Folded tool-line open rows between tool results must not cause duplicate cancelled rows."""
    from plugin.chatbot.tool_loop_actions import _append_cancelled_tool_rows

    messages = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "toolu_1", "type": "function", "function": {"name": "func_a", "arguments": "{}"}},
                {"id": "toolu_2", "type": "function", "function": {"name": "func_b", "arguments": "{}"}},
            ],
        },
        {"role": "assistant", "content": "[Running a]", "_open_transcript": True},
        {"role": "tool", "tool_call_id": "toolu_1", "content": "ok_a"},
        {"role": "assistant", "content": "[Running b]", "_open_transcript": True},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "ok_b"},
    ]
    original = [dict(m) for m in messages]
    added = _append_cancelled_tool_rows(messages)
    assert added == 0
    assert messages == original


class _StopHost:
    def __init__(self, session=None) -> None:
        if session is None:
            session = ChatSession()
            session.add_user_message("q")
        self.session = session
        self._orphan_send_outcome = None


def test_stop_mid_tool_round_keeps_one_result_per_call():
    """Stop while a later tool is running keeps earlier real results and adds a filler only for pending calls."""
    from plugin.chatbot.compaction import sanitize_tool_pairs
    from plugin.chatbot.chat_session import fold_transcript_chunk
    from plugin.chatbot.tool_loop_actions import (
        _CANCELLED_TOOL,
        abort_turn,
        begin_send_turn,
    )

    host = _StopHost()
    turn = begin_send_turn(host)
    call1 = {"id": "toolu_1", "type": "function", "function": {"name": "func_a", "arguments": "{}"}}
    call2 = {"id": "toolu_2", "type": "function", "function": {"name": "func_b", "arguments": "{}"}}
    host.session.add_assistant_message(tool_calls=[call1, call2])
    fold_transcript_chunk(host.session, "[Running a]", "assistant")
    fold_transcript_chunk(host.session, "[a: ok]", "assistant")
    host.session.add_tool_result("toolu_1", "ok")
    fold_transcript_chunk(host.session, "[Running b]", "assistant")
    abort_turn(host)
    turn.close_stopped(host, None)

    u1_tools = [m for m in host.session.messages if m.get("role") == "tool" and m.get("tool_call_id") == "toolu_1"]
    assert len(u1_tools) == 1
    assert u1_tools[0]["content"] == "ok"
    u2_tools = [m for m in host.session.messages if m.get("role") == "tool" and m.get("tool_call_id") == "toolu_2"]
    assert len(u2_tools) == 1
    assert u2_tools[0]["content"] == _CANCELLED_TOOL
    assert host.session.messages.index(u2_tools[0]) > host.session.messages.index(u1_tools[0])
    assert any(
        m.get("role") == "assistant" and "[Stopped by user]" in str(m.get("content") or "")
        for m in host.session.messages
    )
    assert [m["tool_call_id"] for m in sanitize_tool_pairs(list(host.session.messages)) if m.get("role") == "tool"] == [
        "toolu_1",
        "toolu_2",
    ]


def test_stop_after_all_tools_answered_adds_no_filler():
    """When all tools answered before Stop, no cancelled filler is injected and the trailing open text commits."""
    from plugin.chatbot.compaction import sanitize_tool_pairs
    from plugin.chatbot.chat_session import fold_transcript_chunk
    from plugin.chatbot.tool_loop_actions import (
        _CANCELLED_TOOL,
        abort_turn,
        begin_send_turn,
    )

    host = _StopHost()
    turn = begin_send_turn(host)
    call1 = {"id": "toolu_1", "type": "function", "function": {"name": "func_a", "arguments": "{}"}}
    call2 = {"id": "toolu_2", "type": "function", "function": {"name": "func_b", "arguments": "{}"}}
    host.session.add_assistant_message(tool_calls=[call1, call2])
    fold_transcript_chunk(host.session, "[Running a]", "assistant")
    fold_transcript_chunk(host.session, "[a: ok]", "assistant")
    host.session.add_tool_result("toolu_1", "ok")
    fold_transcript_chunk(host.session, "[Running b]", "assistant")
    fold_transcript_chunk(host.session, "[b: ok]", "assistant")
    host.session.add_tool_result("toolu_2", "ok")
    fold_transcript_chunk(host.session, "Round two", "assistant")
    abort_turn(host)
    turn.close_stopped(host, None)

    assert not any(
        isinstance(m.get("content"), str) and _CANCELLED_TOOL in m["content"]
        for m in host.session.messages
    )
    assert [m["tool_call_id"] for m in sanitize_tool_pairs(list(host.session.messages)) if m.get("role") == "tool"] == [
        "toolu_1",
        "toolu_2",
    ]
    assistant_contents = [
        m.get("content") for m in host.session.messages if m.get("role") == "assistant"
    ]
    assert "Round two" in assistant_contents
    assert any(
        isinstance(content, str) and "[Stopped by user]" in content
        for content in assistant_contents
    )


def test_cleanup_audio_uses_spawn_captured_model(monkeypatch, tmp_path):
    """_cleanup_audio records native audio support for the model captured at send time, not current model."""
    from plugin.chatbot.tool_loop_actions import CleanupAudioEffect, ToolLoopEffectInterpreter, begin_send_turn

    audio_file = tmp_path / "test.wav"
    audio_file.write_bytes(b"RIFF dummy audio")

    class Host:
        def __init__(self):
            self.session = None
            self.audio_wav_path = str(audio_file)
            self._orphan_send_outcome = None

    host = Host()

    recorded = []
    def fake_set_native_audio_support(model, endpoint, supported=True):
        recorded.append((model, endpoint, supported))

    monkeypatch.setattr("plugin.chatbot.tool_loop_actions.set_native_audio_support", fake_set_native_audio_support)
    turn = begin_send_turn(host)
    # The send path captures the model the audio was attached for.
    turn.text_model = "spawn-model"
    turn.endpoint = "https://spawn-endpoint"

    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(CleanupAudioEffect())

    # Must have recorded the model captured when the work was spawned
    assert recorded == [("spawn-model", "https://spawn-endpoint", True)]
    assert host.audio_wav_path is None
    assert not audio_file.exists()


def test_cleanup_audio_handles_remove_failure(monkeypatch):
    """_cleanup_audio still clears audio_wav_path when file removal fails."""
    from plugin.chatbot.tool_loop_actions import CleanupAudioEffect, ToolLoopEffectInterpreter, begin_send_turn

    class Host:
        def __init__(self):
            self.session = None
            self.audio_wav_path = "/nonexistent/path/to/test.wav"
            self._orphan_send_outcome = None

    host = Host()
    monkeypatch.setattr("plugin.chatbot.tool_loop_actions.set_native_audio_support", lambda *a, **k: None)

    begin_send_turn(host)
    interpreter = ToolLoopEffectInterpreter(host)

    with patch("os.remove", side_effect=OSError("Permission denied")) as mock_remove:
        interpreter.execute(CleanupAudioEffect())
        mock_remove.assert_called_once_with("/nonexistent/path/to/test.wav")
        assert host.audio_wav_path is None


def test_put_for_turn_signature_and_behavior():
    """put_for_turn takes (turn, item) and enqueues on alive turn or returns False when aborted."""
    from plugin.chatbot.tool_loop_actions import TurnController, put_for_turn

    q = queue.Queue()
    turn = TurnController(None)
    turn.queue = q

    assert put_for_turn(turn, (StreamQueueKind.CHUNK, "hello")) is True
    assert q.get_nowait() == (StreamQueueKind.CHUNK, "hello")

    turn.abort()
    assert put_for_turn(turn, (StreamQueueKind.CHUNK, "late")) is False
    assert q.empty()

    assert put_for_turn(None, (StreamQueueKind.CHUNK, "none")) is False


def test_close_stopped_second_call_writes_nothing_more():
    from plugin.chatbot.chat_session import fold_transcript_chunk
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn

    class Session:
        def __init__(self, messages=None) -> None:
            self.messages: list[dict] = messages if messages is not None else [
                {"role": "user", "content": "q"}
            ]

        def add_assistant_message(self, content=None, tool_calls=None, reasoning_replay=None) -> None:
            if self.messages and self.messages[-1].get("_open_transcript"):
                self.messages.pop()
            msg = {"role": "assistant", "content": content or ""}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            self.messages.append(msg)

        def add_tool_result(self, call_id, content) -> None:
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": content})

    class Host:
        def __init__(self, session=None) -> None:
            self.session = session if session is not None else Session()
            self._orphan_send_outcome = None

    # Empty turn
    host = Host()
    turn = begin_send_turn(host)
    abort_turn(host)
    turn.close_stopped(host, None)
    count_after_first = len(host.session.messages)
    turn.close_stopped(host, None)
    assert len(host.session.messages) == count_after_first
    assistant_contents = [m["content"] for m in host.session.messages if m.get("role") == "assistant"]
    assert len(assistant_contents) == 2
    assert assistant_contents[0] == "No response."
    assert "[Stopped by user]" in assistant_contents[1]

    # Open row
    session2 = Session([{"role": "user", "content": "q"}])
    host2 = Host(session2)
    turn2 = begin_send_turn(host2)
    fold_transcript_chunk(session2, "Hello", "assistant")
    abort_turn(host2)
    turn2.close_stopped(host2, "No response.")
    count_after_first2 = len(host2.session.messages)
    turn2.close_stopped(host2, "No response.")
    assert len(host2.session.messages) == count_after_first2
    assistant_contents2 = [m["content"] for m in host2.session.messages if m.get("role") == "assistant"]
    assert assistant_contents2.count("Hello") == 1
    assert sum(1 for c in assistant_contents2 if "[Stopped by user]" in c) == 1
    assert "No response." not in assistant_contents2


def test_image_generate_copies_selector_text_into_args():
    host = FakeHost()
    host.image_model_selector = MagicMock()
    host.image_model_selector.getText.return_value = "flux-test"
    args = {"prompt": "a flag"}
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_img",
            func_name="image_generate",
            func_args_str='{"prompt": "a flag"}',
            func_args=args,
            is_async=False,
        )
    )
    item = host._active_q.get(timeout=2)
    assert "image_model" not in args
    host._active_execute_tool_fn.assert_called_once()
    called_args = host._active_execute_tool_fn.call_args.args[1]
    assert called_args is not args
    assert called_args == {"prompt": "a flag", "image_model": "flux-test"}
    assert item[0] == StreamQueueKind.TOOL_DONE
    assert item[1] == "call_img"


def test_non_image_tool_does_not_read_image_selector():
    host = FakeHost()
    host.image_model_selector = MagicMock()
    host.image_model_selector.getText.side_effect = RuntimeError("disposed")
    args = {"content": "hi"}
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_doc",
            func_name="apply_content",
            func_args_str='{"content": "hi"}',
            func_args=args,
            is_async=False,
        )
    )
    item = host._active_q.get(timeout=2)
    assert host.image_model_selector.getText.call_count == 0
    host._active_execute_tool_fn.assert_called_once()
    called_args = host._active_execute_tool_fn.call_args.args[1]
    assert called_args is args
    assert item[0] == StreamQueueKind.TOOL_DONE


def test_image_selector_failure_does_not_abort_image_generate():
    host = FakeHost()
    host.image_model_selector = MagicMock()
    host.image_model_selector.getText.side_effect = RuntimeError("disposed")
    args = {"prompt": "a flag"}
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(
        SpawnToolWorkerEffect(
            call_id="call_img_err",
            func_name="image_generate",
            func_args_str='{"prompt": "a flag"}',
            func_args=args,
            is_async=False,
        )
    )
    item = host._active_q.get(timeout=2)
    assert host.image_model_selector.getText.call_count == 1
    host._active_execute_tool_fn.assert_called_once()
    called_args = host._active_execute_tool_fn.call_args.args[1]
    assert "image_model" not in called_args
    assert called_args == {"prompt": "a flag"}
    assert item[0] == StreamQueueKind.TOOL_DONE


def test_begin_send_turn_snapshots_message_count():
    from plugin.chatbot.tool_loop_actions import TurnController, begin_send_turn

    class Host:
        def __init__(self, session):
            self.session = session
            self._orphan_send_outcome = None

    session = MagicMock()
    session.messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    host = Host(session)
    turn = begin_send_turn(host)
    assert isinstance(turn, TurnController)
    assert turn.send_start_msg_count == 2
    host.session.messages.append({"role": "user", "content": "u2"})
    assert turn.send_start_msg_count == 2
    assert turn.stored_user_row() is True

    host_none = Host(None)
    turn_none = begin_send_turn(host_none)
    assert turn_none.send_start_msg_count == 0
    assert turn_none.stored_user_row() is False


def test_stored_user_row_ignores_earlier_user_rows():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    class Host:
        def __init__(self, messages):
            self.session = MagicMock()
            self.session.messages = messages
            self._orphan_send_outcome = None

    host = Host([{"role": "user", "content": "earlier"}])
    turn = begin_send_turn(host)
    assert turn.stored_user_row() is False
    host.session.messages.append({"role": "assistant", "content": "reply"})
    assert turn.stored_user_row() is False
    host.session.messages.append({"role": "user", "content": "new user"})
    assert turn.stored_user_row() is True


def test_put_flushes_pending_chunks_before_control_item():
    from plugin.chatbot.tool_loop_actions import TurnController
    from plugin.framework.stream_batch import BatchingStreamQueue

    raw_q: queue.Queue = queue.Queue()
    bq = BatchingStreamQueue(raw_q, batch_interval=60.0)
    turn = TurnController(session=None)
    turn.queue = raw_q
    turn.batcher = bq

    assert turn.put((StreamQueueKind.CHUNK, "hel")) is True
    assert turn.put((StreamQueueKind.CHUNK, "lo")) is True
    assert raw_q.empty()

    stream_done_item = (StreamQueueKind.STREAM_DONE, None)
    assert turn.put(stream_done_item) is True
    first = raw_q.get_nowait()
    assert first == (StreamQueueKind.CHUNK, "hello")
    second = raw_q.get_nowait()
    assert second == stream_done_item
    assert raw_q.empty()

    assert turn.put((StreamQueueKind.CHUNK, "tail")) is True
    turn.abort()
    assert raw_q.empty()
    assert turn.put((StreamQueueKind.CHUNK, "more")) is False
    bq.flush()
    assert raw_q.get_nowait() == (StreamQueueKind.CHUNK, "tail")
    assert raw_q.empty()


def test_new_turn_starts_clean_without_copying_previous_turn_client():
    from plugin.chatbot.tool_loop_actions import begin_send_turn, current_turn

    host = MagicMock()
    host.session = MagicMock()
    host.session.messages = []
    first_turn = begin_send_turn(host)
    client = MagicMock()
    first_turn.active_client = client

    second_turn = begin_send_turn(host)
    assert current_turn(host) is second_turn
    assert second_turn.active_client is None
    assert first_turn.active_client is client


def test_turn_controller_can_write_guards():
    from plugin.chatbot.tool_loop_actions import TurnController

    session = _TurnSession()
    host = _TurnHost(session=session)
    turn = TurnController(session)
    host._turn = turn

    # Normal turn can write
    assert turn.can_write(host) is True

    # Host is None or different
    assert turn.can_write(None) is False
    other_host = _TurnHost(session=session)
    assert turn.can_write(other_host) is False

    # Closed by document prevents write
    turn.closed_by_document = True
    assert turn.can_write(host) is False
    turn.closed_by_document = False
    assert turn.can_write(host) is True

    # None session prevents write
    turn_no_sess = TurnController(None)
    host_no_sess = _TurnHost(session=None)
    host_no_sess._turn = turn_no_sess
    assert turn_no_sess.can_write(host_no_sess) is False

    # Replaced messages list (e.g. Clear) prevents write
    session.messages = []
    assert turn.can_write(host) is False

    # Aborting the turn still allows can_write (needed for Stop to persist stop line)
    session2 = _TurnSession()
    host2 = _TurnHost(session=session2)
    turn2 = TurnController(session2)
    host2._turn = turn2
    turn2.abort()
    assert turn2.alive is False
    assert turn2.can_write(host2) is True


def test_interpreter_handles_tool_running_and_result_effects():
    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)

    # Tool running effect
    eff_running = ToolLoopUIEffect(kind=UIEffectKind.TOOL_RUNNING, func_name="read_range", func_args={})
    assert interpreter.execute(eff_running) is False
    assert "read_range" in host.statuses[-1]
    assert "read_range" in host.appended[-1][0]

    # Tool result effect
    eff_result = ToolLoopUIEffect(
        kind=UIEffectKind.TOOL_RESULT,
        func_name="read_range",
        func_args={},
        result_data={"status": "ok", "message": "done"},
    )
    assert interpreter.execute(eff_result) is False
    assert "read_range" in host.appended[-1][0]
    assert "done" in host.appended[-1][0]

    # apply_content zero-replaced result appends debug line
    eff_zero = ToolLoopUIEffect(
        kind=UIEffectKind.TOOL_RESULT,
        func_name="apply_content",
        func_args={},
        func_args_str='{"target": "search"}',
        result_data={"status": "error", "replaced_count": 0},
    )
    interpreter.execute(eff_zero)
    assert any("search" in item[0] for item in host.appended)

    # Empty model debug effect
    eff_empty = ToolLoopUIEffect(
        kind=UIEffectKind.EMPTY_MODEL_DEBUG,
        round_num=1,
        response={"finish_reason": "stop", "content": None},
    )
    interpreter.execute(eff_empty)
    assert any("stop" in item[0] for item in host.appended)

    # Empty model AddMessageEffect
    eff_empty_msg = AddMessageEffect(
        role=MessageRole.ASSISTANT,
        round_num=1,
        response={"finish_reason": "stop", "content": None},
    )
    interpreter.execute(eff_empty_msg)
    last_msg = host.session.assistant_messages[-1]
    assert "stop" in last_msg["content"]


def test_turn_session_or_stop():
    from plugin.chatbot.tool_loop_actions import turn_session_or_stop, abort_turn

    class Host:
        def __init__(self):
            self.session = MagicMock()
            self._orphan_send_outcome = None

    host = Host()
    session = turn_session_or_stop(host)
    assert session is host.session

    abort_turn(host)
    assert turn_session_or_stop(host) is None


def test_stop_flush_keeps_sealed_batcher_tail():
    """Stop abort must not drop the 250 ms buffer before flush_pending runs."""
    from plugin.chatbot.tool_loop_actions import abort_turn, begin_send_turn
    from plugin.framework.async_stream import DrainOutcome, run_stream_drain_loop
    from plugin.framework.send_cancellation import SendCancellation
    from plugin.framework.stream_batch import BatchingStreamQueue

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "user", "content": "q"}]

    class Host:
        def __init__(self) -> None:
            self.session = Session()
            self._orphan_send_outcome = None

    host = Host()
    turn = begin_send_turn(host)
    raw_q: queue.Queue = queue.Queue()
    batcher = BatchingStreamQueue(raw_q, batch_interval=10.0)
    turn.queue = raw_q
    turn.batcher = batcher

    applied: list[str] = []
    batcher.put((StreamQueueKind.CHUNK, "Hello "))
    batcher.flush()
    first = raw_q.get_nowait()
    applied.append(first[1])

    batcher.put((StreamQueueKind.CHUNK, "world!"))
    abort_turn(host)
    batcher.put((StreamQueueKind.CHUNK, " late"))

    scope = SendCancellation()
    scope.cancel()
    outcome = DrainOutcome()
    run_stream_drain_loop(
        raw_q,
        None,
        outcome,
        lambda text, is_thinking: applied.append(text),
        on_stream_done=lambda item: True,
        on_stopped=lambda: None,
        on_error=lambda err: None,
        cancel=scope,
        flush_pending=batcher.flush,
    )
    assert applied == ["Hello ", "world!"]
    assert turn.put((StreamQueueKind.CHUNK, "after")) is False
    batcher.discard()


def test_drop_turn_discards_pending_batcher_tail():
    """drop_turn must drop a sealed tail so a later flush cannot emit it."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn, drop_turn
    from plugin.framework.stream_batch import BatchingStreamQueue

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "user", "content": "q"}]

    class Host:
        def __init__(self) -> None:
            self.session = Session()
            self._orphan_send_outcome = None

    host = Host()
    turn = begin_send_turn(host)
    raw_q: queue.Queue = queue.Queue()
    batcher = BatchingStreamQueue(raw_q, batch_interval=10.0)
    turn.queue = raw_q
    turn.batcher = batcher
    batcher.put((StreamQueueKind.CHUNK, "old tail"))
    drop_turn(host)
    batcher.flush()
    assert raw_q.empty()


def test_begin_send_turn_discards_previous_pending_batcher_tail():
    """A new send must drop the previous turn's sealed tail."""
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    from plugin.framework.stream_batch import BatchingStreamQueue

    class Session:
        def __init__(self) -> None:
            self.messages: list[dict[str, str]] = [{"role": "user", "content": "q"}]

    class Host:
        def __init__(self) -> None:
            self.session = Session()
            self._orphan_send_outcome = None

    host = Host()
    first = begin_send_turn(host)
    raw_q: queue.Queue = queue.Queue()
    batcher = BatchingStreamQueue(raw_q, batch_interval=10.0)
    first.queue = raw_q
    first.batcher = batcher
    batcher.put((StreamQueueKind.CHUNK, "old tail"))
    begin_send_turn(host)
    batcher.flush()
    assert raw_q.empty()


# Discussion #2268: image_get's _mcp_image reached the model as ~300k chars of base64 tool text.
_IMAGE_B64 = "iVBORw0KGgo" + "A" * 4085


def _get_image_result() -> dict:
    return {"status": "ok", "source": "page 3", "_mcp_image": {"data": _IMAGE_B64, "mimeType": "image/png"}}


def _run_get_image(captured_turn, vision):
    import json

    host = FakeHost()
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    registry.execute.return_value = _get_image_result()
    try:
        with patch("plugin.chatbot.tool_loop_actions.has_native_vision", return_value=vision) as mock_vision:
            out = execute_fn("image_get", {"page": 2}, MagicMock(), MagicMock(), captured_turn=captured_turn)
    finally:
        _restore_main(old_main)
    return json.loads(out), mock_vision


def test_execute_fn_keeps_mcp_image_for_vision_model():
    from plugin.chatbot.tool_loop_actions import TurnController

    turn = TurnController(None)
    turn.text_model = "qwen3.8:27b-q4_K_M"
    turn.endpoint = "http://localhost:11434"
    res, mock_vision = _run_get_image(turn, vision=True)
    assert res["_mcp_image"]["data"] == _IMAGE_B64
    assert mock_vision.call_args.args == ("qwen3.8:27b-q4_K_M", "http://localhost:11434")


def test_execute_fn_drops_mcp_image_without_vision():
    from plugin.chatbot.tool_loop_actions import TurnController

    turn = TurnController(None)
    turn.text_model = "text-only"
    turn.endpoint = "http://localhost:11434"
    res, mock_vision = _run_get_image(turn, vision=False)
    assert mock_vision.called
    assert "_mcp_image" not in res
    assert res == {"status": "ok", "source": "page 3", "image": "[image omitted: model has no vision]"}

    # None (unknown) also strips
    res_none, mock_vision_none = _run_get_image(turn, vision=None)
    assert mock_vision_none.called
    assert "_mcp_image" not in res_none
    assert res_none == {"status": "ok", "source": "page 3", "image": "[image omitted: model has no vision]"}


def test_execute_fn_drops_mcp_image_when_model_unknown():
    # A direct caller with no captured turn: the model is unknown, so no image.
    res, mock_vision = _run_get_image(None, vision=True)
    assert not mock_vision.called
    assert res == {"status": "ok", "source": "page 3", "image": "[image omitted: model has no vision]"}


def test_tool_row_carries_mcp_image_as_image_part_not_text():
    import json

    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(AddMessageEffect(role=MessageRole.TOOL, call_id="call_1", content=json.dumps(_get_image_result())))

    call_id, content = host.session.tool_results[0]
    assert call_id == "call_1"
    text_part, image_part = content
    assert _IMAGE_B64 not in text_part["text"]
    assert json.loads(text_part["text"]) == {"status": "ok", "source": "page 3", "image": "[image: image/png, 3 KB attached]"}
    assert image_part == {"type": "image_url", "image_url": {"url": "data:image/png;base64," + _IMAGE_B64}}


def test_tool_row_image_reaches_request_as_image_not_text():
    """The stored tool row goes through the request normalizer like any other image."""
    import json

    from plugin.framework.client.response_normalizers import normalize_multimodal_messages

    host = FakeHost()
    ToolLoopEffectInterpreter(host).execute(AddMessageEffect(role=MessageRole.TOOL, call_id="call_1", content=json.dumps(_get_image_result())))
    messages = [
        {"role": "user", "content": "Show page 3"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "image_get", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": host.session.tool_results[0][1]},
    ]
    normalize_multimodal_messages(messages, tool_images_in_place=False)

    tool_text = json.dumps(messages[2]["content"])
    assert _IMAGE_B64 not in tool_text
    assert "[image: image/png, 3 KB attached]" in tool_text
    user_parts = messages[0]["content"]
    assert {"type": "image_url", "image_url": {"url": "data:image/png;base64," + _IMAGE_B64}} in user_parts


def test_assign_send_outcome_on_turn_and_orphan():
    from plugin.chatbot.tool_loop_actions import (
        TurnController,
        assign_send_outcome,
        begin_send_turn,
        send_outcome_is_error,
        send_outcome_is_stopped,
        send_outcome_terminal_display,
    )

    host = FakeHost()
    assign_send_outcome(host, "error")
    assert current_turn(host).outcome == "error"
    assert send_outcome_terminal_display(host) == "Error"
    assert send_outcome_is_error(host)

    host2 = type("H", (), {"_turn": None, "_orphan_send_outcome": None})()
    assign_send_outcome(host2, "stopped")
    assert host2._orphan_send_outcome == "stopped"
    assert send_outcome_terminal_display(host2) == "Stopped"
    assert send_outcome_is_stopped(host2)

    assign_send_outcome(host2, None)
    assert host2._orphan_send_outcome is None
    assert send_outcome_terminal_display(host2) == ""

    turn = TurnController(None)
    turn.outcome = "ready"
    assert send_outcome_terminal_display(type("H2", (), {"_turn": turn, "_orphan_send_outcome": None})()) == "Ready"

    host3 = FakeHost()
    host3._orphan_send_outcome = "ready"
    turn3 = begin_send_turn(host3)
    assert turn3.outcome == "ready"


def test_status_effect_stores_outcome_and_ignores_progress_text():
    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)

    interpreter.execute(ToolLoopUIEffect(kind=UIEffectKind.STATUS, outcome="stopped"))
    assert current_turn(host).outcome == "stopped"
    assert send_outcome_terminal_display(host) == "Stopped"
    assert host.statuses == ["Stopped"]

    interpreter.execute(ToolLoopUIEffect(kind=UIEffectKind.STATUS, text="Finishing..."))
    assert current_turn(host).outcome == "stopped"
    assert host.statuses == ["Stopped", "Finishing..."]

    assign_send_outcome(host, None)
    assert current_turn(host).outcome is None
    assert send_outcome_terminal_display(host) == ""

    assign_send_outcome(host, "error")
    for text in ("Ready", "Stopped", "Error", "Finishing..."):
        interpreter.execute(ToolLoopUIEffect(kind=UIEffectKind.STATUS, text=text, outcome=None))
    assert current_turn(host).outcome == "error"


def test_aborted_turn_prevents_reply_save():
    from plugin.chatbot.tool_loop_actions import TurnController, persist_assistant_on_turn

    class FakeHost:
        def __init__(self):
            self._turn = None

    class FakeSession:
        def __init__(self):
            self.messages = []

        def add_assistant_message(self, **kwargs):
            self.messages.append(kwargs)

    session = FakeSession()
    turn = TurnController(session)
    host = FakeHost()
    host._turn = turn

    persist_assistant_on_turn(host, content="alive reply")
    assert len(session.messages) == 1

    # Aborting without closed_by_document still saves (e.g. Stop partial)
    turn.abort()
    persist_assistant_on_turn(host, content="stopped partial")
    assert len(session.messages) == 2

    # Closed by document prevents saving
    turn.closed_by_document = True
    persist_assistant_on_turn(host, content="aborted reply")
    assert len(session.messages) == 2


def test_format_delegate_result_includes_research_cache():
    from plugin.chatbot.tool_loop_actions import format_delegate_result_chat_line

    line = format_delegate_result_chat_line(
        {"domain": "web_research", "task": "pizza"},
        {
            "status": "ok",
            "research_cache_event": "saved",
            "research_cache_key": "execute",
        },
    )
    assert "Research cache saved" in line
    assert "execute" in line
    assert "[delegate (web_research: pizza): done]" in line


def test_format_delegate_result_shows_vision_message():
    from plugin.chatbot.tool_loop_actions import format_delegate_result_chat_line

    line = format_delegate_result_chat_line(
        {"domain": "vision", "task": "OCR image"},
        {"status": "ok", "message": "OCR complete."},
    )
    assert line == "[delegate (vision): OCR complete.]\n"


def test_tool_loop_formatting_helpers() -> None:
    from plugin.chatbot.tool_loop_actions import (
        format_delegate_running_chat_line,
        format_empty_model_response_debug,
    )

    debug = format_empty_model_response_debug(1, {"finish_reason": "stop", "content": "hi"})
    assert "round=1" in debug
    assert "finish_reason='stop'" in debug

    del_line = format_delegate_running_chat_line({"domain": "writer", "task": "format table"})
    assert del_line.startswith("[Running delegate (writer):")
    assert del_line.endswith("\n")


def _make_plain_send_listener():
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
    return send


class TestFinalizeSidebarAssistantResponse:
    @patch("plugin.chatbot.dialogs.get_control_text", return_value="Current: ")
    @patch("plugin.chatbot.dialogs.set_control_text")
    def test_finalize_sidebar_assistant_response_flushes_stripper(self, mock_set_text, mock_get_text):
        from plugin.chatbot.tool_loop_actions import finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rerender_rich_text_session = MagicMock(return_value=False)

        with patch("plugin.chatbot.panel.threading.current_thread", return_value=threading.main_thread()):
            # "<b" is buffered as a potential tag until finalize flushes it
            send._append_response("a <b", role="assistant")
            mock_set_text.assert_called_with(send.response_control, "Current: a ")

            mock_get_text.return_value = "Current: a "
            finalize_sidebar_assistant_response(send)

            mock_set_text.assert_called_with(send.response_control, "Current: a <b")

    def test_finalize_skips_rerender_after_stop(self):
        """Packet B1: Stop must keep streamed text + [Stopped by user], not paste No response."""
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rerender_rich_text_session = MagicMock()
        current_turn(send).stripper = None
        finalize_sidebar_assistant_response(send, allow_rerender=False)
        send.rerender_rich_text_session.assert_not_called()
        finalize_sidebar_assistant_response(send, allow_rerender=True)
        send.rerender_rich_text_session.assert_called_once()

    def test_finalize_skips_rerender_on_api_error(self):
        """Packet F: HTTP 429/500 must not be replaced by the previous HTML reply."""
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response
        from plugin.framework.html_stripper import StreamingHTMLStripper

        send = _make_plain_send_listener()
        send.rerender_rich_text_session = MagicMock()
        assign_send_outcome(send, "error")
        current_turn(send).stripper = StreamingHTMLStripper()
        finalize_sidebar_assistant_response(send)
        send.rerender_rich_text_session.assert_not_called()
        assert current_turn(send).stripper is None

    def test_finalize_appends_leftover_when_rerender_does_not_replace(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rich_text_widget = MagicMock()
        send.rerender_rich_text_session = MagicMock(return_value=False)
        send._append_response = MagicMock()
        current_turn(send).stripper.feed("a <b")
        finalize_sidebar_assistant_response(send)
        send._append_response.assert_called_once_with("<b", role="assistant")

    def test_finalize_skips_leftover_when_rerender_replaces_tail(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rich_text_widget = MagicMock()
        send.rerender_rich_text_session = MagicMock(return_value=True)
        send._append_response = MagicMock()
        current_turn(send).stripper.feed("a <b")
        finalize_sidebar_assistant_response(send)
        send.rerender_rich_text_session.assert_called_once()
        send._append_response.assert_not_called()

    def test_finalize_on_error_flushes_leftover_without_rerender(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rerender_rich_text_session = MagicMock(return_value=True)
        assign_send_outcome(send, "error")
        send._append_response = MagicMock()
        current_turn(send).stripper.feed("tail <i")
        finalize_sidebar_assistant_response(send)
        send.rerender_rich_text_session.assert_not_called()
        send._append_response.assert_called_once_with("<i", role="assistant")
        assert current_turn(send).stripper is None

    def test_finalize_rerenders_when_stopped_status(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rerender_rich_text_session = MagicMock()
        assign_send_outcome(send, "stopped")
        current_turn(send).stripper = None
        finalize_sidebar_assistant_response(send)
        send.rerender_rich_text_session.assert_called_once()

    def test_finalize_suppresses_disposed_on_rich_widget_stop_line(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rich_text_widget = MagicMock()
        send.rich_text_widget.append_chunk.side_effect = DisposedException("widget disposed")
        send._run_rich_ui = lambda fn, *a, **kw: fn(*a, **kw)
        current_turn(send).stripper = None

        finalize_sidebar_assistant_response(send, allow_rerender=False)
        send.rich_text_widget.append_chunk.assert_called_once()

    def test_finalize_suppresses_disposed_on_plain_control_stop_line(self):
        from plugin.chatbot.tool_loop_actions import current_turn, finalize_sidebar_assistant_response

        send = _make_plain_send_listener()
        send.rich_text_widget = None
        send.response_control.getModel.side_effect = DisposedException("control disposed")
        current_turn(send).stripper = None

        finalize_sidebar_assistant_response(send, allow_rerender=False)
        send.response_control.getModel.assert_called_once()


def test_execute_fn_copies_turn_selection_pin_onto_tool_context():
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    from plugin.framework.tool import SelectionPin

    host = FakeHost()
    turn = begin_send_turn(host)
    pin = SelectionPin(MagicMock(), host.get_document_model())
    turn.selection_pin = pin
    execute_fn = build_tool_execute_fn(host, "writer")
    registry, old_main = _install_fake_main_registry()
    try:
        registry.execute.return_value = {"status": "ok"}
        execute_fn("get_content", {}, MagicMock(), MagicMock(), captured_turn=turn)
    finally:
        _restore_main(old_main)

    tctx = registry.execute.call_args[0][1]
    assert tctx.selection_pin is pin


def test_refresh_document_context_passes_pin_range():
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    from plugin.framework.tool import SelectionPin

    host = FakeHost()
    turn = begin_send_turn(host)
    pin_range = MagicMock()
    turn.selection_pin = SelectionPin(pin_range, host.get_document_model())
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(UpdateDocumentContextEffect()) is False
    assert host.session.refresh_calls[-1][2] is pin_range


def test_refresh_document_context_skips_pin_for_different_document():
    from plugin.chatbot.tool_loop_actions import begin_send_turn
    from plugin.framework.tool import SelectionPin

    host = FakeHost()
    turn = begin_send_turn(host)
    turn.selection_pin = SelectionPin(MagicMock(), MagicMock())
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(UpdateDocumentContextEffect()) is False
    assert host.session.refresh_calls[-1][2] is None


def test_refresh_document_context_passes_none_without_pin():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    begin_send_turn(host)
    interpreter = ToolLoopEffectInterpreter(host)

    assert interpreter.execute(UpdateDocumentContextEffect()) is False
    assert host.session.refresh_calls[-1][2] is None


def test_append_wav_missing_file_returns_false():
    from plugin.chatbot.tool_loop_actions import append_wav_as_input_audio

    content_list: list[dict] = []
    assert append_wav_as_input_audio(content_list, "/no/such.wav") is False
    assert content_list == []


def _run_inline_approval_roundtrip(finish_event):
    turn = TurnController(session=FakeSession())
    q: queue.Queue = queue.Queue()
    turn.queue = q
    cancel = SendCancellation()
    recorded: list[tuple[str, threading.Event]] = []
    host = MagicMock()
    host._events.begin_inline_web_approval.side_effect = lambda query, ev: recorded.append((query, ev))

    result: list[object] = []
    cb = inline_approval_callback(turn, cancel)

    def _worker() -> None:
        result.append(cb("q", "web_search", {}))

    thread = threading.Thread(target=_worker)
    thread.start()
    try:
        item = q.get(timeout=5)
        show_inline_approval(host, item)
        assert len(recorded) == 1
        recorded_query, event = recorded[0]
        finish_event(event)
        thread.join(timeout=5)
    finally:
        if thread.is_alive():
            cancel.cancel()
            thread.join(timeout=5)
    assert not thread.is_alive()
    return result[0], recorded_query, q


def test_inline_approval_accept_returns_override():
    def _accept(event: threading.Event) -> None:
        setattr(event, "approved", True)
        setattr(event, "query_override", "q2")
        event.set()

    outcome, query, q = _run_inline_approval_roundtrip(_accept)
    assert outcome == (True, "q2")
    assert query == "q"
    assert q.empty()


def test_inline_approval_reject_enqueues_stopped():
    def _reject(event: threading.Event) -> None:
        setattr(event, "approved", False)
        event.set()

    outcome, query, q = _run_inline_approval_roundtrip(_reject)
    assert outcome == (False, None)
    assert query == "q"
    assert q.get_nowait() == (StreamQueueKind.STOPPED,)
    assert q.empty()


def test_inline_approval_bare_set_event_rejects():
    outcome, query, q = _run_inline_approval_roundtrip(lambda event: event.set())
    assert outcome == (False, None)
    assert query == "q"
    assert q.get_nowait() == (StreamQueueKind.STOPPED,)
    assert q.empty()


def test_tool_loop_actions_translate_status_and_document_errors(monkeypatch):
    from plugin.chatbot.tool_loop_actions import format_tool_running_ui
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    monkeypatch.setattr("plugin.chatbot.tool_loop_actions._", lambda s: f"T:{s}")
    monkeypatch.setattr("plugin.chatbot.tool_loop_state._", lambda s: f"T:{s}")

    status, line = format_tool_running_ui("read_range", {})
    assert status == "T:Running: read_range"
    assert line == "T:[Running tool: read_range...]\n"
    del_status, _del_line = format_tool_running_ui(DELEGATE_SUBAGENT_TOOL, {"domain": "writer"})
    assert del_status == "T:Running: delegate (writer)"

    host = FakeHost()
    interpreter = ToolLoopEffectInterpreter(host)
    interpreter.execute(ToolLoopUIEffect(kind=UIEffectKind.STATUS, outcome="error"))
    assert host.statuses[-1] == "T:Error"
    assert send_outcome_terminal_display(host) == "Error"

    host.document = None
    assert interpreter.execute(UpdateDocumentContextEffect()) is True
    assert host.appended[-1][0] == "\nT:[Document closed or unavailable.]\n"
    assert host.statuses[-1] == "T:Error"


def test_is_web_research_call():
    assert is_web_research_call(DELEGATE_SUBAGENT_TOOL, {"domain": "web_research", "task": "a"}) is True
    assert is_web_research_call("web_research", {"query": "b"}) is True
    assert is_web_research_call(DELEGATE_SUBAGENT_TOOL, {"domain": "document_research", "task": "c"}) is False
    assert is_web_research_call(DELEGATE_SUBAGENT_TOOL, {"domain": "mcp", "task": "m"}) is False
    assert is_web_research_call("image_generate", {"prompt": "d"}) is False
    assert is_web_research_call("apply_content", {"content": "e"}) is False
    assert is_web_research_call(DELEGATE_SUBAGENT_TOOL, {"domain": 123}) is False


def test_web_research_needs_approval():
    from plugin.chatbot.tool_loop_actions import TurnController, web_research_needs_approval

    turn = TurnController(MagicMock())
    with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=True):
        assert web_research_needs_approval(turn) is True
        assert web_research_needs_approval(None) is True

    with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=False):
        assert web_research_needs_approval(turn) is False
        assert web_research_needs_approval(None) is False
        turn.external_mcp_result_seen = True
        assert web_research_needs_approval(turn) is True


def test_research_group_cap():
    from plugin.chatbot.tool_loop_actions import research_group_cap

    with patch("plugin.chatbot.tool_loop_actions.get_config", return_value=3):
        assert research_group_cap("https://api.openai.com/v1") == 3
        assert research_group_cap("http://127.0.0.1:8080/v1") == 1
        assert research_group_cap("http://localhost:11434") == 1
        assert research_group_cap("http://192.168.1.5:1234/v1") == 1
        # A server at home that is reached by its name: a name without a dot, or one of the endings for local networks.
        for name in (
            "ollama:11434",
            "nas:1234/v1",
            "gpu.lan:1234",
            "gpu.lan.:1234",
            "x.home:8000",
            "gpu.home.arpa:8080",
            "box.internal:8000",
            "box.localdomain:8000",
        ):
            assert research_group_cap(f"http://{name}") == 1, name
        for name in ("lan.example.com", "openrouter.ai", "internal.example.org"):
            assert research_group_cap(f"https://{name}/v1") == 3, name
        assert research_group_cap("http://[2606:4700::1111]:8000/v1") == 3


def test_spawn_tool_worker_thinking_callback_follows_stream_thinking():
    from plugin.chatbot.tool_loop_actions import begin_send_turn

    host = FakeHost()
    turn = begin_send_turn(host)
    turn.queue = queue.Queue()
    recorded_kwargs: list[dict] = []

    def fake_execute(*_args, **kwargs):
        recorded_kwargs.append(kwargs)
        return '{"status": "ok"}'

    host._active_execute_tool_fn = fake_execute
    started: list = []
    interpreter = ToolLoopEffectInterpreter(host)
    with patch("plugin.chatbot.tool_loop_actions.run_in_background", side_effect=_capture_background(started)):
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="c1",
                func_name="delegate_to_subagent",
                func_args_str="{}",
                func_args={"domain": "web_research", "task": "a"},
                is_async=True,
                stream_thinking=False,
            )
        )
        interpreter.execute(
            SpawnToolWorkerEffect(
                call_id="c2",
                func_name="delegate_to_subagent",
                func_args_str="{}",
                func_args={"domain": "web_research", "task": "b"},
                is_async=True,
                stream_thinking=True,
            )
        )
    for worker in started:
        worker()

    assert "append_thinking_callback" not in recorded_kwargs[0]
    assert callable(recorded_kwargs[1].get("append_thinking_callback"))


def test_format_delegate_result_web_research_includes_task_preview():
    from plugin.chatbot.tool_loop_actions import format_delegate_result_chat_line

    done_line = format_delegate_result_chat_line(
        {"domain": "web_research", "task": "cats in Rome"},
        {"status": "ok"},
    )
    assert done_line == "[delegate (web_research: cats in Rome): done]\n"

    fail_line = format_delegate_result_chat_line(
        {"domain": "web_research", "task": "cats in Rome"},
        {"status": "error", "message": "network timeout"},
    )
    assert fail_line == "[delegate (web_research: cats in Rome) failed: network timeout]\n"

    other_line = format_delegate_result_chat_line(
        {"domain": "tables", "task": "resize column"},
        {"status": "ok"},
    )
    assert other_line == "[delegate (tables): done]\n"


def test_delegate_chat_lines_are_translated(monkeypatch):
    from plugin.chatbot.tool_loop_actions import format_delegate_result_chat_line, format_delegate_running_chat_line

    monkeypatch.setattr("plugin.chatbot.tool_loop_actions._", lambda s: f"T:{s}")

    assert format_delegate_running_chat_line({"domain": "tables", "task": "resize"}) == "T:[Running delegate (tables): resize]\n"
    assert format_delegate_running_chat_line({"domain": "tables"}) == "T:[Running delegate (tables)...]\n"

    def result_line(domain, **result):
        return format_delegate_result_chat_line({"domain": domain}, result)

    assert result_line("tables", status="ok") == "T:[delegate (tables): done]\n"
    assert result_line("vision", status="ok", message="OCR complete.") == "T:[delegate (vision): OCR complete.]\n"
    assert result_line("tables", status="incomplete", message="No page.") == "T:[delegate (tables) incomplete: No page.]\n"
    assert result_line("tables", status="error") == "T:[delegate (tables) failed: T:Unknown error]\n"


def test_build_tool_execute_fn_wires_web_research_approval_from_config():
    from plugin.chatbot.tool_loop_actions import TurnController, build_tool_execute_fn
    from plugin.framework.constants import DELEGATE_SUBAGENT_TOOL

    host = FakeHost()
    turn = TurnController(MagicMock())
    captured_ctx: list = []

    fake_tools = MagicMock()
    fake_tools.services = MagicMock()

    def _capture_execute(name, tctx, **_kwargs):
        captured_ctx.append((name, tctx))
        return {"status": "ok"}

    fake_tools.execute.side_effect = _capture_execute

    execute_fn = build_tool_execute_fn(host, "writer")
    with (
        patch("plugin.app.get_tools", return_value=fake_tools),
        patch("plugin.chatbot.tool_loop_actions.get_config", return_value=True),
    ):
        execute_fn(
            DELEGATE_SUBAGENT_TOOL,
            {"domain": "web_research", "task": "cats"},
            MagicMock(),
            host.ctx,
            captured_turn=turn,
        )

    assert len(captured_ctx) == 1
    assert captured_ctx[0][1].approval_callback is not None


class _FakeModifiableDoc:
    def __init__(self, url: str = "", modified: bool = False) -> None:
        self._url = url
        self._modified = modified
        self.set_calls: list[bool] = []

    def getURL(self) -> str:
        return self._url

    def isModified(self) -> bool:
        return self._modified

    def setModified(self, value: bool) -> None:
        self._modified = value
        self.set_calls.append(value)


def test_mark_untitled_document_modified_marks_clean_untitled_doc():
    from plugin.chatbot.tool_loop_actions import mark_untitled_document_modified

    doc = _FakeModifiableDoc(url="", modified=False)
    session = ChatSession(session_id="doc-session-1")
    mark_untitled_document_modified(doc, session)
    assert doc.isModified() is True
    assert doc.set_calls == [True]


def test_mark_untitled_document_modified_leaves_saved_doc_alone():
    from plugin.chatbot.tool_loop_actions import mark_untitled_document_modified

    session = ChatSession(session_id="doc-session-2")
    saved = _FakeModifiableDoc(url="file:///tmp/report.odt", modified=False)
    mark_untitled_document_modified(saved, session)
    assert saved.isModified() is False
    assert saved.set_calls == []

    already_dirty = _FakeModifiableDoc(url="", modified=True)
    mark_untitled_document_modified(already_dirty, session)
    assert already_dirty.isModified() is True


def test_mark_untitled_document_modified_skips_librarian_and_none():
    from plugin.chatbot.chat_sidebar_mode import LIBRARIAN_HISTORY_SESSION_ID
    from plugin.chatbot.tool_loop_actions import mark_untitled_document_modified

    doc = _FakeModifiableDoc(url="", modified=False)
    librarian = ChatSession(session_id=LIBRARIAN_HISTORY_SESSION_ID)
    mark_untitled_document_modified(doc, librarian)
    assert doc.isModified() is False
    assert doc.set_calls == []

    mark_untitled_document_modified(None, ChatSession(session_id="doc-session-3"))


def test_mark_untitled_document_modified_suppresses_disposed_doc():
    from plugin.chatbot.tool_loop_actions import mark_untitled_document_modified

    class _DisposedDoc:
        def getURL(self) -> str:
            raise type("DisposedException", (Exception,), {})("disposed")

        def isModified(self) -> bool:
            return False

        def setModified(self, _value: bool) -> None:
            raise AssertionError("must not be called")

    mark_untitled_document_modified(_DisposedDoc(), ChatSession(session_id="doc-session-4"))


def test_update_activity_state_effect_passes_host_owner_and_control():
    import plugin.framework.logging as logging_mod
    from plugin.chatbot.tool_loop_state import UpdateActivityStateEffect

    host_a = FakeHost()
    host_a.status_control = Mock(name="status_a")
    host_b = FakeHost()
    host_b.status_control = Mock(name="status_b")
    shared = logging_mod._shared()
    try:
        logging_mod.set_waiting_for_user(True, owner=id(host_b))
        ToolLoopEffectInterpreter(host_a).execute(
            UpdateActivityStateEffect(phase="tool_execute", round_num=1, tool_name="edit")
        )
        act = shared["activity"]
        assert act["owner"] == id(host_a)
        assert act["status_control"] is host_a.status_control
        assert id(host_b) in act["waiting_for_user"]
    finally:
        logging_mod.set_waiting_for_user(False, owner=id(host_b))
        logging_mod.update_activity_state("")
