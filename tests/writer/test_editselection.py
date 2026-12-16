import inspect
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.selection import stream_completion as _stream_completion_fn
from plugin.writer import editselection
from plugin.writer.editselection import do_extend_selection, do_edit_selection
from plugin.writer.streamed_edit import TABLE_SELECTION_MESSAGE, TRACKED_SELECTION_MESSAGE
from plugin.framework.config import save
from tests.writer.streamed_fakes import (
    MenuDoc,
    MutableTextRange,
    Paragraph,
    Portion,
    RedlineCursor,
    tracked_cursor,
)


def _stream_completion_args(mock_stream: MagicMock) -> dict[str, Any]:
    """Bind mock stream_completion call arguments to parameter names."""
    call = mock_stream.call_args
    bound = inspect.signature(_stream_completion_fn).bind(*call.args, **call.kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)

@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_extend_selection_uses_non_empty_range(mock_create_client, mock_stream_completion):
    save({'extend_selection_max_tokens': 100, 'doc.agent_edit_review_mode': 'none', 'additional_instructions': ''})
    mock_client = MagicMock()
    mock_create_client.return_value = mock_client
    ctx = MagicMock()
    model = MagicMock()

    rng0 = MagicMock()
    rng0.getString.return_value = ""
    rng1 = MagicMock()
    rng1.getString.return_value = "orig"

    selection = MagicMock()
    selection.getCount.return_value = 2

    def by_index(i):
        if i == 0: return rng0
        return rng1

    selection.getByIndex.side_effect = by_index
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="orig"):
        do_extend_selection(ctx, model)

        # apply_chunk should be passed to stream_completion
        assert mock_stream_completion.called
        prompt = _stream_completion_args(mock_stream_completion)["prompt"]
        assert "orig" in prompt

        apply_chunk_fn = _stream_completion_args(mock_stream_completion)["apply_chunk_fn"]
        apply_chunk_fn("new chunk")

        rng0.setString.assert_not_called()
        rng1.setString.assert_not_called()
        rng0.getText().createTextCursorByRange.assert_not_called()
        rng1.getText().createTextCursorByRange.return_value.setString.assert_called_with("new chunk")


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_extend_selection_falls_back_to_index0_if_all_empty(mock_create_client, mock_stream_completion):
    save({'extend_selection_max_tokens': 100, 'doc.agent_edit_review_mode': 'none', 'additional_instructions': ''})
    mock_client = MagicMock()
    mock_create_client.return_value = mock_client
    ctx = MagicMock()
    model = MagicMock()

    rng0 = MagicMock()
    rng0.getString.return_value = ""
    rng1 = MagicMock()
    rng1.getString.return_value = ""

    selection = MagicMock()
    selection.getCount.return_value = 2

    def by_index(i):
        if i == 0: return rng0
        return rng1

    selection.getByIndex.side_effect = by_index
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="fallback_orig"):
        do_extend_selection(ctx, model)

        apply_chunk_fn = _stream_completion_args(mock_stream_completion)["apply_chunk_fn"]
        apply_chunk_fn("new chunk")

        rng0.setString.assert_not_called()
        rng1.setString.assert_not_called()
        rng0.getText().createTextCursorByRange.return_value.setString.assert_called_with("new chunk")
        rng1.getText().createTextCursorByRange.assert_not_called()
        assert mock_stream_completion.called


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_extend_selection_fails_when_setString_fails(mock_create_client, mock_stream_completion, mock_msgbox):
    save({'extend_selection_max_tokens': 100, 'doc.agent_edit_review_mode': 'none', 'additional_instructions': ''})
    mock_client = MagicMock()
    mock_create_client.return_value = mock_client

    ctx = MagicMock()
    ctx.stop_checker = MagicMock(return_value=False)

    model = MagicMock()
    text_range = MagicMock()
    # Mock preview cursor setString to throw Exception
    text_range.getText.return_value.createTextCursorByRange.return_value.setString.side_effect = Exception("failed to write to document")
    selection = MagicMock()
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="some text"):

        do_extend_selection(ctx, model)

        apply_chunk_fn = _stream_completion_args(mock_stream_completion)["apply_chunk_fn"]
        on_done_fn = _stream_completion_args(mock_stream_completion)["on_done_fn"]

        # In-hand chunk does not crash or raise inside apply_chunk
        apply_chunk_fn("new chunk")
        on_done_fn()
        mock_msgbox.assert_called_once()
        assert "Failed" in mock_msgbox.call_args.args[2]


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_extend_selection_on_error_long_error_does_not_raise_contract_error(mock_create_client, mock_stream_completion, mock_msgbox):
    from plugin.framework.deal_shim import DEAL_MAX_MSGID
    from plugin.framework.errors import format_error_message

    save({'extend_selection_max_tokens': 100, 'doc.agent_edit_review_mode': 'none', 'additional_instructions': ''})
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    selection = MagicMock()
    selection.getByIndex.return_value = MagicMock()
    model.CurrentController.getSelection.return_value = selection

    long_err = ValueError("x" * (DEAL_MAX_MSGID + 50))
    with patch("plugin.writer.editselection.visible_range_text", return_value="some text"):
        do_extend_selection(ctx, model)
        on_error_fn = _stream_completion_args(mock_stream_completion)["on_error_fn"]
        on_error_fn(long_err)
        mock_msgbox.assert_called_once()
        assert mock_msgbox.call_args.args[2] == format_error_message(long_err)


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_edit_selection_on_error_long_error_does_not_raise_contract_error(mock_create_client, mock_stream_completion, mock_msgbox):
    from plugin.framework.deal_shim import DEAL_MAX_MSGID
    from plugin.framework.errors import format_error_message

    save({'edit_selection_max_new_tokens': 100, 'doc.agent_edit_review_mode': 'none', 'additional_instructions': ''})
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    selection = MagicMock()
    selection.getByIndex.return_value = MagicMock()
    model.CurrentController.getSelection.return_value = selection

    long_err = ValueError("x" * (DEAL_MAX_MSGID + 50))
    with patch("plugin.writer.editselection.visible_range_text", return_value="some text"), \
         patch("plugin.writer.editselection.prompt_for_edit_instructions", return_value=("make it better", "")):
        do_edit_selection(ctx, model)
        on_error_fn = _stream_completion_args(mock_stream_completion)["on_error_fn"]
        on_error_fn(long_err)
        mock_msgbox.assert_called_once()
        assert mock_msgbox.call_args.args[2] == format_error_message(long_err)


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.visible_range_text")
def test_extend_selection_none_selection_shows_message_and_returns(mock_get_str, mock_msgbox):
    ctx = MagicMock()
    model = MagicMock()
    model.CurrentController.getSelection.return_value = None

    do_extend_selection(ctx, model)

    mock_msgbox.assert_called_once()
    mock_get_str.assert_not_called()


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.visible_range_text")
def test_edit_selection_none_selection_shows_message_and_returns(mock_get_str, mock_msgbox):
    ctx = MagicMock()
    model = MagicMock()
    model.CurrentController.getSelection.return_value = None

    do_edit_selection(ctx, model)

    mock_msgbox.assert_called_once()
    mock_get_str.assert_not_called()


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.prompt_for_edit_instructions")
@patch("plugin.writer.editselection.visible_range_text", return_value="")
def test_edit_selection_empty_text_shows_message_before_prompt(mock_get_str, mock_prompt, mock_msgbox):
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "something"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    do_edit_selection(ctx, model)

    mock_msgbox.assert_called_once()
    mock_prompt.assert_not_called()


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
@patch("plugin.writer.editselection.msgbox")
def test_edit_selection_preset_whole_body_without_select_first_msgbox(
    mock_msgbox, mock_create_client, mock_stream,
):
    save({"edit_selection_max_new_tokens": 100, "doc.agent_edit_review_mode": "none", "additional_instructions": ""})
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    body = MagicMock()
    cursor = MagicMock()
    body.createTextCursor.return_value = cursor
    model.getText.return_value = body
    model.CurrentController.getSelection.return_value = None

    with patch("plugin.writer.editselection.selected_text_range", return_value=None), \
         patch("plugin.writer.editselection.visible_range_text", return_value="Para one\nPara two"), \
         patch("plugin.writer.editselection.normalize_linebreaks", return_value="Para one\nPara two"), \
         patch("plugin.writer.editselection.refuse_streamed_selection"), \
         patch("plugin.writer.editselection.review_recording_enabled", return_value=False), \
         patch("plugin.writer.editselection.get_config", return_value=100), \
         patch("plugin.writer.editselection.WriterStreamedRewriteSession") as session_cls:
        do_edit_selection(
            ctx,
            model,
            preset_instruction="Proofread",
            allow_whole_document=True,
        )

    mock_msgbox.assert_not_called()
    assert mock_stream.called
    prompt = _stream_completion_args(mock_stream)["prompt"]
    assert "Para one\nPara two" in prompt
    assert session_cls.call_args.kwargs.get("preserve_paragraph_breaks") is True


def _run_preset_whole_body(
    mock_msgbox, mock_create_client, mock_stream, visible_text: str, instruction: str,
):
    save({"edit_selection_max_new_tokens": 100, "doc.agent_edit_review_mode": "none", "additional_instructions": ""})
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    body = MagicMock()
    body.createTextCursor.return_value = MagicMock()
    model.getText.return_value = body
    model.CurrentController.getSelection.return_value = None

    with patch("plugin.writer.editselection.selected_text_range", return_value=None), \
         patch("plugin.writer.editselection.visible_range_text", return_value=visible_text), \
         patch("plugin.writer.editselection.normalize_linebreaks", return_value=visible_text), \
         patch("plugin.writer.editselection.refuse_streamed_selection"), \
         patch("plugin.writer.editselection.review_recording_enabled", return_value=False), \
         patch("plugin.writer.editselection.get_config", return_value=100), \
         patch("plugin.writer.editselection.WriterStreamedRewriteSession") as session_cls:
        do_edit_selection(
            ctx,
            model,
            preset_instruction=instruction,
            allow_whole_document=True,
        )
    return session_cls


@pytest.mark.parametrize(
    ("cmd_name", "instruction"),
    [
        ("proofread", "Fix spelling, grammar, and punctuation only. Do not change style, tone, or meaning."),
        ("shorten", "Make the text shorter while preserving the meaning."),
        ("expand", "Expand the text with more detail and clarity."),
        ("tone", "Rewrite the text to match this tone or style: formal"),
    ],
)
@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
@patch("plugin.writer.editselection.msgbox")
def test_edit_selection_preset_whole_body_blank_paragraphs_prompt_and_flag(
    mock_msgbox, mock_create_client, mock_stream, cmd_name: str, instruction: str,
):
    session_cls = _run_preset_whole_body(
        mock_msgbox, mock_create_client, mock_stream, "Title\n\nPara one\n\nPara two", instruction,
    )
    mock_msgbox.assert_not_called()
    assert mock_stream.called
    prompt = _stream_completion_args(mock_stream)["prompt"]
    assert "keep each empty paragraph as a blank line" in prompt
    assert session_cls.call_args.kwargs.get("preserve_paragraph_breaks") is True
    assert session_cls.call_args.kwargs.get("keep_blank_paragraphs") is True


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
@patch("plugin.writer.editselection.msgbox")
def test_edit_selection_preset_whole_body_no_blank_paragraphs_keeps_flag_false(
    mock_msgbox, mock_create_client, mock_stream,
):
    session_cls = _run_preset_whole_body(
        mock_msgbox, mock_create_client, mock_stream, "Para one\nPara two", "Proofread",
    )
    mock_msgbox.assert_not_called()
    prompt = _stream_completion_args(mock_stream)["prompt"]
    assert "keep each empty paragraph as a blank line" not in prompt
    assert session_cls.call_args.kwargs.get("preserve_paragraph_breaks") is True
    assert session_cls.call_args.kwargs.get("keep_blank_paragraphs") is False


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
@patch("plugin.writer.editselection.msgbox")
def test_edit_selection_preset_whole_body_only_blank_paragraphs_refused(
    mock_msgbox, mock_create_client, mock_stream,
):
    _run_preset_whole_body(
        mock_msgbox, mock_create_client, mock_stream, "\n\n", "Proofread",
    )
    mock_msgbox.assert_called_once()
    assert mock_msgbox.call_args[0][2] == "The document is empty."
    mock_stream.assert_not_called()


@patch("plugin.writer.editselection.create_validated_client")
def test_edit_selection_preset_length_empty_notifies_sidebar(mock_create_client):
    import json

    from plugin.framework.client.llm_client import LlmClient
    from plugin.tests.testing_utils import MockContext, create_mock_http_response

    save({"chatbot.edit_selection_max_new_tokens": 100, "doc.agent_edit_review_mode": "none", "additional_instructions": ""})
    ctx = MockContext()
    client = LlmClient({"endpoint": "https://api.openai.com", "api_key": "sk-test", "model": "gpt-4"}, ctx)
    mock_create_client.return_value = client
    model = MagicMock()
    text_range = MagicMock()
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection
    sidebar_lines: list[str] = []
    session_inst = MagicMock()
    session_inst.generated_text = ""
    session_inst.finish.return_value = None
    session_inst.doc = model

    sse_lines = [
        f'data: {json.dumps({"choices": [{"finish_reason": "length", "delta": {}}]})}'.encode(),
        b"data: [DONE]\n\n",
    ]
    resp = create_mock_http_response(sse_lines=sse_lines)

    def sync_run_stream(
        ctx_arg,
        client_arg,
        prompt,
        system_prompt,
        max_tokens,
        apply_chunk_fn,
        on_done_fn,
        on_error_fn,
        **kwargs,
    ):
        completion_out = kwargs.get("completion_out")
        finish = client_arg.stream_completion(
            prompt,
            system_prompt,
            max_tokens,
            append_callback=lambda t: apply_chunk_fn(t, False),
            cancel=kwargs.get("cancel"),
        )
        if completion_out is not None:
            completion_out["finish_reason"] = finish
        on_done_fn()

    with (
        patch("plugin.writer.editselection.visible_range_text", return_value="orig"),
        patch("plugin.writer.editselection.WriterStreamedRewriteSession", return_value=session_inst),
        patch("plugin.chatbot.selection.run_stream_completion_async", side_effect=sync_run_stream),
        patch("http.client.HTTPSConnection") as mock_https,
    ):
        mock_conn = MagicMock()
        mock_https.return_value = mock_conn
        mock_conn.getresponse.return_value = resp
        do_edit_selection(
            ctx,
            model,
            preset_instruction="shorten",
            sidebar_notify=sidebar_lines.append,
        )

    assert sidebar_lines


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.prompt_for_edit_instructions")
@patch("plugin.writer.editselection.create_validated_client", return_value=None)
def test_edit_selection_no_client_skips_prompt(mock_create_client, mock_prompt, mock_stream):
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "orig"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="orig"):
        do_edit_selection(ctx, model)

    mock_prompt.assert_not_called()
    mock_stream.assert_not_called()


@patch("plugin.writer.editselection.msgbox")
@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.visible_range_text", return_value="")
def test_extend_selection_empty_text_shows_message(mock_get_str, mock_stream, mock_msgbox):
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "something"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    do_extend_selection(ctx, model)

    mock_msgbox.assert_called_once()
    mock_stream.assert_not_called()


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_extend_selection_uses_extend_system_prompt(mock_create_client, mock_stream):
    save({
        "extend_selection_max_tokens": 100,
        "doc.agent_edit_review_mode": "none",
        "additional_instructions": "chat extra",
        "extend_selection_system_prompt": "extend sys",
    })
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "hello selection"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="hello selection"):
        do_extend_selection(ctx, model)

    assert mock_stream.called
    assert _stream_completion_args(mock_stream)["prompt"] == "hello selection"
    assert _stream_completion_args(mock_stream)["system_prompt"] == "extend sys"


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_edit_selection_uses_edit_system_prompt(mock_create_client, mock_stream):
    save({
        "edit_selection_max_new_tokens": 100,
        "doc.agent_edit_review_mode": "none",
        "additional_instructions": "chat extra",
        "edit_selection_system_prompt": "edit sys",
    })
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "hello selection"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="hello selection"), \
         patch("plugin.writer.editselection.prompt_for_edit_instructions", return_value=("shorter", "")):
        do_edit_selection(ctx, model)

    assert mock_stream.called
    assert _stream_completion_args(mock_stream)["system_prompt"] == "edit sys"


@patch("plugin.writer.editselection.stream_completion")
@patch("plugin.writer.editselection.create_validated_client")
def test_edit_selection_dialog_extras_win_over_config(mock_create_client, mock_stream):
    save({
        "edit_selection_max_new_tokens": 100,
        "doc.agent_edit_review_mode": "none",
        "additional_instructions": "chat extra",
        "edit_selection_system_prompt": "edit sys",
    })
    mock_create_client.return_value = MagicMock()
    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "hello selection"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    with patch("plugin.writer.editselection.visible_range_text", return_value="hello selection"), \
         patch("plugin.writer.editselection.prompt_for_edit_instructions", return_value=("shorter", "dialog extra")):
        do_edit_selection(ctx, model)

    assert mock_stream.called
    assert _stream_completion_args(mock_stream)["system_prompt"] == "dialog extra"


def test_extend_selection_stop_scope_finishes_and_appends():
    import threading
    import time
    from types import SimpleNamespace
    from plugin.framework.send_cancellation import SendCancellation

    save({
        "extend_selection_max_tokens": 100,
        "doc.agent_edit_review_mode": "none",
        "additional_instructions": "",
    })

    scope = SendCancellation()
    chunk_queued = threading.Event()

    class FakeClient:
        def __init__(self) -> None:
            self.stopped = False

        def stop(self) -> None:
            self.stopped = True

        def stream_completion(self, prompt, system_prompt, max_tokens, **kwargs):
            append_cb = kwargs["append_callback"]
            append_cb("CHUNK")
            chunk_queued.set()
            deadline = time.monotonic() + 5.0
            cancel = kwargs.get("cancel")
            while cancel is not None and not cancel.is_cancelled():
                if time.monotonic() > deadline:
                    raise TimeoutError("Cancel deadline exceeded")
                time.sleep(0.01)
            return "stop"

    fake_client = FakeClient()

    def side_canceller():
        if chunk_queued.wait(timeout=5.0):
            scope.cancel()

    canceller_thread = threading.Thread(target=side_canceller)
    canceller_thread.start()

    ctx = MagicMock()
    model = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "orig"
    selection = MagicMock()
    selection.getCount.return_value = 1
    selection.getByIndex.return_value = text_range
    model.CurrentController.getSelection.return_value = selection

    call_order: list[str] = []
    session = MagicMock()
    session.doc = model
    session.generated_text = "CHUNK"

    def _append(text: str) -> None:
        call_order.append("append_chunk")

    def _finish() -> str:
        call_order.append("finish")
        return ""

    def _abort() -> None:
        call_order.append("abort_and_restore")

    session.append_chunk.side_effect = _append
    session.finish.side_effect = _finish
    session.abort_and_restore.side_effect = _abort

    fake_host = SimpleNamespace(
        _send_cancellation=scope,
        sidebar_state=SimpleNamespace(send=SimpleNamespace(is_busy=True, is_recording=False)),
    )

    with patch("plugin.writer.editselection.create_validated_client", return_value=fake_client), \
         patch("plugin.writer.editselection.visible_range_text", return_value="orig"), \
         patch("plugin.writer.editselection.WriterStreamedAppendSession", return_value=session):
        do_extend_selection(ctx, model, host=fake_host)

    canceller_thread.join(timeout=5.0)

    assert fake_client.stopped is True
    assert call_order == ["append_chunk", "finish"]
    assert not session.abort_and_restore.called


def test_collapsed_caret_inside_insertion_is_not_refused_as_selection():
    from plugin.writer import editselection as es

    # Collapsed caret covering an Insert redline (compareRegionStarts == 0).
    caret_text = MagicMock()
    caret_pos = MagicMock()
    caret_pos.getText.return_value = caret_text
    caret_pos.supportsService.return_value = False
    caret_text.compareRegionStarts.side_effect = lambda a, b: 0 if a is caret_pos and b is caret_pos else 0
    caret = MagicMock()
    caret.getText.return_value = caret_text
    caret.getStart.return_value = caret_pos
    caret.getEnd.return_value = caret_pos
    caret.createEnumeration.return_value = MagicMock(hasMoreElements=MagicMock(return_value=False))

    rl = MagicMock()
    rl.getPropertyValue.side_effect = lambda k: {
        "RedlineStart": caret_pos,
        "RedlineEnd": caret_pos,
        "RedlineType": "Insert",
    }[k]
    redlines = MagicMock()
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = MagicMock(
        hasMoreElements=MagicMock(side_effect=[True, False]),
        nextElement=MagicMock(return_value=rl),
    )

    body_rl = MagicMock()
    body_rl.getPropertyValue.side_effect = lambda k: {
        "RedlineStart": caret_pos,
        "RedlineEnd": caret_pos,
        "RedlineType": "Insert",
    }[k]
    body_cursor = MagicMock()
    body_cursor.getText.return_value = caret_text
    body_cursor.getStart.return_value = MagicMock()
    body_cursor.getEnd.return_value = MagicMock()
    # Body cursor is non-collapsed (compareRegionStarts != 0) and covered by Insert.
    caret_text.compareRegionStarts.side_effect = lambda a, b: 0 if a is b else 1
    caret_text.compareRegionEnds.return_value = 0

    model = MagicMock()
    model.getRedlines.return_value = redlines
    model.getText.return_value.createTextCursor.return_value = body_cursor
    ctx = MagicMock()

    with patch("plugin.writer.editselection.selected_text_range", return_value=caret), \
         patch("plugin.writer.editselection.visible_range_text", return_value=""), \
         patch("plugin.writer.editselection.msgbox") as mock_msgbox:
        # Plain Extend Selection shows "Select text first" (not tracked-changes refusal).
        es.do_extend_selection(ctx, model)
        assert mock_msgbox.call_count == 1
        assert "Select text first" in mock_msgbox.call_args[0][2]

        # Preset with allow_whole_document falls through to _whole_body_target and shows 1 message.
        mock_msgbox.reset_mock()
        redlines.createEnumeration.return_value = MagicMock(
            hasMoreElements=MagicMock(side_effect=[True, False]),
            nextElement=MagicMock(return_value=body_rl),
        )
        es.do_edit_selection(ctx, model, preset_instruction="Fix", allow_whole_document=True)
        assert mock_msgbox.call_count == 1
        assert "tracked" in mock_msgbox.call_args[0][2].lower()


def test_do_extend_selection_refuses_deletion_only_without_writing(monkeypatch):
    text_range = RedlineCursor([
        Paragraph([
            Portion("Redline", "Delete"),
            Portion("Text", text="gone"),
            Portion("Redline", "Delete"),
        ])
    ])
    doc = MenuDoc(text_range, recording=True)
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_extend_selection(object(), doc)

    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TRACKED_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_do_edit_selection_refuses_tracked_insert_before_prompt(monkeypatch):
    text_range = tracked_cursor("Insert")
    doc = MenuDoc(text_range, recording=True)
    messages = []
    prompts = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(
        editselection,
        "prompt_for_edit_instructions",
        lambda *args, **kwargs: prompts.append(args) or ("x", ""),
    )
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert prompts == []
    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TRACKED_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []


def test_do_edit_selection_shows_table_message(monkeypatch):
    class _TableNode:
        def supportsService(self, name):
            return name == "com.sun.star.text.TextTable"

        def getPropertyValue(self, name):
            raise RuntimeError("no %s" % name)

    text_range = RedlineCursor([_TableNode()])
    doc = MenuDoc(text_range, recording=True)
    messages = []
    prompts = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(
        editselection,
        "prompt_for_edit_instructions",
        lambda *args, **kwargs: prompts.append(args) or ("x", ""),
    )
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert prompts == []
    assert streams == []
    assert len(messages) == 1
    assert messages[0][2] == TABLE_SELECTION_MESSAGE
    assert text_range.set_calls == []
    assert doc.writes == []


def test_do_extend_selection_clean_range_still_streams(monkeypatch):
    text_range = MutableTextRange(None, "Hello")
    doc = MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: "")
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_extend_selection(object(), doc)

    assert messages == []
    assert len(streams) == 1
    assert text_range._buf.text == "Hello"
    assert doc.props["RecordChanges"] is False


def test_do_edit_selection_clean_range_still_clears_and_streams(monkeypatch):
    text_range = MutableTextRange(None, "Hello")
    doc = MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "prompt_for_edit_instructions", lambda *args, **kwargs: ("shorter", ""))
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)
    monkeypatch.setattr(editselection, "stream_completion", lambda *args, **kwargs: streams.append(args))

    editselection.do_edit_selection(object(), doc)

    assert messages == []
    assert len(streams) == 1
    assert text_range._buf.text == ""


@pytest.mark.parametrize(
    ("entry_fn", "expected_text"),
    [
        pytest.param(editselection.do_extend_selection, "Hellomore", id="extend_selection"),
        pytest.param(editselection.do_edit_selection, "more", id="edit_selection"),
    ],
)
def test_selection_edit_entry_observes_stop_checker(monkeypatch, entry_fn, expected_text):
    text_range = MutableTextRange(None, "Hello")
    doc = MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []
    streams = []
    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "prompt_for_edit_instructions", lambda *args, **kwargs: ("shorter", ""))
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)

    class _Ctx:
        def stop_checker(self) -> bool:
            return True

    def stream_completion_mock(*args, **kwargs):
        streams.append(args)
        assert "stop_checker" not in kwargs
        apply_chunk = args[5]
        # Stop does not drop a chunk already in hand (#1273).
        apply_chunk("more")

    monkeypatch.setattr(editselection, "stream_completion", stream_completion_mock)

    entry_fn(_Ctx(), doc)

    assert len(streams) == 1
    assert text_range._buf.text == expected_text


def test_do_extend_selection_failure_visible(monkeypatch):
    text_range = MutableTextRange(None, "Hello")
    doc = MenuDoc(text_range, recording=False)
    text_range._buf.doc = doc
    messages = []

    monkeypatch.setattr(editselection, "msgbox", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(editselection, "get_config", lambda key: "")
    monkeypatch.setattr(editselection, "get_current_endpoint", lambda: "ep")
    monkeypatch.setattr(editselection, "update_lru_history", lambda *args, **kwargs: None)
    monkeypatch.setattr(editselection, "get_config", lambda key: 20)
    monkeypatch.setattr(editselection, "get_text_model", lambda: "model")
    monkeypatch.setattr(editselection, "create_validated_client", lambda *args, **kwargs: object())
    monkeypatch.setattr(editselection, "review_recording_enabled", lambda: False)

    def stream_completion_mock(ctx, client, prompt, system_prompt, max_tokens, apply_chunk, on_done, on_error, stop_checker=None, **_unused):
        on_error(ValueError("simulated stream failure"))

    monkeypatch.setattr(editselection, "stream_completion", stream_completion_mock)

    editselection.do_extend_selection(object(), doc)

    assert len(messages) == 1
    assert "simulated stream failure" in messages[0][2]
