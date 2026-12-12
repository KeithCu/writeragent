# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-string rewrite prompt and scaffolding helpers for selection edits.

Shared across Writer, Calc, and Draw/Impress without importing UNO or Writer modules.
"""

from __future__ import annotations

_SCAFFOLD_LINE_PREFIXES = (
    "ORIGINAL VERSION:",
    "EDITED VERSION:",
    "Below is an edited version",
    "Ci-dessous se trouve une version",
    "Sous ce texte se trouve une version",
)


def build_writer_rewrite_prompt(original_text: str, instructions: str) -> str:
    """Return a direct rewrite prompt for selection edits."""
    return f"Rewrite the following text according to the instructions below. Output only the rewritten text with no labels, headings, or explanations.\n\nInstructions: {instructions}\n\nText to rewrite:\n{original_text}"


def strip_echoed_edit_scaffolding(text: str) -> str:
    """Remove completion-style markers some models echo into the edited text."""
    if not text:
        return text
    lines = text.split("\n")
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped in ("END OF DOCUMENT", "END OF DOCUMENT."):
            continue
        if any(stripped.startswith(prefix) for prefix in _SCAFFOLD_LINE_PREFIXES):
            continue
        kept.append(line)
    # Do not strip the whole result: a whitespace-only rewrite is valid edited text.
    result = "\n".join(kept)
    for trailer in ("END OF DOCUMENT.", "END OF DOCUMENT"):
        if result.endswith(trailer):
            result = result[: -len(trailer)].rstrip()
    return result
