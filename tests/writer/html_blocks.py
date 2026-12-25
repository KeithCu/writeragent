# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python HTML block lookup and text-node replacement helpers for Writer tests (no UNO imports)."""

from __future__ import annotations

import html as html_mod
import re
from typing import Any

_PDIV = "<!--Next 'div' was a 'text:p'.-->"
_TAG_RE = re.compile(r"<!--.*?-->|<(/?)([A-Za-z][A-Za-z0-9]*)\b[^>]*?(/?)>", re.S)
_VOID_TAGS = frozenset({"img", "br", "hr", "col", "meta", "input"})


def _parse_elements(html: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    stack: list[int] = []
    for m in _TAG_RE.finditer(html):
        if m.group(0).startswith("<!--"):
            continue
        close, tag, selfclose = m.group(1), m.group(2).lower(), m.group(3)
        if close:
            while stack:
                idx = stack.pop()
                out[idx]["end"] = m.end()
                if out[idx]["tag"] == tag:
                    break
            continue
        out.append({
            "tag": tag,
            "start": m.start(),
            "end": m.end(),
            "open": m.group(0),
            "depth": len(stack),
            "parent": stack[-1] if stack else None,
        })
        if not selfclose and tag not in _VOID_TAGS:
            stack.append(len(out) - 1)
    return out


def _find_in_text(html: str, needle: str, start: int, end: int) -> int:
    """``html.find`` that skips hits inside a tag, such as the same words in a link's address."""
    pos = html.find(needle, start, end)
    while pos >= 0 and html.rfind("<", 0, pos) > html.rfind(">", 0, pos):
        pos = html.find(needle, pos + 1, end)
    return pos


def block_span_for(
    html: str, needle: str, *, search_from: int = 0, search_to: int | None = None
) -> tuple[int, int, str] | None:
    """Return ``(start, end, block_html)`` for the outermost block holding *needle* (wrapping ``<li>`` in its list tag)."""
    hi = len(html) if search_to is None else search_to
    els = _parse_elements(html)
    candidates = [
        e for e in els
        if e["start"] >= search_from and e["end"] <= hi
        and (e["tag"] == "p" or re.fullmatch(r"h[1-6]", e["tag"]) or (e["tag"] == "div" and "data-lo-style=" in e["open"]))
    ]
    norm_needle = needle.replace("\xa0", " ")
    chosen: dict[str, Any] | None = None
    pos = _find_in_text(html, needle, search_from, hi)
    if pos < 0:
        pos = _find_in_text(html, html_mod.escape(needle, quote=False), search_from, hi)
    if pos >= 0:
        holds = [e for e in candidates if e["start"] <= pos < e["end"]]
        if holds:
            chosen = min(holds, key=lambda x: x["depth"])
    if chosen is None:
        # Match against tag-stripped text (stripping ruby readings and normalising whitespace)
        # when inline markup splits *needle* or HTML normalises leading/tab spaces.
        norm_ws = re.sub(r"[ \t]+", " ", norm_needle).strip()
        for el in candidates:
            chunk = re.sub(r"<(?:rt|rp)\b[^>]*>.*?</(?:rt|rp)>", "", html[el["start"]:el["end"]], flags=re.S)
            plain = html_mod.unescape(re.sub(r"<[^>]+>", "", chunk)).replace("\xa0", " ")
            if norm_needle in plain or (norm_ws and norm_ws in re.sub(r"[ \t]+", " ", plain).strip()):
                chosen = el
                break
    if chosen is None and len(norm_needle.strip()) >= 8:
        # Fallback when an inline annotation/footnote body sits inside the paragraph text.
        stripped = norm_needle.strip()
        head, tail = stripped[:5], stripped[-5:]
        for el in candidates:
            plain = html_mod.unescape(re.sub(r"<[^>]+>", "", html[el["start"]:el["end"]])).replace("\xa0", " ")
            hpos = plain.find(head)
            if hpos >= 0 and plain.find(tail, hpos + len(head)) >= 0:
                chosen = el
                break
    if chosen is None:
        return None
    parent = els[chosen["parent"]] if chosen["parent"] is not None else None
    if parent is not None and parent["tag"] == "li" and parent["parent"] is not None:
        lst = els[parent["parent"]]
        wrapped = f"{lst['open']}{html[parent['start']:parent['end']]}</{lst['tag']}>"
        return parent["start"], parent["end"], wrapped
    start = chosen["start"]
    lead = html[:start].rstrip()
    if lead.endswith(_PDIV):
        start = len(lead) - len(_PDIV)
    return start, chosen["end"], html[start:chosen["end"]]


def replace_in_html_text(fragment: str, old: str, new: str) -> str | None:
    """Replace the first occurrence of *old* with *new* in HTML text nodes only (never inside tags/attributes)."""
    parts = re.split(r"(<[^>]+>)", fragment)
    for idx in range(0, len(parts), 2):
        if old in parts[idx]:
            parts[idx] = parts[idx].replace(old, new, 1)
            return "".join(parts)
    return None
