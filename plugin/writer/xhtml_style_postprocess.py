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
#   - named paragraph styles  -> data-lo-style="<compact token>" (space-free unless two styles compact to the same token)
#   - direct character overrides (text-* synthetic classes) -> inline style="..."
#   - synthetic paragraph-* autostyle classes (P1, P2, ...) -> name from FODT Pn->parent map
#     (when supplied), else CSS fingerprint, else omitted
#
# v1 limitations (see docs/writer/html-style-model-plan.md#v1-limitations-shipped):
#   - Whole-paragraph Para* overrides in data-lo-para: on write, the geometry properties
#     (alignment, margins, indent, line-height), background-color, char-background, and
#     highlight (CharHighlight, when no run in the paragraph carries its own background)
#     round-trip on full_document, beginning, end, position='before'/'after' block inserts, and
#     whole-paragraph selection and search replacements with Track Changes on or off.
#     Paragraph-level font properties, color, underline and letter spacing (PARA_TEXT_NAMES)
#     are imported as inline CSS on the block. Table cells have those as style="", and take no
#     other data-lo-para; partial replacements do not apply the rest of it either. Read reports
#     geometry, paragraph font, fo:color, underline and letter spacing in data-lo-para from the
#     flat-ODF sidecar (see parse_fodt_autostyles): the XHTML CSS is flattened and cannot tell
#     an override from an inherited value.
#   - Inside <table>: paragraph-* classes stripped; no data-lo-style (cell styles out of scope).
#   - Colliding compact tokens (two UNO names -> same space-free token): read emits exact
#     names so both round-trip; write prefers exact match before compact matching.
#
# No UNO / no model access in this module — string pipeline only.
from __future__ import annotations

import html as _html
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, NamedTuple, TypeVar, final

from plugin.framework.deal_shim import deal
from plugin.framework.html_stripper import HTML_TAG_RE

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence

# Block tags that carry a paragraph style (read) and that produce exactly one paragraph on
# import (write, where each consumes one positional data-lo-style slot). <div> is excluded:
# LibreOffice never emits a paragraph style on a <div>, and on write a <div> is a transparent
# container, not a paragraph. Counting it would consume a data-lo-style slot that no paragraph owns.
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre"}

_STYLE_BLOCK_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.DOTALL | re.IGNORECASE)
# Style class names may contain any Unicode letter SvXMLUnitConverter::encodeStyleName leaves raw
# (xmloff/source/core/xmluconv.cxx:843-895), never whitespace or CSS selector punctuation.
_RULE_RE = re.compile(r"\.([^\s\"'{},;:.]+)\s*\{([^}]*)\}")
_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", re.DOTALL | re.IGNORECASE)
# Unicode noncharacter carried as text through the scratch copy, outside the math placeholder range (U+E000+).
DELETED_MARK = "\ufdd0"
# Space/NBSP-only trailing <p> (excludes \t so a tab-only paragraph is never dropped).
_EMPTY_P_BODY = r"<p\b[^>]*>(?:[ \n\r]|&nbsp;|&#160;|&#xa0;|\xa0)*</p>"
_SOLE_EMPTY_P_RE = re.compile(r"^\s*" + _EMPTY_P_BODY + r"\s*$", re.IGNORECASE)
_TABLE_TRAILING_EMPTY_P_RE = re.compile(r"(</table>)\s*" + _EMPTY_P_BODY + r"\s*$", re.IGNORECASE)
_BODY_AUTOSTYLE_RE = re.compile(
    r'(?:^|[\s"\'])(?:paragraph-P\d+|P\d+_border(?:Start|Sides|End))(?=[\s"\'])'
)
_BODY_TEXT_AUTOSTYLE_RE = re.compile(r'\bclass=(["\'])(?:[^"\']*\s)?text-[^\s"\']+')
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:738-755 emits bare <style>_borderStart/Sides/End
# (no paragraph- prefix) for adjacent paragraphs with merged top/bottom borders.
_BORDER_SUFFIXES = ("_borderStart", "_borderSides", "_borderEnd")
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:3299 emits text:bookmark and
# text:bookmark-start as an empty <a id="..."/> without href, distinct from heading
# anchors (<a id="a_..."><span>...</span></a>) and footnote links (<a href="#ftnN">).
_USER_BOOKMARK_RE = re.compile(
    r'<a\b(?![^>]*\bhref=)[^>]*\bid="[^"]*"[^>]*(?:/>|>\s*</a>)',
    re.IGNORECASE,
)
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:550,633-680,809-818 emits this exact
# inline style on a tabHandling <span> when the paragraph's own style defines 1 or 2 tab stops.
_TAB_SPAN_STYLE_RE = re.compile(
    r"^position:absolute;left:(?:NaN|-?(?:\d+(?:\.\d+)?|\.\d+))cm;"
    r"(?:text-align:(?:left|right|center|justify);)?$"
)
# Single source of truth for backslash sequences expanded on write (expand_escapes) and TeX
# openers (html_math_segment) that must be protected as &#92; when emitted from existing text.
LITERAL_BACKSLASH_ENTITY = "&#92;"
PROSE_ESCAPE_MAP: dict[str, str] = {"n": "\n", "t": "\t"}
_TEX_ESCAPE_OPENERS = ("(", "[")
_LITERAL_ESCAPE_RE = re.compile(
    r"\\(?=[" + "".join(re.escape(ch) for ch in (*PROSE_ESCAPE_MAP, *_TEX_ESCAPE_OPENERS)) + "])"
)
_BACKSLASH_ENTITY_RE = re.compile(r"&#(?:92|[xX]0*5[cC]);")
_NON_INLINE_TAGS = BLOCK_TAGS | frozenset({
    "div", "table", "thead", "tbody", "tfoot", "tr", "td", "th", "colgroup", "col",
    "ul", "ol", "br", "hr", "img", "math",
})
TAG_BODY = r'(?:"[^"]*"|\'[^\']*\'|[^>"\'])*'
_BALANCED_TAG_RES = {
    "div": re.compile(r"<div\b" + TAG_BODY + r">|</div\s*>", re.IGNORECASE),
    "span": re.compile(r"<span\b" + TAG_BODY + r">|</span\s*>", re.IGNORECASE),
}


def matching_tag_end(html: str, tag: str, start_pos: int, depth: int = 1) -> int | None:
    """Return the end offset of the closing tag matching an already-open *tag* at *depth*."""
    for match in _BALANCED_TAG_RES[tag].finditer(html, start_pos):
        token = match.group(0)
        if token.startswith("</"):
            depth -= 1
            if depth == 0:
                return match.end()
        elif not token[:-1].rstrip().endswith("/"):
            depth += 1
    return None


def escape_literal_backslashes(text: str) -> str:
    """Escape literal ``\\`` before prose-escape or TeX-opener characters as ``&#92;``."""
    # crosshair: off
    if "\\" not in text:
        return text
    return _LITERAL_ESCAPE_RE.sub(LITERAL_BACKSLASH_ENTITY, text)


def decode_backslash_entities(text: str) -> str:
    """Reverse ``escape_literal_backslashes`` (``&#92;`` / ``&#x5c;`` -> ``\\``) for search needles."""
    # crosshair: off
    if "&#" not in text:
        return text
    return _BACKSLASH_ENTITY_RE.sub(r"\\", text)


# SvXMLUnitConverter::encodeStyleName (xmloff/source/core/xmluconv.cxx:880-894) valid categories.
_ODF_STYLE_START_CATS = frozenset(("Lu", "Ll", "Lt", "Lo", "Nl"))
_ODF_STYLE_CONT_CATS = frozenset(("Mn", "Me", "Mc", "Lm", "Nd"))
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:738,2806,2936 translates these 13 characters
# to '_' after SvXMLUnitConverter::encodeStyleName has encoded the ODF style name.
_STYLE_CLASS_TRANS = str.maketrans(".,;: %()[]/\\+", "_____________")
# filter/source/xslt/odf2xhtml/export/common/body.xsl:30-36 (tdf#75837 sanitize-id) keeps only
# ASCII alphanumerics and '_'; earlier LibreOffice versions used a 17-character translate().
_XHTML_ID_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_XHTML_ID_LEGACY_TRANS = str.maketrans("\n&<>.,;: %()[]/\\+", "_" * 17)
_XHTML_ID_MAX_BAD = 50


@deal.post(lambda result: isinstance(result, str))
def encode_odf_style_name(name: str) -> str:
    """Encode a UNO style name the way ``SvXMLUnitConverter::encodeStyleName`` does.

    Mirrors ``xmloff/source/core/xmluconv.cxx:829-930``: iterates UTF-16 code units,
    keeping valid XML name characters raw and escaping every other unit as
    ``_<lowercase-hex>_`` (astral characters become a surrogate escape pair).
    """
    # UTF-16 encode and per-code-unit loop over unbounded input
    # crosshair: off
    if type(name) is not str:
        return ""
    raw = name.encode("utf-16-le", "surrogatepass")
    out: list[str] = []
    for pos in range(0, len(raw), 2):
        c = raw[pos] | (raw[pos + 1] << 8)
        idx = pos >> 1
        if c < 0x00FF:
            valid = (
                (0x0041 <= c <= 0x005A)
                or (0x0061 <= c <= 0x007A)
                or (0x00C0 <= c <= 0x00D6)
                or (0x00D8 <= c <= 0x00F6)
                or (0x00F8 <= c <= 0x00FE)
                or (idx > 0 and (0x0030 <= c <= 0x0039 or c in (0x00B7, 0x002D, 0x002E)))
            )
        elif (0xF900 <= c <= 0xFFFE) or (0x20DD <= c <= 0x20E0):
            valid = False
        elif (0x02BB <= c <= 0x02C1) or c in (0x0559, 0x06E5, 0x06E6):
            valid = True
        elif c == 0x0387:
            valid = idx > 0
        else:
            cat = unicodedata.category(chr(c))
            valid = cat in _ODF_STYLE_START_CATS or (idx > 0 and cat in _ODF_STYLE_CONT_CATS)
        out.append(chr(c) if valid else f"_{c:x}_")
    encoded = "".join(out)
    return name if len(encoded) > 0x7FFF else encoded


def encode_css_style_suffix(name: str) -> str:
    """Encode a UNO style name the way ``odf2xhtml`` writes its CSS class suffix."""
    return encode_odf_style_name(name).translate(_STYLE_CLASS_TRANS)


def _sanitize_xhtml_id(text: str) -> str:
    # Mirrors LibreOffice 26.8+ common/body.xsl:30-36 (tdf#75837 sanitize-id):
    # XSLT translate($input, $bad, substring('_'*50, 1, string-length($bad))) maps each
    # non-safe character to '_' if its first occurrence in $bad is below index 50, else drops it.
    bad = [ch for ch in text if ch not in _XHTML_ID_SAFE]
    if not bad:
        return text
    first_idx: dict[str, int] = {}
    for idx, ch in enumerate(bad):
        if ch not in first_idx:
            first_idx[ch] = idx
    return "".join(
        ch if ch in _XHTML_ID_SAFE else ("_" if first_idx[ch] < _XHTML_ID_MAX_BAD else "")
        for ch in text
    )


def encode_xhtml_id(name: str, *, legacy: bool = False) -> str:
    """Encode a UNO object, section, or bookmark name as ``common/body.xsl`` writes ``id``/``href``.

    With ``legacy=False`` (default), mirrors LibreOffice 26.8+ ``common/body.xsl`` ``sanitize-id``
    (tdf#75837). With ``legacy=True``, applies the pre-26.8 17-character ``translate()`` plus
    the ``a_`` prefix for a leading ``1``-``9``.
    """
    if type(name) is not str or not name:
        return ""
    if legacy:
        mapped = name.translate(_XHTML_ID_LEGACY_TRANS)
        return ("a_" + mapped) if "1" <= name[0] <= "9" else mapped
    # XPath boolean(number(substring(., 1, 1))) is true for ASCII '1'-'9' (not '0').
    prefixed = ("a_" + name) if "1" <= name[0] <= "9" else name
    return _sanitize_xhtml_id(prefixed)


def build_xhtml_id_map(names: Iterable[str]) -> dict[str, list[str]]:
    """Map every filter-emitted XHTML ``id`` / fragment form back to matching real UNO names.

    Indexes both the LibreOffice 26.8+ ``sanitize-id`` form and the pre-26.8 17-character
    ``translate()`` form, plus the exact real name, so read/lookup works across LibreOffice
    versions and detects collisions (list length > 1) instead of silently picking one.
    """
    mapping: dict[str, list[str]] = {}
    for name in dict.fromkeys(names):
        if not name:
            continue
        keys = dict.fromkeys((encode_xhtml_id(name), encode_xhtml_id(name, legacy=True), name))
        for key in keys:
            mapping.setdefault(key, []).append(name)
    return mapping


def has_xhtml_id_collision(names: Iterable[str]) -> bool:
    """True when two distinct names encode to the same XHTML id."""
    seen: set[str] = set()
    for name in dict.fromkeys(names):
        if not name:
            continue
        encoded = encode_xhtml_id(name)
        if encoded in seen:
            return True
        seen.add(encoded)
    return False


def ambiguous_css_style_odf_names(names: Iterable[str]) -> dict[str, set[str]]:
    """Return ``{css_suffix: {odf_name, ...}}`` for CSS suffixes shared by >1 real style name."""
    by_css: dict[str, set[str]] = {}
    for name in dict.fromkeys(names):
        if not name:
            continue
        by_css.setdefault(encode_css_style_suffix(name), set()).add(encode_odf_style_name(name))
    return {css: odfs for css, odfs in by_css.items() if len(odfs) > 1}


def _strip_border_suffix(cls: str) -> str | None:
    for bsuf in _BORDER_SUFFIXES:
        if cls.endswith(bsuf) and len(cls) > len(bsuf):
            return cls[:-len(bsuf)]
    return None


def _has_para_class(classes: str) -> bool:
    return any(
        c.startswith("paragraph-") or _strip_border_suffix(c) is not None
        for c in classes.split()
    )


@deal.post(lambda result: isinstance(result, str) and " " not in result)
def compact_lo_style_name(uno_name: str) -> str:
    """Agent-facing token: drop spaces (``Heading 1`` -> ``Heading1``)."""
    # String replacement over unbounded input
    # crosshair: off
    if type(uno_name) is not str:
        return ""
    return uno_name.replace(" ", "")


def _xhtml_body_for_scan(xhtml: str) -> str:
    # crosshair: off
    match = _BODY_RE.search(xhtml)
    return match.group(1) if match else _STYLE_BLOCK_RE.sub("", xhtml)


@deal.post(lambda result: isinstance(result, bool))
def xhtml_has_paragraph_autostyle(xhtml: str) -> bool:
    """True when body contains at least one paragraph-P<digits> autostyle class."""
    # Regex search over unbounded XHTML
    # crosshair: off
    if type(xhtml) is not str:
        return False
    return bool(_BODY_AUTOSTYLE_RE.search(_xhtml_body_for_scan(xhtml)))


def xhtml_has_text_autostyle(xhtml: str) -> bool:
    """True when body contains any ``text-*`` character-style class.

    Includes named character styles as well as ``text-T<digits>`` autostyles, because
    named character styles can carry strikethrough that ``odf2xhtml`` drops and only the
    flat-ODF sidecar knows.
    """
    # Regex search over unbounded XHTML
    # crosshair: off
    if type(xhtml) is not str:
        return False
    return bool(_BODY_TEXT_AUTOSTYLE_RE.search(_xhtml_body_for_scan(xhtml)))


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
# Geometry, paragraph-level font, paragraph colour, underline and letter spacing are reported: a .docx reused
# as a model carries its font as a whole-paragraph override, which is precisely what makes an applied style
# look like it did nothing. fo:color is included so a centred red paragraph shows its red in data-lo-para, not
# only in char spans.
#
# On write, html_import_styles._para_writers() maps each name here onto a paragraph property after
# the style is set (full_document, beginning, end, position='before'/'after' block inserts, and
# whole-paragraph selection/search writes), except PARA_TEXT_NAMES, which the import applies as
# inline CSS. A unit test fails when a name added here is in neither. Table cells and partial
# replacements do not apply the rest of data-lo-para.
# Range, selection and header reads copy paragraphs into a scratch document first, so
# range_copy._COPIED_PARA_PROPERTIES or range_copy._PARA_LEVEL_CHAR_PROPERTIES must hold every UNO property a writer sets; test_every_para_writer_property_is_copied_by_range_reads pins that.
# Range and selection reads also paint paragraph-level font, colour, and background properties
# through range_copy._PARA_LEVEL_CHAR_PROPERTIES.
# Not emitted as style="": the import reads style="" as a character override.
# ODF attribute -> CSS name, in emit order. Paragraph-properties vs text-properties are scanned
# separately because fo:background-color on <style:paragraph-properties> is ParaBackColor while
# fo:background-color on <style:text-properties> is CharBackColor or CharHighlight
# (xmloff/source/text/txtprmap.cxx:200,301; txtexppr.cxx:1159-1174).
_FODT_PARA_OVERRIDE_ATTRS = (
    ("fo:margin-left", "margin-left"),
    ("fo:margin-right", "margin-right"),
    ("fo:margin-top", "margin-top"),
    ("fo:margin-bottom", "margin-bottom"),
    ("fo:text-indent", "text-indent"),
    ("fo:text-align", "text-align"),
    ("fo:line-height", "line-height"),
    ("fo:background-color", "background-color"),
)
_FODT_TEXT_OVERRIDE_ATTRS = (
    ("fo:background-color", "char-background"),
    ("style:font-name", "font-family"),
    ("fo:font-family", "font-family"),
    ("fo:font-size", "font-size"),
    ("fo:font-weight", "font-weight"),
    ("fo:font-style", "font-style"),
    ("fo:color", "color"),
    ("fo:letter-spacing", "letter-spacing"),
    ("style:text-underline-style", "text-decoration"),
)
_FODT_OVERRIDE_ATTRS = _FODT_PARA_OVERRIDE_ATTRS + _FODT_TEXT_OVERRIDE_ATTRS
# The text formatting of a whole paragraph. Writes import it as inline CSS on the block, where a
# span inside keeps its own value.
PARA_TEXT_NAMES = frozenset(
    {"font-family", "font-size", "font-weight", "font-style", "color", "letter-spacing", "text-decoration"}
)
READ_PARA_NAMES: frozenset[str] = frozenset(css for _odf, css in _FODT_OVERRIDE_ATTRS) | frozenset({"highlight"})
_CHAR_BG_DECL_RE = re.compile(r"\bchar-background:([^;]+)")

# Since LibreOffice 26.2 fo:text-align "start" and "end" are the direction-relative START and
# END. Earlier versions write LEFT and RIGHT that way (pXML_Para_Adjust_Enum in
# xmloff/source/style/adjushdl.cxx), so there they mean left and right.
_PRE_26_2_TEXT_ALIGN = {"start": "left", "end": "right"}
_GENERATOR_VERSION_RE = re.compile(r"<meta:generator>[^<]*?/(\d+)\.(\d+)")

def _fodt_style_re(family: str) -> re.Pattern[str]:
    return re.compile(
        rf'<style:style\b([^>]*?)style:family="{re.escape(family)}"([^>]*?)(?:/>|>(.*?)</style:style>)',
        re.IGNORECASE | re.DOTALL,
    )


_FODT_PARA_STYLE_RE = _fodt_style_re("paragraph")
_FODT_TEXT_STYLE_RE = _fodt_style_re("text")
_FODT_FONT_FACE_RE = re.compile(r'<style:font-face\b[^>]*\bstyle:name="([^"]*)"[^>]*\bsvg:font-family="([^"]*)"', re.IGNORECASE)
_FODT_PARA_PROPS_RE = re.compile(r"<style:paragraph-properties\b[^>]*>", re.IGNORECASE)
_FODT_TEXT_PROPS_RE = re.compile(r"<style:text-properties\b[^>]*>", re.IGNORECASE)
_FODT_LINE_THROUGH_RE = re.compile(r'\bstyle:text-line-through-style="([^"]*)"', re.IGNORECASE)
_FODT_CASE_RE = re.compile(r'\bfo:(font-variant|text-transform)="([^"]*)"', re.IGNORECASE)
_FODT_UNDERLINE_RE = re.compile(r'\bstyle:text-underline-(style|type|width)="([^"]*)"', re.IGNORECASE)
_FODT_DISPLAY_RE = re.compile(r'\btext:display="([^"]*)"', re.IGNORECASE)
# ODF underline style -> CSS text-decoration-style (xmloff/source/style/undlihdl.cxx:57-78).
_UNDERLINE_STYLE_CSS = {
    "dotted": "dotted",
    "dash": "dashed",
    "long-dash": "dashed",
    "dot-dash": "dashed",
    "dot-dot-dash": "dashed",
    "wave": "wavy",
    "small-wave": "wavy",
}
_FODT_FONT_FAMILY_RE = re.compile(r'\bfo:font-family="([^"]*)"', re.IGNORECASE)
_TEXT_DECORATION_DECL_RE = re.compile(r"(^|;\s*)(text-decoration\s*:\s*)([^;]+)", re.IGNORECASE)
_FODT_NAMED_STYLES_RE = re.compile(
    r"<office:styles\b[^>]*>(.*?)</office:styles>",
    re.IGNORECASE | re.DOTALL,
)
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
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:2809-2818 (create-list-style) writes
# the list level's indent as style="margin-(left|right):<n>cm;" on every list paragraph.
# StarWriter HTML import turns a non-zero value into direct ParaLeftMargin on write-back;
# real direct paragraph indents travel in data-lo-para instead.
_LIST_INDENT_STYLE_RE = re.compile(r'\s+style=(["\'])margin-(?:left|right):[^"\']*;?\1')
_FODT_SECTION_NAME_RE = re.compile(r'<text:section\b[^>]*\btext:name="([^"]*)"', re.IGNORECASE)
_FODT_PARA_WALK_RE = re.compile(
    r"<(/?)(table:table|text:note|text:p|text:h)(?=[\s/>])([^>]*?)(/?)>",
    re.IGNORECASE,
)


class ListParagraphMeta(NamedTuple):
    """Live UNO list metadata for one body list paragraph, in document order."""

    num_style: str  # Named UNO NumberingStyleName, or "" for an automatic list style.
    list_id: str | None = None  # Non-default ListId, or any ListId for an automatic list.
    level: int = 0  # 0-based UNO NumberingLevel (0..9).
    is_number: bool = True  # False for unnumbered entries / list headers (text:list-header).
    restart: int | None = None  # Explicit restart start-value when FODT omits text:start-value.


def para_text_css(para_css: str) -> str:
    """The declarations of *para_css* (a ``data-lo-para`` value) that format the paragraph's text."""
    return "; ".join(d.strip() for d in para_css.split(";") if d.partition(":")[0].strip().lower() in PARA_TEXT_NAMES)


def _fodt_override_css(style_block: str, text_align: dict[str, str], font_families: dict[str, str]) -> str:
    """CSS-ish ``prop: value`` list for one flat-ODF automatic paragraph style's own attributes."""
    # crosshair: off
    para_block = " ".join(_FODT_PARA_PROPS_RE.findall(style_block))
    text_block = " ".join(_FODT_TEXT_PROPS_RE.findall(style_block))
    parts: list[str] = []
    seen: set[str] = set()
    for attrs, target in (
        (_FODT_PARA_OVERRIDE_ATTRS, para_block),
        (_FODT_TEXT_OVERRIDE_ATTRS, text_block),
    ):
        if not target:
            continue
        for odf_attr, css_name in attrs:
            if css_name in seen:
                continue
            m = re.search(r'\b%s="([^"]*)"' % re.escape(odf_attr), target)
            if not m:
                continue
            value = _html.unescape(m.group(1)).strip()
            if not value:
                continue
            if css_name == "text-decoration":
                # ``none`` is not written because LibreOffice's CSS import also clears strikethrough
                # on it (ParseCSS1_text_decoration, sw/source/filter/html/svxcss1.cxx), so an
                # underline removed by hand from an underlined style is not reported.
                if value == "none":
                    continue
                # HTML import takes one underline kind, so double, wave and the others become single.
                value = "underline"
            if css_name == "text-align":
                value = text_align.get(value, value)
            if odf_attr == "style:font-name":
                value = font_families.get(value, value)
            parts.append("%s:%s" % (css_name, value))
            seen.add(css_name)
    return "; ".join(parts)


_V = TypeVar("_V")


def _own_or_inherited(name: str, own: dict[str, _V], parents: dict[str, str]) -> _V | None:
    """Value *name* sets in *own*, or the nearest parent's, or None."""
    seen: set[str] = set()
    cur: str | None = name
    while cur and cur not in seen:
        seen.add(cur)
        value = own.get(cur)
        if value is not None:
            return value
        cur = parents.get(cur)
    return None


def _fodt_text_props(text: str, family: str) -> Iterator[tuple[bool, str, str | None, str]]:
    """Yield ``(is_automatic, name, parent name, text-properties tag)`` per *family* style of a flat ODF document."""
    style_re = _FODT_TEXT_STYLE_RE if family == "text" else _FODT_PARA_STYLE_RE
    for is_auto, section_re in ((False, _FODT_NAMED_STYLES_RE), (True, _FODT_AUTO_STYLES_RE)):
        for block in section_re.findall(text):
            for m in style_re.finditer(block):
                head = m.group(1) + m.group(2)
                name_m = re.search(r'style:name="([^"]*)"', head)
                if not name_m:
                    continue
                parent_m = re.search(r'style:parent-style-name="([^"]*)"', head)
                props_m = _FODT_TEXT_PROPS_RE.search(m.group(3) or "")
                yield (
                    is_auto,
                    _html.unescape(name_m.group(1)),
                    _html.unescape(parent_m.group(1)) if parent_m else None,
                    props_m.group(0) if props_m else "",
                )


def _parse_fodt_line_through_sets(
    fodt: str,
    *,
    family: str,
    include_named: bool,
) -> tuple[set[str], set[str]]:
    """Return ``(struck, explicit_none)`` style names in *family* from *fodt*."""
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    if "style:text-line-through-style" not in text:
        return set(), set()
    own_lt: dict[str, bool] = {}
    parents: dict[str, str] = {}
    candidates: list[str] = []
    for is_auto, style_name, parent, text_props in _fodt_text_props(text, family):
        if parent is not None:
            parents[style_name] = parent
        lt_m = _FODT_LINE_THROUGH_RE.search(text_props)
        if lt_m:
            val = _html.unescape(lt_m.group(1)).strip().lower()
            if val:
                own_lt[style_name] = val != "none"
        if is_auto or include_named:
            candidates.append(style_name)
    struck: set[str] = set()
    unstruck: set[str] = set()
    for style_name in candidates:
        # Three states: struck (True), explicitly unstruck via own or inherited value (False),
        # or unspecified (None), which keeps inheriting the paragraph's strike.
        resolved = _own_or_inherited(style_name, own_lt, parents)
        if resolved:
            struck.add(style_name)
            if include_named:
                struck.add(style_name.translate(_STYLE_CLASS_TRANS))
        elif resolved is False:
            unstruck.add(style_name)
            if include_named:
                unstruck.add(style_name.translate(_STYLE_CLASS_TRANS))
    return struck, unstruck


def parse_fodt_text_line_through_sets(fodt: str) -> tuple[set[str], set[str]]:
    """Return ``(struck, explicit_none)`` text style names (``T*`` and named character styles).

    ``odf2xhtml`` (``filter/source/xslt/odf2xhtml/export/common/styles/style_mapping_css.xsl:265``)
    matches ``@svg:strikethrough-position`` instead of ``@style:text-line-through-style``, so it
    emits an empty rule for ODF strikethrough text styles.
    """
    # crosshair: off
    return _parse_fodt_line_through_sets(fodt, family="text", include_named=True)


def parse_fodt_para_line_through(fodt: str) -> set[str]:
    """Return automatic and named paragraph style names (e.g. ``{"P1", "StrikePara"}``) whose FODT sets line-through.

    Same ``odf2xhtml`` omission as ``parse_fodt_text_line_through_sets``
    (``style_mapping_css.xsl:265``): paragraph-level strikethrough is dropped from CSS.
    """
    # crosshair: off
    return _parse_fodt_line_through_sets(fodt, family="paragraph", include_named=True)[0]


def add_css(css: str, decl: str) -> str:
    return f"{css.rstrip('; ')}; {decl}" if css else decl


def _case_css(text_props: str) -> str:
    """CSS for the small caps or letter case a text-properties tag sets, or "" when it sets none.

    ``CharCaseMap`` is written as ``fo:font-variant`` for small caps and ``fo:text-transform`` for the
    other cases (xmloff/source/text/txtprmap.cxx), and each says ``normal`` or ``none`` for no change.
    """
    values = {name: _html.unescape(value) for name, value in _FODT_CASE_RE.findall(text_props)}
    if values.get("font-variant") == "small-caps":
        return "font-variant:small-caps"
    transform = values.get("text-transform", "none")
    if transform != "none":
        return f"text-transform:{transform}"
    return "text-transform:none" if values else ""


def _underline_kind_css(text_props: str) -> str | None:
    """CSS for a non-plain underline on a text-properties tag, ``""`` for plain/none, or ``None`` if unset.

    Returning ``""`` instead of ``None`` for an explicit plain or ``none`` underline lets a child
    character style stop inheriting a parent's double or bold underline while keeping nothing extra
    in the emitted CSS. ``odf2xhtml`` (``style_mapping_css.xsl:222-239``) writes every non-``none``
    underline as plain ``text-decoration:underline``. ``style:text-underline-type="double"`` takes
    priority over a bold width (``xmloff/source/style/undlihdl.cxx:302``).
    """
    values = {name.lower(): _html.unescape(value).strip().lower() for name, value in _FODT_UNDERLINE_RE.findall(text_props)}
    if not values:
        return None
    if values.get("style") == "none":
        return ""
    parts: list[str] = []
    if values.get("type") == "double":
        parts.append("text-decoration-style:double")
    elif style := _UNDERLINE_STYLE_CSS.get(values.get("style", "")):
        parts.append(f"text-decoration-style:{style}")
    if values.get("width") in ("bold", "thick"):
        parts.append("text-decoration-thickness:2px")
    return "; ".join(parts)


def _display_none_css(text_props: str) -> str:
    """``display:none`` when a text-properties tag hides its paragraph, else ``""``."""
    m = _FODT_DISPLAY_RE.search(text_props)
    return "display:none" if m and _html.unescape(m[1]).strip().lower() == "none" else ""


def parse_fodt_text_case(fodt: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return small-caps, letter-case, non-plain underline-kind, and hidden-paragraph CSS for ``(text styles, automatic paragraph styles)``.

    ``odf2xhtml`` has no rule for ``fo:font-variant``, ``fo:text-transform``, or underline style,
    type, and width (``style_mapping_css.xsl``), and drops paragraph-level ``text:display="none"``.
    Named paragraph styles are left out: ``data-lo-style`` brings theirs back.
    """
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    if (
        _FODT_CASE_RE.search(text) is None
        and _FODT_UNDERLINE_RE.search(text) is None
        and _FODT_DISPLAY_RE.search(text) is None
    ):
        return {}, {}
    own_case: dict[str, str] = {}
    own_underline: dict[str, str] = {}
    parents: dict[str, str] = {}
    names: list[str] = []
    for _is_auto, name, parent, text_props in _fodt_text_props(text, "text"):
        if parent is not None:
            parents[name] = parent
        if css := _case_css(text_props):
            own_case[name] = css
        if (underline := _underline_kind_css(text_props)) is not None:
            own_underline[name] = underline
        names.append(name)
    spans: dict[str, str] = {}
    for name in names:
        parts = [
            p
            for p in (_own_or_inherited(name, own_case, parents), _own_or_inherited(name, own_underline, parents))
            if p
        ]
        if parts:
            spans[name] = spans[name.translate(_STYLE_CLASS_TRANS)] = "; ".join(parts)
    paras: dict[str, str] = {}
    for is_auto, name, _parent, text_props in _fodt_text_props(text, "paragraph"):
        if is_auto:
            css = "; ".join(
                p
                for p in (_case_css(text_props), _underline_kind_css(text_props), _display_none_css(text_props))
                if p
            )
            if css:
                paras[name] = css
    return spans, paras


def parse_fodt_text_fonts(fodt: str) -> dict[str, str]:
    """Return ``font-family`` CSS for text styles that name their font with ``fo:font-family``.

    LibreOffice writes ``fo:font-family`` without ``style:font-name`` for a font absent from
    the document's font list; ``odf2xhtml`` (``style_mapping_css.xsl:241``) matches only
    ``@style:font-name``, so the export drops the font.
    """
    # crosshair: off
    if "fo:font-family=" not in fodt:
        return {}
    own: dict[str, str] = {}
    parents: dict[str, str] = {}
    names: list[str] = []
    for _is_auto, name, parent, props in _fodt_text_props(fodt, "text"):
        if parent is not None:
            parents[name] = parent
        if "style:font-name=" in props:
            # Named styles carry style:font-name beside fo:font-family
            # (XMLTextExportPropertySetMapper::ContextFontFilter, xmloff/source/text/txtexppr.cxx:278-305);
            # odf2xhtml already writes that font, and the empty value stops a child from adding it again.
            own[name] = ""
        elif family := _FODT_FONT_FAMILY_RE.search(props):
            if value := _html.unescape(family.group(1)).strip():
                own[name] = "font-family:" + _html.escape(value, quote=False).replace('"', "&quot;")
        names.append(name)
    fonts: dict[str, str] = {}
    for name in names:
        if inherited := _own_or_inherited(name, own, parents):
            fonts[name] = fonts[name.translate(_STYLE_CLASS_TRANS)] = inherited
    return fonts


_TEXT_COLOR_RE = re.compile(r"(?:^|;)\s*color\s*:")


def parse_fodt_automatic_color(fodt: str) -> tuple[set[str], set[str]]:
    """Return ``(automatic text styles that set the automatic color, paragraph styles with another color)``.

    ``odf2xhtml`` has no rule for ``style:use-window-font-color``, so text that is black again in a
    colored heading or link would read, and be written back, in the color around it.
    """
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    if 'style:use-window-font-color="true"' not in text:
        return set(), set()
    automatic = {
        name for is_auto, name, _parent, props in _fodt_text_props(text, "text")
        if is_auto and 'style:use-window-font-color="true"' in props
    }
    own: dict[str, bool] = {}
    parents: dict[str, str] = {}
    names: list[str] = []
    for _is_auto, name, parent, props in _fodt_text_props(text, "paragraph"):
        names.append(name)
        if parent is not None:
            parents[name] = parent
        if 'style:use-window-font-color="true"' in props:
            own[name] = False
        elif color := re.search(r'\bfo:color="([^"]*)"', props):
            own[name] = color[1] != "#000000"
    colored = {name for name in names if _own_or_inherited(name, own, parents)}
    return automatic, colored | {name.translate(_STYLE_CLASS_TRANS) for name in colored}


def _merge_no_line_through_css(css: str) -> str:
    """Emit ``text-decoration:none`` to cancel a struck enclosing block or span, keeping any other decoration after it."""
    # crosshair: off
    m = _TEXT_DECORATION_DECL_RE.search(css)
    if m is None:
        return f"{css}; text-decoration:none" if css else "text-decoration:none"
    val = m.group(3).strip()
    if val.lower().startswith("none"):
        return f"{css[:m.start(3)]}none{css[m.end(3):]}"
    return f"text-decoration:none; {css}"


def _merge_line_through_css(css: str) -> str:
    """Add ``line-through`` to a CSS declaration list without dropping existing decorations."""
    # crosshair: off
    m = _TEXT_DECORATION_DECL_RE.search(css)
    if m is None:
        return f"{css}; text-decoration:line-through" if css else "text-decoration:line-through"
    val = m.group(3).strip()
    if "line-through" in val.lower():
        return css
    if val.lower().startswith("none"):
        new_val = "line-through"
    else:
        bang = re.search(r"\s*!\s*important\s*$", val, re.IGNORECASE)
        if bang:
            new_val = f"{val[:bang.start()].rstrip()} line-through{val[bang.start():]}"
        else:
            new_val = f"{val} line-through"
    return f"{css[:m.start(3)]}{new_val}{css[m.end(3):]}"


def parse_fodt_autostyles(fodt: str) -> tuple[dict[str, str], dict[str, str]]:
    """Extract automatic paragraph styles from ``<office:automatic-styles>`` in *fodt*.

    Scoped to ``<office:automatic-styles>`` so a user-defined named style called ``P1``
    in ``<office:styles>`` is never mistaken for an automatic style.
    """
    # crosshair: off
    # FODT autostyle extraction over unbounded XML.
    parents: dict[str, str] = {}
    overrides: dict[str, str] = {}
    text = fodt if type(fodt) is str else ""
    gen = _GENERATOR_VERSION_RE.search(text)
    is_26_2_plus = gen is not None and (int(gen.group(1)), int(gen.group(2))) >= (26, 2)
    text_align = {} if is_26_2_plus else _PRE_26_2_TEXT_ALIGN
    # style:font-name names a <style:font-face>, which is "Arial1" for a second face of Arial.
    font_families = {_html.unescape(face): _html.unescape(family) for face, family in _FODT_FONT_FACE_RE.findall(text)}
    for block in _FODT_AUTO_STYLES_RE.findall(text):
        for m in _FODT_PARA_STYLE_RE.finditer(block):
            head = m.group(1) + m.group(2)
            name = re.search(r'style:name="([^"]*)"', head)
            if not name:
                continue
            style_name = _html.unescape(name.group(1))
            parent = re.search(r'style:parent-style-name="([^"]*)"', head)
            if parent:
                parents[style_name] = _html.unescape(parent.group(1))
            css = _fodt_override_css(head + (m.group(3) or ""), text_align, font_families)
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


def parse_fodt_list_styles(
    fodt: str,
    numbering_styles: Iterable[str] | None = None,
) -> dict[str, str]:
    """Map paragraph style and autostyle names in *fodt* to their named UNO list style.

    Skips automatic list styles declared inside ``<office:automatic-styles>`` (e.g. ``L1``
    from StarWriter HTML import, which are not in ``NumberingStyles``) and ``Outline``
    (Chapter Numbering). An autostyle whose own list style is automatic, ``Outline``, or
    empty maps to ``""``, so it does not inherit its parent's. When *numbering_styles* is
    provided, each ODF ``style:list-style-name`` is resolved by encoding the real UNO
    names with ``encode_odf_style_name`` and looking it up in that map.
    """
    # crosshair: off
    text = fodt if type(fodt) is str else ""
    auto_lists = _fodt_auto_list_names(text)
    odf_to_list = (
        {encode_odf_style_name(n): n for n in numbering_styles if n}
        if numbering_styles is not None
        else None
    )
    result: dict[str, str] = {}
    sections: list[tuple[bool, str]] = [
        (False, block) for block in _FODT_NAMED_STYLES_RE.findall(text)
    ] + [
        (True, block) for block in _FODT_AUTO_STYLES_RE.findall(text)
    ]
    for is_auto, block in sections:
        for m in _FODT_PARA_STYLE_RE.finditer(block):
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
                if is_auto:
                    result[style_name] = ""
                continue
            uno_list = odf_to_list.get(raw_list) if odf_to_list is not None else raw_list
            if not uno_list:
                continue
            result[style_name] = uno_list
            translated = style_name.translate(_STYLE_CLASS_TRANS)
            if translated != style_name:
                result.setdefault(translated, uno_list)
    return result


def parse_fodt_outline_numbered_styles(fodt: str) -> frozenset[str]:
    """Return named paragraph styles in *fodt* that take their numbering from Outline or a parent.

    ``XMLStyleExport::exportStyle`` (``xmloff/source/style/styleexp.cxx``) omits
    ``style:list-style-name`` on a style set to the chapter-numbering rule (``Outline``) and
    on a style with its own non-empty outline level (1–10) whose parent sets numbering, and
    writes ``style:list-style-name=""`` on a style with an outline level and no numbering
    (while direct ``OutlineLevel=0`` exports ``style:default-outline-level=""`` and skips the
    branch). So a named style with a non-empty ``style:default-outline-level`` and no
    ``style:list-style-name`` is treated as numbered. It over-approximates (an ancestor may
    set ``""`` directly); the write side clears numbering only when the paragraph is actually
    numbered.
    """
    # Regex search over unbounded XML
    # crosshair: off
    result: set[str] = set()
    for block in _FODT_NAMED_STYLES_RE.findall(fodt):
        for m in _FODT_PARA_STYLE_RE.finditer(block):
            head = m.group(1) + m.group(2)
            if (
                re.search(r'style:default-outline-level="[1-9]', head)
                and "style:list-style-name=" not in head
            ):
                name_m = re.search(r'style:name="([^"]*)"', head)
                if name_m:
                    result.add(_html.unescape(name_m.group(1)))
    return frozenset(result)


def parse_fodt_section_names(fodt: str) -> list[str]:
    """Return ``text:section/@text:name`` values in body order (outside tracked deletions)."""
    text = fodt if type(fodt) is str else ""
    if "<text:section" not in text:
        return []
    body_m = _FODT_BODY_TEXT_RE.search(text)
    body = _TRACKED_CHANGES_RE.sub("", body_m.group(1) if body_m else text)
    return [_html.unescape(m.group(1)) for m in _FODT_SECTION_NAME_RE.finditer(body)]


def parse_fodt_ambiguous_para_styles(
    fodt: str,
    ambiguous_css_to_odf: dict[str, set[str]],
) -> dict[str, list[str]]:
    """Return per-colliding-CSS-suffix ODF ``text:style-name`` sequences for body blocks.

    Used only when two named styles encode to the same XHTML CSS suffix (e.g. ``Art.25.Text``
    and ``Art%Text`` both become ``Art_25_Text``), where flat ODF still distinguishes them.
    """
    if not ambiguous_css_to_odf or type(fodt) is not str:
        return {}
    odf_to_css = {odf: css for css, odfs in ambiguous_css_to_odf.items() for odf in odfs}
    body_m = _FODT_BODY_TEXT_RE.search(fodt)
    body = _TRACKED_CHANGES_RE.sub("", body_m.group(1) if body_m else fodt)
    table_depth = 0
    note_depth = 0
    result: dict[str, list[str]] = {}
    for m in _FODT_PARA_WALK_RE.finditer(body):
        closing, tag, attrs, self_close = bool(m.group(1)), m.group(2).lower(), m.group(3), bool(m.group(4))
        if tag == "table:table":
            if closing:
                table_depth = max(0, table_depth - 1)
            elif not self_close:
                table_depth += 1
            continue
        if tag == "text:note":
            if closing:
                note_depth = max(0, note_depth - 1)
            elif not self_close:
                note_depth += 1
            continue
        if closing or table_depth > 0 or note_depth > 0:
            continue
        style_m = re.search(r'text:style-name="([^"]*)"', attrs)
        if not style_m:
            continue
        odf_name = _html.unescape(style_m.group(1))
        css = odf_to_css.get(odf_name)
        if css is not None:
            result.setdefault(css, []).append(odf_name)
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
                if bm_name in active:
                    popped = active.pop(bm_name)
                    if popped.scope == scope and (popped.para_breaks > 0 or popped.char_count > 0):
                        finished[bm_name] = BookmarkRangeSpec(popped.para_breaks, popped.char_count, True)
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
    """Drop an empty trailing ``<p>`` only when it is the sole block (blank doc) or Writer's mandatory post-table ghost."""
    # crosshair: off
    if _SOLE_EMPTY_P_RE.match(html):
        return ""
    return _TABLE_TRAILING_EMPTY_P_RE.sub(r"\1", html)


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
    _raw_pos: int

    def __init__(self) -> None:
        # crosshair: off
        HTMLParser.__init__(self, convert_charrefs=False)
        self._table_depth = 0
        self._out = []
        self._raw_pos = 0

    # html/parser.py goahead() calls handle_entityref/handle_charref before
    # updatepos(i, k), so _raw_pos holds the '&' index in self.rawdata. goahead()
    # trims self.rawdata to rawdata[i:] on exit, so _raw_pos must reset to 0.
    def goahead(self, end: bool) -> None:
        # crosshair: off
        self._raw_pos = 0
        HTMLParser.goahead(self, end)

    def updatepos(self, i: int, j: int) -> int:
        # crosshair: off
        self._raw_pos = HTMLParser.updatepos(self, i, j)
        return self._raw_pos

    def _raw_entity(self, prefix: str, name: str) -> str:
        # crosshair: off
        # HTMLParser strips any trailing ';' from entity/charref names; keep it only if present.
        end = self._raw_pos + len(prefix) + len(name)
        suffix = ";" if self.rawdata[end : end + 1] == ";" else ""
        return f"{prefix}{name}{suffix}"

    def handle_data(self, data: str) -> None:
        # crosshair: off
        self._out.append(data)

    def handle_entityref(self, name: str) -> None:
        # crosshair: off
        self._out.append(self._raw_entity("&", name))

    def handle_charref(self, name: str) -> None:
        # crosshair: off
        self._out.append(self._raw_entity("&#", name))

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
    in_list: bool = False
    struck: bool = False
    underlined: bool = False
    colored: bool = False
    deleted: bool = False
    lost_child: bool = False
    has_tab_handling: bool = False
    para_count: int = 0
    br_newline_indices: list[int] = field(default_factory=list)


@dataclass
class _ActiveBookmark:
    name: str
    frame_depth: int
    start_out: int
    remaining_breaks: int
    remaining_chars: int
    at_para_end: bool


_LIST_LABEL_STYLE_RE = re.compile(r"display:block;float:(?:left|right);min-width:")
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


def _replace_attr_value(start_tag: str, attr_name: str, new_value: str) -> str:
    """Replace *attr_name*'s value in *start_tag* with already-escaped *new_value*."""
    return re.sub(
        rf'(\s+{re.escape(attr_name)}=)(["\']).*?\2',
        lambda m: f'{m.group(1)}"{new_value}"',
        start_tag,
        count=1,
        flags=re.IGNORECASE,
    )


@final
class _SemanticTransformer(HtmlPassthroughParser):
    """Rewrite LO XHTML body into the agent-facing semantic HTML.

    Top-level paragraph blocks get ``data-lo-style="<token>"`` by encoding the document's
    real UNO paragraph style names with the XHTML filter rule and looking the class suffix
    up in that map (autostyles resolve via the FODT parent map or CSS fingerprint). Char
    overrides (``text-*`` classes) are inlined as ``style="..."``. Section ``<div id>`` and
    bookmark ``<a href="#...">`` fragments are restored to real UNO names via the shared
    XHTML id map. Inside ``<table>`` the synthetic ``paragraph-*`` and merged-border classes
    are stripped (no leak) without emitting ``data-lo-style``.
    """

    _raw: dict[str, str]
    _text_line_through: frozenset[str]
    _text_no_line_through: frozenset[str]
    _para_line_through: frozenset[str]
    _text_case: Mapping[str, str]
    _para_case: Mapping[str, str]
    _text_fonts: Mapping[str, str]
    _automatic_color: Collection[str]
    _colored_spans: list[int]  # len(_open) at each open span whose style has a text color
    _struck_spans: list[int]  # len(_open) at each open span whose style strikes through
    _span_underlines: list[tuple[int, bool]]  # (len(_open), underlined) at each open span whose style sets or clears underline
    _in_link: bool
    _link_start: int
    _link_underline: bool | None  # what the open link's style says about underline, None if nothing
    _colored_paras: Collection[str]
    _autostyle_parents: dict[str, str]
    _autostyle_overrides: dict[str, str]
    _list_styles: dict[str, str]
    _known_list_styles: frozenset[str]
    _outline_numbered_styles: frozenset[str]
    _list_restarts: dict[int, int]
    _list_paragraphs: list[ListParagraphMeta]
    _infer_list_unnumbered: bool
    _bookmarks: _BookmarkEndTracker
    _restore_tabs: bool
    _li_index: int
    _li_has_restart: bool
    _list_para_index: int
    _list_ids_ok: bool
    _prev_char: str
    _tail: str
    _trailing_spaces: int
    _space_runs: SpaceRuns
    _odf_to_name: dict[str, str]
    _css_to_names: dict[str, list[str]]
    _colliding_compacts: set[str]
    _fodt_ambiguous_styles: dict[str, list[str]]
    _ambig_seen: dict[str, int]
    _ambig_styles_ok: bool
    _section_id_map: dict[str, list[str]]
    _fodt_sections: list[str]
    _section_index: int
    _sections_ok: bool
    _para_char_bg_kinds: list[tuple[bool, str]]
    _para_char_bg_index: int
    _bookmark_id_map: dict[str, list[str]]
    _exact_bookmarks: set[str]
    _pending_anchor: tuple[int, str, str] | None
    _norm: dict[str, str]
    _open: list[str]
    _box_next: bool
    _block_stack: list[_OpenBlock]
    _inline_depth: int
    _tab_span_depth: int
    _math_depth: int
    _pending_bare_span: str | None
    _skip_tab_newline: bool
    _after_br: bool

    def __init__(
        self,
        raw_map: dict[str, str],
        norm_map: dict[str, str],
        autostyle_parents: dict[str, str] | None = None,
        autostyle_overrides: dict[str, str] | None = None,
        autostyle_list_styles: dict[str, str] | None = None,
        list_restarts: dict[int, int] | None = None,
        has_tabs: bool | None = None,
        space_runs: SpaceRuns | None = None,
        list_paragraphs: list[ListParagraphMeta] | None = None,
        infer_list_unnumbered: bool = False,
        bookmark_ranges: dict[str, BookmarkRangeSpec] | None = None,
        paragraph_styles: Iterable[str] | None = None,
        section_names: Iterable[str] | None = None,
        bookmark_names: Iterable[str] | None = None,
        fodt_sections: list[str] | None = None,
        fodt_ambiguous_styles: dict[str, list[str]] | None = None,
        text_line_through: Iterable[str] | None = None,
        text_no_line_through: Iterable[str] | None = None,
        para_line_through: Iterable[str] | None = None,
        text_case: Mapping[str, str] | None = None,
        para_case: Mapping[str, str] | None = None,
        text_fonts: Mapping[str, str] | None = None,
        automatic_color: Collection[str] = frozenset(),
        colored_paras: Collection[str] = frozenset(),
        para_char_bg_kinds: Sequence[tuple[bool, str]] | None = None,
        outline_numbered_styles: Iterable[str] | None = None,
    ) -> None:
        # crosshair: off
        super().__init__()
        self._raw = raw_map
        self._text_line_through = frozenset(text_line_through or ())
        self._text_no_line_through = frozenset(text_no_line_through or ())
        self._para_line_through = frozenset(para_line_through or ())
        self._text_case = text_case or {}
        self._para_case = para_case or {}
        self._text_fonts = text_fonts or {}
        self._automatic_color = automatic_color
        self._colored_spans = []
        self._struck_spans = []
        self._span_underlines = []
        self._in_link = False
        self._link_start = 0
        self._link_underline = None
        self._colored_paras = colored_paras
        self._para_char_bg_kinds = list(para_char_bg_kinds) if para_char_bg_kinds else []
        self._para_char_bg_index = 0
        self._autostyle_parents = autostyle_parents or {}
        self._autostyle_overrides = autostyle_overrides or {}
        self._list_styles = autostyle_list_styles or {}
        self._known_list_styles = frozenset(v for v in self._list_styles.values() if v)
        self._outline_numbered_styles = frozenset(outline_numbered_styles or ())
        self._list_restarts = list_restarts or {}
        self._list_paragraphs = list_paragraphs or []
        self._infer_list_unnumbered = infer_list_unnumbered
        self._bookmarks = _BookmarkEndTracker(bookmark_ranges)
        self._restore_tabs = has_tabs is not False
        self._li_index = 0
        self._li_has_restart = False
        self._list_para_index = 0
        self._list_ids_ok = True
        self._prev_char = ""
        # The end of the paragraph's text so far, as SpaceRuns keys it.
        self._tail = ""
        self._trailing_spaces = 0
        self._space_runs = space_runs or SpaceRuns(frozenset(), frozenset())
        self._open = []
        self._box_next = False
        self._block_stack = []
        self._inline_depth = 0
        self._tab_span_depth = 0
        self._math_depth = 0
        self._pending_bare_span = None
        self._skip_tab_newline = False
        self._after_br = False
        self._norm = norm_map
        self._odf_to_name = {}
        self._css_to_names = {}
        self._fodt_ambiguous_styles = fodt_ambiguous_styles or {}
        self._ambig_seen = {}
        self._ambig_styles_ok = True
        self._section_id_map = build_xhtml_id_map(section_names) if section_names else {}
        self._fodt_sections = list(fodt_sections) if fodt_sections else []
        self._section_index = 0
        self._sections_ok = True
        self._exact_bookmarks = {b for b in bookmark_names if b} if bookmark_names else set()
        self._bookmark_id_map = build_xhtml_id_map(self._exact_bookmarks) if self._exact_bookmarks else {}
        self._pending_anchor = None
        # Map a compact token -> set of distinct UNO names that compact to it. When more than
        # one style produces the same space-free token (e.g. "Heading 1" and literal "Heading1"),
        # _style_token emits the exact UNO name instead of the colliding compact form.
        compact_names: dict[str, set[str]] = {}
        for name in dict.fromkeys(paragraph_styles or ()):
            if not name:
                continue
            self._odf_to_name[encode_odf_style_name(name)] = name
            self._css_to_names.setdefault(encode_css_style_suffix(name), []).append(name)
            compact_names.setdefault(compact_lo_style_name(name), set()).add(name)
        self._colliding_compacts = {t for t, names in compact_names.items() if len(names) > 1}

        # Map a named paragraph rule's CSS fingerprint -> list of its agent-facing tokens.
        self._named_fingerprint: dict[str, list[str]] = {}
        for cls, norm in norm_map.items():
            if not cls.startswith("paragraph-"):
                continue
            suffix = cls[len("paragraph-"):]
            matches = self._css_to_names.get(suffix)
            if matches and len(matches) == 1:
                self._named_fingerprint.setdefault(norm, []).append(self._style_token(matches[0]))

    def _style_token(self, real_name: str) -> str:
        compact = compact_lo_style_name(real_name)
        return real_name if compact in self._colliding_compacts else compact

    def _is_named_style(self, suffix: str) -> bool:
        return suffix in self._css_to_names

    def _paragraph_token(self, suffix: str) -> tuple[str | None, str | None]:
        """``(data-lo-style token, resolved ODF name)`` for a paragraph class *suffix*.

        Named styles are looked up by encoding the document's real style names with the
        filter rule. For automatic styles (not in the named map), the flat-ODF parent map
        (when supplied) is authoritative: the XHTML export flattens the parent away, so the
        autostyle CSS often matches no named rule (the common case after a StarWriter HTML
        import), whereas the .fodt export keeps the parent and ``Pn`` is the same name in
        both exports — so the real style name is recovered. CSS fingerprint is the fallback
        when there is no FODT map.

        The second element is set only when a colliding CSS suffix is disambiguated via
        ``fodt_ambiguous_styles``, so ``_rewrite_block`` can look up its list style by the
        resolved ODF name instead of the ambiguous CSS suffix.

        Whole-paragraph direct overrides travel separately in ``data-lo-para``;
        which properties a write applies, and on which targets, is described once
        in the comment above ``_FODT_OVERRIDE_ATTRS``.
        """
        matches = self._css_to_names.get(suffix)
        if matches is not None:
            if len(matches) == 1:
                return self._style_token(matches[0]), None
            idx = self._ambig_seen.get(suffix, 0)
            self._ambig_seen[suffix] = idx + 1
            seq = self._fodt_ambiguous_styles.get(suffix)
            if seq is not None:
                if idx < len(seq):
                    odf_name = seq[idx]
                    resolved = self._odf_to_name.get(odf_name)
                    if resolved is not None:
                        return self._style_token(resolved), odf_name
                self._ambig_styles_ok = False
            return None, None
        parent = self._autostyle_parents.get(suffix)
        if parent:
            real_parent = self._odf_to_name.get(parent)
            if real_parent is not None:
                return self._style_token(real_parent), None
        norm = self._norm.get("paragraph-" + suffix)
        fp_matches = self._named_fingerprint.get(norm) if norm else None
        if fp_matches and len(fp_matches) == 1:
            return fp_matches[0], None
        return None, None

    @property
    def list_ids_aligned(self) -> bool:
        """True when every list paragraph in the export matched the live body walk."""
        return self._list_ids_ok and self._list_para_index == len(self._list_paragraphs)

    @property
    def sections_aligned(self) -> bool:
        """True when every colliding section div matched the flat-ODF section sequence."""
        return self._sections_ok and self._section_index == len(self._fodt_sections)

    @property
    def ambiguous_styles_aligned(self) -> bool:
        """True when every colliding CSS style suffix matched the flat-ODF style sequence."""
        if not self._ambig_styles_ok:
            return False
        return all(
            self._ambig_seen.get(css, 0) == len(seq)
            for css, seq in self._fodt_ambiguous_styles.items()
        )

    def _resolve_para_char_bg(self, para_css: str) -> str:
        # crosshair: off
        m = _CHAR_BG_DECL_RE.search(para_css)
        if m is None:
            return para_css
        color = m.group(1).strip().lower()
        for k in range(self._para_char_bg_index, len(self._para_char_bg_kinds)):
            is_highlight, entry_color = self._para_char_bg_kinds[k]
            if entry_color == color:
                self._para_char_bg_index = k + 1
                if is_highlight:
                    return f"{para_css[:m.start()]}highlight:{m.group(1)}{para_css[m.end():]}"
                return para_css
        return para_css

    def _rewrite_block(
        self,
        raw: str,
        attrs: list[tuple[str, str | None]],
        *,
        in_list: bool = False,
        list_continuation: bool = False,
    ) -> str:
        # crosshair: off
        classes = _attr_value(attrs, "class")
        cls_list = classes.split()
        token = None
        ambig_odf_name = None
        para_css = ""
        # A list paragraph in a cell has a bare class too, but no place in the body's list walk.
        raw_suffix = _block_style_suffix(cls_list, in_list=in_list or self._block_stack[-1].in_list)
        suffix = raw_suffix if self._table_depth == 0 else None
        if suffix is not None:
            token, ambig_odf_name = self._paragraph_token(suffix)
            # Only automatic styles carry direct overrides; a named style (including one
            # literally called P1) describes the style itself.
            if not self._is_named_style(suffix):
                para_css = self._autostyle_overrides.get(suffix, "")
                # The body scan (html_export._para_char_bg_kinds) does not cover text-frame
                # paragraphs, so they keep char-background and must not advance the body cursor.
                if (
                    para_css
                    and self._para_char_bg_kinds
                    and "char-background:" in para_css
                    and "box" not in self._open
                ):
                    para_css = self._resolve_para_char_bg(para_css)
        list_style = None
        if self._list_styles and in_list:
            if suffix is not None and len(self._css_to_names.get(suffix, ())) > 1:
                if ambig_odf_name is not None:
                    list_style = self._list_styles.get(ambig_odf_name) or None
            else:
                for cls in cls_list:
                    key = (
                        cls[len("paragraph-"):]
                        if cls.startswith("paragraph-")
                        else (_strip_border_suffix(cls) or cls)
                    )
                    if key in self._list_styles:
                        list_style = self._list_styles[key] or None
                        break
                    found = self._list_styles.get(self._autostyle_parents.get(key, ""))
                    if found:
                        list_style = found
                        break
        list_id = None
        list_level = 0
        list_unnumbered = False
        list_restart: int | None = None
        if in_list:
            idx = self._list_para_index
            self._list_para_index += 1
            if self._list_paragraphs:
                if idx >= len(self._list_paragraphs):
                    self._list_ids_ok = False
                else:
                    meta = self._list_paragraphs[idx]
                    # When the sidecar mapped this paragraph to a named list style, require
                    # an exact match. Otherwise accept automatic lists (num_style == "") and
                    # any named rule the sidecar never saw (so an unmapped named-list path
                    # does not drop level/id metadata across the whole read).
                    aligned = (
                        meta.num_style == list_style
                        if list_style
                        else (not meta.num_style or meta.num_style not in self._known_list_styles)
                    )
                    if not aligned:
                        self._list_ids_ok = False
                    else:
                        if not list_style and meta.num_style:
                            # Sidecar had no mapping for this named rule; emit it from the live
                            # walk so write-back restores the named rule instead of treating
                            # data-lo-list-id as an automatic list.
                            list_style = meta.num_style
                        list_id = meta.list_id
                        list_level = meta.level
                        list_unnumbered = not meta.is_number
                        if meta.restart is not None and not self._li_has_restart:
                            list_restart = meta.restart
            elif (
                self._infer_list_unnumbered
                and (list_style or self._li_has_restart)
                and (
                    list_continuation
                    or (_has_para_class(classes) and not _LIST_INDENT_STYLE_RE.search(raw))
                )
            ):
                # When the live list feed is dropped on misalignment, keep unnumbered markers
                # on named/restarted list paragraphs so write-back does not count them again:
                # XMLTextParagraphExport::exportListChange (xmloff/source/text/txtparae.cxx:1214-1216,
                # 1245-1255) puts leading unnumbered items in <text:list-header> (which body.xsl:2023
                # exports in default mode with class="paragraph-..." and no create-list-style indent)
                # and leaves continuation unnumbered items as 2nd+ paragraphs in the same <li>.
                list_unnumbered = True
            self._li_has_restart = False
        # A non-list paragraph whose automatic style sets an empty list style over a numbered
        # parent (a named list or Outline chapter numbering) has its numbering turned off;
        # data-lo-list-unnumbered lets the write restore NumberingStyleName="".
        elif (
            self._list_styles
            and self._table_depth == 0
            and suffix is not None
            and not self._is_named_style(suffix)
            and self._list_styles.get(suffix) == ""
            and (
                bool(self._list_styles.get(self._autostyle_parents.get(suffix, "")))
                or self._autostyle_parents.get(suffix, "") in self._outline_numbered_styles
            )
        ):
            list_unnumbered = True
        # Strip every paragraph-*, merged-border, and bare list class so it never leaks.
        raw = _strip_class_names(raw, strip_all=in_list)
        if in_list:
            raw = _LIST_INDENT_STYLE_RE.sub("", raw)
        if raw_suffix is not None and raw_suffix in self._para_line_through:
            self._block_stack[-1].struck = True
            if not self._is_named_style(raw_suffix):
                # Emit as inline style rather than data-lo-para for automatic styles so StarWriter
                # import re-applies it on write-back; named styles already carry it via data-lo-style.
                raw = edit_style_attr(raw, _merge_line_through_css)
        if self._table_depth and raw_suffix is not None and not self._is_named_style(raw_suffix):
            # Cells carry no data-lo-para.
            if cell_css := para_text_css(self._autostyle_overrides.get(raw_suffix, "")):
                raw = edit_style_attr(raw, lambda css: add_css(css, cell_css))
        if self._classes_underline(cls_list):
            self._block_stack[-1].underlined = True
        if raw_suffix is not None and raw_suffix in self._colored_paras:
            self._block_stack[-1].colored = True
        if raw_suffix is not None and (case := self._para_case.get(raw_suffix)):
            raw = edit_style_attr(raw, lambda css: add_css(css, case))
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
        if list_level > 0:
            raw = inject_attr(raw, ' data-lo-list-level="%d"' % list_level)
        if list_restart is not None:
            raw = inject_attr(raw, ' data-lo-list-restart="%d"' % list_restart)
        if list_unnumbered:
            raw = inject_attr(raw, ' data-lo-list-unnumbered="true"')
        return raw

    def _rewrite_section_div(self, raw: str, attrs: list[tuple[str, str | None]]) -> str:
        # crosshair: off
        classes = _attr_value(attrs, "class").split()
        if not any(c.startswith("section-") for c in classes):
            return raw
        sec_idx = self._section_index
        self._section_index += 1
        raw_id = _attr_value(attrs, "id")
        if not raw_id or not self._section_id_map:
            return raw
        unesc = _html.unescape(raw_id)
        matches = self._section_id_map.get(unesc, [])
        real_name: str | None = None
        if len(matches) == 1:
            real_name = matches[0]
        elif len(matches) > 1 and self._fodt_sections:
            if sec_idx < len(self._fodt_sections) and self._fodt_sections[sec_idx] in matches:
                real_name = self._fodt_sections[sec_idx]
            else:
                self._sections_ok = False
        if real_name and real_name != unesc:
            return _replace_attr_value(raw, "id", _html.escape(real_name, quote=True))
        return raw

    def _rewrite_anchor(self, raw: str, attrs: list[tuple[str, str | None]]) -> str:
        # crosshair: off
        if not self._bookmark_id_map:
            return raw
        href = _attr_value(attrs, "href")
        if not href.startswith("#") or "|" in href:
            return raw
        frag = _html.unescape(href[1:])
        if not frag or frag in self._exact_bookmarks:
            return raw
        matches = self._bookmark_id_map.get(frag, [])
        if len(matches) == 1:
            if frag.startswith("a_"):
                # Outline links (#Heading|outline) and digit-led bookmark refs share the a_
                # prefix; wait for the anchor's visible text at </a> to tell them apart.
                self._pending_anchor = (len(self._out), frag, matches[0])
                return raw
            return _replace_attr_value(raw, "href", "#" + _html.escape(matches[0], quote=True))
        # When two bookmarks collide on the same sanitized XHTML id, leave href sanitized
        # instead of guessing (unlike range_copy._xref_href kind 2, which sees SourceName).
        return raw

    def _classes_underline(self, classes: Iterable[str]) -> bool | None:
        """True when the classes' style underlines, False when it turns underline off, None when it says neither.

        ``odf2xhtml`` writes the same ``text-decoration:none ! important`` for overline off
        (``filter/source/xslt/odf2xhtml/export/common/styles/style_mapping_css.xsl:207-219``).
        """
        for cls in classes:
            m = _TEXT_DECORATION_DECL_RE.search(self._raw.get(cls, ""))
            value = m.group(3).lower() if m else ""
            if "underline" in value or value.startswith("none"):
                return "underline" in value
        return None

    def _rewrite_span(self, raw: str, attrs: list[tuple[str, str | None]]) -> str:
        # crosshair: off
        classes = _attr_value(attrs, "class")
        names = classes.split()
        text_names = [c for c in names if c.startswith("text-")]
        if not text_names:
            return raw
        in_struck_scope = bool(self._struck_spans) or any(b.struck for b in self._block_stack)
        enclosing_underline = self._span_underlines[-1][1] if self._span_underlines else self._link_underline
        if enclosing_underline is None:
            enclosing_underline = any(b.underlined for b in self._block_stack)
        css_parts: list[str] = []
        is_struck = False
        underline = self._classes_underline(text_names)
        for c in text_names:
            decl = self._raw.get(c, "")
            suffix = c[5:]
            if suffix in self._text_line_through:
                decl = _merge_line_through_css(decl)
                is_struck = True
            elif in_struck_scope and suffix in self._text_no_line_through:
                # The ``none`` that cancels the enclosing strikethrough also cancels an enclosing
                # underline (paragraph, link, or span). A span with no decoration of its own
                # inherits that underline, so restate it.
                restate = enclosing_underline and not _TEXT_DECORATION_DECL_RE.search(decl)
                decl = _merge_no_line_through_css(decl)
                if restate:
                    decl = add_css(decl, "text-decoration:underline")
            if case := self._text_case.get(suffix):
                decl = add_css(decl, case)
            if font := self._text_fonts.get(suffix):
                decl = add_css(decl, font)
            if suffix in self._automatic_color and (
                self._in_link or self._colored_spans or any(b.colored for b in self._block_stack)
            ):
                # Black is what automatic shows on a light background. Only written out where the
                # text would otherwise take the color of its link, character style or paragraph.
                decl = add_css(decl, "color:#000000")
            if decl:
                css_parts.append(decl)
        if _TEXT_COLOR_RE.search("; ".join(css_parts)):
            self._colored_spans.append(len(self._open))
        if is_struck:
            self._struck_spans.append(len(self._open))
        if underline is not None:
            # Of a link and a character style, Writer applies the one that starts later, and the link
            # when both cover the same text (CompareSwpHtStart, sw/source/core/txtnode/ndhints.cxx).
            # A style that starts with the link but ends before it also wins in Writer; that end is
            # not known here, so the link is used.
            if self._link_underline is not None and not visible_html_text("".join(self._out[self._link_start:])):
                underline = self._link_underline
            self._span_underlines.append((len(self._open), underline))
        remaining = [c for c in names if not c.startswith("text-")]
        raw = re.sub(r'\s+class=(["\']).*?\1', "", raw)
        ins = ""
        if css_parts:
            ins += ' style="%s"' % "; ".join(css_parts)
        if remaining:
            ins += ' class="%s"' % " ".join(remaining)
        return inject_attr(raw, ins) if ins else raw

    def _in_plain_p(self, *, outside_tab_span: bool) -> bool:
        """True inside a non-list ``<p>`` outside inline tags (and outside a tab span when requested).

        ``outside_tab_span=True`` guards ``tabHandling`` span recognition so nested spans are
        not unwrapped; ``outside_tab_span=False`` guards direct text and ``<br/>`` handling.
        """
        return (
            bool(self._block_stack)
            and self._block_stack[-1].tag == "p"
            and not self._block_stack[-1].in_list
            and self._inline_depth == 0
            and (not outside_tab_span or self._tab_span_depth == 0)
        )

    @staticmethod
    def _is_tab_style_span(attrs: list[tuple[str, str | None]]) -> bool:
        return (
            len(attrs) == 1
            and attrs[0][0] == "style"
            and bool(_TAB_SPAN_STYLE_RE.match(attrs[0][1] or ""))
        )

    def _flush_pending_bare_span(self) -> None:
        if self._pending_bare_span is None:
            return
        self._out.append(self._pending_bare_span)
        self._pending_bare_span = None
        self._open[-1] = ""
        self._inline_depth += 1

    def _reset_line_state(self) -> None:
        """Clear the tab/space lookbehind at a new block or line break.

        ``<br/>`` arrives in ``handle_startendtag``, and ``parse_fodt_space_runs``
        starts afresh at ``text:p``, ``text:h``, and ``text:line-break`` too.
        """
        self._prev_char = self._tail = ""
        self._trailing_spaces = 0

    def _emit_tab(self, *, span_open: bool) -> None:
        """Emit a restored tab from a ``tabHandling`` span and update block/parser state."""
        self._block_stack[-1].has_tab_handling = True
        self._bookmarks.emit_text("\t", self._out)
        self._prev_char = "\t"
        self._tail = _text_tail(self._tail + "\t")
        self._trailing_spaces = 0
        if span_open:
            self._tab_span_depth += 1
        else:
            self._skip_tab_newline = True

    def _confirm_bare_tab_span(self) -> None:
        self._pending_bare_span = None
        self._open[-1] = "tab"
        self._emit_tab(span_open=True)

    def handle_comment(self, data: str) -> None:
        # crosshair: off
        self._flush_pending_bare_span()
        self._skip_tab_newline = False
        self._after_br = False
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
        if self._pending_bare_span is not None:
            # filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:565 writes <span>&#160;...</span>
            # for direct-child text:tab in <text:p> when the paragraph's own style has 0 or 3+ tab stops.
            if data.startswith("\xa0"):
                self._confirm_bare_tab_span()
                data = data[1:]
                if not data:
                    return
            else:
                self._flush_pending_bare_span()
        if self._skip_tab_newline:
            self._skip_tab_newline = False
            # body.xsl:572 emits one newline text node right after each tabHandling </span>.
            if data.startswith("\n"):
                data = data[1:]
                if not data:
                    return
        record_br_nl = False
        if self._after_br:
            self._after_br = False
            # body.xsl:584 emits one newline right after <br/> inside tabHandling paragraphs.
            if data.startswith("\n"):
                if self._block_stack and self._block_stack[-1].has_tab_handling:
                    data = data[1:]
                    if not data:
                        return
                elif self._in_plain_p(outside_tab_span=False):
                    record_br_nl = True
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
            # At paragraph start of a non-list <p>, 8*k leading spaces share common/body.xsl:69
            # bytes while direct tabs use tabHandling spans (body.xsl:434). Mid-paragraph direct
            # <p> text can still carry common/body.xsl:69 tabs in non-hyperlinked indexes
            # (common/table_of_content.xsl:44, body.xsl:434,468), so skip only at paragraph start.
            data = _restore_exported_tabs(
                data,
                prev_char=self._prev_char,
                skip_para_start=self._in_plain_p(outside_tab_span=False),
                tail=self._tail,
                leading_spaces=self._trailing_spaces,
                space_runs=self._space_runs,
            )
        if data:
            self._prev_char = data[-1]
            self._tail = _text_tail(self._tail + data)
            self._trailing_spaces = _trailing_space_count(data, self._trailing_spaces)
            if self._math_depth == 0:
                data = escape_literal_backslashes(data)
        if record_br_nl:
            self._block_stack[-1].br_newline_indices.append(len(self._out))
        self._bookmarks.emit_text(data, self._out)

    def handle_entityref(self, name: str) -> None:
        # crosshair: off
        if self._in_frame_after_box():
            return
        self._skip_tab_newline = False
        self._after_br = False
        if self._pending_bare_span is not None:
            if name == "nbsp":
                self._confirm_bare_tab_span()
                return
            self._flush_pending_bare_span()
        self._prev_char = "\xa0" if name == "nbsp" else "x"
        self._tail = _text_tail(self._tail + _html.unescape(f"&{name};"))
        self._trailing_spaces = self._trailing_spaces + 1 if name == "nbsp" else 0
        super().handle_entityref(name)
        self._bookmarks.char_ref(is_nbsp=(name == "nbsp"), out=self._out)

    def handle_charref(self, name: str) -> None:
        # crosshair: off
        if self._in_frame_after_box():
            return
        self._skip_tab_newline = False
        self._after_br = False
        is_nbsp = name.lower() in ("160", "xa0")
        if self._pending_bare_span is not None:
            if is_nbsp:
                self._confirm_bare_tab_span()
                return
            self._flush_pending_bare_span()
        self._prev_char = "\xa0" if is_nbsp else "x"
        self._tail = _text_tail(self._tail + _html.unescape(f"&#{name};"))
        self._trailing_spaces = self._trailing_spaces + 1 if is_nbsp else 0
        super().handle_charref(name)
        self._bookmarks.char_ref(is_nbsp=is_nbsp, out=self._out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # crosshair: off
        self._flush_pending_bare_span()
        self._skip_tab_newline = False
        self._after_br = False
        raw = self.get_starttag_text() or ("<%s>" % tag)
        t = tag.lower()
        enter_box = False
        if t == "math":
            self._math_depth += 1
        if t == "span" and not self._box_next and self._in_plain_p(outside_tab_span=True):
            # filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:548-571 emits direct-child
            # tabHandling <span> wrappers for <text:tab/> inside <text:p>: either
            # style="position:absolute;left:...cm;..." (1-2 tab stops) or bare <span>&#160;...
            if self._is_tab_style_span(attrs):
                self._open.append("tab")
                self._emit_tab(span_open=True)
                return
            if not attrs and self._restore_tabs:
                self._open.append("pending_tab")
                self._pending_bare_span = raw
                return
        if t in ("div", "span"):
            enter_box = self._box_next
            is_label = t == "span" and _LIST_LABEL_STYLE_RE.search(_attr_value(attrs, "style"))
            self._open.append("box" if self._box_next else "label" if is_label else "")
            self._box_next = False
        if t in _RESET_NBSP_TAGS:
            self._reset_line_state()
        in_list_parent = bool(self._block_stack) and self._block_stack[-1].tag == "li"
        # A list paragraph is a direct child of <li> outside tables; odf2xhtml emits it as
        # <p> or, when it holds a frame (e.g. an image), as a bare-class <div>. Frame
        # wrappers and paragraphs inside text frames sit deeper and are not list paragraphs.
        in_list_item = self._table_depth == 0 and in_list_parent
        is_para_block = False
        tag_html = raw
        if t == "table":
            self._table_depth += 1
        elif t in BLOCK_TAGS or (
            t == "div" and (in_list_item or _has_para_class(_attr_value(attrs, "class")))
        ):
            # A paragraph that holds a frame (an image) is exported as <div class="paragraph-X">:
            # it is one Writer paragraph, so it gets its data-lo-style like a <p>. Without it the
            # write side's positional styles would skip that paragraph and shift the next ones.
            if t == "li" and self._table_depth == 0:
                start_val = self._list_restarts.get(self._li_index)
                self._li_index += 1
                self._li_has_restart = start_val is not None
                if start_val is not None:
                    raw = inject_attr(raw, ' data-lo-list-restart="%d"' % start_val)
            list_continuation = False
            if in_list_item:
                li_block = self._block_stack[-1]
                list_continuation = li_block.para_count > 0
                li_block.para_count += 1
            self._block_stack.append(_OpenBlock(t, len(self._out), in_list=in_list_parent))
            tag_html = self._rewrite_block(
                raw, attrs, in_list=in_list_item, list_continuation=list_continuation
            )
            is_para_block = t != "li"
        elif t in ("ul", "ol"):
            self._block_stack.append(_OpenBlock(t, len(self._out)))
        elif t == "div":
            # Track every div so an inner </div> cannot pop an outer <div class="paragraph-X"> early.
            self._block_stack.append(_OpenBlock(t, len(self._out), is_block=False))
            tag_html = self._rewrite_section_div(raw, attrs)
        elif t == "span":
            self._inline_depth += 1
            tag_html = self._rewrite_span(raw, attrs)
        elif t == "a":
            self._in_link = bool(_attr_value(attrs, "href"))
            self._link_start = len(self._out)
            self._link_underline = self._classes_underline(_attr_value(attrs, "class").split())
            tag_html = self._rewrite_anchor(raw, attrs)
        else:
            if t == "br" and self._in_plain_p(outside_tab_span=False):
                self._after_br = True
            elif t not in _NON_INLINE_TAGS:
                self._inline_depth += 1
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
        self._flush_pending_bare_span()
        self._skip_tab_newline = False
        self._after_br = False
        t = tag.lower()
        if t == "span" and not self._box_next and self._in_plain_p(outside_tab_span=True) and self._is_tab_style_span(attrs):
            self._emit_tab(span_open=False)
            return
        if t in ("div", "span") and self._box_next:
            self._box_next = False
            if self._open:
                self._open[-1] = "after_box"
        if t in _RESET_NBSP_TAGS:
            self._reset_line_state()
        tag_index = len(self._out)
        if t == "br" and self._in_plain_p(outside_tab_span=False):
            self._after_br = True
        self._out.append(self.get_starttag_text() or ("<%s/>" % tag))
        self._bookmarks.on_startendtag(t, attrs, self._out, tag_index=tag_index)

    def handle_endtag(self, tag: str) -> None:
        # crosshair: off
        self._flush_pending_bare_span()
        self._skip_tab_newline = False
        self._after_br = False
        t = tag.lower()
        if t == "a":
            self._in_link = False
            self._link_underline = None
            if self._pending_anchor is not None:
                idx, frag, real_name = self._pending_anchor
                self._pending_anchor = None
                text = visible_html_text("".join(self._out[idx + 1:]))
                title = " ".join(re.split(r"[ \t\r\n]+", text.strip(" \t\r\n")))
                if frag != _sanitize_xhtml_id("a_" + title) and frag != "a_" + title.translate(_STYLE_CLASS_TRANS):
                    self._out[idx] = _replace_attr_value(
                        self._out[idx], "href", "#" + _html.escape(real_name, quote=True)
                    )
            self._out.append("</%s>" % tag)
            self._bookmarks.on_endtag("a")
            return
        if t == "math" and self._math_depth > 0:
            self._math_depth -= 1
        if t in BLOCK_TAGS or t in ("div", "table", "tr", "td", "th", "ul", "ol"):
            self._reset_line_state()
        exit_box = False
        if t in ("div", "span") and self._open:
            closed = self._open.pop()
            if self._colored_spans and self._colored_spans[-1] > len(self._open):
                self._colored_spans.pop()
            if self._struck_spans and self._struck_spans[-1] > len(self._open):
                self._struck_spans.pop()
            if self._span_underlines and self._span_underlines[-1][0] > len(self._open):
                self._span_underlines.pop()
            if closed == "label":
                # The list label is no text of the paragraph, so it is not in space_runs either.
                self._tail = ""
                self._trailing_spaces = 0
            if closed == "tab":
                self._tab_span_depth = max(0, self._tab_span_depth - 1)
                self._skip_tab_newline = True
                return
            if closed == "box":
                exit_box = True
                if self._open:
                    self._open[-1] = "after_box"
        self._bookmarks.on_endtag(t, exit_box=exit_box)
        if t not in _NON_INLINE_TAGS and self._inline_depth > 0:
            self._inline_depth -= 1
        if t == "table" and self._table_depth > 0:
            self._table_depth -= 1
        if self._block_stack and self._block_stack[-1].tag == t:
            entry = self._block_stack.pop()
            is_para_block = entry.is_block and entry.tag not in ("li", "ul", "ol")
            if entry.has_tab_handling:
                for idx in entry.br_newline_indices:
                    if idx < len(self._out) and self._out[idx].startswith("\n"):
                        self._out[idx] = self._out[idx][1:]
                # body.xsl:592,608 emit trailing newlines after every node in a tabHandling <p>.
                while len(self._out) > entry.start + 1:
                    tail = self._out[-1]
                    if not tail:
                        self._out.pop()
                    elif tail.endswith("\n"):
                        trimmed = tail.rstrip("\n")
                        if trimmed:
                            self._out[-1] = trimmed
                            break
                        self._out.pop()
                    else:
                        break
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


def _block_style_suffix(cls_list: list[str], *, in_list: bool) -> str | None:
    for c in cls_list:
        if c.startswith("paragraph-"):
            return c[len("paragraph-"):]
        stripped = _strip_border_suffix(c)
        if stripped is not None:
            return stripped
    if in_list and cls_list:
        # odf2xhtml body.xsl:2806 (create-list-style) writes a list paragraph's
        # style name as a bare class instead of paragraph-*.
        return cls_list[0]
    return None


def edit_style_attr(start_tag: str, edit: Callable[[str], str]) -> str:
    """Replace the CSS of *start_tag*'s style attribute with ``edit(css)``, adding the attribute when absent."""
    m = re.search(r'\s+style=(["\'])(.*?)\1', start_tag, re.IGNORECASE)
    if m is not None:
        return _replace_attr_value(start_tag, "style", _html.escape(edit(_html.unescape(m.group(2))), quote=True))
    return inject_attr(start_tag, ' style="%s"' % _html.escape(edit(""), quote=True))


def _strip_class_names(start_tag: str, *, strip_all: bool = False) -> str:
    """Remove paragraph-*, merged-border, and (when *strip_all*) bare list classes."""
    # crosshair: off
    if strip_all:
        return re.sub(r'\s+class=(["\'])(.*?)\1', "", start_tag)

    def _sub(m: re.Match[str]) -> str:
        kept = [
            c for c in m.group(2).split()
            if not c.startswith("paragraph-") and _strip_border_suffix(c) is None
        ]
        return (" class=%s%s%s" % (m.group(1), " ".join(kept), m.group(1))) if kept else ""

    return re.sub(r'\s+class=(["\'])(.*?)\1', _sub, start_tag)


_IMG_TITLE_TEXT_RE = re.compile(
    r'(<img\b[^>]*\balt="([^"]*)"[^>]*>(?:</p>)?)([^<]+)(?=</(?:span|div)>)'
)


# LO's XHTML filter (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl, ODF text fields template)
# sets ``title`` to ``local-name()`` of the ODF field element.
EXPORTED_FIELD_TITLES: frozenset[str] = frozenset(
    (
        "author-initials author-name chapter character-count creation-date "
        "creation-time creator date description editing-cycles editing-duration "
        "file-name image-count initial-creator keywords modification-date "
        "modification-time object-count page-continuation page-count "
        "page-number paragraph-count print-date print-time printed-by "
        "sender-city sender-company sender-country sender-email sender-fax "
        "sender-firstname sender-initials sender-lastname sender-phone-private "
        "sender-phone-work sender-position sender-postal-code "
        "sender-state-or-province sender-street sender-title sheet-name "
        "subject table-count time title user-defined word-count"
    ).split()
)
_EXPORTED_FIELD_NAMES_PAT = "|".join(sorted(EXPORTED_FIELD_TITLES))

# Flat-ODF writes an ordinary space after a field as <text:s/> and a real U+00A0 literally.
# Match only titled field elements and allow zero-width markers between the field and \xa0
# so a marker after a real U+00A0 field keeps the flag set without tripping on markers elsewhere.
_FIELD_NBSP_RE = re.compile(
    rf"(?:<text:(?:{_EXPORTED_FIELD_NAMES_PAT})\b[^>]*/>|</text:(?:{_EXPORTED_FIELD_NAMES_PAT})>)"
    r"(?:</?text:span[^>]*>|<text:(?:change|bookmark|reference-mark|soft-page-break)[a-z-]*\b[^>]*/>)*\xa0"
)


def has_field_nbsp(fodt: str) -> bool:
    """Return True when flat-ODF *fodt* has a literal U+00A0 after a field."""
    return _FIELD_NBSP_RE.search(fodt) is not None


# body.xsl (filter/source/xslt/odf2xhtml/export/xhtml) writes a newline after each field span, and
# the export writes a space right after a field as nbsp. Left alone, an import reads them as two spaces.
# Styled fields and tails sit in separate wrapper spans, so allow non-field span tags between the
# newline and the nbsp. When *keep_wrapped_nbsp* is True (the flat-ODF sidecar holds a real U+00A0
# after a field), leave the nbsp intact across wrapper spans instead of guessing whether it was a space.
# The [^\s<&\xa0] lookahead keeps an nbsp before an entity or tag (e.g. "1 &amp; 2", "1 <b>of</b>"); it still does not grow.
_FIELD_BREAK_RE = re.compile(
    r'(<span title="[a-z-]+"(?:\s*/>|>[^<]*</span>))\n'
    r'((?:</span>|<span\b(?![^>]*\btitle=)[^>]*>)*)'
    r'((?:\xa0|&nbsp;|&#160;)(?=[^\s<&\xa0]|<span title=))?'
)


def _drop_field_breaks(body: str, *, keep_wrapped_nbsp: bool = False) -> str:
    # crosshair: off
    def _sub(m: re.Match[str]) -> str:
        wrapped = m.group(2)
        nbsp = m.group(3)
        if not nbsp:
            return m.group(1) + wrapped
        return m.group(1) + wrapped + (nbsp if keep_wrapped_nbsp and wrapped else " ")

    return _FIELD_BREAK_RE.sub(_sub, body)


# xmloff/source/text/txtparae.cxx exportCharacterData starts rPrevCharIsSpace = true at
# paragraph start and only text characters reset it, not frame portions (inline images
# or inline Math formulas), so a space after any inline frame (whether at paragraph start
# or after a preceding space) becomes <text:s/> and common/body.xsl
# write-breakable-whitespace emits &#160;.
# The [^\s<&] lookahead keeps an nbsp before a tag, an entity, or a second space;
# only </span> (inline frame) wrappers match because after a <div> wrapper a plain
# space would be dropped as paragraph-start whitespace.
_FRAME_SPACE_RE = re.compile(r'((?:<img\b[^>]*>(?:</p>)?|</math> ?)</span>)\xa0(?=[^\s<&])')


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
# write-breakable-whitespace(8), emitting four alternating U+00A0 / ASCII-space pairs for
# tabs inside <text:span>, <text:h>, <text:list-item>, frame paragraphs (<div class="paragraph-*">),
# and non-hyperlinked index entries (common/table_of_content.xsl:44, body.xsl:434,468).
# Requiring no preceding space/NBSP (via _prev_char) keeps mid-paragraph <text:s> runs,
# and disallowing a trailing NBSP avoids splitting odd-length runs. At paragraph start,
# xmloff (xmloff/source/text/txtparae.cxx:3757) writes 8*k leading spaces as <text:s text:c="8"/>
# with identical bytes: direct non-list <p> text skips paragraph start (direct tabs there use
# tabHandling spans), and has_tabs=False skips this pass altogether; in headings, lists, and
# spans, mapping 8*k leading spaces to '\t' when the document also holds a tab remains an accepted cost.
# SpaceRuns settles most cases first, from the text in front of the run.


_EXPORT_SPACE_PAIRS_RE = re.compile(r"(?:\xa0 ){4,}")


def _text_tail(text: str) -> str:
    """The last characters of *text* without spaces, enough to tell places in a document apart."""
    return "".join(ch for ch in text[-200:] if ch == "\t" or not ch.isspace())[-8:]


def _trailing_space_count(text: str, prior: int = 0) -> int:
    """Spaces and NBSPs at the end of *text*, carrying *prior* forward when *text* has no other character."""
    shown = text.rstrip(" \xa0")
    return len(text) - len(shown) + (0 if shown else prior)


class SpaceRuns(NamedTuple):
    """Text tails in front of the document's tabs, and in front of its runs of 8 or more spaces."""

    tabs: frozenset[str]
    spaces: frozenset[str]
    # (tail, leading_spaces, tab_count) for 8+ spaces immediately followed by tab_count tabs;
    # recording tab_count keeps a longer run of real spaces (e.g. 16 more spaces) from matching as extra tabs.
    spaces_then_tab: frozenset[tuple[str, int, int]] = frozenset()


_FODT_NOTE_RE = re.compile(r"<(text:note|office:annotation)\b[^>]*>.*?</\1>", re.DOTALL)
_FODT_TEXT_TOKEN_RE = re.compile(r"<(/?[\w:.-]+)([^>]*)>|([^<]+)")
_FODT_SPACE_COUNT_RE = re.compile(r'\btext:c="(\d+)"')


def parse_fodt_space_runs(fodt: str) -> SpaceRuns:
    """Collect the text in front of each tab and each long run of spaces, which the XHTML export writes alike."""
    # crosshair: off
    body = fodt[max(fodt.find("<office:text"), 0) :]
    tabs: set[str] = set()
    spaces: set[str] = set()
    spaces_then_tab: set[tuple[str, int, int]] = set()
    tail = ""
    trailing = 0  # Spaces since the last non-space character.
    pending_tabs: tuple[str, int, int] | None = None
    for m in _FODT_TEXT_TOKEN_RE.finditer(_FODT_NOTE_RE.sub("", body)):
        tag, attrs, text = m.groups()
        if pending_tabs is not None and tag not in ("text:tab", "/text:tab"):
            spaces_then_tab.add(pending_tabs)
            pending_tabs = None
        if text is not None:
            text = _html.unescape(text)
            for run in _EXPORT_SPACE_PAIRS_RE.finditer(text):
                spaces.add(_text_tail(tail + text[: run.start()]))
            tail = _text_tail(tail + text)
            trailing = _trailing_space_count(text, trailing)
        elif tag in ("text:p", "text:h", "text:line-break"):
            tail = ""
            trailing = 0
        elif tag == "text:tab":
            tabs.add(tail)
            if pending_tabs is not None:
                pending_tabs = (pending_tabs[0], pending_tabs[1], pending_tabs[2] + 1)
            elif trailing >= 8:
                pending_tabs = (tail, trailing, 1)
            trailing = 0
            tail = _text_tail(tail + "\t")
        elif tag == "text:s":
            count = _FODT_SPACE_COUNT_RE.search(attrs)
            n = int(count.group(1)) if count is not None else 1
            trailing += n
            if n >= 8:
                spaces.add(tail)
    if pending_tabs is not None:
        spaces_then_tab.add(pending_tabs)
    return SpaceRuns(frozenset(tabs), frozenset(spaces), frozenset(spaces_then_tab))


def _restore_exported_tabs(
    text: str,
    *,
    prev_char: str = "",
    skip_para_start: bool = False,
    tail: str = "",
    leading_spaces: int = 0,
    space_runs: SpaceRuns = SpaceRuns(frozenset(), frozenset()),
) -> str:
    # crosshair: off
    if "\xa0 " not in text:
        return text

    def restored(m: re.Match[str], before: str) -> str:
        run = m.group(0)
        prev = text[m.start() - 1] if m.start() else prev_char
        at_para_start = skip_para_start and prev == ""
        if space_runs.spaces_then_tab and not at_para_start:
            # Mid-text, a real run of N+8*k spaces sharing the same 8-char tail as N spaces + k tabs
            # has identical XHTML bytes and remains an accepted cost.
            spaces = _trailing_space_count(out, leading_spaces) + len(run)
            for count in range(8, len(run) + 1, 8):
                if (before, spaces - count, count // 8) in space_runs.spaces_then_tab:
                    return run[: len(run) - count] + "\t" * (count // 8)
        is_tab, is_spaces = before in space_runs.tabs, before in space_runs.spaces
        if is_tab and not is_spaces:
            # Spaces in front of a tab continue its pattern of pairs.
            pairs = len(run) // 2
            return "\xa0 " * (pairs % 4) + "\t" * (pairs // 4)
        if (
            (is_spaces and not is_tab)
            or prev in (" ", "\xa0")
            or at_para_start
            or text[m.end() : m.end() + 1] == "\xa0"
            or len(run) % 8
        ):
            return run
        return "\t" * (len(run) // 8)

    out = ""
    end = 0
    for m in _EXPORT_SPACE_PAIRS_RE.finditer(text):
        out += text[end : m.start()]
        out += restored(m, _text_tail(tail + out))
        end = m.end()
    return out + text[end:]


_SELF_CLOSED_P_RE = re.compile(r"<(p|h[1-6])\b([^>]*?)\s*/>", re.IGNORECASE)
_BLANK_P_RE = re.compile(r"(<(p|h[1-6])\b[^>]*>(?:<(?:a|span)\b[^>]*/>)*)(</\2>)", re.IGNORECASE)


def _fill_blank_paragraphs(body: str) -> str:
    """Give each blank paragraph that holds only a page break or bookmark the ``&nbsp;`` other blank ones have.

    ``create-paragraph`` (``xhtml/body.xsl``) writes the filler only when the ODF paragraph has no child
    element at all. Without it the HTML import makes no paragraph.
    """
    # crosshair: off
    return _BLANK_P_RE.sub("\\1\xa0\\3", _SELF_CLOSED_P_RE.sub(r"<\1\2></\1>", body))


def xhtml_to_semantic_html(
    full_xhtml: str,
    autostyle_parents: dict[str, str] | None = None,
    autostyle_overrides: dict[str, str] | None = None,
    autostyle_list_styles: dict[str, str] | None = None,
    *,
    list_restarts: dict[int, int] | None = None,
    has_tabs: bool | None = None,
    has_field_nbsp: bool = False,
    space_runs: SpaceRuns | None = None,
    list_paragraphs: list[ListParagraphMeta] | None = None,
    bookmark_ranges: dict[str, BookmarkRangeSpec] | None = None,
    paragraph_styles: Iterable[str] | None = None,
    section_names: Iterable[str] | None = None,
    bookmark_names: Iterable[str] | None = None,
    fodt_sections: list[str] | None = None,
    fodt_ambiguous_styles: dict[str, list[str]] | None = None,
    text_line_through: Iterable[str] | None = None,
    text_no_line_through: Iterable[str] | None = None,
    para_line_through: Iterable[str] | None = None,
    text_case: Mapping[str, str] | None = None,
    para_case: Mapping[str, str] | None = None,
    text_fonts: Mapping[str, str] | None = None,
    automatic_color: Collection[str] = frozenset(),
    colored_paras: Collection[str] = frozenset(),
    para_char_bg_kinds: Sequence[tuple[bool, str]] | None = None,
    outline_numbered_styles: Iterable[str] | None = None,
) -> str:
    """Convert raw LO ``XHTML Writer File`` output to the agent-facing semantic HTML.

    Single entry point: parse the ``<style>`` block, extract the body, inline char overrides,
    emit ``data-lo-style`` tokens by looking up filter-encoded names from *paragraph_styles*,
    restore section ``<div id>`` and bookmark ``<a href="#...">`` names via the shared XHTML
    id map, and drop trailing ghost paragraphs. Pure string work — unit-testable without LO.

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
    *has_field_nbsp* is True when the flat-ODF sidecar contains a literal U+00A0 after a
    field, so wrapper-separated nbsp after a field span is kept instead of normalized.
    *list_paragraphs* — ``ListParagraphMeta`` entries from the live body walk; emits
    ``data-lo-list-id`` (for non-default named lists and all automatic-style lists),
    ``data-lo-list-level`` (for nested levels > 0), and ``data-lo-list-unnumbered="true"``
    (for unnumbered list entries) when aligned, or drops them for the whole read if the
    export has extra list items (e.g. frames or footnotes).
    *fodt_sections* and *fodt_ambiguous_styles* disambiguate colliding section ids or CSS
    style suffixes when aligned with the body walk, and are dropped if misaligned.
    *outline_numbered_styles* names parent styles numbered by Outline, so their unnumbered
    paragraphs also get ``data-lo-list-unnumbered="true"``.
    """
    # crosshair: off
    raw_map, norm_map = parse_style_block(full_xhtml)
    m = _BODY_RE.search(full_xhtml or "")
    body = _fill_blank_paragraphs(
        _drop_field_breaks(
            _space_after_inline_frame(
                _drop_image_title_text(m.group(1).strip() if m else (full_xhtml or ""))
            ),
            keep_wrapped_nbsp=has_field_nbsp,
        )
    )
    style_tuple = tuple(paragraph_styles) if paragraph_styles is not None else None
    section_tuple = tuple(section_names) if section_names is not None else None
    bookmark_tuple = tuple(bookmark_names) if bookmark_names is not None else None
    outline_set = frozenset(outline_numbered_styles) if outline_numbered_styles is not None else None

    def run(
        paragraphs: list[ListParagraphMeta] | None,
        sections: list[str] | None,
        ambig_styles: dict[str, list[str]] | None,
        *,
        infer_list_unnumbered: bool = False,
    ) -> _SemanticTransformer:
        tr = _SemanticTransformer(
            raw_map,
            norm_map,
            autostyle_parents,
            autostyle_overrides,
            autostyle_list_styles,
            list_restarts=list_restarts,
            has_tabs=has_tabs,
            space_runs=space_runs,
            list_paragraphs=paragraphs,
            infer_list_unnumbered=infer_list_unnumbered,
            bookmark_ranges=bookmark_ranges,
            paragraph_styles=style_tuple,
            section_names=section_tuple,
            bookmark_names=bookmark_tuple,
            fodt_sections=sections,
            fodt_ambiguous_styles=ambig_styles,
            text_line_through=text_line_through,
            text_no_line_through=text_no_line_through,
            para_line_through=para_line_through,
            text_case=text_case,
            para_case=para_case,
            text_fonts=text_fonts,
            automatic_color=automatic_color,
            colored_paras=colored_paras,
            para_char_bg_kinds=para_char_bg_kinds,
            outline_numbered_styles=outline_set,
        )
        tr.feed(body)
        tr.close()
        return tr

    cur_lists = list_paragraphs
    cur_sections = fodt_sections
    cur_ambig = fodt_ambiguous_styles
    infer_unnumbered = False
    tr = run(cur_lists, cur_sections, cur_ambig)
    # Drop any positional sidecar feed that did not align with the XHTML walk (e.g. extra
    # paragraphs in frames or footnotes), so a misaligned feed never moves a name onto the wrong element.
    rerun = False
    if cur_lists is not None and not tr.list_ids_aligned:
        cur_lists = None
        infer_unnumbered = True
        rerun = True
    if cur_sections and not tr.sections_aligned:
        cur_sections = None
        rerun = True
    if cur_ambig and not tr.ambiguous_styles_aligned:
        cur_ambig = None
        rerun = True
    if rerun:
        tr = run(cur_lists, cur_sections, cur_ambig, infer_list_unnumbered=infer_unnumbered)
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
    """Mark wholly struck paragraphs and split leading deleted blocks in flat ODF, or return None.

    ``SwXMLExport::exportDoc`` sets ``RedlineFlags::ShowInsert``
    (``sw/source/filter/xml/xmlexp.cxx``), which hides deletions via
    ``SwRangeRedline::Hide`` / ``MoveToSection`` (``sw/source/core/doc/docredln.cxx``),
    whose ``MoveAndJoin`` joins paragraphs across a multi-paragraph deletion the same
    way Accept All (``SwDoc::DeleteAndJoin``) does. When live content already precedes
    ``<text:change/>`` in the paragraph, the deleted break stays joined so a
    subsequent write-back does not restore it. When no live content precedes
    ``<text:change/>``, leading wholly struck blocks are split out and marked
    with ``DELETED_MARK`` so the transformer omits only struck paragraphs while
    preserving real blank paragraphs and pre-Accept list numbers.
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
        if stack[para].live:
            continue
        # A paragraph in a list item becomes a new item, so it keeps its number.
        top = para - 1 if para > 0 and stack[para - 1].name == "text:list-item" else para
        out.append(fodt[pos:m.start()] if len(cid_blocks) > 1 else fodt[pos:m.end()])
        pos = m.end()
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
            if i < len(cid_blocks) - 1 or block.has_content:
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
# svg:title and text come out without a wrapper. common/body.xsl drops draw:custom-shape and
# draw:g whole; custom-shape is rewritten here so .docx text boxes (Word text boxes reopen as
# CustomShape, oox/source/shape/WpsContext.cxx setTextBox) appear in full reads. draw:g stays
# dropped, and draw:frame gets a wrapper (createDrawFrame).
_BARE_SHAPES = frozenset("draw:" + n for n in (
    "rect", "line", "polyline", "polygon", "regular-polygon", "path", "circle", "ellipse",
    "connector", "caption", "measure", "control", "custom-shape"))
_EMPTY_DRAW_LINK_RE = re.compile(r"<draw:a\b[^<>]*>\s*</draw:a>")
_MATH_OBJECT_RE = re.compile(r"\s*<math\b")
_DRAW_NAME_ATTR_RE = re.compile(r'\bdraw:name="([^"]*)"')


def _odf_draw_name(attrs: str) -> str:
    """Return the ``draw:name`` attribute from an ODF tag's attribute text, or ``""``."""
    match = _DRAW_NAME_ATTR_RE.search(attrs)
    return match.group(1) if match else ""


def _fodt_draw_id_counts(fodt: str) -> dict[str, int]:
    """Count encoded XHTML ids of named ``draw:*`` objects in *fodt*.

    ``encode_xhtml_id`` is the id the XHTML export writes, so two names that
    encode to the same id share one wrapper id. Frames and every other named
    drawing object count, because a custom shape whose id is not unique cannot
    be swapped back onto one live object.
    """
    counts: dict[str, int] = {}
    for match in _ODF_TAG_RE.finditer(fodt):
        close, tag, attrs, _empty = match.groups()
        if close or not tag.startswith("draw:"):
            continue
        encoded = encode_xhtml_id(_odf_draw_name(attrs))
        if encoded:
            counts[encoded] = counts.get(encoded, 0) + 1
    return counts


def _drawing_text_children(body: str) -> str:
    """Return the text and table children of a shape body, dropping surrounding non-text siblings.

    ``XMLShapeExport::ImpExportCustomShape`` (xmloff/source/draw/shapeexport.cxx) writes
    description, events and glue points, then text, then ``ImpExportEnhancedGeometry``.
    Those trailing geometry nodes would otherwise sit inside the rewritten ``draw:text-box``.
    A table in a text box is a ``loext:table`` sibling of the paragraphs
    (``SwXMLExport::ExportTable``, ``sw/source/filter/xml/xmltble.cxx``), so the slice
    starts at the first ``text:`` or ``loext:table`` and ends at ``draw:enhanced-geometry``.
    """
    starts = [idx for idx in (body.find("<text:"), body.find("<loext:table")) if idx >= 0]
    if not starts:
        return ""
    text_at = min(starts)
    depth = 0
    end = len(body)
    for m in _ODF_TAG_RE.finditer(body, text_at):
        close, tag, _attrs, empty = m.groups()
        if depth == 0 and tag == "draw:enhanced-geometry":
            end = m.start()
            break
        if not empty:
            depth += -1 if close else 1
    return body[text_at:end]


def _exportable_drawing(name: str, attrs: str, body: str) -> str:
    # shapeexport.cxx writes title, events and glue points before the text.
    text = _drawing_text_children(body)
    if name == "draw:object" or not text or not re.sub(r"<[^<>]*>", "", text).strip():
        return ""
    return "<draw:frame%s><draw:text-box>%s</draw:text-box></draw:frame>" % (attrs, text)


def simplify_drawings(fodt: str) -> str:
    """Rewrite bare shapes with text as text-box frames and drop empty shapes and non-math OLE objects.

    Non-math ``draw:object`` elements are dropped whole (keeping any sibling ``draw:image``
    preview) because the reloaded copy holds a real OLE object and LibreOffice writes its
    metadata again on export, so trimming only metadata cannot work. Nesting depth is
    counted because an embedded Writer document can hold its own ``draw:object``.
    A ``draw:custom-shape`` stays out of the read when it has no ``draw:name``, when its
    encoded XHTML id is shared with another drawing object, or when it sits inside a
    ``draw:text-box``: the write path cannot keep one live shape for those wrappers, and
    a nested shape's text is not part of the enclosing frame's plain text.
    """
    # crosshair: off
    out: list[str] = []
    pos = 0
    name = ""
    attrs = ""
    start = 0
    end = 0
    depth = 0
    drop_shape = False
    text_box_depth = 0
    id_counts = _fodt_draw_id_counts(fodt)
    for m in _ODF_TAG_RE.finditer(fodt):
        close, tag, tag_attrs, empty = m.groups()
        if depth:
            if tag == name and not empty:
                depth += -1 if close else 1
            if depth:
                continue
            replacement = (
                "" if drop_shape else _exportable_drawing(name, attrs, fodt[end:m.start()])
            )
            out.extend((fodt[pos:start], replacement))
            pos = m.end()
            drop_shape = False
        elif close:
            if tag == "draw:text-box" and text_box_depth:
                text_box_depth -= 1
            continue
        elif tag == "draw:text-box" and not empty:
            text_box_depth += 1
        elif tag in _BARE_SHAPES or (
            tag == "draw:object" and not empty and not _MATH_OBJECT_RE.match(fodt, m.end())
        ):
            name, attrs, start, end = tag, tag_attrs, m.start(), m.end()
            drop_shape = False
            if tag == "draw:custom-shape":
                shape_name = _odf_draw_name(tag_attrs)
                encoded = encode_xhtml_id(shape_name)
                drop_shape = (
                    not shape_name
                    or text_box_depth > 0
                    or id_counts.get(encoded, 0) != 1
                )
            if empty:
                out.append(fodt[pos:start])
                pos = end
                drop_shape = False
            else:
                depth = 1
    if not out:
        return fodt
    return _EMPTY_DRAW_LINK_RE.sub("", "".join(out) + fodt[pos:])


class HeadingLabel(NamedTuple):
    """One live outline paragraph: exported heading level, ListLabelString, text, list flag."""

    level: int
    label: str
    text: str
    is_list: bool = False


# LibreOffice's XHTML export (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl,
# template create-heading-anchor2) builds heading ids as "a_" + heading number + "_" +
# title with spaces, punctuation, and non-ASCII characters folded to "_". Building the
# pattern from the heading keeps ASCII letters/digits exact and lets other characters
# match either "_" or themselves, avoiding cross-script collisions (e.g. Cyrillic).
def heading_id_pattern(heading: str) -> str:
    # Per-character re.escape loop over unbounded input
    # crosshair: off
    parts: list[str] = []
    for ch in heading:
        escaped = re.escape(ch)
        # Emit a plain "_" when ch is "_" (or escapes to "_") so runs of underscores
        # never become "(?:_|_)" and trigger exponential regex backtracking on misses.
        if (ch.isascii() and ch.isalnum()) or escaped == "_":
            parts.append(escaped)
        else:
            parts.append(f"(?:_|{escaped})")
    return "".join(parts)


# LibreOffice's XHTML export (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:1242-1313,
# templates create-heading-anchor and create-heading-anchor2) emits
# <hN><a id="a_<num>_<title>"><span [class="heading_numbering"]>num</span></a>Title</hN>
# (or <span/> when unnumbered) as the first child of each outline heading.
# html_export.shorten_outline_anchor_ids replaces long a__ heading ids with this form, dropping the label.
_SHORT_OUTLINE_ID_RE = re.compile(r"a__[0-9a-f]{8}")
EXPORT_HEADING_ANCHOR_RE = re.compile(
    r'(?P<open><h(?P<level>[1-6])\b[^>]*>)\s*<a id="(?P<id>a_[^"]*)">\s*'
    r'(?P<span><span\b[^>]*?)(?:/>|>(?P<label>[^<]*)</span>)(?P<close>\s*</a>)'
)

# LibreOffice's XHTML export (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:2069-2157)
# emits list-item labels as <span style="display:block;float:(left|right);min-width:...">label</span>.
# The class is the list level's character style (or omitted), so the float/min-width style
# identifies the exported label regardless of style name. Each comment must end at its first
# '-->'; under DOTALL, '.*?' lets one comment span several, causing 2^k backtracking on an unclosed </span>.
_EXPORT_LIST_LABEL_INNER = (
    rf'(?P<span><span\b(?=[^>]*\bstyle=(?:"[^"]*{_LIST_LABEL_STYLE_RE.pattern}[^"]*"'
    rf"|\'[^\']*{_LIST_LABEL_STYLE_RE.pattern}[^\']*\'))[^>]*?)"
    r'(?:/>|>(?P<label>(?:[^<]|<!--(?:(?!-->).)*-->)*)</span>)'
)
EXPORT_LIST_LABEL_RE = re.compile(_EXPORT_LIST_LABEL_INNER, re.DOTALL)

# LibreOffice's XHTML export (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:2636-2685,
# text:h in mode list-item-children) emits list-numbered headings as
# <hN ...><span style="display:block;float:...;min-width:...">label</span>
# <a id="a_<label>_<title>">...title...</a><span class="odfLiEnd"/>&#160;</hN>, where
# N is the 1-based list depth (NumberingLevel + 1, 1..10). The float span is optional
# so write-back unwrapping also matches headings whose label span was edited out;
# relabelling requires m["span"] is not None.
EXPORT_LIST_HEADING_ANCHOR_RE = re.compile(
    r'(?P<prefix>(?P<open><h(?P<level>10|[1-9])\b(?P<attrs>[^>]*)>\s*)'
    r'(?:' + _EXPORT_LIST_LABEL_INNER + r'(?P<between>\s*))?)'
    r'<a id="(?P<id>a_[^"]*)">',
    re.DOTALL,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def export_list_label_text(raw_label: str | None) -> str:
    """Return unescaped label text from an ``EXPORT_LIST_LABEL_RE`` ``label`` capture."""
    return _html.unescape(_HTML_COMMENT_RE.sub("", raw_label or ""))


def export_heading_title_start(label: str, anchor_id: str) -> int | None:
    """Return the index in *anchor_id* after ``a_<label>_``, or ``None`` if *label* does not match."""
    # Dynamic regex match over unbounded input
    # crosshair: off
    # A shortened id began "a__", so its label was empty or began with a character the id writes as "_".
    if _SHORT_OUTLINE_ID_RE.fullmatch(anchor_id) and not re.match("[A-Za-z0-9]", label):
        return len("a__")
    normalized = " ".join(label.split())
    m = re.match("a_" + heading_id_pattern(normalized) + "_", anchor_id)
    if m is None and label != normalized:
        # body.xsl:2674 omits normalize-space() on $listLabelElement, preserving leading/trailing spaces.
        m = re.match("a_" + heading_id_pattern(label) + "_", anchor_id)
    return m.end() if m is not None else None


_HEADING_BOUNDARY_RE = re.compile(r"</?h(?:10|[1-9])\b")


def visible_html_text(fragment: str) -> str:
    """Tag-stripped, entity-unescaped text of an HTML fragment."""
    return _html.unescape(HTML_TAG_RE.sub("", fragment))


def _fold(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _heading_visible_fold(xhtml: str, pos: int) -> str:
    end_m = _HEADING_BOUNDARY_RE.search(xhtml, pos)
    frag = xhtml[pos : end_m.start()] if end_m is not None else xhtml[pos:]
    return _fold(visible_html_text(frag))


class _ExportHeadingAnchor(NamedTuple):
    match: re.Match[str]
    title_start: int
    level: int
    id_fold: str
    text_fold: str
    is_list: bool = False


def _anchor_matches(
    live_level: int,
    live_fold: str,
    live_is_list: bool,
    anchor: _ExportHeadingAnchor,
    *,
    exact: bool = False,
) -> bool:
    if live_is_list != anchor.is_list or live_level != anchor.level:
        return False
    if exact:
        return live_fold == anchor.id_fold or live_fold == anchor.text_fold
    return live_fold in anchor.id_fold or live_fold in anchor.text_fold


def relabel_export_heading_numbers(xhtml: str, headings: Sequence[HeadingLabel]) -> str:
    """Replace filter-counted heading anchor numbers with live ``ListLabelString`` values.

    ``filter/source/xslt/odf2xhtml/export/xhtml/body.xsl`` computes outline heading numbers
    from ``preceding-sibling::text:h`` (:1343-1460) inside ``create-heading-anchor`` /
    ``create-heading-anchor2`` (:1242-1313), drops headings without text nodes (:1187), and
    emits list-numbered headings with a float label span and ``<a id="a_<label>_<title>">``
    in ``text:h`` mode ``list-item-children`` (:2636-2685). Those labels disagree with
    Writer's live ``ListLabelString`` on unnumbered headings, restarts, sections, tables,
    legal numbering, tracked-deletion copies, and scratch-copy range/selection reads.

    Each matching anchor takes the next live heading of the same kind (outline or
    list-numbered) and ``<hN>`` level whose alphanumeric fold appears in either the anchor's
    id title or its visible heading text (LibreOffice writes non-ASCII id characters as
    ``_``); anchors with no live match (such as headings inside text frames or footnotes)
    show no number. An exact fold match is preferred over containment: a substring-only
    match yields to an unmatched later exact anchor (so an earlier frame heading containing
    a body title does not steal its number), and a stray containment-only live entry yields
    to a later exact live entry. On a miss, any live entry that matches no remaining anchor
    is skipped so a stray live heading does not stall the rest of the document; if an
    unmatched live entry still matches a later anchor's level, kind, and fold, the pointer
    pauses until that anchor is reached. To avoid stalls or mis-pairing, the live walk
    excludes tracked-deleted text, struck tables, and empty-fold headings.
    """
    # Regex scan and html.unescape over unbounded XHTML
    # crosshair: off
    if 'id="a_' not in xhtml:
        return xhtml
    matches: list[_ExportHeadingAnchor] = [
        _ExportHeadingAnchor(
            m,
            start,
            int(m["level"]),
            _fold(_html.unescape(m["id"][start:])),
            _heading_visible_fold(xhtml, m.end()),
        )
        for m in EXPORT_HEADING_ANCHOR_RE.finditer(xhtml)
        if (start := export_heading_title_start(_html.unescape(m["label"] or ""), m["id"])) is not None
    ]
    # Outline anchors place <span> inside <a>; list anchors place the float <span> before <a>,
    # so the two patterns match disjoint headings and sorting by match.start() gives document order.
    if "display:block;float:" in xhtml:
        for m in EXPORT_LIST_HEADING_ANCHOR_RE.finditer(xhtml):
            if m["span"] is None:
                continue
            raw_label = export_list_label_text(m["label"])
            start = export_heading_title_start(raw_label, m["id"])
            if start is not None:
                matches.append(
                    _ExportHeadingAnchor(
                        m,
                        start,
                        int(m["level"]),
                        _fold(_html.unescape(m["id"][start:])),
                        _heading_visible_fold(xhtml, m.end()),
                        is_list=True,
                    )
                )
        matches.sort(key=lambda a: a.match.start())
    if not matches:
        return xhtml
    live = [
        (h.level if h.is_list else min(h.level, 6), h.label, folded, h.is_list)
        for h in headings
        if (folded := _fold(h.text))
    ]

    def _has_unmatched_later_exact(live_idx: int, after_anchor: int) -> bool:
        lvl, _lbl, fld, is_lst = live[live_idx]
        later_exact = sum(
            1 for j in range(after_anchor + 1, len(matches))
            if _anchor_matches(lvl, fld, is_lst, matches[j], exact=True)
        )
        later_live = sum(
            1 for k in range(live_idx + 1, len(live))
            if live[k][0] == lvl and live[k][2] == fld and live[k][3] == is_lst
        )
        return later_exact > later_live

    out: list[str] = []
    cursor = 0
    idx = 0
    for a_idx, anchor in enumerate(matches):
        # Skip live entries that cannot match this or any remaining anchor (for example a
        # heading without text nodes dropped by body.xsl:1187) so one stray live heading
        # does not blank every later heading; pause when live[idx] still matches a later
        # anchor (this anchor is an extra, e.g. a text frame or footnote heading). Also skip
        # a stray containment-only live entry when a later live entry matches this anchor
        # exactly and has no unmatched later exact anchor waiting for it.
        while idx < len(live):
            live_level, _live_label, live_fold, live_is_list = live[idx]
            if _anchor_matches(live_level, live_fold, live_is_list, anchor, exact=True):
                break
            has_later_match = any(
                _anchor_matches(live_level, live_fold, live_is_list, matches[j])
                for j in range(a_idx + 1, len(matches))
            )
            if _anchor_matches(live_level, live_fold, live_is_list, anchor):
                if has_later_match:
                    break
                later_exact_live = any(
                    _anchor_matches(live[k][0], live[k][2], live[k][3], anchor, exact=True)
                    and not _has_unmatched_later_exact(k, a_idx)
                    for k in range(idx + 1, len(live))
                )
                if not later_exact_live:
                    break
            elif has_later_match:
                break
            idx += 1
        label = ""
        if idx < len(live):
            live_level, live_label, live_fold, live_is_list = live[idx]
            if _anchor_matches(live_level, live_fold, live_is_list, anchor):
                # A frame heading exported before the body heading whose title contains the
                # body title must not take its number; defer when unmatched later exact
                # anchors exceed later live entries with the same level, fold, and kind.
                if _anchor_matches(live_level, live_fold, live_is_list, anchor, exact=True) or not _has_unmatched_later_exact(idx, a_idx):
                    label = live_label
                    idx += 1
        m = anchor.match
        title = m["id"][anchor.title_start :]
        # heading_id_pattern accepts "_" for every character that is not an ASCII letter or
        # digit, so strip_export_heading_numbers always recognises the rebuilt id, and the id
        # needs no attribute escaping.
        idl = "".join(ch if (ch.isascii() and ch.isalnum()) else "_" for ch in " ".join(label.split()))
        span_end = ">" + _html.escape(label, quote=False) + "</span>" if label else "/>"
        out.append(xhtml[cursor : m.start()])
        if anchor.is_list:
            out.append(
                m["open"]
                + m["span"]
                + span_end
                + m["between"]
                + '<a id="a_' + idl + "_" + title + '">'
            )
        else:
            out.append(m["open"] + '<a id="a_' + idl + "_" + title + '">' + m["span"] + span_end + m["close"])
        cursor = m.end()
    out.append(xhtml[cursor:])
    return "".join(out)
