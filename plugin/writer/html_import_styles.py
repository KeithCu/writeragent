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

from dataclasses import dataclass, field, replace
import difflib
import functools
import html as html_mod
import logging
import re
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Sequence, final

from plugin.doc.text_helpers import (
    clear_direct_numbering,
    direct_para_values,
    iter_elements,
    normalize_linebreaks,
    paragraph_at,
    set_para_props,
    set_paragraph_background,
)
from plugin.doc.visual_helpers import UNITS_PER_INCH, mm_to_unit
from plugin.framework.errors import (
    reraise_if_disposed,
    similar_names,
    uno_read,
)
from plugin.framework.html_stripper import escape_prose_angle_brackets, mask_prose_angle_brackets
from plugin.framework.uno_context import supports_service

from . import html_export, html_ruby, xhtml_style_postprocess as xhtml_post
from .html_import_prep import INLINE_TAB_RE
from .math.html_math_segment import math_placeholders, segment_html_with_mixed_math
from .range_copy import is_list_rule
from .record_changes import is_recording_changes, record_changes
from .write_report import StyleTokenMiss

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

log = logging.getLogger("writeragent.writer")


_DATA_LO_PARA_RE = re.compile(r"""\sdata-lo-para=(["'])(.*?)\1""")


def _strip_data_lo_attrs(start_tag: str) -> str:
    """Remove any data-lo-style, data-lo-para, or data-lo-list* attribute.

    The text formatting a data-lo-para names moves to the tag's inline CSS for the import.
    """
    para = _DATA_LO_PARA_RE.search(start_tag)
    if para and (css := xhtml_post.para_text_css(html_mod.unescape(para[2]))):
        start_tag = xhtml_post.edit_style_attr(start_tag, lambda own: xhtml_post.add_css(css, own) if own else css)
    return re.sub(
        r'\s+data-lo-(?:(?:style|para|list(?:-restart|-id|-level)?)=(?:"[^"]*"|\'[^\']*\')'
        r'|list-unnumbered(?:=(?:"[^"]*"|\'[^\']*\'))?)',
        "",
        start_tag,
    )


def _declaration_names(css: str) -> list[str]:
    """Collect CSS property names declared in a data-lo-para string in declaration order.

    PARA_TEXT_NAMES are left out: the import applies them wherever the block goes.
    """
    names: list[str] = []
    for part in css.split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        prop = part.split(":", 1)[0].strip().lower()
        if prop and prop not in xhtml_post.PARA_TEXT_NAMES:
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


def _para_writers() -> dict[str, Callable[[str], tuple[str, Any] | None]]:
    """CSS name → converter from the raw CSS value to ``(uno_prop, uno_value)``, or None.

    A converter returns None when the value cannot be understood; the name is then
    reported as not applied. The table is empty when style_values.py is missing (LibrePy
    ships this module without it; scripts/librepy_bundle_paths.py), and
    test_librepy_shipped_function_level_imports_are_safe checks that the import stays
    guarded. The one caller, apply_block_lo_styles, already returns before parsing in
    that build, so the empty table only keeps the import graph safe.

    range_copy._COPIED_PARA_PROPERTIES and range_copy._PARA_LEVEL_CHAR_PROPERTIES
    must hold every UNO property a writer sets here (pinned by
    test_every_para_writer_property_is_copied_by_range_reads).
    """
    try:
        from .style_values import dict_to_uno_struct, para_adjust_to_uno, style_color_to_uno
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
        # _apply_para_props applies these only when no imported run in the paragraph carries its own
        # background/highlight, otherwise reporting them in warnings: a character property set on a
        # paragraph replaces the one its runs have (SwTextNode::RstTextAttr).
        "char-background": _color_writer("CharBackColor"),
        "highlight": _color_writer("CharHighlight"),
    }


def parse_data_lo_para(css: str) -> tuple[dict[str, tuple[str, Any]], list[str]]:
    """Parse a data-lo-para CSS fragment into UNO property mappings and unapplied names.

    Returns ``(mapped, dropped)``. ``mapped`` is {css_prop: (uno_prop_name, uno_value)} for
    every declaration _para_writers() can convert. PARA_TEXT_NAMES are in neither, because the
    import has applied them. ``dropped`` lists, in declaration order,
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
        if not sep or not prop or prop in seen or prop in xhtml_post.PARA_TEXT_NAMES:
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
class BlockRecord:
    """Extracted style and list metadata for one top-level block slot."""

    style: str | None = None
    para: str | None = None
    align: str | None = None
    list_style: str | None = None
    list_restart: int | None = None
    list_id: str | None = None
    list_level: int | None = None
    list_unnumbered: bool = False
    in_list: bool = False
    # 1-based position of the outermost <ol>/<ul> holding this block; 0 outside a list.
    list_no: int = 0
    filled: bool = False
    # A tag that names no paragraph style of its own, as <h1> or <pre> does.
    plain: bool = False
    # UNO paragraph property names declared in inline style="..." on this block (unioned from
    # shared wrappers in merge_from and copied to continuation <pre> lines).
    inline_para_props: frozenset[str] = frozenset()
    # Top and bottom margins the inline style="..." names, by CSS name, in 1/100 mm.
    margins: dict[str, int] = field(default_factory=dict)
    # A block that came from <h1>-<h6>, whether its own tag asks for a font size, and whether a tag
    # inside it does.
    heading: bool = False
    sized: bool = False
    sized_inside: bool = False

    def has_list_attrs(self) -> bool:
        """True when this block carries any ``data-lo-list*`` attribute."""
        return bool(
            self.list_style
            or self.list_restart is not None
            or self.list_id
            or self.list_level is not None
            or self.list_unnumbered
        )

    def has_attrs(self) -> bool:
        """True when this block carries any paragraph or list ``data-lo-*``, own alignment, or own top or bottom margin."""
        return bool(self.style or self.para or self.align or self.margins) or self.has_list_attrs()

    def margin_props(self) -> frozenset[str]:
        """The paragraph properties of the top and bottom margins the inline ``style`` names."""
        return frozenset(_VERTICAL_MARGINS[name] for name in self.margins)

    def para_css(self) -> str | None:
        """``para`` plus the block's own alignment. A ``text-align`` in ``para`` wins: the first declaration counts."""
        if not self.align:
            return self.para
        return xhtml_post.add_css(self.para or "", f"text-align:{self.align}")

    def merge_from(self, other: BlockRecord) -> None:
        """Merge a child block's attributes into this shared parent slot (child wins when set)."""
        if other.style is not None:
            self.style = other.style
        if other.para is not None:
            self.para = other.para
        if other.align is not None:
            self.align = other.align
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
            self.list_no = other.list_no
        self.plain = self.plain and other.plain
        if other.inline_para_props:
            self.inline_para_props = self.inline_para_props | other.inline_para_props
        self.margins = {**self.margins, **other.margins}
        self.heading = self.heading or other.heading
        self.sized = self.sized or other.sized
        self.sized_inside = self.sized_inside or other.sized_inside


# Slot tag of the paragraph that text directly in a transparent <div> makes.
_TEXT_SLOT = "#text"
# Slot tag of each paragraph after the first that the lines of a <pre> make.
_PRE_LINE_SLOT = "#pre-line"
# Line breaks inside <pre>: CR/LF (HTMLParser::GetNextToken, parhtml.cxx) and, before
# expand_escapes runs (convert_charrefs=False), literal \n sequences that prep_import_html expands.
_PRE_NL_RE = re.compile(r"\r\n|\r|\n")
_PRE_NL_WITH_ESCAPE_RE = re.compile(r"\r\n|\r|\n|\\n")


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


_ALIGN_VALUES = frozenset({"left", "right", "center", "justify"})
_TEXT_ALIGN_RE = re.compile(r"(?:^|;)\s*text-align\s*:\s*(left|right|center|justify|start|end)(?![-\w])", re.IGNORECASE)

# Paragraph-level CSS properties parsed by StarWriter's CSS1 parser
# (aCSS1PropFnTab in sw/source/filter/html/svxcss1.cxx:3080-3137), mapped to the UNO
# paragraph properties they set. Used to keep inline block layout across ParaStyleName
# changes (where lcl_RstAttr resets direct Para* items) and let inline overrides win over
# restored host paragraph layout on whole-paragraph replaces.
_ALL_BORDER_PROPS = (
    "LeftBorder",
    "RightBorder",
    "TopBorder",
    "BottomBorder",
    "LeftBorderDistance",
    "RightBorderDistance",
    "TopBorderDistance",
    "BottomBorderDistance",
)
_INLINE_CSS_PARA_PROPS: dict[str, tuple[str, ...]] = {
    "margin-top": ("ParaTopMargin",),
    "margin-bottom": ("ParaBottomMargin",),
    "margin-left": ("ParaLeftMargin",),
    "margin-right": ("ParaRightMargin",),
    "text-indent": ("ParaFirstLineIndent",),
    "line-height": ("ParaLineSpacing",),
    "border": _ALL_BORDER_PROPS,
    "border-left": ("LeftBorder", "LeftBorderDistance"),
    "border-right": ("RightBorder", "RightBorderDistance"),
    "border-top": ("TopBorder", "TopBorderDistance"),
    "border-bottom": ("BottomBorder", "BottomBorderDistance"),
    "padding-left": ("LeftBorderDistance",),
    "padding-right": ("RightBorderDistance",),
    "padding-top": ("TopBorderDistance",),
    "padding-bottom": ("BottomBorderDistance",),
    "background": ("ParaBackColor",),
    "background-color": ("ParaBackColor",),
    "page-break-before": ("BreakType", "PageDescName"),
    "page-break-inside": ("ParaSplit",),
    "widows": ("ParaWidows",),
    "orphans": ("ParaOrphans",),
    "direction": ("WritingMode",),
}
# Sides that each value of a margin or padding shorthand sets, by position
# (ParseCSS1_margin, sw/source/filter/html/svxcss1.cxx:2233; ParseCSS1_padding, :2464-2487).
_SHORTHAND_SIDES = (("top", "right", "bottom", "left"), ("right", "left"), ("bottom",), ("left",))
_VERTICAL_MARGINS = {"margin-top": "ParaTopMargin", "margin-bottom": "ParaBottomMargin"}
# A font-size or font declaration that gives a heading a size. ParseCSS1_font_size
# (sw/source/filter/html/svxcss1.cxx:987-1040) takes a height only from a length, a pixel length or a
# named size, not from em, rem, ex or %. In the font shorthand only a length before any "/" counts,
# because ParseCSS1_font (:1679-1751) reads a name there as a style, variant or weight.
_FONT_SIZE_RE = re.compile(
    r"(?<![-\w])font(?:-size\s*:\s*(?:[\d.]+(?:pt|px|pc|in|cm|mm)|(?:xx?-)?(?:small|large)|medium)(?![-\w])"
    r"|\s*:[^;/]*?(?<![\w.])[\d.]+(?:pt|px|pc|in|cm|mm)(?!\w))",
    re.IGNORECASE,
)


def inline_vertical_margins(css: str) -> dict[str, int]:
    """The ``margin-top`` and ``margin-bottom`` an inline ``style`` names, in 1/100 mm; a later declaration wins.

    A length LibreOffice cannot read (such as ``em``, ``%`` or ``auto``) is left out, and a negative
    one is 0, as in ParseCSS1_margin_top (``sw/source/filter/html/svxcss1.cxx``).
    """
    found: dict[str, int] = {}
    for part in css.split(";"):
        prop, _sep, val = part.partition(":")
        prop = prop.strip().lower()
        val = re.sub(r"\s*!\s*important$", "", val.strip().lower())
        if prop == "margin":
            named = list(zip(_SHORTHAND_SIDES, val.split()))
        elif prop in _VERTICAL_MARGINS:
            named = [((prop.removeprefix("margin-"),), val)]
        else:
            continue
        for sides, token in named:
            length = _parse_length_to_unit(token)
            if length is None:
                continue
            found.update({f"margin-{side}": max(length, 0) for side in sides if f"margin-{side}" in _VERTICAL_MARGINS})
    return found


def inline_style_para_props(css: str) -> frozenset[str]:
    """Return UNO paragraph property names declared in an inline ``style`` attribute.

    ``text-align`` is excluded because ``BlockRecord.align`` already owns alignment.
    ``break-before`` and ``break-after`` count only for value ``page`` (the only value
    rewritten to LibreOffice's legacy ``page-break-*`` names), and ``page-break-after``
    follows ``SwCSS1Parser::SetFormatBreak`` (``sw/source/filter/html/htmlcss1.cxx:151-168``).
    A length or line height LibreOffice cannot read (such as ``em``, ``rem``, ``%``, or
    ``auto`` for margins, padding, and indents; see ``ParseCSS1_margin_left`` in
    ``sw/source/filter/html/svxcss1.cxx:1998``) is not counted, so the replaced paragraph
    keeps its own value.
    ``border-width`` or ``border-<side>-width`` counts only together with ``border-style``, and
    padding only for a side with a counted border: ``SvxCSS1BorderInfo::SetBorderLine`` draws no
    line without both a style and a width, and ``SvxCSS1PropertyInfo::SetBoxItem`` sets the
    distance to 0 on a side with no line (both in ``sw/source/filter/html/svxcss1.cxx``).
    """
    if not css:
        return frozenset()
    found: set[str] = set()
    seen: set[str] = set()
    for part in css.split(";"):
        prop, sep, val = part.partition(":")
        val_low = re.sub(r"\s*!\s*important$", "", val.strip().lower())
        if not sep or not val_low:
            continue
        prop_low = prop.strip().lower()
        seen.add(prop_low)
        if prop_low in ("break-before", "break-after"):
            if val_low == "page":
                found.add("BreakType")
            continue
        if prop_low == "page-break-after":
            if val_low == "avoid":
                found.add("ParaKeepTogether")
            elif val_low == "auto":
                found.update(("BreakType", "ParaKeepTogether", "PageDescName"))
            elif val_low in ("always", "left", "right"):
                found.add("BreakType")
            continue
        if prop_low in ("margin", "padding"):
            for sides, token in zip(_SHORTHAND_SIDES, val_low.split()):
                if _parse_length_to_unit(token) is not None:
                    for side in sides:
                        found.update(_INLINE_CSS_PARA_PROPS[f"{prop_low}-{side}"])
            continue
        if prop_low == "text-indent" or prop_low.startswith(("margin-", "padding-")):
            if _parse_length_to_unit(val_low) is None:
                continue
        elif prop_low == "line-height":
            if _line_height_fields(val_low) is None and not re.fullmatch(r"\d*\.?\d+", val_low):
                continue
        found.update(_INLINE_CSS_PARA_PROPS.get(prop_low, ()))
    for side in ("Left", "Right", "Top", "Bottom"):
        if "border-style" in seen and seen & {"border-width", f"border-{side.lower()}-width"}:
            found.update((f"{side}Border", f"{side}BorderDistance"))
        if f"{side}Border" not in found:
            found.discard(f"{side}BorderDistance")
    return frozenset(found)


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
        self.records: list[BlockRecord] = []
        self.skipped_para: list[str] = []
        self._list_depth: int = 0
        self._list_count: int = 0
        # Open block-level elements: _OpenBlock(tag, shared?), or _OpenBlock(tag, None) for a transparent <div>.
        self._open: list[_OpenBlock] = []
        self._box_next: bool = False
        self._box_div_depth: int = 0
        # Open <pre> state mirroring HTMLParser::FilterPRE (parhtml.cxx) and SwHTMLParser::NextToken
        # (swhtml.cxx): base slot index, bPre_IgnoreNewPara, whether the current line has content,
        # and whether a break left a pending empty paragraph that closes without adding a slot.
        self._pre_slot: int | None = None
        self._pre_ignore_first: bool = False
        self._pre_line_has_content: bool = False
        self._pre_pending_break: bool = False
        # Content outside any block makes a paragraph that has no slot.
        self.loose_content: bool = False

    def _in_nested_container(self) -> bool:
        return self._table_depth > 0 or self._box_div_depth > 0

    def _in_pre(self) -> bool:
        return self._pre_slot is not None and not self._in_nested_container()

    def _append_pre_slot(self) -> None:
        assert self._pre_slot is not None
        base = self.records[self._pre_slot]
        # Copy only paragraph-level metadata; copying list_* would number every line of a <pre> inside <li>.
        self.records.append(
            BlockRecord(
                style=base.style,
                para=base.para,
                align=base.align,
                in_list=base.in_list,
                list_no=base.list_no,
                filled=True,
                inline_para_props=base.inline_para_props,
                margins=base.margins,
            )
        )
        self._on_slot_created(len(self.records) - 1, _PRE_LINE_SLOT, None)

    def _pre_add_content(self) -> None:
        self._pre_ignore_first = False
        if self._pre_pending_break:
            self._append_pre_slot()
            self._pre_pending_break = False
        else:
            self.records[-1].filled = True
        self._pre_line_has_content = True

    def _pre_break(self, *, is_br: bool) -> None:
        # FilterPRE (parhtml.cxx:1646-1651, :1812) ignores a leading NEWPARA/LINEBREAK right after <pre>;
        # SwHTMLParser::NextToken (swhtml.cxx:1510-1519) ignores LINEBREAK on an empty paragraph.
        if self._pre_ignore_first:
            self._pre_ignore_first = False
            return
        if is_br and not self._pre_line_has_content:
            return
        if self._pre_pending_break:
            self._append_pre_slot()
        else:
            self.records[-1].filled = True
        self._pre_pending_break = True
        self._pre_line_has_content = False

    def _pre_handle_br(self, raw: str) -> None:
        self._pre_break(is_br=True)
        # hold_line_breaks (html_import_prep.py) puts a filler token after a <br> followed by
        # '<', ' ', or end-of-input, which fills the current <pre> line.
        after = self.rawdata[self._raw_pos + len(raw) : self._raw_pos + len(raw) + 1]
        if after in ("", "<", " "):
            self._pre_add_content()

    def _note_start_tag(self, t: str, raw: str) -> None:
        if self._in_pre():
            if t == "br":
                self._pre_handle_br(raw)
            elif t in _CONTENT_TAGS:
                self._pre_add_content()
            elif t != "table" and t not in xhtml_post.BLOCK_TAGS:
                self._pre_ignore_first = False
        elif t in _CONTENT_TAGS:
            self._mark_filled()

    def _pop_block(self, item: _OpenBlock) -> None:
        if item.tag == "pre":
            self._pre_slot = None
            self._pre_ignore_first = False
            self._pre_line_has_content = False
            self._pre_pending_break = False
        self._on_block_popped(item)

    def handle_comment(self, data: str) -> None:
        if data.strip() == "Next 'div' was a 'draw:text-box'.":
            self._box_next = True
        if self._in_pre():
            self._pre_ignore_first = False
        super().handle_comment(data)

    @staticmethod
    def _style_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return dict(attrs).get("data-lo-style")

    @staticmethod
    def _para_of(attrs: list[tuple[str, str | None]]) -> str | None:
        return dict(attrs).get("data-lo-para")

    @staticmethod
    def _align_of(tag: str, attrs: list[tuple[str, str | None]]) -> str | None:
        """Alignment the block sets itself. ``align=`` wins over CSS, as in SwHTMLParser::NewPara and NewHeading (swhtml.cxx)."""
        own = dict(attrs)
        align = (own.get("align") or "").strip().lower()
        if align in _ALIGN_VALUES and (tag in ("p", "div") or tag in _HEADING_TAGS):
            return align
        css = _TEXT_ALIGN_RE.findall(own.get("style") or "")
        return css[-1].lower() if css and tag != "hr" else None

    @staticmethod
    def _inline_para_props_of(tag: str, attrs: list[tuple[str, str | None]]) -> frozenset[str]:
        if tag == "hr":
            return frozenset()
        return inline_style_para_props(dict(attrs).get("style") or "")

    @staticmethod
    def _sets_size(attrs: list[tuple[str, str | None]]) -> bool:
        own = dict(attrs)
        # size= is <font size="...">.
        return bool(own.get("size") or _FONT_SIZE_RE.search(f"{own.get('style') or ''};{own.get('data-lo-para') or ''}"))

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
        incoming = BlockRecord(
            style=self._style_of(attrs),
            para=self._para_of(attrs),
            align=None if self.loose_content else self._align_of(tag, attrs),
            list_style=self._list_of(attrs),
            list_restart=self._list_restart_of(attrs),
            list_id=self._list_id_of(attrs),
            list_level=self._list_level_of(attrs),
            list_unnumbered=self._list_unnumbered_of(attrs),
            in_list=in_list,
            list_no=self._list_count if in_list else 0,
            plain=tag in ("p", "li", "div", _TEXT_SLOT),
            inline_para_props=frozenset() if self.loose_content else self._inline_para_props_of(tag, attrs),
            margins={} if self.loose_content or tag == "hr" else inline_vertical_margins(dict(attrs).get("style") or ""),
            heading=tag in _HEADING_TAGS and not self.loose_content,
            sized=self._sets_size(attrs),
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
        if self._in_nested_container():
            return
        slot = self._innermost_slot()
        if slot is None:
            self.loose_content = True
        else:
            self.records[slot].filled = True

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self._in_pre():
            pattern = _PRE_NL_RE if self.convert_charrefs else _PRE_NL_WITH_ESCAPE_RE
            for idx, part in enumerate(pattern.split(data)):
                if idx > 0:
                    self._pre_break(is_br=False)
                if part:
                    self._pre_add_content()
            return
        if data.strip(" \t\r\n\f"):
            if self._open and self._innermost_slot() is None and not self._in_nested_container():
                # Text directly in a transparent <div> makes a paragraph of its own.
                self._open[-1].slot_index = self._slot(_TEXT_SLOT, [], in_list=self._list_depth > 0)
            self._mark_filled()
        elif INLINE_TAB_RE.search(data):
            # mark_inline_tabs holds these with a token, so the import makes a paragraph for them.
            self._mark_filled()

    def handle_entityref(self, name: str) -> None:
        super().handle_entityref(name)
        if self._in_pre():
            self._pre_add_content()
        else:
            self._mark_filled()

    def handle_charref(self, name: str) -> None:
        super().handle_charref(name)
        if self._in_pre():
            self._pre_add_content()
        else:
            self._mark_filled()

    def _close_para_level(self) -> None:
        while self._open and self._open[-1].tag in self._PARA_LEVEL:
            self._pop_block(self._open.pop())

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
        self._note_start_tag(t, raw)
        if t == "table":
            self._table_depth += 1
            para = self._para_of(attrs)
            if para is not None:
                self.skipped_para.append(para)
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if self._table_depth == 0 and t in ("ol", "ul"):
            if self._list_depth == 0:
                self._list_count += 1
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
            if not self._table_depth and self._sets_size(attrs) and (slot := self._innermost_slot()) is not None:
                self.records[slot].sized_inside = True
            self._out.append(_strip_data_lo_attrs(raw))
            return
        if not self._is_block(t, attrs):
            self._open.append(_OpenBlock(t, None))  # transparent div
            self._out.append(_strip_data_lo_attrs(raw))
            return
        self._close_para_level()
        if self._open and self._open[-1].shared is None:
            # Text after this block starts another paragraph of the transparent <div>.
            self._open[-1].slot_index = None
        slot_idx = self._slot(t, attrs, in_list=(t == "li" or self._list_depth > 0))
        self._open.append(_OpenBlock(t, False, slot_idx))
        self._out.append(_strip_data_lo_attrs(raw))
        if t == "pre":
            self._pre_slot = slot_idx
            self._pre_ignore_first = True
            self._pre_line_has_content = False
            self._pre_pending_break = False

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
        self._note_start_tag(t, raw)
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
                        self._pop_block(item)
                    del self._open[idx:]
                    break
        elif self._in_pre():
            self._pre_ignore_first = False
        self._out.append("</%s>" % tag)

    def close(self) -> None:
        super().close()
        for item in reversed(self._open):
            self._pop_block(item)
        self._open.clear()


@final
class _BlockSlotOffsetFinder(_BlockLoStyleExtractor):
    """Record the HTML insertion offset (just after the opening tag) of every top-level paragraph slot.

    Subclasses ``_BlockLoStyleExtractor`` so top-level paragraph slot allocation (skipping
    ``<table>`` and ``draw:text-box`` divs, and sharing ``<li><p>``/``<blockquote><p>``) stays
    in one owner.
    """

    def __init__(self, html: str) -> None:
        super().__init__()
        # HTMLParser.updatepos increments lineno strictly on "\n".
        self._line_starts: list[int] = [0]
        pos = 0
        while (nl := html.find("\n", pos)) != -1:
            pos = nl + 1
            self._line_starts.append(pos)
        self.offsets: list[int | None] = []
        self.saw_table: bool = False

    def _insert_offset(self, tag: str) -> int | None:
        raw = self.get_starttag_text() or ""
        if tag in ("hr", _PRE_LINE_SLOT) or (tag != _TEXT_SLOT and raw.rstrip().endswith("/>")):
            return None
        lineno, col = self.getpos()
        here = self._line_starts[lineno - 1] + col
        return here if tag == _TEXT_SLOT else here + len(raw)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "table":
            self.saw_table = True
        super().handle_starttag(tag, attrs)

    def _on_slot_created(self, slot_idx: int, tag: str, val: str | None) -> None:
        self.offsets.append(self._insert_offset(tag))

    def _on_slot_shared(self, slot_idx: int, tag: str, val: str | None) -> None:
        self.offsets[slot_idx] = self._insert_offset(tag)


def block_slot_insert_offsets(html: str) -> tuple[list[int | None], bool]:
    """Return ``(offsets, saw_table)`` for every top-level paragraph slot in *html*.

    Each non-``None`` offset points just after the slot's opening tag so a marker can be placed
    inside that block (and moved to its end by ``image_placeholders._move_at_paragraph_markers``).
    Self-closing, ``<hr>``, and continuation ``<pre>``-line slots hold ``None`` so later paragraph indices stay aligned.
    """
    masked = mask_prose_angle_brackets(html)
    finder = _BlockSlotOffsetFinder(masked)
    finder.feed(masked)
    finder.close()
    return finder.offsets, finder.saw_table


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
# Block elements LibreOffice's HTML parser knows (include/svtools/htmlkywd.hxx); closing these
# (or <hr>) leaves no open trailing text node in SwHTMLParser::Continue.
_LO_BLOCK_TAGS = (
    "p|div|h[1-6]|ul|ol|li|dl|dt|dd|caption"
    "|table|thead|tbody|tfoot|tr|td|th"
    "|blockquote|pre|hr|address|form"
)
# HTML5 block tags without keywords in include/svtools/htmlkywd.hxx: SwHTMLParser::NextToken
# ignores them (sw/source/filter/html/swhtml.cxx:2136-2148), so text inside them is loose text.
_HTML5_BLOCK_TAGS = (
    "section|article|aside|header|footer|nav|main"
    "|figure|figcaption|details|summary|fieldset|legend|hgroup"
)
_BLOCK_TAGS = f"{_LO_BLOCK_TAGS}|{_HTML5_BLOCK_TAGS}"
BLOCK_MARKUP_RE = re.compile(r"<(?:%s)\b" % _BLOCK_TAGS, re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"<li\b", re.IGNORECASE)
# Same tags plus closing forms and <br>: anything here already defines its own paragraphs.
LINEBREAK_MARKUP_RE = re.compile(r"</?(?:%s|br)\b" % _BLOCK_TAGS, re.IGNORECASE)
# A fragment ending with a LibreOffice-known block close tag or <hr> (past ASCII whitespace and
# comments) leaves no open trailing text node. Use [ \t\r\n\f] so U+00A0 (from &nbsp;) counts as
# text, and match comments with a non-backtracking loop so many adjacent comments stay linear.
ENDS_WITH_CLOSED_BLOCK_RE = re.compile(
    r"(?:</(?:%s)\s*>|<hr\b[^>]*>)(?:[ \t\r\n\f]|<!--(?:(?!-->)[\s\S])*-->)*$" % _LO_BLOCK_TAGS,
    re.IGNORECASE,
)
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
    the search needle is (``search_normalize.prepare_old_content``). The common prefix and suffix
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


def content_has_block_markup(content: str | None) -> bool:
    """Return ``True`` if *content* contains block-level HTML (paragraph-defining)."""
    if not content:
        return False
    return bool(BLOCK_MARKUP_RE.search(content))


def content_is_block(content: str | None) -> bool:
    """Return ``True`` if *content* should be placed as separate paragraphs.

    Content is block-level when it contains block HTML tags or a real newline in
    prose (newlines inside TeX math do not count, while literal ``\\n`` in math
    prose does because it becomes a paragraph). Only real newlines make plain
    content without math a block.
    """
    if not content:
        return False
    prose, formulas = math_placeholders(content, "")
    return content_has_block_markup(content) or "\n" in (
        expand_escapes(prose) if formulas else content
    )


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
    records: list[BlockRecord]
    skipped_para: list[str]

    def block_has_attrs(self, idx: int) -> bool:
        """True when top-level block *idx* carries any paragraph or list ``data-lo-*`` attribute."""
        rec = self.records[idx]
        return bool(rec.style or rec.para) or rec.has_list_attrs()

    def has_block_attrs(self) -> bool:
        """True when any top-level block carries a paragraph or list ``data-lo-*``, own alignment, or own top or bottom margin."""
        return any(r.has_attrs() for r in self.records)

    def edge_indices(self, *, skip_first: bool = False, skip_last: bool = False) -> frozenset[int]:
        """Return the first/last block indices to mask when partial edges are skipped."""
        n = len(self.records)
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
        if not mask or not self.records:
            return self
        return self._replace(
            records=[
                BlockRecord(in_list=True) if i in mask else r
                for i, r in enumerate(self.records)
            ]
        )


class HostStyle(NamedTuple):
    """Paragraph style of a replaced paragraph, for the new blocks that name none."""

    name: str
    in_list: bool


def fill_host_styles(records: Sequence[BlockRecord], hosts: Sequence[HostStyle | None]) -> list[BlockRecord]:
    """Give each plain block without ``data-lo-style`` the style of the old paragraph at its position.

    Blocks past the last old paragraph take that one's style. A list item takes only the style of
    an old list paragraph.
    """
    filled: list[BlockRecord] = []
    for idx, rec in enumerate(records):
        host = hosts[min(idx, len(hosts) - 1)]
        if host is not None and rec.plain and rec.style is None and (host.in_list or not rec.in_list):
            rec = replace(rec, style=host.name)
        filled.append(rec)
    return filled


def extract_block_lo_styles(html: str, *, track_lists: bool = False) -> ExtractedBlockStyles:
    """Return extracted per-top-level-block style, alignment, and list attributes with data-lo-* stripped.

    Drops empty blocks before a non-empty one (StarWriter import makes no paragraph
    for them) and reports their ``data-lo-para`` in ``skipped_para``.
    Short-circuits when *track_lists* is False and none of ``data-lo-para``,
    ``data-lo-list*``, ``align``, ``style`` (which also covers ``data-lo-style``), or a
    heading tag is present in the markup."""
    if not html:
        return ExtractedBlockStyles(html, [], [])
    if not track_lists and "data-lo-para" not in html and "data-lo-list" not in html:
        low = html.lower()
        if "align" not in low and "style" not in low and not any(f"<{tag}" in low for tag in _HEADING_TAGS):
            return ExtractedBlockStyles(html, [], [])
    ex = _BlockLoStyleExtractor()
    ex.feed(escape_prose_angle_brackets(html))
    ex.close()
    # StarWriter import makes no paragraph for an empty block, so its slot would push every later
    # style one paragraph down. Trailing empty slots have nothing after them to push.
    last = max((i for i, r in enumerate(ex.records) if r.filled), default=-1)
    kept = [r for i, r in enumerate(ex.records) if r.filled or i > last]
    dropped = [r.para for i, r in enumerate(ex.records) if r.para and not r.filled and i <= last]
    return ExtractedBlockStyles(ex.result(), kept, ex.skipped_para + dropped)


class FirstBlockLayout(NamedTuple):
    """Whether a whole-paragraph replacement keeps the first paragraph's layout and rejoins its list."""

    keep_layout: bool
    rejoin_list: bool
    extracted: ExtractedBlockStyles


def first_block_layout(
    content: str, style: str, list_tag: str | None, list_items: int
) -> FirstBlockLayout:
    """Decide whether *content*'s first block keeps a paragraph's layout and rejoins a same-kind list.

    Inspects the first block tag found by ``BLOCK_MARKUP_RE.search`` (so a wrapper
    like ``<div><p>...</p></div>`` or prose before a heading is classed by that first
    tag). ``keep_layout`` is True for text or ``<p>`` without ``data-lo-style``, a list
    of the same kind with 1 or *list_items* items when it is the only list in *content*,
    or a block naming *style* itself (its ``data-lo-style`` token, or ``<h2>`` for
    ``Heading 2``) unless *content* starts with a same-kind list followed by another list
    (which resets layout so Track Changes does not carry the first list's ``ListId`` onto
    the later list). ``rejoin_list`` is True when ``keep_layout`` is True and the first
    block is that same-kind only list.
    """
    match = BLOCK_MARKUP_RE.search(content)
    tag = match.group()[1:].lower() if match else "p"
    extracted = extract_block_lo_styles(content, track_lists=True)
    records = extracted.records
    starts_same_list = list_tag is not None and tag == list_tag
    if starts_same_list and not all(r.list_no <= 1 for r in records):
        return FirstBlockLayout(False, False, extracted)
    if starts_same_list and len(_LIST_ITEM_RE.findall(content)) in (1, list_items):
        tag = "p"
    token = records[0].style if records else None
    if token is None and re.fullmatch("h[1-6]", tag):
        token = f"Heading{tag[1]}"
    keep_layout = tag == "p" if token is None else token in (style, xhtml_post.compact_lo_style_name(style))
    return FirstBlockLayout(keep_layout, keep_layout and starts_same_list, extracted)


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
    return declared_para_names((r.para for r in extracted.records), extracted.skipped_para)


def declared_para_names(*css_lists: Iterable[str | None]) -> list[str]:
    """Return every property name declared across lists of data-lo-para strings, in order.

    Used whenever a whole set of declarations is reported as not applied: blocks the
    cursor walk never reached, targets that do not apply paragraph formatting, or a build
    without the styles module. ``None`` entries (blocks without the attribute) are skipped.
    """
    return [name for css_list in css_lists for css in css_list if css for name in _declaration_names(css)]


_LIST_POSITION_PROPS = (
    "NumberingStyleName",
    "ListId",
    "NumberingLevel",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
)


def _count_in_list(cursor: Any) -> None:
    """Make *cursor*'s list paragraph a numbered entry again, keeping its list, level and restart.

    UNO applies only ``NumberingIsNumber=False`` (``SwUnoCursorHelper::SetCursorPropertyValue``,
    ``sw/source/core/unocore/unoobj.cxx:506-513``). Setting ``NumberingRules=None`` runs
    ``SwDoc::DelNumRules`` (``sw/source/core/doc/docnum.cxx:1431-1496``), which resets
    ``RES_PARATR_LIST_ISCOUNTED`` together with list id, level, restart and start value, so
    those are written back afterwards. ``ListId`` and ``NumberingStyleName`` go in one call so
    the paragraph rejoins its own list rather than the rule's default list. ``NumberingStartValue``
    is ``-1`` when unset (``IsNodeNumStart``, ``sw/source/core/unocore/unocrsrhelper.cxx:808-822``).
    A paragraph whose style is assigned to an Outline level stays unnumbered because
    ``DelNumRules`` marks it not counted again.
    """
    name, list_id, level, restart, start = cursor.getPropertyValues(_LIST_POSITION_PROPS)
    cursor.setPropertyValue("NumberingRules", None)
    cursor.setPropertyValues(("ListId", "NumberingStyleName"), (list_id, name))
    if level:
        cursor.setPropertyValue("NumberingLevel", level)
    if restart:
        cursor.setPropertyValue("ParaIsNumberingRestart", True)
    if start >= 0:
        cursor.setPropertyValue("NumberingStartValue", start)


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
    if not any(r.list_id and not r.list_style for r in extracted.records):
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


_EMPTY_RECORD = BlockRecord()


def _same_style_run(
    text_obj: Any,
    first: Any,
    records: Sequence[BlockRecord],
    idx: int,
    end: Any,
    resolved: str,
    resolve: Callable[[str], tuple[str, StyleTokenMiss | None]],
    limit: int,
) -> tuple[int, Any]:
    """Return ``(count, last_start)`` for consecutive slots needing *resolved*.

    A run is the walk's next slots that carry no ``data-lo-list*`` and no inline paragraph
    layout properties, resolve to *resolved* and are not in it yet, stopping at *end*. A list
    or inline-styled slot is a run of its own so list writes follow only its own style write
    and inline paragraph properties can be captured and restored around the style change.
    A run stops at *limit* paragraphs because ``apply_paragraph_style_preserving_direct_char``
    captures direct character formatting only for that many paragraphs.
    Misses are not recorded here.
    """
    if records[idx].has_list_attrs() or records[idx].inline_para_props:
        return 1, first
    count = 1
    last = first
    probe: Any = None
    for j in range(idx + 1, len(records)):
        if count >= limit:
            break
        rec = records[j]
        if not rec.style or rec.has_list_attrs() or rec.inline_para_props:
            break
        if resolve(rec.style)[0] != resolved:
            break
        if probe is None:
            probe = text_obj.createTextCursorByRange(first)
        if not probe.gotoNextParagraph(False):
            break
        pos = probe.getStart()
        if end is not None and text_obj.compareRegionStarts(pos, end) != 1:
            break
        if uno_read(lambda: probe.getPropertyValue("ParaStyleName"), None) == resolved:
            break
        last = pos
        count += 1
    return count, last


def _restyle_run(
    model: Any,
    text_obj: Any,
    first: Any,
    last: Any,
    count: int,
    style_name: str,
    style_cache: dict[Any, Any],
    apply: Callable[..., Any],
) -> None:
    """Restyle *count* paragraphs from *first* to *last* with *style_name*.

    One ``ParaStyleName`` write restyles each node as its own write would, and
    records one undo action (``SwDoc::SetTextFormatColl`` / ``lcl_SetTextFormatColl``,
    ``sw/source/core/doc/docfmt.cxx``). It would also restyle the cell paragraphs of
    a table in between, which the walk steps over (``SwUnoCursor::IsSelOvr``,
    ``sw/source/core/crsr/unocrsr.cxx``). So the run is split at tables. When the
    range does not enumerate exactly *count* paragraphs
    (``SwXParagraphEnumerationImpl::IgnoreLastElement``,
    ``sw/source/core/unocore/unoobj2.cxx``), each paragraph is restyled on its own.
    """
    span = text_obj.createTextCursorByRange(first)
    span.gotoRange(last, True)
    span.gotoEndOfParagraph(True)
    if count == 1:
        apply(model, span, style_name, style_cache=style_cache)
        return
    pieces: list[tuple[Any, Any]] = []
    head: Any = None
    tail: Any = None
    para_count = 0
    for el in iter_elements(span.createEnumeration()):
        if supports_service(el, "com.sun.star.text.Paragraph"):
            para_count += 1
            if head is None:
                head = el
            tail = el
        elif head is not None:
            pieces.append((head, tail))
            head = None
            tail = None
    if head is not None:
        pieces.append((head, tail))
    if para_count == count:
        for p_head, p_tail in pieces:
            piece_cur = text_obj.createTextCursorByRange(p_head.getStart())
            piece_cur.gotoRange(p_tail.getEnd(), True)
            apply(model, piece_cur, style_name, style_cache=style_cache)
        return
    w = text_obj.createTextCursorByRange(first)
    for _step in range(count):
        cur = text_obj.createTextCursorByRange(w.getStart())
        cur.gotoEndOfParagraph(True)
        apply(model, cur, style_name, style_cache=style_cache)
        w.gotoNextParagraph(False)


def apply_block_lo_styles(
    model: Any,
    text_obj: Any,
    start: Any,
    records: Sequence[BlockRecord],
    end: Any = None,
    auto_list_rules: dict[str, str] | None = None,
    exit_list: bool = False,
    misses_out: list[StyleTokenMiss] | None = None,
    inherited_names: frozenset[str] = frozenset(),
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
    ``ParaIsNumberingRestart`` (and ``NumberingStartValue`` when > 1, or for any restart on
    an automatic list), and ``data-lo-list-unnumbered`` sets ``NumberingIsNumber=False``,
    while a list block without it counts an unnumbered paragraph again. When *exit_list* is
    True, inserted paragraphs whose source block is not inside a list clear direct numbering
    inherited from a preceding list paragraph so style-linked and ``Outline`` chapter
    numbering remain intact.
    Para* properties are applied after the paragraph style so style application does not
    overwrite them. A block whose inline style names a top or bottom margin gets that side
    written here, and the other side from its paragraph style. Consecutive slots that need the
    same style change, and carry no list attributes, are restyled with one call per run, split at
    tables. *inherited_names* are the character properties set directly on the paragraph the
    import started in, which it copies to the new ones. While Track Changes records, restyling the
    first block does not keep its inline paragraph values, which the unguarded import can drop.
    Returns CSS property names that could not be applied.
    """
    # LibrePy ships this module without paragraph_style_apply.py (scripts/librepy_bundle_paths.py),
    # so the import fails there and no paragraph formatting is applied; every declaration is then
    # reported as not applied. test_librepy_shipped_function_level_imports_are_safe checks that
    # this import stays guarded.
    try:
        from .paragraph_style_apply import CAPTURE_PARA_LIMIT, apply_paragraph_style_preserving_direct_char
    except ImportError:
        return declared_para_names(r.para for r in records)

    fam = uno_read(lambda: model.getStyleFamilies().getByName("ParagraphStyles"), None)
    element_names: list[str] = uno_read(lambda: list(fam.getElementNames()), []) if fam is not None else []
    # Shared by the walk and the run lookahead so each token is resolved once per call.
    resolutions: dict[str, tuple[str, StyleTokenMiss | None]] = {}

    def resolve(token: str) -> tuple[str, StyleTokenMiss | None]:
        if token not in resolutions:
            resolutions[token] = resolve_paragraph_style_token(fam, token, element_names=element_names)
        return resolutions[token]
    slot_count = len(records)
    num_fam = (
        uno_read(lambda: model.getStyleFamilies().getByName("NumberingStyles"), None)
        if any(r.list_style for r in records)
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
        return declared_para_names(r.para for r in records)

    style_cache: dict[Any, Any] = {}
    # Slots before this index were restyled by an earlier run.
    restyled_until = 0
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
    # Read before the block below turns recording off.
    recording = is_recording_changes(model)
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
            rec = records[idx] if has_slot else _EMPTY_RECORD
            style = rec.style
            # The import keeps a block's own alignment except on the first block, which it joins onto the
            # target paragraph (SwTextNode::CutImpl, ndtxt.cxx), and on a block restyled below. On other
            # blocks the imported alignment is already in place.
            para_css = rec.para_css() if idx == 0 or style else rec.para
            list_style = rec.list_style
            list_restart = rec.list_restart
            list_id = rec.list_id
            list_level = rec.list_level
            is_unnumbered = rec.list_unnumbered
            slot_in_list = rec.in_list
            if has_slot:
                reached_count = idx + 1

            if style:
                resolved, miss = resolve(style)
                if miss is not None and misses_out is not None:
                    misses_out.append(miss)
                # The import already set the style; re-applying only re-reads every portion.
                if (
                    idx >= restyled_until
                    and uno_read(lambda: walk_cur.getPropertyValue("ParaStyleName"), None) != resolved
                ):
                    try:
                        first = walk_cur.getStart()
                        count, last = _same_style_run(
                            text_obj, first, records, idx, end, resolved, resolve, CAPTURE_PARA_LIMIT,
                        )
                        restyled_until = idx + count
                        inline_para_obj = (
                            paragraph_at(text_obj, first)
                            if rec.inline_para_props and not (idx == 0 and recording)
                            else None
                        )
                        kept_inline = (
                            direct_para_values(inline_para_obj, tuple(sorted(rec.inline_para_props)))
                            if inline_para_obj is not None
                            else {}
                        )
                        _restyle_run(
                            model, text_obj, first, last, count, resolved, style_cache,
                            functools.partial(apply_paragraph_style_preserving_direct_char, inherited_names=inherited_names),
                        )
                        if kept_inline:
                            bg = kept_inline.pop("ParaBackColor", None)
                            set_para_props(inline_para_obj, kept_inline)
                            if bg is not None:
                                set_paragraph_background(inline_para_obj, bg)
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
                        # NumberingStyleName=""), over a list style or a heading style's Outline
                        # numbering; inside a list it means an unnumbered entry (NumberingIsNumber=False).
                        cur_num = uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "")
                        if cur_num:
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
                        # A list block without data-lo-list-unnumbered is a numbered entry,
                        # including when the import reused an unnumbered host paragraph or
                        # the recorded path copied its numbering onto the fresh paragraph.
                        if is_unnumbered:
                            walk_cur.setPropertyValue("NumberingIsNumber", False)
                        elif walk_cur.getPropertyValue("NumberingIsNumber") is False:
                            _count_in_list(walk_cur)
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
                        # via Standard resets RES_PARATR_LIST_ISCOUNTED so chapter numbering returns.
                        if (
                            uno_read(lambda: walk_cur.getPropertyValue("NumberingStyleName"), "") == "Outline"
                            and not uno_read(lambda: walk_cur.getPropertyValue("NumberingIsNumber"), True)
                        ):
                            prev_style = uno_read(lambda: walk_cur.getPropertyValue("ParaStyleName"), "")
                            if isinstance(prev_style, str) and prev_style and prev_style != "Standard":
                                cur = text_obj.createTextCursorByRange(walk_cur.getStart())
                                cur.gotoEndOfParagraph(True)
                                apply_paragraph_style_preserving_direct_char(
                                    model, cur, "Standard", style_cache=style_cache,
                                )
                                apply_paragraph_style_preserving_direct_char(
                                    model, cur, prev_style, style_cache=style_cache,
                                )
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("exit_list: failed to clear inherited numbering", exc_info=True)

            if para_css or rec.margins:
                mapped, dropped = parse_data_lo_para(para_css or "")
                failed.extend(dropped)
                # The import loses a margin of 0 or 0.5 cm, so each named side is written here.
                for css_name, length in rec.margins.items():
                    mapped.setdefault(css_name, (_VERTICAL_MARGINS[css_name], length))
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
                        if rec.margins:
                            # The import writes both sides as one item, so a side the content
                            # does not name arrives as 0 or as another style's value.
                            para_styles = model.getStyleFamilies().getByName("ParagraphStyles")
                            para_style = para_styles.getByName(para_obj.getPropertyValue("ParaStyleName"))
                            for css_name, uno_prop in _VERTICAL_MARGINS.items():
                                mapped.setdefault(css_name, (uno_prop, para_style.getPropertyValue(uno_prop)))
                        failed.extend(_apply_para_props(para_obj, mapped))

            idx += 1
            try:
                if not walk_cur.gotoNextParagraph(False):
                    break
            except Exception as exc:
                reraise_if_disposed(exc)
                break

    failed.extend(declared_para_names(records[i].para for i in range(reached_count, slot_count)))
    return failed
