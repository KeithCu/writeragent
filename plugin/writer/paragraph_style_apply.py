# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
"""Apply a paragraph style while keeping direct character formatting, and record it for review.

Holds apply_paragraph_style_preserving_direct_char (used by apply_style and the HTML import
style restore), the direct-format capture walk it uses, and the ParagraphFormat redline capture
and warnings that apply_style and style_format_text share.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, Iterator, Literal, NamedTuple, Sequence, TypedDict

from plugin.doc.text_helpers import (
    CLEARABLE_PARA_PROPERTIES,
    PROPERTY_READONLY,
    char_value_compares_by_identity,
    cursor_spanning_range,
    iter_elements_limited,
    iter_held_redlines,
    record_walk_cap,
    reset_properties_to_default,
    writable_char_names,
)
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed, uno_read
from plugin.framework.uno_context import create_property_value, uno_any
from plugin.writer.recorded_edit import flag_style_unreviewed
from plugin.writer.record_changes import record_changes
from .style_values import font_slant_to_int, typed_property_value, uno_scalar_to_json

log = logging.getLogger("writeragent.writer")


FONT_NAME_PROPERTIES = ("CharFontName", "CharFontNameAsian", "CharFontNameComplex")

STYLE_GOVERNED_CHAR_PROPERTIES = FONT_NAME_PROPERTIES + (
    "CharHeight", "CharHeightAsian", "CharHeightComplex",
)

# Every name is one SwUnoCursorHelper::makeRedline accepts and lcl_RejectRedline restores.
# FillStyle/FillColor hold direct paragraph backgrounds.
# Names sharing one pool item must all be listed, because SfxItemPropertySet::setPropertyValue
# (itemprop.cxx) rebuilds the item from its pool default.
# A unit or complex-colour name must follow its plain name, because later values overwrite earlier ones.
# Never add FillBitmapMode: makeRedline crashes on its out-of-pool OWN_ATTR_FILLBMP_MODE id.
# Never add PageNumberOffset: capturing it alone drops PageDescName, which Reject otherwise keeps.
# FillBitmapSizeX/Y do not read back what was set (metric item conversion), so they are left out and reported.
REVERT_PARA_PROPERTIES = CLEARABLE_PARA_PROPERTIES + (
    "ParaLeftMarginUnit", "ParaRightMarginUnit", "ParaFirstLineIndentUnit", "ParaIsAutoFirstLineIndent",
    "ParaContextMargin", "ParaLineSpacing", "ParaTabStops", "ParaVertAlignment", "ParaWidows", "ParaOrphans", "OutlineLevel",
    "ParaExpandSingleWord", "ParaLastLineAdjust", "ParaComposer",
    "ParaWordSpacing", "ParaWordSpacingMinimum", "ParaWordSpacingMaximum",
    "ParaLetterSpacingMinimum", "ParaLetterSpacingMaximum", "ParaScaleWidthMinimum", "ParaScaleWidthMaximum",
    "ParaIsHyphenation", "ParaHyphenationNoCaps", "ParaHyphenationNoLastWord",
    "ParaHyphenationMaxLeadingChars", "ParaHyphenationMaxTrailingChars",
    "ParaHyphenationCompoundMinLeadingChars", "ParaHyphenationCompoundMinTrailingChars",
    "ParaHyphenationMaxHyphens", "ParaHyphenationMinWordLength",
    "ParaHyphenationZone", "ParaHyphenationZoneAlways", "ParaHyphenationZoneColumn", "ParaHyphenationZonePage", "ParaHyphenationZoneSpread",
    "ParaHyphenationKeep", "ParaHyphenationKeepType", "ParaHyphenationKeepLine",
    "ParaRegisterModeActive", "ParaLineNumberCount", "ParaLineNumberStartValue",
    "ParaIsHangingPunctuation", "ParaIsCharacterDistance", "ParaIsForbiddenRules", "SnapToGrid", "ParaIsConnectBorder",
    "FillStyle", "FillColor", "FillComplexColor", "FillBackground", "FillTransparence", "FillTransparenceGradient",
    "FillGradient", "FillGradientStepCount", "FillHatch",
    "FillBitmap", "FillBitmapLogicalSize", "FillBitmapOffsetX", "FillBitmapOffsetY",
    "FillBitmapPositionOffsetX", "FillBitmapPositionOffsetY", "FillBitmapRectanglePoint", "FillBitmapStretch", "FillBitmapTile",
    "LeftBorder", "RightBorder", "TopBorder", "BottomBorder",
    "LeftBorderComplexColor", "RightBorderComplexColor", "TopBorderComplexColor", "BottomBorderComplexColor",
    "LeftBorderDistance", "RightBorderDistance", "TopBorderDistance", "BottomBorderDistance",
    "DropCapFormat", "DropCapWholeWord", "ParaShadowFormat", "BreakType", "WritingMode", "WritingModeAutomatic",
)

# Direct names that need no report when not captured.
_UNREPORTED_PARA_PROPERTIES = frozenset({
    # Restored through NumberingRules / ParaStyleName, or kept by Reject (lcl_RstAttr, docfmt.cxx).
    "ParaStyleName", "NumberingRules", "NumberingStyleName", "PageDescName", "PageNumberOffset",
    # Second names for captured items.
    "BorderDistance", "ParaBackTransparent", "ParaBackgroundComplexColor", "ParaBackGraphic",
    "ParaBackGraphicFilter", "ParaBackGraphicLocation", "ParaBackGraphicURL",
    "FillBitmapMode", "FillBitmapName", "FillBitmapURL", "FillGradientName", "FillHatchName",
    "FillTransparenceGradientName",
    # File metadata and legacy attributes without a visible effect.
    "FillColor2", "ParRsid", "ParaInteropGrabBag", "OutlineContentVisible",
    "ParaUserDefinedAttributes", "TextUserDefinedAttributes",
})
_MARGIN_UNIT_PROPERTIES = frozenset({"ParaLeftMarginUnit", "ParaRightMarginUnit", "ParaFirstLineIndentUnit"})

# Must cover everything style_props clears so the report echoes every dropped slot.
REPORTED_CHAR_PROPERTIES = STYLE_GOVERNED_CHAR_PROPERTIES + (
    "CharWeight", "CharPosture", "CharColor",
)

CAPTURE_PARA_LIMIT = 200000
CAPTURE_PORTION_LIMIT = 50000

_READ_FAILED = object()
_CHAR_PROPS_KEY = "__writable_char_props__"


def _summarize_char_overrides(overrides: list[tuple[Any, dict[str, Any]]]) -> dict[str, Any]:
    """Flat, JSON-safe {prop: value} of the captured direct Char* overrides (first portion wins)."""
    summary = {}
    for _pc, props in overrides:
        for name in REPORTED_CHAR_PROPERTIES:
            if name in props and name not in summary:
                val = uno_scalar_to_json(props[name])
                if name == "CharPosture":
                    val = font_slant_to_int(val)
                if isinstance(val, (str, int, float, bool)):
                    summary[name] = val
    return summary


class ParagraphStyleApplyReport(TypedDict, total=False):
    direct_formatting: str
    clear_direct: str
    preserved_char_overrides: dict[str, Any]
    removed_char_overrides: dict[str, Any]
    cleared_char_properties: list[str]
    cleared_paragraph_properties: list[str]
    warning: str
    capture_incomplete: bool
    tracked: bool
    style_unreviewed: bool


class _ParagraphRevert(NamedTuple):
    cursor: Any                  # spans the paragraph
    properties: tuple[Any, ...]  # PropertyValues for RedlineRevertProperties
    recorded: bool               # already has a ParagraphFormat redline
    numbered: bool
    unrestorable: tuple[str, ...]


def expand_to_full_paragraphs(cur: Any) -> Any:
    """Expand cursor *cur* to cover the full paragraphs it touches."""
    text = cur.getText()
    start = text.createTextCursorByRange(cur.getStart())
    end = text.createTextCursorByRange(cur.getEnd())
    start.gotoStartOfParagraph(False)
    end.gotoEndOfParagraph(True)
    expanded = text.createTextCursorByRange(start.getStart())
    expanded.gotoRange(end.getEnd(), True)
    return expanded


class _CountingReader:
    """UNO getter wrapper for the capture walk: a failed read returns _READ_FAILED and counts
    once; a disposed document re-raises as DocumentDisposedError (reraise_if_disposed)."""

    failures: int

    def __init__(self) -> None:
        self.failures = 0

    def __call__(self, fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return fn(*args)
        except Exception as exc:
            reraise_if_disposed(exc)
            self.failures += 1
            return _READ_FAILED

    def fail(self) -> None:
        """Record one failure (e.g. for cached negative reads that count per portion)."""
        self.failures += 1


def _style_comparable_char_names(portion: Any, style: Any) -> tuple[str, ...] | object:
    """``writable_char_names`` that paragraph *style* also has.

    CharStyleName and the other run-only names have no style value to compare with, and a
    paragraph style change leaves them alone. Returns ``_READ_FAILED`` when property info
    cannot be read.
    """
    names = writable_char_names(portion)
    if names is None:
        return _READ_FAILED
    info = style.getPropertySetInfo()
    return tuple(name for name in names if info.hasPropertyByName(name))


def _capture_paragraphs(read: _CountingReader, para_enum: Any, notes: list[str]) -> Iterator[Any]:
    """Yield the paragraphs of *para_enum*, descending into table cells (nested tables too)."""
    seen = 0
    for el in iter_elements_limited(para_enum, CAPTURE_PARA_LIMIT):
        seen += 1
        if el.supportsService("com.sun.star.text.Paragraph"):
            yield el
        elif el.supportsService("com.sun.star.text.TextTable"):
            names = read(el.getCellNames)
            for name in () if names is _READ_FAILED else names:
                cell = read(el.getCellByName, name)
                cell_enum = _READ_FAILED if cell is _READ_FAILED else read(cell.createEnumeration)
                if cell_enum is not _READ_FAILED:
                    yield from _capture_paragraphs(read, cell_enum, notes)
    record_walk_cap(para_enum, seen, CAPTURE_PARA_LIMIT, "paragraphs", notes)


def touched_paragraphs(cursor: Any) -> Iterator[Any]:
    """Yield every paragraph a paragraph-level write on *cursor* changes, tables included."""
    read = _CountingReader()
    notes: list[str] = []
    span = expand_to_full_paragraphs(cursor)
    yield from _capture_paragraphs(read, span.createEnumeration(), notes)
    # A range enumeration omits an empty last paragraph after a table
    # (SwXParagraphEnumerationImpl::IgnoreLastElement, sw/source/core/unocore/unoobj2.cxx);
    # otherwise this repeats the last paragraph.
    end = span.getText().createTextCursorByRange(span.getEnd())
    yield from _capture_paragraphs(read, end.createEnumeration(), notes)
    if read.failures or notes:
        raise ToolExecutionError("Not every paragraph in the range could be read.")


def _comparable_char_value(name: str, value: Any) -> Any:
    """*value* in a form that compares equal when a run shows the same formatting as its style.

    A ``*ComplexColor`` read never equals another read (``char_value_compares_by_identity``), so
    its colour type, theme slot and stored final RGB (``UnoComplexColor::resolveColor`` ignores
    the theme argument) compare by value instead, and a direct theme colour is captured and
    re-applied with its theme link.
    """
    if char_value_compares_by_identity(name, value):
        return (value.getType(), value.getThemeColorType(), value.resolveColor(None))
    return value


def _direct_char_names(ranges: Iterable[Any], names: Sequence[str]) -> frozenset[str]:
    """The *names* set directly on any of *ranges*."""
    return frozenset(
        name
        for rng in ranges
        for name, state in zip(names, rng.getPropertyStates(tuple(names)))
        if state.value == "DIRECT_VALUE"
    )


def _capture_direct_char_overrides(
    doc: Any,
    cursor: Any,
    style_cache: dict[Any, Any],
    *,
    inherited_names: frozenset[str] | None = None,
) -> tuple[list[tuple[Any, dict[str, Any]]], int, list[str]]:
    """Capture direct character formatting overrides within *cursor*.

    The walk follows one rule: read it; on failure count one and skip; disposal re-raises.
    With *inherited_names*, a direct value that equals the paragraph style's own is captured too,
    unless its name is one of them.

    Cached across calls via *style_cache*, which holds three key shapes:
      - style name -> style UNO object or _READ_FAILED
      - (style name, prop name) -> comparable style value or _READ_FAILED
      - _CHAR_PROPS_KEY -> tuple of writable Char* property names or _READ_FAILED
    """
    read = _CountingReader()
    notes: list[str] = []
    overrides: list[tuple[Any, dict[str, Any]]] = []

    para_styles = read(lambda: doc.getStyleFamilies().getByName("ParagraphStyles"))
    para_enum = read(cursor.createEnumeration)
    if para_styles is _READ_FAILED or para_enum is _READ_FAILED:
        return [], read.failures, notes

    for para in _capture_paragraphs(read, para_enum, notes):
        name = read(para.getPropertyValue, "ParaStyleName")
        if name is _READ_FAILED:
            continue

        if name not in style_cache:
            style_cache[name] = read(para_styles.getByName, name)
        old_style = style_cache[name]
        if old_style is _READ_FAILED:
            continue

        portion_enum = read(para.createEnumeration)
        if portion_enum is _READ_FAILED:
            continue

        portions = 0
        for portion in iter_elements_limited(portion_enum, CAPTURE_PORTION_LIMIT):
            portions += 1
            if read(portion.getPropertyValue, "TextPortionType") != "Text":
                continue

            if _CHAR_PROPS_KEY not in style_cache:
                style_cache[_CHAR_PROPS_KEY] = uno_read(lambda: _style_comparable_char_names(portion, old_style), _READ_FAILED)

            char_names = style_cache[_CHAR_PROPS_KEY]
            if char_names is _READ_FAILED:
                read.fail()
                continue
            if not char_names:
                continue

            restated: frozenset[str] = frozenset()
            if inherited_names is not None:
                # A property the whole paragraph shares is direct on the paragraph and default on its portions.
                direct = read(_direct_char_names, (portion, para), char_names)
                if direct is not _READ_FAILED:
                    restated = direct - inherited_names

            # A portion has up to 88 names, and one batched read costs about a tenth of reading
            # them singly. This walk runs on LibreOffice's main thread, so that time is a UI freeze.
            # getPropertyValues raises as a whole when any one name fails
            # (SwXTextPortion::getPropertyValues, unoport.cxx), so a failed batch is read name by
            # name to keep the readable values.
            values = uno_read(lambda: portion.getPropertyValues(char_names), None)

            props: dict[str, Any] = {}
            for i, prop_name in enumerate(char_names):
                val = read(portion.getPropertyValue, prop_name) if values is None else values[i]
                if val is _READ_FAILED:
                    continue

                cache_key = (name, prop_name)
                if cache_key in style_cache:
                    style_val = style_cache[cache_key]
                else:
                    style_val = read(lambda: _comparable_char_value(prop_name, old_style.getPropertyValue(prop_name)))
                    style_cache[cache_key] = style_val

                if style_val is _READ_FAILED:
                    continue
                comparable_val = read(_comparable_char_value, prop_name, val)
                if comparable_val is _READ_FAILED or (comparable_val == style_val and prop_name not in restated):
                    continue
                props[prop_name] = val

            if props:
                pc = read(cursor_spanning_range, portion)
                if pc is not _READ_FAILED:
                    overrides.append((pc, props))

        record_walk_cap(portion_enum, portions, CAPTURE_PORTION_LIMIT, "text portions", notes)
    return overrides, read.failures, notes


def _has_paragraph_format_redline(para: Any) -> bool:
    portion_enum = para.createEnumeration()
    for portion in iter_elements_limited(portion_enum, CAPTURE_PORTION_LIMIT):
        if (
            portion.getPropertyValue("TextPortionType") == "Redline"
            and portion.getPropertyValue("RedlineType") == "ParagraphFormat"
        ):
            return True
    return False


def _format_reject_drops_paragraph_restore(para: Any) -> bool:
    """Return True if Format redlines covering the paragraph start before ParagraphFormat in the table.

    Reject All works from the end of the redline table; a ``Format`` redline at the paragraph
    start that sits before the ``ParagraphFormat`` one is rejected last, and its ``ResetAttrs``
    drops the direct formatting just restored (``lcl_RejectRedline``,
    ``DocumentRedlineManager.cxx``; ``SwDoc::ResetAttrs``, ``docfmt.cxx``). Redline portions
    at one position come in table order (``lcl_FillRedlineArray``, ``unoportenum.cxx``).
    ``lcl_SetRedlines`` (``DocumentContentOperationsManager.cxx``) makes one Format redline
    per run and paragraph, so a whole-paragraph character change over several runs is several
    Format redlines; they count when together they cover every character of the paragraph.
    A Format redline over only part of the paragraph is harmless.
    """
    leading = False  # a Format redline from the paragraph start, listed before any ParagraphFormat
    covered = True  # every text portion sits inside some Format redline
    open_formats: set[str] = set()
    at_start = True
    has_paragraph_format = False
    for portion in iter_elements_limited(para.createEnumeration(), CAPTURE_PORTION_LIMIT):
        if portion.getPropertyValue("TextPortionType") != "Redline":
            if portion.getString():
                at_start = False
                covered = covered and bool(open_formats)
            continue
        identifier = portion.getPropertyValue("RedlineIdentifier")
        kind = portion.getPropertyValue("RedlineType")
        if not portion.getPropertyValue("IsStart"):
            open_formats.discard(identifier)
        elif kind == "ParagraphFormat":
            has_paragraph_format = True
        elif kind == "Format":
            open_formats.add(identifier)
            leading = leading or (at_start and not has_paragraph_format)
    return has_paragraph_format and leading and covered and not at_start


def flag_stacked_format_redlines(res: dict[str, Any], doc: Any, cursors: list[Any]) -> None:
    """Flag when a whole-paragraph Format redline will be rejected after ParagraphFormat.

    Revert data is not readable through UNO, so a paragraph that had no direct formatting
    is flagged too. Nothing is walked without a ``ParagraphFormat`` redline in the document.
    """
    try:
        if not any(
            rl.getPropertyValue("RedlineType") == "ParagraphFormat"
            for rl in iter_held_redlines(doc.getRedlines())
        ):
            return
        for cursor in cursors:
            for para in _capture_paragraphs(_CountingReader(), expand_to_full_paragraphs(cursor).createEnumeration(), []):
                if _format_reject_drops_paragraph_restore(para):
                    res["style_unreviewed"] = True
                    msg = (
                        "Rejecting all changes may drop direct formatting (indents, alignment, bold or other "
                        "character formatting) from before the tracked changes, because a tracked character "
                        "change covers a whole paragraph that also has a tracked paragraph change."
                    )
                    existing = res.get("warning")
                    res["warning"] = f"{existing} {msg}" if existing else msg
                    return
    except Exception as exc:
        reraise_if_disposed(exc)
        # Do not fail the tool: the style is already applied.
        log.exception("Failed to inspect redlines for stacked Format warning")


def flag_foreign_insertion(res: dict[str, Any], doc: Any) -> None:
    """Warn that the format covered another author's pending insertion, which Reject All now keeps."""
    msg = (
        "Part of this text is another author's pending insertion. LibreOffice records formatting over it "
        "by turning that insertion into a format change, so rejecting all changes keeps the inserted text. "
        "Tell the user."
    )
    existing = res.get("warning")
    res["warning"] = f"{existing} {msg}" if existing else msg
    flag_style_unreviewed(res, doc)


def _paragraph_property_names(para: Any) -> tuple[str, ...]:
    """Writable paragraph-level property names (all paragraphs share one property map)."""
    return tuple(
        p.Name for p in para.getPropertySetInfo().getProperties()
        if not p.Attributes & PROPERTY_READONLY and not is_text_property(p.Name)
    )


def _revert_value(name: str, value: Any) -> Any:
    if name in _MARGIN_UNIT_PROPERTIES:
        # SvxTextLeftMarginItem::PutValue (frmitems.cxx) accepts only the exact Pair type.
        return uno_any("com.sun.star.beans.Pair<double,short>", value)
    return typed_property_value(name, value)


def unrestorable_note(names: Iterable[str]) -> str:
    return "Rejecting the paragraph change will not restore these hand-set properties: %s." % ", ".join(sorted(names))


def paragraph_revert_states(capture_cursor: Any, style_name: str | None = None) -> tuple[list[_ParagraphRevert], bool]:
    """Capture each touched paragraph's pre-change formatting for a ParagraphFormat redline.

    Pass *style_name* to skip paragraphs already in that style without direct properties,
    or ``None`` to capture every touched paragraph.
    """
    read = _CountingReader()
    notes: list[str] = []
    para_enum = capture_cursor.createEnumeration()
    states: list[_ParagraphRevert] = []
    names: tuple[str, ...] = ()
    for para in _capture_paragraphs(read, para_enum, notes):
        if not names:
            names = _paragraph_property_names(para)
        old_style = para.getPropertyValue("ParaStyleName")
        direct = {n for n, s in zip(names, para.getPropertyStates(names)) if s.value == "DIRECT_VALUE"}
        # Void: e.g. a margin set in character units has a value only under its *Unit name.
        captured = [(n, v) for n in REVERT_PARA_PROPERTIES if n in direct and (v := para.getPropertyValue(n)) is not None]
        unrestorable = tuple(
            n for n in sorted(direct.difference(REVERT_PARA_PROPERTIES, _UNREPORTED_PARA_PROPERTIES))
            if para.getPropertyValue(n) not in (None, "")
        )
        if style_name is not None and old_style == style_name and not captured and not unrestorable:
            continue
        # ParaStyleName must stay first (unknown names stop makeRedline's loop; empty falls back to default).
        props: list[Any] = [create_property_value("ParaStyleName", old_style)]
        props.extend(create_property_value(n, _revert_value(n, v)) for n, v in captured)
        if para.getPropertyValue("NumberingStyleName"):
            # Reject runs DelNumRules (DocumentRedlineManager.cxx lcl_RejectRedline); without
            # NumberingRules, hand-numbered paragraphs lose their number.
            props.append(create_property_value("NumberingRules", para.getPropertyValue("NumberingRules")))
        # NumberingRules reads as direct for every paragraph in a list, headings included
        # (the Outline list). Reject runs DelNumRules, which drops level, restart and the
        # numbered flag.
        numbered = bool(para.getPropertyValue("ListLabelString")) or (
            "NumberingRules" in direct
        )
        states.append(_ParagraphRevert(
            cursor=cursor_spanning_range(para),
            properties=tuple(props),
            recorded=_has_paragraph_format_redline(para),
            numbered=numbered,
            unrestorable=unrestorable,
        ))
    return states, bool(read.failures or notes)


def record_paragraph_formats(states: list[_ParagraphRevert], author: str) -> tuple[int, int, set[str]]:
    """Record one ParagraphFormat redline per changed paragraph, returning ``(recorded, failed, unrestorable)``.

    An existing ``ParagraphFormat`` redline is kept as the only one because it holds the state
    before both changes, and Reject All would end on the later redline's state.
    """
    recorded = 0
    failed = 0
    unrestorable: set[str] = set()
    for state in states:
        if state.recorded:
            recorded += 1
            continue
        if state.cursor.isCollapsed():  # AppendRedline refuses empty ranges.
            continue
        try:
            state.cursor.makeRedline(
                "ParagraphFormat",
                (
                    # Explicit RedlineAuthor: makeRedline otherwise uses nAuthor=0
                    # (SwUnoCursorHelper::makeRedline, unocrsrhelper.cxx:1261).
                    create_property_value("RedlineAuthor", author),
                    create_property_value(
                        "RedlineRevertProperties",
                        # Inner sequence must be typed as []PropertyValue.
                        uno_any("[]com.sun.star.beans.PropertyValue", state.properties),
                    ),
                ),
            )
            recorded += 1
            unrestorable.update(state.unrestorable)
        except Exception as exc:
            reraise_if_disposed(exc)
            # Do not fail the tool: the style is already applied.
            log.exception("Failed to record ParagraphFormat redline")
            failed += 1
    return recorded, failed, unrestorable


def apply_paragraph_style_preserving_direct_char(
    doc: Any,
    cursor: Any,
    style_name: str,
    clear_direct: Literal["none", "style_props", "all"] = "none",
    style_cache: dict[Any, Any] | None = None,
    *,
    author: str | None = None,
    inherited_names: frozenset[str] | None = None,
) -> ParagraphStyleApplyReport:
    """Set *cursor*'s ParaStyleName to *style_name*, deciding what happens to direct formatting.

    Setting ParaStyleName to a DIFFERENT style resets hand-set Char* properties to that style's
    defaults — across the WHOLE paragraph, even for a sub-range cursor — which is what the capture
    below exists to undo. Re-applying the style a paragraph already has does not reset Char*
    (LibreOffice 26.2). It *does* drop the paragraph's direct Para* (margins, alignment, first-line
    indent) — so re-applying Standard does not keep a hand-set quote indent. Clearing a Char*
    override is never a side effect to rely on; see reset_properties_to_default.
    Overrides are detected by VALUE (Char* differs from the paragraph's current style default).
    A direct override whose value equals that default is left out, so the new style's value shows,
    unless *inherited_names* is given. The HTML import gives it: there a direct value is one the
    content asked for, such as ``font-size:12pt`` in a title, on a paragraph that is ``Text body``
    of 12 pt for a moment. The names are those the import may have copied from the paragraph beside
    the new one, which are left out as before.

    Recording is off during the write. With *author* set, each changed paragraph gets a
    ``ParagraphFormat`` redline via ``SwUnoCursorHelper::makeRedline`` whose Reject restores
    its style, direct paragraph formatting and numbering style.

    *clear_direct* decides what happens to those captured overrides. The helper default is
    ``"none"`` so HTML import / style-restore callers keep inline fonts; ``apply_style``
    defaults to ``"style_props"`` so a house-font update is visible without a retry:
      ``"style_props"`` restores everything except STYLE_GOVERNED_CHAR_PROPERTIES and clears
      CLEARABLE_PARA_PROPERTIES, so font/size/indent obey the style and bold/italic/colour survive;
      ``"none"`` restores all captured Char* — keeps a hand-set font (the style can look like a
      no-op). Does not restore Para*; LibreOffice already dropped those when ParaStyleName was set;
      ``"all"`` restores nothing and clears the paragraph properties too (Ctrl+M semantics).

    A result with a ``warning`` and ``capture_incomplete=True`` means later runs were not read
    back, so the override dict may be short. A warning without ``capture_incomplete`` means
    some captured overrides could not be re-applied; the style still applied.

    Returns a report dict so callers can tell the agent what actually happened.
    """
    restore_failures = 0
    if style_cache is None:
        style_cache = {}

    capture_cursor = expand_to_full_paragraphs(cursor)
    overrides, capture_failures, walk_notes = _capture_direct_char_overrides(
        doc, capture_cursor, style_cache, inherited_names=inherited_names
    )
    found = _summarize_char_overrides(overrides)
    states, revert_incomplete = paragraph_revert_states(capture_cursor, style_name) if author is not None else ([], False)
    report: ParagraphStyleApplyReport = {
        "direct_formatting": "preserved" if clear_direct == "none" else "cleared",
        "clear_direct": clear_direct,
    }
    # Recording is off for the write: LibreOffice would record the Char* restore as Format
    # redlines whose Reject keeps the new style, or, on a paragraph the edit just inserted
    # (HTML import data-lo-style), keeps the inserted text.
    with record_changes(doc, False):
        try:
            cursor.setPropertyValue("ParaStyleName", style_name)
        except Exception as exc:
            reraise_if_disposed(exc)
            raise

        skip = STYLE_GOVERNED_CHAR_PROPERTIES if clear_direct == "style_props" else ()
        if clear_direct != "all":
            for pc, props in overrides:
                # Apply in capture order. SfxItemPropertyMap::getProperties (svl/source/items/itemprop.cxx) lists
                # names sorted, so each Char*Border is written before its Char*BorderComplexColor.
                # SvxBoxItem::PutValue (editeng/source/items/frmitems.cxx) builds a new border line when
                # Char*Border is written, which drops a theme colour already set on the old line.
                for name, val in props.items():
                    if name in skip:
                        continue
                    try:
                        pc.setPropertyValue(name, val)
                    except Exception as exc:
                        reraise_if_disposed(exc)
                        restore_failures += 1

        if clear_direct == "none":
            if found:
                report["preserved_char_overrides"] = found
        else:
            removed = {k: v for k, v in found.items() if clear_direct == "all" or k in skip}
            if removed:
                report["removed_char_overrides"] = removed
            char_targets = (
                STYLE_GOVERNED_CHAR_PROPERTIES if clear_direct == "style_props"
                else sorted({n for _pc, props in overrides for n in props})
            )
            report["cleared_char_properties"] = reset_properties_to_default(capture_cursor, char_targets)
            report["cleared_paragraph_properties"] = reset_properties_to_default(capture_cursor, CLEARABLE_PARA_PROPERTIES)

        if author is not None:
            recorded, failed, unrestorable = record_paragraph_formats(states, author)
            report["tracked"] = recorded > 0
            unreviewed_notes: list[str] = []
            if report.get("removed_char_overrides") or (clear_direct == "all" and bool(overrides)):
                unreviewed_notes.append(
                    "The cleared direct font or character formatting is not a tracked change and cannot be rejected."
                )
            # Rejecting a ParagraphFormat redline resets the list attributes and runs DelNumRules
            # (lcl_RejectRedline, DocumentRedlineManager.cxx), so a list item comes back at the top
            # level. The redline is still recorded: LibreOffice records nothing for a style change
            # (SwDoc::SetTextFormatColl, docfmt.cxx, only under AutoFormat), so it is the user's only
            # way to reject the new style. style_format_text skips such paragraphs instead.
            if any(state.numbered for state in states):
                unreviewed_notes.append("Rejecting the style change may not restore list levels or numbers.")
            if unrestorable:
                unreviewed_notes.append(unrestorable_note(unrestorable))
            # Empty paragraphs are not flagged when at least one paragraph was recorded,
            # because LibreOffice records nothing for them either.
            if failed or revert_incomplete or (states and recorded == 0):
                unreviewed_notes.append(
                    "Some paragraphs (for example empty ones) were restyled without a tracked change."
                )
            if unreviewed_notes:
                report["style_unreviewed"] = True
                walk_notes.extend(unreviewed_notes)

    if capture_failures > 0:
        walk_notes.append("Some direct formatting overrides could not be read; the capture may be incomplete.")
    if restore_failures > 0:
        walk_notes.append("Some direct formatting overrides could not be re-applied.")
    if walk_notes:
        report["warning"] = " ".join(walk_notes)
    if capture_failures > 0:
        report["capture_incomplete"] = True
    return report


# Properties of a text run; every other property of a text range belongs to its paragraph.
_TEXT_PROPERTY_PREFIXES = ("Char", "HyperLink", "Ruby", "Visited", "Unvisited")


def is_text_property(name: str) -> bool:
    return name.startswith(_TEXT_PROPERTY_PREFIXES)
