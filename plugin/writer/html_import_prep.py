# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTML rewrites that run before the StarWriter import in ``html_import``.

Strips XHTML-export heading anchors and list labels, and swaps what StarWriter's HTML
parser would lose (empty-paragraph fillers, inline tabs, dropped line breaks, astral
characters, range bookmarks) for placeholder tokens that ``html_import`` resolves after
the import.
"""

from __future__ import annotations

import html as html_mod
import json
import re
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, final

from plugin.framework.json_utils import safe_json_loads

from . import xhtml_style_postprocess as xhtml_post

if TYPE_CHECKING:
    from collections.abc import Callable


# odf2xhtml (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:2069-2157) emits
# list-item labels (matched by xhtml_post.EXPORT_LIST_LABEL_RE) followed by
# <span class="odfLiEnd"/>&#160; (body.xsl:2612-2613 and :2683-2684 always write a
# trailing NBSP after odfLiEnd). StarWriter imports those spans as literal text on top
# of the native <ol>/<ul> numbering, so strip them and the trailing NBSP on import. When
# odfLiEnd directly follows a block start tag (an empty list item), the NBSP is kept
# because mark_empty_paragraphs runs before this strip; an item emptied here would reach
# StarWriter as an empty <p>, which it drops, shifting the numbering after it.
_ODF_LI_END_RE = re.compile(
    r"(<(?:p|h(?:10|[1-9])|li)\b[^>]*>)?"
    r'<span\b(?=[^>]*\bclass=(?:"[^"]*\bodfLiEnd\b[^"]*"|\'[^\']*\bodfLiEnd\b[^\']*\'))'
    r"[^>]*?(?:/>|>\s*</span>)"
    r"(\xa0|&#160;|&#xa0;|&nbsp;)?",
    re.IGNORECASE,
)

# LibreOffice's XHTML export emits two shapes of heading anchors (both owned by xhtml_post):
#   1. create-heading-anchor2 (xhtml_post.EXPORT_HEADING_ANCHOR_RE): stripped so the
#      outline style restores the chapter number on import without duplicating it.
#   2. text:h in mode list-item-children (xhtml_post.EXPORT_LIST_HEADING_ANCHOR_RE):
#      <hN ...>[list-label span]<a id="a_<label>_<title>">...title...</a><span class="odfLiEnd"/>…</hN>
#      Unwrapping this anchor keeps the heading text while preventing StarWriter from
#      minting a_… bookmarks.
_ANCHOR_OR_HEADING_END_RE = re.compile(r"<(/?)(a|h(?:10|[1-9]))(?=[\s/>])([^>]*)>", re.IGNORECASE)
_ODF_LI_END_AHEAD_RE = re.compile(
    r'\s*(?:<span\b[^>]*\bdata-lo-bookmark-end=[^>]*>\s*(?:</span>)?\s*)*'
    r'<span\b[^>]*\bclass=(?:"[^"]*\bodfLiEnd\b[^"]*"|\'[^\']*\bodfLiEnd\b[^\']*\')',
    re.IGNORECASE,
)


def _find_matching_anchor_end(html: str, start: int) -> tuple[int, int] | None:
    """Return ``(close_start, close_end)`` of the balanced ``</a>`` for an anchor opened at *start*."""
    depth = 1
    for m in _ANCHOR_OR_HEADING_END_RE.finditer(html, start):
        close = bool(m.group(1))
        tag = m.group(2).lower()
        attrs = m.group(3)
        if tag != "a":
            if close:
                return None
            continue
        if not close:
            if not re.search(r'(?:^|[\s"\'])/$', attrs):
                depth += 1
        else:
            depth -= 1
            if depth == 0:
                return m.start(), m.end()
    return None


def _unwrap_list_heading_anchors(html: str) -> str:
    """Unwrap ``<a id="a_...">title</a>`` anchors emitted on list-numbered headings."""
    out: list[str] = []
    pos = 0
    search = 0
    while True:
        m = xhtml_post.EXPORT_LIST_HEADING_ANCHOR_RE.search(html, search)
        if m is None:
            break
        close_span = _find_matching_anchor_end(html, m.end())
        if close_span is None:
            search = m.end()
            continue
        close_start, close_end = close_span
        anchor_id = m["id"]
        if m["span"] is not None:
            matched = (
                xhtml_post.export_heading_title_start(
                    xhtml_post.export_list_label_text(m["label"]),
                    anchor_id,
                )
                is not None
            )
        else:
            matched = (
                "data-lo-list=" in m["attrs"]
                or _ODF_LI_END_AHEAD_RE.match(html, close_end) is not None
            )
        if not matched:
            search = m.end()
            continue
        out.append(html[pos:m.start()])
        out.append(m["prefix"])
        out.append(html[m.end():close_start])
        pos = search = close_end
    if not out:
        return html
    out.append(html[pos:])
    return "".join(out)


def strip_export_heading_numbers(html: str) -> str:
    """Remove LibreOffice XHTML export heading-number and list-heading anchors from *html*."""
    if 'id="a_' not in html:
        return html

    def _replace(m: re.Match[str]) -> str:
        if (
            xhtml_post.export_heading_title_start(
                html_mod.unescape(m.group("label") or ""),
                m.group("id"),
            )
            is not None
        ):
            return m.group("open")
        return m.group(0)

    stripped = xhtml_post.EXPORT_HEADING_ANCHOR_RE.sub(_replace, html)
    if 'id="a_' not in stripped:
        return stripped
    return _unwrap_list_heading_anchors(stripped)


_OPEN_TAG_RE = re.compile(r"""<[a-zA-Z](?:"[^"]*"|'[^']*'|[^>"'])*>""")
# Matches one whole HTML attribute (quoted or unquoted); shared with html_import._strip_link_anchor_attrs.
TAG_ATTR_RE = re.compile(r'\s+([\w:-]+)(\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+))?')
_MODERN_PAGE_BREAK_RE = re.compile(r"""(["'=;]\s*)break-(before|after)\s*:\s*page(?![-\w])""", re.IGNORECASE)


def normalize_css_page_breaks(html: str) -> str:
    """Rewrite modern CSS ``break-before: page`` / ``break-after: page`` inside tag ``style`` attributes.

    LibreOffice's CSS1 parser (``aCSS1PropFnTab``, ``sw/source/filter/html/svxcss1.cxx:3080-3137``)
    lists ``page-break-before`` and ``page-break-after`` (with ``aPageBreakTable`` values
    ``auto``/``always``/``avoid``/``left``/``right``, ``svxcss1.cxx:223-230``), not the CSS
    Fragmentation property names ``break-before`` and ``break-after``.
    """
    low = html.lower()
    if "break-" not in low or "style" not in low:
        return html

    def _rewrite_attr(m: re.Match[str]) -> str:
        if m.group(1).lower() != "style" or not m.group(2):
            return m.group(0)
        return _MODERN_PAGE_BREAK_RE.sub(
            # No space after ':' because a space would end an unquoted style= attribute value.
            lambda b: f"{b[1]}page-break-{b[2].lower()}:always",
            m.group(0),
        )

    def _rewrite_tag(m: re.Match[str]) -> str:
        tag = m.group(0)
        low = tag.lower()
        if "style" not in low or "break-" not in low:
            return tag
        return TAG_ATTR_RE.sub(_rewrite_attr, tag)

    return _OPEN_TAG_RE.sub(_rewrite_tag, html)


def strip_export_list_labels(html: str) -> str:
    """Remove LibreOffice XHTML export list-label and list-end spans from *html*."""
    if "odfLiEnd" not in html and "display:block;float:" not in html:
        return html
    out = xhtml_post.EXPORT_LIST_LABEL_RE.sub("", html)
    if "odfLiEnd" not in out:
        return out
    return _ODF_LI_END_RE.sub(
        lambda m: (m.group(1) + (m.group(2) or "")) if m.group(1) else "",
        out,
    )


# LibreOffice's XHTML export (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl,
# template write-paragraph) writes a single &#160; into an empty paragraph,
# heading, or bare list item. StarWriter makes no paragraph for an empty block,
# so a token holds its place during import and html_import clears it afterwards.
# In a list item the label and the odfLiEnd span stand around it.
# A bookmark can stand before the filler; the token goes in front of it, because deleting text
# deletes a bookmark at its start.
_EMPTY_PARA_FILLER_RE = re.compile(
    r"(<(p|h[1-6]|li)\b[^>]*>(?:" + xhtml_post.EXPORT_LIST_LABEL_RE.pattern + r")?)"
    r"(?P<marks>(?:<(?:a|span)\b[^>]*(?:/>|></(?:a|span)>))*)\xa0(?P<end></\2>)",
    re.IGNORECASE | re.DOTALL,
)


def empty_paragraph_token(nonce: str) -> str:
    """Return the per-import placeholder token that html_import deletes after import (empty-paragraph fillers and held line breaks)."""
    return f"[[WA-EMPTY:{nonce}]]"


def mark_empty_paragraphs(html: str, nonce: str) -> tuple[str, bool]:
    """Replace lone U+00A0 empty-block fillers with a token; return (html, any_marked)."""
    if "\xa0" not in html:
        return html, False
    token = empty_paragraph_token(nonce)
    marked, count = _EMPTY_PARA_FILLER_RE.subn(lambda m: m[1] + token + m["marks"] + m["end"], html)
    return marked, count > 0


# StarWriter's HTML parser collapses literal U+0009 tabs in normal text to ASCII spaces.
# Inline tab runs not adjacent to line breaks (which are HTML source indentation) are
# held by a placeholder token during import and restored as real '\t' afterwards.
INLINE_TAB_RE = re.compile(r"(?<![\r\n\t])\t+(?![\r\n\t])")
_TAB_SKIP_TAGS = frozenset({"pre", "script", "style"})
_TAB_NON_TEXT_CONTAINERS = frozenset({
    "table", "thead", "tbody", "tfoot", "tr", "colgroup",
    "ul", "ol", "dl", "select", "head", "html",
})


def tab_token(nonce: str) -> str:
    """Return the per-import placeholder token for an inline tab character."""
    return f"[[WA-TAB:{nonce}]]"


@final
class _InlineTabMarker(xhtml_post.HtmlPassthroughParser):
    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token
        self._skip_depth = 0
        self._tags: list[str] = []
        self.marked = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _TAB_SKIP_TAGS:
            self._skip_depth += 1
        self._tags.append(t)
        self._out.append(self.get_starttag_text() or ("<%s>" % tag))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self.get_starttag_text() or ("<%s/>" % tag))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _TAB_SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        if t in self._tags:
            for idx in range(len(self._tags) - 1, -1, -1):
                if self._tags[idx] == t:
                    del self._tags[idx:]
                    break
        self._out.append("</%s>" % tag)

    def handle_data(self, data: str) -> None:
        top_or_body = not self._tags or self._tags[-1] == "body"
        in_non_text = bool(self._tags) and self._tags[-1] in _TAB_NON_TEXT_CONTAINERS
        if (
            "\t" in data
            and self._skip_depth == 0
            and not in_non_text
            and not (top_or_body and not data.strip())
        ):
            replaced, count = INLINE_TAB_RE.subn(lambda m: self._token * len(m.group(0)), data)
            if count:
                self.marked = True
                self._out.append(replaced)
                return
        super().handle_data(data)


def mark_inline_tabs(html: str, nonce: str) -> tuple[str, bool]:
    """Replace inline ``\\t`` in HTML text with a placeholder token; return ``(html, any_marked)``."""
    if "\t" not in html:
        return html, False
    marker = _InlineTabMarker(tab_token(nonce))
    marker.feed(html)
    marker.close()
    return marker.result(), marker.marked


_VERTICAL_ALIGN_RE = re.compile(r"(?:^|;)\s*vertical-align\s*:\s*(super|sub)\b", re.IGNORECASE)
_FONT_PERCENT_RE = re.compile(r"(?:^|;)\s*font-size\s*:\s*([1-9]\d?|100)%", re.IGNORECASE)
_DISPLAY_RE = re.compile(r"(?:^|;)\s*display\s*:\s*([^;\s!]+)", re.IGNORECASE)
_TEXT_DECORATION_RE = re.compile(r"(?:^|;)\s*text-decoration\s*:\s*([^;]+)", re.IGNORECASE)
_TEXT_TRANSFORM_RE = re.compile(r"(?:^|;)\s*text-transform\s*:\s*([^;\s!]+)", re.IGNORECASE)
_FONT_VARIANT_RE = re.compile(r"(?:^|;)\s*font-variant\s*:\s*([^;\s!]+)", re.IGNORECASE)
# CharCaseMap values for cases StarWriter's HTML import already applies; restored after an outer ``n``.
_CASE_MARK = {"uppercase": "c1", "lowercase": "c2", "capitalize": "c3"}
_UNDERLINE_STYLE_RE = re.compile(
    r"(?:^|;)\s*text-decoration-style\s*:\s*(double|dotted|dashed|wavy)\b",
    re.IGNORECASE,
)
_UNDERLINE_THICKNESS_RE = re.compile(
    r"(?:^|;)\s*text-decoration-thickness\s*:\s*([0-9]+(?:\.[0-9]+)?)(px|pt|em|mm|cm)",
    re.IGNORECASE,
)
_UNDERLINE_VALUE = {"double": 2, "dotted": 3, "dashed": 5, "wavy": 10}
_BOLD_UNDERLINE_VALUE = {"dotted": 13, "dashed": 14, "wavy": 18}
# Minimum CSS length per unit that counts as a bold/thick underline rather than a normal ~1px line.
_THICK_UNIT_MIN = {"px": 1.5, "pt": 1.25, "em": 0.1, "mm": 0.4, "cm": 0.04}
_BR_TAG_RE = re.compile(r"<br(?=[\s/>])[^>]*>", re.IGNORECASE)
_QUOTED_TAG_RE = re.compile(r"""<(?:"[^"]*"|'[^']*'|[^'">])*>""")
# Content whose length the import can change: a tag other than plain formatting, <br>, or <sup>/<sub>,
# another token, or CR/LF. Double spaces are checked after stripping tags so split spaces are caught.
_UNCOUNTABLE_RE = re.compile(
    r"<(?!/?(?:span|a|b|i|u|s|em|strong|font|br|sup|sub)\b)|\[\[WA-|[\r\n]", re.IGNORECASE
)
DROPPED_CSS_TOKEN_RE = re.compile(r"\[\[WA-ESC:([a-zA-Z0-9]+):([cehnuv0-9,]+):(\d+)\]\]")
# White space at the start of text that StarWriter merges into a space before it.
# A tab with no line break beside it is left out because mark_inline_tabs keeps it.
_COLLAPSED_SPACE_RE = re.compile(r"[ \t]*[\r\n][ \t\r\n]*| +")


def _underline_kind(css: str) -> int | None:
    """UNO ``FontUnderline`` value requested by *css*, or None for plain or absent underline."""
    # In CSS the last text-decoration declaration wins (a word unstruck inside a struck block
    # carries ``text-decoration:none; text-decoration:underline``).
    decs = _TEXT_DECORATION_RE.findall(css)
    if decs and "underline" not in decs[-1].lower():
        return None
    style_m = _UNDERLINE_STYLE_RE.search(css)
    style = style_m[1].lower() if style_m else ""
    thick_m = _UNDERLINE_THICKNESS_RE.search(css)
    thick = bool(thick_m and float(thick_m[1]) >= _THICK_UNIT_MIN[thick_m[2].lower()])
    # Double takes priority over bold width (xmloff/source/style/undlihdl.cxx:302).
    if style == "double":
        return 2
    if thick:
        return _BOLD_UNDERLINE_VALUE.get(style, 12)
    return _UNDERLINE_VALUE.get(style)


def _strip_thickness_decl(raw: str) -> str:
    """Remove ``text-decoration-thickness`` from *raw*'s ``style`` attribute.

    ``SvxCSS1Parser::DeclarationParsed`` (``sw/source/filter/html/svxcss1.cxx:3148-3158``)
    looks up the property name with ``std::lower_bound`` and re-checks the same inequality
    instead of equality, so ``text-decoration-thickness:2px`` runs ``ParseCSS1_text_indent``
    and applies a 2px (0.53 mm) first-line indent.
    """
    if "text-decoration-thickness" not in raw.lower() or not re.search(r"\sstyle\s*=", raw, re.IGNORECASE):
        return raw

    def _edit(css: str) -> str:
        return "; ".join(
            part.strip()
            for part in css.split(";")
            if part.strip() and part.partition(":")[0].strip().lower() != "text-decoration-thickness"
        )

    stripped = xhtml_post.edit_style_attr(raw, _edit)
    # Remove an emptied style="" so a tag without other CSS does not gain an inline style.
    return re.sub(r'\s+style=""', "", stripped)


def _css_marks(
    css: str,
    *,
    include_escapement: bool,
    in_hidden: bool = False,
    in_underline: bool = False,
    in_none: bool = False,
) -> list[str]:
    marks: list[str] = []
    if include_escapement and (percent := _FONT_PERCENT_RE.search(css)):
        marks.append(f"e{percent[1]}")
    displays = _DISPLAY_RE.findall(css)
    if displays:
        if displays[-1].lower() == "none":
            marks.append("h")
        elif in_hidden:
            # LibreOffice exports a visible run inside a hidden paragraph as display:true.
            marks.append("v")
    underline = _underline_kind(css)
    if underline is not None:
        marks.append(f"u{underline}")
    elif in_underline and (decs := _TEXT_DECORATION_RE.findall(css)) and "underline" in decs[-1].lower():
        # Give a plain underlined span inside a double/bold container its own u1 so it overrides the container.
        marks.append("u1")
    # aTextTransformTable (sw/source/filter/html/svxcss1.cxx:118-124) lists uppercase,
    # lowercase and capitalize, not none, so a paragraph set back to normal case would
    # keep the style's capitals unless the token carries n past the import.
    case = _case_mark(css)
    if case == "n" or (case and in_none):
        # An outer n later sets CharCaseMap 0 on the whole paragraph; re-apply a nested case.
        marks.append(case)
    return marks


def _case_mark(css: str) -> str:
    """Case token for *css*: ``c4`` small caps, ``n`` normal case, ``c1``–``c3``, or ``\"\"``."""
    variants = _FONT_VARIANT_RE.findall(css)
    if variants and variants[-1].lower() == "small-caps":
        return "c4"
    transforms = _TEXT_TRANSFORM_RE.findall(css)
    last_transform = transforms[-1].lower() if transforms else ""
    if last_transform == "none":
        return "n"
    return _CASE_MARK.get(last_transform, "")


def dropped_css_token_prefix(nonce: str) -> str:
    """Return the per-import prefix of the tokens that follow raised/lowered, hidden, specially underlined, or case-mapped text."""
    return f"[[WA-ESC:{nonce}:"


@final
class _DroppedCssTagger(xhtml_post.HtmlPassthroughParser):
    def __init__(self, prefix: str) -> None:
        super().__init__()
        self._prefix = prefix
        self._token_re = re.compile(rf"{re.escape(prefix)}[^\]]*\]\]")
        self._spans: list[tuple[str, str, list[str], int]] = []  # tag, sup/sub/"", marks, content index
        self._blocks: list[tuple[str, list[str], int]] = []  # block tag, marks, index of the content
        self._drop_next_space = False
        self.marked = False

    def _is_hidden(self) -> bool:
        for _tag, _name, marks, _start in reversed(self._spans):
            if "v" in marks:
                return False
            if "h" in marks:
                return True
        for _tag, marks, _start in reversed(self._blocks):
            if "v" in marks:
                return False
            if "h" in marks:
                return True
        return False

    def _is_underlined(self) -> bool:
        return (
            any(m.startswith("u") for _tag, _name, marks, _start in self._spans for m in marks)
            or any(m.startswith("u") for _tag, marks, _start in self._blocks for m in marks)
        )

    def _is_none_case(self) -> bool:
        return (
            any("n" in marks for _tag, _name, marks, _start in self._spans)
            or any("n" in marks for _tag, marks, _start in self._blocks)
        )

    def _lookback_before(self, index: int, limit: int = 1000) -> str:
        """Return up to about *limit* chars before ``self._out[index]`` without copying the whole document."""
        pieces: list[str] = []
        size = 0
        for pos in range(index - 1, -1, -1):
            piece = self._out[pos]
            if self._token_re.fullmatch(piece):
                continue
            pieces.append(piece)
            size += len(piece)
            if size >= limit:
                break
        pieces.reverse()
        return self._token_re.sub("", "".join(pieces))

    def _token_for(self, marks: list[str], start: int) -> str:
        if not marks:
            return ""
        # Drop our own nested tokens before checking and counting, because finish_html_import deletes
        # them in document order before applying outer lengths. Text that cannot be counted (double
        # spaces, CR/LF, nested tokens, or non-formatting tags) gets no token, so it stays visible,
        # keeps a plain underline, or keeps its style's case.
        content = self._token_re.sub("", "".join(self._out[start:]))
        if _UNCOUNTABLE_RE.search(html_mod.unescape(content).replace("\xa0", "_")):
            return ""
        # Strip tags with a quote-aware pattern (so '>' inside an attribute is not text), then check
        # for double ASCII spaces without converting NBSPs, so spaces split by a tag are still caught.
        text = html_mod.unescape(_QUOTED_TAG_RE.sub("", _BR_TAG_RE.sub("\n", content)))
        if not text or "  " in text:
            return ""
        if text.startswith(" "):
            if not _starts_after_text(self._lookback_before(start - 1)):
                text = text[1:]
        if not text:
            return ""
        self.marked = True
        self._drop_next_space = text.endswith(" ")
        return f"{self._prefix}{','.join(marks)}:{len(text)}]]"

    def _emit_token(self, marks: list[str], start: int) -> None:
        if token := self._token_for(marks, start):
            self._out.append(token)

    def _close_span(self, name: str, marks: list[str], start: int, end_tag: str = "") -> None:
        token = self._token_for(marks, start)
        if end_tag:
            self._out.append(end_tag)
        if token:
            self._out.append(token)
        if name:
            self._out.append(f"</{name}>")

    def handle_data(self, data: str) -> None:
        if self._drop_next_space:
            # The token stops StarWriter from collapsing white space after a trailing space, so
            # that white space is removed here, unless an entity, a line break or a block tag
            # stands between, or the text is in <pre>.
            before = _before_inline_tags(self._lookback_before(len(self._out), limit=10000))
            in_pre = any(tag == "pre" for tag, _marks, _start in self._blocks)
            if before.endswith(" ") and not in_pre and (run := _COLLAPSED_SPACE_RE.match(data)):
                data = data[run.end() :]
            self._drop_next_space = not data
        if data:
            super().handle_data(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text() or ("<%s>" % tag)
        if tag == "span":
            css = dict(attrs).get("style") or ""
            align = _VERTICAL_ALIGN_RE.search(css)
            name = "" if align is None else "sup" if align[1].lower() == "super" else "sub"
            if name:
                self._out.append(f"<{name}>")
            marks = _css_marks(
                css,
                include_escapement=bool(name),
                in_hidden=self._is_hidden(),
                in_underline=self._is_underlined(),
                in_none=self._is_none_case(),
            )
            self._spans.append((tag, name, marks, len(self._out) + 1))
        elif tag == "a":
            css = dict(attrs).get("style") or ""
            link_marks: list[str] = []
            if self._is_underlined() and any(k.lower() == "href" for k, _v in attrs):
                decs = _TEXT_DECORATION_RE.findall(css)
                # Keep a bare link's own single underline inside a double/bold container.
                if not decs or "underline" in decs[-1].lower():
                    link_marks.append("u1")
            if self._is_none_case() and (case := _case_mark(css)):
                link_marks.append(case)
            if link_marks:
                self._spans.append((tag, "", link_marks, len(self._out) + 1))
        elif tag in ("b", "i", "u", "s", "em", "strong", "font"):
            css = dict(attrs).get("style") or ""
            if self._is_none_case() and (case := _case_mark(css)):
                self._spans.append((tag, "", [case], len(self._out) + 1))
        elif tag in xhtml_post.BLOCK_TAGS:
            css = dict(attrs).get("style") or ""
            marks = _css_marks(
                css,
                include_escapement=False,
                in_hidden=self._is_hidden(),
                in_underline=self._is_underlined(),
                in_none=self._is_none_case(),
            )
            self._blocks.append((tag, marks, len(self._out) + 1))
        self._out.append(_strip_thickness_decl(raw))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(_strip_thickness_decl(self.get_starttag_text() or ("<%s/>" % tag)))

    def handle_endtag(self, tag: str) -> None:
        if tag in xhtml_post.BLOCK_TAGS:
            # A span or link left open ends with its block.
            while self._spans:
                _stag, name, marks, start = self._spans.pop()
                self._close_span(name, marks, start)
            if self._blocks:
                for idx in range(len(self._blocks) - 1, -1, -1):
                    if self._blocks[idx][0] == tag:
                        while len(self._blocks) > idx:
                            _btag, marks, start = self._blocks.pop()
                            self._emit_token(marks, start)
                        break
            self._out.append("</%s>" % tag)
            return
        if self._spans and self._spans[-1][0] == tag:
            _stag, name, marks, start = self._spans.pop()
            self._close_span(name, marks, start, "</%s>" % tag)
            return
        self._out.append("</%s>" % tag)

    def handle_decl(self, decl: str) -> None:
        self._out.append("<!%s>" % decl)


def tag_dropped_css(html: str, nonce: str) -> tuple[str, bool]:
    """Wrap raised/lowered spans in ``<sup>``/``<sub>``, strip ``text-decoration-thickness``, and append tokens for CSS the HTML import drops or misparses.

    The StarWriter CSS parser has no rule for ``vertical-align:super/sub`` with a custom size,
    ``display:none`` (or ``display:true``), ``text-decoration-style``, or ``text-transform:none``
    (``aCSS1PropFnTab`` and ``aTextTransformTable``, ``sw/source/filter/html/svxcss1.cxx``), and
    misparses ``text-decoration-thickness`` as ``text-indent`` (``DeclarationParsed``,
    ``svxcss1.cxx:3148-3158``). The thickness declaration is stripped from every tag; a
    ``[[WA-ESC:...]]`` token after each span (or at the end of a block) carries the properties
    and text length so ``html_import._restore_dropped_css`` restores them after import.
    """
    low = html.lower()
    if not any(key in low for key in ("vertical-align", "display", "text-decoration-", "text-transform")):
        return html, False
    tagger = _DroppedCssTagger(dropped_css_token_prefix(nonce))
    tagger.feed(html)
    tagger.close()
    return tagger.result(), tagger.marked


# SwHTMLParser loses two shapes of manual line break on import. AppendTextNode
# (sw/source/filter/html/swhtml.cxx) calls StripTrailingLF (sw/source/filter/html/htmltab.cxx),
# which erases up to two line breaks that end a paragraph, heading, list item or table cell, so
# "text<br/></p>" and "<p><br/></p>" lose them; the TEXTTOKEN case of SwHTMLParser::NextToken
# drops the first space of text that follows a line break. The empty-paragraph token placed after
# a <br> that is followed by a tag, a space or the end of the fragment keeps both, and html_import
# deletes the token after import. A <br> followed by other text, an entity or a newline (HTML
# source layout) is left alone. This is a regex rather than an HtmlPassthroughParser pass because
# that parser re-emits a bare "&T" as "&T;", which StarWriter then imports literally.
_HELD_BREAK_RE = re.compile(r"<br(?=[\s/>])[^>]*>(?=<| |\Z)", re.IGNORECASE)


def hold_line_breaks(html: str, nonce: str) -> tuple[str, bool]:
    """Put the empty-paragraph token after each ``<br>`` that StarWriter import would drop or that would drop the space after it; return ``(html, any_held)``."""
    token = empty_paragraph_token(nonce)
    held, count = _HELD_BREAK_RE.subn(lambda m: m.group(0) + token, html)
    return held, count > 0


# SwHTMLParser::EndAttr (sw/source/filter/html/swhtml.cxx) sets font, size, weight and posture only
# on text of the script they are for. A space, quotation mark, dash or symbol belongs to none and
# counts as part of the text before it, so one that starts a formatted run gets none of them.
_WEAK_RUN_START = r"[\xa0\u2010-\u2027\u2030-\u205e\u2070-\u2bff]"
_RUN_START_RE = re.compile(
    r"<(?:(?:b|strong|i|em)\b[^>]*|(?:span|p|h[1-6]|li|font)\b[^>]*\bstyle=[^>]*)(?<!/)>"
    rf"(?:(?P<space> +)|(?={_WEAK_RUN_START}))(?P<weak>{_WEAK_RUN_START})?",
    re.IGNORECASE,
)
_EMPTY_ANCHOR_END_RE = re.compile(r"<a\b[^<>]*(?:/>|></a>)(?:<(?:span|b|strong|i|em|u|s|font|sub|sup)\b[^<>]*>)*\Z", re.IGNORECASE)
_INLINE_TAGS_END_RE = re.compile(
    r"(?:</?(?:span|b|strong|i|em|u|s|a|font|sub|sup|code|del|ins|strike|small|big|cite|kbd|mark|q|label|abbr|tt|var|samp|dfn)\b[^<>]*>)*\Z",
    re.IGNORECASE,
)


def _before_inline_tags(before: str) -> str:
    """*before* without the inline tags that end it."""
    tags = _INLINE_TAGS_END_RE.search(before)
    return before[: tags.start()] if tags else before


def _starts_after_text(before: str) -> bool:
    """True when *before* ends with text (past inline tags) that keeps a following space from being dropped."""
    text_before = _before_inline_tags(before)
    return bool(text_before and text_before[-1] not in " \t\r\n>")


def hold_run_starts(html: str, nonce: str) -> tuple[str, bool]:
    """Put the empty-paragraph token in front of a space, quotation mark, dash or symbol that starts a formatted run; return ``(html, any_held)``.

    Not behind a bookmark, which deleting the token would delete. And not in front of a space that the
    import drops because it starts a paragraph or follows another space: the token would keep it.
    """
    token = empty_paragraph_token(nonce)

    def hold(m: re.Match[str]) -> str:
        before = html[max(0, m.start() - 1000) : m.start()]
        if _EMPTY_ANCHOR_END_RE.search(before):
            return m[0]
        at = m.end("weak") - 1 if m["weak"] else m.end()
        if m["space"]:
            if _starts_after_text(before):
                at = m.start("space")
            elif not m["weak"]:
                return m[0]
        return html[m.start() : at] + token + html[at : m.end()]

    held = _RUN_START_RE.sub(hold, html)
    return held, held != html


# HTMLParser::ScanText (svtools/source/svhtml/parhtml.cxx:463,751) passes sal_uInt32 code
# points to linguistic::IsControlChar(sal_Unicode) (include/svl/lngmisc.hxx:40), truncating
# to 16 bits and dropping astral characters whose low 16 bits are < 0x20 (such as U+2000B).
_ASTRAL_LOW_CONTROL_RE = re.compile(
    "[" + "".join(f"{chr(p << 16)}-{chr((p << 16) | 0x1F)}" for p in range(1, 17)) + "]"
)
ASTRAL_TOKEN_RE = re.compile(r"\[\[WA-CHR:([a-zA-Z0-9]+):([0-9a-fA-F]+)\]\]")
_ASTRAL_SKIP_TAGS = frozenset({"script", "style"})


def astral_token_prefix(nonce: str) -> str:
    """Return the per-import placeholder prefix for astral characters with low 16 bits < 0x20."""
    return f"[[WA-CHR:{nonce}:"


@final
class _AstralCharMarker(xhtml_post.HtmlPassthroughParser):
    def __init__(self, prefix: str) -> None:
        super().__init__()
        self._prefix = prefix
        self._skip_depth = 0
        self.marked = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _ASTRAL_SKIP_TAGS:
            self._skip_depth += 1
        self._out.append(self.get_starttag_text() or ("<%s>" % tag))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self.get_starttag_text() or ("<%s/>" % tag))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _ASTRAL_SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        self._out.append("</%s>" % tag)

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and _ASTRAL_LOW_CONTROL_RE.search(data):
            self.marked = True
            self._out.append(
                _ASTRAL_LOW_CONTROL_RE.sub(lambda m: f"{self._prefix}{ord(m.group(0)):x}]]", data)
            )
            return
        super().handle_data(data)


def mark_astral_control_chars(html: str, nonce: str) -> tuple[str, bool]:
    """Replace astral chars with low 16 bits < 0x20 in HTML text with placeholder tokens."""
    if not html or html.isascii() or not _ASTRAL_LOW_CONTROL_RE.search(html):
        return html, False
    marker = _AstralCharMarker(astral_token_prefix(nonce))
    marker.feed(html)
    marker.close()
    return marker.result(), marker.marked


# StarWriter's HTML parser creates only point bookmarks (SwHTMLParser::InsertBookmark,
# sw/source/filter/html/htmlgrin.cxx:1404) and renames any colliding id/name to "... Copy 1"
# (MarkManager::makeMark, sw/source/core/doc/docbm.cxx:655). Range bookmarks exported with
# <a id="NAME"/>...<span data-lo-bookmark-end="NAME"/> are held across import as start/end
# text tokens and recreated via UNO, while ids matching bookmarks outside the replaced range
# are stripped so no "... Copy 1" bookmark is minted.
BOOKMARK_TOKEN_RE = re.compile(r"\[\[WA-BM:([a-zA-Z0-9]+):([SE]):(\d+)\]\]")
# Superset prefilter for id=/name= attributes; the HTML parser makes the real decision.
_ID_OR_NAME_ATTR_RE = re.compile(r"\b(?:id|name)\s*=", re.IGNORECASE)
_ATTR_STRIP_RE = re.compile(r'\s+([\w:-]+)(?:\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+))?')


def bookmark_token_prefix(nonce: str) -> str:
    """Shared prefix for ``find_tokens`` across bookmark start and end placeholders."""
    return f"[[WA-BM:{nonce}:"


def bookmark_start_token(nonce: str, idx: int) -> str:
    return f"[[WA-BM:{nonce}:S:{idx}]]"


def bookmark_end_token(nonce: str, idx: int) -> str:
    return f"[[WA-BM:{nonce}:E:{idx}]]"


class BookmarkRangeTarget(NamedTuple):
    """One range bookmark to recreate from ``[[WA-BM:<nonce>:S/E:<idx>]]`` after import.

    ``struck`` is True when the name still sits on struck old text, so the tokens mark where
    the model put it and ``place_bookmarks`` returns the span instead of attaching.
    """

    idx: int
    name: str
    struck: bool = False


class PreparedBookmarks(NamedTuple):
    """HTML rewritten for import, range bookmarks to restore, dropped duplicates, and claimed names."""

    html: str
    ranges: list[BookmarkRangeTarget]
    dropped_duplicates: list[str]
    claimed: frozenset[str] = frozenset()


def _strip_named_attrs(start_tag: str, names: frozenset[str]) -> str:
    return _ATTR_STRIP_RE.sub(
        lambda m: "" if m.group(1).lower() in names else m.group(0),
        start_tag,
    )


_DropKind = Literal["struck", "duplicate"]


@final
class _BookmarkImportRewriter(xhtml_post.HtmlPassthroughParser):
    def __init__(
        self,
        nonce: str,
        remaining_ends: dict[str, int],
        is_existing: Callable[[str], bool] | None,
        struck_bookmarks: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__()
        self._nonce = nonce
        self._remaining_ends = remaining_ends
        self._is_existing = is_existing
        self._struck = struck_bookmarks
        self._open_ranges: dict[str, int] = {}
        self.claimed: set[str] = set()
        self._dropped_set: set[str] = set()
        self._span_dropped: list[bool] = []
        self._pending_anchor: tuple[str, list[tuple[str, str | None]], str, _DropKind | None, bool] | None = None
        self.ranges: list[BookmarkRangeTarget] = []
        self.dropped_duplicates: list[str] = []

    def _record_duplicate(self, name: str) -> None:
        if name not in self._dropped_set:
            self._dropped_set.add(name)
            self.dropped_duplicates.append(name)

    def _drop_kind(self, name: str) -> _DropKind | None:
        if not name:
            return None
        if name in self.claimed:
            return "duplicate"
        if name in self._struck and (self._is_existing is None or self._is_existing(name)):
            return "struck"
        if self._is_existing is not None and self._is_existing(name):
            return "duplicate"
        return None

    def _open_range(self, name: str, *, struck: bool = False) -> str:
        idx = len(self.ranges)
        self.ranges.append(BookmarkRangeTarget(idx, name, struck))
        self._open_ranges[name] = idx
        self.claimed.add(name)
        return bookmark_start_token(self._nonce, idx)

    def _close_range(self, name: str) -> str:
        if name in self._remaining_ends and self._remaining_ends[name] > 0:
            self._remaining_ends[name] -= 1
        idx = self._open_ranges.pop(name, None)
        return bookmark_end_token(self._nonce, idx) if idx is not None else ""

    def _flush_pending_anchor(self) -> None:
        if self._pending_anchor is None:
            return
        raw, attrs, _bm_id, _drop_kind, _is_range = self._pending_anchor
        self._pending_anchor = None
        self._out.append(self._strip_colliding_attrs("a", raw, attrs))

    def _strip_colliding_attrs(self, tag: str, raw: str, attrs: list[tuple[str, str | None]]) -> str:
        drop: set[str] = set()
        kept: set[str] = set()
        for k, v in attrs:
            kl = k.lower()
            if (kl == "id" or (tag == "a" and kl == "name")) and v:
                kind = self._drop_kind(v)
                if kind == "struck":
                    drop.add(kl)
                elif kind == "duplicate":
                    self._record_duplicate(v)
                    drop.add(kl)
                else:
                    kept.add(v)
        self.claimed.update(kept)
        return _strip_named_attrs(raw, frozenset(drop)) if drop else raw

    def handle_data(self, data: str) -> None:
        self._flush_pending_anchor()
        super().handle_data(data)

    def handle_entityref(self, name: str) -> None:
        self._flush_pending_anchor()
        super().handle_entityref(name)

    def handle_charref(self, name: str) -> None:
        self._flush_pending_anchor()
        super().handle_charref(name)

    def handle_comment(self, data: str) -> None:
        self._flush_pending_anchor()
        super().handle_comment(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_pending_anchor()
        raw = self.get_starttag_text() or ("<%s>" % tag)
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "span":
            end_name = attr_map.get("data-lo-bookmark-end")
            if end_name is not None:
                self._span_dropped.append(True)
                token = self._close_range(end_name)
                if token:
                    self._out.append(token)
                return
            self._span_dropped.append(False)
        if t == "a" and "href" not in attr_map:
            bm_id = attr_map.get("id", "")
            drop_kind = self._drop_kind(bm_id)
            is_range = (
                bool(bm_id)
                and drop_kind in (None, "struck")
                and self._remaining_ends.get(bm_id, 0) > 0
            )
            if drop_kind is not None or is_range:
                self._pending_anchor = (raw, attrs, bm_id, drop_kind, is_range)
                return
        self._out.append(self._strip_colliding_attrs(t, raw, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_pending_anchor()
        raw = self.get_starttag_text() or ("<%s/>" % tag)
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "span" and "data-lo-bookmark-end" in attr_map:
            token = self._close_range(attr_map["data-lo-bookmark-end"])
            if token:
                self._out.append(token)
            return
        if t == "a" and "href" not in attr_map:
            bm_id = attr_map.get("id", "")
            drop_kind = self._drop_kind(bm_id)
            if bm_id and drop_kind in (None, "struck") and self._remaining_ends.get(bm_id, 0) > 0:
                self._out.append(self._open_range(bm_id, struck=drop_kind == "struck"))
                return
            if drop_kind is not None:
                if drop_kind == "duplicate":
                    self._record_duplicate(bm_id)
                return
        self._out.append(self._strip_colliding_attrs(t, raw, attrs))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._pending_anchor is not None:
            _raw, _attrs, bm_id, drop_kind, is_range = self._pending_anchor
            self._pending_anchor = None
            if is_range:
                self._out.append(self._open_range(bm_id, struck=drop_kind == "struck"))
                return
            if drop_kind is not None:
                if drop_kind == "duplicate":
                    self._record_duplicate(bm_id)
                return
        self._flush_pending_anchor()
        if t == "span" and self._span_dropped:
            if self._span_dropped.pop():
                return
        self._out.append("</%s>" % tag)

    def close(self) -> None:
        self._flush_pending_anchor()
        super().close()


@final
class _BookmarkEndCounter(xhtml_post.HtmlPassthroughParser):
    """Mirrors _BookmarkImportRewriter's end detection; a change to one must be made to the other."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "span":
            for k, v in attrs:
                if k.lower() == "data-lo-bookmark-end" and v:
                    self.counts[v] = self.counts.get(v, 0) + 1

    handle_startendtag = handle_starttag


def prepare_bookmarks_for_import(
    html: str,
    nonce: str,
    *,
    is_existing_bookmark: Callable[[str], bool] | None = None,
    struck_bookmarks: frozenset[str] = frozenset(),
) -> PreparedBookmarks:
    """Tokenize range bookmarks and drop colliding or struck-text bookmark ids.

    When a name in *struck_bookmarks* (Track Changes on) still exists on the struck old text and
    carries a complete ``<a id>``…``data-lo-bookmark-end`` pair, it is tokenized with
    ``struck=True`` so ``bookmark_restore.place_bookmarks`` hands the marker span to
    ``extend_bookmarks_over_insert`` instead of attaching a duplicate. A lone struck ``<a id>``
    with no matching end is still stripped silently without warning (falling back to
    ``extend_bookmarks_over_insert``'s non-marker rules, where block writes move a later-paragraph
    bookmark onto the matching new paragraph while inline and plain writes leave it on the struck
    text unless it lay inside the agent's own pending insertion before the write—struck, or left
    unstruck when the match lies strictly inside it—where it joins the new text), while a repeat
    of an honoured struck id is reported as a duplicate. A struck name whose
    original was already removed with the agent's own pending insertion is imported normally with
    ``struck=False``.
    """
    if not html:
        return PreparedBookmarks(html, [], [])
    has_end = "data-lo-bookmark-end" in html.lower()
    if not has_end and not _ID_OR_NAME_ATTR_RE.search(html):
        return PreparedBookmarks(html, [], [])
    remaining_ends: dict[str, int] = {}
    if has_end:
        counter = _BookmarkEndCounter()
        counter.feed(html)
        counter.close()
        remaining_ends = counter.counts
    rewriter = _BookmarkImportRewriter(
        nonce, remaining_ends, is_existing_bookmark, struck_bookmarks=struck_bookmarks
    )
    rewriter.feed(html)
    rewriter.close()
    return PreparedBookmarks(
        rewriter.result(),
        rewriter.ranges,
        rewriter.dropped_duplicates,
        frozenset(rewriter.claimed),
    )


def parse_html_fragment_list(text: str) -> list[Any] | None:
    """The list in a ``content`` string that is a serialized list of HTML fragments, else None.

    safe_json_loads also repairs prose: '[TODO] <p>x</p>' becomes ['TODO']. Only valid JSON, or text
    whose first and last items are quoted, is read as a list; other bracketed text is document text.
    """
    stripped = text.strip()
    if not stripped.startswith("[") or "<" not in stripped:
        return None
    first = stripped[1:].lstrip()[:1]
    last = stripped.removesuffix("]").rstrip().removesuffix(",").rstrip()[-1:]
    quoted = first in ('"', "'") and last in ('"', "'")
    if not quoted and not isinstance(safe_json_loads(stripped, strict=True), list):
        return None
    # Strict decides; the lenient load also repairs LaTeX escapes such as \times.
    parsed = safe_json_loads(stripped)
    return parsed if isinstance(parsed, list) else None


def parse_plain_string_list(text: str) -> list[str] | None:
    """The list in a string that is a JSON array of plain strings, else None.

    Only valid JSON counts, except that items may hold raw newlines and tabs, which models often leave
    unescaped. Bracketed prose such as '[TODO]' or "['a', 'b']" stays document text. For
    ``content``, callers try parse_html_fragment_list first, so an item holds '<' here only when the
    JSON escaped it as \\u003c.
    """
    stripped = text.strip()
    if not stripped.startswith("["):
        return None
    try:
        # JSON text that starts with '[' either parses to a list or raises.
        parsed = json.loads(stripped, strict=False)
    except (ValueError, RecursionError):
        return None
    if not parsed or any(not isinstance(x, str) for x in parsed):
        return None
    # The lenient load also repairs LaTeX escapes such as \times.
    return safe_json_loads(stripped)
