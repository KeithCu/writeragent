# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Extract and apply data-lo-style block styles for Writer HTML import.

Collects data-lo-style attributes per top-level block, strips them before StarWriter
import, and resolves/applies paragraph styles via UNO after import.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import html as html_mod
import logging
import re
from urllib.parse import unquote
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple, final

from plugin.doc.text_helpers import (
    clear_direct_numbering,
    iter_elements,
    normalize_linebreaks,
    set_paragraph_background,
)
from plugin.doc.visual_helpers import UNITS_PER_INCH, mm_to_unit
from plugin.framework.errors import (
    Diagnostic,
    ToolExecutionError,
    append_warnings,
    reraise_if_disposed,
    similar_names,
    uno_read,
)
from plugin.framework.html_stripper import escape_prose_angle_brackets
from plugin.framework.uno_context import supports_service

from . import html_export, html_ruby, xhtml_style_postprocess as xhtml_post
from .hyperlink_fixup import StaleReason
from .math.html_math_segment import segment_html_with_mixed_math
from .range_copy import is_list_rule
from .record_changes import record_changes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from plugin.framework.errors import SuggestedCall

log = logging.getLogger("writeragent.writer")


def _strip_data_lo_attrs(start_tag: str) -> str:
    """Remove any data-lo-style, data-lo-para, or data-lo-list* attribute."""
    return re.sub(
        r'\s+data-lo-(?:(?:style|para|list(?:-restart|-id|-level)?)=(?:"[^"]*"|\'[^\']*\')'
        r'|list-unnumbered(?:=(?:"[^"]*"|\'[^\']*\'))?)',
        "",
        start_tag,
    )


def _declaration_names(css: str) -> list[str]:
    """Collect CSS property names declared in a data-lo-para string in declaration order."""
    names: list[str] = []
    for part in css.split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        prop = part.split(":", 1)[0].strip().lower()
        if prop:
            names.append(prop)
    return names


_LENGTH_RE = re.compile(r"^(-?(?:\d+(?:\.\d+)?|\.\d+))(cm|mm|in|pt|pc|px)$")


def _parse_length_to_unit(val: str) -> int | None:
    if val in ("0", "-0"):
        return 0
    m = _LENGTH_RE.match(val)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)

    if unit == "cm":
        return mm_to_unit(num * 10)
    if unit == "mm":
        return mm_to_unit(num)
    if unit == "in":
        return int(round(num * UNITS_PER_INCH))
    if unit == "pt":
        return int(round(num * UNITS_PER_INCH / 72))
    if unit == "pc":
        return int(round(num * UNITS_PER_INCH / 6))
    if unit == "px":
        return int(round(num * UNITS_PER_INCH / 96))
    raise AssertionError(unit)


_PERCENT_RE = re.compile(r"^(\d+(?:\.\d+)?)%$")


def _length_writer(uno_prop: str) -> Callable[[str], tuple[str, Any] | None]:
    """Writer for a CSS length that maps onto one 1/100 mm paragraph property."""
    def write(val: str) -> tuple[str, Any] | None:
        length = _parse_length_to_unit(val)
        return None if length is None else (uno_prop, length)
    return write


def _line_height_fields(val: str) -> dict[str, Any] | None:
    """CSS line-height as ODF writes it → LineSpacing fields (Mode word, Height).

    ODF emits ``fo:line-height`` as a percentage (proportional spacing) or a length
    (fixed spacing). ``normal`` is single spacing, the same as 100%.
    """
    if val == "normal":
        return {"Mode": "prop", "Height": 100}
    m = _PERCENT_RE.match(val)
    if m:
        pct = int(round(float(m.group(1))))
        # Same rule as a zero/negative length: 0% would collapse the line.
        if pct <= 0:
            return None
        return {"Mode": "prop", "Height": pct}
    length = _parse_length_to_unit(val)
    if length is not None and length > 0:
        return {"Mode": "fix", "Height": length}
    return None


# CSS names that reads emit in data-lo-para (xhtml_post.READ_PARA_NAMES) but writes
# cannot apply, so they always come back in warnings. Setting character properties on
# SwXParagraph calls InsertItemSet -> RstTextAttr (DocumentContentOperationsManager.cxx:1771-1789),
# removing matching same-which run hints so a bold or coloured span inside the paragraph merges
# into one portion and loses its own value (checked live with CharWeight on a paragraph holding
# a bold run). Font and foreground colour stay read-only here; highlight (CharHighlight) and
# char-background (CharBackColor) are applied in _apply_para_props only when no imported run in
# the paragraph carries its own CharBackColor or CharHighlight, and otherwise arrive in warnings.
# test_every_read_para_name_has_a_writer_or_is_listed_read_only keeps this set and the
# writers table covering every name the read side emits.
_READ_ONLY_PARA_NAMES = frozenset({"font-family", "font-size", "font-weight", "font-style", "color"})


def _para_writers() -> dict[str, Callable[[str], tuple[str, Any] | None]]:
    """CSS name → converter from the raw CSS value to ``(uno_prop, uno_value)``, or None.

    A converter returns None when the value cannot be understood; the name is then
    reported as not applied. Returns an empty table when styles.py is missing: LibrePy
    ships this module without it (scripts/librepy_bundle_paths.py), and
    test_librepy_shipped_function_level_imports_are_safe checks that the import stays
    guarded. The one caller, apply_block_lo_styles, already returns before parsing in
    that build, so the empty table only keeps the import graph safe.

    range_copy._COPIED_PARA_PROPERTIES and range_copy._PARA_LEVEL_CHAR_PROPERTIES
    must hold every UNO property a writer sets here (pinned by
    test_every_para_writer_property_is_copied_by_range_reads).
    """
    try:
        from .styles import dict_to_uno_struct, para_adjust_to_uno, style_color_to_uno
    except ImportError:
        return {}

    def text_align(val: str) -> tuple[str, Any] | None:
        try:
            return ("ParaAdjust", para_adjust_to_uno(val))
        except ValueError:
            return None

    def line_height(val: str) -> tuple[str, Any] | None:
        fields = _line_height_fields(val)
        if fields is None:
            return None
        return ("ParaLineSpacing", dict_to_uno_struct("ParaLineSpacing", "com.sun.star.style.LineSpacing", fields))

    def _color_writer(uno_prop: str) -> Callable[[str], tuple[str, Any] | None]:
        def _write(val: str) -> tuple[str, Any] | None:
            col = style_color_to_uno(val)
            return None if col is None else (uno_prop, col)

        return _write

    return {
        "text-align": text_align,
        "margin-left": _length_writer("ParaLeftMargin"),
        "margin-right": _length_writer("ParaRightMargin"),
        "margin-top": _length_writer("ParaTopMargin"),
        "margin-bottom": _length_writer("ParaBottomMargin"),
        # Negative is valid here: it is a hanging first line.
        "text-indent": _length_writer("ParaFirstLineIndent"),
        "line-height": line_height,
        # _apply_para_props turns ParaBackColor into the FillColor/FillStyle pair.
        "background-color": _color_writer("ParaBackColor"),
        # Exempt from _READ_ONLY_PARA_NAMES: _apply_para_props applies these only when no imported
        # run in the paragraph carries its own background/highlight, otherwise reporting them in
        # warnings so inner spans are not flattened (see _READ_ONLY_PARA_NAMES).
        "char-background": _color_writer("CharBackColor"),
        "highlight": _color_writer("CharHighlight"),
    }


def parse_data_lo_para(css: str) -> tuple[dict[str, tuple[str, Any]], list[str]]:
    """Parse a data-lo-para CSS fragment into UNO property mappings and unapplied names.

    Returns ``(mapped, dropped)``. ``mapped`` is {css_prop: (uno_prop_name, uno_value)} for
    every declaration _para_writers() can convert. ``dropped`` lists, in declaration order,
    the names with no writer or with a value the writer could not convert. When a name is
    declared twice, the first declaration wins.
    """
    writers = _para_writers()
    seen: set[str] = set()
    mapped: dict[str, tuple[str, Any]] = {}
    dropped: list[str] = []

    for part in css.split(";"):
        prop, sep, val = part.partition(":")
        prop = prop.strip().lower()
        if not sep or not prop or prop in seen:
            continue
        seen.add(prop)
        writer = writers.get(prop)
        try:
            result = writer(val.strip()) if writer is not None else None
        except ValueError:
            # dict_to_uno_struct raises ValueError when a struct field rejects the value.
            result = None
        if result is None:
            dropped.append(prop)
        else:
            mapped[prop] = result

    return mapped, dropped


@dataclass
class _BlockRecord:
    """Extracted style and list metadata for one top-level block slot."""

    style: str | None = None
    para: str | None = None
    list_style: str | None = None
    list_restart: int | None = None
    list_id: str | None = None
    list_level: int | None = None
    list_unnumbered: bool = False
    in_list: bool = False
    filled: bool = False

    def merge_from(self, other: _BlockRecord) -> None:
        """Merge a child block's attributes into this shared parent slot (child wins when set)."""
        if other.style is not None:
            self.style = other.style
        if other.para is not None:
            self.para = other.para
        if other.list_style is not None:
            self.list_style = other.list_style
        if other.list_restart is not None:
            self.list_restart = other.list_restart
        if other.list_id is not None:
            self.list_id = other.list_id
        if other.list_level is not None:
            self.list_level = other.list_level
        if other.list_unnumbered:
            self.list_unnumbered = True
        if other.in_list:
            self.in_list = True


@final
class _OpenBlock:
    """An open block element on the parser stack."""

    def __init__(self, tag: str, shared: bool | None, slot_index: int | None = None) -> None:
        self.tag: str = tag
        self.shared: bool | None = shared
        self.slot_index: int | None = slot_index


# StarWriter import keeps a block that holds one of these, and drops a block with no text at all.
# An empty paragraph before a <table> moves behind it and is reused by the next block (BuildTable),
# and <hr> turns the empty paragraph into its own Horizontal Line (InsertHorzRule), so neither fills
# the block that holds it.
_CONTENT_TAGS: frozenset[str] = frozenset({
    "br", "img", "input", "select", "textarea",
    "object", "embed", "iframe",
})


class _BlockLoStyleExtractor(xhtml_post.HtmlPassthroughParser):
    """Collect data-lo-style and data-lo-para per TOP-LEVEL block (document order) and strip
    the attributes from the HTML, so the StarWriter import sees clean markup and we apply the
    formatting ourselves afterwards. Content inside <table> or a draw:text-box frame div is left
    to the import (avoids body-paragraph slot desync)."""

    # Paragraph-level blocks cannot contain blocks: a new one closes the open one (<p>a<p>b).
    _PARA_LEVEL: ClassVar[frozenset[str]] = frozenset({"p", "pre", "h1", "h2", "h3", "h4", "h5", "h6"})
    _table_depth: int

    def __init__(self) -> None:
        super().__init__()
        self.records: list[_BlockRecord] = []
        self.skipped_para: list[str] = []
        self._list_depth: int = 0
        # Open block-level elements: _OpenBlock(tag, shared?), or _OpenBlock(tag, None) for a transparent <div>.
        self._open: list[_OpenBlock] = []
        self._box_next: bool = False
        self._box_div_depth: int = 0

    def _in_nested_container(self) -> bool:
        return self._table_depth > 0 or self._box_div_depth > 0

    def handle_comment(self, data: str) -> None:
        if data.strip() == "Next 'div' was a 'draw:text-box'.":
            self._box_next = True
        super().handle_comment(data)

    @staticmethod
    def _style_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return dict(attrs).get("data-lo-style")

    @staticmethod
    def _para_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return dict(attrs).get("data-lo-para")

    @staticmethod
    def _list_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return dict(attrs).get("data-lo-list")

    @staticmethod
    def _list_restart_of(attrs: list[tuple[str, str | None]]) -> int | None:
        raw = dict(attrs).get("data-lo-list-restart")
        if raw is None:
            return None
        try:
            val = int(raw.strip())
        except ValueError:
            return None
        return val if val >= 1 else None

    @staticmethod
    def _list_id_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return (dict(attrs).get("data-lo-list-id") or "").strip() or None

    @staticmethod
    def _list_level_of(attrs: list[tuple[str, str | None]]) -> int | None:
        raw = dict(attrs).get("data-lo-list-level")
        if raw is None:
            return None
        try:
            val = int(raw.strip())
        except ValueError:
            return None
        # Writer's SwNumRule supports levels 0..MAXLEVEL-1 (sw/inc/numrule.hxx, MAXLEVEL = 10).
        return val if 0 <= val <= 9 else None

    @staticmethod
    def _list_unnumbered_of(attrs: list[tuple[str, str | None]]) -> bool:
        for k, v in attrs:
            if k == "data-lo-list-unnumbered":
                return v is None or v.strip().lower() in ("", "true", "1")
        return False

    def _is_block(self, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        # A <div> is a transparent container -- except one the read path marks with a block
        # data-lo-* attribute: LibreOffice exports a paragraph holding a frame (e.g. an image)
        # as <div class="paragraph-X"> (or bare-class <div> inside <li>), which is one Writer
        # paragraph on import too.
        return tag in xhtml_post.BLOCK_TAGS or (
            tag == "div"
            and (
                self._style_of(attrs) is not None
                or self._para_of(attrs) is not None
                or self._list_of(attrs) is not None
                or self._list_id_of(attrs) is not None
                or self._list_level_of(attrs) is not None
                or self._list_unnumbered_of(attrs)
            )
        )

    def _on_slot_created(self, slot_idx: int, tag: str, val: str | None) -> None:
        pass

    def _on_slot_shared(self, slot_idx: int, tag: str, val: str | None) -> None:
        pass

    def _on_block_popped(self, item: _OpenBlock) -> None:
        pass

    def _slot(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        in_list: bool = False,
    ) -> int:
        # <blockquote><p> and <li><p> take two slots but make ONE Writer
        # paragraph, so every later style lands one paragraph late ("2. DO
        # DIREITO" loses its heading, a list item becomes a quote).
        # StarWriter starts a new paragraph for a nested block only when the
        # current paragraph already has content (NewNumberBulletListItem,
        # NewTextFormatColl), so a nested block shares only an empty
        # parent's slot, and its own style/para/list wins when it has one.
        incoming = _BlockRecord(
            style=self._style_of(attrs),
            para=self._para_of(attrs),
            list_style=self._list_of(attrs),
            list_restart=self._list_restart_of(attrs),
            list_id=self._list_id_of(attrs),
            list_level=self._list_level_of(attrs),
            list_unnumbered=self._list_unnumbered_of(attrs),
            in_list=in_list,
        )
        parent = self._open[-1] if self._open else None
        if (
            parent is not None
            and parent.shared is False
            and tag != "hr"
            and parent.slot_index is not None
            and parent.slot_index == len(self.records) - 1
            and not self.records[parent.slot_index].filled
        ):
            parent.shared = True
            slot_idx = parent.slot_index
            self.records[slot_idx].merge_from(incoming)
            self._on_slot_shared(slot_idx, tag, incoming.style)
            return slot_idx
        slot_idx = len(self.records)
        self.records.append(incoming)
        self._on_slot_created(slot_idx, tag, incoming.style)
        return slot_idx

    def _innermost_slot(self) -> int | None:
        return next((b.slot_index for b in reversed(self._open) if b.slot_index is not None), None)

    def _mark_filled(self) -> None:
        slot = self._innermost_slot()
        if slot is not None and not self._in_nested_container():
            self.records[slot].filled = True

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if data.strip(" \t\r\n\f"):
            self._mark_filled()

    def handle_entityref(self, name: str) -> None:
        super().handle_entityref(name)
        self._mark_filled()

    def handle_charref(self, name: str) -> None:
        super().handle_charref(name)
        self._mark_filled()

    def _close_para_level(self) -> None:
        while self._open and self._open[-1].tag in self._PARA_LEVEL:
            popped = self._open.pop()
            self._on_block_popped(popped)

    def _emit_hr(self, attrs: list[tuple[str, str | None]], raw: str) -> None:
        self._close_para_level()
        slot_idx = self._slot("hr", attrs)
        # StarWriter always creates a Horizontal Line paragraph for <hr>.
        self.records[slot_idx].filled = True
        self._on_block_popped(_OpenBlock("hr", False, slot_idx))
        self._out.append(_strip_data_lo_attrs(raw))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text() or ("<%s>" % tag)
        t = tag.lower()
        if self._box_div_depth > 0:
            self._box_next = False
            if t == "div":
                self._box_div_depth += 1
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if self._box_next:
            self._box_next = False
            if t == "div":
                self._box_div_depth = 1
                self._out.append(_strip_data_lo_attrs(raw))
                return
        if t in _CONTENT_TAGS:
            self._mark_filled()
        if t == "table":
            self._table_depth += 1
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if self._table_depth == 0 and t in ("ol", "ul"):
            self._list_depth += 1
        if self._table_depth == 0 and t == "hr":
            self._emit_hr(attrs, raw)
            return
        if self._table_depth or (t not in xhtml_post.BLOCK_TAGS and t != "div"):
            # Inline tags, and blocks inside a table: attributes are stripped (cell styles are out
            # of scope); data-lo-para is recorded as skipped.
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if not self._is_block(t, attrs):
            self._open.append(_OpenBlock(t, None))  # transparent div
            self._out.append(_strip_data_lo_attrs(raw))
            return
        self._close_para_level()
        slot_idx = self._slot(t, attrs, in_list=(t == "li" or self._list_depth > 0))
        self._open.append(_OpenBlock(t, False, slot_idx))
        self._out.append(_strip_data_lo_attrs(raw))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text() or ("<%s/>" % tag)
        t = tag.lower()
        if self._box_div_depth > 0:
            self._box_next = False
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if self._box_next:
            self._box_next = False
            if t == "div":
                self._out.append(_strip_data_lo_attrs(raw))
                return
        if t in _CONTENT_TAGS:
            self._mark_filled()
        if self._table_depth == 0 and t == "hr":
            self._emit_hr(attrs, raw)
        elif self._table_depth == 0 and self._is_block(t, attrs):
            self._close_para_level()
            slot_idx = self._slot(t, attrs, in_list=(t == "li" or self._list_depth > 0))
            self._on_block_popped(_OpenBlock(t, False, slot_idx))
            self._out.append(_strip_data_lo_attrs(raw))
        else:
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._box_div_depth > 0:
            if t == "div":
                self._box_div_depth -= 1
                if self._box_div_depth == 0:
                    self._box_next = False
            self._out.append("</%s>" % tag)
            return
        if t == "table" and self._table_depth > 0:
            self._table_depth -= 1
        elif self._table_depth == 0 and t in ("ol", "ul") and self._list_depth > 0:
            self._list_depth -= 1
        elif self._table_depth == 0 and (t in xhtml_post.BLOCK_TAGS or t == "div"):
            # Pop up to and including the matching open element (tolerates an omitted </p>).
            for idx in range(len(self._open) - 1, -1, -1):
                if self._open[idx].tag == t:
                    for item in reversed(self._open[idx:]):
                        self._on_block_popped(item)
                    del self._open[idx:]
                    break
        self._out.append("</%s>" % tag)

    def close(self) -> None:
        super().close()
        for item in reversed(self._open):
            self._on_block_popped(item)
        self._open.clear()


_HEADING_STYLE_RE = re.compile(r"^heading\s*([1-9]|10)$", re.IGNORECASE)
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})


@final
class _Slot:
    """A Writer paragraph slot, holding its resolved heading level and accumulated text."""

    def __init__(self, level: int | None, style_token: str | None) -> None:
        self.level: int | None = level
        self.style_token: str | None = style_token
        self.text_parts: list[str] = []
        self.flushed: bool = False


@final
class _BlockSummarizer(_BlockLoStyleExtractor):
    """Walk HTML blocks to count Writer paragraph slots and extract headings.

    Subclasses _BlockLoStyleExtractor so slot allocation and shared first-child
    rules are defined in exactly one place. Adds script/style skipping, character
    text accumulation per slot, and heading extraction.
    """

    def __init__(self) -> None:
        super().__init__()
        self.convert_charrefs = True
        self.slots: list[_Slot] = []
        self.headings: list[dict[str, Any]] = []
        self._ignored_depth: int = 0

    @staticmethod
    def _heading_info(tag: str, style_token: str | None) -> int | None:
        if style_token is not None:
            m = _HEADING_STYLE_RE.match(style_token.strip())
            return int(m.group(1)) if m else None
        if tag in _HEADING_TAGS:
            return int(tag[1])
        return None

    def _on_slot_created(self, slot_idx: int, tag: str, val: str | None) -> None:
        lvl = self._heading_info(tag, val)
        self.slots.append(_Slot(lvl, val))

    def _on_slot_shared(self, slot_idx: int, tag: str, val: str | None) -> None:
        slot = self.slots[slot_idx]
        if val is not None:
            # Child's own style token wins when present.
            slot.style_token = val
            slot.level = self._heading_info(tag, val)
        elif slot.style_token is None and slot.level is None and tag in _HEADING_TAGS:
            # When the shared slot has neither style token nor heading level, child tag applies.
            slot.level = self._heading_info(tag, None)

    def _on_block_popped(self, item: _OpenBlock) -> None:
        if item.slot_index is not None and item.slot_index < len(self.slots):
            self._flush_slot(self.slots[item.slot_index])

    def _flush_slot(self, slot: _Slot) -> None:
        if slot.flushed:
            return
        slot.flushed = True
        if slot.level is not None:
            raw = "".join(slot.text_parts)
            text = " ".join(raw.split())
            full_text = text
            if len(text) > 120:
                text = text[:120] + "…"
            self.headings.append({
                "level": slot.level,
                "text": text,
                "_full_text": full_text,
                "_slot": slot,
            })

    def _append_text(self, text: str) -> None:
        if self._in_nested_container():
            return
        slot_index = self._innermost_slot()
        if slot_index is not None and slot_index < len(self.slots):
            self.slots[slot_index].text_parts.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._ignored_depth += 1
            return
        if self._ignored_depth > 0:
            return
        if t == "br":
            self._append_text(" ")
        super().handle_starttag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._ignored_depth > 0 or t in ("script", "style"):
            return
        if t == "br":
            self._append_text(" ")
        super().handle_startendtag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style") and self._ignored_depth > 0:
            self._ignored_depth -= 1
            return
        if self._ignored_depth > 0:
            return
        super().handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._ignored_depth > 0:
            return
        self._append_text(data)
        super().handle_data(data)


# HTML block-level elements that define paragraphs. <br> is separate: it breaks a line but
# does not make the content block-level for routing.
_BLOCK_TAGS = (
    "p|div|h[1-6]|ul|ol|li|dl|dt|dd|caption"
    "|table|thead|tbody|tfoot|tr|td|th"
    "|blockquote|pre|hr|section|article|aside|header|footer|nav|main"
    "|figure|figcaption|address|details|summary|form|fieldset|legend|hgroup"
)
BLOCK_MARKUP_RE = re.compile(r"<(?:%s)\b" % _BLOCK_TAGS, re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"<li\b", re.IGNORECASE)
# Same tags plus closing forms and <br>: anything here already defines its own paragraphs.
LINEBREAK_MARKUP_RE = re.compile(r"</?(?:%s|br)\b" % _BLOCK_TAGS, re.IGNORECASE)
_COMPLETE_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]{1,31});")


def decode_complete_character_references(text: str) -> str:
    """Decode only HTML character references ending with a semicolon, ignoring incomplete references like '&sect 2o'."""
    if "&" not in text or not _COMPLETE_ENTITY_RE.search(text):
        return text
    return _COMPLETE_ENTITY_RE.sub(lambda m: html_mod.unescape(m.group(0)), text)


def normalize_character_references(text: str) -> str:
    """Decode complete character references, keeping < > & " ' and \\ escaped so escaped markup and literal backslashes stay text.

    Needed because ``&#36;`` must become ``$`` before math detection (``R&#36;5.000,00``),
    StarWriter prints HTML5-only names such as ``&check;`` literally, a full decode would
    turn ``&lt;table&gt;`` into a live table, and keeping ``&#92;`` escaped prevents
    ``expand_escapes`` and TeX math segmentation from reinterpreting existing ``\\n``,
    ``\\t``, ``\\(``, or ``\\[`` emitted by ``get_content``. Incomplete references like
    ``&sect 2o`` and bare ``&`` in ``Banco & Cia`` are left untouched.
    """
    if "&" not in text:
        return text

    def _keep_special(m: re.Match[str]) -> str:
        ch = html_mod.unescape(m.group(0))
        return xhtml_post.LITERAL_BACKSLASH_ENTITY if ch == "\\" else html_mod.escape(ch)

    return _COMPLETE_ENTITY_RE.sub(_keep_special, text)


def protect_existing_escapes(content: str, old_content: str) -> str:
    """Escape ``\\n``, ``\\t``, ``\\(``, and ``\\[`` in parts of *content* echoed unchanged from *old_content*.

    Plain-text search edits often carry existing document text (such as a Windows path
    ``C:\\new\\table.txt`` or literal ``\\(x\\)``) alongside the actual edit; turning
    unchanged backslashes into ``&#92;`` lets ``expand_escapes`` and TeX segmentation
    act only on new escapes the caller wrote, while StarWriter import or
    ``decode_complete_character_references`` restores the literal backslash.
    *old_content* is compared after ``&#92;`` / ``&#x5c;`` are decoded, the same way
    the search needle is (``search.prepare_old_content``). The common prefix and suffix
    count as echoed, and only the changed middle is diffed character by character.
    """
    old_content = xhtml_post.decode_backslash_entities(old_content)
    if "\\" not in content or "\\" not in old_content:
        return content

    limit = min(len(content), len(old_content))
    pre = 0
    while pre < limit and content[pre] == old_content[pre]:
        pre += 1
    # An escape pair must not be split across prefix, middle, and suffix.
    if pre > 0 and content[pre - 1] == "\\":
        pre -= 1
    max_suf = limit - pre
    suf = 0
    while suf < max_suf and content[len(content) - 1 - suf] == old_content[len(old_content) - 1 - suf]:
        suf += 1
    if suf > 0 and (
        (len(content) - suf > pre and content[len(content) - suf - 1] == "\\")
        or (len(old_content) - suf > pre and old_content[len(old_content) - suf - 1] == "\\")
    ):
        suf -= 1

    out: list[str] = [xhtml_post.escape_literal_backslashes(content[:pre])]
    old_mid = old_content[pre : len(old_content) - suf]
    new_mid = content[pre : len(content) - suf]
    if "\\" in old_mid and "\\" in new_mid:
        matcher = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
        for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
            seg = new_mid[j1:j2]
            if tag == "equal" and "\\" in seg:
                seg = xhtml_post.escape_literal_backslashes(seg)
            out.append(seg)
    else:
        out.append(new_mid)
    out.append(xhtml_post.escape_literal_backslashes(content[len(content) - suf :]))
    return "".join(out)


def expand_escapes(text: str) -> str:
    """Turn the two-character sequences in ``PROSE_ESCAPE_MAP`` (``\\n``, ``\\t``) into real characters.

    Every write entry point runs this once, before importing.
    """
    for code, char in xhtml_post.PROSE_ESCAPE_MAP.items():
        text = text.replace("\\" + code, char)
    return text


def expand_prose_escapes(text: str) -> str:
    """``expand_escapes`` outside math, so TeX such as ``\\nu`` and ``\\tau`` keeps its backslash."""
    return "".join(
        expand_escapes(seg.text) if seg.kind == "html" else seg.source
        for seg in segment_html_with_mixed_math(text)
    )


def plain_paragraphs(content: str) -> list[str]:
    """Split plain-text content into paragraphs, collapsing 3+ newlines and dropping empty pieces."""
    collapsed = re.sub(r"\n{3,}", "\n\n", content)
    return [p for p in collapsed.split("\n\n") if p.strip()]


def _prepare_import_html(content: str) -> str:
    """Prepare HTML or plain-text content for import / summary walk.

    Normalizes complete character references (keeping < > & " ' escaped),
    expands escapes outside math, strips ruby, normalizes line breaks, escapes prose angle
    brackets, and strips boilerplate.
    """
    if not content:
        return ""

    content = normalize_character_references(content)
    content = expand_prose_escapes(content)
    content = html_ruby.strip_ruby(content)
    content = escape_prose_angle_brackets(normalize_linebreaks(content))
    if re.search(r"<!DOCTYPE\s+html|<html[\s>]", content, re.IGNORECASE):
        content = html_export.strip_html_boilerplate(content)
    return content


def _summarize_blocks(content: str) -> _BlockSummarizer | None:
    """Parse prepared HTML with _BlockSummarizer if markup with linebreaks is present."""
    prepared = _prepare_import_html(content)
    if not LINEBREAK_MARKUP_RE.search(prepared):
        return None
    parser = _BlockSummarizer()
    parser.feed(prepared)
    parser.close()
    return parser


def written_heading_texts(content: str) -> list[str]:
    """Whitespace-collapsed, untruncated heading texts in written HTML (h1-h6 or data-lo-style HeadingN)."""
    parser = _summarize_blocks(content)
    if parser is None:
        return []
    return [str(h["_full_text"]) for h in parser.headings]


def summarize_written_blocks(
    content: str, *, drop_heading_styles: Iterable[str] = ()
) -> dict[str, Any]:
    """Summarize paragraph slot count and outline headings from written HTML/text content.

    Walks the blocks matching StarWriter paragraph slot allocation and extracts headings
    either from data-lo-style (levels 1-10) or h1-h6 tags without data-lo-style.
    """
    if not content:
        return {"paragraph_count": 0, "headings": []}

    parser = _summarize_blocks(content)
    if parser is None:
        prepared = _prepare_import_html(content)
        paras = plain_paragraphs(prepared)
        return {"paragraph_count": len(paras), "headings": []}

    drop_set = frozenset(drop_heading_styles)
    headings = [
        {"level": h["level"], "text": h["text"]}
        for h in parser.headings
        if h["_slot"].style_token is None or h["_slot"].style_token not in drop_set
    ]
    return {"paragraph_count": len(parser.slots), "headings": headings}


class ExtractedBlockStyles(NamedTuple):
    """Per-top-level-block style and list attributes extracted and stripped before HTML import."""

    html: str
    styles: list[str | None]
    paras: list[str | None]
    skipped_para: list[str]
    list_styles: list[str | None]
    list_restarts: list[int | None]
    list_ids: list[str | None]
    list_levels: list[int | None]
    list_unnumbered: list[bool]
    in_list: list[bool]

    def block_has_attrs(self, idx: int) -> bool:
        """True when top-level block *idx* carries any paragraph or list ``data-lo-*`` attribute."""
        return bool(
            self.styles[idx]
            or self.paras[idx]
            or self.list_styles[idx]
            or self.list_restarts[idx] is not None
            or self.list_ids[idx]
            or self.list_levels[idx] is not None
            or self.list_unnumbered[idx]
        )

    def has_block_attrs(self) -> bool:
        """True when any top-level block carries a paragraph or list ``data-lo-*`` attribute."""
        return any(self.block_has_attrs(i) for i in range(len(self.styles)))

    def edge_indices(self, *, skip_first: bool = False, skip_last: bool = False) -> frozenset[int]:
        """Return the first/last block indices to mask when partial edges are skipped."""
        n = len(self.styles)
        if not n:
            return frozenset()
        indices: set[int] = set()
        if skip_first:
            indices.add(0)
        if skip_last:
            indices.add(n - 1)
        return frozenset(indices)

    def masked(self, indices: Iterable[int]) -> ExtractedBlockStyles:
        """Return a copy with paragraph and list attributes cleared at *indices*.

        Masked slots are partial edge blocks sharing a pre-existing host paragraph,
        so ``in_list`` is set to True to stop ``exit_list`` from stripping numbering
        from that host paragraph.
        """
        mask = frozenset(indices)
        if not mask or not self.styles:
            return self
        return self._replace(
            styles=[None if i in mask else v for i, v in enumerate(self.styles)],
            paras=[None if i in mask else v for i, v in enumerate(self.paras)],
            list_styles=[None if i in mask else v for i, v in enumerate(self.list_styles)],
            list_restarts=[None if i in mask else v for i, v in enumerate(self.list_restarts)],
            list_ids=[None if i in mask else v for i, v in enumerate(self.list_ids)],
            list_levels=[None if i in mask else v for i, v in enumerate(self.list_levels)],
            list_unnumbered=[False if i in mask else v for i, v in enumerate(self.list_unnumbered)],
            in_list=[True if i in mask else v for i, v in enumerate(self.in_list)],
        )


def extract_block_lo_styles(html: str, *, track_lists: bool = False) -> ExtractedBlockStyles:
    """Return extracted per-top-level-block style and list attributes with data-lo-* stripped.

    Drops empty blocks before a non-empty one (StarWriter import makes no paragraph
    for them) and reports their ``data-lo-para`` in ``skipped_para``.
    Short-circuits when *track_lists* is False and none of ``data-lo-style``,
    ``data-lo-para``, or ``data-lo-list*`` is present in the markup."""
    if not html or (
        not track_lists
        and "data-lo-style" not in html
        and "data-lo-para" not in html
        and "data-lo-list" not in html
    ):
        return ExtractedBlockStyles(html, [], [], [], [], [], [], [], [], [])
    ex = _BlockLoStyleExtractor()
    ex.feed(html)
    ex.close()
    # StarWriter import makes no paragraph for an empty block, so its slot would push every later
    # style one paragraph down. Trailing empty slots have nothing after them to push.
    last = max((i for i, r in enumerate(ex.records) if r.filled), default=-1)
    kept = [r for i, r in enumerate(ex.records) if r.filled or i > last]
    dropped = [r.para for i, r in enumerate(ex.records) if r.para and not r.filled and i <= last]
    return ExtractedBlockStyles(
        ex.result(),
        [r.style for r in kept],
        [r.para for r in kept],
        ex.skipped_para + dropped,
        [r.list_style for r in kept],
        [r.list_restart for r in kept],
        [r.list_id for r in kept],
        [r.list_level for r in kept],
        [r.list_unnumbered for r in kept],
        [r.in_list for r in kept],
    )


def first_block_keeps_layout(content: str, style: str, list_tag: str | None) -> bool:
    """True when *content*'s first block is new text for a paragraph already in paragraph style *style*.

    Inspects the first block tag found by ``BLOCK_MARKUP_RE.search`` (so a wrapper
    like ``<div><p>...</p></div>`` or prose before a heading is classed by that first
    tag). Returns True for text or ``<p>`` without ``data-lo-style``, a single-item
    list of the same kind, or a block naming *style* itself (its ``data-lo-style``
    token, or ``<h2>`` for ``Heading 2``). Any other first block (another style, a
    list, a table) brings its own layout.
    """
    match = BLOCK_MARKUP_RE.search(content)
    tag = match.group()[1:].lower() if match else "p"
    if tag == list_tag and len(_LIST_ITEM_RE.findall(content)) == 1:
        tag = "p"
    styles = extract_block_lo_styles(content).styles
    token = styles[0] if styles else None
    if token is None and re.fullmatch("h[1-6]", tag):
        token = f"Heading{tag[1]}"
    if token is None:
        return tag == "p"
    return token in (style, xhtml_post.compact_lo_style_name(style))


class StyleTokenMiss(NamedTuple):
    """One unresolved ``data-lo-style`` or ``data-lo-list`` token recorded during block style apply."""

    attr: Literal["data-lo-style", "data-lo-list"]
    token: str
    code: Literal["STYLE_NOT_FOUND", "AMBIGUOUS_NAME"]
    # Close names (STYLE_NOT_FOUND) or the styles an ambiguous compact token matches.
    names: tuple[str, ...]


def resolve_paragraph_style_token(
    fam: Any,
    token: str,
    element_names: list[str] | tuple[str, ...],
) -> tuple[str, StyleTokenMiss | None]:
    """Resolve an agent-facing ``data-lo-style`` token to a real UNO ParaStyleName.

    Returns ``(resolved_name, miss)``. ``miss`` is None when the token matched (or when
    *fam* is None), or a ``StyleTokenMiss`` describing an ambiguous or unknown token that
    fell back to ``Standard``.

    Resolution order:
    1. Exact match in *element_names*: wins before compact matching so a colliding pair
       (e.g. ``Heading 1`` and literal ``Heading1``) both round-trip, since the read path
       emits exact names whenever a compact form is not unique.
    2. Unique space-free compact match (``Heading1`` -> ``Heading 1``). Multiple compact
       matches with no exact match (e.g. ``AB`` for ``A B`` and ``A  B``) are ambiguous
       and fail safe to ``Standard`` with an ``AMBIGUOUS_NAME`` miss.
    3. Case-insensitive exact match, else ``Standard`` with a ``STYLE_NOT_FOUND`` miss.
    """
    if token in element_names:
        return token, None
    # dict.fromkeys keeps first-seen order and drops duplicates.
    candidates: list[str] = list(
        dict.fromkeys(
            n for n in element_names
            if xhtml_post.compact_lo_style_name(n) == token
        )
    )
    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return "Standard", StyleTokenMiss("data-lo-style", token, "AMBIGUOUS_NAME", tuple(candidates))
    lower = token.lower()
    resolved = token
    for name in element_names:
        if name.lower() == lower:
            resolved = name
            break
    if fam is None or uno_read(lambda: fam.hasByName(resolved), False):
        return resolved, None
    return "Standard", StyleTokenMiss(
        "data-lo-style", token, "STYLE_NOT_FOUND", tuple(similar_names(token, list(element_names)))
    )


def unapplied_para_names_for_content(content: str) -> list[str]:
    """Collect all data-lo-para property names declared in *content* (none applied).

    Used for inline inserts, which never apply paragraph formatting (inline
    before/after and an inline caret insert).
    """
    if "data-lo-para" not in content:
        return []
    extracted = extract_block_lo_styles(content)
    return declared_para_names(extracted.paras, extracted.skipped_para)


MATH_IMPORT_FAILED = "MATH_IMPORT_FAILED"
# Set as ``error`` on math_objects entries whose placeholder was not found after import,
# so nothing stands for them in the document.
MATH_POSITION_LOST = "formula position lost in the HTML import"
LINK_TARGET_NOT_FOUND = "LINK_TARGET_NOT_FOUND"

StyleSkipCode = Literal["STYLE_IGNORED_PARTIAL_MATCH"]
FormattingOutcome = Literal["kept", "flattened", "remapped", "reset", "unchanged"]

FORMATTING_KEPT: FormattingOutcome = "kept"  # new text has the old runs' formatting
FORMATTING_FLATTENED: FormattingOutcome = "flattened"  # recorded whole-range replace over several runs: one run's look after Accept
FORMATTING_REMAPPED: FormattingOutcome = "remapped"  # untracked whole-range replace over several runs: run boundaries stay at old offsets
FORMATTING_RESET: FormattingOutcome = "reset"  # SwXCell::setString cleared a number/formula cell to plain text, flattening inline runs
FORMATTING_UNCHANGED: FormattingOutcome = "unchanged"  # visible text already matched; nothing was written
# Shared warnings when a replace could not preserve character run formatting.
FLATTENED_WARNING: str = (
    " It was recorded as one tracked replacement, so the new text has the formatting of one"
    " part of the old text; bold, italic or links on the rest of it are gone after Accept."
)
REMAPPED_WARNING: str = (
    " The replacement rewrote most of a multi-run text with Track Changes off, so character"
    " formatting boundaries stayed at their old positions and may have shifted onto different words."
)
CELL_RESET_WARNING: str = (
    " The cell held a number or formula and was reset to plain text, which flattens inline"
    " character formatting in the cell."
)
_FORMATTING_LOSS_WARNINGS: dict[FormattingOutcome, str] = {
    FORMATTING_FLATTENED: FLATTENED_WARNING,
    FORMATTING_REMAPPED: REMAPPED_WARNING,
    FORMATTING_RESET: CELL_RESET_WARNING,
}


def raise_if_formatting_remapped(
    outcome: FormattingOutcome,
    *,
    subject: str,
    tool_name: str,
    keep_hint: str,
) -> None:
    """Raise ``RICH_CONTENT_NOT_SUPPORTED`` when an untracked whole-range replace remapped runs.

    Call inside the edit's undo group so raising rolls back the write untouched. This is the
    only refusal path for ``FORMATTING_REMAPPED``; every writer that allows a remapped or
    flattened edit reports it through ``apply_formatting_outcome``.
    """
    if outcome == FORMATTING_REMAPPED:
        raise ToolExecutionError(
            f"Cannot rewrite {subject} with {tool_name}: the new text changes most of it, "
            "and parts of it are formatted differently (for example an italic case name), "
            "so with Track Changes off that formatting would land on the wrong words. "
            f"Nothing was changed. {keep_hint} or edit part of it with apply_content "
            "target='search' and old_content.",
            code="RICH_CONTENT_NOT_SUPPORTED",
        )


def apply_formatting_outcome(
    result: dict[str, Any],
    outcome: FormattingOutcome,
    *,
    claim_preserved: bool = False,
) -> dict[str, Any]:
    """Single owner of FormattingOutcome reporting across plain-text writers.

    - ``flattened``, ``remapped``, ``reset``: appends the matching warning to
      ``result["message"]`` when present, otherwise via ``append_warnings``.
    - ``kept``: appends ``" (formatting preserved)"`` to ``result["message"]`` when
      *claim_preserved* is True.
    """
    if result.get("status") != "ok":
        return result
    warning = _FORMATTING_LOSS_WARNINGS.get(outcome)
    if warning is not None:
        if "message" in result:
            result["message"] = result["message"] + warning
        else:
            append_warnings(result, [warning.strip()])
    elif outcome == FORMATTING_KEPT and claim_preserved and "message" in result:
        result["message"] = result["message"] + " (formatting preserved)"
    return result


@dataclass
class WriteReport:
    """What one HTML write could not apply, reported on the tool result as ``warnings``.

    Every write function in ``html_import`` returns one. ``unapplied_para`` holds the
    data-lo-para property names that were not applied. ``style_skips`` holds one code per
    write whose data-lo-style (and data-lo-para) was skipped because the replaced range was
    not whole paragraphs. ``style_tokens`` and ``list_style_tokens`` are the distinct
    non-empty ``data-lo-style`` and ``data-lo-list`` tokens in the content, each in
    first-seen order; a skip with neither still explains the ``data-lo-para`` skip but
    emits no ``STYLE_IGNORED_PARTIAL_MATCH``. ``style_misses`` holds unknown or ambiguous
    ``data-lo-style`` and unknown ``data-lo-list`` tokens that were not applied.
    ``math`` is one entry per formula conversion attempt.
    ``snapped_to_paragraph`` is True when a collapsed-caret insert moved to after the caret's
    paragraph because the content was block-level. ``added_content`` is internal (not
    reported): False when the import added nothing (e.g. ``<p></p>``), so
    ``_replace_whole_paragraphs`` keeps the emptied paragraph. ``links_retargeted`` counts
    outline hyperlinks updated after a heading rename, and ``stale_links`` maps
    each ``|outline`` URL still naming an old title to its reason. ``tables_added``
    is internal (not reported): tables the import added, or None when not measured.
    ``formatting`` says how a plain replace treated character formatting: ``kept``,
    ``flattened`` (a recorded whole-range replace over several runs gave the new text one
    run's look), ``remapped`` (an untracked whole-range replace over several runs kept
    run boundaries at their old offsets), ``reset`` (``SwXCell::setString`` cleared a
    number/formula cell to plain text, flattening inline runs), or ``unchanged`` (visible
    text already matched and nothing was written); ``apply_formatting_outcome`` appends
    "(formatting preserved)" for ``kept`` and the matching loss warning for ``flattened``,
    ``remapped``, and ``reset``. all_matches merges one report per match with ``extend``.
    """

    unapplied_para: list[str] = field(default_factory=list)
    style_skips: list[StyleSkipCode] = field(default_factory=list)
    style_tokens: list[str] = field(default_factory=list)
    list_style_tokens: list[str] = field(default_factory=list)
    style_misses: list[StyleTokenMiss] = field(default_factory=list)
    math: list[dict[str, Any]] = field(default_factory=list)
    snapped_to_paragraph: bool = False
    added_content: bool = True
    links_retargeted: int = 0
    stale_links: dict[str, StaleReason] = field(default_factory=dict)
    duplicate_bookmarks: list[str] = field(default_factory=list)
    unplaced_bookmarks: list[str] = field(default_factory=list)
    tables_added: int | None = None
    formatting: FormattingOutcome = FORMATTING_KEPT

    def note_formatting(self, outcome: FormattingOutcome) -> None:
        """Record the strongest formatting outcome: loss (flattened/remapped/reset) > kept > unchanged."""
        if outcome == FORMATTING_UNCHANGED:
            return
        if self.formatting == FORMATTING_UNCHANGED or (
            self.formatting == FORMATTING_KEPT and outcome in _FORMATTING_LOSS_WARNINGS
        ):
            self.formatting = outcome

    def extend(self, other: WriteReport) -> None:
        self.unapplied_para.extend(other.unapplied_para)
        self.style_skips.extend(other.style_skips)
        self.style_tokens = list(dict.fromkeys(self.style_tokens + other.style_tokens))
        self.list_style_tokens = list(dict.fromkeys(self.list_style_tokens + other.list_style_tokens))
        self.style_misses.extend(other.style_misses)
        self.math.extend(other.math)
        self.duplicate_bookmarks = list(dict.fromkeys(self.duplicate_bookmarks + other.duplicate_bookmarks))
        self.unplaced_bookmarks = list(dict.fromkeys(self.unplaced_bookmarks + other.unplaced_bookmarks))
        self.snapped_to_paragraph = self.snapped_to_paragraph or other.snapped_to_paragraph
        self.note_formatting(other.formatting)


def attach_write_report(
    result: dict[str, Any],
    report: WriteReport,
    *,
    total_matches: int = 1,
    suggest_style_fix: Callable[[str, int], SuggestedCall | None] | None = None,
) -> dict[str, Any]:
    """Turn one WriteReport into warnings (and math_objects) on a successful edit result.

    Every write tool that takes formatted HTML reports through here, so the model sees one
    message shape. Order: STYLE_IGNORED_* (emitted when ``style_skips`` has ``style_tokens``
    or ``list_style_tokens``, and also appended to message), PARA_* (deduped names,
    reason from the first style skip), STYLE_NOT_FOUND / AMBIGUOUS_NAME (deduped style or
    list token misses), then math_objects + MATH_IMPORT_FAILED.
    suggest_style_fix(token, total_matches) is called only for a partial-match skip with
    exactly one data-lo-style token.

    math_objects is only published when the edit succeeded (``status == "ok"``) and attempted
    at least one formula conversion. Empty attempts or error results are returned unchanged
    because a failed or rolled-back edit left none of these objects in the document. ``ok``
    means a Math object was inserted into the document, not accepted in review; the review
    outcome is reported separately under ``review``. If any formula was not converted or
    not placed, a ``MATH_IMPORT_FAILED`` diagnostic is added to ``warnings`` while
    preserving the overall ``ok`` status, so review workflows and surrounding edit metadata
    (counts, edited context) remain intact.
    """
    if result.get("status") != "ok":
        return result

    diags: list[Diagnostic] = []

    if report.style_skips and (report.style_tokens or report.list_style_tokens):
        style_tokens = report.style_tokens
        list_tokens = report.list_style_tokens
        token = style_tokens[0] if len(style_tokens) == 1 else None
        subject_parts = [
            f"{attr}='{tokens[0]}'" if len(tokens) == 1 else attr
            for attr, tokens in (("data-lo-style", style_tokens), ("data-lo-list", list_tokens))
            if tokens
        ]
        subject = " and ".join(subject_parts)
        verb = "were" if len(subject_parts) > 1 else "was"

        partial_count = len(report.style_skips)
        scope_clause = (
            f" to {partial_count} of {total_matches} matches because they do not cover whole paragraphs"
            if total_matches > 1
            else " because the replaced range does not cover a whole paragraph"
        )
        if style_tokens:
            remedy = (
                "apply_style restyles the whole paragraph containing the match. "
                "Restyle with apply_style(target='search', old_content=...)."
            )
        else:
            remedy = (
                "Set it with style_format_text("
                "target='search', old_content=..., properties={'NumberingStyleName': ...})."
            )
        msg = (
            f"{subject} {verb} not applied{scope_clause}; "
            "applying it would restyle neighboring text in the host paragraph. "
            f"{remedy}"
        )
        partial_diag: Diagnostic = {
            "code": "STYLE_IGNORED_PARTIAL_MATCH",
            "message": msg,
            "matches_skipped": partial_count,
            "matches_total": total_matches,
        }
        if token is not None and suggest_style_fix is not None:
            suggested = suggest_style_fix(token, total_matches)
            if suggested is not None:
                partial_diag["suggested_call"] = suggested
        diags.append(partial_diag)
        existing_message = result.get("message") or ""
        result["message"] = f"{existing_message} {msg}" if existing_message else msg

    if report.unapplied_para:
        deduped = list(dict.fromkeys(report.unapplied_para))
        skip_reason = report.style_skips[0] if report.style_skips else None
        if skip_reason == "STYLE_IGNORED_PARTIAL_MATCH":
            para_code = "PARA_IGNORED_PARTIAL_MATCH"
            para_suffix = " because the replaced range does not cover a whole paragraph"
        else:
            para_code = "PARA_PROPERTY_UNSUPPORTED"
            para_suffix = ""

        for name in deduped:
            diags.append({
                "code": para_code,
                "message": f"data-lo-para property '{name}' was not applied{para_suffix}",
            })

    for miss in dict.fromkeys(report.style_misses):
        if miss.code == "AMBIGUOUS_NAME":
            quoted = ", ".join(f"'{n}'" for n in miss.names)
            msg = (
                f"{miss.attr}='{miss.token}' matches several paragraph styles ({quoted}), "
                "so it was not applied and the paragraph has 'Standard'. Use the exact style name."
            )
        else:
            if miss.attr == "data-lo-style":
                msg = (
                    f"No paragraph style is named data-lo-style='{miss.token}', "
                    "so it was not applied and the paragraph has 'Standard'."
                )
            else:
                msg = f"No numbering style is named data-lo-list='{miss.token}', so it was not applied."
            if miss.names:
                close = ", ".join(f"'{n}'" for n in miss.names)
                msg = f"{msg} Close names: {close}."
        diags.append({"code": miss.code, "message": msg})

    if report.math:
        # Math objects are published only on successful edits (status == "ok"); a failed
        # or rolled-back edit left none of these objects in the document. MATH_IMPORT_FAILED
        # remains a warning so review workflows and surrounding edit metadata stay intact.
        result["math_objects"] = list(report.math)
        failed = [m for m in report.math if not m.get("ok")]
        if failed:
            total = len(report.math)
            lost = [m for m in failed if m.get("error") == MATH_POSITION_LOST]
            marked = [m for m in failed if m.get("error") != MATH_POSITION_LOST]
            parts: list[str] = []
            if marked:
                listing = "; ".join(
                    f"{m.get('snippet', '')}: {m.get('error') or 'conversion failed'}"
                    for m in marked
                )
                parts.append(
                    f"{len(marked)} of {total} formula(s) could not be converted to a Math object and stand in the "
                    f"document as literal '[Math import failed] <formula>' text: {listing}. "
                    "Correct the formula and replace that literal text with target='search'."
                )
            if lost:
                listing = "; ".join(m.get("snippet", "") for m in lost)
                parts.append(
                    f"{len(lost)} of {total} formula(s) were not inserted because their position was lost in the "
                    f"HTML import: {listing}. Insert each one again where it belongs."
                )
            diags.append({"code": MATH_IMPORT_FAILED, "message": "The content was written, but " + " ".join(parts)})

    if report.links_retargeted:
        result["links_retargeted"] = report.links_retargeted
    for url, reason in report.stale_links.items():
        cause = (
            "they hold a field, which cannot be rewritten as a tracked change."
            if reason == "field"
            else "the edit removed that heading, or changed headings in a way that does not show which one replaces it. "
            "Point them at the right heading or remove them."
        )
        diags.append({
            "code": "LINK_TARGET_STALE",
            "link_target": url,
            "message": f'Links to "{url}" still use the old heading title: {cause}',
        })

    if report.duplicate_bookmarks:
        deduped_bms = list(dict.fromkeys(report.duplicate_bookmarks))
        names = ", ".join(repr(n) for n in deduped_bms)
        diags.append({
            "code": "BOOKMARK_DUPLICATE_IGNORED",
            "message": (
                f"Ignored bookmark id(s) {names} because they already exist elsewhere in the document "
                "or repeat an id used earlier in this write "
                "(otherwise LibreOffice would create 'Copy 1' duplicate bookmarks)."
            ),
        })

    if report.unplaced_bookmarks:
        deduped_lost = list(dict.fromkeys(report.unplaced_bookmarks))
        names = ", ".join(repr(n) for n in deduped_lost)
        diags.append({
            "code": "BOOKMARK_RANGE_LOST",
            "message": (
                f"Could not place range bookmark(s) {names} after HTML import "
                "(start or end marker was missing or crossed text boundaries)."
            ),
        })

    return append_warnings(result, diags)


_HREF_FRAGMENT_RE = re.compile(r'(<a\b[^>]*?\bhref=)(["\'])#([^"\']*)\2', re.IGNORECASE)
_ID_NAME_RE = re.compile(r'(?<![-\w])(?:id|name)=(["\'])(.*?)\1', re.IGNORECASE)


def has_bare_fragment_links(content: str) -> bool:
    """Return True if content contains an anchor tag with a bare fragment href."""
    if not content or "#" not in content or "href" not in content.lower():
        return False
    for m in _HREF_FRAGMENT_RE.finditer(content):
        frag = m.group(3)
        if frag and "|" not in frag:
            return True
    return False


def _compile_heading_id_pattern(heading: str) -> re.Pattern[str]:
    # Exported heading anchors use "a_<label>_<title>" where <label> folds non-ASCII-alnum
    # characters to "_": empty ("a__Title"), alphanumeric-starting ("a_A__Title",
    # "a_Article_II__Title"), or punctuation-wrapped ("a__a__Title" for "(a)",
    # "a___1__Title" for "§ 1."). A leading "_" requires a closing "_" before the separator
    # so an unnumbered heading like "a__2024_Review" does not match "Review".
    return re.compile(
        r"a_(?:[A-Za-z0-9]+(?:_+[A-Za-z0-9]+)*_*|_+[A-Za-z0-9]+(?:_+[A-Za-z0-9]+)*_+)?_"
        + xhtml_post.heading_id_pattern(heading)
    )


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
_EMPTY_PARA_FILLER_RE = re.compile(
    r"(<(p|h[1-6]|li)\b[^>]*>)\xa0(</\2>)",
    re.IGNORECASE,
)


def empty_paragraph_token(nonce: str) -> str:
    """Return the per-import placeholder token that html_import deletes after import (empty-paragraph fillers and held line breaks)."""
    return f"[[WA-EMPTY:{nonce}]]"


def mark_empty_paragraphs(html: str, nonce: str) -> tuple[str, bool]:
    """Replace lone U+00A0 empty-block fillers with a token; return (html, any_marked)."""
    if "\xa0" not in html:
        return html, False
    token = empty_paragraph_token(nonce)
    marked, count = _EMPTY_PARA_FILLER_RE.subn(lambda m: m.group(1) + token + m.group(3), html)
    return marked, count > 0


# StarWriter's HTML parser collapses literal U+0009 tabs in normal text to ASCII spaces.
# Inline tab runs not adjacent to line breaks (which are HTML source indentation) are
# held by a placeholder token during import and restored as real '\t' afterwards.
_INLINE_TAB_RE = re.compile(r"(?<![\r\n\t])\t+(?![\r\n\t])")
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
            replaced, count = _INLINE_TAB_RE.subn(lambda m: self._token * len(m.group(0)), data)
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
    """One range bookmark to recreate from ``[[WA-BM:<nonce>:S/E:<idx>]]`` after import."""

    idx: int
    name: str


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
        if name in self._struck and (self._is_existing is None or self._is_existing(name)):
            return "struck"
        if name in self.claimed or (self._is_existing is not None and self._is_existing(name)):
            return "duplicate"
        return None

    def _open_range(self, name: str) -> str:
        idx = len(self.ranges)
        self.ranges.append(BookmarkRangeTarget(idx, name))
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
                and drop_kind is None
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
            if drop_kind is not None:
                if drop_kind == "duplicate":
                    self._record_duplicate(bm_id)
                return
            if bm_id and self._remaining_ends.get(bm_id, 0) > 0:
                self._out.append(self._open_range(bm_id))
                return
        self._out.append(self._strip_colliding_attrs(t, raw, attrs))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._pending_anchor is not None:
            _raw, _attrs, bm_id, drop_kind, is_range = self._pending_anchor
            self._pending_anchor = None
            if drop_kind is not None:
                if drop_kind == "duplicate":
                    self._record_duplicate(bm_id)
                return
            if is_range:
                self._out.append(self._open_range(bm_id))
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

    Names in *struck_bookmarks* (Track Changes on) are stripped silently only while that bookmark
    still exists on the struck old text, so LibreOffice does not mint ``… Copy 1`` without warning
    that they exist elsewhere, while a bookmark removed with the agent's own pending insertion
    can be re-imported. Plain, inline, and block recorded replaces then extend each surviving
    overlapping range bookmark over the inserted text (``html_import._extend_bookmarks_over_insert``)
    so Accept All keeps cross-references working.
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


_LINK_TARGET_ADVICE = (
    'Use the exact heading text, href="#Heading text|outline", or give the target element '
    "an id and link to that."
)
_MAX_CLOSEST_HEADING_SUGGESTIONS = 10


def resolve_heading_links(
    content: str,
    document_headings: Iterable[str],
    *,
    is_bookmark: Callable[[str], bool],
) -> tuple[str, list[Diagnostic]]:
    """Rewrite bare href="#Heading" anchors to href="#Heading|outline" when the fragment
    matches a heading (exact, unique case-insensitive, or unique export anchor id ``a__…``);
    return the rewritten HTML and one LINK_TARGET_NOT_FOUND warning per distinct fragment
    that matches no heading, no id/name in *content*, and no existing bookmark, or matches
    several headings.
    """
    if not has_bare_fragment_links(content):
        return content, []

    # Targets matching an element id or anchor name within written HTML are preserved so
    # bookmark-based jumps succeed natively (sw/source/filter/html/htmlgrin.cxx:1370 InsertBookmark).
    id_names: set[str] = {
        " ".join(unquote(html_mod.unescape(m.group(2))).split())
        for m in _ID_NAME_RE.finditer(content)
    }

    # Collect normalized heading texts from written content and document headings.
    heading_set: set[str] = {
        " ".join(h.split())
        for h in written_heading_texts(content)
    }
    heading_set.update(
        " ".join(h.split())
        for h in document_headings
    )
    heading_set.discard("")

    diagnostics: list[Diagnostic] = []
    seen_missing: set[str] = set()
    closest_lookups = 0
    match_cache: dict[str, tuple[str | None, list[str]]] = {}
    sorted_headings: list[str] | None = None
    heading_patterns: list[tuple[str, re.Pattern[str]]] | None = None

    def _get_sorted_headings() -> list[str]:
        nonlocal sorted_headings
        if sorted_headings is None:
            sorted_headings = sorted(heading_set)
        return sorted_headings

    def _match_heading(name: str) -> tuple[str | None, list[str]]:
        """Resolve *name* in three tiers: exact, unique case-insensitive, and unique a__ id.

        Writer's own ``SwDoc::GotoOutline`` requires the exact heading text, so the
        rewrite uses the matched heading's real text. Results are cached per distinct
        *name* and each heading's export-anchor regex is compiled at most once per call
        so large documents with many links do not thrash Python's regex cache.
        """
        nonlocal heading_patterns
        cached = match_cache.get(name)
        if cached is not None:
            return cached

        if name in heading_set:
            result: tuple[str | None, list[str]] = (name, [])
            match_cache[name] = result
            return result

        folded = name.casefold()
        case_matches = sorted(h for h in heading_set if h.casefold() == folded)
        if case_matches:
            result = (case_matches[0], []) if len(case_matches) == 1 else (None, case_matches)
            match_cache[name] = result
            return result

        if name.startswith("a_"):
            if heading_patterns is None:
                heading_patterns = [
                    (h, _compile_heading_id_pattern(h))
                    for h in _get_sorted_headings()
                ]
            id_matches = [h for h, pat in heading_patterns if pat.fullmatch(name) is not None]
            if id_matches:
                # heading_id_pattern matches one id character per heading character, so the
                # longest heading is the reading with the shortest inferred label; this keeps
                # ids from swallowing leading title words into the label.
                longest = max(len(h) for h in id_matches)
                id_matches = [h for h in id_matches if len(h) == longest]
                result = (id_matches[0], []) if len(id_matches) == 1 else (None, id_matches)
                match_cache[name] = result
                return result

        result = (None, [])
        match_cache[name] = result
        return result

    # Writer resolves hyperlinks in SwView::JumpToSwMark (sw/source/uibase/uiview/view2.cxx).
    # Without a '|suffix', it only checks bookmarks and anchor names; bare '#Heading' links fail
    # to navigate. Adding '|outline' directs navigation to SwDoc::GotoOutline
    # (sw/source/core/doc/docnum.cxx), matching headings by outline text.
    def _replace_link(m: re.Match[str]) -> str:
        nonlocal closest_lookups
        prefix = m.group(1)
        quote = m.group(2)
        frag = m.group(3)

        if not frag or "|" in frag:
            return m.group(0)

        name = " ".join(unquote(html_mod.unescape(frag)).split())
        if not name or name in id_names or is_bookmark(name):
            return m.group(0)

        target, ambiguous = _match_heading(name)
        if target is not None:
            escaped = html_mod.escape(target, quote=True)
            return f"{prefix}{quote}#{escaped}|outline{quote}"

        if name not in seen_missing:
            seen_missing.add(name)
            if ambiguous:
                candidates = ", ".join(f'"{h}"' for h in ambiguous)
                msg = (
                    f'Link target "#{name}" matches several headings: {candidates}. '
                    f"{_LINK_TARGET_ADVICE}"
                )
            else:
                closest: list[str] = []
                if closest_lookups < _MAX_CLOSEST_HEADING_SUGGESTIONS:
                    closest_lookups += 1
                    closest = similar_names(name, _get_sorted_headings())
                closest_suffix = (
                    " Closest headings: " + ", ".join(f'"{h}"' for h in closest) + "."
                    if closest
                    else ""
                )
                msg = (
                    f'Link target "#{name}" matches no heading or bookmark and will not jump anywhere. '
                    f"{_LINK_TARGET_ADVICE}{closest_suffix}"
                )
            diagnostics.append({
                "code": LINK_TARGET_NOT_FOUND,
                "link_target": f"#{name}",
                "message": msg,
            })
        return m.group(0)

    rewritten = _HREF_FRAGMENT_RE.sub(_replace_link, content)
    return rewritten, diagnostics


def declared_para_names(*css_lists: Iterable[str | None]) -> list[str]:
    """Return every property name declared across lists of data-lo-para strings, in order.

    Used whenever a whole set of declarations is reported as not applied: blocks the
    cursor walk never reached, targets that do not apply paragraph formatting, or a build
    without the styles module. ``None`` entries (blocks without the attribute) are skipped.
    """
    return [name for css_list in css_lists for css in css_list if css for name in _declaration_names(css)]


_EXIT_LIST_HEADING_PARA_PROPS = (
    "ParaAdjust",
    "ParaBottomMargin",
    "ParaFirstLineIndent",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaTopMargin",
)


def _para_has_run_background(para_obj: Any) -> bool:
    """True when any text portion in *para_obj* carries its own background or highlight color."""
    try:
        portions = para_obj.createEnumeration()
    except Exception as exc:
        reraise_if_disposed(exc)
        return False
    para_bg, para_hl = uno_read(
        lambda: para_obj.getPropertyValues(("CharBackColor", "CharHighlight")),
        (-1, -1),
    )
    # Ignore a color inherited from the named paragraph style so style backgrounds do not
    # suppress paragraph highlight, while keeping DIRECT_VALUE on the node (e.g. a span promoted
    # to the node by StarWriter) treated as a run background.
    style_bg = (
        para_bg
        if isinstance(para_bg, int)
        and para_bg >= 0
        and uno_read(lambda: para_obj.getPropertyState("CharBackColor").value, "") != "DIRECT_VALUE"
        else -1
    )
    style_hl = (
        para_hl
        if isinstance(para_hl, int)
        and para_hl >= 0
        and uno_read(lambda: para_obj.getPropertyState("CharHighlight").value, "") != "DIRECT_VALUE"
        else -1
    )
    for portion in iter_elements(portions):
        if uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") != "Text":
            continue
        bg, hl = uno_read(
            lambda: portion.getPropertyValues(("CharBackColor", "CharHighlight")),
            (-1, -1),
        )
        if (isinstance(bg, int) and bg >= 0 and bg != style_bg) or (
            isinstance(hl, int) and hl >= 0 and hl != style_hl
        ):
            return True
    return False


def _apply_para_props(para_obj: Any, mapped: dict[str, tuple[str, Any]]) -> list[str]:
    """Apply parsed UNO paragraph properties to one Writer paragraph (``SwXParagraph``).

    Everything is set on the paragraph element, not on a text cursor: the paragraph is the
    only object that exposes the drawing-fill properties a background needs (see
    ``set_paragraph_background``), and it accepts ParaAdjust and the margins just as well.
    ``highlight`` and ``char-background`` are skipped when any run already carries its own
    background or highlight color so inner highlighted spans are never flattened.
    Returns the CSS property names that failed to apply.
    """
    failed: list[str] = []
    has_run_bg: bool | None = None
    for css_name, (uno_prop, val) in mapped.items():
        if css_name in ("highlight", "char-background"):
            if has_run_bg is None:
                has_run_bg = _para_has_run_background(para_obj)
            if has_run_bg:
                failed.append(css_name)
                continue
        try:
            if css_name == "background-color":
                set_paragraph_background(para_obj, val)
            else:
                para_obj.setPropertyValue(uno_prop, val)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("data-lo-para: failed to set %s (%s)", uno_prop, css_name, exc_info=True)
            failed.append(css_name)
    return failed


def collect_auto_list_rules(
    model: Any,
    text_obj: Any,
    html: str,
    *,
    extracted: ExtractedBlockStyles | None = None,
) -> dict[str, str]:
    """Map ``ListId -> NumberingStyleName`` for existing automatic-style lists in *text_obj*.

    Snapshot before a write clears paragraphs when *html* carries an automatic-list
    ``data-lo-list-id`` (a block with ``data-lo-list-id`` and no ``data-lo-list``).
    LibreOffice keeps each automatic ``SwNumRule`` in ``SwDoc`` even after paragraphs are
    removed, and ``SwNumRuleItem::PutValue`` (``sw/source/core/para/paratr.cxx:211``)
    accepts its internal name, so re-applying ``("ListId", "NumberingStyleName")`` rejoins
    the existing automatic list and keeps its formatting without creating a named style.
    """
    if not html or "data-lo-list-id" not in html:
        return {}
    if extracted is None:
        extracted = extract_block_lo_styles(html)
    if not any(lid and not ls for lid, ls in zip(extracted.list_ids, extracted.list_styles)):
        return {}
    named_styles = html_export.named_list_styles(model)
    rules: dict[str, str] = {}
    try:
        enum = text_obj.createEnumeration()
    except Exception as exc:
        reraise_if_disposed(exc)
        return {}
    for el in iter_elements(enum):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        num_style, list_id = uno_read(
            lambda: el.getPropertyValues(("NumberingStyleName", "ListId")),
            ("", ""),
        )
        if (
            not is_list_rule(num_style)
            or not isinstance(list_id, str)
            or not list_id
            or list_id in rules
        ):
            continue
        if num_style not in named_styles:
            rules[list_id] = num_style
    return rules


def apply_block_lo_styles(
    model: Any,
    text_obj: Any,
    start: Any,
    styles: list[str | None],
    end: Any = None,
    paras: list[str | None] | None = None,
    list_styles: list[str | None] | None = None,
    list_restarts: list[int | None] | None = None,
    list_ids: list[str | None] | None = None,
    list_levels: list[int | None] | None = None,
    list_unnumbered: list[bool] | None = None,
    in_list: list[bool] | None = None,
    auto_list_rules: dict[str, str] | None = None,
    exit_list: bool = False,
    misses_out: list[StyleTokenMiss] | None = None,
) -> list[str]:
    """Apply each block's data-lo-style, data-lo-list*, and data-lo-para to the inserted paragraphs.

    Forward cursor walk from the insertion point avoids scanning the whole document.
    Compact tokens (``Heading1``) are resolved to UNO names; unknown or ambiguous styles
    fall back to 'Standard' and are appended to *misses_out* when provided. Named list
    styles (``data-lo-list``) are restored after the paragraph style when present in
    ``NumberingStyles`` (missing ones are appended to *misses_out*); when ``data-lo-list-id``
    is present, ``ListId`` and ``NumberingStyleName`` are set together so the item stays in
    that list (or starts a new list with that id when unknown). Automatic-style list items
    carry ``data-lo-list-id`` without ``data-lo-list`` and resolve back to their existing
    internal numbering rule via *auto_list_rules* without creating a named style.
    ``data-lo-list-level`` sets ``NumberingLevel`` (0..9), ``data-lo-list-restart`` sets
    ``ParaIsNumberingRestart`` (and ``NumberingStartValue`` when > 1, or for any restart on an automatic list), and
    ``data-lo-list-unnumbered`` sets ``NumberingIsNumber=False``. When *exit_list* is True,
    inserted paragraphs whose source block is not inside a list clear direct numbering
    inherited from a preceding list paragraph so style-linked and ``Outline`` chapter
    numbering remain intact.
    Para* properties are applied after the paragraph style so style application does not
    overwrite them. Returns CSS property names that could not be applied.
    """
    # LibrePy ships this module without styles.py (scripts/librepy_bundle_paths.py), so the
    # import fails there and no paragraph formatting is applied; every declaration is then
    # reported as not applied. test_librepy_shipped_function_level_imports_are_safe checks
    # that this import stays guarded.
    try:
        from .styles import apply_paragraph_style_preserving_direct_char
    except ImportError:
        return declared_para_names(paras or [])

    fam = uno_read(lambda: model.getStyleFamilies().getByName("ParagraphStyles"), None)
    element_names: list[str] = uno_read(lambda: list(fam.getElementNames()), []) if fam is not None else []
    slot_count = len(styles)
    para_list = paras if paras is not None else [None] * slot_count
    list_style_list = list_styles if list_styles is not None else [None] * slot_count
    list_restart_list = list_restarts if list_restarts is not None else [None] * slot_count
    list_id_list = list_ids if list_ids is not None else [None] * slot_count
    list_level_list = list_levels if list_levels is not None else [None] * slot_count
    list_unnumbered_list = list_unnumbered if list_unnumbered is not None else [False] * slot_count
    in_list_list = in_list if in_list is not None else [False] * slot_count
    num_fam = (
        uno_read(lambda: model.getStyleFamilies().getByName("NumberingStyles"), None)
        if any(list_style_list)
        else None
    )
    auto_rules: dict[str, str] = dict(auto_list_rules) if auto_list_rules else {}
    num_names: list[str] | None = None
    failed: list[str] = []

    try:
        start_range = start.getStart()
        walk_cur = text_obj.createTextCursorByRange(start_range)
        walk_cur.gotoStartOfParagraph(False)
    except Exception as exc:
        reraise_if_disposed(exc)
        return declared_para_names(para_list)

    style_cache: dict[Any, Any] = {}
    reached_count = 0
    # When exit_list is active and a parked end cursor bounds the import, walk every
    # inserted paragraph up to *end* (covering plain-text inserts with no slots as well
    # as blocks that StarWriter split into extra paragraphs).
    step_limit: int | None = None if (exit_list and end is not None) else slot_count
    idx = 0

    # Style newly inserted paragraphs with recording off: setting direct Char*
    # (such as CharHighlight/CharBackColor) while RecordChanges is on triggers
    # DocumentRedlineManager::PreAppendFormatRedline (sw/source/core/doc/DocumentRedlineManager.cxx)
    # to stack a Format redline on top of an Insert redline that begins at the
    # preceding paragraph break, and lcl_RejectRedline drops only the Format
    # layer without deleting the inserted text. Only agent-inserted paragraphs
    # are walked: partial edge slots are masked by ExtractedBlockStyles.masked,
    # and recorded whole-paragraph and region replaces import into fresh
    # paragraphs bounded by *end*.
    with record_changes(model, False):
        while step_limit is None or idx < step_limit:
            # Stop at the first paragraph that does not start before the parked end cursor.
            try:
                if end is not None and text_obj.compareRegionStarts(walk_cur.getStart(), end) != 1:
                    break
            except Exception as exc:
                reraise_if_disposed(exc)
                break

            has_slot = idx < slot_count
            style = styles[idx] if has_slot else None
            para_css = para_list[idx] if has_slot else None
            list_style = list_style_list[idx] if has_slot else None
            list_restart = list_restart_list[idx] if has_slot else None
            list_id = list_id_list[idx] if has_slot else None
            list_level = list_level_list[idx] if has_slot else None
            is_unnumbered = list_unnumbered_list[idx] if has_slot else False
            slot_in_list = in_list_list[idx] if has_slot else False
            if has_slot:
                reached_count = idx + 1

            if style:
                resolved, miss = resolve_paragraph_style_token(fam, style, element_names=element_names)
                if miss is not None and misses_out is not None:
                    misses_out.append(miss)
                # The import already set the style; re-applying only re-reads every portion.
                current = uno_read(lambda: walk_cur.getPropertyValue("ParaStyleName"), None)
                if current != resolved:
                    try:
                        cur = text_obj.createTextCursorByRange(walk_cur.getStart())
                        cur.gotoEndOfParagraph(True)
                        apply_paragraph_style_preserving_direct_char(
                            model, cur, resolved, style_cache=style_cache,
                        )
                    except Exception as exc:
                        reraise_if_disposed(exc)
                        log.debug("data-lo-style: failed to apply %r", style, exc_info=True)

            has_named = bool(
                list_style and num_fam is not None and uno_read(lambda: num_fam.hasByName(list_style), False)
            )
            if list_style and num_fam is not None and not has_named and misses_out is not None:
                if num_names is None:
                    num_names = uno_read(lambda: list(num_fam.getElementNames()), [])
                misses_out.append(
                    StyleTokenMiss(
                        "data-lo-list",
                        list_style,
                        "STYLE_NOT_FOUND",
                        tuple(similar_names(list_style, num_names)),
                    )
                )
            if has_named or list_id or list_level is not None or list_restart is not None or is_unnumbered:
                try:
                    in_applied_list = False
                    if has_named:
                        if list_id:
                            # One call keeps the paragraph out of the style's default list (setting
                            # NumberingStyleName alone first renumbers that list); an id the document does
                            # not know creates a new list with that id (sw/source/core/txtnode/ndtxt.cxx FindList).
                            walk_cur.setPropertyValues(("ListId", "NumberingStyleName"), (list_id, list_style))
                        else:
                            walk_cur.setPropertyValue("NumberingStyleName", list_style)
                        in_applied_list = True
                    elif list_id:
                        auto_rule = auto_rules.get(list_id)
                        if auto_rule:
                            cur_lid, cur_num = uno_read(
                                lambda: walk_cur.getPropertyValues(("ListId", "NumberingStyleName")),
                                ("", ""),
                            )
                            if cur_lid != list_id or cur_num != auto_rule:
                                walk_cur.setPropertyValues(("ListId", "NumberingStyleName"), (list_id, auto_rule))
                            in_applied_list = True
                        else:
                            cur_num = uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "")
                            if is_list_rule(cur_num):
                                auto_rules[list_id] = cur_num
                                walk_cur.setPropertyValue("ListId", list_id)
                                in_applied_list = True
                    elif is_unnumbered and not slot_in_list and list_level is None and list_restart is None:
                        # Outside a list data-lo-list-unnumbered="true" means numbering off (direct
                        # NumberingStyleName=""); inside a list it means an unnumbered entry (NumberingIsNumber=False).
                        cur_num = uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "")
                        if is_list_rule(cur_num):
                            walk_cur.setPropertyValue("NumberingStyleName", "")
                    else:
                        cur_num = uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "")
                        in_applied_list = is_list_rule(cur_num)

                    if in_applied_list:
                        if list_level is not None:
                            walk_cur.setPropertyValue("NumberingLevel", list_level)
                        if list_restart is not None:
                            walk_cur.setPropertyValue("ParaIsNumberingRestart", True)
                            # Automatic lists emit data-lo-list-restart only from an explicit
                            # text:start-value (level-1 restarts without one export the rule's start,
                            # xmloff/source/text/txtparae.cxx:1273-1283), so 1 means "number this
                            # item 1" rather than the rule's StartWith (SwTextNode::GetActualListStartValue,
                            # sw/source/core/txtnode/ndtxt.cxx:4519-4541). Named styles infer 1 for a
                            # new list (parse_fodt_list_restarts in xhtml_style_postprocess.py), so a
                            # named restart at 1 leaves the start to the style.
                            if list_restart != 1 or not has_named:
                                walk_cur.setPropertyValue("NumberingStartValue", list_restart)
                        if is_unnumbered:
                            walk_cur.setPropertyValue("NumberingIsNumber", False)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("data-lo-list: failed to apply (%r, %r)", list_style, list_id, exc_info=True)
            elif exit_list and not slot_in_list:
                try:
                    cur_num = uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "")
                    if is_list_rule(cur_num):
                        # clear_direct_numbering checks DIRECT_VALUE on SwXParagraph (a cursor
                        # reports DEFAULT_VALUE) and sets NumberingRules=None, because
                        # setPropertyToDefault("NumberingStyleName") is a no-op in lcl_RstAttr
                        # (sw/source/core/doc/docfmt.cxx:148-153, 218-220).
                        clear_direct_numbering(walk_cur)
                        # SwDoc::DelNumRules (sw/source/core/doc/docnum.cxx:1488-1494) sets
                        # SetCountedInList(false) on outline-level paragraph styles, and UNO
                        # ignores NumberingIsNumber=True (unoobj.cxx:509). Re-applying the style
                        # via Standard resets RES_PARATR_LIST_ISCOUNTED so chapter numbering returns;
                        # preserve direct alignment/margins (e.g. <h1 align="center">) across it.
                        if (
                            uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "") == "Outline"
                            and not uno_read(lambda: walk_cur.getPropertyValue("NumberingIsNumber"), True)
                        ):
                            prev_style = uno_read(lambda: walk_cur.getPropertyValue("ParaStyleName"), "")
                            if isinstance(prev_style, str) and prev_style and prev_style != "Standard":
                                cur = text_obj.createTextCursorByRange(walk_cur.getStart())
                                cur.gotoEndOfParagraph(True)
                                para_obj = next(iter_elements(cur.createEnumeration()), None)
                                saved_para = (
                                    {
                                        name: para_obj.getPropertyValue(name)
                                        for name in _EXIT_LIST_HEADING_PARA_PROPS
                                        if para_obj.getPropertyState(name).value == "DIRECT_VALUE"
                                    }
                                    if para_obj is not None
                                    else {}
                                )
                                apply_paragraph_style_preserving_direct_char(
                                    model, cur, "Standard", style_cache=style_cache,
                                )
                                apply_paragraph_style_preserving_direct_char(
                                    model, cur, prev_style, style_cache=style_cache,
                                )
                                for prop_name, prop_val in saved_para.items():
                                    cur.setPropertyValue(prop_name, prop_val)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("exit_list: failed to clear inherited numbering", exc_info=True)

            if para_css:
                mapped, dropped = parse_data_lo_para(para_css)
                failed.extend(dropped)
                if mapped:
                    # A cursor spanning just this paragraph enumerates exactly one element: the
                    # SwXParagraph at the walk position, never a paragraph elsewhere in the document.
                    try:
                        para_cur = text_obj.createTextCursorByRange(walk_cur.getStart())
                        para_cur.gotoEndOfParagraph(True)
                        enum = para_cur.createEnumeration()
                        para_obj = next(iter_elements(enum), None)
                    except Exception as exc:
                        reraise_if_disposed(exc)
                        log.debug("data-lo-para: could not resolve the paragraph", exc_info=True)
                        para_obj = None
                    if para_obj is None:
                        failed.extend(mapped.keys())
                    else:
                        failed.extend(_apply_para_props(para_obj, mapped))

            idx += 1
            try:
                if not walk_cur.gotoNextParagraph(False):
                    break
            except Exception as exc:
                reraise_if_disposed(exc)
                break

    failed.extend(declared_para_names(para_list[reached_count:]))
    return failed
