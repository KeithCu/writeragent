# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO-free conversation compaction. Cached view over ``ChatSession.messages`` /
``ChatSession.compaction``. Does not import ``panel``, ``tool_loop``,
or UNO. Must run inside the caller's ``llm_request_lane`` hold — this
module must not take that lock.

Policy: ``docs/chat/compaction-dev-plan.md`` (Compaction v1).

Hermes Agent 0.21.1 (MIT, Nous Research), tag ``v2026.9.7``:
https://github.com/NousResearch/hermes-agent/tree/v2026.9.7
Near copies: ``estimate_tokens_rough``, ``_temporal_anchoring_rule`` (MIT
comments at those defs). Algorithms: ``compaction_ratio``,
``ensure_last_user_in_tail``, ``pressure_stub_newest_tool_group``,
``_summary_lines`` stubs, ``should_retry_overflow`` 5% gate.
Not a port of ``ContextCompressor`` (4931 LOC).

OpenClaw file:line cites remain on overflow markers, keepRecent cap,
``IMAGE_BLOCK_TOKENS``, and the heading skeleton.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import urllib.error
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plugin.chatbot.chat_session import OPEN_TRANSCRIPT, SLASH_LOCAL, ChatSession, message_text, request_tail
from plugin.framework.client.auth import AuthError, resolve_auth_for_config
from plugin.framework.errors import format_error_message
from plugin.framework.i18n import _
from plugin.framework.send_cancellation import is_cancelled

if TYPE_CHECKING:
    from collections.abc import Callable
    from plugin.framework.client.llm_client import LlmClient
    from plugin.framework.send_cancellation import SendCancellation


log = logging.getLogger(__name__)


def _auth_error_line(exc: AuthError) -> str:
    if exc.code == "missing_api_key":
        return "\n" + _("Configure an API key to compact.") + "\n"
    return "\n" + format_error_message(exc) + "\n"


def auth_line_for_error(exc: BaseException) -> str | None:
    """Sidebar line for auth failures from compaction HTTP, else None."""
    if isinstance(exc, AuthError):
        return _auth_error_line(exc)
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
        return "\n" + format_error_message(exc) + "\n"
    return None


def auth_line_for_client(client: LlmClient) -> str | None:
    """Pre-check auth before ``compact_session``; None when the client can call the API."""
    try:
        resolve_auth_for_config(dict(client.config))
    except AuthError as exc:
        return _auth_error_line(exc)
    return None

CHARS_PER_TOKEN = 4
# Tier constants. COMPACTION_RATIO_SMALL is the llama.cpp product number.
# 75% / 50% / 512k from Hermes _SMALL_CTX_* + _effective_threshold_percent
# (context_compressor.py:986-989, :2235-2239). 70% is WA, not Hermes.
# Hermes names the 512k cut a small-context limit (windows below it). Here
# the same number is the large-window threshold: W >= limit uses 50%.
# https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L2235-L2239
COMPACTION_RATIO_SMALL = 0.70  # W <= 8192  (WA product; Hermes 85% is too late on 4k)
COMPACTION_RATIO_DEFAULT = 0.75  # 8192 < W < 512_000  (Hermes small-context floor)
COMPACTION_RATIO_LARGE = 0.50  # W >= 512_000  (Hermes large-window default)
LARGE_CTX_WINDOW_LIMIT = 512_000
MAX_OVERFLOW_COMPACTION_ATTEMPTS = 3  # OpenClaw MAX_OVERFLOW_COMPACTION_ATTEMPTS (agent-compaction-constants.ts:30)
# Hermes TurnOverflow.compress_scored_by_tokens: shrank iff after < before * 0.95
# https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/turn_overflow.py#L203
MIN_SHRINK_RATIO = 0.95
KEEP_RECENT_FRACTION = 0.30
KEEP_RECENT_FLOOR = 2048  # preference, not a hard min after remaining-budget clamp
KEEP_RECENT_CAP = 20_000  # OpenClaw DEFAULT_COMPACTION_SETTINGS.keepRecentTokens
MIN_TAIL_TOKENS = 256  # hard floor; below this, nothing to gain
IMAGE_BLOCK_TOKENS = 2000  # OpenClaw IMAGE_BLOCK_TOKENS (compaction.ts:278; Hermes default is 1500)
# Hermes ContextCompressor._PRUNE_MIN_CHARS
# https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L661
PRUNE_MIN_CHARS = 200
MAX_TOOL_CALL_ARGS_CHARS = 4000  # _summary_lines / _format_tool_calls assistant tool_calls cap
_REASONING_REPLAY_KEYS = ("reasoning", "reasoning_content", "reasoning_details")
_SUMMARY_TRUNCATION_MARKER = "\n\n[Compaction summary truncated to fit budget]"
_SUMMARIZER_TURN_TRUNCATION_MARKER = "\n[turn truncated to fit summarizer]"

# Process death is display-only (issue #570). Compact-and-retry on a dead
# llama-server is worse than today's overflow sentence.
_PROCESS_DEATH_MARKERS = (
    "llama-server process has terminated",
    "0xc0000005",
)

# Case-insensitive substrings from OpenClaw ASSISTANT_OVERFLOW_PATTERNS
# (packages/ai/src/utils/overflow.ts:44-72). Groq TPM-413 is excluded via
# _NON_OVERFLOW_MARKERS (OpenClaw NON_OVERFLOW_PATTERNS :146-150).
_OVERFLOW_MARKERS = (
    "request_too_large",
    "context length exceeded",
    "context_length_exceeded",
    "prompt is too long",
    "prompt too long",
    "input exceeds the maximum number of tokens",
    "exceeds the maximum number of tokens allowed",
    "exceeds the maximum number of input tokens",
    "input is too long for requested model",
    "input is too long for the model",
    "exceeds the context window",
    "exceeds the available context size",
    "maximum context length",
    "is longer than the model's context length",
    "reduce the length of the messages",
    "truncating input prompt",
    "prompt overflow",
    "maximum prompt length",
    "context window exceeds limit",
    "413 status code (no body)",
    "tokens in request more than max tokens allowed",
    "prompt exceeds max",
    "too large for model with",
    "exceeds the limit of",
    "greater than the context length",
    "exceeded model token limit",
    "model_context_window_exceeded",
    "too many tokens",
)

_NON_OVERFLOW_MARKERS = (
    "rate limit",
    "too many requests",
    "tokens per minute",
)
_TPM_WORD = re.compile(r"\btpm\b")

# Adapted from Nous Research Hermes Agent 0.21.1 (MIT).
# estimate_tokens_rough / _CJK_DENSE_RE.
# https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/model_metadata.py#L1957-L1983
# Copyright (c) 2025 Nous Research. MIT License.
# Byte-counting (not chars) is the corrective for non-CJK, non-ASCII text:
# Cyrillic/Greek/Arabic are 2 bytes/char so count ~chars/2, matching real BPE
# cost where chars/4 under-counted ~2x (Hermes docstring :1970-1975).
_CJK_DENSE_RE = re.compile(
    "[\u1100-\u11ff\u2e80-\u9fff\ua960-\ua97f\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]"
)

SUMMARIZATION_SYSTEM_PROMPT = (
    "You are a conversation compaction assistant for LibreOffice Writer, "
    "Calc, and Draw. Produce a structured summary the next model turn can "
    "continue from. Do not invent facts, dates, sheet names, or cell ranges. "
    "Do not include the live document snapshot — it is rebuilt every send."
)

# OpenClaw SUMMARIZATION_PROMPT headings (compaction.ts:498-529), office-flavored.
# Completed Actions [tool: name] fragment from Hermes _summary_template_sections
# (context_compressor.py:3420-3427). Not the full Hermes template.
# https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L3420-L3427
# Temporal anchoring is appended at call time so a clock failure can omit it.
SUMMARIZATION_PROMPT = """\
Summarize the conversation inside <conversation> for a later model turn.

Use these headings (omit a heading if empty):

# Goal
What the user is trying to accomplish in Writer / Calc / Draw.

# Constraints / Preferences
Style, tone, must-keep wording, locale, and any explicit do-nots.

# Progress / Completed Actions
Number completed tool actions as:
1. [tool: name] Brief past-tense description
Preserve sheet names, cell ranges, heading text, and object names exactly.

# Key Decisions
Choices the user or assistant already made.

# Open Questions
Unresolved asks. Do not restate finished work as if it still needs doing.

# Files and Artifacts
Paths, sheet names, named ranges, bookmarks, slide titles.
"""

# OpenClaw UPDATE_SUMMARIZATION_PROMPT (compaction.ts:531-568).
UPDATE_SUMMARIZATION_PROMPT = """\
Update the previous summary using only the new turns in <conversation>.
Keep facts from <previous-summary> unless the new turns supersede them.
Do not re-summarize already-summarized turns. Use the same headings.
Number new completed tool actions as [tool: name] under Progress.
"""


@dataclass(frozen=True)
class CompactionState:
    summary: str
    first_kept_index: int  # into session.messages; always >= 1
    kept_message_id: int  # id() of session.messages[first_kept_index] at publish
    stubbed_tool_call_ids: tuple[Any, ...] = ()  # view-only tail-pressure stubs


@dataclass(frozen=True)
class CompactResult:
    compacted: bool
    reason: str  # below_threshold | nothing_to_compact | no_window | ok | failed | aborted
    tokens_before: int | None = None
    tokens_after: int | None = None


def gen_reserve(window: int) -> int:
    """Generation tokens the compacted view must leave free.

    Independent of ``chat_max_tokens`` (which would zero a 4k remainder).
    WA-only: a 4k-viable analog of Hermes's 85% small-window cap, not a
    Hermes function. Ollama's OpenAI-compatible endpoint silently clips
    over-window prompts, so exact-fill of ``n_ctx`` never reaches overflow
    retry. 4096 → 256; 8192+ → 512.
    """
    return min(512, max(256, window // 16))


def compaction_ratio(window: int) -> float:
    """Window-tiered trigger.

    Algorithm from Hermes ``ContextCompressor._effective_threshold_percent``
    (``context_compressor.py:2235-2239``). WA drops the 64k
    ``MINIMUM_CONTEXT_LENGTH`` floor and adds a 70% tier for ``W <= 8192``.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L2235-L2239
    """
    if window >= LARGE_CTX_WINDOW_LIMIT:
        return COMPACTION_RATIO_LARGE
    if window <= 8192:
        return COMPACTION_RATIO_SMALL
    return COMPACTION_RATIO_DEFAULT


def estimate_tokens_rough(text: Any) -> int:
    """CJK=1 + UTF-8 bytes/4. Near-copy of Hermes ``estimate_tokens_rough``.

    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/model_metadata.py#L1966-L1983
    """
    if not text:
        return 0
    text = str(text)
    if text.isascii():
        return (len(text) + 3) // 4
    stripped = _CJK_DENSE_RE.sub("", text)
    dense = len(text) - len(stripped)
    return dense + ((len(stripped.encode("utf-8", "replace")) + 3) // 4)


def flatten_content(content: Any) -> tuple[str, int, int]:
    """Return (text, image_count, audio_count). Never str() a content list."""
    if not isinstance(content, list):
        return (message_text(content), 0, 0) if isinstance(content, str) else ("", 0, 0)
    n_img = n_aud = 0
    for part in content:
        if isinstance(part, dict):
            kind = part.get("type")
            if kind == "image_url":
                n_img += 1
            elif kind == "input_audio":
                n_aud += 1
    return message_text(content), n_img, n_aud


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    text, n_img, n_aud = flatten_content(msg.get("content"))
    tokens = estimate_tokens_rough(text)
    for tc in msg.get("tool_calls") or []:
        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
        tokens += estimate_tokens_rough(fn.get("name"))
        tokens += estimate_tokens_rough(fn.get("arguments"))
    # Counts replayed reasoning regardless of provider, so providers that strip
    # these fields (e.g. Anthropic, OpenAI Chat Completions) may estimate high.
    for key in ("reasoning", "reasoning_content"):
        val = msg.get(key)
        if isinstance(val, str) and val:
            tokens += estimate_tokens_rough(val)
    details = msg.get("reasoning_details")
    if details:
        tokens += estimate_tokens_rough(json.dumps(details, ensure_ascii=False, separators=(",", ":")))
    tokens += (n_img + n_aud) * IMAGE_BLOCK_TOKENS
    return max(1, tokens)


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def tool_schema_tokens(tools: Any) -> int:
    if not tools:
        return 0
    blob = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    return estimate_tokens_rough(blob)


def _summary_budget(window: int) -> int:
    """Token allowance for the retained summary pair and remainder math."""
    return min(1024, max(256, window // 8))


def _summarizer_max_out(window: int) -> int:
    """max_tokens for the summarizer LLM call only (reasoning models need more headroom)."""
    return min(4096, max(512, window // 8))


def should_compact(tokens: int, window: int | None) -> bool:
    if window is None or window <= 0:
        return False
    return tokens >= int(window * compaction_ratio(window))


def keep_recent_tokens(
    window: int,
    system_tokens: int,
    tool_tokens: int,
    force: bool = False,
    *,
    snapshot_tokens: int = 0,
) -> int | None:
    reserve = gen_reserve(window)
    remainder = window - system_tokens - snapshot_tokens - tool_tokens - _summary_budget(window) - reserve
    if remainder < MIN_TAIL_TOKENS:
        return None  # document+system+tools already fill the window
    # Floor of KEEP_RECENT_FRACTION (0.30). int(window * 0.30) matches
    # window * 3 // 10 for every window, so the tail budget does not move.
    desired = min(KEEP_RECENT_CAP, max(KEEP_RECENT_FLOOR, int(window * KEEP_RECENT_FRACTION)))
    clamped = min(desired, remainder)  # MAY be below KEEP_RECENT_FLOOR
    if force:
        # Halve the already-clamped value so remainder-bound 4k actually shrinks.
        return max(MIN_TAIL_TOKENS, clamped // 2)
    return clamped


def find_cut_index(messages: list[dict[str, Any]], keep_tokens: int, start_index: int = 1) -> int | None:
    """First index of a verbatim tail whose token sum is <= keep_tokens.

    Ceiling walk (not OpenClaw's floor). Newest-first accumulate is the
    same direction as Hermes ``_walk_tail_budget``
    (``context_compressor.py:2589-2608``); Hermes has a ``min_tail``
    message-count floor, WA is a pure token ceiling.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L2589-L2608
    start_index is 1 (skip base system prompt) or the previous
    first_kept_index. None if nothing before the cut reaches the LLM
    (e.g. only leading sidebar-only rows or an empty slice) or if even
    the last turn cannot fit in keep_tokens.
    """
    n = len(messages)
    if keep_tokens <= 0 or n <= start_index:
        return None
    accumulated = 0
    earliest = n  # tail would be messages[earliest:]
    for i in range(n - 1, start_index - 1, -1):
        t = estimate_message_tokens(messages[i])
        if accumulated + t > keep_tokens:
            break
        accumulated += t
        earliest = i
    if earliest >= n:
        return None  # last message alone exceeds keep
    # Snap FORWARD to a legal cut (_is_legal_cut_row). Forward-only shrinks the
    # tail, so it cannot exceed keep. If earliest is a tool message, the
    # assistant+tools block goes to the summarized side together.
    cut_index = next((i for i in range(earliest, n) if _is_legal_cut_row(messages[i])), None)
    # Nothing before the cut reaches the LLM, so a summary could not shrink the view.
    if cut_index is None or not any(_reaches_llm(m) for m in messages[start_index:cut_index]):
        return None
    return cut_index


def _is_legal_cut_row(msg: dict[str, Any]) -> bool:
    """Rows that may start a compacted tail.

    A cut on a tool row, or on an open-transcript row inside a tool block,
    would drop the tool results after it without summarizing them because
    sanitize_tool_pairs strips orphaned tool rows from the tail.
    """
    return msg.get("role") in ("user", "assistant") and _reaches_llm(msg)


def _is_real_user(msg: dict[str, Any]) -> bool:
    """Non-empty user text. Simpler analog of Hermes ``_is_actionable_user_turn``.

    Dummy compaction ack is view-only and never appears in session.messages.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L3660-L3670
    """
    if msg.get("role") != "user":
        return False
    text = flatten_content(msg.get("content"))[0].strip()
    return bool(text)


def ensure_last_user_in_tail(messages: list[dict[str, Any]], cut: int, start_index: int, keep_tokens: int) -> int | None:
    """Pull cut back so the last real user is in the tail (Hermes #10896).

    Algorithm from Hermes ``_ensure_last_user_message_in_tail``
    (``context_compressor.py:3977-4003``). Hermes lets this win over the
    token budget; WA re-checks ``keep`` and returns None.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L3977-L4003
    https://github.com/NousResearch/hermes-agent/issues/10896
    A user message is already a clean boundary — do not backward-align
    into the preceding assistant+tools group (Hermes :3986-3988 / #22566).
    """
    last = None
    for i in range(len(messages) - 1, start_index - 1, -1):
        if _is_real_user(messages[i]):
            last = i
            break
    if last is None or last >= cut:
        return cut
    new_cut = last
    if estimate_tokens(messages[new_cut:]) > keep_tokens:
        return None
    return new_cut


def _tool_name_for(messages: list[dict[str, Any]], idx: int) -> str:
    """Best-effort name from the preceding assistant tool_calls matching tool_call_id."""
    call_id = messages[idx].get("tool_call_id")
    for j in range(idx - 1, -1, -1):
        tcs = messages[j].get("tool_calls") or []
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            if call_id and tc.get("id") == call_id:
                fn = tc.get("function") or {}
                return str(fn.get("name") or "tool")
        if messages[j].get("role") == "assistant":
            break
    return "tool"


def _tool_stub(messages: list[dict[str, Any]], idx: int, text: str) -> str:
    return "[%s] (%d chars)" % (_tool_name_for(messages, idx), len(text))


def newest_assistant_tool_span(messages: list[dict[str, Any]], start_index: int) -> tuple[int, int] | None:
    """(asst_idx, end_idx exclusive) of the newest assistant+tool_calls group.

    Skips a trailing user so the last user stays in the tail, and skips trailing
    _slash_local rows because they are sidebar-only and never reach the LLM.
    None if there is no such group.
    """
    n = len(messages)
    i = n - 1
    while i >= start_index and _is_slash_local_message(messages[i]):
        i -= 1
    if i >= start_index and _is_real_user(messages[i]):
        i -= 1
        while i >= start_index and _is_slash_local_message(messages[i]):
            i -= 1
    end = i + 1
    while i >= start_index and messages[i].get("role") == "tool":
        i -= 1
    if i < start_index or messages[i].get("role") != "assistant":
        return None
    if not messages[i].get("tool_calls"):
        return None
    return i, end


def pressure_stub_newest_tool_group(messages: list[dict[str, Any]], keep_tokens: int, start_index: int = 1) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    """Copy messages; stub newest-group role=tool bodies > PRUNE_MIN_CHARS.

    Algorithm from Hermes ``_pressure_demote_tail``
    (``context_compressor.py:2687-2735``). WA is newest-group-only and
    view-only; stub format follows the generic
    ``_summarize_tool_result`` fallback ``[{name}] ({N} chars result)``
    (:1391-1392), not the per-tool ``_sum_terminal`` dispatch.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L2687-L2735
    Largest first, newest last-resort until the #10896 tail fits keep:
    last real user immediately before the group + the group, or the
    group alone if there is no such user.

    Must not no-op when group <= keep but last_user + group > keep
    (typical #10896 overflow). Last user is never stubbed.

    Returns ``(work, stubbed_tool_call_ids)``. Does not mutate the input.
    """
    work = list(messages)
    span = newest_assistant_tool_span(work, start_index)
    if span is None:
        return work, ()
    asst_i, end_i = span
    tail_i = asst_i
    if asst_i - 1 >= start_index and _is_real_user(work[asst_i - 1]):
        tail_i = asst_i - 1

    def tail_tokens() -> int:
        return sum(estimate_message_tokens(work[j]) for j in range(tail_i, end_i))

    if tail_tokens() <= keep_tokens:
        return work, ()
    tool_idxs = [j for j in range(asst_i + 1, end_i) if work[j].get("role") == "tool"]
    tool_idxs.sort(key=lambda j: len(flatten_content(work[j].get("content"))[0]), reverse=True)
    stubbed = []
    for j in tool_idxs:
        text = flatten_content(work[j].get("content"))[0]
        if len(text) <= PRUNE_MIN_CHARS:
            continue
        work[j] = {**work[j], "content": _tool_stub(messages, j, text)}
        cid = work[j].get("tool_call_id")
        if cid:
            stubbed.append(cid)
        if tail_tokens() <= keep_tokens:
            break
    return work, tuple(stubbed)


def _format_tool_calls(msg: dict[str, Any]) -> str:
    parts = []
    budget = MAX_TOOL_CALL_ARGS_CHARS
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "tool")
        args = str(fn.get("arguments") or "")
        if len(args) > budget:
            args = args[:budget] + "…"
        budget = max(0, budget - len(args))
        parts.append("%s(%s)" % (name, args))
    return " ".join(parts)


def _is_slash_local_message(msg: dict[str, Any]) -> bool:
    return bool(msg.get(SLASH_LOCAL))


def _reaches_llm(msg: dict[str, Any]) -> bool:
    """Rows ``sanitize_tool_pairs`` forwards to the provider."""
    return not msg.get(SLASH_LOCAL) and not msg.get(OPEN_TRANSCRIPT)


def _summary_lines(messages: list[dict[str, Any]]) -> list[str]:
    """ROLE: text lines. Stub role=tool bodies > PRUNE_MIN_CHARS. Session unchanged.

    Prune idea from Hermes ``_PRUNE_MIN_CHARS`` / old-tool stub
    (``context_compressor.py:661``). Not ``_prune_old_tool_results`` or
    SessionDB archive.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L661
    """
    lines = []
    for i, msg in enumerate(messages):
        if _is_slash_local_message(msg):
            continue
        role = msg.get("role") or ""
        text, n_img, n_aud = flatten_content(msg.get("content"))
        if role == "assistant":
            calls = _format_tool_calls(msg)
            if calls:
                text = (text + " " + calls).strip() if text else calls
        if role == "tool" and len(text) > PRUNE_MIN_CHARS:
            text = _tool_stub(messages, i, text)
        if n_img:
            text = (text + " [image data omitted from summary input]").strip()
        if n_aud:
            text = (text + " [audio omitted]").strip()
        lines.append("%s: %s" % (role.upper(), text))
    return lines


def summary_pair(summary: str, *, omit_ack: bool = False) -> list[dict[str, Any]]:
    pair = [{"role": "user", "content": "[CONVERSATION SUMMARY]\n" + summary + "\n[END SUMMARY]"}]
    if not omit_ack:
        pair.append({"role": "assistant", "content": "Acknowledged. I will continue from the summary above."})
    return pair


def tool_rows_after(messages: list[Any], start: int) -> tuple[list[dict[str, Any]], int]:
    """Tool rows that answer the assistant message just before *start*, and the index after the block.

    Walks forward from *start* over role=tool rows and the _open_transcript
    rows the sidebar folds between them (tool-line text, not history), and
    stops at the first other row. One row per tool_call_id, first wins; a
    second row for the same id is dropped. Without this, two rows for one
    id reach the provider and Anthropic rejects the request with 400
    "each tool_use must have a single result".
    """
    tools: list[dict[str, Any]] = []
    seen: set[Any] = set()
    j = start
    n = len(messages)
    while j < n and isinstance(messages[j], dict):
        row = messages[j]
        if row.get(OPEN_TRANSCRIPT):
            j += 1
            continue
        if row.get("role") != "tool":
            break
        tid = row.get("tool_call_id")
        if tid not in seen:
            seen.add(tid)
            tools.append(row)
        j += 1
    return tools, j


def sanitize_tool_pairs(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop orphan role=tool; strip dangling tool_calls (keep assistant text if any).

    Also drops tool_calls with a missing/blank ``id`` or empty/missing
    ``function.name`` (and their matching tool results), so stream-split
    phantoms cannot poison the next API round. One result per tool id is
    kept within an assistant block.

    Same job as Hermes ``_sanitize_tool_pairs``
    (``context_compressor.py:3846-3884``); not a port of that method.
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L3846-L3884
    """
    out = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if not _reaches_llm(msg):
            i += 1
            continue
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            tools, j = tool_rows_after(messages, i + 1)
            have = {t.get("tool_call_id") for t in tools}
            kept_calls = [
                tc
                for tc in (msg.get("tool_calls") or [])
                if isinstance(tc, dict)
                # None or "" is in `have` when a tool row uses that same id,
                # so a call with a real function.name stayed paired. A phantom
                # needs a truthy id as well as a name.
                and tc.get("id")
                and tc.get("id") in have
                and (tc.get("function") or {}).get("name")
            ]
            asst = dict(msg)
            if kept_calls:
                asst["tool_calls"] = kept_calls
            else:
                asst.pop("tool_calls", None)
            text = flatten_content(asst.get("content"))[0]
            if kept_calls or text.strip():
                out.append(asst)
            kept_ids = {tc.get("id") for tc in kept_calls}
            for tool_msg in tools:
                if tool_msg.get("tool_call_id") in kept_ids:
                    out.append(tool_msg)
            i = j
            continue
        if msg.get("role") == "tool":
            i += 1
            continue
        out.append(msg)
        i += 1
    return out


def _apply_tail_stubs(messages: list[dict[str, Any]], first_kept_index: int, stubbed_ids: tuple[Any, ...]) -> list[dict[str, Any]]:
    ids = set(stubbed_ids)
    tail = []
    for i in range(first_kept_index, len(messages)):
        msg = messages[i]
        if msg.get("role") == "tool" and msg.get("tool_call_id") in ids:
            text = flatten_content(msg.get("content"))[0]
            tail.append({**msg, "content": _tool_stub(messages, i, text)})
        else:
            tail.append(msg)
    return tail


def _drop_stale_compaction(session: ChatSession, messages: list[dict[str, Any]]) -> CompactionState | None:
    """Return session.compaction, or clear it and return None.

    first_kept_index is a raw index. clear() replaces the list, but the
    assign in compact_session can still land after that replace. An insert
    at or before the cut keeps the list object and moves the row. Either
    way the summary belongs to a transcript this list no longer has.
    """
    state = session.compaction
    if state is None:
        return None
    if 1 <= state.first_kept_index < len(messages) and id(messages[state.first_kept_index]) == state.kept_message_id:
        return state
    session.compaction = None
    return None


def messages_for_llm(session: ChatSession) -> list[dict[str, Any]]:
    """Live messages[0] + summary pair + tail (view stubs). Does not mutate session messages, but may clear session.compaction if stale."""
    messages = session.messages
    if not messages:
        return []
    # Drop stale compaction if first_kept_index is out of range or anchored object drifted
    state = _drop_stale_compaction(session, messages)
    if state is None:
        return sanitize_tool_pairs(list(messages))
    # Sanitize before checking role: a dropped empty assistant row (dangling or
    # phantom tool_calls) would otherwise set omit_ack and leave two user rows adjacent.
    tail = sanitize_tool_pairs(_apply_tail_stubs(messages, state.first_kept_index, state.stubbed_tool_call_ids))
    omit_ack = bool(tail) and tail[0].get("role") == "assistant"
    return [messages[0]] + summary_pair(state.summary, omit_ack=omit_ack) + tail


def is_context_overflow_error(text: str | None) -> bool:
    """Prompt-too-large only. Process death and 429/TPM are NOT overflow."""
    lower = (text or "").lower()
    if any(m in lower for m in _PROCESS_DEATH_MARKERS):
        return False
    # TPM rate limits match as whole word (\\btpm\\b), not substrings like "footpm".
    if any(m in lower for m in _NON_OVERFLOW_MARKERS) or _TPM_WORD.search(lower):
        return False
    if any(m in lower for m in _OVERFLOW_MARKERS):
        return True
    return "llama.cpp" in lower and "overflow" in lower


def should_retry_overflow(attempts: int, compact_reason: str | None, tokens_before: int | None = None, tokens_after: int | None = None) -> bool:
    """Cap retries and skip when compact did not shrink enough.

    5% gate from Hermes ``TurnOverflow.compress_scored_by_tokens``
    (``turn_overflow.py:179-208``, ``new_tokens < original * 0.95`` at :203).
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/turn_overflow.py#L179-L208
    """
    if attempts >= MAX_OVERFLOW_COMPACTION_ATTEMPTS:
        return False
    if compact_reason in ("nothing_to_compact", "no_window", "failed", "aborted"):
        return False
    if (
        compact_reason != "below_threshold"
        and tokens_before is not None
        and tokens_after is not None
        and tokens_before > 0
        and tokens_after >= tokens_before * MIN_SHRINK_RATIO
    ):
        return False  # Hermes compress_scored_by_tokens :203 is after < before * 0.95
    return True


def _temporal_anchoring_rule() -> str:
    """Dated past-tense rule for the summarizer. Near-copy of Hermes.

    Adapted from ``ContextCompressor._temporal_anchoring_rule``
    (``context_compressor.py:3392-3405``).
    https://github.com/NousResearch/hermes-agent/blob/v2026.9.7/agent/context_compressor.py#L3392-L3405
    Copyright (c) 2025 Nous Research. MIT License.
    """
    today = datetime.date.today().isoformat()
    return (
        "\nTEMPORAL ANCHORING: The current date is %s. When an "
        "action has already been carried out, phrase it as a completed, "
        "dated, past-tense fact rather than an open instruction. For "
        "example, rewrite \"email John about the proposal\" as \"Sent the "
        "proposal email to John on %s.\" Never leave a finished "
        "action worded as if it still needs doing, and never invent a date "
        "for work that has not happened yet.\n" % (today, today)
    )


def _strip_reasoning_from(messages: list[dict[str, Any]], start: int) -> list[dict[str, Any]]:
    return [
        {k: v for k, v in m.items() if k not in _REASONING_REPLAY_KEYS}
        if i >= start and any(k in m for k in _REASONING_REPLAY_KEYS)
        else m
        for i, m in enumerate(messages)
    ]


def _choose_cut(messages: list[dict[str, Any]], keep: int, prev_kept: int) -> tuple[int | None, tuple[Any, ...]]:
    """Ceiling walk, optional tail-pressure stub, then last-user snap.

    Returns ``(new_cut, stubbed_ids)`` or ``(None, stubbed_ids)``.
    """
    def cut_for(msgs: list[dict[str, Any]]) -> int | None:
        cut = find_cut_index(msgs, keep, start_index=prev_kept)
        if cut is not None:
            cut = ensure_last_user_in_tail(msgs, cut, prev_kept, keep)
            if cut is not None and cut > prev_kept:
                return cut
        return None

    first = cut_for(messages)
    if first is not None:
        return first, ()
    # #10896: the group fit keep, but last user + group did not. Stub once,
    # then re-walk and re-snap; the stub fits the pair.
    work, stubbed_ids = pressure_stub_newest_tool_group(messages, keep, prev_kept)
    cut = cut_for(work)
    if cut is not None:
        return cut, stubbed_ids
    # Reasoning cannot be stubbed and the current turn must stay. Only when the
    # current turn itself overfills keep (so chats that already fit are not
    # compacted), cut at the last real user and measure it without reasoning.
    last_user = max((i for i, m in enumerate(messages) if _is_real_user(m)), default=None)
    if (
        last_user is None
        or not any(_reaches_llm(m) for m in messages[prev_kept:last_user])
        or estimate_tokens(messages[last_user:]) <= keep
    ):
        return None, stubbed_ids
    stripped = _strip_reasoning_from(messages, last_user)
    if all(a is b for a, b in zip(stripped, messages)):
        return None, stubbed_ids
    work, stubbed_ids = pressure_stub_newest_tool_group(stripped, keep, prev_kept)
    return (last_user if estimate_tokens(work[last_user:]) <= keep else None), stubbed_ids


def _summarizer_user_body(
    conversation_text: str,
    previous_summary: str,
    *,
    focus: str | None = None,
) -> str:
    temporal = _temporal_anchoring_rule()
    if previous_summary:
        body = (
            "<previous-summary>\n" + previous_summary + "\n</previous-summary>\n\n"
            + "<conversation>\n" + conversation_text + "\n</conversation>\n\n"
            + UPDATE_SUMMARIZATION_PROMPT + temporal
        )
    else:
        body = (
            "<conversation>\n" + conversation_text + "\n</conversation>\n\n"
            + SUMMARIZATION_PROMPT + temporal
        )
    focus_text = (focus or "").strip()
    if focus_text:
        body += "\n\nKeep details about: " + focus_text
    return body


def _summarizer_prompt_tokens(user_body: str) -> int:
    return (
        estimate_message_tokens({"role": "system", "content": SUMMARIZATION_SYSTEM_PROMPT})
        + estimate_tokens_rough(user_body)
    )


def _next_summary_chunk(
    lines: list[str],
    start: int,
    *,
    window: int,
    max_out: int,
    previous_summary: str,
    focus: str | None = None,
) -> tuple[str, int] | None:
    def fits(text: str) -> bool:
        body = _summarizer_user_body(text, previous_summary, focus=focus)
        return _summarizer_prompt_tokens(body) + max_out + gen_reserve(window) <= window

    first_line = lines[start]
    if not fits(first_line):
        cur = first_line
        while len(cur) > 32:
            cur = cur[:max(32, len(cur) * 3 // 4)]
            candidate = cur + _SUMMARIZER_TURN_TRUNCATION_MARKER
            if fits(candidate):
                return candidate, start + 1
        return None

    end = start + 1
    while end < len(lines) and fits("\n".join(lines[start:end + 1])):
        end += 1

    return "\n".join(lines[start:end]), end


def _cap_running_summary(summary: str, window: int) -> str:
    budget = _summary_budget(window)
    limit = budget * CHARS_PER_TOKEN
    marker = _SUMMARY_TRUNCATION_MARKER
    while True:
        if len(summary) > limit:
            summary = summary[:max(0, limit - len(marker))] + marker
        if estimate_tokens(summary_pair(summary)) <= budget or len(summary) <= 32:
            return summary
        limit = max(32, len(summary) * 3 // 4)


def _summarize_bounded(
    client: LlmClient,
    slice_messages: list[dict[str, Any]],
    *,
    window: int,
    max_out: int,
    previous_summary: str,
    cancel: SendCancellation | None,
    stale: Callable[[], bool],
    focus: str | None = None,
) -> tuple[str | None, str]:
    lines = _summary_lines(slice_messages)

    running = previous_summary
    idx = 0
    summarizer_extra = {"reasoning": {"effort": "low"}}

    def _request_summary(user_body: str, max_tokens_out: int) -> dict[str, Any]:
        return client.request_with_tools(
            [
                {"role": "system", "content": SUMMARIZATION_SYSTEM_PROMPT},
                {"role": "user", "content": user_body},
            ],
            max_tokens=max_tokens_out,
            tools=None,
            stream=False,
            cancel=cancel,
            prepend_dev_build_system_prefix=False,
            chat_extra=summarizer_extra,
        )

    while idx < len(lines):
        cancelled = is_cancelled(cancel)
        if cancelled or stale():
            log.info(
                "Compaction aborted before chunk at line %d/%d: %s",
                idx,
                len(lines),
                "stop requested" if cancelled else "session messages replaced",
            )
            return None, "aborted"

        next_chunk = _next_summary_chunk(
            lines,
            idx,
            window=window,
            max_out=max_out,
            previous_summary=running,
            focus=focus,
        )
        if next_chunk is None:
            log.warning(
                "Compaction failed: turn %d of %d cannot fit the summarizer window (window=%s max_out=%s line_chars=%d)",
                idx + 1,
                len(lines),
                window,
                max_out,
                len(lines[idx]),
            )
            return None, "failed"

        chunk_text, next_idx = next_chunk
        user_body = _summarizer_user_body(chunk_text, running, focus=focus)

        # Reasoning models may burn max_tokens on thinking and return empty content.
        # The chunk is packed for max_out only, so a larger retry must fit in what
        # is left; servers such as vLLM reject prompt + max_tokens over the window.
        room = window - gen_reserve(window) - _summarizer_prompt_tokens(user_body)
        retry_cap = min(max(max_out * 2, 2048), 8192, room)
        attempt_outs = (max_out, retry_cap) if retry_cap > max_out else (max_out,)

        content = ""
        finish_reason: str | None = None
        for attempt_idx, max_tokens_out in enumerate(attempt_outs):
            try:
                result = _request_summary(user_body, max_tokens_out)
            except Exception as exc:
                if auth_line_for_error(exc) is not None:
                    raise
                log.exception(
                    "Compaction failed: summarizer request raised (window=%s max_out=%s)",
                    window,
                    max_tokens_out,
                )
                return None, "failed"
            if is_cancelled(cancel):
                log.info("Compaction aborted: stop requested after summarizer reply")
                return None, "aborted"
            content = result.get("content") or ""
            finish_reason = result.get("finish_reason")
            if content.strip():
                break
            if attempt_idx + 1 >= len(attempt_outs):
                log.warning(
                    "Compaction failed: summarizer reply empty (attempts=%d, finish_reason=%s, max_out=%s, tool_calls=%s)",
                    attempt_idx + 1,
                    finish_reason,
                    max_tokens_out,
                    bool(result.get("tool_calls")),
                )
                return None, "failed"
            log.warning(
                "Compaction summarizer empty (finish_reason=%s, max_out=%s); retrying with max_out=%s",
                finish_reason,
                max_tokens_out,
                attempt_outs[attempt_idx + 1],
            )

        running = _cap_running_summary(content, window)
        idx = next_idx

    return running, "ok"


def compact_session(
    session: ChatSession,
    client: LlmClient,
    *,
    window: int | None,
    tools: Any = None,
    max_tokens: int | None = None,
    cancel: SendCancellation | None = None,
    force: bool = False,
    status_callback: Callable[[str], None] | None = None,
    focus: str | None = None,
) -> CompactResult:
    """May call LlmClient (blocking). Must run off the UI thread.

    Must already be inside ``llm_request_lane``; must not take the lane itself.
    Do not read ``client.config["chat_max_tokens"]`` — that key is not on
    ``LlmClient.config``.
    """
    messages = session.messages
    if not messages:
        return CompactResult(False, "nothing_to_compact")

    tool_tokens = tool_schema_tokens(tools)
    view = messages_for_llm(session)
    state = session.compaction
    # Hermes estimate_request_tokens_rough (model_metadata.py:2155-2167):
    # count the request, not just the transcript.
    gate_tokens = estimate_tokens(view) + tool_tokens
    tail = request_tail(session)
    tail_tokens = (
        estimate_message_tokens({"role": "user", "content": tail})
        if tail
        else 0
    )
    before = gate_tokens + tail_tokens
    if window is None or window <= 0:
        # No denominator → no remaining-budget clamp. Skip proactive *and* force.
        return CompactResult(False, "no_window", before, before)

    if not force and not should_compact(before, window):
        return CompactResult(False, "below_threshold", before, before)

    system_tokens = estimate_message_tokens(messages[0])
    keep = keep_recent_tokens(window, system_tokens, tool_tokens, force=force, snapshot_tokens=tail_tokens)
    if keep is None:
        log.debug("Compaction skipped: system+snapshot+tools fill window=%s (before=%s)", window, before)
        return CompactResult(False, "nothing_to_compact", before, before)

    prev_kept = state.first_kept_index if state is not None else 1
    new_cut, stubbed_ids = _choose_cut(messages, keep, prev_kept)
    if new_cut is None:
        log.debug(
            "Compaction skipped: no cut (window=%s keep=%s prev_kept=%s n_messages=%d)",
            window,
            keep,
            prev_kept,
            len(messages),
        )
        return CompactResult(False, "nothing_to_compact", before, before)

    # NEVER messages[0]; originals (stubs are view-only / serialize-only).
    slice_to_summarize = messages[prev_kept:new_cut]

    if status_callback:
        status_callback(_("Compacting conversation..."))

    max_out = _summarizer_max_out(window)
    if max_tokens is not None and max_tokens > 0:
        max_out = min(max_out, max_tokens)

    previous = state.summary if state else ""
    # Summarize in bounded chunks so the summarizer prompt stays inside window - gen_reserve.
    summary, reason = _summarize_bounded(
        client,
        slice_to_summarize,
        window=window,
        max_out=max_out,
        previous_summary=previous,
        cancel=cancel,
        stale=lambda: session.messages is not messages,
        focus=focus,
    )
    if summary is None:
        return CompactResult(False, reason, before, before)

    # Clear replaces session.messages while this call is blocked in the
    # summarizer. Skip the assign when the list has changed, or the summary
    # of the deleted chat lands on the new one.
    if session.messages is not messages:
        log.info("Compaction aborted: session messages replaced while summarizing")
        return CompactResult(False, "aborted", before, before)

    session.compaction = CompactionState(
        summary=summary,
        first_kept_index=new_cut,  # monotonic: new_cut > prev_kept
        stubbed_tool_call_ids=stubbed_ids,
        kept_message_id=id(messages[new_cut]),
    )
    after = estimate_tokens(messages_for_llm(session)) + tool_tokens + tail_tokens
    reserve = gen_reserve(window)
    if after > window - reserve:
        session.compaction = state  # revert; do not ship a too-large view
        log.warning(
            "Compaction failed: compacted view over budget window=%s reserve=%s tokens_before=%s tokens_after=%s cut=%s prev_kept=%s",
            window,
            reserve,
            before,
            after,
            new_cut,
            prev_kept,
        )
        return CompactResult(False, "failed", before, after)
    log.info(
        "Compaction ok window=%s tokens_before=%s tokens_after=%s cut=%s prev_kept=%s",
        window,
        before,
        after,
        new_cut,
        prev_kept,
    )
    if status_callback:
        status_callback(_("Thinking..."))
    return CompactResult(True, "ok", before, after)
