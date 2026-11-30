# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for sticky sidebar reply_to_user (leave flag = old tool name)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from plugin.chatbot.chat_sidebar_mode import (
    CHAT_MODE_BRAINSTORMING,
    CHAT_MODE_LIBRARIAN,
    CHAT_MODE_WRITING_PLAN,
    SidebarMode,
    require_sidebar_mode,
)
from plugin.chatbot.sticky_reply import (
    STATUS_INCOMPLETE,
    STATUS_OK,
    StickyReplyToUserTool,
    interpret_sticky_final_answer,
)
from plugin.chatbot.smol_agent import SmolToolAdapter
from plugin.contrib.smolagents.agents import ToolCallingAgent
from plugin.contrib.smolagents.default_tools import FinalAnswerTool
from tests.harness.strip_bundle import requires_asserts


@pytest.mark.parametrize(
    ("flag_value", "expect_leave"),
    [
        (None, False),
        (False, False),
        ("false", False),
        (True, True),
        ("true", True),
        ("1", True),
        (1, True),
    ],
)
def test_librarian_leave_flag_coercion(flag_value, expect_leave):
    adapter = SmolToolAdapter(
        StickyReplyToUserTool(require_sidebar_mode(CHAT_MODE_LIBRARIAN)),
        MagicMock(),
        safe=False,
    )
    kwargs: dict = {"answer": "Bye"}
    if flag_value is not None:
        kwargs["switch_to_document_mode"] = flag_value
    out = adapter.forward(**kwargs)
    if expect_leave:
        assert isinstance(out, dict)
        assert out["status"] == require_sidebar_mode(CHAT_MODE_LIBRARIAN).leave_status
        assert out["result"] == "Bye"
        assert "spec_saved" not in out
    else:
        assert out == {"status": STATUS_OK, "result": "Bye"}


def test_stay_is_ok_dict():
    tool = StickyReplyToUserTool(require_sidebar_mode(CHAT_MODE_LIBRARIAN))
    assert tool.execute(MagicMock(), answer="<p>Hi</p>") == {
        "status": STATUS_OK,
        "result": "<p>Hi</p>",
    }


@requires_asserts
def test_spec_validation_asserts():
    # Empty leave_flag
    with pytest.raises(AssertionError):
        SidebarMode(key="test", label_fn=lambda: "Test", leave_flag="", leave_status="finished")
    # leave_flag collision with reserved
    with pytest.raises(AssertionError):
        SidebarMode(key="test", label_fn=lambda: "Test", leave_flag="answer", leave_status="finished")
    valid = SidebarMode(
        key="test",
        label_fn=lambda: "Test",
        leave_flag="done",
        leave_status="finished",
        tracks_spec_saved=True,
    )
    assert valid.leave_flag == "done"


def test_brainstorming_spec_saved_observed_not_claimed():
    tool = StickyReplyToUserTool(require_sidebar_mode(CHAT_MODE_BRAINSTORMING))
    # Model claims spec_saved=True, but no save observed -> spec_saved is False
    leave = tool.execute(
        MagicMock(),
        answer="<p>Done</p>",
        brainstorming_finished=True,
        spec_saved=True,
    )
    assert leave["status"] == require_sidebar_mode(CHAT_MODE_BRAINSTORMING).leave_status
    assert leave["spec_saved"] is False
    assert leave["result"] == "<p>Done</p>"

    # Observed save -> spec_saved is True even if omitted in kwargs
    tool.record_tool_result("brainstorming_save_design_spec", {"status": "ok"})
    leave2 = tool.execute(
        MagicMock(),
        answer="<p>Done</p>",
        brainstorming_finished=True,
    )
    assert leave2["spec_saved"] is True


def test_writing_plan_leave_drops_unused_plan_completed():
    """plan_completed was never read by the panel. It is not a schema field."""
    tool = StickyReplyToUserTool(require_sidebar_mode(CHAT_MODE_WRITING_PLAN))
    props = (tool.parameters or {})["properties"]
    assert "plan_completed" not in props
    assert "writing_plan_finished" in props
    adapter = SmolToolAdapter(tool, MagicMock(), safe=False)
    leave = adapter.forward(
        answer="<p>All sections</p>",
        writing_plan_finished="yes",
        plan_completed=1,
    )
    assert leave["status"] == require_sidebar_mode(CHAT_MODE_BRAINSTORMING).leave_status
    assert leave["result"] == "<p>All sections</p>"
    assert "plan_completed" not in leave


def test_interpret_string_is_incomplete():
    # Item 38: string output from max steps becomes incomplete
    assert interpret_sticky_final_answer("hello", leave_status="switch_mode") == {
        "status": STATUS_INCOMPLETE,
        "result": "hello",
    }


def test_interpret_none_or_unknown_dict_is_incomplete():
    assert interpret_sticky_final_answer(None, leave_status="switch_mode") == {
        "status": STATUS_INCOMPLETE,
        "result": "",
    }
    assert interpret_sticky_final_answer({"status": "unknown", "result": "foo"}, leave_status="switch_mode") == {
        "status": STATUS_INCOMPLETE,
        "result": "foo",
    }


def test_interpret_ok_dict():
    raw = {"status": STATUS_OK, "result": "all good"}
    assert interpret_sticky_final_answer(raw, leave_status="finished") == {
        "status": STATUS_OK,
        "result": "all good",
    }


def test_interpret_leave_dict():
    raw = {"status": "switch_mode", "message": "Handoff", "result": "Handoff"}
    out = interpret_sticky_final_answer(raw, leave_status="switch_mode")
    assert out["status"] == "switch_mode"
    assert out["result"] == "Handoff"


def test_interpret_leave_dict_message_only():
    raw = {"status": "finished", "message": "Bye"}
    out = interpret_sticky_final_answer(raw, leave_status="finished")
    assert out["status"] == "finished"
    assert out["result"] == "Bye"


def test_interpret_error_passthrough():
    err = {"status": "error", "message": "nope"}
    assert interpret_sticky_final_answer(err, leave_status="finished") is err


def test_agent_uses_sticky_reply_not_stock_or_old_leave_tool():
    ctx = MagicMock()
    reply = SmolToolAdapter(StickyReplyToUserTool(require_sidebar_mode(CHAT_MODE_LIBRARIAN)), ctx, safe=False, inputs_style="librarian")
    agent = ToolCallingAgent(tools=[reply], model=MagicMock(), final_answer_tool_name="reply_to_user")
    assert "reply_to_user" in agent.tools
    assert "switch_to_document_mode" not in agent.tools
    assert "brainstorming_finished" not in agent.tools
    assert not isinstance(agent.tools["reply_to_user"], FinalAnswerTool)
    assert agent.final_answer_tool_name == "reply_to_user"
