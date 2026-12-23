# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-string helpers for tokenisation and UTF-16 length measurement."""

from __future__ import annotations

import re
import unicodedata

_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def _deaccent(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if unicodedata.category(c) != "Mn")


def raw_tokens(text: str) -> list[str]:
    """Lowercase, deaccent, strip punctuation, and return tokens of length >= 2."""
    cleaned = _PUNCT_RE.sub(" ", _deaccent(text.lower()))
    return [t for t in cleaned.split() if len(t) >= 2]


def utf16_units(text: str) -> int:
    """Length of *text* in UTF-16 code units, which is how LibreOffice counts string lengths and positions."""
    return len(text.encode("utf-16-le")) // 2
