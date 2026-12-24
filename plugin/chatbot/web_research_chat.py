# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# Shared text for research steps in the chat response (web search-engine + document open status).

from __future__ import annotations

import os
import posixpath
from typing import Any, Mapping

from plugin.chatbot.chat_session import ChatSession, message_text
from plugin.chatbot.commons_search import is_commons_search_query, rewrite_commons_search_query
from plugin.framework.constants import READ_DELEGATE_TOOL_NAME
from plugin.framework.i18n import _

HISTORY_CLIP_CHARS = 4000


def clip_sub_agent_history(history_text: str | None) -> str | None:
    """Cap conversation history for sub-agents near 4000 chars on message boundaries."""
    if not history_text or len(history_text) <= HISTORY_CLIP_CHARS:
        return history_text

    sep = "\n\nUser: "
    first_sep = history_text.find(sep)
    if first_sep == -1:
        return "..." + history_text[-HISTORY_CLIP_CHARS:]

    head = history_text[:first_sep]
    head = head[:2000]

    budget = HISTORY_CLIP_CHARS - len(head)

    tail_part = history_text[first_sep:]
    if len(tail_part) <= budget:
        return head + tail_part

    cutoff = len(history_text) - budget
    next_sep = history_text.find(sep, max(first_sep + len(sep), cutoff))
    if next_sep != -1:
        tail = history_text[next_sep:]
    else:
        last_sep = history_text.rfind(sep)
        tail = history_text[last_sep:] if last_sep != -1 else ""

    return head + tail


def format_sub_agent_conversation_history(session: ChatSession, *, current_query: str | None = None) -> str:
    """Build CONVERSATION HISTORY text for web-research / librarian sub-agents from ChatSession (one User:/Assistant: turn per message)."""
    # Compare whitespace-collapsed text so a padded or &nbsp; variant of the query still dedupes.
    query_line = " ".join((current_query or "").split())
    parts: list[str] = []
    for i, msg in enumerate(session.messages):
        role = msg.get("role", "")
        if role in ("system", "tool"):
            continue
        content = message_text(msg.get("content"), strip_html=True)
        if role == "user":
            if current_query is not None and i == len(session.messages) - 1 and " ".join(content.split()) == query_line:
                continue
            if not content.strip():
                continue
            parts.append("User: %s" % content)
        elif role == "assistant":
            if not content.strip() and msg.get("tool_calls"):
                content = "[Thinking...]"
            if not content.strip():
                continue
            parts.append("Assistant: %s" % content)
    return "\n\n".join(parts)


def web_search_engine_step_chat_text(query_for_engine: str) -> str:
    """Chat history for each internal web_search step (Tool: web_search + search-engine preview).

    Appended from the ``tool_call_handler`` closure in ``_run_web_agent``. When
    prompt_for_web_research is on, the preview is shown before
    Accept/Change/Reject (reject leaves that line in chat). Approval UI:
    ``PanelEventsController.begin_inline_web_approval``.
    """
    block = "\n" + _("Tool: %s") % "web_search" + "\n"
    if is_commons_search_query(query_for_engine):
        shown = rewrite_commons_search_query(query_for_engine) or query_for_engine
        block += _("This search query '%s' will be sent to Wikimedia Commons.") % (shown,) + "\n\n"
    else:
        block += _("This search query '%s' will be sent to the search engine.") % (query_for_engine,) + "\n\n"
    return block


def web_research_cache_chat_text(fields: Mapping[str, Any]) -> str:
    """Sidebar notice when a web research report is served from or written to the research cache."""
    cache_key = str(fields.get("research_cache_key") or "")
    if not cache_key:
        return ""
    event = str(fields.get("research_cache_event") or "saved")

    # One body for both score events; the two msgids stay separate so existing .po translations still match.
    if event in ("hit_fuzzy", "hit_embedding"):
        fuzzy = event == "hit_fuzzy"
        score: Any = fields.get("research_cache_jaccard" if fuzzy else "research_cache_similarity")
        try:
            pct = int(round(float(score) * 100))
        except (TypeError, ValueError):
            pct = 0
        lang = fields.get("research_cache_lang") or ""
        if fuzzy:
            template = _("Research cache hit (fuzzy, %(pct)s%% match: %(lang_bit)s%(cache_key)s → %(matched)s)")
        else:
            template = _("Research cache hit (embedding, %(pct)s%% match: %(lang_bit)s%(cache_key)s → %(matched)s)")
        block = "\n" + template % {
            "pct": pct,
            "lang_bit": f"{lang}: " if lang else "",
            "cache_key": cache_key,
            "matched": fields.get("research_cache_matched_key") or "",
        } + "\n"
    elif event == "hit":
        block = "\n" + _("Research cache hit (key: %s)") % (cache_key,) + "\n"
    elif event == "saved":
        block = "\n" + _("Research cache saved (key: %s)") % (cache_key,) + "\n"
    else:
        return ""
    block += "\n"
    return block


def display_name_for_path_or_name(path_or_name: str) -> str:
    """Basename for absolute paths; otherwise the string as given (basename, filter, URL fragment)."""
    raw = path_or_name.strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        return posixpath.basename(raw) or raw
    if os.path.isabs(raw):
        return os.path.basename(raw) or raw
    return raw


def document_open_step_chat_text(path_or_name: object) -> str:
    """Chat text for each research_delegate_read step (tool name + open preview only)."""
    normalized = str(path_or_name) if path_or_name is not None else ""
    label = display_name_for_path_or_name(normalized)
    block = "\n" + _("Tool: %s") % READ_DELEGATE_TOOL_NAME + "\n"
    block += _("Opening '%s' for read-only access.") % (label,) + "\n\n"
    return block
