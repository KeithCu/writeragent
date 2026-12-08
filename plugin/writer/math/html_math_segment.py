# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Split HTML fragments into prose HTML, verbatim MathML, and TeX math runs.

We extract byte-for-byte ``<math>...</math>`` so LibreOffice's MathML importer sees
the same markup the model sent. TeX islands use ``$...$``, ``$$...$$``,
``\\(...\\)``, and ``\\[...\\]``. Single ``$`` follows Pandoc's conservative rules
plus currency guards, so ``R$ 12.798,82`` stays prose.
Unclosed ``<math`` tails are surfaced as a final HTML chunk (nothing silently
dropped). Incomplete TeX delimiters are left as HTML by advancing the scan.
HTML tags, comments, and ``<script>``, ``<style>``, ``<code>``, and ``<pre>`` bodies are ignored while scanning, so a ``$`` in markup is prose.
Spreadsheet cell and column references (``$A$1``, ``$A:$B``) are masked before the TeX scan so their ``$`` signs stay prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

_MATH_OPEN_RE = re.compile(r"<math\b", re.IGNORECASE)
_MATH_CLOSE_RE = re.compile(r"</math\s*>", re.IGNORECASE)

TexDelim = Literal["$$", "$", "\\[", "\\("]
_TEX_DELIMS: dict[str, tuple[str, bool]] = {
    "$$": ("$$", True),
    "\\[": ("\\]", True),
    "\\(": ("\\)", False),
    "$": ("$", False),
}

_MASK_CHAR = "\x00"
_HTML_NONTEXT_RE = re.compile(
    r"(?is)"
    r"<!--.*?-->"
    # One alternation for all body-blanked elements; mask() reads group 3 as the generic tag name to keep <math> visible.
    r"|<(script|style|code|pre)(?=[\s/>])[^>]*>(?:.*?</\1\s*>|.*\Z)"
    # No ``$`` in the tag name or unquoted body: in ``$x<y$ and <i>`` the ``<y$...>`` run is TeX, not a tag.
    r"|<(/?)([A-Za-z][^\s/>$]*)(?:\"[^\"]*\"|'[^']*'|[^'\"$>])*>"
)


_CELL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_$])(?:\$?[A-Z]{1,3}\$?[0-9]+(?::\$?[A-Z]{1,3}\$?[0-9]+)?|\$[A-Z]{1,3}:\$[A-Z]{1,3})(?![A-Za-z0-9_$])"
)


def _mask_html_nontext(s: str) -> str:
    """Blank HTML markup so a delimiter in it is prose, not math.

    Attributes, comments, and ``<script>``, ``<style>``, ``<code>``, and
    ``<pre>`` bodies are blanked; a missing end tag blanks the rest of the
    fragment. Nested elements like ``<pre><code>...</code></pre>`` are blanked
    as one span because the outer name is ``pre``. ``<math`` tags stay visible
    because callers look for them. Same length, so indices still address *s*.
    ``\\x00`` is not whitespace, alphanumeric, or a delimiter, so currency and
    escape rules next to a tag do not change.
    """

    def mask(m: re.Match[str]) -> str:
        if (m.group(3) or "").lower().startswith("math"):
            return m.group(0)
        return _MASK_CHAR * (m.end() - m.start())

    return _HTML_NONTEXT_RE.sub(mask, s)


def _mask_for_tex_scan(s: str) -> str:
    """Blank HTML markup and Calc cell/column references before scanning for TeX delimiters.

    Calc absolute references (``$A$1:$B$2``, ``$A:$B``) are not TeX delimiters; without this
    mask, ``Select $A:$B`` pairs the two dollar signs and inserts ``A:`` as a Math object.
    Uppercase only; a reference directly followed by ``$`` (``$H2$``) is left as TeX.
    """
    masked = _mask_html_nontext(s)
    return _CELL_REF_RE.sub(
        lambda m: _MASK_CHAR * (m.end() - m.start()) if "$" in m.group(0) else m.group(0),
        masked,
    )


@dataclass(frozen=True)
class MathSegment:
    """One ordered piece of a mixed HTML + math fragment."""

    kind: Literal["html", "math", "tex"]
    text: str
    # Meaningful for ``math`` / ``tex``; False for ``html``.
    display_block: bool = False
    # TeX opening delimiter for ``tex`` segments, ``""`` for ``html`` / ``math``.
    delim: str = ""

    @property
    def source(self) -> str:
        """Original delimiter-wrapped text for TeX segments, or ``text`` otherwise."""
        if self.delim:
            return f"{self.delim}{self.text}{_TEX_DELIMS[self.delim][0]}"
        return self.text


def html_fragment_contains_mathml(fragment: str) -> bool:
    """Fast check for MathML root elements."""
    return _MATH_OPEN_RE.search(_mask_html_nontext(fragment)) is not None


def _is_escaped(s: str, idx: int) -> bool:
    n = 0
    j = idx - 1
    while j >= 0 and s[j] == "\\":
        n += 1
        j -= 1
    return n % 2 == 1


# A single ``$`` must not open a TeX region just because the next
# character is not a digit. That guard only covers ``$100``; in
# ``R$ 12.798,82`` a space follows the sign, so the first ``R$``
# opens math and the *second* ``R$`` in the same sentence closes
# it — the prose between them is handed to
# ``convert_latex_to_starmath`` and inserted as a Math OLE object,
# one ``<mi>`` per letter (italic, spaces eaten), and it vanishes
# from the text layer. Money and inline TeX differ in shape, so
# the guards below test both sides of the delimiter (Pandoc's
# rules plus currency prefixes) instead of the single character
# after it. See docs/writer/math-tex.md.
def _is_currency_dollar(s: str, idx: int) -> bool:
    """True when ``$`` at *idx* reads as currency and must not open TeX math.

    Covers the shapes money actually takes in prose: a letter-prefixed code
    (``R$``, ``US$``, ``A$``), an amount right after (``$100``, ``$ 12.798,82``,
    ``$.50``), and an amount right before (``100$``). TeX inline math never
    opens on a space or a digit, so nothing legitimate is lost.
    """
    prev = s[idx - 1] if idx > 0 else ""
    if prev.isalnum():
        return True
    nxt = s[idx + 1 : idx + 2]
    return not nxt or nxt.isspace() or nxt.isdigit() or nxt in ".,"


def _is_tex_dollar_close(s: str, body_start: int, j: int) -> bool:
    """True when ``$`` at *j* can close the inline region opened at *body_start*.

    Pandoc's close rule only: a non-space on the left and no digit on the right.
    A later ``$ 500`` (space before the sign) cannot close; a letter-prefixed
    ``R$`` still can, because ``R`` is a non-space. Do not reuse
    :func:`_is_currency_dollar` here — it is true for the closer in ``$x$``
    (``x`` is alphanumeric) and would kill real inline math.
    """
    if j <= body_start or s[j - 1].isspace():
        return False
    nxt = s[j + 1 : j + 2]
    return not nxt.isdigit()


def html_fragment_contains_tex_math(fragment: str) -> bool:
    """True only when a *complete* TeX region exists (conservative ``$`` rules).

    Agrees with segment_html_with_mixed_math on prose and currency (a ``$`` pair
    there is complete or not). A ``<math>`` span can swallow a complete TeX
    region, so ``True`` here does not guarantee a ``tex`` segment.
    """
    return _next_complete_tex_region(_mask_for_tex_scan(fragment), 0, set()) is not None


def html_fragment_contains_mixed_math(fragment: str) -> bool:
    """True if the fragment should use the mixed HTML + math insert path."""
    return html_fragment_contains_mathml(fragment) or html_fragment_contains_tex_math(fragment)


def _tag_end(s: str, start: int) -> int:
    """Return index of ``>`` closing the tag that begins at *start*, or -1."""
    i = start
    in_single = False
    in_double = False
    while i < len(s):
        c = s[i]
        if c == "'" and not in_double:
            in_single = not in_single
        elif c == '"' and not in_single:
            in_double = not in_double
        elif c == ">" and not in_single and not in_double:
            return i
        i += 1
    return -1


def _display_block_from_open_tag(open_tag: str) -> bool:
    """True for display-style math per MathML / common authoring conventions."""
    for attr, block_val, inline_val in (
        ("display", "block", "inline"),
        ("mode", "display", "inline"),
    ):
        m = re.search(rf"\b{attr}\s*=\s*(['\"])(.*?)\1", open_tag, flags=re.IGNORECASE | re.DOTALL)
        if m:
            v = m.group(2).strip().lower()
            if v == block_val:
                return True
            if v == inline_val:
                return False
    return False


def _scan_next_tex_open(s: str, pos: int) -> tuple[int, TexDelim, bool] | None:
    """Return ``(index, delimiter, display_block)`` for the next TeX opener, or None."""
    n = len(s)
    i = pos
    while i < n:
        if _is_escaped(s, i):
            i += 1
            continue
        two = s[i : i + 2]
        if len(two) == 2 and two in _TEX_DELIMS:
            return (i, cast("TexDelim", two), _TEX_DELIMS[two][1])
        if s[i] == "$":
            if _is_currency_dollar(s, i):
                i += 1
                continue
            return (i, "$", False)
        i += 1
    return None


def _try_close_tex(s: str, open_start: int, delim: TexDelim) -> int | None:
    """If *delim* closes, return the end index (exclusive); else None."""
    body_start = open_start + len(delim)
    closer = _TEX_DELIMS[delim][0]
    j = body_start
    while j < len(s):
        if (
            s.startswith(closer, j)
            and not _is_escaped(s, j)
            and (delim != "$" or _is_tex_dollar_close(s, body_start, j))
        ):
            return j + len(closer)
        j += 1
    return None


def _next_complete_tex_region(
    s: str, pos: int, no_close: set[TexDelim]
) -> tuple[int, int, TexDelim, bool] | None:
    """First closed TeX region at/after *pos*: ``(start, end, delimiter, display)``.

    *no_close* holds delimiter kinds whose close scan already failed to the end of
    *s*; such a kind cannot close later either. Share it across calls so prose with
    unclosed ``$`` does not rescan the tail per opener.
    """
    while True:
        opened = _scan_next_tex_open(s, pos)
        if opened is None:
            return None
        open_start, delim, display_block = opened
        if delim not in no_close:
            end = _try_close_tex(s, open_start, delim)
            if end is not None:
                return (open_start, end, delim, display_block)
            no_close.add(delim)
        # Skip past this opener so e.g. unclosed ``$$`` does not re-scan the 2nd ``$``.
        pos = open_start + len(delim)


def segment_html_with_mixed_math(fragment: str) -> list[MathSegment]:
    """Split *fragment* into ``html``, ``math``, and ``tex`` segments in order."""
    masked = _mask_for_tex_scan(fragment)
    out: list[MathSegment] = []
    no_close: set[TexDelim] = set()
    pos = 0
    # Cache the next TeX region: recomputing it per loop iteration would rescan the whole
    # tail for every <math> segment (quadratic). ``no_more_tex`` is final because pos
    # only moves forward, and a cached region whose start is still at/after pos is
    # exactly what a fresh scan from pos would return.
    tex_region: tuple[int, int, TexDelim, bool] | None = None
    no_more_tex = False
    while pos < len(fragment):
        m_open = _MATH_OPEN_RE.search(masked, pos)
        if tex_region is not None and tex_region[0] < pos:
            tex_region = None
        if tex_region is None and not no_more_tex:
            tex_region = _next_complete_tex_region(masked, pos, no_close)
            no_more_tex = tex_region is None

        if not m_open and not tex_region:
            out.append(MathSegment(kind="html", text=fragment[pos:]))
            break

        if m_open and (not tex_region or m_open.start() <= tex_region[0]):
            math_start = m_open.start()
            if math_start > pos:
                out.append(MathSegment(kind="html", text=fragment[pos:math_start]))
            gt = _tag_end(fragment, math_start)
            close_m = _MATH_CLOSE_RE.search(masked, gt + 1) if gt >= 0 else None
            if not close_m:
                out.append(MathSegment(kind="html", text=fragment[math_start:]))
                break
            open_tag = fragment[math_start : gt + 1]
            display = _display_block_from_open_tag(open_tag)
            math_xml = fragment[math_start : close_m.end()]
            out.append(MathSegment(kind="math", text=math_xml, display_block=display))
            pos = close_m.end()
            continue

        # TeX strictly before <math, or no math at this step
        assert tex_region is not None
        t_start, t_end, t_delim, display_block = tex_region
        if t_start > pos:
            out.append(MathSegment(kind="html", text=fragment[pos:t_start]))
        out.append(
            MathSegment(
                kind="tex",
                text=fragment[t_start + len(t_delim) : t_end - len(t_delim)],
                display_block=display_block,
                delim=t_delim,
            )
        )
        pos = t_end

    return out


MATH_TOKEN_RE = re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")


def math_token_prefix(nonce: str) -> str:
    """Placeholder prefix for *nonce*, used by ``field_restore.find_tokens`` and the import leftover guard."""
    return f"[[WA-MATH:{nonce}:"


def math_placeholders(html: str, nonce: str) -> tuple[str, list[MathSegment]]:
    """Replace math and TeX segments in *html* with ``[[WA-MATH:<nonce>:<i>]]`` tokens.

    In an HTML segment next to a display math segment, drops the touching whitespace run
    when it contains fewer than two newlines (a blank line is kept as a paragraph break).
    """
    segs = segment_html_with_mixed_math(html)
    parts: list[str] = []
    formulas: list[MathSegment] = []
    for idx, seg in enumerate(segs):
        if seg.kind == "html":
            text = seg.text
            if idx > 0 and segs[idx - 1].display_block:
                lead = text[: len(text) - len(text.lstrip(" \t\r\n"))]
                if lead and lead.count("\n") < 2:
                    text = text[len(lead) :]
            if idx + 1 < len(segs) and segs[idx + 1].display_block:
                trail = text[len(text.rstrip(" \t\r\n")) :]
                if trail and trail.count("\n") < 2:
                    text = text[: len(text) - len(trail)]
            parts.append(text)
        else:
            parts.append(f"{math_token_prefix(nonce)}{len(formulas)}]]")
            formulas.append(seg)
    return "".join(parts), formulas
