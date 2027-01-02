# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write identity helper for Writer UNO tests.

Two entry points:
- ``assert_roundtrip(ctx, doc, op="full", ...)`` snapshots *doc*, runs the read-then-write cycle(s)
  for *op* (``"full"``, ``"search"``, ``"edit3"``, ``"range"``, ``"plain"``, ``"paragraph"``,
  ``"list"``, ``"span"``, ``"header"``, or ``"footer"``), and asserts the snapshot is unchanged
  (or changed only in the edited paragraph's text for ``"edit3"`` and ``"plain"``). With
  ``record=True``, enables ``RecordChanges`` and checks the text, paragraph style and list
  label (``ListLabelString``) of body, header/footer, note and frame paragraphs, and comments, after
  ``Accept All`` and ``Reject All`` on ODT-reloaded copies, after ``Reject All`` on the live
  document after the ODT save, and, only when *fresh_copy* is passed (the ``record_*`` matrix),
  after ``Reject All`` on a never-saved fresh copy. One leftover empty body paragraph per
  write-back is allowed, directly after the written block in the Accept All baseline, on Accept
  All for whole-paragraph ops (``full``, ``search``, ``edit3``, ``range``, ``paragraph``, ``list``).
  Returns the number of write-backs run (0 when *op* does not apply or
  hits a documented product guard that leaves the document intact).
- ``@roundtrip`` decorates a ``@with_native_doc("writer")`` test to run ``assert_roundtrip`` on the
  document's final state when ``WRITERAGENT_ROUNDTRIP_FULL=1``; otherwise the wrapped test still
  runs and the extra pass is skipped.

Normalisations (and nothing else):
- ``ListId`` is mapped to its order-of-first-appearance ordinal because write-backs generate new ids.
- Autostyle names (``P1``, ``T1``) are omitted, and automatic numbering style names not present in
  the document's ``NumberingStyles`` family (other than ``"Outline"``) are normalised to ``"<auto>"``.
- ``SoftPageBreak`` portions are skipped because they depend on layout.
- A container portion (``ContentControl``, ``InContentMetadata``, or ``MetadataField``, via
  ``nested_portions``) is recorded with a start marker (or the ``TextField`` entry for a
  ``MetadataField``), its inner portions, and an end marker.
  Without the end marker, text at the end of the container reads the same inside and outside.
  LibreOffice leaves the outer portion's string empty and puts those inner runs in a child
  enumeration (``lcl_ExportHints`` and ``lcl_CreateMetaPortion``,
  ``sw/source/core/unocore/unoportenum.cxx``; ``SwXContentControl::createEnumeration``,
  ``unocontentcontrol.cxx:1393``; ``SwXMeta::createEnumeration``, ``unorefmk.cxx``).
- ``uno.Enum`` and ``uno.Char`` values are compared by ``.value``; UNO structs are flattened to
  tuples; ``NaN`` is normalised so equal ``NaN`` cell values compare equal.
- Regenerated annotation ``Name``/``ParentName`` ids are omitted in favour of resolving each reply's
  parent to its stable ``(Author, Content, parent_key)`` chain.
- Collection order of draw-page shapes, frames, graphics, embedded objects, comments and fields is
  sorted so object recreation order does not cause spurious diffs.
- Stacking order (``ZOrder``) is mapped to a relative rank among floating shapes so recreating a
  shape does not fail on raw draw-page index gaps.
- ``HoriOrientPosition`` and ``VertOrientPosition`` on frames, graphics and embedded objects are
  normalised to ``None`` unless placed freely (``HoriOrient``/``VertOrient == 0``), because layout
  writes computed offsets back into non-free orientation slots.
- Direct-vs-inherited property state is excluded by default so restatement does not fail the main
  check; pass ``include_direct=True`` to record ``(value, is_direct)`` pairs for stateful paragraph
  and character properties.
- Recorded Accept All on a whole-paragraph op allows one leftover empty body paragraph per
  write-back, directly after the written block in the Accept All baseline. ``plain``, ``span``,
  ``header`` and ``footer`` allow none, and Reject All allows none.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import math
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import UnknownPropertyException
from com.sun.star.lang import Locale
from com.sun.star.style import DropCapFormat, LineSpacing, TabStop
from com.sun.star.table import BorderLine, BorderLine2
from com.sun.star.text import GraphicCrop
from com.sun.star.uno import RuntimeException
from com.sun.star.util import Date, DateTime, DateTimeWithTimezone, DateWithTimezone, Duration, Time

from plugin.app import get_tools
from plugin.doc.text_helpers import nested_portions, normalize_linebreaks, read_visible_body
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory, pinned_writer_tool_context
from plugin.writer.page import REGION_PROPS, region_mirrors_shared
from tests.writer.doc_builders import accept_all_changes, body_elements, body_paragraphs, reject_all_changes
from tests.writer.html_blocks import block_span_for, replace_in_html_text

RoundTripOp = Literal[
    "full", "search", "edit3", "range", "plain", "paragraph", "list", "span", "header", "footer"
]
RecordOp = Literal[
    "record_full",
    "record_search",
    "record_edit3",
    "record_range",
    "record_plain",
    "record_paragraph",
    "record_list",
    "record_span",
    "record_header",
    "record_footer",
]


class RoundtripMismatchError(AssertionError):
    """Raised when a read-then-write cycle changes the document snapshot or fails unexpectedly.

    ``visible`` lists the changes a reader of the document would see (see :func:`visible`). It is
    empty when only hidden properties changed, and None when the failure is not a comparison of
    two wide snapshots without ``include_direct``.
    """

    def __init__(self, message: str, visible: list[str] | None = None) -> None:
        super().__init__(message)
        self.visible = visible


class RecordedOutcomeError(RoundtripMismatchError):
    """Accept All and/or Reject All differed; ``failed`` maps "accept", "reject" (ODT-reloaded), "session" (live Reject All after the ODT save) and "unsaved" (Reject All on a never-saved fresh copy) to each message."""

    def __init__(self, failed: dict[str, str]) -> None:
        super().__init__("\n".join(failed.values()))
        self.failed = failed


# LibreOffice model::ThemeColorType indices and default LibreOffice theme RGB values.
THEME_DARK1 = 0
THEME_ACCENT1 = 4
THEME_ACCENT2 = 5
ACCENT1_RGB = 0x18A303
ACCENT2_RGB = 0x0369A3


def complex_color_theme(cc: Any) -> int:
    """Return the theme color slot index (0..11) from an ``XComplexColor``, or ``-1`` when unthemed."""
    return int(cc.getThemeColorType()) if cc is not None else -1


_CHAR = (
    "CharStyleName",
    "CharWeight",
    "CharPosture",
    "CharUnderline",
    "CharUnderlineColor",
    "CharUnderlineHasColor",
    "CharWordMode",
    "CharStrikeout",
    "CharColor",
    "CharColorTheme",
    "CharBackColor",
    "CharHighlight",
    "CharFontName",
    "CharHeight",
    "CharFontNameAsian",
    "CharHeightAsian",
    "CharWeightAsian",
    "CharPostureAsian",
    "CharFontNameComplex",
    "CharHeightComplex",
    "CharWeightComplex",
    "CharPostureComplex",
    "CharLocale",
    "CharLocaleAsian",
    "CharLocaleComplex",
    "HyperLinkURL",
    "CharEscapement",
    "CharEscapementHeight",
    "CharCaseMap",
    "CharKerning",
    "CharHidden",
    "CharEmphasis",
    "CharShadowed",
)
_PARA_PLAIN = (
    "ParaStyleName",
    "OutlineLevel",
    "NumberingStyleName",
    "NumberingLevel",
    "ListLabelString",
    "NumberingIsNumber",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
)
_PARA_STATEFUL = (
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "PageDescName",
    "BreakType",
    "PageNumberOffset",
    "ParaTabStops",
    "ParaLineSpacing",
    "ParaKeepTogether",
    "ParaSplit",
    "ParaOrphans",
    "ParaWidows",
    "ParaBackColor",
    "WritingMode",
    "SnapToGrid",
)
_PARA_BATCH = _PARA_PLAIN + _PARA_STATEFUL + ("ListId",)
# Keys projected by ``wide=False`` from the single wide snapshot (used by ``@roundtrip`` on existing
# feature tests outside ``test_roundtrip_uno.py``).
_BASIC_CHAR_IDX = tuple(
    _CHAR.index(name)
    for name in (
        "CharWeight",
        "CharPosture",
        "CharUnderline",
        "CharStrikeout",
        "CharEscapement",
        "CharHeight",
        "CharFontName",
        "CharColor",
        "CharBackColor",
        "CharStyleName",
        "HyperLinkURL",
    )
)
_BASIC_PARA_KEYS = (
    "text",
    "ParaStyleName",
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "NumberingStyleName",
    "NumberingLevel",
    "ListLabelString",
    "NumberingIsNumber",
    "ParaIsNumberingRestart",
    "list",
    "anchored",
)
_TABLE_PROPS = (
    "RepeatHeadline",
    "HeaderRowCount",
    "TableTemplateName",
    "Width",
    "HoriOrient",
    "RelativeWidth",
    "IsWidthRelative",
    "BreakType",
    "PageDescName",
    "WritingMode",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "BackColor",
    "BackTransparent",
    "KeepTogether",
    "Split",
)
_ROW_PROPS = (
    "Height",
    "IsAutoHeight",
    "SizeType",
    "BackColor",
    "BackTransparent",
    "IsSplitAllowed",
)
_VISIBLE_ROW_PROPS = ("Height", "IsAutoHeight", "SizeType", "BackColor", "BackTransparent")
_CELL_PROPS = ("BackColor", "VertOrient")
_CELL_BORDERS = ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
_FIELD_KEY_PROPS = ("IsFixed", "IsDate", "SourceName", "ReferenceFieldPart", "NumberingType", "Offset", "Name")
_PAGE_STYLE_PROPS = (
    "Width",
    "Height",
    "IsLandscape",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "GutterMargin",
    "PageStyleLayout",
    "BackColor",
    "BackTransparent",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "TopBorder",
    "BottomBorder",
    "LeftBorder",
    "RightBorder",
    "BorderDistance",
    "TopBorderDistance",
    "BottomBorderDistance",
    "LeftBorderDistance",
    "RightBorderDistance",
    "HeaderIsOn",
    "HeaderHeight",
    "HeaderIsDynamicHeight",
    "HeaderBodyDistance",
    "HeaderDynamicSpacing",
    "HeaderLeftMargin",
    "HeaderRightMargin",
    "HeaderIsShared",
    "FooterIsOn",
    "FooterHeight",
    "FooterIsDynamicHeight",
    "FooterBodyDistance",
    "FooterDynamicSpacing",
    "FooterLeftMargin",
    "FooterRightMargin",
    "FooterIsShared",
    "FirstIsShared",
    "NumberingType",
    "FollowStyle",
    "WritingMode",
    "FootnoteHeight",
    "RegisterParagraphStyle",
)
_TEXT_COLUMNS_PROPS = (
    "AutomaticDistance",
    "SeparatorLineIsOn",
    "SeparatorLineStyle",
    "SeparatorLineColor",
    "SeparatorLineWidth",
    "SeparatorLineRelativeHeight",
    "SeparatorLineVerticalAlignment",
)
_PROTECT_PROPS = frozenset({"PositionProtected", "SizeProtected", "ContentProtected"})
_FRAME_PROPS = (
    "HoriOrient",
    "HoriOrientPosition",
    "HoriOrientRelation",
    "VertOrient",
    "VertOrientPosition",
    "VertOrientRelation",
    "Width",
    "Height",
    "FrameIsAutomaticHeight",
    "Surround",
    "TextWrap",
    "Opaque",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "IsFollowingTextFlow",
    "PositionProtected",
    "SizeProtected",
    "ContentProtected",
    "BackColor",
    "BackTransparent",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "TopBorder",
    "BottomBorder",
    "LeftBorder",
    "RightBorder",
    "Title",
    "Description",
)
_EMBEDDED_PROPS = tuple(p for p in _FRAME_PROPS if p != "FrameIsAutomaticHeight")
_GRAPHIC_PROPS = (
    "GraphicCrop",
    "HoriOrient",
    "HoriOrientPosition",
    "HoriOrientRelation",
    "VertOrient",
    "VertOrientPosition",
    "VertOrientRelation",
    "Surround",
    "TextWrap",
    "Opaque",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "GraphicRotation",
    "HoriMirroredOnEvenPages",
    "HoriMirroredOnOddPages",
    "VertMirrored",
    "Title",
    "Description",
    "HyperLinkURL",
    "HyperLinkName",
    "HyperLinkTarget",
    "PositionProtected",
    "SizeProtected",
    "ContentProtected",
)
_SHAPE_PROPS = (
    "AnchorType",
    "AnchorPageNo",
    "HoriOrient",
    "HoriOrientRelation",
    "VertOrient",
    "VertOrientRelation",
    "RotateAngle",
    "FillStyle",
    "FillColor",
    "FillColorTheme",
    "FillTransparence",
    "LineStyle",
    "LineColor",
    "LineWidth",
    "LineTransparence",
    "ZOrder",
    "Surround",
    "TextWrap",
    "Opaque",
    "Visible",
    "TextWordWrap",
    "TextAutoGrowHeight",
    "TextAutoGrowWidth",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "IsFollowingTextFlow",
    "Title",
    "Description",
    "Hyperlink",
    "MoveProtect",
    "SizeProtect",
)
_SHAPE_PROTECT_PROPS = frozenset({"MoveProtect", "SizeProtect"})
_SECTION_PROPS = (
    "IsVisible",
    "IsCurrentlyVisible",
    "IsProtected",
    "EditInReadonly",
    "Condition",
    "SectionLeftMargin",
    "SectionRightMargin",
    "DontBalanceTextColumns",
    "BackColor",
    "BackTransparent",
)
_HIDDEN_SECTION_PROPS = frozenset({"IsProtected", "EditInReadonly", "Condition"})
_FOOTNOTE_SETTINGS_PROPS = (
    "NumberingType",
    "StartAt",
    "FootnoteCounting",
    "Prefix",
    "Suffix",
    "BeginNotice",
    "EndNotice",
    "PositionEndOfDoc",
    "ParaStyleName",
    "PageStyleName",
    "CharStyleName",
    "AnchorCharStyleName",
)
_ENDNOTE_SETTINGS_PROPS = (
    "NumberingType",
    "StartAt",
    "Prefix",
    "Suffix",
    "ParaStyleName",
    "PageStyleName",
    "CharStyleName",
    "AnchorCharStyleName",
)
_NOTE_STYLE_PROPS = frozenset({"ParaStyleName", "PageStyleName", "CharStyleName", "AnchorCharStyleName"})
_CHAR_BORDER_PROPS = ("CharTopBorder", "CharBottomBorder", "CharLeftBorder", "CharRightBorder")
_PARA_BORDER_PROPS = ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
_RUN_ONLY_CHAR_PROPS = frozenset({"CharStyleName", "HyperLinkURL"})
_CHAR_STYLE_PROPS = tuple(p for p in _CHAR if p not in _RUN_ONLY_CHAR_PROPS) + _CHAR_BORDER_PROPS
_PARA_STYLE_PROPS = (
    _CHAR_STYLE_PROPS
    + _PARA_STATEFUL
    + _PARA_BORDER_PROPS
    + ("DropCapFormat", "NumberingStyleName", "OutlineLevel", "FollowStyle", "IsAutoUpdate")
)
_FRAME_STYLE_PROPS = (
    "AnchorType",
    "HoriOrient",
    "HoriOrientPosition",
    "HoriOrientRelation",
    "VertOrient",
    "VertOrientPosition",
    "VertOrientRelation",
    "Surround",
    "TextWrap",
    "Opaque",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "BackColor",
    "BackTransparent",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "TopBorder",
    "BottomBorder",
    "LeftBorder",
    "RightBorder",
)
_NUM_LEVEL_PROPS = (
    "NumberingType",
    "Prefix",
    "Suffix",
    "BulletChar",
    "StartWith",
    "ParentNumbering",
    "ListFormat",
    "IndentAt",
    "FirstLineIndent",
    "ListtabStopPosition",
    "Adjust",
    "CharStyleName",
)
CHART_CLSID = "12DCAE26-281F-416F-A234-C3086127382E"
_RUBY_PROPS = ("RubyText", "RubyIsAbove", "RubyAdjust", "RubyCharStyleName", "RubyPosition")
_HEADER_TEXT_PROPS = ("HeaderText", "HeaderTextFirst", "HeaderTextLeft")
_FOOTER_TEXT_PROPS = ("FooterText", "FooterTextFirst", "FooterTextLeft")
_REPLACE_GUARDS = frozenset({
    "DOCUMENT_INDEX",
    "HIDDEN_SECTION",
    "LINKED_SECTION",
    "OBJECT_IN_REPLACE_RANGE",
    "PROTECTED_SECTION",
    "SECTION_BOUNDARY",
})
# By-design refusals in plugin/writer/replace_refusals.py (unrecorded_replace_refusals, format_change_check)
# that protect another author's pending tracked changes.
_REDLINE_GUARDS = frozenset({
    "MATCH_IN_PENDING_INSERTION",
    "MATCH_CROSSES_DELETION",
    "MATCH_CROSSES_FORMAT_CHANGE",
})
# Documented product guards that refuse an op and leave the document unchanged; a guarded op reports n/a.
_GUARD_CODES: dict[RoundTripOp, frozenset[str]] = {
    "full": _REPLACE_GUARDS,
    "search": frozenset({"OBJECT_IN_REPLACE_RANGE"}),
    "edit3": frozenset({"OBJECT_IN_ANCHOR_RANGE"}),
    "range": frozenset({"OBJECT_IN_REPLACE_RANGE"}),
    "paragraph": _REPLACE_GUARDS | _REDLINE_GUARDS,
    "span": _REPLACE_GUARDS | _REDLINE_GUARDS,
}
_TABLE = "com.sun.star.text.TextTable"
_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_ASCII_FOLD = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2013": "-", "\u2014": "-", "\t": " "})


def _border_line(line: BorderLine) -> tuple[Any, ...]:
    if isinstance(line, BorderLine2):
        return (line.Color, line.InnerLineWidth, line.OuterLineWidth, line.LineDistance, line.LineStyle, line.LineWidth)
    return (line.Color, line.InnerLineWidth, line.OuterLineWidth, line.LineDistance, None, None)


def _plain(value: Any) -> Any:
    if isinstance(value, (uno.Enum, uno.Char)):
        return value.value
    if isinstance(value, float) and math.isnan(value):
        return "<nan>"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return tuple(_plain(v) for v in value)
    if isinstance(value, Locale):
        return (value.Language, value.Country, value.Variant)
    if isinstance(value, TabStop):
        return (value.Position, _plain(value.Alignment), _plain(value.FillChar))
    if isinstance(value, LineSpacing):
        return (value.Mode, value.Height)
    if isinstance(value, DropCapFormat):
        return (value.Lines, value.Count, value.Distance)
    if isinstance(value, BorderLine):
        return _border_line(value)
    if isinstance(value, GraphicCrop):
        return (value.Top, value.Bottom, value.Left, value.Right)
    if isinstance(value, Size):
        return (value.Width, value.Height)
    if isinstance(value, Point):
        return (value.X, value.Y)
    if isinstance(value, DateTimeWithTimezone):
        dt = value.DateTimeInTZ
        return (dt.Year, dt.Month, dt.Day, dt.Hours, dt.Minutes, dt.Seconds, dt.NanoSeconds, value.Timezone)
    if isinstance(value, DateTime):
        # Canonicalize UTC DateTime to offset 0 so .odt reload (DateTimeWithTimezone(Timezone=0)) matches.
        return (
            value.Year,
            value.Month,
            value.Day,
            value.Hours,
            value.Minutes,
            value.Seconds,
            value.NanoSeconds,
            0 if value.IsUTC else None,
        )
    if isinstance(value, DateWithTimezone):
        d = value.DateInTZ
        return (d.Year, d.Month, d.Day, value.Timezone)
    if isinstance(value, Date):
        return (value.Year, value.Month, value.Day)
    if isinstance(value, Time):
        return (value.Hours, value.Minutes, value.Seconds, value.NanoSeconds, value.IsUTC)
    if isinstance(value, Duration):
        return (
            value.Negative,
            value.Years,
            value.Months,
            value.Days,
            value.Hours,
            value.Minutes,
            value.Seconds,
            value.NanoSeconds,
        )
    raise TypeError(f"Unsupported UNO value in snapshot: {type(value).__name__}: {value!r}")


def _get(obj: Any, name: str) -> Any:
    try:
        return _plain(obj.getPropertyValue(name))
    except UnknownPropertyException:
        return None


def _batch_tolerant(obj: Any, names: tuple[str, ...]) -> list[tuple[Any, bool]]:
    """Fetch *names* in one tolerant UNO call, returning ``(plain_value, is_direct)`` pairs."""
    results = obj.getPropertyValuesTolerant(names)
    out: list[tuple[Any, bool]] = []
    for res in results:
        if res.Result == 0:
            out.append((_plain(res.Value), res.State.value == "DIRECT_VALUE"))
        else:
            out.append((None, False))
    return out


def _read_look(obj: Any, names: tuple[str, ...], include_direct: bool) -> list[Any]:
    """Plain values of *names* on a text portion, fetched in one UNO call.

    With *include_direct* they are ``(value, is_direct)`` pairs. Only the tolerant call reports that
    state, and it costs more than ``getPropertyValues``.
    """
    if include_direct:
        return _batch_tolerant(obj, names)
    return [_plain(v) for v in obj.getPropertyValues(names)]


def _read_paragraph(para: Any, include_direct: bool) -> tuple[list[Any], Any]:
    """Values of ``_PARA_BATCH`` on *para*, and its text section.

    Without *include_direct* one ``getPropertyValues`` call reads both. With it, the stateful
    properties are ``(value, is_direct)`` pairs.
    """
    if include_direct:
        pairs = _batch_tolerant(para, _PARA_BATCH)
        values = [pair if name in _PARA_STATEFUL else pair[0] for name, pair in zip(_PARA_BATCH, pairs)]
        return values, para.getPropertyValue("TextSection")
    *raw, section = para.getPropertyValues((*_PARA_BATCH, "TextSection"))
    return [_plain(v) for v in raw], section


def _text_columns(obj: Any) -> dict[str, Any] | None:
    try:
        cols = obj.getPropertyValue("TextColumns")
    except UnknownPropertyException:
        return None
    if cols is None:
        return None
    raw_cols = cols.getColumns() or ()
    return {
        "count": cols.getColumnCount(),
        "columns": tuple((c.Width, c.LeftMargin, c.RightMargin) for c in raw_cols),
        **{p: _get(cols, p) for p in _TEXT_COLUMNS_PROPS},
    }


def _norm_orient_positions(props: dict[str, Any]) -> dict[str, Any]:
    # Layout writes the computed offset back into SwFormatHoriOrient/SwFormatVertOrient when orientation is not NONE
    # (SwToContentAnchoredObjectPosition::CalcPosition, sw/source/core/objectpositioning/tocntntanchoredobjectposition.cxx:1148),
    # so an unrendered header fly reports 0 until a later page lays it out.
    if props.get("HoriOrient") != 0:
        props["HoriOrientPosition"] = None
    if props.get("VertOrient") != 0:
        props["VertOrientPosition"] = None
    return props


def _page_style_snapshot(style: Any) -> dict[str, Any]:
    vals = style.getPropertyValues(_PAGE_STYLE_PROPS)
    out = {prop: _plain(val) for prop, val in zip(_PAGE_STYLE_PROPS, vals)}
    out["TextColumns"] = _text_columns(style)
    return out


def _graphic_identity(graphic_obj: Any) -> tuple[Any, ...] | None:
    gfx = graphic_obj.getPropertyValue("Graphic")
    if gfx is None:
        return None
    mime = _get(gfx, "MimeType")
    px = _get(gfx, "SizePixel")
    dib = gfx.getDIB()
    digest = hashlib.sha256(bytes(dib.value)).hexdigest()[:16] if dib else None
    return (mime, px, digest)


def _chart_snapshot(embedded_obj: Any) -> dict[str, Any] | None:
    chart_doc = embedded_obj.getEmbeddedObject()
    if chart_doc is None:
        return None
    diagram = chart_doc.getDiagram()
    diag_type = diagram.getDiagramType() if diagram is not None else None
    diag_props = (
        {p: _get(diagram, p) for p in ("Dim3D", "Stacked", "Percent", "Vertical")}
        if diagram is not None
        else {}
    )
    data = chart_doc.getData()
    row_desc = tuple(data.getRowDescriptions()) if data is not None else ()
    col_desc = tuple(data.getColumnDescriptions()) if data is not None else ()
    values = tuple(tuple(_plain(v) for v in row) for row in data.getData()) if data is not None else ()
    main_title = chart_doc.getTitle().String if _get(chart_doc, "HasMainTitle") else None
    sub_title = chart_doc.getSubTitle().String if _get(chart_doc, "HasSubTitle") else None
    x_title = diagram.getXAxisTitle().String if diagram is not None and _get(diagram, "HasXAxisTitle") else None
    y_title = diagram.getYAxisTitle().String if diagram is not None and _get(diagram, "HasYAxisTitle") else None
    has_legend = bool(_get(chart_doc, "HasLegend"))
    legend_align = _get(chart_doc.getLegend(), "Alignment") if has_legend else None
    bg = chart_doc.getPageBackground()
    bg_style = _get(bg, "FillStyle") if bg is not None else None
    bg_color = _get(bg, "FillColor") if bg is not None else None
    series_colors: list[Any] = []
    first_diag = chart_doc.getFirstDiagram()
    if first_diag is not None:
        for coord in first_diag.getCoordinateSystems() or ():
            for ctype in coord.getChartTypes() or ():
                for series in ctype.getDataSeries() or ():
                    series_colors.append(_get(series, "Color"))
    return {
        "diagram_type": diag_type,
        "diagram": diag_props,
        "rows": row_desc,
        "columns": col_desc,
        "values": values,
        "titles": {
            "main": main_title,
            "sub": sub_title,
            "x": x_title,
            "y": y_title,
        },
        "look": {
            "has_legend": has_legend,
            "legend_alignment": legend_align,
            "bg_fill_style": bg_style,
            "bg_fill_color": bg_color,
            "series_colors": tuple(series_colors),
        },
    }


def _comment_parent_key(
    fld: Any, by_name: Mapping[str, Any], seen: frozenset[str] = frozenset()
) -> Any:
    pname = _get(fld, "ParentName")
    if not pname:
        return None
    if pname in seen:
        return "<cycle>"
    parent = by_name.get(pname)
    if parent is None:
        return "<missing>"
    return (_get(parent, "Author"), _get(parent, "Content"), _comment_parent_key(parent, by_name, seen | {pname}))


def comment_fields_by_name(fields: Sequence[Any]) -> dict[str, Any]:
    """Map non-empty annotation ``Name`` values to their UNO field objects."""
    return {
        ann_name: fld for fld in fields if isinstance(ann_name := _get(fld, "Name"), str) and ann_name
    }


# Default pool style names returned as "" before lazy materialization
# (SwXEndnoteProperties::getPropertyValue in sw/source/core/unocore/unosett.cxx:679-706).
_NOTE_DEFAULT_STYLES: dict[str, dict[str, str]] = {
    "footnote": {
        "ParaStyleName": "Footnote",
        "PageStyleName": "Standard",
        "CharStyleName": "Footnote Symbol",
        "AnchorCharStyleName": "Footnote anchor",
    },
    "endnote": {
        "ParaStyleName": "Endnote",
        "PageStyleName": "Endnote",
        "CharStyleName": "Endnote Symbol",
        "AnchorCharStyleName": "Endnote anchor",
    },
}


def _note_settings(doc: Any) -> dict[str, dict[str, Any]]:
    fn = doc.getFootnoteSettings()
    en = doc.getEndnoteSettings()
    out: dict[str, dict[str, Any]] = {}
    for kind, obj, props in (
        ("footnote", fn, _FOOTNOTE_SETTINGS_PROPS),
        ("endnote", en, _ENDNOTE_SETTINGS_PROPS),
    ):
        defaults = _NOTE_DEFAULT_STYLES[kind]
        cfg = {p: _get(obj, p) for p in props}
        for sprop, default_name in defaults.items():
            if cfg.get(sprop) == "":
                cfg[sprop] = default_name
        out[kind] = cfg
    return out


def _document_properties(doc: Any) -> dict[str, Any]:
    dp = doc.getDocumentProperties()
    ud = dp.getUserDefinedProperties()
    custom: dict[str, Any] = {}
    for prop in ud.getPropertySetInfo().getProperties():
        custom[prop.Name] = _plain(ud.getPropertyValue(prop.Name))
    return {
        "Title": dp.Title,
        "Subject": dp.Subject,
        "Keywords": tuple(dp.Keywords),
        "Description": dp.Description,
        "custom": custom,
    }


def _style_family_props(fam: Any, props: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """Snapshot every style in *fam* (including unused built-in and custom styles).

    Reading properties on unmaterialized built-in styles materializes them in LibreOffice
    (``SwXStyle::GetStyleProperty<HINT_BEGIN>``, ``sw/source/core/unocore/unostyle.cxx:2348``)
    without affecting undo/redo. Gating on ``IsPhysical`` would avoid that, but a tool changing a
    built-in style nobody has used yet would go unseen.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(fam.getElementNames()):
        st = fam.getByName(name)
        vals = st.getPropertyValues(props)
        entry = {p: _plain(v) for p, v in zip(props, vals)}
        # Drop synthetic default ruler stops (SvxTabAdjust::Default -> TabAlign_DEFAULT,
        # editeng/source/items/paraitem.cxx:1040), whose positions shift on .docx reload.
        if isinstance(entry.get("ParaTabStops"), tuple):
            entry["ParaTabStops"] = tuple(t for t in entry["ParaTabStops"] if t[1] != "DEFAULT")
        entry["parent"] = st.getParentStyle()
        out[name] = entry
    return out


def _numbering_styles_snapshot(fam: Any) -> dict[str, tuple[dict[str, Any], ...] | None]:
    out: dict[str, tuple[dict[str, Any], ...] | None] = {}
    for name in sorted(fam.getElementNames()):
        st = fam.getByName(name)
        # Reading NumberingRules on an unmaterialized built-in style creates it in LibreOffice,
        # pushing undo entries and clearing the redo stack.
        if not st.getPropertyValue("IsPhysical"):
            out[name] = None
            continue
        rules = st.getPropertyValue("NumberingRules")
        levels: list[dict[str, Any]] = []
        if rules is not None:
            for lvl in range(rules.getCount()):
                raw = {pv.Name: pv.Value for pv in rules.getByIndex(lvl)}
                levels.append({p: _plain(raw[p]) for p in _NUM_LEVEL_PROPS if p in raw})
        out[name] = tuple(levels)
    return out


def _styles_snapshot(doc: Any) -> dict[str, dict[str, Any]]:
    fams = doc.getStyleFamilies()
    page_fam = fams.getByName("PageStyles")
    page_styles = {name: _page_style_snapshot(page_fam.getByName(name)) for name in sorted(page_fam.getElementNames())}
    return {
        "ParagraphStyles": _style_family_props(fams.getByName("ParagraphStyles"), _PARA_STYLE_PROPS),
        "CharacterStyles": _style_family_props(fams.getByName("CharacterStyles"), _CHAR_STYLE_PROPS),
        "FrameStyles": _style_family_props(fams.getByName("FrameStyles"), _FRAME_STYLE_PROPS),
        "PageStyles": page_styles,
        "NumberingStyles": _numbering_styles_snapshot(fams.getByName("NumberingStyles")),
    }


def _table_border(table: Any) -> tuple[Any, ...] | None:
    try:
        tb = table.getPropertyValue("TableBorder2")
    except UnknownPropertyException:
        return None
    if tb is None:
        return None
    sides = (
        ("TopLine", _border_line(tb.TopLine)),
        ("BottomLine", _border_line(tb.BottomLine)),
        ("LeftLine", _border_line(tb.LeftLine)),
        ("RightLine", _border_line(tb.RightLine)),
        ("HorizontalLine", _border_line(tb.HorizontalLine)),
        ("VerticalLine", _border_line(tb.VerticalLine)),
        ("Distance", tb.Distance),
    )
    return sides


def _frame_text(frame: Any) -> str:
    """Text of *frame*; empty for one that holds only a table, as a Word table with text wrapping loads.

    ``SwXTextFrame::createTextCursor`` (sw/source/core/unocore/unoframe.cxx) raises there, and with
    it every text read. The paragraph enumeration works and gives the table.
    """
    first = next(iter(body_elements(frame.getText())), None)
    if first is not None and first.supportsService(_TABLE):
        return ""
    return frame.getText().getString()


def _object(obj: Any) -> tuple[Any, ...]:
    if obj.supportsService("com.sun.star.text.TextFrame"):
        kind, text = "frame", _frame_text(obj)
    elif obj.supportsService("com.sun.star.text.TextGraphicObject"):
        kind, text = "graphic", ""
    elif obj.supportsService("com.sun.star.text.TextEmbeddedObject"):
        kind, text = "ole", str(_get(obj, "CLSID") or "")
    else:
        return ("shape", obj.getName(), _get(obj, "AnchorType"))
    size = obj.getSize()
    return (kind, obj.getName(), _get(obj, "AnchorType"), size.Width, size.Height, text)


def _contents(range_: Any) -> list[tuple[Any, ...]]:
    found: list[tuple[Any, ...]] = []
    contents = range_.createContentEnumeration("com.sun.star.text.TextContent")
    while enum_has_more(contents):
        found.append(_object(contents.nextElement()))
    return found


def _field_services(field: Any) -> tuple[str, ...]:
    return tuple(
        s.rsplit(".", 1)[-1]
        for s in field.getSupportedServiceNames()
        if "textfield" in s.lower() and not s.endswith(".TextField")
    )


def _field_key_props(field: Any) -> tuple[tuple[str, Any], ...]:
    return tuple((p, v) for p in _FIELD_KEY_PROPS if (v := _get(field, p)) is not None)


@dataclass
class SnapshotParts:
    """The UNO objects one :func:`snapshot` walked, for a caller that has to look at them again.

    ``body`` is the body elements in order, ``regions`` the header and footer texts keyed like
    ``page_regions``, ``shapes`` each snapshotted draw-page shape with its name and unranked entry,
    and ``comments`` each comment tuple with its annotation field, in the order of ``comments``.
    Pass a new one to each call.
    """

    body: list[Any] = field(default_factory=list)
    regions: dict[str, Any] = field(default_factory=dict)
    shapes: list[tuple[Any, str, dict[str, Any]]] = field(default_factory=list)
    comments: list[tuple[tuple[Any, ...], Any]] = field(default_factory=list)


@dataclass
class _SnapshotState:
    """What one :func:`snapshot` carries from text to text."""

    named_lists: frozenset[str]
    include_direct: bool
    cell_content: bool
    lists: dict[str, int] = field(default_factory=dict)


def _collect_runs(portions: Any, state: _SnapshotState) -> list[tuple[Any, ...]]:
    """Runs of one paragraph or container portion enumeration."""
    runs: list[tuple[Any, ...]] = []
    open_ruby: list[Any] | None = None
    while enum_has_more(portions):
        portion = portions.nextElement()
        kind = portion.getPropertyValue("TextPortionType")
        if kind == "SoftPageBreak":
            continue
        if kind == "Ruby":
            if open_ruby is None:
                vals = [v for v, _d in _batch_tolerant(portion, _RUBY_PROPS)]
                open_ruby = ["Ruby", *vals, ""]
            else:
                runs.append(tuple(open_ruby))
                open_ruby = None
        elif kind == "Frame":
            runs.extend(("object", *obj) for obj in _contents(portion))
        elif kind == "Footnote":
            note = portion.getPropertyValue("Footnote")
            runs.append(("Footnote", note.getAnchor().getString(), note.getText().getString()))
        elif kind == "TextField":
            field = portion.getPropertyValue("TextField")
            runs.append(("TextField", _field_services(field), field.getPresentation(False), _field_key_props(field)))
            if (inner := nested_portions(portion, kind)) is not None:
                runs.extend(_collect_runs(inner, state))
                # End marker: without it, text at the end of the field reads the same inside and outside.
                runs.append(("MetadataField", "", False, None))
        elif kind == "Annotation":
            field = portion.getPropertyValue("TextField")
            runs.append((
                "Annotation",
                _get(field, "Author"),
                _get(field, "Content"),
                bool(_get(field, "ParentName")),
                bool(_get(field, "Resolved")),
            ))
        elif (inner := nested_portions(portion, kind)) is not None:
            # Start marker: unwrapping the container is still a snapshot change. Inner runs
            # follow, because LibreOffice leaves the outer portion's string empty.
            runs.append((kind, "", True, None))
            runs.extend(_collect_runs(inner, state))
            # End marker: without it, text at the end of the container reads the same inside and outside.
            runs.append((kind, "", False, None))
        elif kind != "Text":
            runs.append((kind, portion.getString(), _get(portion, "IsStart"), _get(portion, "IsCollapsed")))
        elif text := portion.getString():
            if open_ruby is not None:
                open_ruby[-1] += text
            look = tuple(_read_look(portion, _CHAR, state.include_direct))
            if runs and runs[-1][:2] == ("text", look):
                runs[-1] = ("text", look, runs[-1][2] + text)
            else:
                runs.append(("text", look, text))
    return runs


def _paragraph(para: Any, state: _SnapshotState) -> dict[str, Any]:
    runs = _collect_runs(para.createEnumeration(), state)

    (*values, list_id), section = _read_paragraph(para, state.include_direct)

    out: dict[str, Any] = {"text": para.getString()}
    for name, val in zip(_PARA_PLAIN + _PARA_STATEFUL, values):
        if name == "NumberingStyleName" and val and val != "Outline" and val not in state.named_lists:
            val = "<auto>"
        out[name] = val
    out["section"] = section.getName() if section is not None else None
    out["list"] = state.lists.setdefault(list_id, len(state.lists)) if list_id else None
    out["runs"] = runs
    out["anchored"] = _contents(para)
    return out


def _table(table: Any, state: _SnapshotState) -> dict[str, Any]:
    cell_names = tuple(table.getCellNames())
    cells: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]] = []
    for name in cell_names:
        cell = table.getCellByName(name)
        cprops: dict[str, Any] = {p: _get(cell, p) for p in _CELL_PROPS}
        for bname in _CELL_BORDERS:
            bval = cell.getPropertyValue(bname)
            cprops[bname] = _border_line(bval) if bval is not None else None
        cprops["ctype"] = cell.getType().value
        # Read even without cell content: edit checks follow the references in formulas.
        cprops["formula"] = cell.getFormula()
        content = ""
        if state.cell_content:
            cprops["NumberFormat"] = _get(cell, "NumberFormat")
            cprops["value"] = _plain(cell.getValue())
            content = cell.getString()
        cells.append((name, content, cprops, _elements(cell, state)))
    seps_raw = table.getPropertyValue("TableColumnSeparators") or ()
    rows = table.getRows()
    row_count = rows.getCount()
    row_props = [{p: _get(row, p) for p in _ROW_PROPS} for row in map(rows.getByIndex, range(row_count))]
    return {
        "table": table.getName(),
        "rows": row_count,
        "cols": table.getColumns().getCount(),
        "cell_names": cell_names,
        **{p: _get(table, p) for p in _TABLE_PROPS},
        "row_props": row_props,
        "TableColumnSeparators": tuple((s.Position, s.IsVisible) for s in seps_raw),
        "TableBorder2": _table_border(table),
        "cells": cells,
    }


def _element(item: Any, state: _SnapshotState) -> dict[str, Any]:
    return _table(item, state) if item.supportsService(_TABLE) else _paragraph(item, state)


def _elements(text: Any, state: _SnapshotState) -> list[dict[str, Any]]:
    return [_element(item, state) for item in body_elements(text)]


def is_range_anchor(anchor: Any) -> bool:
    """True when *anchor* spans at least one character or non-collapsed range."""
    if anchor.getString():
        return True
    text = anchor.getText()
    # A bookmark without a text can lose its text object on a .docx reload; it is a point.
    return text is not None and not text.createTextCursorByRange(anchor).isCollapsed()


def comment_tuple(field: Any, by_name: Mapping[str, Any] | None = None) -> tuple[Any, Any, Any, bool, str, bool]:
    """Snapshot tuple ``(author, content, parent_key, resolved, marked_text, is_range)`` for an annotation field."""
    anchor = field.getAnchor()
    return (
        _get(field, "Author"),
        _get(field, "Content"),
        _comment_parent_key(field, {} if by_name is None else by_name),
        bool(_get(field, "Resolved")),
        anchor.getString(),
        is_range_anchor(anchor),
    )


def shape_entry(shp: Any) -> dict[str, Any]:
    """Snapshot one draw-page shape with raw ``ZOrder`` (call :func:`rank_shape_zorders` after dedup).

    Writer's ``FrameShape`` is already snapshotted in ``frames``/``graphics``/``embedded``, so only
    its type, anchor, text and stacking order are kept here.
    """
    shp_type = shp.getShapeType()
    shp_text = shp.getString() if shp.supportsService("com.sun.star.drawing.Text") else ""
    if shp_type == "FrameShape":
        return {
            "type": shp_type,
            "AnchorType": _get(shp, "AnchorType"),
            "text": shp_text,
            "ZOrder": _get(shp, "ZOrder"),
        }
    size = shp.getSize()
    known = frozenset(prop.Name for prop in shp.getPropertySetInfo().getProperties())
    present = tuple(p for p in _SHAPE_PROPS if p in known)
    sprops: dict[str, Any] = {p: None for p in _SHAPE_PROPS}
    if present:
        for p, v in zip(present, shp.getPropertyValues(present)):
            sprops[p] = _plain(v)
    if "LineComplexColor" in known:
        sprops["LineColorTheme"] = complex_color_theme(shp.getPropertyValue("LineComplexColor"))
    else:
        sprops["LineColorTheme"] = None
    return {
        "type": shp_type,
        "text": shp_text,
        "size": (size.Width, size.Height),
        "position": _plain(shp.getPosition()),
        **sprops,
    }


def rank_shape_zorders(entries: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Replace raw draw-page ``ZOrder`` with 0..N-1 rank among non-``AS_CHARACTER`` shapes (``None`` for inline)."""
    floating = [
        (idx, entry.get("ZOrder"))
        for idx, entry in enumerate(entries)
        if entry.get("AnchorType") != "AS_CHARACTER" and isinstance(entry.get("ZOrder"), int)
    ]
    floating.sort(key=lambda pair: pair[1])
    ranks = {idx: rank for rank, (idx, _z) in enumerate(floating)}
    ranked = [{**entry, "ZOrder": ranks.get(idx)} for idx, entry in enumerate(entries)]
    return tuple(sorted(ranked, key=repr))


def header_footer_texts(style: Any, name: str, page_props: Mapping[str, Any]) -> dict[str, Any]:
    """Header and footer texts of page style *style*, keyed ``"<name>/<property>"``.

    *page_props* is the style's snapshot, which says whether each of the two is on.
    """
    out: dict[str, Any] = {}
    for on, props in (("HeaderIsOn", _HEADER_TEXT_PROPS), ("FooterIsOn", _FOOTER_TEXT_PROPS)):
        if page_props[on] is not True:
            continue
        for prop in props:
            try:
                region = style.getPropertyValue(prop)
            except UnknownPropertyException:
                continue
            if region is not None:
                out[f"{name}/{prop}"] = region
    return out


def _page_styles_and_regions(
    doc: Any,
    body: list[dict[str, Any]],
    first_page_style: Any,
    already_read: Mapping[str, dict[str, Any]],
    state: _SnapshotState,
    parts: SnapshotParts,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Snapshot the page styles the body uses, with their headers and footers.

    A style in *already_read* is not read from the document again.
    """
    page_styles: dict[str, dict[str, Any]] = {}
    regions: dict[str, Any] = {}
    styles = doc.getStyleFamilies().getByName("PageStyles")
    queue: list[str] = []
    if isinstance(first_page_style, str) and first_page_style:
        queue.append(first_page_style)
    for item in body:
        pdesc = item.get("PageDescName")
        if isinstance(pdesc, tuple):
            pdesc = pdesc[0]
        if isinstance(pdesc, str) and pdesc:
            queue.append(pdesc)
    seen: set[str] = set()
    while queue:
        style_name = queue.pop(0)
        if style_name in seen or not styles.hasByName(style_name):
            continue
        seen.add(style_name)
        style = styles.getByName(style_name)
        page_props = already_read.get(style_name) or _page_style_snapshot(style)
        page_styles[style_name] = page_props
        follow = page_props["FollowStyle"]
        if isinstance(follow, str) and follow and follow not in seen:
            queue.append(follow)
        for key, region in header_footer_texts(style, style_name, page_props).items():
            parts.regions[key] = region
            regions[key] = _elements(region, state)
    return page_styles, regions


def _project_basic_runs(runs: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    projected: list[tuple[Any, ...]] = []
    for run in runs:
        if run[0] == "text":
            look = tuple(run[1][i] for i in _BASIC_CHAR_IDX)
            if projected and projected[-1][:2] == ("text", look):
                projected[-1] = ("text", look, projected[-1][2] + run[2])
            else:
                projected.append(("text", look, run[2]))
        elif run[0] == "object":
            projected.append(run)
        else:
            projected.append((run[0],))
    return projected


def _project_basic(snap: dict[str, Any]) -> dict[str, Any]:
    """Project a wide snapshot down to the original body-only shape for ``wide=False``."""
    body: list[dict[str, Any]] = []
    for item in snap["body"]:
        if "table" in item:
            body.append({"table": [(name, text) for name, text, _cprops, _els in item["cells"]]})
        else:
            entry = {key: item[key] for key in _BASIC_PARA_KEYS}
            entry["runs"] = _project_basic_runs(item["runs"])
            body.append(entry)
    return {"body": body, "redlines": snap["redlines"]}


def snapshot(
    doc: Any,
    *,
    include_direct: bool = False,
    wide: bool = True,
    styles: bool = False,
    cell_content: bool = True,
    parts: SnapshotParts | None = None,
) -> dict[str, Any]:
    """Return a normalised structural snapshot of *doc*.

    When *include_direct* is ``True``, stateful paragraph properties and character run properties
    are recorded as ``(value, is_direct)`` pairs so restatement between style and direct formatting
    is detected. Pass ``wide=False`` to project the snapshot down to the lightweight body-only
    contract used by ``@roundtrip`` on existing feature tests outside the identity suite. Pass
    ``styles=True`` to include all style-family definitions (used by edit checks; omitted from the
    default round-trip snapshot for speed). Pass ``cell_content=False`` to leave out each table
    cell's plain text (``""``), formula, value and number format, for a caller that does not compare
    them. *parts* receives the UNO objects the walk visited.
    """
    parts = SnapshotParts() if parts is None else parts
    named_lists = frozenset(doc.getStyleFamilies().getByName("NumberingStyles").getElementNames())
    state = _SnapshotState(named_lists, include_direct, cell_content)
    parts.body = body_elements(doc.getText())
    body = [_element(item, state) for item in parts.body]
    if not wide:
        return _project_basic({"body": body, "redlines": doc.getRedlines().getCount()})

    notes: list[tuple[str, str, list[dict[str, Any]]]] = []
    for kind, coll in (("Footnotes", doc.getFootnotes()), ("Endnotes", doc.getEndnotes())):
        for idx in range(coll.getCount()):
            note = coll.getByIndex(idx)
            notes.append((kind, note.getLabel(), _elements(note.getText(), state)))

    bookmarks: dict[str, tuple[bool, str]] = {}
    bm_coll = doc.getBookmarks()
    for name in bm_coll.getElementNames():
        anchor = bm_coll.getByName(name).getAnchor()
        bookmarks[name] = (is_range_anchor(anchor), anchor.getString())

    sections: dict[str, dict[str, Any]] = {}
    sec_coll = doc.getTextSections()
    for name in sec_coll.getElementNames():
        sec = sec_coll.getByName(name)
        svals = sec.getPropertyValues(_SECTION_PROPS)
        sec_entry = {p: _plain(v) for p, v in zip(_SECTION_PROPS, svals)}
        sec_entry["TextColumns"] = _text_columns(sec)
        sections[name] = sec_entry

    frames: list[tuple[str, Any, dict[str, Any], list[dict[str, Any]]]] = []
    frame_coll = doc.getTextFrames()
    for name in sorted(frame_coll.getElementNames()):
        frame = frame_coll.getByName(name)
        fprops = _norm_orient_positions({p: _get(frame, p) for p in _FRAME_PROPS})
        frames.append((name, _get(frame, "AnchorType"), fprops, _elements(frame.getText(), state)))

    graphics: list[tuple[str, Any, int, int, dict[str, Any]]] = []
    gfx_coll = doc.getGraphicObjects()
    for name in sorted(gfx_coll.getElementNames()):
        g = gfx_coll.getByName(name)
        size = g.getSize()
        gprops = _norm_orient_positions({p: _get(g, p) for p in _GRAPHIC_PROPS})
        gprops["graphic"] = _graphic_identity(g)
        graphics.append((name, _get(g, "AnchorType"), size.Width, size.Height, gprops))

    embedded: list[tuple[str, Any, Any, tuple[int, int], dict[str, Any], dict[str, Any] | None]] = []
    emb_coll = doc.getEmbeddedObjects()
    for name in sorted(emb_coll.getElementNames()):
        e = emb_coll.getByName(name)
        size = e.getSize()
        clsid = _get(e, "CLSID")
        eprops = _norm_orient_positions({p: _get(e, p) for p in _EMBEDDED_PROPS})
        chart = _chart_snapshot(e) if isinstance(clsid, str) and clsid.upper() == CHART_CLSID else None
        embedded.append((name, _get(e, "AnchorType"), clsid, (size.Width, size.Height), eprops, chart))

    page = doc.getDrawPage()
    frame_names: set[str] = set()
    for idx in range(page.getCount()):
        shp = page.getByIndex(idx)
        # SvxDrawPage::getByIndex (svx/source/unodraw/unopage.cxx:322) returns getUnoShape(), which can be empty.
        if shp is None:
            continue
        name = shp.getName()
        shp_type = shp.getShapeType()
        # A picture in a header can be listed once per page.
        if shp_type == "FrameShape":
            if name in frame_names:
                continue
            frame_names.add(name)
        parts.shapes.append((shp, name, shape_entry(shp)))
    shapes = rank_shape_zorders([entry for _shp, _name, entry in parts.shapes])

    idx_coll = doc.getDocumentIndexes()
    indexes = tuple((idx_coll.getByIndex(i).getName(), idx_coll.getByIndex(i).getServiceName()) for i in range(idx_coll.getCount()))

    fields: list[tuple[tuple[str, ...], str, tuple[tuple[str, Any], ...]]] = []
    ann_fields: list[Any] = []
    fenum = doc.getTextFields().createEnumeration()
    while enum_has_more(fenum):
        fld = fenum.nextElement()
        services = _field_services(fld)
        if "Annotation" in services:
            ann_fields.append(fld)
        else:
            fields.append((services, fld.getPresentation(False), _field_key_props(fld)))
    ann_by_name = comment_fields_by_name(ann_fields)
    parts.comments = sorted(
        ((comment_tuple(fld, ann_by_name), fld) for fld in ann_fields), key=lambda pair: repr(pair[0])
    )

    cur = doc.getText().createTextCursor()
    first_page_style = _get(cur, "PageStyleName")
    style_defs = _styles_snapshot(doc) if styles else {}
    page_styles, page_regions = _page_styles_and_regions(
        doc, body, first_page_style, style_defs.get("PageStyles", {}), state, parts
    )

    return {
        "direct_pairs": include_direct,
        "body": body,
        "notes": notes,
        "note_settings": _note_settings(doc),
        "bookmarks": bookmarks,
        "sections": sections,
        "frames": frames,
        "graphics": graphics,
        "embedded": embedded,
        "shapes": shapes,
        "indexes": indexes,
        "fields": sorted(fields, key=repr),
        "comments": [comment for comment, _fld in parts.comments],
        "first_page_style": first_page_style,
        "page_styles": page_styles,
        "page_regions": page_regions,
        "styles": style_defs,
        "document": _document_properties(doc),
        "redlines": doc.getRedlines().getCount(),
    }


def _walk(a: Any, b: Any, path: str, out: list[str]) -> None:
    if a == b:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in list(a) + [k for k in b if k not in a]:
            _walk(a.get(key, "<absent>"), b.get(key, "<absent>"), f"{path}.{key}" if path else str(key), out)
        return
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and type(a) is type(b):
        if len(a) != len(b):
            brief_a = [e.get("text", e.get("table")) if isinstance(e, dict) else e for e in a]
            brief_b = [e.get("text", e.get("table")) if isinstance(e, dict) else e for e in b]
            out.append(f"{path}: length {len(a)} -> {len(b)} ({brief_a!r} -> {brief_b!r})")
            return
        for idx, (x, y) in enumerate(zip(a, b)):
            _walk(x, y, f"{path}[{idx}]", out)
        return
    out.append(f"{path}: {a!r} -> {b!r}")


def differences(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    _walk(before, after, "", diffs)
    return diffs


# Scripts LibreOffice formats with the Asian and Complex copies of the character properties.
_ASIAN_RE = re.compile("[\u1100-\u11ff\u2e80-\u9fff\ua960-\ua97f\uac00-\ud7ff\uf900-\ufaff\uff00-\uffef\U00020000-\U0003ffff]")
_COMPLEX_RE = re.compile("[\u0590-\u109f\u1780-\u18af\ufb1d-\ufdff\ufe70-\ufeff]")
_BLANKS_RE = re.compile(r"(\s+)")
_LATIN_LOOK = ("CharFontName", "CharHeight", "CharWeight", "CharPosture")
_VISIBLE_PARA = (
    "text",
    "ListLabelString",
    "ParaLineSpacing",
    "ParaTopMargin",
    "ParaBottomMargin",
    "ParaBackColor",
    "PageDescName",
    "BreakType",
    "PageNumberOffset",
)
# An empty paragraph shows none of these, unless it is a list item with a label.
_VISIBLE_TEXT_PARA = ("ParaAdjust", "ParaLeftMargin", "ParaRightMargin", "ParaFirstLineIndent", "WritingMode")
_VISIBLE_TABLE = (
    "rows",
    "cols",
    "cell_names",
    "Width",
    "HoriOrient",
    "RepeatHeadline",
    "HeaderRowCount",
    "TableColumnSeparators",
    "BreakType",
    "PageDescName",
    "LeftMargin",
    "RightMargin",
    "TopMargin",
    "BottomMargin",
    "BackColor",
    "BackTransparent",
)
# Character looks that show on a blank, such as the underlined tab of a signature line.
_MARKS_BLANKS = {"CharUnderline", "CharStrikeout", "background"}
# Portions that mark a place in the text without showing anything.
_UNSEEN_PORTIONS = frozenset({"Bookmark", "ReferenceMark", "DocumentIndexMark", "InContentMetadata", "MetadataField", "ContentControl", "Redline"})


def _visible_look(look: tuple[Any, ...], text: str) -> tuple[tuple[str, Any], ...]:
    """The character properties in *look* that change how *text* is drawn."""
    prop = dict(zip(_CHAR, look))
    seen: dict[str, Any] = {}
    latin = _COMPLEX_RE.sub("", _ASIAN_RE.sub("", text))
    for suffix, shown in (("", latin), ("Asian", _ASIAN_RE.search(text)), ("Complex", _COMPLEX_RE.search(text))):
        if shown:
            seen.update((name + suffix, prop[name + suffix]) for name in _LATIN_LOOK)
            # A font name may list fallbacks after a semicolon; the first one draws the text.
            seen["CharFontName" + suffix] = seen["CharFontName" + suffix].split(";")[0]
    if not text.strip():
        # A blank has a width and a height, but no strokes to draw bold, slanted or colored.
        for name in ("CharWeight", "CharPosture"):
            seen.pop(name, None)
    else:
        if prop["CharColor"] not in (-1, 0):
            # Automatic color draws black on a light background, as color 0 does.
            seen["CharColor"] = prop["CharColor"]
        if prop["CharColorTheme"] not in (None, -1):
            seen["CharColorTheme"] = prop["CharColorTheme"]
    for name in ("CharUnderline", "CharStrikeout"):
        if prop[name]:
            seen[name] = prop[name]
            seen["CharWordMode"] = prop["CharWordMode"]
    if prop["CharUnderline"] and prop["CharUnderlineHasColor"]:
        # An underline without a color of its own has the text's, and black text can be automatic.
        if max(prop["CharUnderlineColor"], 0) != max(prop["CharColor"], 0):
            seen["CharUnderlineColor"] = prop["CharUnderlineColor"]
    background = prop["CharHighlight"] if prop["CharHighlight"] not in (None, -1) else prop["CharBackColor"]
    if background != -1:
        seen["background"] = background
    if prop["CharEscapement"]:
        # Word files have the automatic height, which looks the same as the fixed one <sup> gives.
        seen["CharEscapement"] = (prop["CharEscapement"] > 0, prop["CharEscapementHeight"])
    for name in ("CharCaseMap", "CharKerning", "CharHidden", "CharEmphasis", "CharShadowed"):
        if prop[name]:
            seen[name] = prop[name]
    if prop["HyperLinkURL"]:
        # A bare host opens the same page with or without its closing slash.
        seen["HyperLinkURL"] = prop["HyperLinkURL"].rstrip("/")
    return tuple(sorted(seen.items()))


def visible_elements(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in elements:
        if "table" in item:
            table: dict[str, Any] = {name: item[name] for name in _VISIBLE_TABLE}
            table["row_props"] = [{p: row[p] for p in _VISIBLE_ROW_PROPS} for row in item["row_props"]]
            table["cells"] = [
                (name, {p: cprops[p] for p in ("BackColor", "VertOrient", *_CELL_BORDERS)}, visible_elements(els))
                for name, _text, cprops, els in item["cells"]
            ]
            out.append(table)
            continue
        names = _VISIBLE_PARA + (_VISIBLE_TEXT_PARA if item["text"].strip() or item["ListLabelString"] else ())
        if "\t" in item["text"] or item["ListLabelString"]:
            names += ("ParaTabStops",)
        para = {name: item[name] for name in names}
        # A no-break space looks like a space, and blanks at the end of a paragraph show nothing. A line
        # break there shows an empty line.
        para["text"] = item["text"].replace("\xa0", " ").rstrip(" \t")
        runs: list[tuple[Any, ...]] = []
        for run in item["runs"]:
            if run[0] == "text":
                # Blanks are judged on their own, so bold moving on or off the space between two words is not a change.
                for part in _BLANKS_RE.split(run[2].replace("\xa0", " ")):
                    if not part:
                        continue
                    look = _visible_look(run[1], part)
                    if runs and runs[-1][:2] == ("text", look):
                        runs[-1] = ("text", look, runs[-1][2] + part)
                    else:
                        runs.append(("text", look, part))
            elif run[0] == "object":
                runs.append((run[0], run[1], *run[3:]))
            elif run[0] == "TextField":
                # Keep only service names and shown text; hidden field properties stay in raw snapshot().
                runs.append(run[:3])
            elif run[0] not in _UNSEEN_PORTIONS:
                runs.append(run)
        while runs and runs[-1][0] == "text" and not runs[-1][2].strip(" \t") and not _MARKS_BLANKS & dict(runs[-1][1]).keys():
            runs.pop()
        para["runs"] = runs
        para["anchored"] = [(obj[0], *obj[2:]) for obj in item["anchored"]]
        out.append(para)
    return out


def visible(snap: dict[str, Any]) -> dict[str, Any]:
    """Project a wide :func:`snapshot` down to what a reader of the document can see.

    Left out: style names, unused style definitions, document metadata, outline levels, list ids
    and styles, proofing languages, bookmarks, section names, protection flags and conditions,
    object names, line-break rules (keep together, split, orphans and widows), and the copies of a
    character property for scripts the text does not use. Link targets, alt text, comments, notes,
    charts, note settings and field results stay, because a reader meets them.
    """
    return {
        "body": visible_elements(snap["body"]),
        "notes": [(kind, label, visible_elements(els)) for kind, label, els in snap["notes"]],
        "note_settings": {
            kind: {k: v for k, v in cfg.items() if k not in _NOTE_STYLE_PROPS}
            for kind, cfg in snap["note_settings"].items()
        },
        "sections": sorted(
            (
                {k: v for k, v in sec.items() if k not in _HIDDEN_SECTION_PROPS}
                for sec in snap["sections"].values()
            ),
            key=repr,
        ),
        "frames": sorted(
            (
                (anchor, {k: v for k, v in props.items() if k not in _PROTECT_PROPS}, visible_elements(els))
                for _name, anchor, props, els in snap["frames"]
            ),
            key=repr,
        ),
        "graphics": sorted(
            (
                (anchor, w, h, {k: v for k, v in props.items() if k not in _PROTECT_PROPS})
                for _name, anchor, w, h, props in snap["graphics"]
            ),
            key=repr,
        ),
        "embedded": sorted(
            (
                (anchor, clsid, size, {k: v for k, v in props.items() if k not in _PROTECT_PROPS}, chart)
                for _name, anchor, clsid, size, props, chart in snap["embedded"]
            ),
            key=repr,
        ),
        "shapes": tuple(
            {k: v for k, v in shp.items() if k not in _SHAPE_PROTECT_PROPS}
            for shp in snap["shapes"]
        ),
        "indexes": len(snap["indexes"]),
        "fields": sorted((shown for _services, shown, _props in snap["fields"]), key=repr),
        "comments": snap["comments"],
        "page_styles": snap["page_styles"],
        "page_regions": {name: visible_elements(els) for name, els in snap["page_regions"].items()},
    }


def content_str(content: Any) -> str:
    return "\n".join(content) if isinstance(content, list) else str(content or "")


def _balance_list_slice(raw_slice: str, first_block: str, last_block: str) -> str:
    """Wrap unmatched leading/trailing ``<li>`` items in their list tag when a multi-block slice crosses a list."""
    out = raw_slice
    if out.lstrip().startswith("<li") and not out.lstrip().startswith(("<ol", "<ul")):
        open_tag = first_block[: first_block.index(">") + 1]
        out = open_tag + out
    if out.rstrip().endswith("</li>"):
        tag = "ul" if last_block.lstrip().startswith("<ul") else "ol"
        out = f"{out}</{tag}>"
    return out


def _body_para_indices(before: dict[str, Any]) -> list[int]:
    return [i for i, e in enumerate(before["body"]) if "table" not in e and e["text"]]


def _pick_host_index(before: dict[str, Any], host: str | None) -> int | None:
    paras = _body_para_indices(before)
    if not paras:
        return None
    if host is not None:
        for i in paras:
            if host in before["body"][i]["text"]:
                return i
        return None
    return paras[len(paras) // 2]


def _pick_word(text: str, all_texts: list[str], edit_word: tuple[str, str] | None) -> tuple[str, str] | None:
    if edit_word is not None:
        return edit_word if edit_word[0] in text else None
    for m in _WORD_RE.finditer(text):
        word = m.group(0)
        if sum(t.count(word) for t in all_texts) == 1:
            # Change word length by +1 so character-step replace offset bugs before objects trigger.
            return word, word + "x"
    return None


def _with_para_text_edit(snap: dict[str, Any], body_idx: int, old: str, new: str) -> dict[str, Any]:
    """Return a copy of *snap* with *old* replaced by *new* only in body paragraph *body_idx*."""
    expected = copy.deepcopy(snap)
    para = expected["body"][body_idx]
    para["text"] = para["text"].replace(old, new, 1)
    replaced = False
    new_runs: list[tuple[Any, ...]] = []
    for run in para["runs"]:
        if not replaced and run[0] == "text" and old in run[2]:
            new_runs.append((run[0], run[1], run[2].replace(old, new, 1)))
            replaced = True
        else:
            new_runs.append(run)
    para["runs"] = new_runs
    return expected


def _search_write(ctx: Any, doc: Any, block: Any) -> dict[str, Any]:
    """Write *block* (a get_content read) back over itself: it is both old_content and content."""
    return TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "search", "old_content": content_str(block), "content": block}, doc_type="writer"
    )


def _para_offsets(doc: Any, para: Any) -> tuple[int, int] | None:
    """Return ``(start, end)`` of *para* in ``get_content``'s ``document_length`` space."""
    _text, offsets, _struck = read_visible_body(doc, [para.getStart(), para.getEnd()])
    start, end = offsets
    if start is None or end is None:
        return None
    return start, end


def _wholly_struck_body_indices(doc: Any, before: dict[str, Any]) -> set[int]:
    """Body indices whose whole visible text is a pending deletion.

    Accept All removes such a paragraph, or leaves it empty when its paragraph mark is not
    deleted. ``read_visible_body`` reports those paragraphs' visible offsets. An empty set
    means the live body and the Accept baseline share paragraph indices.
    """
    if before["redlines"] <= 0:
        return set()
    paras = _body_para_indices(before)
    if not paras:
        return set()
    elements = body_elements(doc.getText())
    _visible, starts, struck_offsets = read_visible_body(doc, [elements[i].getStart() for i in paras])
    struck = set(struck_offsets)
    return {idx for idx, off in zip(paras, starts) if off in struck}


def _ranges(doc: Any, op: RoundTripOp, before: dict[str, Any]) -> list[tuple[int, int, int]]:
    body = before["body"]
    # Skip paragraphs whose entire text is a pending deletion; visible-text selection reads empty.
    struck = _wholly_struck_body_indices(doc, before)
    paras = [idx for idx in _body_para_indices(before) if idx not in struck]
    if op == "paragraph":
        return [(i, i, 0) for i in paras]
    if op == "list":
        groups: dict[int, list[int]] = {}
        for i in paras:
            # Skip chapter Outline numbering; it is controlled by heading levels rather than a list block.
            if body[i]["list"] is not None and body[i]["NumberingStyleName"] != "Outline":
                groups.setdefault(body[i]["list"], []).append(i)
        return [(g[0], g[-1], 0) for g in groups.values()]
    return [(paras[0], paras[-1], 1)] if len(paras) > 1 else []


def _require_ok(op: RoundTripOp, stage: str, result: dict[str, Any]) -> None:
    if result.get("status") != "ok":
        raise RoundtripMismatchError(f"{op} {stage} failed: {result}")


def _check_diff(op: RoundTripOp, label: str, expected: dict[str, Any], actual: dict[str, Any], html: str = "") -> None:
    changed = differences(expected, actual)
    if changed:
        tail = f"\nread: {html[:600]}" if html else ""
        # Recorded outcomes and ``wide=False`` snapshots lack the look of the text; ``include_direct`` ones pair it.
        plain = expected.get("direct_pairs") is False
        seen = differences(visible(expected), visible(actual)) if plain else None
        raise RoundtripMismatchError(f"{op} write-back of {label} changed it:\n" + "\n".join(changed[:30]) + tail, seen)


_OUTCOME_LABELS = {
    "accept": "after Accept All",
    "reject": "after Reject All",
    "session": "after in-session Reject All following the ODT save",
    "unsaved": "after Reject All on a never-saved fresh copy",
}


def _check_recorded_outcomes(
    op: RoundTripOp,
    outcomes: Sequence[tuple[str, dict[str, Any], dict[str, Any]]],
    raised: dict[str, str] | None = None,
) -> None:
    failed: dict[str, str] = dict(raised) if raised else {}
    for outcome, expected, actual in outcomes:
        try:
            _check_diff(op, _OUTCOME_LABELS[outcome], expected, actual)
        except RoundtripMismatchError as exc:
            failed[outcome] = str(exc)
    if failed:
        raise RecordedOutcomeError(failed)


def _guard_refused(
    op: RoundTripOp,
    wrote: dict[str, Any],
    before: dict[str, Any],
    doc: Any,
    include_direct: bool,
    wide: bool,
    record: bool,
    guard_out: list[str] | None,
    writes: int = 0,
) -> bool:
    """True when *wrote* is a documented guard refusal for *op*, after checking the refusal left the document unchanged."""
    if wrote.get("status") == "ok":
        return False
    code = wrote.get("code")
    if not isinstance(code, str) or code not in _GUARD_CODES.get(op, frozenset()):
        return False
    _check_guard_unchanged(op, code, before, doc, include_direct, wide, record, writes)
    if guard_out is not None:
        guard_out.append(code)
    return True


def _check_guard_unchanged(
    op: RoundTripOp,
    guard: str,
    before: dict[str, Any],
    doc: Any,
    include_direct: bool,
    wide: bool,
    record: bool,
    writes: int = 0,
) -> None:
    if record and writes > 0:
        return
    after = snapshot(doc, include_direct=include_direct, wide=wide)
    if record:
        _check_diff(
            op,
            f"guarded refusal ({guard})",
            {k: v for k, v in before.items() if k != "redlines"},
            {k: v for k, v in after.items() if k != "redlines"},
        )
    else:
        _check_diff(op, f"guarded refusal ({guard})", before, after)


_REGION_PROP_TO_NAME: dict[str, str] = {text_prop: name for name, (_on, text_prop) in REGION_PROPS.items()}


def _elements_state(elements: list[dict[str, Any]]) -> list[Any]:
    """Paragraph text, style and list label, with tables kept as named cell lists."""
    out: list[Any] = []
    for item in elements:
        if "table" in item:
            out.append(("table", [(name, _elements_state(els)) for name, _text, _cprops, els in item["cells"]]))
        else:
            out.append({
                "text": item["text"],
                "ParaStyleName": item["ParaStyleName"],
                "ListLabelString": item["ListLabelString"],
            })
    return out


def outcome_state(snap: dict[str, Any]) -> dict[str, Any]:
    """Text, paragraph style and list label of body, header/footer, note and frame paragraphs, and each comment's author, text, parent reply chain, resolved mark and anchored text."""
    return {
        "body": _elements_state(snap["body"]),
        "page_regions": {k: _elements_state(v) for k, v in snap["page_regions"].items()},
        "notes": [(kind, label, _elements_state(els)) for kind, label, els in snap["notes"]],
        "frames": [(name, _elements_state(els)) for name, _anchor, _props, els in snap["frames"]],
        "comments": snap["comments"],
    }


def _entry_text(item: Any) -> Any:
    """Text of one outcome entry, ignoring paragraph style and list label.

    A paragraph entry is a dict and a table entry is a ``("table", cells)`` tuple.
    The type check separates those two shapes.
    """
    if isinstance(item, dict):
        return item["text"]
    return ("table", [(name, [_entry_text(entry) for entry in els]) for name, els in item[1]])


def _apply_text_edits(
    state: dict[str, Any],
    edits: list[tuple[int, str, str, str]],
) -> dict[str, Any]:
    out = copy.deepcopy(state)
    body = out["body"]
    for idx, orig_para, old, new in edits:
        if idx >= len(body) or body[idx]["text"] != orig_para:
            found = body[idx]["text"] if idx < len(body) else None
            raise RuntimeError(f"record baseline body[{idx}] is {found!r}, expected {orig_para!r}")
        body[idx]["text"] = orig_para.replace(old, new, 1)
    return out


def _without_leftover_empty_paragraphs(
    expected: list[Any], actual: list[Any], slots: Sequence[int | None]
) -> list[Any]:
    """Return *actual* minus one extra empty paragraph per slot, or *actual* when anything else differs.

    Each slot is the index in *expected* just after a written block, or ``None`` for the end
    of the body. The ``"text"`` deletion shape strikes only the old paragraph and opens the
    import before it, so Accept All leaves that struck paragraph empty directly after the
    imported blocks. ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``)
    splits the node at the insertion point and imports before it. A non-empty
    ``full_document`` replace with no following paragraph break leaves it at the
    end of the body (see ``docs/writer/reviewable-agent-edits.md``). Reject All passes no
    slots. Exact entries are tried first, so a leftover never stands in for an empty
    paragraph of another style or label. The text pass then lets kept entries carry their
    own style and label into the later diff, and a slot that lands on a run of expected
    empty paragraphs moves past that run, because inserting an empty paragraph anywhere in
    the run yields the same text. A leftover is an entry whose text is empty. Any other
    difference, including a leftover in the wrong place or a paragraph that moved, leaves
    *actual* unchanged.
    """

    def _empty(item: Any) -> bool:
        return _entry_text(item) == ""

    def _aligned(exact: bool) -> list[Any] | None:
        # None means this comparison cannot account for every expected entry.
        free: list[int] = []
        for slot in slots:
            at = len(expected) if slot is None else slot
            # Text matching treats empty paragraphs in a run as interchangeable.
            if not exact:
                while at < len(expected) and _empty(expected[at]):
                    at += 1
            free.append(at)
        kept: list[Any] = []
        pos = 0
        for item in actual:
            if pos < len(expected) and (
                item == expected[pos] if exact else _entry_text(item) == _entry_text(expected[pos])
            ):
                kept.append(item)
                pos += 1
            elif _empty(item) and pos in free:
                free.remove(pos)
            else:
                return None
        return kept if pos == len(expected) else None

    # Exact match, then text. Each pass spends its own copy of the slots.
    for exact in (True, False):
        kept = _aligned(exact)
        if kept is not None:
            return kept
    return actual


def _accept_paragraph_index(
    expected: list[Any], live_texts: Sequence[str | None], live_index: int, struck: set[int]
) -> int:
    """Index of the written paragraph in the Accept All baseline.

    The written paragraph is the rank-th non-struck live paragraph with its text, so it
    is the rank-th match in the baseline. The subtraction is used when the paragraph's own
    deleted words are gone from the baseline, and it assumes Accept All removed every
    struck paragraph before it.
    """
    text = live_texts[live_index]
    if text is not None:
        matches = [i for i, item in enumerate(expected) if _entry_text(item) == text]
        rank = sum(1 for i in range(live_index) if i not in struck and live_texts[i] == text)
        if rank < len(matches):
            return matches[rank]
    return live_index - sum(1 for idx in struck if idx < live_index)


def _slots_in_accept_baseline(
    expected: list[Any],
    live_texts: Sequence[str | None],
    written: Sequence[int],
    struck: set[int],
) -> list[int | None]:
    """One slot per write-back: the Accept-baseline index just after it, or None at the end of the body.

    *written* holds the live index of the last body element of each write-back. The end of
    the body (``last + 1 >= len(live_texts)``) is the only case that does not look the
    paragraph up. A struck paragraph earlier in the live document would otherwise leave
    every later slot one too high.
    """
    slots: list[int | None] = []
    for last in written:
        if last + 1 >= len(live_texts):
            slots.append(None)
            continue
        slots.append(_accept_paragraph_index(expected, live_texts, last, struck) + 1)
    return slots


def _check_write(
    op: RoundTripOp,
    label: str,
    expected: dict[str, Any],
    doc: Any,
    include_direct: bool,
    wide: bool,
    record: bool,
    html: str = "",
) -> None:
    # Pending redlines keep struck text in the body, so the intermediate snapshot cannot match;
    # record mode checks after Accept/Reject All.
    if not record:
        _check_diff(op, label, expected, snapshot(doc, include_direct=include_direct, wide=wide), html)


def _run_full(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    include_direct: bool,
    wide: bool,
    guard_out: list[str] | None,
    record: bool,
    written_out: list[int],
) -> int:
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("full", "read", read)
    wrote = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "full_document", "content": read["content"]}, doc_type="writer"
    )
    if _guard_refused("full", wrote, before, doc, include_direct, wide, record, guard_out):
        return 0
    _require_ok("full", "write", wrote)
    _check_write("full", "the document", before, doc, include_direct, wide, record, content_str(read.get("content")))
    written_out.append(len(before["body"]) - 1)
    return 1


def _run_search(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    include_direct: bool,
    guard_out: list[str] | None,
    record: bool,
    written_out: list[int],
) -> int:
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("search", "read", read)
    html = content_str(read.get("content"))
    para = body_elements(doc.getText())[idx]
    needle = host if host is not None else para.getString()
    span = block_span_for(html, needle)
    if span is None:
        raise RoundtripMismatchError(f"search could not locate block for {needle!r} in read:\n{html[:600]}")
    wrote = _search_write(ctx, doc, span[2])
    if _guard_refused("search", wrote, before, doc, include_direct, True, record, guard_out):
        return 0
    _require_ok("search", "write", wrote)
    _check_write("search", f"block[{idx}]", before, doc, include_direct, True, record, span[2])
    written_out.append(idx)
    return 1


def _run_edit3(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    edit_word: tuple[str, str] | None,
    include_direct: bool,
    guard_out: list[str] | None,
    record: bool,
    edits_out: list[tuple[int, str, str, str]],
    written_out: list[int],
) -> int:
    idx = _pick_host_index(before, host)
    body = before["body"]
    if idx is None or idx == 0 or idx + 1 >= len(body):
        return 0
    if any("table" in body[k] or not body[k]["text"] for k in (idx - 1, idx, idx + 1)):
        return 0
    all_texts = [e["text"] for e in body if "table" not in e]
    pair = _pick_word(body[idx]["text"], all_texts, edit_word)
    if pair is None:
        return 0
    old_word, new_word = pair

    read = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")
    _require_ok("edit3", "read", read)
    html = content_str(read.get("content"))
    elements = body_elements(doc.getText())
    p_first, p_mid, p_last = elements[idx - 1], elements[idx], elements[idx + 1]
    s_mid = block_span_for(html, host if host is not None else p_mid.getString())
    if s_mid is None:
        raise RoundtripMismatchError(f"edit3 could not locate middle block [{idx}] in read:\n{html[:600]}")
    s_first = block_span_for(html, p_first.getString(), search_to=s_mid[0])
    if s_first is None and p_first.getString() in html[s_mid[0]:s_mid[1]]:
        # Unnumbered list continuation paragraphs share one <li> with the preceding item.
        s_first = s_mid
    s_last = block_span_for(html, p_last.getString(), search_from=s_mid[1])
    if s_first is None or s_last is None or s_first[0] >= s_last[1]:
        raise RoundtripMismatchError(f"edit3 could not locate 3 blocks around [{idx}] in read:\n{html[:600]}")

    mid_orig = html[s_mid[0]:s_mid[1]]
    mid_edited = replace_in_html_text(mid_orig, old_word, new_word)
    if mid_edited is None:
        raise RoundtripMismatchError(f"edit3 word {old_word!r} missing from middle block text:\n{mid_orig[:400]}")
    raw_edited = html[s_first[0]:s_mid[0]] + mid_edited + html[s_mid[1]:s_last[1]]
    edited_html = _balance_list_slice(raw_edited, s_first[2], s_last[2])

    wrote = TestingFactory.execute_tool(
        doc,
        ctx,
        "apply_content",
        {
            "target": "search",
            "start_anchor": p_first.getString(),
            "end_anchor": p_last.getString(),
            "content": edited_html,
        },
        doc_type="writer",
    )
    if _guard_refused("edit3", wrote, before, doc, include_direct, True, record, guard_out):
        return 0
    _require_ok("edit3", "write", wrote)
    edits_out.append((idx, body[idx]["text"], old_word, new_word))
    written_out.append(idx + 1)
    if not record:
        # Page fields can report a stale getPresentation until layout runs. Header
        # text is already current; refresh makes the field list agree with it.
        _refresh_fields_and_layout(doc)
        expected = _with_para_text_edit(before, idx, old_word, new_word)
        _check_diff("edit3", f"blocks[{idx - 1}..{idx + 1}]", expected, snapshot(doc, include_direct=include_direct), edited_html)
    return 1


def _run_range(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    include_direct: bool,
    guard_out: list[str] | None,
    record: bool,
    written_out: list[int],
) -> int:
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    para = body_elements(doc.getText())[idx]
    span = _para_offsets(doc, para)
    if span is None:
        return 0
    read = TestingFactory.execute_tool(
        doc, ctx, "get_content", {"scope": "range", "start": span[0], "end": span[1]}, doc_type="writer"
    )
    _require_ok("range", "read", read)
    wrote = _search_write(ctx, doc, read["content"])
    if _guard_refused("range", wrote, before, doc, include_direct, True, record, guard_out):
        return 0
    _require_ok("range", "write", wrote)
    _check_write("range", f"range[{span[0]}:{span[1]}]", before, doc, include_direct, True, record, content_str(read.get("content")))
    written_out.append(idx)
    return 1


def _run_plain(
    ctx: Any,
    doc: Any,
    before: dict[str, Any],
    host: str | None,
    edit_word: tuple[str, str] | None,
    plain_paragraph: tuple[str, str, str, str] | None,
    include_direct: bool,
    record: bool,
    edits_out: list[tuple[int, str, str, str]],
) -> int:
    """Plain-text edit of one word, plus an ASCII-folded whole-paragraph needle when applicable."""
    idx = _pick_host_index(before, host)
    if idx is None:
        return 0
    para_text = before["body"][idx]["text"]
    all_texts = [p.getString() for p in body_paragraphs(doc.getText())]
    pair = _pick_word(para_text, all_texts, edit_word)
    if pair is None and plain_paragraph is None:
        return 0
    writes = 0
    cur_snap = before
    if pair is not None:
        old_word, new_word = pair
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "search", "old_content": old_word, "content": new_word}, doc_type="writer"
        )
        _require_ok("plain", "word write", wrote)
        edits_out.append((idx, cur_snap["body"][idx]["text"], old_word, new_word))
        expected = _with_para_text_edit(cur_snap, idx, old_word, new_word)
        if record:
            cur_snap = expected
        else:
            cur_snap = snapshot(doc, include_direct=include_direct)
            _check_diff("plain", f"word {old_word!r}->{new_word!r}", expected, cur_snap)
        writes += 1

    # Whole-paragraph ASCII-folded needle: explicit pair or auto-derived when paragraph holds smart quotes, dashes or tabs.
    para_spec = plain_paragraph
    if para_spec is None:
        live_text = cur_snap["body"][idx]["text"]
        folded = live_text.translate(_ASCII_FOLD)
        if folded != live_text:
            live_all = [e["text"] for e in cur_snap["body"] if "table" not in e]
            spair = _pick_word(live_text, live_all, None)
            if spair is not None and spair[0] in folded:
                para_spec = (folded, folded.replace(spair[0], spair[1], 1), spair[0], spair[1])
    if para_spec is not None:
        ascii_old, ascii_new, doc_old, doc_new = para_spec
        target_idx = next((i for i in _body_para_indices(cur_snap) if doc_old in cur_snap["body"][i]["text"]), idx)
        wrote = TestingFactory.execute_tool(
            doc, ctx, "apply_content", {"target": "search", "old_content": ascii_old, "content": ascii_new}, doc_type="writer"
        )
        _require_ok("plain", "paragraph write", wrote)
        edits_out.append((target_idx, cur_snap["body"][target_idx]["text"], doc_old, doc_new))
        if not record:
            expected = _with_para_text_edit(cur_snap, target_idx, doc_old, doc_new)
            _check_diff("plain", f"paragraph {ascii_old!r}", expected, snapshot(doc, include_direct=include_direct))
        writes += 1
    return writes


def _range_anchors(doc: Any, targets: list[tuple[int, int, int]]) -> list[tuple[tuple[int, int, int], Any, Any]]:
    """Anchor all selection targets as document-mark ``XTextRange``s before any recorded write shifts indices."""
    text = doc.getText()
    elements = body_elements(text)
    out: list[tuple[tuple[int, int, int], Any, Any]] = []
    for selected in targets:
        first, last, inset = selected
        start_cur = text.createTextCursorByRange(elements[first].getStart())
        start_cur.goRight(inset, False)
        end_cur = text.createTextCursorByRange(elements[last].getEnd())
        end_cur.goLeft(inset, False)
        out.append((selected, start_cur.getStart(), end_cur.getStart()))
    return out


def _select_range(doc: Any, start_range: Any, end_range: Any) -> None:
    cursor = doc.getText().createTextCursorByRange(start_range)
    cursor.gotoRange(end_range, True)
    doc.getCurrentController().select(cursor)


def _run_selection(
    ctx: Any,
    doc: Any,
    op: RoundTripOp,
    before: dict[str, Any],
    include_direct: bool,
    guard_out: list[str] | None,
    record: bool,
    written_out: list[int],
) -> int:
    anchored = _range_anchors(doc, _ranges(doc, op, before))
    writes = 0
    for selected, start_range, end_range in anchored:
        _select_range(doc, start_range, end_range)
        if op in ("paragraph", "list"):
            first, last, _inset = selected
            # View selection inside a hidden section reads empty, so skip the drift check.
            hidden = any(
                before["body"][i]["section"] is not None
                and before["sections"].get(before["body"][i]["section"], {}).get("IsVisible") is False
                for i in range(first, last + 1)
                if "table" not in before["body"][i]
            )
            if not hidden:
                expected_sel = "\n".join(
                    before["body"][i]["text"] for i in range(first, last + 1) if "table" not in before["body"][i]
                )
                actual_sel = normalize_linebreaks(doc.getCurrentController().getSelection().getByIndex(0).getString())
                if actual_sel != expected_sel:
                    raise RuntimeError(
                        f"{op} selection {selected} drifted from target text: expected {expected_sel!r}, got {actual_sel!r}"
                    )
        tool_ctx = pinned_writer_tool_context(doc, ctx)
        read = get_tools().execute("get_content", tool_ctx, scope="selection")
        _require_ok(op, "read", read)
        wrote = get_tools().execute("apply_content", tool_ctx, target="selection", content=read["content"])
        if _guard_refused(op, wrote, before, doc, include_direct, True, record, guard_out, writes):
            continue
        _require_ok(op, "write", wrote)
        _check_write(op, str(selected), before, doc, include_direct, True, record, content_str(read.get("content")))
        writes += 1
        written_out.append(selected[1])
    return writes


def _run_page_region(
    ctx: Any,
    doc: Any,
    op: RoundTripOp,
    before: dict[str, Any],
    include_direct: bool,
    guard_out: list[str] | None,
    record: bool,
) -> int:
    prefix = "Header" if op == "header" else "Footer"
    styles = doc.getStyleFamilies().getByName("PageStyles")
    writes = 0
    for key in before["page_regions"]:
        style_name, prop = key.split("/", 1)
        if not prop.startswith(prefix):
            continue
        region = _REGION_PROP_TO_NAME[prop]
        if region_mirrors_shared(styles.getByName(style_name), region):
            continue
        read = TestingFactory.execute_tool(
            doc, ctx, "page_get_header_footer_text", {"style": style_name, "region": region}, doc_type="writer"
        )
        _require_ok(op, "read", read)
        wrote = TestingFactory.execute_tool(
            doc,
            ctx,
            "page_set_header_footer_text",
            {"style": style_name, "region": region, "content": read["content"]},
            doc_type="writer",
        )
        if _guard_refused(op, wrote, before, doc, include_direct, True, record, guard_out, writes):
            continue
        _require_ok(op, "write", wrote)
        _check_write(op, f"{style_name}/{region}", before, doc, include_direct, True, record, content_str(read.get("content")))
        writes += 1
    return writes


def _refresh_fields_and_layout(doc: Any) -> None:
    """Flush Writer layout and text fields so page-number headers/footers reflect the post-Accept/Reject state."""
    doc.getTextFields().refresh()
    doc.reformat()


def _reject_fresh_copy(
    ctx: Any,
    fresh_copy: Callable[[], AbstractContextManager[Any]],
    write: Callable[[Any], int] | None,
) -> tuple[int, dict[str, Any]]:
    """Never stores the copy, so no redline Hide/Show from an ODT store runs before Reject All."""
    with fresh_copy() as copy_doc:
        copy_doc.setPropertyValue("RecordChanges", True)
        writes = write(copy_doc) if write is not None else 0
        reject_all_changes(copy_doc, ctx)
        _refresh_fields_and_layout(copy_doc)
        return writes, outcome_state(snapshot(copy_doc, include_direct=False, wide=True))


def _verify_recorded_accept_reject(
    ctx: Any,
    doc: Any,
    op: RoundTripOp,
    pre_odt: Path,
    before_redlines: int,
    edits: list[tuple[int, str, str, str]],
    folder: Path,
    written: Sequence[int],
    live_texts: Sequence[str | None],
    struck: set[int],
    fresh_copy: Callable[[], AbstractContextManager[Any]] | None,
    copy_write: Callable[[Any], int] | None,
    writes: int,
) -> None:
    post_odt = folder / "recorded.odt"
    doc.storeToURL(uno.systemPathToFileUrl(str(post_odt)), ())

    # Send the Accept and Reject baselines and the reloaded Accept and Reject sides through ODT so reload normalisations are symmetric.
    with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(pre_odt)), reuse=False) as doc_base:
        if before_redlines > 0:
            accept_all_changes(doc_base, ctx)
        _refresh_fields_and_layout(doc_base)
        base = outcome_state(snapshot(doc_base, include_direct=False, wide=True))
    expected_accept = _apply_text_edits(base, edits)

    if before_redlines > 0:
        # Copy to a separate path so Windows does not reopen pre_odt read-only if close_doc lingered.
        pre_rej_odt = folder / "pre_reject.odt"
        shutil.copyfile(pre_odt, pre_rej_odt)
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(pre_rej_odt)), reuse=False) as doc_rej_base:
            reject_all_changes(doc_rej_base, ctx)
            _refresh_fields_and_layout(doc_rej_base)
            expected_reject = outcome_state(snapshot(doc_rej_base, include_direct=False, wide=True))
    else:
        # No prior redlines: Accept and Reject baselines are the same reload.
        expected_reject = base

    with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(post_odt)), reuse=False) as doc_acc:
        accept_all_changes(doc_acc, ctx)
        _refresh_fields_and_layout(doc_acc)
        after_accept = outcome_state(snapshot(doc_acc, include_direct=False, wide=True))
        # One empty body paragraph per write-back, directly after the written block in the
        # Accept baseline (or at the end of the body). Callers pass no marks for plain, span,
        # header and footer. Regions, notes, frames and Reject All allow none.
        slots = _slots_in_accept_baseline(expected_accept["body"], live_texts, written, struck)
        after_accept["body"] = _without_leftover_empty_paragraphs(
            expected_accept["body"], after_accept["body"], slots
        )

    post_rej_odt = folder / "recorded_reject.odt"
    shutil.copyfile(post_odt, post_rej_odt)
    with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(post_rej_odt)), reuse=False) as doc_rej:
        reject_all_changes(doc_rej, ctx)
        _refresh_fields_and_layout(doc_rej)
        after_reject = outcome_state(snapshot(doc_rej, include_direct=False, wide=True))

    # Reject All on the live document after the ODT store above. Kept after the store on purpose:
    # the reloaded outcomes read `post_odt`. Undo after Reject All drops redlines, so one live
    # document cannot give both that saved outcome and a never-saved one. The never-saved outcome
    # uses two fresh copies: one with the write, and one control with no write, so neither side is
    # ever stored. SwXMLWriter::Write_ ("hide redlines for export" / "restore redline mode") in
    # sw/source/filter/xml/wrtxml.cxx hides and re-shows every redline on the live document via
    # DocumentRedlineManager::SetRedlineFlags, so the session outcome measures Reject All after a save.
    outcomes: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("accept", expected_accept, after_accept),
        ("reject", expected_reject, after_reject),
    ]
    raised: dict[str, str] = {}
    # LibreOffice can throw from Reject All itself (a C++ std::out_of_range reaches UNO as
    # RuntimeException), so the outcome records it and a mark can name it.
    try:
        reject_all_changes(doc, ctx)
    except RuntimeException as exc:
        raised["session"] = f"{op} in-session Reject All following the ODT save raised: {exc.Message}"
    else:
        _refresh_fields_and_layout(doc)
        after_session = outcome_state(snapshot(doc, include_direct=False, wide=True))
        outcomes.append(("session", expected_reject, after_session))

    if fresh_copy is not None and copy_write is not None:
        try:
            _, expected_unsaved = _reject_fresh_copy(ctx, fresh_copy, None)
            copy_writes, after_unsaved = _reject_fresh_copy(ctx, fresh_copy, copy_write)
        except RuntimeError as exc:
            # TestingFactory.native_doc re-raises a PyUNO exception from its body as RuntimeError
            # with the original in __cause__ (_exception_leaving_native_doc, tests/testing_utils.py).
            if not isinstance(exc.__cause__, RuntimeException):
                raise
            raised["unsaved"] = f"{op} on a never-saved fresh copy raised: {exc.__cause__.Message}"
        else:
            if copy_writes != writes:
                raised["unsaved"] = (
                    f"{op} write-back on the never-saved fresh copy ran {copy_writes} write(s), not {writes}"
                )
            else:
                outcomes.append(("unsaved", expected_unsaved, after_unsaved))

    _check_recorded_outcomes(op, outcomes, raised=raised)


# These whole-paragraph replace paths leave one leftover empty body paragraph per write-back,
# directly after the written block in the Accept baseline. plain, span, header and footer pass no marks.
_LEFTOVER_PARA_OPS = frozenset({"full", "search", "edit3", "range", "paragraph", "list"})


def _write_back(
    ctx: Any,
    doc: Any,
    op: RoundTripOp,
    before: dict[str, Any],
    host: str | None,
    edit_word: tuple[str, str] | None,
    plain_paragraph: tuple[str, str, str, str] | None,
    include_direct: bool,
    wide: bool,
    guard_out: list[str] | None,
    record: bool,
    edits: list[tuple[int, str, str, str]],
    written: list[int],
) -> int:
    """Run *op*'s read-then-write cycle on *doc* and return how many write-backs ran."""
    if op == "full":
        return _run_full(ctx, doc, before, include_direct, wide, guard_out, record, written)
    if op == "search":
        return _run_search(ctx, doc, before, host, include_direct, guard_out, record, written)
    if op == "edit3":
        return _run_edit3(ctx, doc, before, host, edit_word, include_direct, guard_out, record, edits, written)
    if op == "range":
        return _run_range(ctx, doc, before, host, include_direct, guard_out, record, written)
    if op == "plain":
        return _run_plain(ctx, doc, before, host, edit_word, plain_paragraph, include_direct, record, edits)
    if op in ("header", "footer"):
        return _run_page_region(ctx, doc, op, before, include_direct, guard_out, record)
    return _run_selection(ctx, doc, op, before, include_direct, guard_out, record, written)


def assert_roundtrip(
    ctx: Any,
    doc: Any,
    op: RoundTripOp = "full",
    *,
    host: str | None = None,
    edit_word: tuple[str, str] | None = None,
    plain_paragraph: tuple[str, str, str, str] | None = None,
    include_direct: bool = False,
    wide: bool = True,
    guard_out: list[str] | None = None,
    record: bool = False,
    fresh_copy: Callable[[], AbstractContextManager[Any]] | None = None,
) -> int:
    """Assert that read-then-write of *doc* under *op* preserves its structural snapshot.

    When *record* is ``True``, enables ``RecordChanges`` before running *op* and, once at least
    one write-back has run, verifies the resulting document's text, paragraph style and list
    labels after ``Accept All`` and ``Reject All`` on ODT-reloaded copies and after ``Reject All``
    on the live document after the ODT save. When *fresh_copy* is given, it also checks
    ``Reject All`` on a never-saved fresh copy. The outcomes are reported together and *doc* is
    left with every change rejected. A run with no write-back (an op with no target, or a
    documented guard refusal) leaves ``RecordChanges`` on and keeps any existing redlines.
    Accept All on a whole-paragraph op may include one leftover empty body paragraph per
    write-back, directly after the written block in the Accept All baseline.
    """
    before = snapshot(doc, include_direct=include_direct, wide=wide)
    edits: list[tuple[int, str, str, str]] = []
    written: list[int] = []
    # Captured before the write. Accept All of the pre-write document drops these paragraphs,
    # so a live index after one of them is not an index in the Accept baseline.
    struck: set[int] = set()
    if record and op in _LEFTOVER_PARA_OPS:
        struck = _wholly_struck_body_indices(doc, before)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder_str:
        folder = Path(folder_str)
        pre_odt = folder / "pre.odt"
        if record:
            doc.storeToURL(uno.systemPathToFileUrl(str(pre_odt)), ())
            doc.setPropertyValue("RecordChanges", True)
        writes = _write_back(
            ctx, doc, op, before, host, edit_word, plain_paragraph,
            include_direct, wide, guard_out, record, edits, written,
        )

        if record and writes > 0:
            # plain, span, header and footer allow no leftover paragraph.
            marks = written if op in _LEFTOVER_PARA_OPS else []
            # The Accept baseline stores a table tuple, not paragraph text.
            live_texts = [None if "table" in item else item["text"] for item in before["body"]]
            if fresh_copy is not None:
                def copy_write(copy_doc: Any) -> int:
                    copy_before = snapshot(copy_doc, include_direct=include_direct, wide=wide)
                    return _write_back(
                        ctx, copy_doc, op, copy_before, host, edit_word, plain_paragraph,
                        include_direct, wide, None, True, [], [],
                    )
            else:
                copy_write = None
            _verify_recorded_accept_reject(
                ctx, doc, op, pre_odt, before["redlines"], edits, folder,
                marks, live_texts, struck, fresh_copy, copy_write, writes,
            )
    return writes


def roundtrip(test: Callable[..., None]) -> Callable[[Any, Any], None]:
    """Decorator under ``@with_native_doc("writer")`` that asserts ``full`` round-trip after the test.

    The extra pass runs only when ``WRITERAGENT_ROUNDTRIP_FULL=1`` (``nightly-uno.yml``,
    ``make test-roundtrip-suites``, or the PR CI ``roundtrip_full`` input). The wrapped test still runs.
    Projects to ``wide=False`` so existing feature tests outside ``test_roundtrip_uno.py`` keep
    their original body-level contract while full structural gaps remain tracked in ``XFAILS``.
    """

    @functools.wraps(test)
    def wrapper(ctx: Any, doc: Any) -> None:
        test(ctx=ctx, doc=doc)
        if os.environ.get("WRITERAGENT_ROUNDTRIP_FULL") == "1":
            assert_roundtrip(ctx, doc, wide=False)

    return wrapper
