"""Pure unit tests for ChatSession message/history rules (no UNO)."""

import json
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.chat_session import (
    ChatSession,
    fold_transcript_chunk,
    history_save_failed_text,
    session_history_items,
    strip_legacy_document_suffix,
)
from plugin.framework.client.shim_helpers import (
    SNAPSHOT_HEADER,
    snapshot_text,
)
from plugin.framework.errors import WriterAgentException


def test_init_with_system_prompt_sets_system_message():
    session = ChatSession(system_prompt="You are helpful.")
    assert len(session.messages) == 1
    assert session.messages[0] == {"role": "system", "content": "You are helpful."}
    assert session.base_system_prompt == "You are helpful."
    assert session.document_context == ""
    assert session.compaction is None
    assert session.history_notice == ""


def test_init_without_system_prompt_leaves_messages_empty():
    session = ChatSession()
    assert session.messages == []
    assert session.base_system_prompt == ""


def test_set_system_context_inserts_and_replaces():
    session = ChatSession()
    session.set_system_context("Base", "Doc body")
    assert session.messages[0]["role"] == "system"
    assert session.messages[0]["content"] == "Base"
    assert session.document_context == "Doc body"

    session.add_user_message("hi")
    session.set_system_context("Base2", "Other")
    assert session.messages[0]["content"] == "Base2"
    assert session.document_context == "Other"
    assert session.messages[1]["role"] == "user"


def test_set_system_context_clears_document_block():
    session = ChatSession(system_prompt="Base")
    session.set_system_context("Base", "Doc body")
    assert session.messages[0]["content"] == "Base"
    assert session.document_context == "Doc body"

    session.set_system_context("Base", "")
    assert session.messages[0]["content"] == "Base"
    assert session.document_context == ""


def test_add_assistant_message_replaces_open_transcript_row():
    """The streamed paint row is not a second copy of the committed answer."""
    session = ChatSession(system_prompt="Sys")
    session.messages.append({"role": "assistant", "content": "stream", "_open_transcript": True})
    session.add_assistant_message(content="<p>final</p>")
    assistant = [message for message in session.messages if message["role"] == "assistant"]
    assert assistant == [{"role": "assistant", "content": "<p>final</p>"}]


def test_add_message_shapes():
    session = ChatSession(system_prompt="Sys")
    session.add_user_message("hello")
    session.add_assistant_message(
        content="world",
        tool_calls=[{"id": "t1", "function": {"name": "ping"}}],
        reasoning_replay={"reasoning_content": "think"},
    )
    session.add_assistant_message()
    session.add_tool_result("t1", '{"ok": true}')

    assert session.messages[1] == {"role": "user", "content": "hello"}
    assistant = session.messages[2]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "world"
    assert assistant["tool_calls"] == [{"id": "t1", "function": {"name": "ping"}}]
    assert assistant["reasoning_content"] == "think"
    assert session.messages[3] == {"role": "assistant", "content": ""}
    assert session.messages[4] == {
        "role": "tool",
        "tool_call_id": "t1",
        "content": '{"ok": true}',
    }


def test_persist_rules_with_mock_db():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-1")

    mock_db.replace_messages.assert_called_once_with([{"role": "system", "content": "Sys"}])
    mock_db.reset_mock()

    session.add_user_message("u")
    session.add_assistant_message(content="a", tool_calls=[{"id": "t1"}])
    session.add_assistant_message(tool_calls=[{"id": "t2"}])
    session.add_tool_result("t1", "tool-out")

    assert mock_db.add_message.call_args_list == [
        (("user", "u"),),
        (("assistant", "a"),),
    ]
    # Tool results stay in-memory only.
    assert not any(c.args and c.args[0] == "tool" for c in mock_db.add_message.call_args_list)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(json.JSONDecodeError("bad", "doc", 0), id="json_decode_error"),
        pytest.param(OSError("disk"), id="oserror"),
    ],
)
def test_load_failure_does_not_seed_system_row(exc):
    mock_db = MagicMock()
    mock_db.get_messages.side_effect = exc
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-fail")

    assert session.messages == []
    assert session.history_notice == ""
    mock_db.add_message.assert_not_called()


def test_corrupt_json_history_warns_on_first_write(tmp_path):
    """A corrupt JSONHistory file stays untouched and the first write shows the save warning."""
    from plugin.chatbot.history_db import JSONHistory

    db_path = str(tmp_path / "writeragent_history.db")
    history = JSONHistory("sid-corrupt-json", db_path)
    with open(history.file_path, "w", encoding="utf-8") as handle:
        handle.write("{corrupt")

    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=history):
        session = ChatSession(system_prompt="Sys", session_id="sid-corrupt-json")

    assert session.history_notice == ""
    session.add_user_message("hello")

    assert Path(history.file_path).read_text(encoding="utf-8") == "{corrupt"
    assert session.db is None
    assert session.history_notice == history_save_failed_text()
    assert session.messages[-1] == {"role": "user", "content": "hello"}


def test_clear_resets_messages_and_document_context():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-clear")

    session.set_system_context("Sys", "Doc")
    session.add_user_message("keep me not")
    mock_db.reset_mock()

    session.compaction = object()

    session.clear()

    assert session.document_context == ""
    assert session.compaction is None

    assert len(session.messages) == 1
    assert session.messages[0] == {"role": "system", "content": "Sys"}
    mock_db.replace_messages.assert_called_once_with([{"role": "system", "content": "Sys"}])


def test_history_load_uses_persisted_messages():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = [
        {"role": "system", "content": "Loaded sys"},
        {"role": "user", "content": "prior"},
    ]
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Ignored when history present", session_id="sid-load")

    assert session.db is mock_db
    assert session.messages == [
        {"role": "system", "content": "Loaded sys"},
        {"role": "user", "content": "prior"},
    ]
    mock_db.add_message.assert_not_called()


def test_refresh_document_context_sets_prompt_and_excerpt():
    session = ChatSession(system_prompt="stale")
    session.add_user_message("prior")
    model = MagicMock()
    ctx = MagicMock()

    with (
        patch("plugin.doc.document_helpers.get_document_context_for_chat", return_value="DOC BODY"),
        patch("plugin.framework.prompts.get_chat_system_prompt_for_document", return_value="FRESH PROMPT"),
        patch("plugin.framework.config.get_config", return_value="extra notes"),
    ):
        session.refresh_document_context(model, ctx)

    assert session.base_system_prompt == "FRESH PROMPT"
    assert session.document_context == "DOC BODY"
    assert session.messages[0]["content"] == "FRESH PROMPT"
    assert session.messages[1]["role"] == "user"


def test_history_load_failure_still_applies_system_prompt():
    from plugin.chatbot.chat_session import history_open_failed_text
    from plugin.chatbot.rich_text_paste import plain_transcript_text

    with patch(
        "plugin.chatbot.chat_session.get_chat_history",
        side_effect=WriterAgentException("db down"),
    ):
        session = ChatSession(system_prompt="Fallback sys", session_id="sid-fail")

    assert session.db is None
    assert session.messages == [{"role": "system", "content": "Fallback sys"}]
    notice = history_open_failed_text()
    assert session.history_notice == notice
    assert session.history_notice != ""
    assert session_history_items(session) == [("assistant", notice)]
    assert notice in plain_transcript_text(session)
    assert not any(notice in str(m.get("content", "")) for m in session.messages_for_request())

    session.clear()
    assert session.history_notice == notice
    assert session_history_items(session) == [("assistant", notice)]
    assert session.messages == [{"role": "system", "content": "Fallback sys"}]


def test_failed_history_open_without_prompt_still_notices():
    from plugin.chatbot.chat_session import history_open_failed_text
    from plugin.chatbot.rich_text_paste import plain_transcript_text

    with patch(
        "plugin.chatbot.chat_session.get_chat_history",
        side_effect=OSError("disk fault"),
    ):
        session = ChatSession(session_id="sid")

    assert session.db is None
    assert session.messages == []
    notice = history_open_failed_text()
    assert session.history_notice == notice
    assert session.history_notice != ""
    assert session_history_items(session) == [("assistant", notice)]
    assert notice in plain_transcript_text(session)


def test_set_system_context_missing_role_inserts_system():
    session = ChatSession()
    session.messages = [{"content": "orphan"}]
    session.set_system_context("Base", "Doc")
    assert session.messages[0]["role"] == "system"
    assert session.messages[0]["content"] == "Base"
    assert session.document_context == "Doc"
    assert session.messages[1] == {"content": "orphan"}

    session.set_system_context("Base", "Doc2")
    assert session.messages[0]["role"] == "system"
    assert session.messages[0]["content"] == "Base"
    assert session.document_context == "Doc2"
    assert session.messages[1] == {"content": "orphan"}


def test_set_system_context_nondict_first_row_inserts_system():
    session = ChatSession()
    session.messages = ["nope"]
    session.set_system_context("Base", "")
    assert session.messages[0] == {"role": "system", "content": "Base"}
    assert session.messages[1] == "nope"


def test_messages_for_request_user_send_stable_prefix():
    session = ChatSession(system_prompt="Base system")
    session.add_user_message("Hello AI")
    session.document_context = "Doc state 1"
    req1 = session.messages_for_request()

    session.add_assistant_message("Hello! How can I help you?")
    session.add_user_message("Second user prompt")
    session.document_context = "Doc state 2 (selected text changed)"
    req2 = session.messages_for_request()

    assert req1[0] == req2[0]  # Base system unchanged
    assert req2[1] == session.messages[1]  # Earlier user message in req2 is the committed history turn
    assert req2[1]["content"] == "Hello AI"
    # Trailing user message in req1 has tail folded in
    assert req1[-1]["role"] == "user"
    assert req1[-1]["content"][0]["text"] == "Hello AI"
    assert snapshot_text("Doc state 1") in req1[-1]["content"][1]["text"]
    # Trailing user message in req2 has second tail folded in
    assert req2[-1]["role"] == "user"
    assert req2[-1]["content"][0]["text"] == "Second user prompt"
    assert snapshot_text("Doc state 2 (selected text changed)") in req2[-1]["content"][1]["text"]

    # Stored user message content is still the original string
    assert session.messages[1]["content"] == "Hello AI"


def test_messages_for_request_tail_is_snapshot_only():
    """Date and memory live in the system prompt; request_tail is document snapshot only."""
    session = ChatSession(system_prompt="Base system")
    session.add_user_message("Hello")
    session.document_context = "Active document text"

    req = session.messages_for_request()
    # Trailing folded block contains only document snapshot
    content_blocks = req[-1]["content"]
    assert isinstance(content_blocks, list)
    assert len(content_blocks) == 2
    assert content_blocks[0] == {"type": "text", "text": "Hello"}
    assert content_blocks[1]["text"] == "\n\n" + snapshot_text("Active document text")
    assert "Today's date is" not in content_blocks[1]["text"]
    assert "[USER PROFILE / MEMORY]" not in content_blocks[1]["text"]


def test_request_snapshot_is_separated_from_user_text():
    """Templates that join text parts with no separator must not glue user words to the snapshot header."""
    session = ChatSession(system_prompt="Base system")
    session.add_user_message("Hello")
    session.document_context = "Doc"

    req = session.messages_for_request()
    assert "".join(p["text"] for p in req[-1]["content"]) == "Hello\n\n" + snapshot_text("Doc")


def test_messages_for_request_never_has_adjacent_user_messages():
    """Strict alternating-role templates (Gemma, Mistral on LM Studio, llama.cpp, vLLM)
    fail if two user messages are adjacent. Folding guarantees no adjacent user messages."""
    def assert_no_adjacent_user(msgs):
        for idx in range(len(msgs) - 1):
            assert not (msgs[idx].get("role") == "user" and msgs[idx + 1].get("role") == "user"), (
                f"Adjacent user messages at index {idx} and {idx + 1}: {msgs[idx]} and {msgs[idx + 1]}"
            )

    # 1. Single user send with document context
    s1 = ChatSession(system_prompt="System")
    s1.add_user_message("Query 1")
    s1.document_context = "Doc A"
    req1 = s1.messages_for_request()
    assert_no_adjacent_user(req1)
    assert [m["role"] for m in req1] == ["system", "user"]

    # 2. Multi-turn conversation with document context
    s1.add_assistant_message("Answer 1")
    s1.add_user_message("Query 2")
    s1.document_context = "Doc B"
    req2 = s1.messages_for_request()
    assert_no_adjacent_user(req2)
    assert [m["role"] for m in req2] == ["system", "user", "assistant", "user"]

    # 3. Mid tool loop (user, assistant tool_calls, tool result) with document context
    s1.add_assistant_message(tool_calls=[{"id": "c1", "function": {"name": "lookup"}}])
    s1.add_tool_result("c1", "found result")
    s1.document_context = "Doc C"
    req3 = s1.messages_for_request()
    assert_no_adjacent_user(req3)
    assert [m["role"] for m in req3] == ["system", "user", "assistant", "user", "assistant", "tool"]

    # 4. Without document context
    s2 = ChatSession(system_prompt="System")
    s2.add_user_message("No doc query")
    s2.document_context = ""
    req4 = s2.messages_for_request()
    assert_no_adjacent_user(req4)
    assert [m["role"] for m in req4] == ["system", "user"]
    # Consistent shape: newest user turn is always a list of content blocks
    assert isinstance(req4[-1]["content"], list)
    assert req4[-1]["content"] == [{"type": "text", "text": "No doc query"}]


def test_messages_for_request_tool_loop_stable_prefix():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Base system", session_id="sid-prefix")
    mock_db.reset_mock()

    session.add_user_message("Do math")
    session.document_context = "Doc 1"
    assert session.messages_for_request()

    # Append assistant tool call and tool result
    session.add_assistant_message(tool_calls=[{"id": "c1", "function": {"name": "calc"}}])
    session.add_tool_result("c1", "42")
    session.document_context = "Doc 2"
    req_tool1 = session.messages_for_request()

    # The payload's last message is the tool result with snapshot folded in
    assert req_tool1[-1]["role"] == "tool"
    assert req_tool1[-1]["tool_call_id"] == "c1"
    assert isinstance(req_tool1[-1]["content"], str)
    assert req_tool1[-1]["content"].startswith("42")
    assert snapshot_text("Doc 2") in req_tool1[-1]["content"]
    # The messages before it equal the stored history
    assert req_tool1[:-1] == session.messages[:-1]
    # The stored tool result content in session.messages is unchanged
    assert session.messages[-1]["content"] == "42"
    # The stored user content is still the original string, not the first snapshot
    assert session.messages[1]["content"] == "Do math"

    # A further tool row plus another excerpt:
    session.add_assistant_message(tool_calls=[{"id": "c2", "function": {"name": "calc2"}}])
    session.add_tool_result("c2", "84")
    session.document_context = "Doc 3"
    req_tool2 = session.messages_for_request()

    assert req_tool2[-1]["role"] == "tool"
    assert req_tool2[-1]["tool_call_id"] == "c2"
    assert isinstance(req_tool2[-1]["content"], str)
    assert snapshot_text("Doc 3") in req_tool2[-1]["content"]
    assert session.messages[-1]["content"] == "84"
    # Shared prefix (all messages before the last tool result) is byte-identical across rounds
    assert req_tool2[: len(req_tool1) - 1] == req_tool1[:-1]

    # After those calls, session.messages has no SNAPSHOT_HEADER, date line, or memory block
    for m in session.messages:
        content_str = str(m.get("content") or "")
        assert SNAPSHOT_HEADER not in content_str
        assert "Today's date is" not in content_str
        assert "[USER PROFILE / MEMORY]" not in content_str

    # A mock DB's add_message / replace_messages were not called with that header
    for call in mock_db.add_message.call_args_list:
        for arg in call.args:
            assert SNAPSHOT_HEADER not in str(arg)
            assert "Today's date is" not in str(arg)
            assert "[USER PROFILE / MEMORY]" not in str(arg)
    for call in mock_db.replace_messages.call_args_list:
        for arg in call.args:
            assert SNAPSHOT_HEADER not in str(arg)
            assert "Today's date is" not in str(arg)
            assert "[USER PROFILE / MEMORY]" not in str(arg)


def test_messages_for_request_multimodal_user_list_unchanged():
    session = ChatSession(system_prompt="Base system")
    multimodal_content = [
        {"type": "text", "text": "Describe this image:"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,123"}},
    ]
    session.add_user_message(multimodal_content)
    session.document_context = "Doc 1"

    req1 = session.messages_for_request()
    assert req1[1]["role"] == "user"
    assert len(req1[1]["content"]) == 3
    assert req1[1]["content"][0] == multimodal_content[0]
    assert req1[1]["content"][1] == multimodal_content[1]
    assert snapshot_text("Doc 1") in req1[1]["content"][2]["text"]

    session.add_assistant_message("This is a chart.")
    session.add_user_message("Second question")
    req2 = session.messages_for_request()

    # The stored multimodal user list is unchanged on the next request
    assert req2[1]["content"] == multimodal_content
    assert session.messages[1]["content"] == multimodal_content
    # Second turn has its own folded tail
    assert req2[-1]["role"] == "user"
    assert req2[-1]["content"][0]["text"] == "Second question"


def test_history_load_strips_legacy_document_suffix_with_inner_end_doc():
    legacy_content = (
        "Base\n\n[DOCUMENT CONTENT]\n"
        "[DOCUMENT START]\nhello\n[END DOCUMENT]\nSECRET\n[END DOCUMENT]"
    )
    mock_db = MagicMock()
    mock_db.get_messages.return_value = [
        {"role": "system", "content": legacy_content},
        {"role": "user", "content": "Question"},
    ]
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="New base", session_id="sid-legacy")

    assert session.messages[0] == {"role": "system", "content": "Base"}
    assert session.messages[1] == {"role": "user", "content": "Question"}
    mock_db.replace_messages.assert_not_called()
    mock_db.add_message.assert_not_called()

    # Also prove strip_legacy_document_suffix on new header does not match
    new_header_content = f"Base\n\n{SNAPSHOT_HEADER}\nSECRET\n[END DOCUMENT]"
    assert strip_legacy_document_suffix(new_header_content) == new_header_content


def test_refresh_document_context_forwards_selection():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Base", session_id="sid-sel")

    sel = MagicMock()
    model = MagicMock()
    ctx = MagicMock()
    with (
        patch("plugin.doc.document_helpers.get_document_context_for_chat", return_value="ctx") as mock_get_ctx,
        patch("plugin.framework.config.get_config", return_value=""),
        patch("plugin.framework.prompts.get_chat_system_prompt_for_document", return_value="sys"),
    ):
        session.refresh_document_context(model, ctx, selection=sel)

    assert mock_get_ctx.call_args.kwargs["selection"] is sel


def test_messages_for_request_tool_list_content_separates_tail():
    from plugin.framework.client.shim_helpers import split_snapshot_text

    session = ChatSession(system_prompt="Base system")
    session.add_user_message("Inspect image")
    session.add_assistant_message(tool_calls=[{"id": "c1", "function": {"name": "image_get"}}])
    tool_parts = [
        {"type": "text", "text": "Image captured."},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
    ]
    session.add_tool_result("c1", tool_parts)
    session.document_context = "Doc"

    req = session.messages_for_request()
    last = req[-1]
    assert last["role"] == "tool"
    assert len(last["content"]) == 3
    assert last["content"][:2] == tool_parts
    assert last["content"][2] == {"type": "text", "text": f"\n\n{snapshot_text('Doc')}"}
    assert session.messages[-1]["content"] == tool_parts

    body, snap = split_snapshot_text(last["content"])
    assert body == tool_parts
    assert snap == snapshot_text("Doc")


def test_session_history_items_skips_system_and_tool_only():
    session = MagicMock(history_notice="")
    session.messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
        {"role": "assistant", "tool_calls": [{"id": "1"}]},
    ]
    assert session_history_items(session, greeting="Hi") == [
        ("assistant", "Hi"),
        ("user", "question"),
        ("assistant", "answer"),
        ("assistant", "[Thinking...]"),
    ]


def test_session_history_items_puts_the_stop_line_inside_the_stopped_answer():
    """No empty 'Assistant:' row and no trailing blank line for the stop banner."""
    from plugin.chatbot.tool_loop_actions import STOP_LINE

    session = MagicMock(history_notice="")
    session.messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "Paragraph 1\n\nParagraph 2 can press"},
        {"role": "assistant", "content": STOP_LINE},
        {"role": "user", "content": "q2"},
    ]
    assert session_history_items(session) == [
        ("user", "q"),
        ("assistant", "Paragraph 1\n\nParagraph 2 can press\n\n[Stopped by user]"),
        ("user", "q2"),
    ]
    session.messages[1]["content"] = "<p>partial</p>"
    assert session_history_items(session)[1] == ("assistant", "<p>partial</p>\n\n<p>[Stopped by user]</p>")


def test_session_history_items_stop_before_first_token_keeps_a_bare_banner_row():
    from plugin.chatbot.tool_loop_actions import STOP_LINE

    session = MagicMock(history_notice="")
    session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": STOP_LINE}]
    assert session_history_items(session) == [("user", "q"), ("assistant", "[Stopped by user]")]


def test_stop_text_folds_like_any_other_chunk():
    """The stop line is not detected by comparing text. The turn writes it."""
    session = MagicMock()
    session.messages = [{"role": "assistant", "content": "partial answer", "_open_transcript": True}]
    assert fold_transcript_chunk(session, "\n[Stopped by user]\n") is True
    assert session.messages[0]["content"] == "partial answer\n[Stopped by user]\n"
    assert len(session.messages) == 1


def test_user_message_already_present_returns_true_without_duplication():
    """User message recorded at send time returns True so panel paints it immediately."""
    session = MagicMock()
    session.messages = [{"role": "user", "content": "What is Python?"}]
    assert fold_transcript_chunk(session, "What is Python?", role="user") is True
    assert len(session.messages) == 1
    assert session.messages[0]["content"] == "What is Python?"


def test_add_message_write_failure_stops_saving_and_keeps_chat_working():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-write-fail")

    mock_db.add_message.side_effect = sqlite3.OperationalError("database is locked")
    session.add_user_message("hello")

    assert session.messages[-1] == {"role": "user", "content": "hello"}
    assert session.db is None
    assert session.history_notice == history_save_failed_text()
    assert ("assistant", history_save_failed_text()) in session_history_items(session)

    # Later writes stay in memory and do not hit the dropped DB again.
    session.add_assistant_message("world")
    assert session.messages[-1] == {"role": "assistant", "content": "world"}
    assert mock_db.add_message.call_count == 1


def test_clear_write_failure_leaves_only_system_row():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-clear-fail")

    session.add_user_message("old")
    mock_db.replace_messages.reset_mock()
    mock_db.replace_messages.side_effect = sqlite3.OperationalError("disk full")

    session.clear()

    assert session.messages == [{"role": "system", "content": "Sys"}]
    assert session.db is None
    assert session.history_notice == history_save_failed_text()


def test_save_last_user_content_write_failure_drops_db():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-update-fail")

    session.add_user_message([{"type": "text", "text": "look"}])
    mock_db.update_last_user_content.side_effect = sqlite3.OperationalError("readonly database")

    session.save_last_user_content("look")

    assert session.db is None
    assert session.history_notice == history_save_failed_text()


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod read-only is not enforced for root or reliably on Windows",
)
def test_readonly_history_db_loads_old_messages_and_ignores_new_write(tmp_path):
    from plugin.chatbot.history_db import get_chat_history, reset_history_keepers_for_tests

    db_path = tmp_path / "writeragent_history.db"
    sid = "sid-readonly"
    writer = get_chat_history(sid, str(db_path))
    writer.replace_messages([
        {"role": "system", "content": "Sys"},
        {"role": "user", "content": "prior question"},
        {"role": "assistant", "content": "prior answer"},
    ])
    reset_history_keepers_for_tests()

    touched = [p for p in (db_path, tmp_path / "writeragent_history.db-wal", tmp_path / "writeragent_history.db-shm") if p.exists()]
    for path in touched:
        os.chmod(path, 0o444)
    try:
        with patch(
            "plugin.chatbot.chat_session.get_chat_history",
            side_effect=lambda session_id: get_chat_history(session_id, str(db_path)),
        ):
            session = ChatSession(system_prompt="Sys", session_id=sid)

        assert session.messages == [
            {"role": "system", "content": "Sys"},
            {"role": "user", "content": "prior question"},
            {"role": "assistant", "content": "prior answer"},
        ]

        session.add_user_message("new question")

        assert session.messages[-1] == {"role": "user", "content": "new question"}
        assert session.db is None
        assert session.history_notice == history_save_failed_text()
    finally:
        reset_history_keepers_for_tests()
        for path in touched:
            os.chmod(path, 0o644)


def test_clear_retries_after_write_failure_and_resumes_saving(tmp_path):
    from plugin.chatbot.history_db import get_chat_history, reset_history_keepers_for_tests

    db_path = tmp_path / "writeragent_history.db"
    sid = "sid-clear-retry"
    try:
        with patch(
            "plugin.chatbot.chat_session.get_chat_history",
            side_effect=lambda session_id: get_chat_history(session_id, str(db_path)),
        ):
            session = ChatSession(system_prompt="Sys", session_id=sid)
            session.add_user_message("secret question")
            session.add_assistant_message("secret answer")

            with patch.object(
                session.db,
                "add_message",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                session.add_user_message("q2")

            assert session.db is None
            assert session.history_notice == history_save_failed_text()

            session.clear()

            assert session.db is not None
            assert session.history_notice == ""

            reopened = ChatSession(system_prompt="Sys", session_id=sid)
            assert reopened.messages == [{"role": "system", "content": "Sys"}]
    finally:
        reset_history_keepers_for_tests()


def test_clear_retry_failure_keeps_db_dropped_and_notice_set():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = []
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-clear-retry-fail")

    mock_db.add_message.side_effect = sqlite3.OperationalError("database is locked")
    session.add_user_message("q1")
    assert session.db is None
    assert session.history_notice == history_save_failed_text()

    mock_db.replace_messages.side_effect = sqlite3.OperationalError("still locked")
    session.clear()

    assert session.messages == [{"role": "system", "content": "Sys"}]
    assert session.db is None
    assert session.history_notice == history_save_failed_text()


def test_save_failure_notice_appears_after_failing_row_not_under_greeting():
    mock_db = MagicMock()
    mock_db.get_messages.return_value = [
        {"role": "system", "content": "Sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-notice-pos")

    mock_db.add_message.side_effect = sqlite3.OperationalError("readonly database")
    session.add_user_message("u3")

    notice = history_save_failed_text()
    assert session_history_items(session, greeting="Hi") == [
        ("assistant", "Hi"),
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", notice),
    ]

    session.add_assistant_message("a3")
    assert session_history_items(session, greeting="Hi") == [
        ("assistant", "Hi"),
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", notice),
        ("assistant", "a3"),
    ]


def test_answer_write_failure_followed_by_stop_joins_banner_to_answer():
    from plugin.chatbot.tool_loop_actions import STOP_LINE

    mock_db = MagicMock()
    mock_db.get_messages.return_value = [
        {"role": "system", "content": "Sys"},
        {"role": "user", "content": "q1"},
    ]
    with patch("plugin.chatbot.chat_session.get_chat_history", return_value=mock_db):
        session = ChatSession(system_prompt="Sys", session_id="sid-stop-notice")

    mock_db.add_message.side_effect = sqlite3.OperationalError("disk full")
    session.add_assistant_message("partial")
    session.add_assistant_message(STOP_LINE)

    assert session_history_items(session, greeting="Hi") == [
        ("assistant", "Hi"),
        ("user", "q1"),
        ("assistant", "partial\n\n[Stopped by user]"),
        ("assistant", history_save_failed_text()),
    ]
