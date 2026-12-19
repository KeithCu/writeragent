# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Brainstorming sub-agent: multi-turn design exploration via specialized delegate."""

from __future__ import annotations

from functools import partial
from typing import Any, ClassVar

from plugin.chatbot.chat_sidebar_mode import CHAT_MODE_BRAINSTORMING, require_sidebar_mode
from plugin.chatbot.sub_agent_tools import (
    HtmlContentToolBase,
    SUB_AGENT_DOC_CORE_TOOLS,
    SubAgentResearchWebBase,
    SubAgentSessionToolBase,
    session_tool_parameters,
    run_domain_sub_agent,
)
from plugin.writer.specialized_base import ToolWriterSpecialBase


BRAINSTORMING_SUB_AGENT_INSTRUCTIONS = """BRAINSTORMING MODE:
Help turn ideas into a clear document, outline, or plan through collaborative dialogue before drafting.

HARD-GATE: Do NOT write the document itself (drafts, sections, rewrites) until the user approves the design spec and you save it with brainstorming_save_design_spec.

EVERY IDEA NEEDS A SPEC: Even simple requests (a short memo, one section, a minor revision) go through this flow; unexamined assumptions waste effort. Keep it short (a few sentences), but still present, get approval, and save it.

SCOPE: If the request spans multiple independent topics or documents, flag that in HTML, decompose them (parts, relations, order), and brainstorm ONE part here; others get separate specs later.

WORKFLOW (in order):
1. Explore: active doc (get_content / get_tree), nearby files (research_list_nearby_files, research_grep_nearby_files, research_delegate_read), and public web (brainstorming_search_web) as needed.
2. Clarify: ask ONE question per reply_to_user call (prefer multiple-choice) about purpose, constraints, and success criteria. Re-clarify if anything seems off.
3. Options: propose 2–3 approaches with trade-offs as HTML (<ul>), leading with your recommendation and why. Drop unnecessary scope (YAGNI).
4. Spec sections: present in HTML via reply_to_user (as relevant: goals, audience/purpose, outline/sections, flow, constraints, review criteria), from a few sentences to ~200–300 words each. Ask after EACH section if it looks right; revise earlier sections as needed.
5. Self-review (internal, before saving) the HTML array for brainstorming_save_design_spec: fix (a) placeholders ("TBD", "TODO", incomplete/vague points), (b) contradictions between sections or outline vs descriptions, (c) scope: focused enough for one drafting plan, or needs decomposition, (d) ambiguity (pick one interpretation and state it). Optionally summarize fixes in one HTML reply_to_user.
6. Save: after approval and self-review, call brainstorming_save_design_spec with the JSON array of HTML fragments (same rules as apply_content).
7. User review gate: reply_to_user in HTML, e.g.: <p>I've saved the design spec at the end of your document. Please read it there and tell me if you want any changes before drafting.</p> Wait for the user. On changes, revise in chat, re-run self-review, and save again (target end or full_document).
8. Hand off: once the user approves the written spec, call reply_to_user with HTML and brainstorming_finished=true (the sidebar then switches to Writing Plan mode to draft it). Set spec_saved=true if brainstorming_save_design_spec ran.

DOCUMENT STRUCTURE:
- Split the document into parts (sections, chapters, or blocks) with one clear purpose, clean transitions, and clear boundaries so each can be drafted and reviewed independently. For each, know what it covers, how readers use it, and what it relies on.
- Existing documents: inspect structure and styles first and follow established patterns. Include targeted fixes for structural issues affecting this goal (overgrown or tangled sections); skip unrelated rewrites.

HTML RULES (CRITICAL):
- Every reply_to_user answer must be HTML (see CHAT RESPONSE FORMAT below). Rewrite plain-text research results as HTML first.

COMPLETION TOOLS:
- reply_to_user: continue brainstorming.
- reply_to_user with brainstorming_finished=true: END after the spec is saved and reviewed in the document.
- brainstorming_save_design_spec: the ONLY way to write to the document (never call apply_content)."""


class BrainstormResearchWeb(ToolWriterSpecialBase, SubAgentResearchWebBase):
    """Web research for brainstorming (public topics); returns plain text for the sub-agent to format as HTML."""

    # Needed here because ToolWriterSpecialBase (tier "specialized") comes first in the MRO.
    tier: str = "unlisted"
    specialized_domain: ClassVar[str | None] = "brainstorming"
    required_core_tools: ClassVar[frozenset[str] | None] = SUB_AGENT_DOC_CORE_TOOLS
    name: str | None = "brainstorming_search_web"
    description: str = "Search the public web for context during brainstorming. Reformats findings as HTML in reply_to_user."


class SaveDesignSpec(HtmlContentToolBase):
    """Write the approved design spec into the active Writer document (HTML array only)."""

    specialized_domain: ClassVar[str | None] = "brainstorming"
    required_core_tools: ClassVar[frozenset[str] | None] = SUB_AGENT_DOC_CORE_TOOLS
    name: str | None = "brainstorming_save_design_spec"
    description: str = "Save the approved design spec to the active Writer document."


class BrainstormingSessionTool(SubAgentSessionToolBase):
    """Orchestrator for one turn of the brainstorming sub-agent (sidebar session)."""

    name: str | None = "brainstorming_session"
    description: str = "Brainstorming design exploration sub-agent."
    agent_label: str = "Brainstorming"
    runner: Any = staticmethod(
        partial(
            run_domain_sub_agent,
            activity_label="Brainstorming",
            domain="brainstorming",
            base_instructions=BRAINSTORMING_SUB_AGENT_INSTRUCTIONS,
            mode=require_sidebar_mode(CHAT_MODE_BRAINSTORMING),
            topic_header="BRAINSTORMING TOPIC",
        )
    )
    doc_types: list[str] | None = ["writer"]
    parameters: dict[str, Any] | None = session_tool_parameters(
        "Original brainstorming topic from delegate task."
    )
