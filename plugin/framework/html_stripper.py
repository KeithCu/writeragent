# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Stateful HTML tag stripper that works with streamed chunks of text."""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, NamedTuple

from plugin.framework.deal_shim import DEAL_MAX_HTML_CHUNK, deal, str_bounded

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

# Wider than DEAL_MAX_SOURCE: _feed_chunk() must still reach the 256-char
# tag flush under pytest. DEAL_MAX_HTML_CHUNK=4096 here; 16 is in the runner.
# Public feed() / strip_html_tags have no whole-string @deal.pre — they slice
# to DEAL_MAX_HTML_CHUNK so long _append_response assistant/tool-result HTML
# cannot PreContract in debug OXTs.

# Drop the body until the matching close tag, not only the tag bytes.
_DISCARD_ELEMENTS = frozenset({"script", "style"})
# Tags the stripper removes. Anything else inside ``<…>`` is prose: a generic
# (``List<String>``), an autolink (``<https://example.com>``), an email
# (``<user@example.com>``), or a known name glued to a non-delimiter
# (``<a@b.com>``, ``<b, c>``, ``<em@x>``). ``b`` / ``i`` / ``script`` stay in
# this set so formatting and script-body removal are unchanged.
_HTML_ELEMENTS = frozenset({
    "a", "abbr", "acronym", "address", "area", "article", "aside", "audio",
    "b", "base", "bdi", "bdo", "big", "blockquote", "body", "br", "button",
    "canvas", "caption", "center", "cite", "code", "col", "colgroup",
    "data", "datalist", "dd", "del", "details", "dfn", "dialog", "div", "dl", "dt",
    "em", "embed",
    "fieldset", "figcaption", "figure", "font", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html",
    "i", "iframe", "img", "input", "ins",
    "kbd",
    "label", "legend", "li", "link",
    "main", "map", "mark", "menu", "meta", "meter",
    "nav", "noscript",
    "object", "ol", "optgroup", "option", "output",
    "p", "picture", "pre", "progress",
    "q",
    "rp", "rt", "ruby",
    "s", "samp", "script", "search", "section", "select", "slot", "small",
    "source", "span", "strike", "strong", "style", "sub", "summary", "sup",
    "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead",
    "time", "title", "tr", "track", "tt",
    "u", "ul",
    "var", "video",
    "wbr",
})
# The limit stops prose such as ``2 < 3`` from swallowing the text after it.
# It does not count quoted values of a real element's tag, which can be any length
# (data-URI images, long links).
_TAG_BUFFER_LIMIT = 256
# Bounds only StreamingHTMLStripper's held script/style body so an unclosed tag in
# chat does not swallow the rest of a reply; whole-string search drops to the close tag.
_DISCARD_BODY_LIMIT = 256
# Trailing incomplete entity (``&amp`` split across chunks). A finished
# ``&amp;`` does not match. ``3 & 5`` does not end on the ampersand.
_INCOMPLETE_ENTITY_TAIL = re.compile(r"&(?:#x[0-9A-Fa-f]*|#\d*|[A-Za-z][A-Za-z0-9]{0,31})?\Z")
_ENTITY_RE = re.compile(r"&(?:[a-zA-Z0-9]+|#[0-9]+|#x[0-9a-fA-F]+);")


def _unescape_entities(text: str) -> str:
    return _ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)


def _split_incomplete_entity(text: str) -> tuple[str, str]:
    """Return (ready_to_unescape, held_tail)."""
    if "&" not in text:
        return text, ""
    matched = _INCOMPLETE_ENTITY_TAIL.search(text)
    if matched is None or text.endswith(";"):
        return text, ""
    return text[: matched.start()], matched.group(0)


class _Tag(NamedTuple):
    name: str
    is_close: bool
    is_empty: bool
    is_real: bool


_COMMENT_TAG = _Tag(name="", is_close=False, is_empty=False, is_real=True)


def _is_tag_start(ch: str) -> bool:
    """Character after ``<`` that can open a tag: a letter, ``/``, ``!``, or ``?``."""
    return ch.isalpha() or ch in "/!?"


def _tag_rejected(buf: str, skipped: int = 0) -> bool:
    return (len(buf) == 2 and not _is_tag_start(buf[1])) or len(buf) - skipped > _TAG_BUFFER_LIMIT


def _parse_tag(buf: str) -> _Tag:
    """Return parsed tag attributes for a tag buffer without ``>``."""
    inner = buf[1:]
    if not inner:
        return _Tag(name="", is_close=False, is_empty=False, is_real=False)
    if inner[0] in "!?":
        return _Tag(name="", is_close=False, is_empty=False, is_real=True)
    is_close = False
    if inner[0] == "/":
        is_close = True
        inner = inner[1:].lstrip()
    name_chars: list[str] = []
    for char in inner:
        if char.isalnum() or char in "-:":
            name_chars.append(char.lower())
        else:
            break
    name = "".join(name_chars)
    rest = inner[len(name):]
    stripped = rest.rstrip()
    is_empty = False
    if not is_close and stripped.endswith("/"):
        before = stripped[:-1]
        is_empty = (not before) or before[-1].isspace()
    is_real = is_empty or (name in _HTML_ELEMENTS and (not rest or rest[0].isspace()))
    return _Tag(name=name, is_close=is_close, is_empty=is_empty, is_real=is_real)


def _long_value_end(text: str, start: int, quote: str, tag_so_far: str) -> int:
    """Index just past the closing *quote* of an attribute value that starts at *start*, or -1.

    A quoted value of a real element (src="data:...", a long href, data-lo-para JSON) may be longer
    than _TAG_BUFFER_LIMIT, so the scanner takes it whole. A value with a raw "<" before its closing
    quote, an unclosed quote, or a tag that is not a real element is not taken, and the usual limit applies.
    """
    if not _parse_tag(tag_so_far).is_real:
        return -1
    lt = text.find("<", start)
    end = text.find(quote, start, lt if lt != -1 else len(text))
    return end + 1 if end != -1 else -1


# Rest of an end tag through its first unquoted ``>``, with no raw ``<`` outside quotes.
_TAG_TAIL = re.compile(r"""(?:[^<>"']|"[^"]*"|'[^']*')*>""")


def _scan_markup(
    text: str,
    skip_bodies: Mapping[str, re.Pattern[str]] | None = None,
) -> Iterator[tuple[str, _Tag | None]]:
    """Split *text* into runs in order, for whole-string callers.

    Yields ``(run, None)`` for text; a run that starts with ``<`` is a rejected or unclosed tag buffer
    (prose such as ``2 < 3``), and plain-text runs never contain ``<``. Yields ``(run, tag)`` for a
    buffer closed by ``>`` (``run`` ends with ``>``); ``tag.is_real`` tells a real tag from prose such
    as ``List<String>``. After a real opening tag named in *skip_bodies*, the body is skipped up to the
    end token, which is then scanned as a tag, or to the end of *text* when no complete end tag follows.
    For search text, ``script`` and ``style`` follow LibreOffice's raw-text end tokens
    (svtools/source/svhtml/parhtml.cxx ``HTMLParser::GetNextRawToken``), while ``head`` ends at a parsed
    ``</head>`` or ``<body>`` tag (``HTMLParser::FilterToken``).
    """
    tag_buf = ""
    quote = ""
    skipped = 0
    run_start = 0
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        i += 1
        if not tag_buf:
            if char == "<":
                if run_start < i - 1:
                    yield text[run_start : i - 1], None
                # Treat closed HTML comments as one opaque token so inner '<', '>',
                # quotes, or length past _TAG_BUFFER_LIMIT do not split them into prose.
                if text.startswith("<!--", i - 1):
                    end = text.find("-->", i + 3)
                    if end != -1:
                        comment_end = end + 3
                        yield text[i - 1 : comment_end], _COMMENT_TAG
                        i = run_start = comment_end
                        continue
                tag_buf = "<"
                skipped = 0
            continue
        if quote:
            if char == quote:
                quote = ""
            tag_buf += char
            if len(tag_buf) - skipped > _TAG_BUFFER_LIMIT:
                yield tag_buf, None
                tag_buf, quote, skipped, run_start = "", "", 0, i
        elif char in ('"', "'"):
            end = _long_value_end(text, i, char, tag_buf)
            if end != -1:
                tag_buf += text[i - 1 : end]
                skipped += end - i
                i = end
            else:
                tag_buf += char
                quote = char
        elif char == "<":
            yield tag_buf, None
            tag_buf = "<"
            skipped = 0
        elif char == ">":
            run = tag_buf + ">"
            tag = _parse_tag(tag_buf)
            tag_buf, skipped, run_start = "", 0, i
            yield run, tag
            if skip_bodies and tag.is_real and not tag.is_close and not tag.is_empty:
                end_re = skip_bodies.get(tag.name)
                if end_re is not None:
                    close = end_re.search(text, i)
                    i = run_start = (
                        close.start()
                        if close is not None and _TAG_TAIL.match(text, close.end()) is not None
                        else n
                    )
        else:
            tag_buf += char
            if _tag_rejected(tag_buf, skipped):
                yield tag_buf, None
                tag_buf, skipped, run_start = "", 0, i
    if tag_buf:
        yield tag_buf, None
    elif run_start < n:
        yield text[run_start:], None


def _rewrite_prose_angle_brackets(text: str, lt: str, gt: str) -> str:
    if not text or "<" not in text:
        return text

    out: list[str] = []
    for run, tag in _scan_markup(text):
        if tag is None:
            out.append(lt + run[1:] if run.startswith("<") else run)
        elif tag.is_real:
            out.append(run)
        else:
            out.append(lt + run[1:-1] + gt)
    return "".join(out)


@deal.post(lambda result: isinstance(result, str))
def escape_prose_angle_brackets(text: str) -> str:
    """Escape prose angle brackets while preserving valid HTML tags."""
    # crosshair: off
    return _rewrite_prose_angle_brackets(text, "&lt;", "&gt;")


def mask_prose_angle_brackets(text: str) -> str:
    """Replace prose angle brackets with ``_`` while keeping string length and real HTML tags unchanged."""
    return _rewrite_prose_angle_brackets(text, "_", "_")


def strip_html_comments_and_raw_bodies(text: str) -> str:
    """Drop HTML comments whole and drop ``<script>`` / ``<style>`` element bodies.

    Keeps the ``<script>`` / ``<style>`` tags themselves so callers still see that
    markup was present while treating their bodies as non-visible.
    """
    if not text or "<" not in text:
        return text
    return "".join(
        run
        for run, tag in _scan_markup(text, _SEARCH_DISCARD_TAGS)
        if tag is not _COMMENT_TAG
    )


class StreamingHTMLStripper:
    """Stateful, stream-friendly HTML tag stripper.

    Allows feeding chunks of text (e.g., from an LLM response) and outputs
    the text with HTML tags stripped. It handles cases where a tag definition
    is split across chunk boundaries, and distinguishes between HTML tags and
    math comparisons (e.g. "3 < 5"). Angle-bracket prose (``<String>``, URLs,
    emails, and an element name glued to ``@`` or ``,``) is kept.
    """

    tag_buffer: str
    # Quote character currently open inside a tag (``"`` or ``'``), else "".
    _quote: str
    _skipped: int
    _exempt_quote: bool
    # True while scanning an HTML comment (<!-- ... -->) outside script/style.
    _in_comment: bool
    # ``script`` / ``style`` whose element text is discarded, else "".
    _discard_until: str
    # Body held until the close tag, a blank line, or _DISCARD_BODY_LIMIT.
    _discard_body: str
    _entity_tail: str
    # Set when a completed buffer was a real tag. Detection reuses this machine.
    dropped_real_tag: bool

    def __init__(self) -> None:
        self.tag_buffer = ""
        self._quote = ""
        self._skipped = 0
        self._exempt_quote = False
        self._in_comment = False
        self._discard_until = ""
        self._discard_body = ""
        self._entity_tail = ""
        self.dropped_real_tag = False

    def _release_tag_buffer(self, out: list[str], *, force_emit: bool) -> None:
        """Stop buffering a tag. Emit unless we are discarding element text."""
        if (force_emit or not self._discard_until) and self.tag_buffer:
            out.append(self.tag_buffer)
        self.tag_buffer = ""
        self._quote = ""
        self._skipped = 0
        self._exempt_quote = False

    def _push_tag_char(self, char: str, out: list[str]) -> None:
        self.tag_buffer += char
        if not _tag_rejected(self.tag_buffer, self._skipped):
            return
        # ``3 < 5`` is not a tag: emit it only when not inside script/style.
        # An unclosed ``<`` past _TAG_BUFFER_LIMIT always emits. Body cap is separate.
        self._release_tag_buffer(out, force_emit=len(self.tag_buffer) - self._skipped > _TAG_BUFFER_LIMIT)

    def _end_tag(self, out: list[str]) -> None:
        """Drop a completed real tag. Prose in angle brackets is text.

        script/style then discard until the close tag. A non-tag such as
        ``<String>`` is not a tag even while that body is held: it joins the
        held text so a later release can show it.
        """
        buf = self.tag_buffer
        tag = _parse_tag(buf)
        self.tag_buffer = ""
        self._skipped = 0
        self._exempt_quote = False
        if tag.is_real:
            self.dropped_real_tag = True
        if self._discard_until:
            if tag.is_real and tag.is_close and tag.name == self._discard_until:
                self._discard_until = ""
                self._discard_body = ""
                return
            if not tag.is_real:
                self._note_discarded_body(buf + ">", out)
            return
        if not tag.is_real:
            out.append(buf + ">")
            return
        if tag.name in _DISCARD_ELEMENTS and not tag.is_close and not tag.is_empty:
            self._discard_until = tag.name

    @deal.pre(lambda self, chunk: str_bounded(chunk, DEAL_MAX_HTML_CHUNK))
    @deal.post(lambda result: isinstance(result, str))
    def _feed_chunk(self, chunk: str) -> str:
        """Process one deal-bounded slice. feed() slices so callers never trip this pre."""
        # crosshair: off
        out: list[str] = []
        for char in chunk:
            if self._in_comment:
                self.tag_buffer += char
                if char == ">" and len(self.tag_buffer) >= 7 and self.tag_buffer.endswith("-->"):
                    self.dropped_real_tag = True
                    self.tag_buffer = ""
                    self._in_comment = False
            elif not self.tag_buffer:
                if char == "<":
                    self.tag_buffer = "<"
                    self._skipped = 0
                    self._exempt_quote = False
                elif not self._discard_until:
                    out.append(char)
                else:
                    self._note_discarded_body(char, out)
            elif self._quote:
                # Track quotes so '>' inside quotes does not end the tag.
                if char == self._quote:
                    self._quote = ""
                    self._exempt_quote = False
                elif self._exempt_quote:
                    if char == "<":
                        self._exempt_quote = False
                        self._skipped = 0
                    else:
                        self._skipped += 1
                self._push_tag_char(char, out)
            elif char in ('"', "'"):
                exempt = _parse_tag(self.tag_buffer).is_real
                self._push_tag_char(char, out)
                if self.tag_buffer:
                    self._quote = char
                    self._exempt_quote = exempt
            elif char == "<":
                # A new '<' while inside a tag means the previous one was not a tag.
                # Flush the previous buffer and start a new one.
                if not self._discard_until:
                    out.append(self.tag_buffer)
                self.tag_buffer = "<"
                self._skipped = 0
                self._exempt_quote = False
            elif char == ">":
                self._end_tag(out)
            else:
                if not self._discard_until and self.tag_buffer == "<!-" and char == "-":
                    self.tag_buffer = "<!--"
                    self._in_comment = True
                else:
                    self._push_tag_char(char, out)
        return "".join(out)

    def _note_discarded_body(self, text: str, out: list[str]) -> None:
        """Hold script/style body until the close tag, then drop it.

        Body characters are not deleted until ``</script>`` or ``</style>``.
        A reply that mentions ``<script>`` would otherwise lose everything
        after that tag. The 256-character cap only bounds an unclosed tag
        name, not this body. A blank line or more than
        ``_DISCARD_BODY_LIMIT`` body characters means the close tag is not
        coming; show that text. A close tag inside the limit still drops it.
        """
        self._discard_body += text
        if len(self._discard_body) > _DISCARD_BODY_LIMIT or "\n\n" in self._discard_body:
            out.append(self._discard_body)
            self._discard_until = ""
            self._discard_body = ""

    @deal.post(lambda result: isinstance(result, str))
    def feed(self, chunk: str) -> str:
        """Feed a chunk of text, return the approved cleaned string without HTML tags.

        Holds back any potential HTML tags in a buffer until they are either confirmed
        (closed with '>') or rejected (invalid tag start, new '<', or size limit exceeded).

        Slices to DEAL_MAX_HTML_CHUNK like strip_html_tags so a single long
        assistant append cannot trip debug @deal.pre on _feed_chunk.
        """
        # Unbounded stream wrapper; deal bound lives on _feed_chunk.
        # crosshair: off
        if not chunk:
            return ""
        size = DEAL_MAX_HTML_CHUNK
        raw = "".join(self._feed_chunk(chunk[i : i + size]) for i in range(0, len(chunk), size))
        ready, self._entity_tail = _split_incomplete_entity(self._entity_tail + raw)
        return _unescape_entities(ready)

    @deal.post(lambda result: isinstance(result, str))
    def finalize(self) -> str:
        """Return any remaining buffered text when the stream is completed."""
        # Emit remaining buffered text if no close tag arrived.
        held = self._discard_body + self.tag_buffer
        self.tag_buffer = ""
        self._quote = ""
        self._skipped = 0
        self._exempt_quote = False
        self._in_comment = False
        self._discard_until = ""
        self._discard_body = ""
        emitted = _unescape_entities(self._entity_tail + held)
        self._entity_tail = ""
        return emitted


def text_has_real_html_tag(text: str) -> bool:
    """True when *text* contains a tag :func:`strip_html_tags` would remove.

    Same machine as the live stream, so a generic token the stripper keeps
    is not reported as HTML left in the hidden document.
    """
    if not text or "<" not in text:
        return False
    stripper = StreamingHTMLStripper()
    stripper.feed(text)
    return stripper.dropped_real_tag


# Crude regex strip for short, trusted fragments (labels, anchors, our own export output);
# use strip_html_tags for model or user HTML, where `<` inside text or comments matters.
HTML_TAG_RE = re.compile(r"<[^>]+>")


# feed() slices so live deal never requires the whole string ≤ DEAL_MAX_HTML_CHUNK.
@deal.post(lambda result: isinstance(result, str))
def strip_html_tags(text: str) -> str:
    """Synchronous utility to strip HTML tags from a complete string."""
    # Wraps feed(), which slices to DEAL_MAX_HTML_CHUNK; no whole-text @deal.pre, so long tool-result appends pass in debug builds.
    # crosshair: off
    # Plain text without markup or entities needs no stripping.
    if "<" not in text and "&" not in text:
        return text
    stripper = StreamingHTMLStripper()
    return stripper.feed(text) + stripper.finalize()


# Raw-text end tokens matching HTMLParser::GetNextRawToken (svtools/source/svhtml/parhtml.cxx).
_SEARCH_DISCARD_TAGS: dict[str, re.Pattern[str]] = {
    "script": re.compile(r"</script(?![\w:-])", re.IGNORECASE),
    "style": re.compile(r"</(?:style|head)(?![\w:-])|<body(?![\w:-])", re.IGNORECASE),
}
_SEARCH_BLOCK_TAGS = frozenset({
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
    "li", "ul", "ol",
    "blockquote", "pre",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "hr", "section", "article", "header", "footer", "nav", "aside",
    "figure", "figcaption", "dd", "dt", "dl",
})


@deal.post(lambda result: isinstance(result, str))
def html_to_search_text(text: str) -> str:
    """Convert HTML markup to plain search text matching LibreOffice paragraph structure.

    Paragraphs, headings, list items, and table elements are separated by newlines;
    line breaks (<br>) emit a newline. Intra-block whitespace collapses to a single space.
    ``script`` and ``style`` bodies drop through their end token as in
    ``HTMLParser::GetNextRawToken`` (``</style>``, ``</head>``, or ``<body>`` for style),
    and ``head`` ends at a parsed ``</head>`` or ``<body>`` tag as in
    ``HTMLParser::FilterToken`` (or at the end of input).
    """
    # crosshair: off
    if not text:
        return ""
    if "<" not in text and "&" not in text:
        return re.sub(r"[ \t\r\n]+", " ", text).strip()

    lines: list[str] = []
    parts: list[str] = []

    def collapsed() -> str:
        line = " ".join("".join(parts).split())
        parts.clear()
        return line

    def flush_block() -> None:
        line = collapsed()
        if line:
            lines.append(line)

    def flush_line_break() -> None:
        lines.append(collapsed())

    in_head = False
    for run, tag in _scan_markup(text, _SEARCH_DISCARD_TAGS):
        if tag is not None and tag.is_real and (tag.name == "head" or (tag.name == "body" and not tag.is_close)):
            in_head = tag.name == "head" and not tag.is_close and not tag.is_empty
        if in_head:
            continue
        if tag is None or not tag.is_real:
            parts.append(run)
        elif tag.name == "br":
            flush_line_break()
        elif tag.name in _SEARCH_BLOCK_TAGS:
            flush_block()

    flush_block()
    return _unescape_entities("\n".join(lines))
