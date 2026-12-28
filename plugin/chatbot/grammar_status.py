# WriterAgent - Native Grammar Status Formatting
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Formatting helpers for realtime grammar and language detection sidebar status."""

from __future__ import annotations

from typing import Any, Literal

_GRAMMAR_STATUS_PREVIEW_CHARS = 10
_GRAMMAR_STATUS_RESULT_CHARS = 120
_GRAMMAR_PREFIX = "Grammar:"
_LANGUAGE_PREFIX = "Language:"


def is_grammar_status(text: str) -> bool:
    """True when the sidebar status text is a grammar or language-detection line."""
    return text.startswith((_GRAMMAR_PREFIX, _LANGUAGE_PREFIX))


def _clip_grammar_status_preview(s: str) -> str:
    """One-line snippet for the sidebar status field (short to save space)."""
    compact = " ".join(s.strip().split())
    if not compact:
        return "(empty)"
    if len(compact) <= _GRAMMAR_STATUS_PREVIEW_CHARS:
        return compact
    return f"{compact[:_GRAMMAR_STATUS_PREVIEW_CHARS]}…"


def _grammar_status_area(phase: str, result: str, preview: str) -> Literal["language", "grammar"]:
    """Sidebar label bucket: language-detection LLM / failures vs grammar pipeline."""
    if phase == "request" and result == "Detecting language":
        return "language"
    # SidebarGrammarStatus clips the preview to _GRAMMAR_STATUS_PREVIEW_CHARS before
    # this runs (slice_preview_debug), so a language-detection failure arrives as
    # "Language d…". Both spellings map to the language bucket.
    clipped = preview.strip().lower()
    if phase == "failed" and clipped in ("language detection", "language d\u2026"):
        return "language"
    return "grammar"


def format_grammar_status(data: dict[str, Any]) -> str:
    """Format native grammar proofreader progress for the sidebar status field."""
    phase = str(data.get("phase") or "")
    preview_raw = str(data.get("preview") or "")
    # Exception and status results may span multiple lines or be excessively long;
    # collapse whitespace onto one line and clip to keep the sidebar status display compact.
    result = " ".join(str(data.get("result") or "").split())
    if len(result) > _GRAMMAR_STATUS_RESULT_CHARS:
        result = result[:_GRAMMAR_STATUS_RESULT_CHARS] + "…"
    length = int(data.get("length") or 0)
    elapsed = data.get("elapsed_ms")
    area = _grammar_status_area(phase, result, preview_raw)
    preview = _clip_grammar_status_preview(preview_raw)
    prefix = _LANGUAGE_PREFIX if area == "language" else _GRAMMAR_PREFIX
    if phase == "start":
        return f"{prefix} queued '{preview}' len {length}"
    if phase == "request":
        verb = "detecting" if area == "language" else "checking"
        base = f"{prefix} {verb} '{preview}' len {length}"
        if result and result not in ("LLM request", "LLM batch request", "Detecting language"):
            return f"{prefix} {result}"
        return base
    if phase == "ready":
        return f"{prefix} {result}"
    if phase == "done":
        suffix = result or "done"
        if elapsed is not None:
            suffix = f"{suffix}, {elapsed}ms"
        return f"{prefix} done '{preview}' len {length}: {suffix}"
    if phase == "failed":
        # Harper start failures already carry a full user-facing sentence.
        if preview_raw.strip() == "Harper" and result:
            return f"{prefix} {result}"
        return f"{prefix} failed '{preview}' len {length}: {result}"
    return f"{prefix} {phase or 'update'} '{preview}' len {length}"
