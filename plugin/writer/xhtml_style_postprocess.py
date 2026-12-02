# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Pure string/CSS post-processing of LibreOffice "XHTML Writer File" output into the
# agent-facing semantic HTML described in docs/writer/html-style-model-plan.md (read path):
#   - named paragraph styles  -> data-lo-style="<compact token>" (no spaces: "Heading1")
#   - direct character overrides (text-* synthetic classes) -> inline style="..."
#   - synthetic paragraph-* autostyle classes (P1, P2, ...) -> name from FODT Pn->parent map
#     (when supplied), else CSS fingerprint, else omitted
#
# v1 limitations (see docs/writer/html-style-model-plan.md#v1-limitations-shipped):
#   - Whole-paragraph Para* overrides in data-lo-para: on write, the geometry properties
#     (alignment, margins, indent, line-height) and background-color round-trip on
#     full_document, beginning, end, position='before'/'after' block inserts, and
#     whole-paragraph selection and search replacements with Track Changes on or off;
#     paragraph-level font properties and color are read-only and arrive in warnings
#     (html_import_styles._READ_ONLY_PARA_NAMES says why). Table cells and partial
#     replacements do not apply data-lo-para. Read reports geometry, paragraph
#     font, and fo:color in data-lo-para from the flat-ODF sidecar (see
#     parse_fodt_autostyles): the XHTML CSS is flattened and cannot tell an override
#     from an inherited value.
#   - Inside <table>: paragraph-* classes stripped; no data-lo-style (cell styles out of scope).
#   - Colliding compact tokens (two UNO names -> same token): token omitted on read.
#
# Post-v1: cached UNO ParaStyleName index to drop dual export and improve resolution.
# No UNO / no model access in this module — string pipeline only.
from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import final

from plugin.framework.deal_shim import deal

# Block tags that carry a paragraph style (read) and that produce exactly one paragraph on
# import (write, where each consumes one positional data-lo-style slot). <div> is excluded:
# LibreOffice never emits a paragraph style on a <div>, and on write a <div> is a transparent
# container, not a paragraph. Counting it would consume a data-lo-style slot that no paragraph owns.
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre"}

_AUTOSTYLE_RE = re.compile(r"^P\d+$")
_STYLE_BLOCK_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.DOTALL | re.IGNORECASE)
_RULE_RE = re.compile(r"\.([A-Za-z0-9_\-]+)\s*\{([^}]*)\}")
_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", re.DOTALL | re.IGNORECASE)
_PARA_CLASS_RE = re.compile(r"\bparagraph-[A-Za-z0-9_\-]+")
# Unicode noncharacter carried as text through the scratch copy, outside the math placeholder range (U+E000+).
DELETED_MARK = "\ufdd0"
_TRAILING_EMPTY_P_RE = re.compile(
    r"\s*<p\b[^>]*>(?:\s|&nbsp;|&#160;|&#xa0;| )*</p>\s*$", re.IGNORECASE
)
_BODY_AUTOSTYLE_RE = re.compile(r"\bparagraph-P\d+(?![A-Za-z0-9_\-])")
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:3299 emits text:bookmark and
# text:bookmark-start as an empty <a id="..."/> without href, distinct from heading
# anchors (<a id="a_..."><span>...</span></a>) and footnote links (<a href="#ftnN">).
_USER_BOOKMARK_RE = re.compile(
    r'<a\b(?![^>]*\bhref=)[^>]*\bid="[^"]*"[^>]*(?:/>|>\s*</a>)',
    re.IGNORECASE,
)


# SvXMLUnitConverter::encodeStyleName (xmloff/source/core/xmluconv.cxx:829-919) escapes each
# UTF-16 sal_Unicode unit as _<hex>_, so a non-BMP character arrives as two adjacent escapes
# (e.g. _d83d__de00_ for U+1F600). Match high+low pairs first so they join into one character.
_HEX_PAIR_PATTERN = r"_([dD][89abAB][0-9a-fA-F]{2})__([dD][c-fC-F][0-9a-fA-F]{2})_"
_LO_ESCAPE_RE = re.compile(_HEX_PAIR_PATTERN + r"|_([0-9a-fA-F]{1,4})_")
_CSS_SUFFIX_RE = re.compile(_HEX_PAIR_PATTERN + r"|_([0-9a-fA-F]{1,4})_|_")


def _join_surrogate_pair(hi_hex: str, lo_hex: str) -> str:
    return chr(0x10000 + ((int(hi_hex, 16) - 0xD800) << 10) + (int(lo_hex, 16) - 0xDC00))


@deal.post(lambda result: isinstance(result, str))
def decode_lo_css_class_suffix(suffix: str) -> str:
    """Reverse ODF URL-style encoding in a style name (``Heading_20_1`` -> ``Heading 1``)."""
    # re.sub on unbounded suffix hangs deep check.
    # crosshair: off
    # Plain str only — CrossHair LazyIntSymbolicStr is isinstance(str) but breaks re.sub.
    if type(suffix) is not str:
        return ""

    def _replace(m: re.Match[str]) -> str:
        if m.group(1):
            return _join_surrogate_pair(m.group(1), m.group(2))
        cp = int(m.group(3), 16)
        return m.group(0) if 0xD800 <= cp <= 0xDFFF else chr(cp)

    return _LO_ESCAPE_RE.sub(_replace, suffix)


def _decode_css_class_suffix(suffix: str) -> str:
    """Decode a CSS class suffix, also reversing ``odf2xhtml``'s ``.`` -> ``_`` translate."""
    # body.xsl translates '.' to '_' after encodeStyleName has already _<hex>_-escaped literal '_',
    # so any '_' not part of a _<hex>_ escape was originally '.'. Control characters (< U+0020)
    # and unpaired surrogates (U+D800..U+DFFF) never appear in style names, so those single
    # _<hex>_ forms are treated as two dots around the hex text (e.g. Heading_20_1_1_1 ->
    # Heading 1.1.1); _20_ and up remain ambiguous (A.20.B -> A B, x.41.y -> xAy).
    def _replace(m: re.Match[str]) -> str:
        if m.group(1):
            return _join_surrogate_pair(m.group(1), m.group(2))
        hex_part = m.group(3)
        if not hex_part:
            return "."
        cp = int(hex_part, 16)
        return f".{hex_part}." if cp < 0x20 or 0xD800 <= cp <= 0xDFFF else chr(cp)

    return _CSS_SUFFIX_RE.sub(_replace, suffix)


@deal.post(lambda result: isinstance(result, str) and " " not in result)
def compact_lo_style_name(uno_name: str) -> str:
    """Agent-facing token: drop spaces (``Heading 1`` -> ``Heading1``)."""
    # crosshair: off
    if type(uno_name) is not str:
        return ""
    return uno_name.replace(" ", "")


@deal.post(lambda result: isinstance(result, bool))
def xhtml_has_paragraph_autostyle(xhtml: str) -> bool:
    """True when body contains at least one paragraph-P<digits> autostyle class."""
    # crosshair: off
    if type(xhtml) is not str:
        return False
    match = _BODY_RE.search(xhtml)
    body = match.group(1) if match else _STYLE_BLOCK_RE.sub("", xhtml)
    return bool(_BODY_AUTOSTYLE_RE.search(body))


def xhtml_has_user_bookmark(xhtml: str) -> bool:
    """True when *xhtml* contains a bookmark anchor emitted by ``odf2xhtml`` (``<a id="..."/>``)."""
    # crosshair: off
    if type(xhtml) is not str or 'id="' not in xhtml:
        return False
    return bool(_USER_BOOKMARK_RE.search(xhtml))


# Direct paragraph overrides surfaced to the agent via ``data-lo-para`` so an agent can tell an
# indented block quote from body text, or verify an indent it had just set.
#
# Read from the flat-ODF sidecar, NOT from the XHTML CSS: an autostyle's XHTML rule is FLATTENED
# (base style + override merged, with no rule emitted for the base at all), so it cannot say which
# values were hand-set — reporting it would present a style's own indent as a direct override. The
# .fodt automatic style holds exactly the overrides and nothing inherited.
#
# Geometry, paragraph-level font, and paragraph colour are reported: a .docx reused as a model
# carries its font as a whole-paragraph override, which is precisely what makes an applied style
# look like it did nothing. fo:color is included so a centred red paragraph shows its red in
# data-lo-para, not only in char spans.
#
# On write, html_import_styles._para_writers() maps each name here onto a paragraph property after
# the style is set (full_document, beginning, end, position='before'/'after' block inserts, and
# whole-paragraph selection/search writes), except the font names and color in
# html_import_styles._READ_ONLY_PARA_NAMES, which arrive in warnings. A unit test fails when a name
# added here is in neither. Table cells and partial replacements do not apply
# data-lo-para.
# Range, selection and header reads copy paragraphs into a scratch document first, so
# range_copy._COPIED_PARA_PROPERTIES must hold every UNO property a writer sets; test_every_para_writer_property_is_copied_by_range_reads pins that.
# Range and selection reads also paint the five font and colour names through range_copy._PARA_LEVEL_CHAR_PROPERTIES.
# Not emitted as style="": the import reads style="" as a character override.
# ODF attribute -> CSS name, in emit order.
_FODT_OVERRIDE_ATTRS = (
    ("fo:margin-left", "margin-left"),
    ("fo:margin-right", "margin-right"),
    ("fo:margin-top", "margin-top"),
    ("fo:margin-bottom", "margin-bottom"),
    ("fo:text-indent", "text-indent"),
    ("fo:text-align", "text-align"),
    ("fo:line-height", "line-height"),
    ("fo:background-color", "background-color"),
    ("style:font-name", "font-family"),
    ("fo:font-family", "font-family"),
    ("fo:font-size", "font-size"),
    ("fo:font-weight", "font-weight"),
    ("fo:font-style", "font-style"),
    ("fo:color", "color"),
)

# Since LibreOffice 26.2 fo:text-align "start" and "end" are the direction-relative START and
# END. Earlier versions write LEFT and RIGHT that way (pXML_Para_Adjust_Enum in
# xmloff/source/style/adjushdl.cxx), so there they mean left and right.
_PRE_26_2_TEXT_ALIGN = {"start": "left", "end": "right"}
_GENERATOR_VERSION_RE = re.compile(r"<meta:generator>[^<]*?/(\d+)\.(\d+)")

_FODT_PARA_STYLE_RE = re.compile(
    r'<style:style\b([^>]*?)style:family="paragraph"([^>]*?)(?:/>|>(.*?)</style:style>)',
    re.IGNORECASE | re.DOTALL)
_FODT_AUTO_STYLES_RE = re.compile(
    r"<office:automatic-styles\b[^>]*>(.*?)</office:automatic-styles>",
    re.IGNORECASE | re.DOTALL,
)
_FODT_LIST_STYLE_DECL_RE = re.compile(r'<text:list-style\b[^>]*\bstyle:name="([^"]*)"', re.IGNORECASE)
_FODT_BODY_TEXT_RE = re.compile(r"<office:text\b[^>]*>(.*)</office:text>", re.IGNORECASE | re.DOTALL)
_FODT_LIST_WALK_RE = re.compile(
    r"<(/?)(table:table|text:list-item|text:list-header|text:list)(?=[\s/>])([^>]*?)(/?)>",
    re.IGNORECASE,
)
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:2806 (create-list-style) translates
# these characters to '_' when writing a list-item paragraph's class attribute.
_LIST_CLASS_TRANS = str.maketrans(".,;: %()[]/+\\", "_____________")


def _fodt_override_css(style_block: str, text_align: dict[str, str]) -> str:
    """CSS-ish ``prop: value`` list for one flat-ODF automatic paragraph style's own attributes."""
    # crosshair: off
    parts = []
    seen = set()
    for odf_attr, css_name in _FODT_OVERRIDE_ATTRS:
        if css_name in seen:
            continue
        m = re.search(r'\b%s="([^"]*)"' % re.escape(odf_attr), style_block)
        if not m:
            continue
        value = _html.unescape(m.group(1)).strip()
        if not value:
            continue
        if css_name == "text-align":
            value = text_align.get(value, value)
        parts.append("%s:%s" % (css_name, value))
        seen.add(css_name)
    return "; ".join(parts)


def parse_fodt_autostyles(fodt: str) -> tuple[dict[str, str], dict[str, str]]:
    # crosshair: off
    # FODT autostyle extraction over unbounded XML.
    parents: dict[str, str] = {}
    overrides: dict[str, str] = {}
    text = fodt if type(fodt) is str else ""
    gen = _GENERATOR_VERSION_RE.search(text)
    is_26_2_plus = gen is not None and (int(gen.group(1)), int(gen.group(2))) >= (26, 2)
    text_align = {} if is_26_2_plus else _PRE_26_2_TEXT_ALIGN
    for m in _FODT_PARA_STYLE_RE.finditer(text):
        head = m.group(1) + m.group(2)
        name = re.search(r'style:name="([^"]*)"', head)
        if not name or not _AUTOSTYLE_RE.match(name.group(1)):
            continue
        style_name = name.group(1)
        parent = re.search(r'style:parent-style-name="([^"]*)"', head)
        if parent:
            parents[style_name] = _html.unescape(parent.group(1))
        css = _fodt_override_css(head + (m.group(3) or ""), text_align)
        if css:
            overrides[style_name] = css
    return parents, overrides


def _fodt_auto_list_names(text: str) -> set[str]:
    # crosshair: off
    auto_lists: set[str] = set()
    for block in _FODT_AUTO_STYLES_RE.findall(text):
        for lm in _FODT_LIST_STYLE_DECL_RE.finditer(block):
            auto_lists.add(_html.unescape(lm.group(1)))
    return auto_lists


def parse_fodt_list_styles(fodt: str) -> dict[str, str]:
    """Map paragraph style and autostyle names in *fodt* to their named UNO list style.

    Skips automatic list styles declared inside ``<office:automatic-styles>`` (e.g. ``L1``
    from StarWriter HTML import, which are not in ``NumberingStyles``) and ``Outline``
    (Chapter Numbering). An autostyle whose own list style is automatic, ``Outline``, or
    empty maps to ``""``, so it does not inherit its parent's.
    """
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    auto_lists = _fodt_auto_list_names(text)
    result: dict[str, str] = {}
    for m in _FODT_PARA_STYLE_RE.finditer(text):
        head = m.group(1) + m.group(2)
        name_m = re.search(r'style:name="([^"]*)"', head)
        list_m = re.search(r'style:list-style-name="([^"]*)"', head)
        if not name_m or not list_m:
            continue
        raw_list = _html.unescape(list_m.group(1))
        style_name = _html.unescape(name_m.group(1))
        if not raw_list or raw_list == "Outline" or raw_list in auto_lists:
            # Record that this autostyle sets its own list-style-name so _rewrite_block does
            # not inherit a named list style from its parent style.
            if _AUTOSTYLE_RE.match(style_name):
                result[style_name] = ""
            continue
        uno_list = decode_lo_css_class_suffix(raw_list)
        result[style_name] = uno_list
        translated = style_name.translate(_LIST_CLASS_TRANS)
        if translated != style_name:
            result[translated] = uno_list
    return result


def parse_fodt_list_restarts(fodt: str) -> dict[int, int]:
    """Return ``{li_index: start_value}`` for body list items (outside tables) that restart numbering.

    An item restarts when its ``<text:list-item>`` carries ``text:start-value="N"`` (``N >= 1``),
    or when it opens a subsequent top-level ``<text:list>`` with a previously seen named
    ``text:style-name`` and neither ``text:continue-numbering="true"`` nor ``text:continue-list``.
    """
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    if "<text:list" not in text:
        return {}
    auto_lists = _fodt_auto_list_names(text)
    body_m = _FODT_BODY_TEXT_RE.search(text)
    body = _TRACKED_CHANGES_RE.sub("", body_m.group(1) if body_m else text)
    table_depth = 0
    item_index = 0
    seen_named: set[str] = set()
    list_stack: list[list[bool]] = []
    restarts: dict[int, int] = {}
    for m in _FODT_LIST_WALK_RE.finditer(body):
        closing = bool(m.group(1))
        tag = m.group(2).lower()
        attrs = m.group(3)
        self_close = bool(m.group(4))
        if tag == "table:table":
            if closing:
                table_depth = max(0, table_depth - 1)
            elif not self_close:
                table_depth += 1
            continue
        if table_depth > 0:
            continue
        if tag == "text:list":
            if closing:
                if list_stack:
                    list_stack.pop()
                continue
            style_m = re.search(r'text:style-name="([^"]*)"', attrs)
            raw_style = _html.unescape(style_m.group(1)) if style_m else ""
            is_named = bool(raw_style and raw_style != "Outline" and raw_style not in auto_lists)
            continues = bool(
                re.search(r'text:continue-numbering="true"|text:continue-list="[^"]+"', attrs)
            )
            restarts_first = bool(not list_stack and is_named and raw_style in seen_named and not continues)
            if not list_stack and is_named:
                seen_named.add(raw_style)
            if not self_close:
                list_stack.append([restarts_first])
        elif not closing:
            idx = item_index
            item_index += 1
            parent_restarts = False
            if list_stack and list_stack[-1][0]:
                parent_restarts = True
                list_stack[-1][0] = False
            sv_m = re.search(r'text:start-value="(\d+)"', attrs)
            if sv_m:
                sv = int(sv_m.group(1))
                if sv >= 1:
                    restarts[idx] = sv
            elif parent_restarts:
                restarts[idx] = 1
    return restarts


@dataclass(frozen=True)
class BookmarkRangeSpec:
    """End location of one ODF range bookmark relative to its ``<a id="..."/>`` start anchor.

    ``filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:3307`` drops ``text:bookmark-end``,
    so the flat-ODF sidecar supplies where each range bookmark ends: ``para_breaks`` block
    closings after the start paragraph, ``char_count`` visible characters into the ending
    paragraph (counted from the start anchor when ``para_breaks == 0``), and ``at_para_end``
    when no visible text follows ``text:bookmark-end`` in that paragraph.
    """

    para_breaks: int
    char_count: int
    at_para_end: bool


# Flat-ODF subtrees whose character data is not rendered as inline body text in XHTML.
_FODT_BOOKMARK_SKIP_TAGS = frozenset({
    "office:annotation",
    "office:binary-data",
    "svg:title",
    "svg:desc",
    "draw:object",
    "math:math",
    "text:sequence-decls",
    "text:user-field-decls",
    "text:variable-decls",
    "text:index-title-template",
    "text:table-of-content-source",
    "text:illustration-index-source",
    "text:table-index-source",
    "text:object-index-source",
    "text:alphabetical-index-source",
    "text:user-index-source",
    "text:bibliography-source",
})
_FODT_TEXT_NAME_RE = re.compile(r'\btext:name="([^"]*)"')
_FODT_TEXT_COUNT_RE = re.compile(r'\btext:c="(\d+)"')


@dataclass
class _OpenFodtBookmark:
    scope: tuple[int, int]
    para_breaks: int = 0
    char_count: int = 0


def parse_fodt_bookmark_ranges(fodt: str) -> dict[str, BookmarkRangeSpec]:
    """Extract end locations of non-empty range bookmarks from flat ODF *fodt*."""
    # crosshair: off
    if type(fodt) is not str or "<text:bookmark-end" not in fodt:
        return {}
    body_m = _FODT_BODY_TEXT_RE.search(fodt)
    body = _TRACKED_CHANGES_RE.sub("", body_m.group(1) if body_m else fodt)
    if "<text:bookmark-end" not in body:
        return {}

    # Track per-(frame_depth, note_depth) active bookmarks so text boxes and note bodies
    # do not shift character counts or paragraph breaks in the enclosing flow.
    frame_depth = 0
    note_depth = 0
    skip_depth = 0
    para_depth: dict[tuple[int, int], int] = {}
    active: dict[str, _OpenFodtBookmark] = {}
    closed_in_para: dict[tuple[int, int], list[str]] = {}
    finished: dict[str, BookmarkRangeSpec] = {}
    pos = 0

    def add_visible(scope: tuple[int, int], count: int) -> None:
        if count <= 0:
            return
        for entry in active.values():
            if entry.scope == scope:
                entry.char_count += count
        closed = closed_in_para.get(scope)
        if closed:
            for bm_name in closed:
                spec = finished[bm_name]
                finished[bm_name] = BookmarkRangeSpec(spec.para_breaks, spec.char_count, False)
            closed.clear()

    for m in _ODF_TAG_RE.finditer(body):
        scope = (frame_depth, note_depth)
        if skip_depth == 0 and para_depth.get(scope, 0) > 0 and m.start() > pos:
            chunk = body[pos:m.start()]
            if DELETED_MARK in chunk:
                chunk = chunk.replace(DELETED_MARK, "")
            if chunk:
                add_visible(scope, len(_html.unescape(chunk)))
        pos = m.end()
        close, tag, attrs, empty = m.groups()
        if skip_depth > 0:
            if not empty and tag in _FODT_BOOKMARK_SKIP_TAGS:
                skip_depth += -1 if close else 1
            continue
        if tag in _FODT_BOOKMARK_SKIP_TAGS:
            if not close and not empty:
                skip_depth = 1
            continue
        if tag == "draw:text-box":
            if not empty:
                frame_depth = max(0, frame_depth - 1) if close else frame_depth + 1
            continue
        if tag == "text:note-body":
            if not empty:
                note_depth = max(0, note_depth - 1) if close else note_depth + 1
            continue
        if tag in ("text:p", "text:h"):
            if close:
                para_depth[scope] = max(0, para_depth.get(scope, 0) - 1)
                closed_in_para.pop(scope, None)
                for entry in active.values():
                    if entry.scope == scope:
                        entry.para_breaks += 1
                        entry.char_count = 0
            elif empty:
                # body.xsl emits <p>&#160;</p> for an empty text:p, but drops an empty text:h.
                if tag == "text:p":
                    for entry in active.values():
                        if entry.scope == scope:
                            entry.para_breaks += 1
                            entry.char_count = 0
            else:
                para_depth[scope] = para_depth.get(scope, 0) + 1
            continue
        if close:
            continue
        if tag == "text:s" and para_depth.get(scope, 0) > 0:
            cnt_m = _FODT_TEXT_COUNT_RE.search(attrs)
            add_visible(scope, int(cnt_m.group(1)) if cnt_m else 1)
        elif tag == "text:tab" and para_depth.get(scope, 0) > 0:
            add_visible(scope, 1)
        elif tag == "text:line-break" and para_depth.get(scope, 0) > 0:
            # A trailing line break means bookmark-end is not at the end of the paragraph.
            closed = closed_in_para.get(scope)
            if closed:
                for bm_name in closed:
                    spec = finished[bm_name]
                    finished[bm_name] = BookmarkRangeSpec(spec.para_breaks, spec.char_count, False)
                closed.clear()
        elif tag == "text:bookmark-start":
            name_m = _FODT_TEXT_NAME_RE.search(attrs)
            if name_m:
                active[_html.unescape(name_m.group(1))] = _OpenFodtBookmark(scope)
        elif tag == "text:bookmark-end":
            name_m = _FODT_TEXT_NAME_RE.search(attrs)
            if name_m:
                bm_name = _html.unescape(name_m.group(1))
                entry = active.pop(bm_name, None)
                if entry is not None and entry.scope == scope and (entry.para_breaks > 0 or entry.char_count > 0):
                    finished[bm_name] = BookmarkRangeSpec(entry.para_breaks, entry.char_count, True)
                    closed_in_para.setdefault(scope, []).append(bm_name)
    return finished


@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], dict) and isinstance(result[1], dict))
def parse_style_block(xhtml: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(raw_map, norm_map)`` for every class rule in the ``<style>`` block(s).

    ``raw_map[class] = "decl; decl"`` (order preserved) is used to inline char overrides;
    ``norm_map[class] = "decl;decl"`` (sorted) is used to fingerprint autostyles.
    """
    # Style-block regex on unbounded XHTML hangs deep check.
    # crosshair: off
    raw_map = {}
    norm_map = {}
    text = xhtml if type(xhtml) is str else ""
    for block in _STYLE_BLOCK_RE.findall(text):
        for name, decl in _RULE_RE.findall(block):
            parts = [p.strip() for p in decl.split(";") if p.strip()]
            raw_map[name] = "; ".join(parts)
            norm_map[name] = ";".join(sorted(parts))
    return raw_map, norm_map


def _drop_trailing_empty_paragraphs(html: str) -> str:
    """Drop whitespace/``&nbsp;``-only ``<p>`` blocks at the very end (LO export ghost paras)."""
    # crosshair: off
    while True:
        new = _TRAILING_EMPTY_P_RE.sub("", html)
        if new == html:
            return html
        html = new


def inject_attr(start_tag: str, attr: str) -> str:
    """Insert *attr* (e.g. ``' data-lo-style="X"'``) just before the closing ``>`` of a tag."""
    # crosshair: off
    if start_tag.endswith("/>"):
        return start_tag[:-2].rstrip() + attr + "/>"
    if start_tag.endswith(">"):
        return start_tag[:-1].rstrip() + attr + ">"
    return start_tag + attr


def _attr_value(attrs: list[tuple[str, str | None]], key: str) -> str:
    # crosshair: off
    for k, v in attrs:
        if k == key:
            return v or ""
    return ""


class HtmlPassthroughParser(HTMLParser):
    _table_depth: int
    _out: list[str]

    def __init__(self) -> None:
        # crosshair: off
        HTMLParser.__init__(self, convert_charrefs=False)
        self._table_depth = 0
        self._out = []

    def handle_data(self, data: str) -> None:
        # crosshair: off
        self._out.append(data)

    def handle_entityref(self, name: str) -> None:
        # crosshair: off
        self._out.append("&%s;" % name)

    def handle_charref(self, name: str) -> None:
        # crosshair: off
        self._out.append("&#%s;" % name)

    def handle_comment(self, data: str) -> None:
        # crosshair: off
        self._out.append("<!--%s-->" % data)

    def result(self) -> str:
        # crosshair: off
        return "".join(self._out)


@dataclass
class _OpenBlock:
    tag: str
    start: int
    is_block: bool = True
    deleted: bool = False
    lost_child: bool = False


@dataclass
class _ActiveBookmark:
    name: str
    frame_depth: int
    start_out: int
    remaining_breaks: int
    remaining_chars: int
    at_para_end: bool


_LIST_LABEL_STYLE_RE = re.compile(r"display:block;float:(?:left|right);min-width:")
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:633-645 (createTabIndent) wraps text after
# a tab in <span style="position:absolute;left:...cm;"> when the paragraph has 1-2 tab stops.
_TAB_SPAN_STYLE_RE = re.compile(r"position:absolute;left:")
_HEADING_TAG_SET = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_PARA_CLOSE_TAGS = frozenset({"</p>", "</h1>", "</h2>", "</h3>", "</h4>", "</h5>", "</h6>"})
_CONTAINER_TAG_RE = re.compile(r"^</?(?:ul|ol|li|div)(?:\s[^>]*)?>$", re.IGNORECASE)
_RESET_NBSP_TAGS = BLOCK_TAGS | frozenset({"div", "table", "tr", "td", "th", "br", "hr", "ul", "ol"})


def _bookmark_end_tag(name: str) -> str:
    return '<span data-lo-bookmark-end="%s"/>' % _html.escape(name, quote=True)


def _is_odf_li_end(attrs: list[tuple[str, str | None]]) -> bool:
    return "odfLiEnd" in _attr_value(attrs, "class").split()


def _is_non_body_span(attrs: list[tuple[str, str | None]]) -> bool:
    cls = _attr_value(attrs, "class")
    if "annotation_style_by_filter" in cls.split():
        return True
    return bool(_LIST_LABEL_STYLE_RE.search(_attr_value(attrs, "style")))


def _advance_visible_index(data: str, pos: int, count: int) -> int:
    """Return index in *data* after consuming *count* characters excluding CR/LF."""
    if "\n" not in data and "\r" not in data:
        return pos + count
    i = pos
    seen = 0
    n = len(data)
    while i < n and seen < count:
        if data[i] not in ("\n", "\r"):
            seen += 1
        i += 1
    return i


def _insert_rescued_end(out: list[str], start_out: int, end_tag: str) -> int:
    """Place *end_tag* before the preceding paragraph close tag (never before *start_out*)."""
    idx = len(out) - 1
    while idx > start_out:
        token = out[idx].strip()
        if not token or _CONTAINER_TAG_RE.match(token):
            idx -= 1
            continue
        if token.lower() in _PARA_CLOSE_TAGS:
            out.insert(idx, end_tag)
            return idx
        break
    out.append(end_tag)
    return len(out) - 1


@final
class _BookmarkEndTracker:
    """Place ``<span data-lo-bookmark-end="..."/>`` markers using flat-ODF range specs."""

    def __init__(self, ranges: dict[str, BookmarkRangeSpec] | None) -> None:
        self._ranges: dict[str, BookmarkRangeSpec] = ranges or {}
        self._active: list[_ActiveBookmark] = []
        self._emitted: list[tuple[int, int, str]] = []
        self._frame_depth = 0
        self._skip_depth = 0
        self._skip_odf_li_nbsp = False
        self._pending_anchor: tuple[str, int] | None = None
        self._heading_just_opened = False
        self._in_heading_num_anchor = False

    def _activate(self, name: str, start_out: int) -> None:
        spec = self._ranges.get(name)
        if spec is None:
            return
        self._active.append(
            _ActiveBookmark(
                name=name,
                frame_depth=self._frame_depth,
                start_out=start_out,
                remaining_breaks=spec.para_breaks,
                remaining_chars=spec.char_count,
                at_para_end=spec.at_para_end,
            )
        )

    def _flush_ready(
        self,
        out: list[str],
        *,
        at_para_end: bool = False,
        insert_at: int | None = None,
    ) -> None:
        if not self._active:
            return
        done_indices: list[int] = []
        for idx, bm in enumerate(self._active):
            if bm.frame_depth != self._frame_depth or bm.remaining_breaks != 0:
                continue
            if at_para_end or (not bm.at_para_end and bm.remaining_chars <= 0):
                done_indices.append(idx)
        pos = insert_at
        for idx in reversed(done_indices):
            bm = self._active.pop(idx)
            end_tag = _bookmark_end_tag(bm.name)
            if pos is None:
                self._emitted.append((len(out), bm.start_out, end_tag))
                out.append(end_tag)
            else:
                self._emitted.append((pos, bm.start_out, end_tag))
                out.insert(pos, end_tag)
                pos += 1

    def _advance(self, count: int, out: list[str]) -> None:
        if not self._active or self._skip_depth > 0 or count <= 0:
            return
        for bm in self._active:
            if (
                bm.frame_depth == self._frame_depth
                and bm.remaining_breaks == 0
                and not bm.at_para_end
            ):
                bm.remaining_chars -= count
        self._flush_ready(out)

    def _li_end(self, out: list[str], insert_at: int) -> None:
        self._flush_ready(out, at_para_end=True, insert_at=insert_at)
        self._skip_odf_li_nbsp = True

    def _shift_indices(self, idx: int, block_stack: list[_OpenBlock]) -> None:
        """Shift stored ``out`` indices >= *idx* by +1 after inserting an element at *idx*."""
        for block in block_stack:
            if block.start >= idx:
                block.start += 1
        for bm in self._active:
            if bm.start_out >= idx:
                bm.start_out += 1
        self._emitted = [
            (
                out_idx + 1 if out_idx >= idx else out_idx,
                start_out + 1 if start_out >= idx else start_out,
                tag,
            )
            for out_idx, start_out, tag in self._emitted
        ]
        if self._pending_anchor is not None and self._pending_anchor[1] >= idx:
            self._pending_anchor = (self._pending_anchor[0], self._pending_anchor[1] + 1)

    def emit_text(self, data: str, out: list[str]) -> None:
        if not self._ranges:
            out.append(data)
            return
        self._pending_anchor = None
        if data.strip():
            self._heading_just_opened = False
        if not self._active or self._skip_depth > 0:
            if self._skip_odf_li_nbsp and data:
                self._skip_odf_li_nbsp = False
            out.append(data)
            return
        if self._skip_odf_li_nbsp:
            self._skip_odf_li_nbsp = False
            if data.startswith("\xa0"):
                out.append("\xa0")
                data = data[1:]
                if not data:
                    return
        # body.xsl:572,584,592 emits '\n' after tab spans and around <br/>; ignore CR/LF
        # when counting visible characters so mid-paragraph bookmark ends stay aligned.
        pos = 0
        n = len(data)
        while True:
            eligible = [
                bm for bm in self._active
                if bm.frame_depth == self._frame_depth
                and bm.remaining_breaks == 0
                and not bm.at_para_end
            ]
            if not eligible:
                break
            rem_vis = (n - pos) - data.count("\n", pos) - data.count("\r", pos)
            due = [bm.remaining_chars for bm in eligible if bm.remaining_chars <= rem_vis]
            if not due:
                break
            step = max(0, min(due))
            if step > 0:
                next_pos = _advance_visible_index(data, pos, step)
                out.append(data[pos:next_pos])
                pos = next_pos
                for bm in eligible:
                    bm.remaining_chars -= step
            self._flush_ready(out)
        if pos < n:
            out.append(data[pos:])
            rem_vis = (n - pos) - data.count("\n", pos) - data.count("\r", pos)
            if rem_vis > 0:
                for bm in self._active:
                    if (
                        bm.frame_depth == self._frame_depth
                        and bm.remaining_breaks == 0
                        and not bm.at_para_end
                    ):
                        bm.remaining_chars -= rem_vis

    def char_ref(self, *, is_nbsp: bool, out: list[str]) -> None:
        if not self._ranges:
            return
        self._pending_anchor = None
        self._heading_just_opened = False
        if self._skip_odf_li_nbsp and is_nbsp:
            self._skip_odf_li_nbsp = False
            return
        self._skip_odf_li_nbsp = False
        self._advance(1, out)

    def on_starttag(
        self,
        t: str,
        attrs: list[tuple[str, str | None]],
        out: list[str],
        *,
        tag_index: int,
        is_para_block: bool = False,
        enter_box: bool = False,
    ) -> None:
        if not self._ranges:
            return
        self._pending_anchor = None
        if enter_box:
            self._frame_depth += 1
        if t in _RESET_NBSP_TAGS:
            self._skip_odf_li_nbsp = False
        if t == "span":
            if _is_odf_li_end(attrs):
                self._li_end(out, tag_index)
            if self._skip_depth > 0 or self._in_heading_num_anchor or _is_non_body_span(attrs):
                self._skip_depth += 1
            self._heading_just_opened = False
            if self._skip_depth == 0 and _TAB_SPAN_STYLE_RE.search(_attr_value(attrs, "style")):
                self._advance(1, out)
            return
        if t == "a" and not _attr_value(attrs, "href"):
            bm_id = _attr_value(attrs, "id")
            if self._heading_just_opened and bm_id.startswith("a_"):
                self._in_heading_num_anchor = True
            elif bm_id in self._ranges:
                self._pending_anchor = (bm_id, tag_index)
        self._heading_just_opened = t in _HEADING_TAG_SET
        if is_para_block:
            self._flush_ready(out)

    def on_startendtag(
        self,
        t: str,
        attrs: list[tuple[str, str | None]],
        out: list[str],
        *,
        tag_index: int,
    ) -> None:
        if not self._ranges:
            return
        self._pending_anchor = None
        self._heading_just_opened = False
        if t == "span" and _is_odf_li_end(attrs):
            self._li_end(out, tag_index)
        if t == "a" and not _attr_value(attrs, "href"):
            bm_id = _attr_value(attrs, "id")
            if bm_id in self._ranges:
                self._activate(bm_id, tag_index)

    def on_endtag(self, t: str, *, exit_box: bool = False) -> None:
        if not self._ranges:
            return
        if t == "a":
            self._in_heading_num_anchor = False
            pending = self._pending_anchor
            self._pending_anchor = None
            if pending is not None:
                self._activate(pending[0], pending[1])
            return
        self._pending_anchor = None
        if t == "span" and self._skip_depth > 0:
            self._skip_depth -= 1
        if t in _RESET_NBSP_TAGS:
            self._skip_odf_li_nbsp = False
        if exit_box:
            self._frame_depth = max(0, self._frame_depth - 1)

    def block_closed(
        self,
        out: list[str],
        *,
        is_para_block: bool,
        deleted_from: int | None = None,
        block_stack: list[_OpenBlock] | None = None,
    ) -> None:
        if not self._ranges:
            return
        if deleted_from is not None:
            rescued: list[tuple[int, str]] = []
            kept_emitted: list[tuple[int, int, str]] = []
            for out_idx, start_out, end_tag in self._emitted:
                if out_idx < deleted_from:
                    kept_emitted.append((out_idx, start_out, end_tag))
                elif start_out < deleted_from:
                    rescued.append((start_out, end_tag))
            self._emitted = kept_emitted
            self._active = [bm for bm in self._active if bm.start_out < deleted_from]
            if is_para_block:
                still_active: list[_ActiveBookmark] = []
                for bm in self._active:
                    if bm.frame_depth == self._frame_depth and bm.remaining_breaks == 0:
                        rescued.append((bm.start_out, _bookmark_end_tag(bm.name)))
                        continue
                    if bm.frame_depth == self._frame_depth and bm.remaining_breaks > 0:
                        bm.remaining_breaks -= 1
                    still_active.append(bm)
                self._active = still_active
            stack = block_stack if block_stack is not None else []
            for i, (start_out, end_tag) in enumerate(rescued):
                idx = _insert_rescued_end(out, start_out, end_tag)
                if idx < len(out) - 1:
                    self._shift_indices(idx, stack)
                    for j in range(i + 1, len(rescued)):
                        if rescued[j][0] >= idx:
                            rescued[j] = (rescued[j][0] + 1, rescued[j][1])
                self._emitted.append((idx, start_out, end_tag))
            return
        if is_para_block:
            self._flush_ready(out, at_para_end=True)
            for bm in self._active:
                if bm.frame_depth == self._frame_depth and bm.remaining_breaks > 0:
                    bm.remaining_breaks -= 1


@final
class _SemanticTransformer(HtmlPassthroughParser):
    """Rewrite LO XHTML body into the agent-facing semantic HTML.

    Top-level paragraph blocks get ``data-lo-style="<compact token>"`` (named styles only;
    autostyles resolved by CSS fingerprint or omitted). Char overrides (``text-*`` classes)
    are inlined as ``style="..."``. Inside ``<table>`` the synthetic ``paragraph-*`` class is
    stripped (no leak) but no ``data-lo-style`` is emitted — cell styles are out of scope for
    v1 round-trip. Tags are re-emitted verbatim via ``get_starttag_text()``; only the
    attributes we change are rewritten with string ops.
    """

    _raw: dict[str, str]
    _autostyle_parents: dict[str, str]
    _autostyle_overrides: dict[str, str]
    _list_styles: dict[str, str]
    _list_restarts: dict[int, int]
    _list_paragraphs: list[tuple[str, str | None]]
    _bookmarks: _BookmarkEndTracker
    _restore_tabs: bool
    _li_index: int
    _list_para_index: int
    _list_ids_ok: bool
    _prev_char: str
    _colliding_tokens: set[str]
    _norm: dict[str, str]
    _open: list[str]
    _box_next: bool
    _block_stack: list[_OpenBlock]

    def __init__(
        self,
        raw_map: dict[str, str],
        norm_map: dict[str, str],
        autostyle_parents: dict[str, str] | None = None,
        autostyle_overrides: dict[str, str] | None = None,
        autostyle_list_styles: dict[str, str] | None = None,
        list_restarts: dict[int, int] | None = None,
        has_tabs: bool | None = None,
        list_paragraphs: list[tuple[str, str | None]] | None = None,
        bookmark_ranges: dict[str, BookmarkRangeSpec] | None = None,
    ) -> None:
        # crosshair: off
        super().__init__()
        self._raw = raw_map
        self._autostyle_parents = autostyle_parents or {}
        self._autostyle_overrides = autostyle_overrides or {}
        self._list_styles = autostyle_list_styles or {}
        self._list_restarts = list_restarts or {}
        self._list_paragraphs = list_paragraphs or []
        self._bookmarks = _BookmarkEndTracker(bookmark_ranges)
        self._restore_tabs = has_tabs is not False
        self._li_index = 0
        self._list_para_index = 0
        self._list_ids_ok = True
        self._prev_char = ""
        self._open = []
        self._box_next = False
        self._block_stack = []
        # Map a named paragraph rule's fingerprint -> list of its compact tokens.
        self._named_fingerprint: dict[str, list[str]] = {}
        # Map a compact token -> set of distinct UNO names that compact to it. When more than
        # one named style produces the same token (e.g. "Heading 1" and a literal "Heading1"),
        # the token is AMBIGUOUS and must not be emitted — see _colliding_tokens below.
        token_names: dict[str, set[str]] = {}
        for cls, norm in norm_map.items():
            if not cls.startswith("paragraph-"):
                continue
            suffix = cls[len("paragraph-"):]
            if _AUTOSTYLE_RE.match(suffix):
                continue
            name = _decode_css_class_suffix(suffix)
            token = compact_lo_style_name(name)
            self._named_fingerprint.setdefault(norm, []).append(token)
            token_names.setdefault(token, set()).add(name)
        # Tokens produced by >1 distinct named style collide: the write path could not tell
        # them apart, so we omit (write treats a missing token as the default body style)
        # rather than emit a token that would silently resolve to the wrong style.
        self._colliding_tokens = {t for t, names in token_names.items() if len(names) > 1}
        self._norm = norm_map

    def _paragraph_token(self, suffix: str) -> str | None:
        """Compact ``data-lo-style`` token for a ``paragraph-<suffix>`` class, or ``None``.

        For autostyles (``paragraph-Pn``) the flat-ODF parent map (when supplied) is
        authoritative: the XHTML export flattens the parent away, so the autostyle CSS often
        matches no named rule (the common case after a StarWriter HTML import), but the .fodt
        export keeps the parent and ``Pn`` is the same name in both exports — so the real style
        name is recovered. CSS fingerprint is the fallback when there is no FODT map.

        Whole-paragraph direct overrides travel separately in ``data-lo-para``;
        which properties a write applies, and on which targets, is described once
        in the comment above ``_FODT_OVERRIDE_ATTRS``.
        """
        # crosshair: off
        if _AUTOSTYLE_RE.match(suffix):
            # Authoritative: the flat-ODF parent of this autostyle (Pn -> named base).
            parent = self._autostyle_parents.get(suffix)
            if parent:
                token = compact_lo_style_name(decode_lo_css_class_suffix(parent))
                if token not in self._colliding_tokens:
                    return token
            # Fallback: resolve by CSS fingerprint against named rules.
            norm = self._norm.get("paragraph-" + suffix)
            matches = self._named_fingerprint.get(norm) if norm else None
            if matches and len(matches) == 1 and matches[0] not in self._colliding_tokens:
                return matches[0]
            return None  # not uniquely resolvable -> omit (write treats absence as body)
        token = compact_lo_style_name(_decode_css_class_suffix(suffix))
        if token in self._colliding_tokens:
            return None  # ambiguous compact token -> omit
        return token

    @property
    def list_ids_aligned(self) -> bool:
        """True when every list paragraph in the export matched the live body walk."""
        return self._list_ids_ok and self._list_para_index == len(self._list_paragraphs)

    def _rewrite_block(
        self,
        raw: str,
        attrs: list[tuple[str, str | None]],
        *,
        in_list: bool = False,
    ) -> str:
        # crosshair: off
        classes = _attr_value(attrs, "class")
        para_classes = _PARA_CLASS_RE.findall(classes)
        token = None
        para_css = ""
        suffix = None
        if para_classes and self._table_depth == 0:
            suffix = para_classes[0][len("paragraph-"):]
        elif in_list:
            # odf2xhtml body.xsl:2806 (create-list-style) writes a list paragraph's
            # style name as a bare class instead of paragraph-*.
            first_cls = classes.split(None, 1)[0] if classes.strip() else ""
            if first_cls:
                suffix = first_cls
        if suffix is not None:
            token = self._paragraph_token(suffix)
            # Only an autostyle (Pn) carries direct overrides — a plain named-style class
            # describes the style itself — and only the flat-ODF sidecar can say which values
            # those are, so without it nothing is reported rather than a guess.
            if _AUTOSTYLE_RE.match(suffix):
                para_css = self._autostyle_overrides.get(suffix, "")
        list_style = None
        if self._list_styles and in_list:
            for cls in classes.split():
                key = cls[len("paragraph-"):] if cls.startswith("paragraph-") else cls
                if key in self._list_styles:
                    list_style = self._list_styles[key] or None
                    break
                found = self._list_styles.get(self._autostyle_parents.get(key, ""))
                if found:
                    list_style = found
                    break
        list_id = None
        if in_list:
            idx = self._list_para_index
            self._list_para_index += 1
            if list_style and self._list_paragraphs:
                if idx >= len(self._list_paragraphs) or self._list_paragraphs[idx][0] != list_style:
                    self._list_ids_ok = False
                else:
                    list_id = self._list_paragraphs[idx][1]
        # Strip every paragraph-* class (top-level or cell) so it never leaks to the agent.
        raw = _strip_class_names(raw)
        if token:
            raw = inject_attr(raw, ' data-lo-style="%s"' % _html.escape(token, quote=True))
        if para_css:
            # ODF values are unescaped before this (a font name can contain "). Without
            # quote=True the injected attribute closes early and the tag is not well-formed.
            raw = inject_attr(raw, ' data-lo-para="%s"' % _html.escape(para_css, quote=True))
        if list_style:
            raw = inject_attr(raw, ' data-lo-list="%s"' % _html.escape(list_style, quote=True))
        if list_id:
            raw = inject_attr(raw, ' data-lo-list-id="%s"' % _html.escape(list_id, quote=True))
        return raw

    def _rewrite_span(self, raw: str, attrs: list[tuple[str, str | None]]) -> str:
        # crosshair: off
        classes = _attr_value(attrs, "class")
        names = classes.split()
        text_names = [c for c in names if c.startswith("text-")]
        if not text_names:
            return raw
        css_parts = [self._raw[c] for c in text_names if c in self._raw]
        remaining = [c for c in names if not c.startswith("text-")]
        raw = re.sub(r'\s+class=(["\']).*?\1', "", raw)
        ins = ""
        if css_parts:
            ins += ' style="%s"' % "; ".join(css_parts)
        if remaining:
            ins += ' class="%s"' % " ".join(remaining)
        return inject_attr(raw, ins) if ins else raw

    def handle_comment(self, data: str) -> None:
        # crosshair: off
        # filter/source/xslt/odf2xhtml/export/xhtml/body.xsl (draw:text-box) emits this comment
        # before the text-box div inside a frame wrapper (createDrawFrame2).
        if data.strip() == "Next 'div' was a 'draw:text-box'.":
            self._box_next = True
        super().handle_comment(data)

    def _in_frame_after_box(self) -> bool:
        # filter/source/xslt/odf2xhtml/export/xhtml/body.xsl (createDrawFrame2) has no svg:title
        # template, so a frame's title falls through as text in the wrapper after the text-box div closes.
        return bool(self._open and self._open[-1] == "after_box")

    def handle_data(self, data: str) -> None:
        # crosshair: off
        if self._in_frame_after_box():
            return
        if DELETED_MARK in data:
            # DELETED_MARK is a Unicode noncharacter (U+FDD0), assumed absent from live user text.
            # Skip ul/ol containers so the mark only drops the struck item/paragraph, not the whole list.
            for entry in reversed(self._block_stack):
                if entry.is_block and entry.tag not in ("ul", "ol"):
                    entry.deleted = True
                    break
            data = data.replace(DELETED_MARK, "")
            if not data:
                return
        if self._restore_tabs:
            data = _restore_exported_tabs(data, prev_char=self._prev_char)
        if data:
            self._prev_char = data[-1]
        self._bookmarks.emit_text(data, self._out)

    def handle_entityref(self, name: str) -> None:
        # crosshair: off
        if self._in_frame_after_box():
            return
        self._prev_char = "\xa0" if name == "nbsp" else "x"
        super().handle_entityref(name)
        self._bookmarks.char_ref(is_nbsp=(name == "nbsp"), out=self._out)

    def handle_charref(self, name: str) -> None:
        # crosshair: off
        if self._in_frame_after_box():
            return
        is_nbsp = name.lower() in ("160", "xa0")
        self._prev_char = "\xa0" if is_nbsp else "x"
        super().handle_charref(name)
        self._bookmarks.char_ref(is_nbsp=is_nbsp, out=self._out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # crosshair: off
        raw = self.get_starttag_text() or ("<%s>" % tag)
        t = tag.lower()
        enter_box = False
        if t in ("div", "span"):
            enter_box = self._box_next
            self._open.append("box" if self._box_next else "")
            self._box_next = False
        if t in _RESET_NBSP_TAGS:
            self._prev_char = ""
        # A list paragraph is a direct child of <li> outside tables; odf2xhtml emits it as
        # <p> or, when it holds a frame (e.g. an image), as a bare-class <div>. Frame
        # wrappers and paragraphs inside text frames sit deeper and are not list paragraphs.
        in_list_item = (
            self._table_depth == 0
            and bool(self._block_stack)
            and self._block_stack[-1].tag == "li"
        )
        is_para_block = False
        tag_html = raw
        if t == "table":
            self._table_depth += 1
        elif t in BLOCK_TAGS or (
            t == "div" and (in_list_item or _PARA_CLASS_RE.search(_attr_value(attrs, "class")))
        ):
            # A paragraph that holds a frame (an image) is exported as <div class="paragraph-X">:
            # it is one Writer paragraph, so it gets its data-lo-style like a <p>. Without it the
            # write side's positional styles would skip that paragraph and shift the next ones.
            if t == "li" and self._table_depth == 0:
                start_val = self._list_restarts.get(self._li_index)
                self._li_index += 1
                if start_val is not None:
                    raw = inject_attr(raw, ' data-lo-list-restart="%d"' % start_val)
            self._block_stack.append(_OpenBlock(t, len(self._out)))
            tag_html = self._rewrite_block(raw, attrs, in_list=in_list_item)
            is_para_block = t != "li"
        elif t in ("ul", "ol"):
            self._block_stack.append(_OpenBlock(t, len(self._out)))
        elif t == "div":
            # Track every div so an inner </div> cannot pop an outer <div class="paragraph-X"> early.
            self._block_stack.append(_OpenBlock(t, len(self._out), is_block=False))
        elif t == "span":
            tag_html = self._rewrite_span(raw, attrs)
        tag_index = len(self._out)
        self._out.append(tag_html)
        self._bookmarks.on_starttag(
            t,
            attrs,
            self._out,
            tag_index=tag_index,
            is_para_block=is_para_block,
            enter_box=enter_box,
        )

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # crosshair: off
        t = tag.lower()
        if t in ("div", "span") and self._box_next:
            self._box_next = False
            if self._open:
                self._open[-1] = "after_box"
        tag_index = len(self._out)
        self._out.append(self.get_starttag_text() or ("<%s/>" % tag))
        self._bookmarks.on_startendtag(t, attrs, self._out, tag_index=tag_index)

    def handle_endtag(self, tag: str) -> None:
        # crosshair: off
        t = tag.lower()
        if t == "a":
            self._out.append("</%s>" % tag)
            self._bookmarks.on_endtag("a")
            return
        if t in BLOCK_TAGS or t in ("div", "table", "tr", "td", "th", "ul", "ol"):
            self._prev_char = ""
        exit_box = False
        if t in ("div", "span") and self._open:
            closed = self._open.pop()
            if closed == "box":
                exit_box = True
                if self._open:
                    self._open[-1] = "after_box"
        self._bookmarks.on_endtag(t, exit_box=exit_box)
        if t == "table" and self._table_depth > 0:
            self._table_depth -= 1
        if self._block_stack and self._block_stack[-1].tag == t:
            entry = self._block_stack.pop()
            is_para_block = entry.is_block and entry.tag not in ("li", "ul", "ol")
            # Drop the block only at its end tag so inner spans and list labels go with it.
            # Propagating lost_child collapses an emptied <li>/<ul>/<ol> while keeping live empty lists.
            if entry.is_block and (
                entry.deleted or (entry.lost_child and not "".join(self._out[entry.start + 1:]).strip())
            ):
                del self._out[entry.start:]
                self._bookmarks.block_closed(
                    self._out,
                    is_para_block=is_para_block,
                    deleted_from=entry.start,
                    block_stack=self._block_stack,
                )
                if self._block_stack:
                    self._block_stack[-1].lost_child = True
                return
            if is_para_block:
                self._bookmarks.block_closed(self._out, is_para_block=True)
        self._out.append("</%s>" % tag)


def _strip_class_names(start_tag: str) -> str:
    """Remove class names matching _PARA_CLASS_RE from a start tag; drop the attr if it empties."""
    # crosshair: off
    def _sub(m: re.Match[str]) -> str:
        kept = [c for c in m.group(2).split() if not _PARA_CLASS_RE.fullmatch(c)]
        return (" class=%s%s%s" % (m.group(1), " ".join(kept), m.group(1))) if kept else ""

    return re.sub(r'\s+class=(["\'])(.*?)\1', _sub, start_tag)


_IMG_TITLE_TEXT_RE = re.compile(
    r'(<img\b[^>]*\balt="([^"]*)"[^>]*>(?:</p>)?)([^<]+)(?=</(?:span|div)>)'
)


# body.xsl (filter/source/xslt/odf2xhtml/export/xhtml) writes a newline after each field span, and
# the export writes a space right after a field as nbsp. Left alone, an import reads them as two spaces.
# The [^\s<&\xa0] lookahead keeps an nbsp before an entity or tag (e.g. "1 &amp; 2", "1 <b>of</b>"); it still does not grow.
_FIELD_BREAK_RE = re.compile(
    r'(<span title="[a-z-]+"(?:\s*/>|>[^<]*</span>))\n((?:\xa0|&nbsp;|&#160;)(?=[^\s<&\xa0]|<span title=))?'
)


def _drop_field_breaks(body: str) -> str:
    # crosshair: off
    return _FIELD_BREAK_RE.sub(lambda m: m.group(1) + (" " if m.group(2) else ""), body)


# xmloff/source/text/txtparae.cxx exportCharacterData starts rPrevCharIsSpace = true at
# paragraph start and only text characters reset it, not frame portions, so a space
# after any inline frame (whether at paragraph start or after a preceding space)
# becomes <text:s/> and common/body.xsl write-breakable-whitespace emits &#160;.
# The [^\s<&] lookahead keeps an nbsp before a tag, an entity, or a second space;
# only </span> (inline frame) wrappers match because after a <div> wrapper a plain
# space would be dropped as paragraph-start whitespace.
_FRAME_SPACE_RE = re.compile(r'(<img\b[^>]*>(?:</p>)?</span>)\xa0(?=[^\s<&])')


def _space_after_inline_frame(body: str) -> str:
    # crosshair: off
    return _FRAME_SPACE_RE.sub(r"\1 ", body)


def _drop_image_title_text(body: str) -> str:
    """Drop the duplicate title text LibreOffice's XHTML XSLT emits after <img>.

    filter/source/xslt/odf2xhtml/export/xhtml/body.xsl has no template for
    svg:title, so createDrawFrame2 prints the title as text after the image
    (alt holds the escaped form, body text the unescaped form).
    """
    # crosshair: off
    def _sub(match: re.Match[str]) -> str:
        if _html.unescape(match.group(2)) == _html.unescape(match.group(3)):
            return match.group(1)
        return match.group(0)

    return _IMG_TITLE_TEXT_RE.sub(_sub, body)


# filter/source/xslt/odf2xhtml/export/common/body.xsl:69 (template text:tab) calls
# write-breakable-whitespace(8), emitting four alternating U+00A0 / ASCII-space pairs.
# Requiring no preceding space/NBSP (including across inline tag boundaries via _prev_char)
# keeps mid-paragraph <text:s> runs (which start with ' '), and disallowing a trailing NBSP
# avoids splitting odd-length alternating runs. At paragraph start, xmloff
# (xmloff/source/text/txtparae.cxx:3757) writes 8*k leading spaces as <text:s text:c="8"/>
# with no literal first space, producing identical bytes: when the flat-ODF sidecar reports
# has_tabs=False this pass is skipped altogether; when the document also contains <text:tab>
# (or no sidecar ran), mapping 8*k leading spaces at paragraph start to '\t' is an accepted cost.
_EXPORT_TAB_RE = re.compile(r"(?<![ \xa0])((?:\xa0 ){4})+(?!\xa0)")


def _restore_exported_tabs(text: str, *, prev_char: str = "") -> str:
    # crosshair: off
    if "\xa0 " not in text:
        return text

    def _sub(m: re.Match[str]) -> str:
        if m.start() == 0 and prev_char in (" ", "\xa0"):
            return m.group(0)
        return "\t" * (len(m.group(0)) // 8)

    return _EXPORT_TAB_RE.sub(_sub, text)


def xhtml_to_semantic_html(
    full_xhtml: str,
    autostyle_parents: dict[str, str] | None = None,
    autostyle_overrides: dict[str, str] | None = None,
    autostyle_list_styles: dict[str, str] | None = None,
    *,
    list_restarts: dict[int, int] | None = None,
    has_tabs: bool | None = None,
    list_paragraphs: list[tuple[str, str | None]] | None = None,
    bookmark_ranges: dict[str, BookmarkRangeSpec] | None = None,
) -> str:
    """Convert raw LO ``XHTML Writer File`` output to the agent-facing semantic HTML.

    Single entry point: parse the ``<style>`` block, extract the body, inline char overrides,
    emit ``data-lo-style`` compact tokens for named paragraph styles, drop trailing ghost
    paragraphs. Pure string work — fully unit-testable without LibreOffice.

    *autostyle_parents* — ``{Pn: parent_style_name}``, *autostyle_overrides* —
    ``{Pn: css}``, *autostyle_list_styles* — ``{style: uno_list_style_name}``,
    *list_restarts* — ``{li_index: start_value}``, and *bookmark_ranges* —
    ``{name: BookmarkRangeSpec}``, all from the paired flat-ODF export.
    The parent recovers the base style name after a StarWriter write→read when the CSS
    fingerprint fails; overrides are emitted as ``data-lo-para``, named list styles on
    list items as ``data-lo-list``, restarts as ``data-lo-list-restart`` outside tables,
    and range bookmark ends as ``<span data-lo-bookmark-end="..."/>``.
    *has_tabs* is False when the flat-ODF sidecar contains no ``<text:tab``, skipping the
    8-char tab-run mapping so 8 leading spaces at paragraph start stay spaces.
    *list_paragraphs* — ``[(NumberingStyleName, ListId | None), ...]`` from the live body
    walk; non-default list ids are emitted as ``data-lo-list-id`` when aligned, or dropped
    for the whole read if the export has extra list items (e.g. frames or footnotes).
    """
    # crosshair: off
    raw_map, norm_map = parse_style_block(full_xhtml)
    m = _BODY_RE.search(full_xhtml or "")
    body = _drop_field_breaks(
        _space_after_inline_frame(
            _drop_image_title_text(m.group(1).strip() if m else (full_xhtml or ""))
        )
    )

    def run(paragraphs: list[tuple[str, str | None]] | None) -> _SemanticTransformer:
        tr = _SemanticTransformer(
            raw_map,
            norm_map,
            autostyle_parents,
            autostyle_overrides,
            autostyle_list_styles,
            list_restarts=list_restarts,
            has_tabs=has_tabs,
            list_paragraphs=paragraphs,
            bookmark_ranges=bookmark_ranges,
        )
        tr.feed(body)
        tr.close()
        return tr

    tr = run(list_paragraphs)
    # Lists in frames or footnotes add list items that the body walk does not see,
    # and a misaligned id would move an item into the wrong list.
    if list_paragraphs and not tr.list_ids_aligned:
        tr = run(None)
    out = _drop_trailing_empty_paragraphs(tr.result())
    return out.strip()


_ODF_TAG_RE = re.compile(r"<(/?)([\w.-]+:[\w.-]+)((?:\s[^<>]*?)?)(/?)>")
_TRACKED_CHANGES_RE = re.compile(r"<text:tracked-changes\b.*?</text:tracked-changes>", re.DOTALL)
_CHANGED_REGION_RE = re.compile(
    r'<text:changed-region\b[^<>]*?\btext:id="([^"]+)"[^<>]*>(.*?)</text:changed-region>',
    re.DOTALL,
)
_DELETION_BODY_RE = re.compile(r"<text:deletion>(.*?)</text:deletion>", re.DOTALL)
# A redline comment is a text:p inside office:change-info (XMLRedlineExport::WriteComment,
# xmloff/source/text/XMLRedlineExport.cxx), so it would count as one more deleted block.
_CHANGE_INFO_RE = re.compile(r"<office:change-info\b.*?</office:change-info>", re.DOTALL)
_CHANGE_ID_RE = re.compile(r'text:change-id="([^"]+)"')
_XML_ID_ATTR_RE = re.compile(r'\s+xml:id="[^"]*"')
_START_VALUE_ATTR_RE = re.compile(r'\s+text:start-value="[^"]*"')


@dataclass
class _DeletedBlock:
    name: str
    attrs: str
    has_content: bool = False


@dataclass
class _OpenTag:
    name: str
    attrs: str
    live: bool = False
    struck: bool = False
    slot: int | None = None


def _deleted_blocks(deletion: str) -> list[_DeletedBlock]:
    """Return top-level ``text:p`` / ``text:h`` blocks in *deletion*.

    Tracks nesting depth across ``table:table``, ``text:p``, and ``text:h`` so
    paragraphs inside tables, annotations, notes, or text boxes are not counted.
    """
    blocks: list[_DeletedBlock] = []
    current: _DeletedBlock | None = None
    depth = 0
    prev_end = 0
    for m in _ODF_TAG_RE.finditer(deletion):
        if current is not None and deletion[prev_end:m.start()].strip():
            current.has_content = True
        prev_end = m.end()
        close, name, attrs, empty = m.groups()
        if current is not None and not close and name.startswith("draw:"):
            current.has_content = True
        if name not in ("table:table", "text:p", "text:h"):
            continue
        if close:
            depth = max(0, depth - 1)
            if not depth:
                current = None
            continue
        if name in ("text:p", "text:h") and not depth:
            block = _DeletedBlock(name, attrs)
            blocks.append(block)
            if not empty:
                current = block
        if not empty:
            depth += 1
    return blocks


def expand_tracked_deletions(fodt: str) -> str | None:
    """Split deleted breaks and mark wholly struck paragraphs in flat ODF, or return None.

    ``SwXMLExport::exportDoc`` sets ``RedlineFlags::ShowInsert`` and ``odf2xhtml``
    ``body.xsl`` has no ``text:change`` rule, so XHTML export otherwise joins
    paragraphs across a multi-paragraph deletion. A deletion of *n* top-level
    blocks produces *n* - 1 breaks, each taking the deleted block's tag and style.
    Also puts ``DELETED_MARK`` in wholly struck paragraphs: an empty struck
    block cannot otherwise be told from a live blank one, so the transformer
    needs the mark to omit only the former.
    """
    # crosshair: off
    regions: dict[str, list[_DeletedBlock]] = {}
    for cid, region in _CHANGED_REGION_RE.findall(fodt):
        del_match = _DELETION_BODY_RE.search(region)
        if del_match:
            blocks = _deleted_blocks(_CHANGE_INFO_RE.sub("", del_match.group(1)))
            if blocks:
                regions[cid] = blocks
    if not regions:
        return None
    skip = iter([m.span() for m in _TRACKED_CHANGES_RE.finditer(fodt)])
    span = next(skip, None)
    out: list[str] = []
    pos = 0
    scan = 0
    changed = False
    stack: list[_OpenTag] = []

    def finish(tag: _OpenTag) -> None:
        nonlocal changed
        if tag.struck and tag.slot is not None and not tag.live:
            out[tag.slot] = DELETED_MARK
            changed = True

    for m in _ODF_TAG_RE.finditer(fodt):
        while span and m.start() >= span[1]:
            span = next(skip, None)
        if span and m.start() >= span[0]:
            scan = m.end()
            continue
        if fodt[scan:m.start()].strip():
            for t in stack:
                t.live = True
        scan = m.end()
        close, name, attrs, empty = m.groups()
        if not close and name.startswith("draw:"):
            for t in stack:
                t.live = True
        if close:
            closed = stack.pop()
            finish(closed)
            # When a deletion crosses between text:h and text:p, the split block's tag name differs;
            # otherwise the copy is malformed, fails to load, and the fallback shows struck text.
            if closed.name != name:
                out.append(fodt[pos:m.start()] + "</%s>" % closed.name)
                pos = m.end()
            continue
        if not empty:
            if name in ("text:p", "text:h"):
                # Mark before any text:a: odf2xhtml builds an outline href from link text,
                # and a marked link would be counted by _put_outline_urls.
                out.append(fodt[pos:m.end()])
                pos = m.end()
                slot = len(out)
                out.append("")
                stack.append(_OpenTag(name, attrs, slot=slot))
            else:
                stack.append(_OpenTag(name, attrs))
            continue
        if name != "text:change":
            continue
        para = next((i for i in reversed(range(len(stack))) if stack[i].name in ("text:p", "text:h")), None)
        cid_match = _CHANGE_ID_RE.search(attrs)
        cid_blocks = regions.get(cid_match.group(1)) if cid_match else None
        if para is None or not cid_blocks:
            continue
        # A paragraph in a list item becomes a new item, so it keeps its number.
        top = para - 1 if para > 0 and stack[para - 1].name == "text:list-item" else para
        out.append(fodt[pos:m.start()] if len(cid_blocks) > 1 else fodt[pos:m.end()])
        pos = m.end()
        lead = stack[para].live
        stack[para].struck = True
        for i, block in enumerate(cid_blocks[1:], start=1):
            changed = True
            out.extend("</%s>" % t.name for t in reversed(stack[top:]))
            finish(stack[para])
            stack[para] = _OpenTag(block.name, block.attrs)
            for idx, t in enumerate(stack[top:], start=top):
                cleaned = _XML_ID_ATTR_RE.sub("", t.attrs)
                if idx != para:
                    cleaned = _START_VALUE_ATTR_RE.sub("", cleaned)
                out.append("<%s%s>" % (t.name, cleaned))
                if idx == para:
                    stack[para].slot = len(out)
                    out.append("")
            if i < len(cid_blocks) - 1 or block.has_content or lead:
                stack[para].struck = True
    return "".join(out) + fodt[pos:] if changed else None


# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl skips <text:section text:display="none">;
# XMLSectionExport::ExportRegularSectionStart (xmloff/source/text/XMLSectionExport.cxx) writes
# text:display="condition" when IsVisible is false, which odf2xhtml leaks into HTML as literal
# "display:condition; ".
_HIDDEN_SECTION_DISPLAY_RE = re.compile(
    r'(<text:section\b[^<>]*?)\s+text:display="(?:none|condition)"([^<>]*>)',
)


def show_hidden_sections(fodt: str) -> str:
    """Strip ``text:display="none|condition"`` from ``<text:section>`` open tags in flat ODF."""
    return _HIDDEN_SECTION_DISPLAY_RE.sub(r"\1\2", fodt)


def drop_tracked_changes(fodt: str) -> str:
    """Remove every ``<text:tracked-changes>`` block from flat ODF.

    ODF keeps deleted text only inside these blocks
    (``xmloff/source/text/XMLRedlineExport.cxx`` ``ExportChangedRegion``), so a
    document loaded from the result has none of it. Body change markers stay
    and load as plain text.
    """
    return _TRACKED_CHANGES_RE.sub("", fodt)


# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl has no template for these elements, so their
# svg:title and text come out without a wrapper. draw:custom-shape and draw:g are dropped whole
# (common/body.xsl), and draw:frame gets a wrapper (createDrawFrame).
_BARE_SHAPES = frozenset("draw:" + n for n in (
    "rect", "line", "polyline", "polygon", "regular-polygon", "path", "circle", "ellipse",
    "connector", "caption", "measure", "control"))
_EMPTY_DRAW_LINK_RE = re.compile(r"<draw:a\b[^<>]*>\s*</draw:a>")
_MATH_OBJECT_RE = re.compile(r"\s*<math\b")


def _exportable_drawing(name: str, attrs: str, body: str) -> str:
    # shapeexport.cxx writes title, events and glue points before the text.
    text_at = body.find("<text:")
    if name == "draw:object" or text_at < 0 or not re.sub(r"<[^<>]*>", "", body[text_at:]).strip():
        return ""
    return "<draw:frame%s><draw:text-box>%s</draw:text-box></draw:frame>" % (attrs, body[text_at:])


def simplify_drawings(fodt: str) -> str:
    """Rewrite bare shapes with text as text-box frames and drop empty shapes and non-math OLE objects.

    Non-math ``draw:object`` elements are dropped whole (keeping any sibling ``draw:image``
    preview) because the reloaded copy holds a real OLE object and LibreOffice writes its
    metadata again on export, so trimming only metadata cannot work. Nesting depth is
    counted because an embedded Writer document can hold its own ``draw:object``.
    """
    # crosshair: off
    out: list[str] = []
    pos = 0
    name = ""
    attrs = ""
    start = 0
    end = 0
    depth = 0
    for m in _ODF_TAG_RE.finditer(fodt):
        close, tag, tag_attrs, empty = m.groups()
        if depth:
            if tag == name and not empty:
                depth += -1 if close else 1
            if depth:
                continue
            out.extend((fodt[pos:start], _exportable_drawing(name, attrs, fodt[end:m.start()])))
            pos = m.end()
        elif close:
            continue
        elif tag in _BARE_SHAPES or (
            tag == "draw:object" and not empty and not _MATH_OBJECT_RE.match(fodt, m.end())
        ):
            name, attrs, start, end = tag, tag_attrs, m.start(), m.end()
            if empty:
                out.append(fodt[pos:start])
                pos = end
            else:
                depth = 1
    if not out:
        return fodt
    return _EMPTY_DRAW_LINK_RE.sub("", "".join(out) + fodt[pos:])
