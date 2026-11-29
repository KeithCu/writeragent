# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for sub_agent_tools (collectors, session tools, runner error handling)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.sub_agent_tools import (
    SubAgentSessionToolBase,
    collect_sub_agent_tools,
    get_sub_agent_instructions,
)
from plugin.framework.errors import (
    DocumentDisposedError,
    WriterAgentException,
)
from plugin.framework.tool import ToolBase, ToolContext


class _StubSessionTool(SubAgentSessionToolBase):
    def __init__(self, agent_label: str, runner: Any) -> None:
        self.agent_label = agent_label
        self.runner = runner


class TestRunSubagentTool:
    def test_run_subagent_tool_success(self):
        ctx = MagicMock()
        runner = MagicMock(return_value={"status": "ok", "result": "done"})
        tool = _StubSessionTool("Writing plan", runner)

        result = tool.execute(ctx, query="Draft essay", history_text="hi", topic="AI")

        assert result == {"status": "ok", "result": "done"}
        runner.assert_called_once_with(ctx, query="Draft essay", history_text="hi", topic="AI")

    def test_run_subagent_tool_catches_exception_and_formats_error(self, caplog):
        ctx = MagicMock()

        def failing_runner(c, **kwargs):
            raise RuntimeError("API timeout")

        tool = _StubSessionTool("Brainstorming", failing_runner)
        with caplog.at_level("ERROR", logger="writeragent.sub_agent_tools"):
            result = tool.execute(ctx, query="Brainstorm ideas")

        assert result.get("status") == "error"
        message = result.get("message", "")
        assert "Brainstorming failed: API timeout" in message
        assert "Traceback" not in message
        assert "RuntimeError" not in message
        assert result.get("details") == {"query": "Brainstorm ideas"}
        assert any(r.exc_info is not None for r in caplog.records)

    def test_run_subagent_tool_with_no_query_in_kwargs(self):
        ctx = MagicMock()

        def failing_runner(c, **kwargs):
            raise ValueError("bad input")

        tool = _StubSessionTool("Deep research", failing_runner)
        result = tool.execute(ctx)

        assert result.get("status") == "error"
        assert "Deep research failed: bad input" in result.get("message", "")
        assert result.get("details") == {"query": None}

    def test_user_stopped_code_preserved_and_details_include_query(self):
        ctx = MagicMock()

        def stopped_runner(c, **kwargs):
            raise WriterAgentException("Operation aborted by user", code="USER_STOPPED")

        tool = _StubSessionTool("Writing plan", stopped_runner)
        result = tool.execute(ctx, query="Draft essay")
        assert result.get("status") == "error"
        assert result.get("code") == "USER_STOPPED"
        assert result.get("details") == {"query": "Draft essay"}
        assert "Operation aborted by user" in result.get("message", "")

    def test_disposal_reraised_off_main_thread(self):
        ctx = MagicMock()

        def disposed_runner(c, **kwargs):
            raise DocumentDisposedError("Document was disposed")

        tool = _StubSessionTool("Writing plan", disposed_runner)
        with pytest.raises(DocumentDisposedError):
            tool.execute(ctx, query="Draft essay")

    def test_empty_str_with_message_attr_still_produces_message(self):
        ctx = MagicMock()

        class UnoStyleError(Exception):
            def __init__(self, msg: str):
                self.Message = msg

            def __str__(self):
                return ""

        def uno_runner(c, **kwargs):
            raise UnoStyleError("com.sun.star.uno.RuntimeException: document failed")

        tool = _StubSessionTool("Writing plan", uno_runner)
        result = tool.execute(ctx, query="Draft")
        assert result.get("status") == "error"
        assert "document failed" in result.get("message", "")


class TestSubagentCollector:
    def test_primary_domain_wins_over_same_named_doc_research_tool(self):
        class _PrimaryTool(ToolBase):
            name = "shared_tool"
            tag = "primary"

            def execute(self, ctx, **kwargs):
                return {}

        class _DocResTool(ToolBase):
            name = "shared_tool"
            tag = "doc_res"

            def execute(self, ctx, **kwargs):
                return {}

        def mock_get_tools(*args, active_domain=None, **kwargs):
            if active_domain == "writing_plan":
                return [_PrimaryTool()]
            if active_domain == "document_research":
                return [_DocResTool()]
            return []

        registry = MagicMock()
        registry.get_tools.side_effect = mock_get_tools
        ctx = ToolContext(doc=MagicMock(), ctx=MagicMock(), doc_type="writer", services={"tools": registry})

        with patch("plugin.chatbot.sub_agent_tools.DOC_RESEARCH_DISCOVERY_TOOL_NAMES", {"shared_tool"}):
            tools = collect_sub_agent_tools(ctx, "writing_plan")
            assert len(tools) == 1
            assert getattr(tools[0], "tag", "") == "primary"

    def test_discovery_tools_once(self):
        class _DiscTool(ToolBase):
            name = "research_list_nearby_files"

            def execute(self, ctx, **kwargs):
                return {}

        def mock_get_tools(*args, active_domain=None, **kwargs):
            if active_domain == "writing_plan":
                return []
            if active_domain == "document_research":
                return [_DiscTool(), _DiscTool()]
            return []

        registry = MagicMock()
        registry.get_tools.side_effect = mock_get_tools
        ctx = ToolContext(doc=MagicMock(), ctx=MagicMock(), doc_type="writer", services={"tools": registry})

        tools = collect_sub_agent_tools(ctx, "writing_plan")
        assert len([t for t in tools if t.name == "research_list_nearby_files"]) == 1

    def test_search_nearby_files_follows_folder_search_enabled(self):
        class _SearchTool(ToolBase):
            name = "research_search_nearby_files"

            def execute(self, ctx, **kwargs):
                return {}

        class _GrepTool(ToolBase):
            name = "research_grep_nearby_files"

            def execute(self, ctx, **kwargs):
                return {}

        def mock_get_tools(*args, active_domain=None, **kwargs):
            if active_domain == "writing_plan":
                return []
            if active_domain == "document_research":
                return [_SearchTool(), _GrepTool()]
            return []

        registry = MagicMock()
        registry.get_tools.side_effect = mock_get_tools
        ctx = ToolContext(doc=MagicMock(), ctx=MagicMock(), doc_type="writer", services={"tools": registry})

        with patch("plugin.doc.document_research.folder_search_enabled", return_value=False):
            tools_disabled = collect_sub_agent_tools(ctx, "writing_plan")
            names_disabled = {t.name for t in tools_disabled}
            assert "research_grep_nearby_files" in names_disabled
            assert "research_search_nearby_files" not in names_disabled

        with patch("plugin.doc.document_research.folder_search_enabled", return_value=True):
            tools_enabled = collect_sub_agent_tools(ctx, "writing_plan")
            names_enabled = {t.name for t in tools_enabled}
            assert "research_search_nearby_files" in names_enabled
            assert "research_grep_nearby_files" not in names_enabled

    def test_deep_collector_is_shared_collector_with_discovery_off(self):
        class _DeepTool(ToolBase):
            name = "deep_research_search_web"

            def execute(self, ctx, **kwargs):
                return {}

        class _DiscTool(ToolBase):
            name = "research_list_nearby_files"

            def execute(self, ctx, **kwargs):
                return {}

        def mock_get_tools(*args, active_domain=None, **kwargs):
            if active_domain == "deep_research":
                return [_DeepTool()]
            if active_domain == "document_research":
                return [_DiscTool()]
            return []

        registry = MagicMock()
        registry.get_tools.side_effect = mock_get_tools
        ctx = ToolContext(doc=MagicMock(), ctx=MagicMock(), doc_type="writer", services={"tools": registry})

        tools = collect_sub_agent_tools(ctx, "deep_research", include_document_research=False)
        names = {t.name for t in tools}
        assert "deep_research_search_web" in names
        assert "research_list_nearby_files" not in names


class TestPromptToolMatching:
    def test_sub_agent_instructions_prompt_tool_matching(self):
        from plugin.framework.prompts import (
            APPLY_DOCUMENT_TARGET_RULES,
            SUB_AGENT_HTML_CONTENT_RULES,
            WRITER_REVIEW_MODES_RULES,
        )

        html_rules = SUB_AGENT_HTML_CONTENT_RULES.strip()
        target_rules = APPLY_DOCUMENT_TARGET_RULES.strip()

        # Brainstorming / writing_plan: content rules present, target='search' rules absent
        b_instr = get_sub_agent_instructions("BASE", tool_names=["brainstorming_save_design_spec"])
        assert html_rules in b_instr
        assert WRITER_REVIEW_MODES_RULES in b_instr
        assert target_rules not in b_instr

        w_instr = get_sub_agent_instructions("BASE", tool_names=["writing_plan_write_section"])
        assert html_rules in w_instr
        assert WRITER_REVIEW_MODES_RULES in w_instr
        assert target_rules not in w_instr

        # Deep research with apply_content: both present
        d_instr = get_sub_agent_instructions("BASE", tool_names=["apply_content"])
        assert html_rules in d_instr
        assert WRITER_REVIEW_MODES_RULES in d_instr
        assert target_rules in d_instr

        # No HTML tools: neither present
        plain_instr = get_sub_agent_instructions("BASE", tool_names=["other_tool"])
        assert html_rules not in plain_instr
        assert WRITER_REVIEW_MODES_RULES not in plain_instr
        assert target_rules not in plain_instr


def test_collect_writing_tools_merges_doc_research_reads():
    from plugin.chatbot.writing import WriteDocumentSection, WritingResearchWeb
    from plugin.doc.document_research_tools import ListNearbyFiles
    from plugin.framework.tool import ToolRegistry

    registry = ToolRegistry(services={})
    registry.register(WritingResearchWeb())
    registry.register(WriteDocumentSection())
    registry.register(ListNearbyFiles())

    ctx = ToolContext(
        doc=MagicMock(),
        ctx=MagicMock(),
        doc_type="writer",
        services={"tools": registry},
    )
    names = {t.name for t in collect_sub_agent_tools(ctx, "writing_plan")}
    assert "writing_plan_search_web" in names
    assert "writing_plan_write_section" in names
    assert "research_list_nearby_files" in names


def test_collect_writing_tools_excludes_specialized_workflow_finished():
    from plugin.chatbot.writing import WriteDocumentSection, WritingResearchWeb
    from plugin.framework.tool import ToolRegistry
    from plugin.writer.specialized_base import SpecializedWorkflowFinished

    registry = ToolRegistry(services={})
    registry.register(WritingResearchWeb())
    registry.register(WriteDocumentSection())
    registry.register(SpecializedWorkflowFinished())

    ctx = ToolContext(
        doc=MagicMock(),
        ctx=MagicMock(),
        doc_type="writer",
        services={"tools": registry},
    )
    names = {t.name for t in collect_sub_agent_tools(ctx, "writing_plan")}
    assert "writing_plan_search_web" in names
    assert "writing_plan_write_section" in names
    assert "workflow_finished" not in names
