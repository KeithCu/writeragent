# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Sequence

from plugin.doc.document_research import (
    DOC_RESEARCH_DISCOVERY_TOOL_NAMES,
    filter_document_research_discovery_tools,
)
from plugin.framework.errors import (
    ToolExecutionError,
    WriterAgentException,
    format_error_payload,
    is_disposal,
    resolve_exception_message,
)
from plugin.framework.tool import ToolBase
from plugin.writer.specialized_base import ToolWriterSpecialBase

if TYPE_CHECKING:
    from plugin.chatbot.chat_sidebar_mode import SidebarMode
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

HTML_CONTENT_TARGETS: tuple[str, ...] = ("beginning", "end", "full_document")

HTML_CONTENT_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "content": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of HTML fragments (e.g. <h1>, <p>, <ul>). No Markdown.",
        },
        "target": {
            "type": "string",
            "enum": list(HTML_CONTENT_TARGETS),
            "description": "Where to insert. Default end. Use full_document only when the doc is empty.",
        },
    },
    "required": ["content"],
}


def normalize_html_content_array(content: Any) -> list[str] | None:
    """List of HTML strings → stripped non-empty list; None for anything else. prepare_tool_call has already wrapped a bare string."""
    if not isinstance(content, list):
        return None
    out: list[str] = []
    for item in content:
        if item is None:
            continue
        if not isinstance(item, str):
            return None
        s = item.strip()
        if s:
            out.append(s)
    return out if out else None


SUB_AGENT_DOC_CORE_TOOLS = frozenset(["get_content", "get_tree", "search"])


class HtmlContentToolBase(ToolWriterSpecialBase):
    """Base class for sub-agent HTML content insertion tools."""

    # Sidebar modes reach this by active_domain; MCP cannot list or call it.
    tier: str = "unlisted"
    is_mutation: bool | None = True
    long_running: bool = True
    timeout: float | None = 300.0
    parameters: dict[str, Any] | None = HTML_CONTENT_PARAMETERS

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        content = normalize_html_content_array(kwargs.get("content"))
        if not content:
            return self._tool_error(
                "content must be a non-empty array of HTML strings.",
                code="INVALID_CONTENT",
            )

        target = kwargs.get("target") or "end"
        if target not in HTML_CONTENT_TARGETS:
            target = "end"

        registry = ctx.services.get("tools")
        apply_tool = registry.get("apply_content") if registry else None
        if apply_tool is None:
            return self._tool_error("apply_content is not available.", code="TOOL_NOT_FOUND")

        return apply_tool.execute_safe(ctx, content=content, target=target)


class SubAgentResearchWebBase(ToolBase):
    """Base class for sub-agent web research tools."""

    # Sidebar modes reach this by active_domain; MCP cannot list or call it.
    tier: str = "unlisted"
    is_mutation: bool | None = False
    long_running: bool = True
    deep_research: ClassVar[bool] = False
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Research question or topic."},
        },
        "required": ["query"],
    }

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        from plugin.chatbot.web_research import WebResearchTool

        query = kwargs["query"]
        return WebResearchTool().execute(ctx, query=query, deep=self.deep_research)


class SubAgentSessionToolBase(ToolBase):
    """Nameless base class for sidebar subagent session orchestrators."""

    # Hide from the default main-chat tool surface; subagent session tools own these tools.
    tier: str = "specialized_control"
    is_mutation: bool | None = False
    long_running: bool = True
    agent_label: str = ""
    runner: Callable[..., dict[str, Any]] | None = None

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        if self.runner is None:
            raise NotImplementedError("Subagent session tool must define runner")
        query = kwargs.get("query")
        try:
            return self.runner(ctx, **kwargs)
        except Exception as e:
            # This except is the boundary for subagent runners. log.exception
            # records the traceback; the payload keeps the exception text only.
            log.exception("%s execution failed", self.agent_label)
            if is_disposal(e):
                raise

            msg = resolve_exception_message(e)
            if isinstance(e, WriterAgentException):
                payload = format_error_payload(e)
                payload["details"] = {**(e.details or {}), "query": query}
                payload["message"] = msg
                return payload

            err = ToolExecutionError(f"{self.agent_label} failed: {msg}", details={"query": query})
            return format_error_payload(err)


def session_tool_parameters(
    topic_description: str,
    *,
    query_description: str = "User message or initial task.",
    history_description: str = "Previous conversation text.",
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": query_description},
            "history_text": {"type": "string", "description": history_description},
            "topic": {"type": "string", "description": topic_description},
        },
        "required": ["query"],
    }


def get_sub_agent_instructions(mode_instructions: str, *, tool_names: Sequence[str] = ()) -> str:
    """Full system instructions for a smol sub-agent."""
    from plugin.chatbot.skills import format_humanizer_guidance_prompt_block
    from plugin.framework.prompts import (
        APPLY_DOCUMENT_TARGET_RULES,
        HTML_MATH_AND_LINK_EXAMPLES,
        SUB_AGENT_HTML_CONTENT_RULES,
        WRITER_REVIEW_MODES_RULES,
        get_chat_response_format_instructions,
    )

    parts = [mode_instructions]
    tool_set = set(tool_names)
    if tool_set & {"apply_content", "writing_plan_write_section", "brainstorming_save_design_spec"}:
        parts.append(SUB_AGENT_HTML_CONTENT_RULES.strip())
        # Sub-agents have no manual_read, so the examples ride along.
        parts.append(HTML_MATH_AND_LINK_EXAMPLES.strip())
        # These writing tools are Writer-only, so this is the Writer gate for review rules.
        parts.append(WRITER_REVIEW_MODES_RULES)
    if "apply_content" in tool_set:
        parts.append(APPLY_DOCUMENT_TARGET_RULES.strip())
    parts.append(get_chat_response_format_instructions())
    h_block = format_humanizer_guidance_prompt_block()
    if h_block:
        parts.append(h_block.strip())
    return "\n\n".join(parts)


def collect_sub_agent_tools(
    ctx: ToolContext,
    active_domain: str,
    *,
    include_document_research: bool = True,
) -> list[ToolBase]:
    """Tools for a specialized sub-agent (mode domain + optional doc research discovery reads)."""
    registry = ctx.services.get("tools")
    primary = registry.get_tools(
        doc_type=ctx.doc_type,
        uno_services_supported=ctx.uno_services_supported,
        active_domain=active_domain,
        exclude_tiers=(),
    )
    by_name = {t.name: t for t in primary if t.name}
    if include_document_research:
        doc_res = registry.get_tools(
            doc_type=ctx.doc_type,
            uno_services_supported=ctx.uno_services_supported,
            active_domain="document_research",
            exclude_tiers=(),
        )
        doc_res = filter_document_research_discovery_tools(doc_res)
        allow = set(DOC_RESEARCH_DISCOVERY_TOOL_NAMES)
        for t in doc_res:
            if t.name in allow and t.name not in by_name:
                by_name[t.name] = t
    return list(by_name.values())


def run_domain_sub_agent(
    ctx: ToolContext,
    *,
    activity_label: str,
    domain: str,
    base_instructions: str,
    mode: SidebarMode | None = None,
    topic_header: str,
    query: str = "",
    history_text: str | None = None,
    topic: str | None = None,
) -> dict[str, Any]:
    from plugin.chatbot.smol_agent import document_open_tool_handler, run_smol_side_turn

    tools = collect_sub_agent_tools(ctx, domain)
    tool_names = [t.name for t in tools if t.name]
    instructions = get_sub_agent_instructions(base_instructions, tool_names=tool_names)
    if topic and topic.strip():
        instructions += f"\n\n[{topic_header}]\n{topic.strip()}\n"
    return run_smol_side_turn(
        ctx,
        query=query,
        history_text=history_text,
        collector=lambda c: tools,
        instructions=instructions,
        examples_key=domain,
        mode=mode,
        tool_call_handler=document_open_tool_handler(ctx),
        status_message=f"{activity_label}...",
        stop_message=f"{activity_label} stopped by user.",
        error_prefix=f"{activity_label} failed",
    )
