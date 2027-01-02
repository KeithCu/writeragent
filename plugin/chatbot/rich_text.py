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
"""Shared rich-text formatting for the RichTextControl sidebar (hidden Writer HTML import).

The hidden Writer document is a paint of the message list, configured and rendered
by ``rich_text_paste``. It does not splice a later message into a
document that already failed partway.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from html import escape, unescape
import logging
import re
from typing import TYPE_CHECKING, Any

import uno

from plugin.calc.address_utils import split_sheet_prefix
from plugin.calc.navigation import WRITERAGENT_CELL_URL_PREFIX, normalize_cell_address
from plugin.chatbot.dialogs import set_prop
from plugin.doc.text_helpers import imported_span, insert_start_anchor
from plugin.framework.appearance import get_theme_colors
from plugin.framework.errors import best_effort, uno_read
from plugin.framework.html_stripper import strip_html_tags, text_has_real_html_tag
from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more, uno_any

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

log = logging.getLogger(__name__)


# Legacy plain-sidebar prefix; append_rich_text_with_span adds "Assistant:" instead.
_LEGACY_AI_LABEL_RE = re.compile(r"^\s*AI:\s*", re.IGNORECASE)


# Tight list margins for the narrow sidebar transcript (injected via shared HTML import).
_SIDEBAR_LIST_CSS = "ul, ol { margin-left: 0.2cm; padding-left: 0.3cm; }"

# A body that opens with a list is imported behind a one-character paragraph.
# Writer pastes the first imported paragraph into the paragraph at the cursor
# (the one holding "Assistant: "), so the first <li> loses its list attributes.
# The sentinel paragraph takes that merge instead and is deleted afterwards.
_LIST_SENTINEL = "\u200b"
_LEADING_LIST_RE = re.compile(r"^\s*<(?:ol|ul)\b", re.IGNORECASE)
# Models also write a list as paragraphs with typed markers:
# <p>1. ...</p><p>2. ...</p> (gpt-oss-20b). The first one then shares the
# "Assistant:" line and the rest sit below it.
_LEADING_MARKER_P_RE = re.compile(r"^\s*<p\b[^>]*>\s*(?:\d{1,3}[.)]|[\u2022*-])\s", re.IGNORECASE)


def _drop_list_sentinel(text_obj: Any, body_anchor: Any) -> None:
    """Delete the sentinel character the import left right after the prefix."""
    probe = text_obj.createTextCursorByRange(body_anchor.getStart())
    probe.goRight(1, False)
    probe.goRight(1, True)
    if probe.getString() == _LIST_SENTINEL:
        probe.setString("")


CHAT_FONT_NAME = "Liberation Sans"
CHAT_FONT_HEIGHT = 10.0
CHAT_FONT_WEIGHT = 100.0
# Writer paragraph margins (1/100 mm) — horizontal padding inside RichTextControl EditEngine.
CHAT_PARA_SIDE_MARGIN = 250


def _set_props(obj: Any, pairs: tuple[tuple[str, Any], ...]) -> None:
    for name, val in pairs:
        set_prop(obj, name, val)


def apply_chat_char_props(target: Any, *, bg_color: int | None = None) -> None:
    """Apply sidebar chat Liberation Sans 10pt Char* props to a cursor, portion, or style object."""
    _set_props(
        target,
        (
            ("CharFontName", CHAT_FONT_NAME),
            ("CharFontNameAsian", CHAT_FONT_NAME),
            ("CharFontNameComplex", CHAT_FONT_NAME),
            ("CharHeight", CHAT_FONT_HEIGHT),
            ("CharWeight", CHAT_FONT_WEIGHT),
            ("CharPosture", 0),
        ),
    )
    if bg_color is not None:
        _set_props(target, (("CharBackColor", bg_color),))


_SERIF_FONT_MARKERS = ("serif", "times", "roman", "courier", "mono")


def normalize_portion_font(portion: Any) -> None:
    """Clamp hidden-doc portions to sidebar sans 10pt (HTML import often uses serif headings)."""
    font = getattr(portion, "CharFontName", "")
    if not font or any(marker in font.lower() for marker in _SERIF_FONT_MARKERS):
        portion.CharFontName = CHAT_FONT_NAME
        portion.CharFontNameAsian = CHAT_FONT_NAME
        portion.CharFontNameComplex = CHAT_FONT_NAME
    height = getattr(portion, "CharHeight", 0.0) or 0.0
    if height <= 0 or height > CHAT_FONT_HEIGHT + 1.0:
        portion.CharHeight = CHAT_FONT_HEIGHT
    weight = getattr(portion, "CharWeight", 0.0) or 0.0
    if weight <= 0:
        portion.CharWeight = CHAT_FONT_WEIGHT


def apply_rich_control_para_margins(cursor: Any) -> None:
    """Keep chat text off the RichTextControl edges and clear table-row layout.

    EditEngine copies paragraph attributes into each new paragraph
    (``EditDoc::InsertParaBreak``, ``editeng/source/editeng/editdoc.cxx``).
    Without resetting ``ParaTopMargin``, ``ParaBottomMargin``, and
    ``ParaTabStops`` here, every paragraph after a flattened table keeps the
    table's tab stops and bottom padding. Table rows apply their own stops and
    vertical padding after this call.
    """
    _set_props(
        cursor,
        (
            ("ParaLeftMargin", CHAT_PARA_SIDE_MARGIN),
            ("ParaRightMargin", CHAT_PARA_SIDE_MARGIN),
            ("ParaFirstLineIndent", 0),
            ("ParaTopMargin", 0),
            ("ParaBottomMargin", 0),
            ("ParaTabStops", ()),
        ),
    )


def strip_legacy_ai_label(text: str) -> str:
    """Remove leading ``AI:`` from greeting/assistant text (avoid ``Assistant: AI:``)."""
    if not text:
        return text
    return _LEGACY_AI_LABEL_RE.sub("", text, count=1)


# HTML: <a href="cell://B2">B2</a> (Calc chat uses HTML, not markdown).
# Tool addresses quote sheet names such as 'Q1-2026'.B2, so a double-quoted
# href may hold '. The rewrite then normalizes the address to Q1-2026.B2 for
# the sidebar regexes further on.
_CELL_LINK_HTML_RE = re.compile(r'(href\s*=\s*)(["\'])cell://((?:(?!\2).)+)\2', re.IGNORECASE)


def render_calc_cell_refs(text: str, sheet_names: Sequence[str] | None = None) -> str:
    """Rewrite ``cell://`` in HTML ``<a href>`` to the internal sidebar link scheme."""
    if not text or "cell://" not in text.lower():
        return text

    def _rewrite_href(match: re.Match[str]) -> str:
        prefix, quote, raw_addr = match.group(1), match.group(2), match.group(3)
        addr = normalize_cell_address(unescape(raw_addr), sheet_names)
        if not addr:
            return match.group(0)
        # Switch a single-quoted attribute to double quotes when the quoted
        # sheet name contains an apostrophe, so the emitted HTML stays valid.
        if quote == "'" and "'" in addr:
            quote = '"'
        # Re-escape HTML special characters (keep ' readable) so sheets like
        # Sales&region or 5" list survive HTML import.
        addr = escape(addr, quote=False).replace('"', "&quot;")
        return f"{prefix}{quote}{WRITERAGENT_CELL_URL_PREFIX}{addr}{quote}"

    return _CELL_LINK_HTML_RE.sub(_rewrite_href, text)


# Elements whose text is never auto-linked: an existing link, code samples,
# and script/style bodies the user never sees.
_AUTOLINK_SKIP_TAGS = frozenset({"a", "code", "pre", "script", "style"})
# A comment or a tag. Quoted attribute values may contain ">".
_AUTOLINK_TAG_RE = re.compile(r"""<!--.*?-->|<(/?)([A-Za-z][\w:-]*)(?:[^>"']|"[^"]*"|'[^']*')*>""", re.DOTALL)
_A1_PART = r"\$?[A-Z]{1,3}\$?[0-9]{1,7}"
_SHEET_PART = r"\$?'(?:[^'\n]|'')+'|\$?[^\W\d]\w*"


def _compile_plain_cell_ref_re(sheet_part: str) -> re.Pattern[str]:
    # Lookbehind excludes: & and ; (HTML entities like R&amp;D.A1), / and @ (URLs
    # and emails), : and - (chained ranges like A1:B2:C3 and identifiers), and
    # word/dot/quote/bang/$/# characters attached to a prefix.
    # Lookahead excludes: ( (function calls like LOG10(A1)), [.:!]\w (dotted
    # versions and chained ranges like Sheet1.A1.foo or A1:B2:C3), and trailing
    # word/$ characters.
    # Standalone abs requires a leading $ so mixed A$1 does not match currency
    # like US$100 or A$50.
    return re.compile(
        rf"""(?<![\w.$'!/\\@#&;:-])
        (?:(?P<sheet>{sheet_part})[.!](?P<qcell>{_A1_PART})(?::(?:(?:{sheet_part})[.!])?(?P<qend>{_A1_PART}))?
          |(?P<start>{_A1_PART}):(?P<end>{_A1_PART})
          |(?P<abs>\$[A-Z]{{1,3}}\$?[0-9]{{1,7}}))
        (?![\w$(]|[.:!]\w)""",
        re.VERBOSE,
    )


_PLAIN_CELL_REF_RE = _compile_plain_cell_ref_re(_SHEET_PART)


def _plain_cell_ref_regex(sheet_names: Sequence[str]) -> re.Pattern[str]:
    special = [name for name in sheet_names if any(ch in name for ch in ".!'")]
    if not special:
        return _PLAIN_CELL_REF_RE
    # Match unquoted sheet names with dots, bangs, or apostrophes longest-first,
    # case-insensitively only on the sheet name so A1 parts stay uppercase.
    alts = [re.escape(name) for name in sorted(special, key=len, reverse=True)]
    any_name = f"(?i:{'|'.join(alts)})"
    return _compile_plain_cell_ref_re(rf"(?:\$?'{any_name}'|\$?{any_name}|{_SHEET_PART})")


def link_plain_cell_refs(html: str, sheet_names: Collection[str]) -> str:
    """Wrap plain Calc cell references in ``cell://`` anchors for sidebar links.

    Only three forms are linked: sheet-qualified references (where the sheet
    exists in *sheet_names*, matched case-insensitively like Calc),
    ``$``-absolute references (``$A$1``, ``$A1``), and ``A1:B5`` ranges
    (which select the whole range). Bare ``B2`` is never linked because prose
    is full of ``A1 grade`` and ``MP3``. Text with no real HTML tag is returned
    unchanged so plain replies are not pushed through the HTML filter.
    """
    if not html or not text_has_real_html_tag(html):
        return html
    names = tuple(sheet_names)
    known = {name.casefold() for name in names}
    pattern = _plain_cell_ref_regex(names)

    def _link(match: re.Match[str]) -> str:
        sheet = match.group("sheet")
        if sheet is not None:
            first = match.group("qcell")
            end = match.group("qend")
        elif match.group("start") is not None:
            first = match.group("start")
            end = match.group("end")
        else:
            first = match.group("abs")
            end = None
        span = f"{first}:{end}" if end is not None else first
        target = normalize_cell_address(f"{sheet}.{span}" if sheet is not None else span, names)
        if not target or '"' in target:
            return match.group(0)
        target_sheet = split_sheet_prefix(target)[0]
        if target_sheet is not None and target_sheet.casefold() not in known:
            return match.group(0)
        return f'<a href="cell://{target}">{match.group(0)}</a>'

    out: list[str] = []
    pos = 0
    skip_depth = 0
    for tag_match in _AUTOLINK_TAG_RE.finditer(html):
        segment = html[pos:tag_match.start()]
        if segment:
            out.append(segment if skip_depth else pattern.sub(_link, segment))
        tag = tag_match.group(0)
        out.append(tag)
        pos = tag_match.end()
        tag_name = tag_match.group(2)
        if tag_name is not None and tag_name.lower() in _AUTOLINK_SKIP_TAGS and not tag.endswith("/>"):
            if tag_match.group(1) == "/":
                skip_depth = max(0, skip_depth - 1)
            else:
                skip_depth += 1
    tail = html[pos:]
    if tail:
        out.append(tail if skip_depth else pattern.sub(_link, tail))
    return "".join(out)


@dataclass(frozen=True)
class ChatTheme:
    """Encapsulates theme-aware colors derived from StyleSettings."""

    bg_color: int
    user_color: int
    assistant_color: int

    def role_color(self, role: str) -> int:
        return self.user_color if role == "user" else self.assistant_color

    @classmethod
    def resolve(cls, doc: Any = None, style_window: Any = None) -> "ChatTheme":
        """Factory method to resolve colors from style_window or document frame."""
        bg_color, user_color, assistant_color = get_theme_colors(doc, style_window=style_window)
        return cls(bg_color, user_color, assistant_color)


def _tighten_list_indent(body_range: Any) -> None:
    """Tighten indentation on list paragraphs within *body_range*.

    Modifies NumberingRules for paragraphs with NumberingIsNumber to tight
    values suitable for the narrow sidebar.
    """
    enum = body_range.createEnumeration()

    processed_levels = set()
    while enum_has_more(enum):
        para = enum.nextElement()
        if not uno_read(lambda: para.getPropertyValue("NumberingIsNumber"), False):
            continue

        level = para.getPropertyValue("NumberingLevel")
        list_id = para.getPropertyValue("ListId")

        key = (list_id, level)
        if key in processed_levels:
            continue
        processed_levels.add(key)

        def _tighten() -> None:
            rules = para.getPropertyValue("NumberingRules")
            props = list(rules.getByIndex(level))
            # Read the existing FirstLineOffset so we can position the bullet
            # with a small left gap while preserving the original bullet-to-text spacing
            flo = 0
            for p in props:
                if p.Name == "FirstLineOffset":
                    flo = p.Value
                    break
            for p in props:
                if p.Name == "LeftMargin":
                    p.Value = abs(flo) + 115 + level * 225
            any_props = uno_any("[]com.sun.star.beans.PropertyValue", tuple(props))
            uno.invoke(rules, "replaceByIndex", (level, any_props))
            para.NumberingRules = rules

        best_effort(_tighten, f"_tighten_list_indent: failed for level {level}")


def role_prefix(role: str) -> str:
    if role == "user":
        return "You: "
    return _("Assistant:") + " "


def span_matches_message(added: str, role: str, content: str) -> bool:
    """True when *added* is the role label plus the message's visible words.

    The HTML filter does not reproduce the source character for character
    (paragraph breaks, list layout). A tag, or a word that is not in the
    message, is a failed edit. The caller undoes that span.
    """
    if text_has_real_html_tag(added):
        return False
    remainder = added.lstrip()
    labels = ("You:",) if role == "user" else (_("Assistant:"), "Assistant:")
    matched_label: str | None = None
    for label in labels:
        if label and remainder.startswith(label):
            matched_label = label
            break
    if matched_label is None:
        return False
    remainder = remainder[len(matched_label):]

    def _word_counts(s: str) -> Counter[str]:
        return Counter(tok.casefold() for tok in re.findall(r"\w+", s))

    remainder_counter = _word_counts(remainder)
    visible = strip_html_tags(content)
    # strip_html_tags joins adjacent blocks ("<li>a</li><li>b</li>" -> "ab")
    # while Writer gives one paragraph each, so a compact list fails this
    # check and the full repaint would write it as plain "ab". Accept both splits.
    spaced = strip_html_tags(content.replace("<", " <"))
    return remainder_counter == _word_counts(visible) or remainder_counter == _word_counts(spaced)


def _sidebar_import_html(text: str) -> str:
    """Body fragment for the sidebar HTML filter.

    Extract the body here. ``_wrap_html_fragment`` returns a document that
    already has ``<html>`` and ``<body>`` unchanged, so head and script
    would stay in the import. The Writer import wrapper stays as it is.
    """
    lowered = text.lower()
    if (
        "<html" in lowered
        and "</html>" in lowered
        and "<body" in lowered
        and "</body>" in lowered
    ):
        from plugin.writer.html_export import strip_html_boilerplate

        return strip_html_boilerplate(text)
    return text


def body_end_anchor(text_obj: Any) -> Any:
    """Cursor one character before *text_obj*'s end, or ``None`` when the body is empty.

    A position before the insert point is not moved by the insert or the HTML import
    (see ``html_import._parked_cursor``), so ``span_after`` spans exactly what was
    appended.
    """
    cursor = text_obj.createTextCursor()
    cursor.gotoEnd(False)
    return insert_start_anchor(text_obj, cursor)


def span_after(text_obj: Any, anchor: Any) -> Any:
    """Text cursor covering everything in *text_obj* appended after *anchor*."""
    end = text_obj.createTextCursor()
    end.gotoEnd(False)
    return imported_span(text_obj, anchor, end)


def append_rich_text_with_span(
    doc: Any,
    text: str,
    role: str = "assistant",
    style_window: Any = None,
) -> tuple[bool, str]:
    """Append one message returning ``(ok, added)``."""
    added = ""
    try:
        text_obj = doc.getText()
        parked_anchor = body_end_anchor(text_obj)
        cursor = text_obj.createTextCursor()
        cursor.gotoEnd(False)

        theme = ChatTheme.resolve(doc, style_window=style_window)

        text = strip_legacy_ai_label(text) if role == "assistant" else text
        text = render_calc_cell_refs(text)
        has_body = bool(text.strip())

        # Anchor taken before the separator, so `added` is separator + label + body,
        # which is what `span_matches_message` expects.
        if parked_anchor is not None:
            text_obj.insertString(cursor, "\n\n", False)

        # Bold colored role prefix.
        # role_prefix goes through _(). A bare "Assistant:" literal is
        # skipped by xgettext, so JA/ES catalogs cannot translate it.
        start_pos = cursor.getStart()
        prefix = role_prefix(role)
        text_obj.insertString(cursor, prefix, False)

        prefix_range = text_obj.createTextCursorByRange(start_pos)
        prefix_range.gotoRange(cursor.getStart(), True)
        prefix_range.CharHeight = CHAT_FONT_HEIGHT
        prefix_range.CharWeight = 150.0  # BOLD
        prefix_range.CharColor = theme.role_color(role)

        # Body content via HTML import
        cursor.gotoEnd(False)
        cursor.CharWeight = CHAT_FONT_WEIGHT  # Reset to normal after bold prefix
        cursor.CharColor = theme.role_color(role)
        # Anchor on the prefix's last character, one before the insert point.
        # A range AT the insert point does not stay put: the HTML import
        # leaves it after the imported body (see html_import._parked_cursor),
        # which leaves body_range empty and skips list tightening. A position
        # before the insert point is not moved by the insert.
        body_anchor = text_obj.createTextCursorByRange(cursor.getStart())
        body_anchor.goLeft(1, False)

        looks_html = False
        if has_body:
            looks_html = text_has_real_html_tag(text)

            if looks_html:
                try:
                    body_html = _sidebar_import_html(text)
                    # A throwaway sentinel paragraph takes the import's
                    # first-paragraph merge (see _LIST_SENTINEL). Without it a
                    # leading <ol> draws "Assistant: a / 1. b / 2. c". Ordinary
                    # prose keeps sharing the label line.
                    leading_list = bool(_LEADING_LIST_RE.match(body_html) or _LEADING_MARKER_P_RE.match(body_html))
                    if leading_list:
                        body_html = "<p>%s</p>%s" % (_LIST_SENTINEL, body_html)
                    from plugin.writer.html_import import insert_html_fragment_at_cursor

                    insert_html_fragment_at_cursor(cursor, body_html, extra_css=_SIDEBAR_LIST_CSS)
                    if leading_list:
                        _drop_list_sentinel(text_obj, body_anchor)
                except Exception:
                    log.warning("HTML import failed; restoring hidden doc role=%s", role)
                    return False, ""
            else:
                text_obj.insertString(cursor, text, False)

        added = span_after(text_obj, parked_anchor).getString()

        if has_body:
            # Start body_range one character after body_anchor (the end of
            # the prefix). Counting from the document start with
            # doc.CharacterCount stops short by the paragraph breaks that
            # statistic excludes, lands inside the previous assistant word,
            # and gotoEnd then paints that tail in the user color.
            body_range = text_obj.createTextCursorByRange(body_anchor.getStart())
            body_range.goRight(1, False)
            body_range.gotoEnd(True)
            # Plain text gets the role tint; successful HTML import keeps
            # per-span CharColor from the filter (red/blue runs, etc.).
            if not looks_html:
                body_range.CharColor = theme.role_color(role)
            _tighten_list_indent(body_range)

        return True, added

    except Exception as e:
        log.exception("Error in append_rich_text_with_span: %s", e)
        return False, ""
