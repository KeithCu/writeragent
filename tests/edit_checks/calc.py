# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc application adapter, basic workbook, and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import copy
import math
import random
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import uno
from com.sun.star.sheet.FormulaResult import ERROR as FORMULA_RESULT_ERROR

# FormulaResult.VALUE (offapi/com/sun/star/sheet/FormulaResult.idl:31).
FORMULA_RESULT_VALUE = 1

from plugin.calc.address_utils import (
    MAX_COL,
    MAX_ROW,
    column_to_index,
    format_address,
    format_range,
    format_range_address,
    index_to_column,
    parse_address,
    parse_range_string,
    quote_sheet_name,
    split_sheet_prefix,
)
from plugin.calc.calc_utils import query_interface
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, App, Call
from tests.edit_checks.saved_files import check_saved_file, new_file_problems
from tests.testing_utils import reset_native_doc
from tests.writer.doc_builders import reloaded_as
from tests.writer.roundtrip import (
    ACCENT1_RGB,
    ACCENT2_RGB,
    THEME_ACCENT1,
    THEME_ACCENT2,
    THEME_DARK1,
    complex_color_theme,
    differences as roundtrip_differences,
)

CalcSnap = dict[str, Any]

_VOLATILE_RE = re.compile(r"\b(NOW|TODAY|RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.IGNORECASE)
_CELL_FLAGS = 1 | 2 | 4 | 16  # VALUE | DATETIME | STRING | FORMULA
_FORMULA_FLAG = 16
_FORMATTED_FLAG = 512  # text cells with formatting, a link or a line break of their own
_USED_COL_CAP = 255
_USED_ROW_CAP = 1999
_LOOK_PROPS = (
    "CellStyle",
    "CharFontName",
    "CharHeight",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "CellBackColor",
    "IsCellBackgroundTransparent",
    "HoriJustify",
    "VertJustify",
    "IsTextWrapped",
)
_LOOK_BATCH = (
    *_LOOK_PROPS,
    "CharComplexColor",
    "CellBackgroundComplexColor",
    "TableBorder2",
    "CellProtection",
    "NumberFormat",
)
_RUN_PROPS = ("CharWeight", "CharPosture", "CharColor", "CharHeight", "CharFontName", "CharUnderline", "CharStrikeout")
# Sheet-qualified or bare A1 refs, including a whole A1:B2 range as one token.
# Look-behind keeps a name such as Assumptions2 or Größe2 from matching the address inside it,
# and keeps Q1 inside a quoted sheet name such as 'Q1 data' from matching as a cell.
_SHEET_PREFIX_RE = r"\$?(?:'(?:[^']|'')+'|[^\W\d]\w*)\s*[.!]"
_A1_REF_RE = r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]{0,6}"
_COL_ONLY_RE = r"\$?[A-Za-z]{1,3}"
_ROW_ONLY_RE = r"\$?[1-9][0-9]{0,6}"
_AXIS_REF_RE = rf"(?:{_COL_ONLY_RE}:{_COL_ONLY_RE}|{_ROW_ONLY_RE}:{_ROW_ONLY_RE})"
_FORMULA_REF_RE = re.compile(
    rf"(?<![\w.'])(?P<ref>(?:{_SHEET_PREFIX_RE})?(?:{_AXIS_REF_RE}|{_A1_REF_RE}(?::(?:{_SHEET_PREFIX_RE})?{_A1_REF_RE})?))"
    r"(?![A-Za-z0-9_$(])"
)
_ONE_REF_RE = re.compile(
    rf"^(?P<prefix>{_SHEET_PREFIX_RE})?"
    r"(?P<acol>\$?)(?P<col>[A-Za-z]{1,3})(?P<arow>\$?)(?P<row>[1-9][0-9]{0,6})$"
)
_AXIS_REF_PARSE_RE = re.compile(
    rf"^(?P<prefix>{_SHEET_PREFIX_RE})?"
    r"(?:(?P<acol>\$?)(?P<col>[A-Za-z]{1,3}):(?P<acol2>\$?)(?P<col2>[A-Za-z]{1,3})"
    r"|(?P<arow>\$?)(?P<row>[1-9][0-9]{0,6}):(?P<arow2>\$?)(?P<row2>[1-9][0-9]{0,6}))$"
)
# Look-behind stops a match inside a longer name; look-ahead skips dotted function names such as ERROR.TYPE(.
_SHEET_DOT_RE = re.compile(
    r"(?<![\w.$])(\$?)('(?:[^']|'')+'|[^\W\d]\w*)\.(?![\w.]*\()"
)
_REF_ERROR = 524  # formula error code for #REF!, seen live after delete_column
_DATE_SERIAL_2026_03_01 = 46082.0  # LibreOffice epoch 1899-12-30
# OOXML import numbers conditional styles per load (sc/source/filter/oox/stylesbuffer.cxx:3309).
_XLSX_CF_STYLE_RE = re.compile(r"^(?:Ext)?ConditionalStyle_\d+$")
_XLSX_COL_WIDTH_TOLERANCE = 2
_XLSX_RICH_ROW_SHAPE_Y_TOL = 500
# OOXML pivot export writes a display prefix on DATA fields without a custom layout name
# (sc/source/filter/excel/xepivotxml.cxx:1397, sc/source/core/data/dputil.cxx:380-389).
_XLSX_PIVOT_FUNC_PREFIXES: dict[str, str] = {
    "SUM": "Sum - ",
    "AVERAGE": "Average - ",
    "COUNT": "Count - ",
    "COUNTNUMS": "Count - ",
    "MAX": "Max - ",
    "MIN": "Min - ",
    "PRODUCT": "Product - ",
    "STDEV": "StDev - ",
    "STDEVP": "StDev - ",
    "VAR": "Var - ",
    "VARP": "Var - ",
    "MEDIAN": "Median - ",
}


@dataclass(frozen=True)
class Allowed:
    """What one Calc edit may change in a snapshot."""

    cells: frozenset[tuple[str, str]] = frozenset()
    content: frozenset[tuple[str, str]] = frozenset()
    look: frozenset[tuple[str, str]] = frozenset()
    col_widths: frozenset[tuple[str, int]] = frozenset()
    row_heights: frozenset[tuple[str, int]] = frozenset()
    formula_results: bool = False
    names: frozenset[tuple[str, str]] = frozenset()
    name_renamed: tuple[str, str, str] | None = None  # scope, old_name, new_name
    comments: frozenset[tuple[str, str]] = frozenset()
    merges: frozenset[tuple[str, str]] = frozenset()
    validation: frozenset[tuple[str, str]] = frozenset()
    conditional: frozenset[tuple[str, str]] = frozenset()
    pivots: frozenset[tuple[str, str]] = frozenset()
    filter_rows: tuple[str, int, int] | None = None  # sheet, first and last 0-based data row
    sort_rows: tuple[str, int, int, int, int] | None = None  # sheet, start_col, first_row, end_col, last_row
    database_filters: frozenset[str] = frozenset()
    insert_row: tuple[str, int] | None = None
    delete_row: tuple[str, int] | None = None
    insert_col: tuple[str, int] | None = None
    delete_col: tuple[str, int] | None = None
    sheet_created: str | None = None
    sheet_copied: tuple[str, str] | None = None
    sheet_renamed: tuple[str, str] | None = None
    sheet_moved: tuple[str, int] | None = None
    sheet_deleted: str | None = None
    sheet_visible: frozenset[str] = frozenset()
    sheet_protected: frozenset[str] = frozenset()
    active_sheet: bool = False


NO_CHANGE = Allowed()


def _enum_value(item: Any) -> Any:
    """UNO enums compare by ``.value``; ints and strings pass through."""
    if isinstance(item, (str, int, float, bool)) or item is None:
        return item
    return item.value


def _sheet_name_of(doc: Any, index: int) -> str:
    return str(doc.getSheets().getByIndex(int(index)).getName())


def _addr_tuple(addr: Any, doc: Any) -> tuple[str, int, int, int, int]:
    return (
        _sheet_name_of(doc, int(addr.Sheet)),
        int(addr.StartColumn),
        int(addr.StartRow),
        int(addr.EndColumn),
        int(addr.EndRow),
    )


def _range_a1(addr: Any) -> str:
    return format_range_address(addr, collapse_single=True)


def _used_address(sheet: Any) -> Any:
    cursor = sheet.createCursor()
    cursor.gotoStartOfUsedArea(False)
    cursor.gotoEndOfUsedArea(True)
    addr = cursor.getRangeAddress()
    # The snapshot reads only this used area, so a merge, bold text or validation
    # on blank cells beyond it is not seen.
    # A cut used area would make two different sheets compare equal, so refuse it.
    if int(addr.EndColumn) > _USED_COL_CAP or int(addr.EndRow) > _USED_ROW_CAP:
        raise RuntimeError(
            f"used area {format_range_address(addr)} exceeds the snapshot cap "
            f"({_USED_COL_CAP + 1} columns, {_USED_ROW_CAP + 1} rows)"
        )
    return addr


def _format_string(doc: Any, key: int, cache: dict[int, str]) -> str:
    if key not in cache:
        cache[key] = str(doc.getNumberFormats().getByKey(key).getPropertyValue("FormatString"))
    return cache[key]


def _border_tuple(border: Any) -> tuple[Any, ...]:
    sides = (border.TopLine, border.BottomLine, border.LeftLine, border.RightLine)
    return tuple((int(side.LineWidth), int(side.Color)) for side in sides)


def _protection_tuple(prot: Any) -> tuple[bool, bool, bool, bool]:
    return (bool(prot.IsLocked), bool(prot.IsFormulaHidden), bool(prot.IsHidden), bool(prot.IsPrintHidden))


def _make_theme_complex_colors(doc: Any, sheet: Any, theme_ids: Sequence[int]) -> dict[int, Any]:
    """Borrow ``XComplexColor`` instances for *theme_ids* from a temporary rectangle on *sheet*."""
    draw_page = sheet.getDrawPage()
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    draw_page.add(rect)
    try:
        out: dict[int, Any] = {}
        for tid in theme_ids:
            rect.setPropertyValue("FillColorTheme", tid)
            out[tid] = rect.getPropertyValue("FillComplexColor")
        return out
    finally:
        draw_page.remove(rect)


def _cell_look(doc: Any, cell: Any, format_cache: dict[int, str]) -> dict[str, Any]:
    vals = dict(zip(_LOOK_BATCH, cell.getPropertyValues(_LOOK_BATCH)))
    look = {name: _enum_value(vals[name]) for name in _LOOK_PROPS}
    if look["CellStyle"] == "":
        look["CellStyle"] = "Default"
    look["CharColorTheme"] = complex_color_theme(vals["CharComplexColor"])
    look["CellBackColorTheme"] = complex_color_theme(vals["CellBackgroundComplexColor"])
    look["borders"] = _border_tuple(vals["TableBorder2"])
    look["protection"] = _protection_tuple(vals["CellProtection"])
    look["number_format"] = _format_string(doc, int(vals["NumberFormat"]), format_cache)
    return look


def _mask_volatile(formula: str, data: Any, shown: str, error: int) -> tuple[Any, str, int]:
    # Text cells also pass through here; "Call NOW (urgent)" must stay comparable.
    if formula.startswith(("=", "{=")) and _VOLATILE_RE.search(formula):
        return None, "", 0
    return data, shown, error


def _array_extent(sheet: Any, col: int, row: int, formula: str) -> str | None:
    if not formula.startswith("{="):
        return None
    # collapseToCurrentArray expands to the whole array block
    # (sc/source/ui/unoobj/cursuno.cxx ScCellCursorObj::collapseToCurrentArray).
    cursor = sheet.createCursorByRange(sheet.getCellByPosition(col, row))
    cursor.collapseToCurrentArray()
    return format_range_address(cursor.getRangeAddress(), collapse_single=True)


def _coords_from_query(found: Any) -> set[tuple[int, int]]:
    coords: set[tuple[int, int]] = set()
    for addr in found.getRangeAddresses():
        for row in range(int(addr.StartRow), int(addr.EndRow) + 1):
            for col in range(int(addr.StartColumn), int(addr.EndColumn) + 1):
                coords.add((col, row))
    return coords


def _content_coords(used_range: Any) -> set[tuple[int, int]]:
    return _coords_from_query(used_range.queryContentCells(_CELL_FLAGS))


def _filter_fields(descriptor: Any) -> list[dict[str, Any]]:
    fd2 = query_interface(descriptor, "com.sun.star.sheet.XSheetFilterDescriptor2")
    fields = []
    for idx, item in enumerate(fd2.getFilterFields2()):
        fields.append({
            "field": int(item.Field),
            "operator": int(item.Operator),
            # Field 0 has no preceding criterion; Calc ignores its connection and .ods reloads OR vs AND.
            "connection": "" if idx == 0 else str(_enum_value(item.Connection)),
            "numeric": bool(item.IsNumeric),
            "value": item.NumericValue if item.IsNumeric else item.StringValue,
        })
    return fields


def _range_filter(cell_range: Any) -> dict[str, Any] | None:
    filterable = query_interface(cell_range, "com.sun.star.sheet.XSheetFilterable")
    descriptor = filterable.createFilterDescriptor(False)
    fields = _filter_fields(descriptor)
    if not fields:
        return None
    return {
        "header": bool(descriptor.getPropertyValue("ContainsHeader")),
        "fields": fields,
    }


def _sheet_filter(sheet: Any, used: Any, *, filtered_rows: list[int]) -> dict[str, Any] | None:
    # A filter lives on the range it was applied to; the used-area descriptor is empty.
    used_range = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
    found = _range_filter(used_range)
    if found is not None or not filtered_rows:
        return found
    for addr in used_range.queryContentCells(_CELL_FLAGS).getRangeAddresses():
        cells = (int(addr.EndColumn) - int(addr.StartColumn) + 1) * (int(addr.EndRow) - int(addr.StartRow) + 1)
        if cells > 200:
            continue
        found = _range_filter(
            sheet.getCellRangeByPosition(addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow)
        )
        if found is not None:
            return found
    return None


def _named_entries(container: Any, scope: str, doc: Any) -> list[dict[str, Any]]:
    entries = []
    for name in container.getElementNames():
        named = container.getByName(name)
        pos = named.getReferencePosition()
        entries.append({
            "scope": scope,
            "name": str(name),
            "content": str(named.getContent()),
            "base": (_sheet_name_of(doc, int(pos.Sheet)), int(pos.Column), int(pos.Row)),
            "flags": int(named.getType()),
        })
    entries.sort(key=lambda item: (item["scope"], item["name"]))
    return entries


def _database_entries(doc: Any) -> list[dict[str, Any]]:
    entries = []
    ranges = doc.DatabaseRanges
    for name in ranges.getElementNames():
        db_range = ranges.getByName(name)
        entries.append({
            "name": str(name),
            "area": _addr_tuple(db_range.getDataArea(), doc),
            "auto_filter": bool(db_range.getPropertyValue("AutoFilter")),
            "fields": _filter_fields(db_range.getFilterDescriptor()),
        })
    entries.sort(key=lambda item: item["name"])
    return entries


def _cell_runs(cell: Any) -> list[tuple[Any, ...]] | None:
    """Return ``(text, weight, posture, link, *look)`` runs of a text cell, or None when it has no look or link of its own."""
    runs: list[tuple[Any, ...]] = []
    cell_look = list(cell.getPropertyValues(_RUN_PROPS))
    styled = False
    p_enum = cell.createEnumeration()
    while enum_has_more(p_enum):
        para = p_enum.nextElement()
        r_enum = para.createEnumeration()
        while enum_has_more(r_enum):
            portion = r_enum.nextElement()
            values = list(portion.getPropertyValues(_RUN_PROPS))
            escapement = int(portion.getPropertyValue("CharEscapement"))
            # A link in a cell is a text field, so its own portion carries the address.
            field = portion.getPropertyValue("TextField")
            is_link = field is not None and field.getPropertySetInfo().hasPropertyByName("URL")
            link = str(field.getPropertyValue("URL")) if is_link else ""
            styled = styled or bool(link or escapement) or values != cell_look
            weight, posture, *look = map(_enum_value, values)
            runs.append((str(portion.getString()), float(weight), str(posture), link, *look, escapement))
    return runs if styled or len(runs) > 1 else None


def _cf_box_corner(ranges: Sequence[str]) -> tuple[int, int]:
    """Smallest column and row over *ranges*: the origin LibreOffice re-anchors a rule to."""
    starts = [parse_range_string(label)[0] for label in ranges]
    return min(col for col, _row in starts), min(row for _col, row in starts)


def _cf_unique_cell(covers: Sequence[set[tuple[int, int]]], index: int) -> tuple[int, int] | None:
    """A cell that *covers[index]* holds and no other format does, or None."""
    others: set[tuple[int, int]] = set()
    for other_idx, cells in enumerate(covers):
        if other_idx != index:
            others |= cells
    unique = covers[index] - others
    return min(unique) if unique else None


def _reanchor_cf_formula(formula: str, sheet: str, src: tuple[int, int], corner: tuple[int, int]) -> str:
    """Rewrite *formula* as if it were measured from *corner* instead of *src*.

    ``sheet.ConditionalFormats`` returns Formula1/Formula2 relative to the
    rule's source cell (``sc/source/ui/unoobj/condformatuno.cxx:774-776``).
    ``ScConditionalFormat::DeleteArea`` (``sc/source/core/data/conditio.cxx:2142``)
    can leave that source outside the remaining ranges, and the next insert
    or delete re-anchors to the box corner first
    (``ScConditionEntry::UpdateReference``, ``conditio.cxx:521``).
    """
    dcol = corner[0] - src[0]
    drow = corner[1] - src[1]
    if dcol == 0 and drow == 0:
        return formula
    return _rewrite_formula(
        formula, sheet, sheet, lambda col, row: (col + dcol, row + drow), relative_to_origin=True, loose=True
    )


def _conditional_entries(doc: Any, sheet: Any) -> list[dict[str, Any]]:
    # sheet.ConditionalFormats sees color scales and data bars; the range ConditionalFormat property does not.
    formats = sheet.ConditionalFormats.getConditionalFormats()
    cell_styles = doc.getStyleFamilies().getByName("CellStyles") if formats else None
    sheet_name = str(sheet.getName())
    parsed: list[tuple[Any, list[str]]] = []
    covers: list[set[tuple[int, int]]] = []
    for fmt in formats:
        ranges = []
        for addr in fmt.getPropertyValue("Range").getRangeAddresses():
            # Rules are compared cell by cell, and a rule on whole columns covers a million rows each.
            if addr.StartColumn > _USED_COL_CAP or addr.StartRow > _USED_ROW_CAP:
                raise RuntimeError(f"conditional format on {format_range_address(addr)} starts beyond the snapshot cap")
            addr.EndColumn = min(addr.EndColumn, _USED_COL_CAP)
            addr.EndRow = min(addr.EndRow, _USED_ROW_CAP)
            ranges.append(_range_a1(addr))
        parsed.append((fmt, ranges))
        covers.append({parse_address(addr) for addr in merged_addrs(ranges)} if ranges else set())
    out = []
    for fmt_idx, (fmt, ranges) in enumerate(parsed):
        rules = []
        corner = _cf_box_corner(ranges) if ranges else (0, 0)
        unique = _cf_unique_cell(covers, fmt_idx)
        # A rule with no cell of its own keeps its raw text; a hole at its top
        # then shows as a difference. ConditionalFormatLocal lists only classic
        # entries, in order (sc/source/ui/unoobj/fmtuno.cxx:163-182), and only
        # the first format of a cell (cellsuno.cxx:2406-2412, rIndex[0]). After
        # Undo a cell's property can answer for another rule or for none. The
        # Local property prints formulas the way the sheet-level entries do
        # (cellsuno.cxx:2401-2405; condformatuno.cxx:774-776, GRAM_DEFAULT).
        classic = (
            sheet.getCellByPosition(*unique).getPropertyValue("ConditionalFormatLocal")
            if unique is not None
            else None
        )
        own = [
            str(fmt.getByIndex(i).getPropertyValue("Formula1") or "")
            for i in range(fmt.getCount())
            if int(fmt.getByIndex(i).getType()) == 0
        ]
        if classic is not None and [
            str(classic.getByIndex(i).getFormula1() or "") for i in range(classic.getCount())
        ] != own:
            classic = None
        classic_idx = 0
        for idx in range(fmt.getCount()):
            entry = fmt.getByIndex(idx)
            # sheet.ConditionalFormats entries are ConditionFormatEntry services, not TableConditionalEntry.
            rule: dict[str, Any] = {"type": int(entry.getType())}
            if rule["type"] == 0:
                rule["operator"] = int(entry.getPropertyValue("Operator"))
                formula1 = str(entry.getPropertyValue("Formula1") or "")
                formula2 = str(entry.getPropertyValue("Formula2") or "")
                if classic is not None:
                    src_pos = classic.getByIndex(classic_idx).getSourcePosition()
                    src = (int(src_pos.Column), int(src_pos.Row))
                    formula1 = _reanchor_cf_formula(formula1, sheet_name, src, corner)
                    formula2 = _reanchor_cf_formula(formula2, sheet_name, src, corner)
                classic_idx += 1
                rule["formula1"] = formula1
                rule["formula2"] = formula2
                style_name = str(entry.getPropertyValue("StyleName") or "")
                rule["style"] = style_name
                if style_name and cell_styles is not None and cell_styles.hasByName(style_name):
                    st = cell_styles.getByName(style_name)
                    rule["style_look"] = {
                        "CharWeight": float(st.getPropertyValue("CharWeight")),
                        "CharColor": int(st.getPropertyValue("CharColor")),
                        "CharColorTheme": complex_color_theme(st.getPropertyValue("CharComplexColor")),
                        "CellBackColor": int(st.getPropertyValue("CellBackColor")),
                        "CellBackColorTheme": complex_color_theme(st.getPropertyValue("CellBackgroundComplexColor")),
                        "IsCellBackgroundTransparent": bool(st.getPropertyValue("IsCellBackgroundTransparent")),
                    }
            elif rule["type"] == 1:
                rule["entries"] = [
                    {"color": int(item.getColor()), "formula": str(item.getFormula()), "type": int(item.getType())}
                    for item in entry.getPropertyValue("ColorScaleEntries")
                ]
            elif rule["type"] == 2:
                rule["color"] = int(entry.getPropertyValue("Color"))
                rule["use_gradient"] = bool(entry.getPropertyValue("UseGradient"))
                rule["show_value"] = bool(entry.getPropertyValue("ShowValue"))
                rule["entries"] = [
                    {"formula": str(item.getFormula()), "type": int(item.getType())}
                    for item in entry.getPropertyValue("DataBarEntries")
                ]
            rules.append(rule)
        out.append({"ranges": ranges, "rules": rules})
    return out


def _comment_text(sheet: Any, col: int, row: int, ann: Any, *, materialize: bool) -> str:
    text = str(ann.getString() or "")
    if text:
        return text
    cell_ann = sheet.getCellByPosition(col, row).getAnnotation()
    text = str(cell_ann.getString() or "")
    if text or not materialize:
        return text
    # .xlsx notes stay empty until the caption shape is materialised (notesuno.cxx GetOrCreateCaption).
    # --files snapshots with materialize_comments so a comment's text is not empty until the first save.
    shape = cell_ann.getAnnotationShape()
    return str(shape.getString() or "") if shape is not None else ""


def _shape_anchor(shape: Any) -> tuple[int, int, int, int] | None:
    anchor = shape.getPropertyValue("Anchor")
    addr = anchor.getRangeAddress()
    if int(addr.EndColumn) - int(addr.StartColumn) > 1000:
        return None
    return (int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow))


def _pivot_fields(table: Any) -> list[dict[str, Any]]:
    fields = table.getDataPilotFields()
    out = []
    for idx in range(fields.getCount()):
        field = fields.getByIndex(idx)
        out.append({
            "name": str(field.getName()),
            "orientation": str(_enum_value(field.getPropertyValue("Orientation"))),
            "function": str(_enum_value(field.getPropertyValue("Function"))),
        })
    return out


def _hidden_axis_gaps(sheet: Any, axis: str) -> list[int]:
    """Row or column indexes omitted by queryVisibleCells (manual hide or filter)."""
    # queryVisibleCells() omits rows hidden by either a filter or manual hide
    # (sc/source/ui/unoobj/cellsuno.cxx ScCellRangesBase::queryVisibleCells).
    end = 1048575 if axis == "Row" else 16383
    start_attr = "Start" + axis
    end_attr = "End" + axis
    spans = sorted({
        (int(getattr(addr, start_attr)), int(getattr(addr, end_attr)))
        for addr in sheet.queryVisibleCells().getRangeAddresses()
    })
    hidden: list[int] = []
    nxt = 0
    for span_start, span_end in spans:
        hidden.extend(range(nxt, span_start))
        nxt = max(nxt, span_end + 1)
    hidden.extend(range(nxt, end + 1))
    return hidden


def _scan_rows(sheet: Any, used_end: int) -> tuple[list[Any], list[int], list[int]]:
    rows = sheet.getRows()
    hidden = _hidden_axis_gaps(sheet, "Row")
    # Check IsFiltered only on hidden rows inside the used area; unused rows can number in the millions.
    filtered = [idx for idx in hidden if idx <= used_end and bool(rows.getByIndex(idx).IsFiltered)]
    heights: list[Any] = []
    for idx in range(used_end + 1):
        item = rows.getByIndex(idx)
        heights.append((idx, None if bool(item.OptimalHeight) else int(item.Height)))
    return heights, hidden, filtered


def _scan_cols(sheet: Any, used_end: int) -> tuple[list[tuple[int, int]], list[int], int]:
    cols = sheet.getColumns()
    hidden = _hidden_axis_gaps(sheet, "Column")
    hidden_set = set(hidden)
    default_width = int(cols.getByIndex(min(used_end + 8, 64)).Width)
    widths = [
        (idx, width)
        for idx in range(used_end + 1)
        if (width := int(cols.getByIndex(idx).Width)) != default_width or idx in hidden_set
    ]
    return widths, hidden, default_width


def _validation_entry(cell: Any, col: int, row: int) -> dict[str, Any] | None:
    validation_obj = cell.getPropertyValue("Validation")
    vtype = validation_obj.getPropertyValue("Type")
    if str(_enum_value(vtype)) == "ANY":
        return None
    return {
        "cell": format_address(col, row),
        "type": str(_enum_value(vtype)),
        "formula1": str(validation_obj.getFormula1()),
        "formula2": str(validation_obj.getFormula2()),
        "operator": str(_enum_value(validation_obj.getOperator())),
    }


def _sheet_snapshot(doc: Any, sheet: Any, format_cache: dict[int, str], *, materialize_comments: bool) -> dict[str, Any]:
    used = _used_address(sheet)
    used_range = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
    formulas = used_range.getFormulaArray()
    data = used_range.getDataArray()
    content = _content_coords(used_range)
    error_cells = _coords_from_query(used_range.queryFormulaCells(FORMULA_RESULT_ERROR))
    formula_cells = _coords_from_query(used_range.queryContentCells(_FORMULA_FLAG))
    formatted_cells = _coords_from_query(used_range.queryContentCells(_FORMATTED_FLAG))

    look_by_cell: dict[tuple[int, int], dict[str, Any]] = {}
    validation: list[dict[str, Any]] = []
    groups = used_range.getUniqueCellFormatRanges()
    # An edit near the used-area edge can format a nearby cell, so the default look is read far outside that area.
    default_look = _cell_look(
        doc,
        sheet.getCellByPosition(
            min(int(used.EndColumn) + 50, MAX_COL),
            min(int(used.EndRow) + 500, MAX_ROW),
        ),
        format_cache,
    )
    for group_idx in range(groups.getCount()):
        group = groups.getByIndex(group_idx)
        if group.getCount() == 0:
            continue
        representative = group.getByIndex(0).getCellByPosition(0, 0)
        look = _cell_look(doc, representative, format_cache)
        # Unique format ranges split on validation, so one representative covers empty input cells too.
        proto = _validation_entry(representative, 0, 0)
        ranged: list[tuple[int, int]] = []
        for addr in group.getRangeAddresses():
            for row in range(int(addr.StartRow), min(int(addr.EndRow), int(used.EndRow)) + 1):
                for col in range(int(addr.StartColumn), min(int(addr.EndColumn), int(used.EndColumn)) + 1):
                    ranged.append((col, row))
        if look != default_look:
            for col, row in ranged:
                look_by_cell[(col, row)] = look
        if proto is not None:
            for col, row in ranged:
                validation.append({**proto, "cell": format_address(col, row)})
    validation.sort(key=lambda item: item["cell"])

    cells: dict[str, Any] = {}
    for row_off, formula_row in enumerate(formulas):
        row = int(used.StartRow) + row_off
        for col_off, formula in enumerate(formula_row):
            col = int(used.StartColumn) + col_off
            look = look_by_cell.get((col, row), default_look)
            if (col, row) not in content and look == default_look:
                continue
            formula_text = str(formula)
            raw_data = data[row_off][col_off]
            if (
                (col, row) not in error_cells
                and look["number_format"] == "General"
                and isinstance(raw_data, float)
                and not formula_text.startswith("=")
                and raw_data.is_integer()
                and abs(raw_data) < 1e9
                and formula_text == str(int(raw_data))
            ):
                cells[format_address(col, row)] = {
                    "formula": formula_text,
                    "data": raw_data,
                    "type": "VALUE",
                    "error": 0,
                    "shown": formula_text,
                    "array": None,
                    "look": look,
                }
                continue
            is_formula = (col, row) in formula_cells
            if isinstance(raw_data, str) and not is_formula and look["number_format"] == "General":
                shown = raw_data
            else:
                shown = str(sheet.getCellByPosition(col, row).getString())
            error = int(sheet.getCellByPosition(col, row).getError()) if (col, row) in error_cells else 0
            cell_type = "FORMULA" if is_formula else "VALUE" if isinstance(raw_data, float) else "TEXT" if raw_data else "EMPTY"
            raw_data, shown, error = _mask_volatile(formula_text, raw_data, shown, error)
            entry_cell: dict[str, Any] = {
                "formula": formula_text,
                "data": raw_data,
                "type": cell_type,
                "error": error,
                "shown": shown,
                "array": _array_extent(sheet, col, row, formula_text) if formula_text.startswith("{") else None,
                "look": look,
            }
            if (col, row) in formatted_cells:
                runs = _cell_runs(sheet.getCellByPosition(col, row))
                if runs is not None:
                    entry_cell["runs"] = runs
            cells[format_address(col, row)] = entry_cell

    merges: list[str] = []
    seen_merges: set[str] = set()
    # ScCellRangeObj::getIsMerged (sc/source/ui/unoobj/cellsuno.cxx:5048) checks HasAttrFlags::Merged
    # across the whole range in one call, skipping unmerged sheets and sub-ranges completely.
    if bool(used_range.getIsMerged()):
        merge_coords: set[tuple[int, int]] = set()
        for group_idx in range(groups.getCount()):
            group = groups.getByIndex(group_idx)
            for sub_idx in range(group.getCount()):
                sub = group.getByIndex(sub_idx)
                if not bool(sub.getIsMerged()):
                    continue
                addr = sub.getRangeAddress()
                for row in range(int(addr.StartRow), min(int(addr.EndRow), int(used.EndRow)) + 1):
                    for col in range(int(addr.StartColumn), min(int(addr.EndColumn), int(used.EndColumn)) + 1):
                        merge_coords.add((col, row))
        for col, row in sorted(merge_coords):
            cell = sheet.getCellByPosition(col, row)
            if not bool(cell.IsMerged):
                continue
            cursor = sheet.createCursorByRange(cell)
            cursor.collapseToMergedArea()
            merged = cursor.getRangeAddress()
            if int(merged.StartColumn) != int(merged.EndColumn) or int(merged.StartRow) != int(merged.EndRow):
                label = format_range_address(merged)
                if label not in seen_merges:
                    seen_merges.add(label)
                    merges.append(label)

    comments = []
    annotations = sheet.getAnnotations()
    for idx in range(annotations.getCount()):
        ann = annotations.getByIndex(idx)
        pos = ann.getPosition()
        comments.append({
            "cell": format_address(int(pos.Column), int(pos.Row)),
            "author": str(ann.getAuthor()),
            "text": _comment_text(sheet, int(pos.Column), int(pos.Row), ann, materialize=materialize_comments),
        })
    comments.sort(key=lambda item: item["cell"])

    shapes = []
    page = sheet.getDrawPage()
    for idx in range(page.getCount()):
        shape = page.getByIndex(idx)
        shape_type = str(shape.getShapeType())
        # Comment captions live on the draw page; comments are snapshotted separately.
        if "Annotation" in shape_type or shape_type.endswith("CaptionShape") or shape_type.endswith("NoteShape"):
            continue
        pos, size = shape.getPosition(), shape.getSize()
        shapes.append({
            "type": shape_type,
            "name": str(shape.getName()),
            "place": (int(pos.X), int(pos.Y)),
            "size": (int(size.Width), int(size.Height)),
            "anchor": _shape_anchor(shape),
        })

    charts = []
    chart_coll = sheet.getCharts()
    for name in chart_coll.getElementNames():
        chart = chart_coll.getByName(name)
        charts.append({"name": str(name), "ranges": [_addr_tuple(addr, doc) for addr in chart.getRanges()]})
    charts.sort(key=lambda item: item["name"])

    pivots = []
    tables = sheet.getDataPilotTables()
    for name in tables.getElementNames():
        table = tables.getByName(name)
        pivots.append({
            "name": str(name),
            "source": _addr_tuple(table.getSourceRange(), doc),
            "output": _addr_tuple(table.getOutputRange(), doc),
            "fields": _pivot_fields(table),
            "filter": _filter_fields(table.getFilterDescriptor()),
        })
    pivots.sort(key=lambda item: item["name"])
    # Pivot output cells recalculate to #SPILL! or a header label across save/undo; keep the table metadata.
    for pivot in pivots:
        _sheet, start_col, start_row, end_col, end_row = pivot["output"]
        # Page-field rows sit above getOutputRange(); xlsx reload also rewrites C1 between Filter and #SPILL!.
        for row in range(max(0, start_row - 2), end_row + 1):
            for col in range(start_col, end_col + 1):
                cells.pop(format_address(col, row), None)

    heights, hidden_rows, filtered_rows = _scan_rows(sheet, int(used.EndRow))
    widths, hidden_cols, default_width = _scan_cols(sheet, int(used.EndColumn))
    snap = {
        "used": _range_a1(used),
        "cells": cells,
        "merges": merges,
        "col_widths": widths,
        "default_width": default_width,
        "row_heights": heights,
        "hidden_rows": hidden_rows,
        "filtered_rows": filtered_rows,
        "hidden_cols": hidden_cols,
        "default_look": default_look,
        "validation": validation,
        "print_areas": [_addr_tuple(addr, doc) for addr in sheet.getPrintAreas()],
        "conditional": _conditional_entries(doc, sheet),
        "filter": _sheet_filter(sheet, used, filtered_rows=filtered_rows),
        "comments": comments,
        "shapes": shapes,
        "charts": charts,
        "pivots": pivots,
    }
    return snap


def _formula_results(doc: Any) -> dict[tuple[str, str], tuple[str, Any, int, str, int]]:
    """Return ``(sheet, addr) -> (formula, value, error, shown, result_type)`` for every formula cell."""
    out: dict[tuple[str, str], tuple[str, Any, int, str, int]] = {}
    sheets = doc.getSheets()
    for idx in range(sheets.getCount()):
        sheet = sheets.getByIndex(idx)
        name = str(sheet.getName())
        used = _used_address(sheet)
        used_range = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
        for col, row in _coords_from_query(used_range.queryContentCells(_FORMULA_FLAG)):
            cell = sheet.getCellByPosition(col, row)
            formula = str(cell.getFormula())
            error = int(cell.getError())
            value: Any = None if error else cell.getValue()
            # FormulaResultType2 is FormulaResult.VALUE/STRING/ERROR
            # (offapi/com/sun/star/sheet/SheetCell.idl:227, FormulaResult.idl:31-41).
            result_type = int(cell.getPropertyValue("FormulaResultType2"))
            out[(name, format_address(col, row))] = (formula, value, error, str(cell.getString()), result_type)
    return out


def _stale_result_changed(
    before: tuple[str, Any, int, str, int], after: tuple[str, Any, int, str, int]
) -> bool:
    _formula, before_value, before_error, before_shown, before_kind = before
    _after_formula, after_value, after_error, after_shown, after_kind = after
    if before_kind != after_kind:
        return True
    if before_error != after_error:
        return True
    # Equal error codes leave both values as floats or both as None.
    if before_value != after_value:
        # getValue() is 0.0 for a text result, so a text change is not a numeric drift.
        if before_kind != FORMULA_RESULT_VALUE:
            return True
        return abs(before_value - after_value) >= 1e-9
    # A General formula cell can pick up a neighbour's number format, which changes
    # the shown text while the numeric result stays the same. Text results keep
    # getValue() at 0.0, so their shown text is the result that must stay put.
    if before_kind == FORMULA_RESULT_VALUE and after_kind == FORMULA_RESULT_VALUE:
        return False
    return before_shown != after_shown


def stale_formula_results(doc: Any) -> list[str]:
    """Report formula cells whose shown result changes after ``calculateAll``.

    Volatile formulas and numeric drift below 1e-9 are ignored. The snapshot
    itself calls ``calculateAll``, so this has to run on the live document first.
    """
    before = _formula_results(doc)
    doc.calculateAll()
    after = _formula_results(doc)
    diffs: list[str] = []
    for key, prior in before.items():
        formula = prior[0]
        if _VOLATILE_RE.search(formula):
            continue
        now = after.get(key)
        if now is None or _stale_result_changed(prior, now):
            sheet, addr = key
            diffs.append(f"stale result {sheet}.{addr}: {prior[3]!r} -> {None if now is None else now[3]!r}")
    return diffs


def calc_snapshot(doc: Any, *, materialize_comments: bool = False) -> CalcSnap:
    """Plain nested snapshot of a Calc workbook that ``differences`` can compare."""
    doc.calculateAll()
    sheets = doc.getSheets()
    format_cache: dict[int, str] = {}
    sheet_list = []
    by_sheet: dict[str, Any] = {}
    names = _named_entries(doc.NamedRanges, "global", doc)
    for idx in range(sheets.getCount()):
        sheet = sheets.getByIndex(idx)
        name = str(sheet.getName())
        sheet_list.append({
            "name": name,
            "visible": bool(sheet.getPropertyValue("IsVisible")),
            "protected": bool(sheet.isProtected()),
        })
        names.extend(_named_entries(sheet.NamedRanges, name, doc))
        by_sheet[name] = _sheet_snapshot(doc, sheet, format_cache, materialize_comments=materialize_comments)
    names.sort(key=lambda item: (item["scope"], item["name"]))
    controller = doc.getCurrentController()
    active_sheet = str(controller.getActiveSheet().getName()) if controller is not None else None
    return {
        "active_sheet": active_sheet,
        "sheets": sheet_list,
        "names": names,
        "databases": _database_entries(doc),
        "by_sheet": by_sheet,
    }


def _cell_allowed(allowed: Allowed, sheet: str, addr: str) -> tuple[bool, bool]:
    key = (sheet, addr)
    content = key in allowed.cells or key in allowed.content
    look = key in allowed.cells or key in allowed.look
    return content, look


def _prefix_sheet(prefix: str | None) -> str | None:
    if not prefix:
        return None
    name, _rest = split_sheet_prefix(prefix + "A1")
    return name


def _parse_one_ref(text: str) -> re.Match[str]:
    match = _ONE_REF_RE.match(text)
    if match is None:
        raise ValueError(f"not a cell reference: {text!r}")
    return match


def _format_ref(prefix: str | None, acol: str, col: int, arow: str, row: int, *, loose: bool = False) -> str:
    if loose and (col < 0 or row < 0):
        col_txt = index_to_column(col) if col >= 0 else f"_{col}"
        row_txt = str(row + 1) if row >= 0 else f"_{row}"
        return f"{prefix or ''}{acol}{col_txt}{arow}{row_txt}"
    return f"{prefix or ''}{acol}{index_to_column(col)}{arow}{row + 1}"


def _ref_error(prefix: str | None, row_text: str) -> str:
    return f"{prefix or ''}#REF!{row_text}"


def _lost_col_ref(prefix: str | None, acol: str, arow: str, row: str) -> str:
    """A deleted column keeps the $ flags around #REF! (``$#REF!$3``)."""
    return f"{prefix or ''}{acol}#REF!{arow}{row}"


def _lost_row_ref(prefix: str | None, acol: str, col: str, arow: str) -> str:
    """A deleted row keeps the $ flags around #REF! (``$A$#REF!``)."""
    return f"{prefix or ''}{acol}{col}{arow}#REF!"


def _off_sheet(col: int, row: int) -> bool:
    return col < 0 or row < 0 or col > MAX_COL or row > MAX_ROW


def _broken_mapped_ref(prefix: str | None, acol: str, col: str, arow: str, row: str, mapped_col: int, mapped_row: int) -> str:
    """LibreOffice stores a reference pushed off the sheet as ``B#REF!`` or ``#REF!2``."""
    if mapped_col < 0 or mapped_col > MAX_COL:
        return _lost_col_ref(prefix, acol, arow, row)
    return _lost_row_ref(prefix, acol, col, arow)


def _format_axis_ref(
    prefix: str | None,
    *,
    col: int | None = None,
    acol: str = "",
    col2: int | None = None,
    acol2: str = "",
    row: int | None = None,
    arow: str = "",
    row2: int | None = None,
    arow2: str = "",
    loose: bool = False,
) -> str:
    if col is not None and col2 is not None:
        start = index_to_column(col) if col >= 0 else (f"_{col}" if loose else index_to_column(col))
        end = index_to_column(col2) if col2 >= 0 else (f"_{col2}" if loose else index_to_column(col2))
        return f"{prefix or ''}{acol}{start}:{acol2}{end}"
    assert row is not None and row2 is not None
    start_row = str(row + 1) if row >= 0 else (f"_{row}" if loose else str(row + 1))
    end_row = str(row2 + 1) if row2 >= 0 else (f"_{row2}" if loose else str(row2 + 1))
    return f"{prefix or ''}{arow}{start_row}:{arow2}{end_row}"


def _lost_whole_col_ref(prefix: str | None, acol: str, acol2: str) -> str:
    """A deleted whole column prints both ends, because it is no longer a singleton column.

    ``getSingletonDisplay`` returns ``SINGLETON_NONE`` when a column is deleted
    (``sc/source/core/tool/compiler.cxx:933-939``), and ``MakeOneRefStrImpl``
    then writes ``#REF!`` for the column and the stored rows
    (``compiler.cxx:909-925``). An entire column stores rows 1 and 1048576.
    """
    last = MAX_ROW + 1
    return f"{prefix or ''}{acol}#REF!$1:{acol2}#REF!${last}"


def _lost_whole_row_ref(prefix: str | None) -> str:
    """A deleted whole row prints ``$A#REF!:$XFD#REF!`` for the same reason as a whole column."""
    return f"{prefix or ''}$A#REF!:$XFD#REF!"


def _map_range_ends(
    start: tuple[int, int],
    end: tuple[int, int],
    mapper: Any,
    deleted_col: int | None,
    deleted_row: int | None = None,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Map a range's ends, shrinking when a column or row delete hits only one end.

    LibreOffice shrinks a partly deleted range and invalidates it only when
    both ends are gone (sc/source/core/tool/token.cxx shrinkRange).
    """
    if deleted_col is None and deleted_row is None:
        mapped_start = mapper(*start)
        mapped_end = mapper(*end)
        if mapped_start is None or mapped_end is None:
            return None
        return mapped_start, mapped_end
    start_col, start_row = start
    end_col, end_row = end
    if deleted_col is not None:
        start_hit = start_col == deleted_col
        end_hit = end_col == deleted_col
        if start_hit and end_hit:
            return None
        # A deleted start keeps its index: the next column shifts into that slot.
        mapped_start = (deleted_col, start_row) if start_hit else mapper(start_col, start_row)
        mapped_end = (deleted_col - 1, end_row) if end_hit else mapper(end_col, end_row)
    else:
        assert deleted_row is not None
        start_hit = start_row == deleted_row
        end_hit = end_row == deleted_row
        if start_hit and end_hit:
            return None
        mapped_start = (start_col, deleted_row) if start_hit else mapper(start_col, start_row)
        mapped_end = (end_col, deleted_row - 1) if end_hit else mapper(end_col, end_row)
    if mapped_start is None or mapped_end is None:
        return None
    return mapped_start, mapped_end


def _sub_outside_strings(pattern: re.Pattern[str], repl: Any, formula: str) -> str:
    """Apply *pattern* outside double-quoted strings.

    Calc escapes a quote inside a string by doubling it, so ``""`` stays inside the string.
    """
    out: list[str] = []
    idx = 0
    length = len(formula)
    while idx < length:
        if formula[idx] == '"':
            end = idx + 1
            while end < length:
                if formula[end] == '"':
                    if end + 1 < length and formula[end + 1] == '"':
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            out.append(formula[idx:end])
            idx = end
            continue
        end = idx
        while end < length and formula[end] != '"':
            end += 1
        out.append(pattern.sub(repl, formula[idx:end]))
        idx = end
    return "".join(out)


def _rewrite_formula(
    formula: str,
    formula_sheet: str,
    edited: str,
    mapper: Any,
    *,
    deleted_col: int | None = None,
    deleted_row: int | None = None,
    keep_absolute_rows: bool = False,
    relative_to_origin: bool = False,
    loose: bool = False,
    off_sheet_ref: bool = False,
    row_edit: bool = False,
    col_edit: bool = False,
) -> str:
    def repl(match: re.Match[str]) -> str:
        token = match.group("ref")
        axis = _AXIS_REF_PARSE_RE.match(token)
        if axis is not None:
            prefix = axis.group("prefix")
            target = _prefix_sheet(prefix) if prefix else formula_sheet
            if not relative_to_origin and target != edited:
                return token
            if axis.group("col") is not None:
                # A row insert or delete does not move a whole-column reference.
                # This has to run before mapping: a row-delete mapper returns None
                # for the deleted row, and mapping a whole column still asks for row 0.
                if row_edit:
                    return token
                start_col = column_to_index(axis.group("col"))
                end_col = column_to_index(axis.group("col2"))
                mapped = _map_range_ends((start_col, 0), (end_col, 0), mapper, deleted_col, deleted_row)
                if mapped is None:
                    return _lost_whole_col_ref(prefix, axis.group("acol"), axis.group("acol2"))
                (new_start, _sr), (new_end, _er) = mapped
                if relative_to_origin and axis.group("acol") == "$":
                    new_start = start_col
                if relative_to_origin and axis.group("acol2") == "$":
                    new_end = end_col
                if not loose and (new_start < 0 or new_end < 0 or new_start > MAX_COL or new_end > MAX_COL):
                    return f"{prefix or ''}#REF!:#REF!"
                return _format_axis_ref(
                    prefix,
                    col=new_start,
                    acol=axis.group("acol"),
                    col2=new_end,
                    acol2=axis.group("acol2"),
                    loose=loose,
                )
            # A column insert or delete does not move a whole-row reference.
            if col_edit:
                return token
            start_row = int(axis.group("row")) - 1
            end_row = int(axis.group("row2")) - 1
            mapped = _map_range_ends((0, start_row), (0, end_row), mapper, deleted_col, deleted_row)
            if mapped is None:
                return _lost_whole_row_ref(prefix)
            (_sc, new_start), (_ec, new_end) = mapped
            if (relative_to_origin or keep_absolute_rows) and axis.group("arow") == "$":
                new_start = start_row
            if (relative_to_origin or keep_absolute_rows) and axis.group("arow2") == "$":
                new_end = end_row
            if not loose and (new_start < 0 or new_end < 0 or new_start > MAX_ROW or new_end > MAX_ROW):
                return f"{prefix or ''}#REF!:#REF!"
            return _format_axis_ref(
                prefix,
                row=new_start,
                arow=axis.group("arow"),
                row2=new_end,
                arow2=axis.group("arow2"),
                loose=loose,
            )
        if ":" not in token:
            cell = _parse_one_ref(token)
            prefix = cell.group("prefix")
            target = _prefix_sheet(prefix) if prefix else formula_sheet
            # Measuring from a rule origin shifts relative refs on every sheet.
            if not relative_to_origin and target != edited:
                return token
            mapped = mapper(column_to_index(cell.group("col")), int(cell.group("row")) - 1)
            if mapped is None:
                if deleted_row is not None:
                    return _lost_row_ref(prefix, cell.group("acol"), cell.group("col"), cell.group("arow"))
                return _lost_col_ref(prefix, cell.group("acol"), cell.group("arow"), cell.group("row"))
            mapped_col, mapped_row = mapped
            if relative_to_origin and cell.group("acol") == "$":
                mapped_col = column_to_index(cell.group("col"))
            if (relative_to_origin or keep_absolute_rows) and cell.group("arow") == "$":
                mapped_row = int(cell.group("row")) - 1
            if off_sheet_ref and _off_sheet(mapped_col, mapped_row):
                return _broken_mapped_ref(
                    prefix,
                    cell.group("acol"),
                    cell.group("col"),
                    cell.group("arow"),
                    cell.group("row"),
                    mapped_col,
                    mapped_row,
                )
            return _format_ref(prefix, cell.group("acol"), mapped_col, cell.group("arow"), mapped_row, loose=loose)
        left_text, right_text = token.split(":", 1)
        left = _parse_one_ref(left_text)
        right = _parse_one_ref(right_text)
        prefix = left.group("prefix")
        # The second half of Sales.B2:B4 has no sheet name; it uses the first half's sheet.
        target = _prefix_sheet(prefix) if prefix else (
            _prefix_sheet(right.group("prefix")) if right.group("prefix") else formula_sheet
        )
        if not relative_to_origin and target != edited:
            return token
        mapped = _map_range_ends(
            (column_to_index(left.group("col")), int(left.group("row")) - 1),
            (column_to_index(right.group("col")), int(right.group("row")) - 1),
            mapper,
            deleted_col,
            deleted_row,
        )
        right_prefix = right.group("prefix")
        if mapped is None:
            if deleted_row is not None:
                return (
                    f"{_lost_row_ref(prefix, left.group('acol'), left.group('col'), left.group('arow'))}"
                    f":{_lost_row_ref(right_prefix, right.group('acol'), right.group('col'), right.group('arow'))}"
                )
            return (
                f"{_lost_col_ref(prefix, left.group('acol'), left.group('arow'), left.group('row'))}"
                f":{_lost_col_ref(right_prefix, right.group('acol'), right.group('arow'), right.group('row'))}"
            )
        (start_col, start_row), (end_col, end_row) = mapped
        if relative_to_origin:
            if left.group("acol") == "$":
                start_col = column_to_index(left.group("col"))
            if right.group("acol") == "$":
                end_col = column_to_index(right.group("col"))
        if relative_to_origin or keep_absolute_rows:
            if left.group("arow") == "$":
                start_row = int(left.group("row")) - 1
            if right.group("arow") == "$":
                end_row = int(right.group("row")) - 1
        start_text = (
            _broken_mapped_ref(
                prefix, left.group("acol"), left.group("col"), left.group("arow"), left.group("row"), start_col, start_row
            )
            if off_sheet_ref and _off_sheet(start_col, start_row)
            else _format_ref(prefix, left.group("acol"), start_col, left.group("arow"), start_row, loose=loose)
        )
        end_text = (
            _broken_mapped_ref(
                right_prefix, right.group("acol"), right.group("col"), right.group("arow"), right.group("row"), end_col, end_row
            )
            if off_sheet_ref and _off_sheet(end_col, end_row)
            else _format_ref(right_prefix, right.group("acol"), end_col, right.group("arow"), end_row, loose=loose)
        )
        return f"{start_text}:{end_text}"

    return _sub_outside_strings(_FORMULA_REF_RE, repl, formula)


def _rewrite_validation_item(
    item: dict[str, Any],
    formula_sheet: str,
    edited: str,
    mapper: Any,
    *,
    deleted_col: int | None = None,
    deleted_row: int | None = None,
    row_edit: bool = False,
    col_edit: bool = False,
) -> dict[str, Any]:
    """Shift cell references in a validation rule the same way formulas move."""
    out = dict(item)
    for key in ("formula1", "formula2"):
        out[key] = _rewrite_formula(
            str(out[key]),
            formula_sheet,
            edited,
            mapper,
            deleted_col=deleted_col,
            deleted_row=deleted_row,
            row_edit=row_edit,
            col_edit=col_edit,
        )
    return out


def _shift_addr_label(label: str, mapper: Any) -> str | None:
    (sc, sr), (ec, er) = parse_range_string(label)
    start = mapper(sc, sr)
    end = mapper(ec, er)
    if start is None or end is None:
        return None
    return format_range(start[0], start[1], end[0], end[1], collapse_single=":" not in label)


def _shift_range_label(
    label: str, mapper: Any, deleted_col: int | None, deleted_row: int | None = None
) -> str | None:
    """Shift a range label, shrinking when a column or row delete hits only one end."""
    start, end = parse_range_string(label)
    mapped = _map_range_ends(start, end, mapper, deleted_col, deleted_row)
    if mapped is None:
        return None
    (sc, sr), (ec, er) = mapped
    return format_range(sc, sr, ec, er, collapse_single=":" not in label)


def _shift_index(index: int, at: int) -> int | None:
    """Axis index after deleting *at*; the deleted row or column itself is gone."""
    if index == at:
        return None
    if index > at:
        return index - 1
    return index


def _apply_row_insert(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    """Shift *sheet* down by one row at 0-based *at*, including refs on other sheets."""

    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col, row + 1 if row >= at else row)

    return _apply_structure(snap, sheet, mapper, row_insert=at)


def apply_row_delete(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    def mapper(col: int, row: int) -> tuple[int, int] | None:
        if row == at:
            return None
        return (col, row - 1 if row > at else row)

    return _apply_structure(snap, sheet, mapper, row_delete=at)


def delete_adds_ref_error(view: CalcSnap, sheet: str, index: int, *, axis: str) -> bool:
    """True when deleting 0-based *index* on *axis* (``row`` or ``col``) introduces a new ``#REF!``."""
    after = apply_row_delete(view, sheet, index) if axis == "row" else _apply_col_delete(view, sheet, index)
    for sheet_name, body in after["by_sheet"].items():
        orig_cells = view["by_sheet"][sheet_name]["cells"]
        for addr, cell in body["cells"].items():
            if cell["type"] != "FORMULA" or "#REF!" not in str(cell["formula"]):
                continue
            if sheet_name == sheet:
                col, row = parse_address(addr)
                if axis == "row":
                    orig_addr = format_address(col, row if row < index else row + 1)
                else:
                    orig_addr = format_address(col if col < index else col + 1, row)
            else:
                orig_addr = addr
            if "#REF!" not in str(orig_cells.get(orig_addr, {}).get("formula", "")):
                return True
    orig_names = {(n["scope"], n["name"]): str(n["content"]) for n in view["names"]}
    for item in after["names"]:
        if "#REF!" in str(item["content"]) and "#REF!" not in orig_names.get((item["scope"], item["name"]), ""):
            return True
    return False


def _apply_col_insert(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col + 1 if col >= at else col, row)

    return _apply_structure(snap, sheet, mapper, col_insert=at)


def _apply_col_delete(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    def mapper(col: int, row: int) -> tuple[int, int] | None:
        if col == at:
            return None
        return (col - 1 if col > at else col, row)

    return _apply_structure(snap, sheet, mapper, col_delete=at)


def _apply_structure(
    snap: CalcSnap,
    sheet: str,
    mapper: Any,
    *,
    row_insert: int | None = None,
    row_delete: int | None = None,
    col_insert: int | None = None,
    col_delete: int | None = None,
) -> CalcSnap:
    out = copy.deepcopy(snap)
    body = out["by_sheet"][sheet]
    row_edit = row_insert is not None or row_delete is not None
    col_edit = col_insert is not None or col_delete is not None
    new_cells: dict[str, Any] = {}
    for addr, cell in body["cells"].items():
        col, row = parse_address(addr)
        mapped = mapper(col, row)
        if mapped is None:
            continue
        moved = dict(cell)
        # Text such as Q1 looks like a cell reference; only formulas hold refs.
        if cell["type"] == "FORMULA":
            moved["formula"] = _rewrite_formula(
                str(cell["formula"]),
                sheet,
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            )
            if "#REF!" in str(moved["formula"]) and "#REF!" not in str(cell["formula"]):
                moved["error"] = _REF_ERROR
        if moved.get("array"):
            moved["array"] = _shift_addr_label(str(moved["array"]), mapper)
        new_cells[format_address(*mapped)] = moved
    body["cells"] = new_cells
    body["comments"] = [
        {**item, "cell": format_address(*mapped)}
        for item in body["comments"]
        if (mapped := mapper(*parse_address(item["cell"]))) is not None
    ]
    body["comments"].sort(key=lambda item: item["cell"])
    body["validation"] = [
        {
            **_rewrite_validation_item(
                item,
                sheet,
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            ),
            "cell": format_address(*mapped),
        }
        for item in body["validation"]
        if (mapped := mapper(*parse_address(item["cell"]))) is not None
    ]
    # Inserted cells take the look of the row above or the column to the left
    # (sc/source/core/data/attarray.cxx:2214 ScAttrArray::InsertRow;
    # sc/source/core/data/table2.cxx:331-341 ScTable::InsertCol). Row 1 and
    # column A keep the default look (attarray.cxx:2258-2261, table2.cxx:331).
    # A dropdown on the neighbour is copied as well.
    default_look = body.get("default_look")
    # An insert past the used area does not copy looks or dropdowns into the snapshot:
    # formatted blank cells outside the used area are not snapshotted.
    used_label = body.get("used")
    past_used = False
    if isinstance(used_label, str) and used_label[:1] != "<":
        (_used_sc, _used_sr), (used_ec, used_er) = parse_range_string(used_label)
        past_used = (row_insert is not None and row_insert > used_er) or (
            col_insert is not None and col_insert > used_ec
        )
    if not past_used and ((row_insert is not None and row_insert > 0) or (col_insert is not None and col_insert > 0)):
        src_row = row_insert - 1 if row_insert is not None else None
        src_col = col_insert - 1 if col_insert is not None else None
        for addr, cell in list(new_cells.items()):
            col, row = parse_address(addr)
            if src_row is not None and row != src_row:
                continue
            if src_col is not None and col != src_col:
                continue
            dest_col = col if row_insert is not None else col_insert
            dest_row = row_insert if row_insert is not None else row
            assert dest_col is not None and dest_row is not None
            dest = format_address(dest_col, dest_row)
            if dest in new_cells:
                continue
            if default_look is not None and cell["look"] == default_look:
                continue
            new_cells[dest] = {
                "formula": "",
                "data": "",
                "type": "EMPTY",
                "error": 0,
                "shown": "",
                "array": None,
                "look": copy.deepcopy(cell["look"]),
            }
        copied_validation = []
        taken = {item["cell"] for item in body["validation"]}
        for item in body["validation"]:
            col, row = parse_address(item["cell"])
            if src_row is not None and row == src_row:
                dest = format_address(col, row_insert) if row_insert is not None else item["cell"]
            elif src_col is not None and col == src_col:
                dest = format_address(col_insert, row) if col_insert is not None else item["cell"]
            else:
                continue
            if dest not in taken:
                copied_validation.append({**item, "cell": dest})
                taken.add(dest)
        body["validation"].extend(copied_validation)
    body["validation"].sort(key=lambda item: item["cell"])
    body["merges"] = [label for item in body["merges"] if (label := _shift_addr_label(item, mapper))]

    def moved_rule(rule: dict[str, Any]) -> dict[str, Any]:
        # LibreOffice moves the references in a rule's formulas along with its range.
        def moved(formula: str) -> str:
            return _rewrite_formula(
                formula,
                sheet,
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            )

        out_rule = dict(rule)
        for key in ("formula1", "formula2"):
            if key in out_rule:
                out_rule[key] = moved(out_rule[key])
        if "entries" in out_rule:
            out_rule["entries"] = [{**entry, "formula": moved(entry["formula"])} for entry in out_rule["entries"]]
        return out_rule

    new_cf = []
    for item in body["conditional"]:
        ranges = [
            label for raw in item["ranges"] if (label := _shift_range_label(raw, mapper, col_delete, row_delete))
        ]
        if ranges:
            new_cf.append({**item, "ranges": ranges, "rules": [moved_rule(rule) for rule in item["rules"]]})
    body["conditional"] = new_cf
    if row_insert is not None:
        body["hidden_rows"] = [idx + 1 if idx >= row_insert else idx for idx in body["hidden_rows"]]
        body["filtered_rows"] = [idx + 1 if idx >= row_insert else idx for idx in body["filtered_rows"]]
        body["row_heights"] = [((idx + 1 if idx >= row_insert else idx), height) for idx, height in body["row_heights"]]
        # The inserted row keeps the default height, which the snapshot records as None.
        body["row_heights"].append((row_insert, None))
        body["row_heights"].sort()
    if row_delete is not None:
        body["hidden_rows"] = [
            shifted for idx in body["hidden_rows"] if (shifted := _shift_index(idx, row_delete)) is not None
        ]
        body["filtered_rows"] = [
            shifted for idx in body["filtered_rows"] if (shifted := _shift_index(idx, row_delete)) is not None
        ]
        body["row_heights"] = [
            (shifted, height)
            for idx, height in body["row_heights"]
            if (shifted := _shift_index(idx, row_delete)) is not None
        ]
    if col_insert is not None:
        selected_hidden = col_insert in body["hidden_cols"]
        selected_width = dict(body["col_widths"]).get(col_insert)
        body["hidden_cols"] = [idx + 1 if idx >= col_insert else idx for idx in body["hidden_cols"]]
        if selected_hidden:
            body["hidden_cols"].append(col_insert)
            body["hidden_cols"].sort()
        # InsertCol gives the new columns the width of the columns selected for insert
        # (sc/source/core/data/table2.cxx:285-288). The snapshot records a width only
        # when it differs from the default or the column is hidden.
        body["col_widths"] = [((idx + 1 if idx >= col_insert else idx), width) for idx, width in body["col_widths"]]
        default_width = body.get("default_width")
        if selected_width is not None and (selected_hidden or selected_width != default_width):
            body["col_widths"].append((col_insert, selected_width))
            body["col_widths"].sort()
    if col_delete is not None:
        body["hidden_cols"] = [
            shifted for idx in body["hidden_cols"] if (shifted := _shift_index(idx, col_delete)) is not None
        ]
        body["col_widths"] = [
            (shifted, width)
            for idx, width in body["col_widths"]
            if (shifted := _shift_index(idx, col_delete)) is not None
        ]
    body["print_areas"] = [
        shifted
        for area in body["print_areas"]
        if (shifted := _shift_area(area, sheet, mapper, col_delete, row_delete)) is not None
    ]
    body["charts"] = [
        {
            **chart,
            "ranges": [
                shifted
                for area in chart["ranges"]
                if (shifted := _shift_area(area, sheet, mapper, col_delete, row_delete)) is not None
            ],
        }
        for chart in body["charts"]
    ]
    for other_name, other in out["by_sheet"].items():
        if other_name == sheet:
            continue
        for cell in other["cells"].values():
            if cell["type"] != "FORMULA":
                continue
            old_formula = str(cell["formula"])
            cell["formula"] = _rewrite_formula(
                old_formula,
                other_name,
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            )
            if "#REF!" in str(cell["formula"]) and "#REF!" not in old_formula:
                cell["error"] = _REF_ERROR
        other["validation"] = [
            _rewrite_validation_item(
                item,
                other_name,
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            )
            for item in other["validation"]
        ]
        other["charts"] = [
            {
                **chart,
                "ranges": [
                    shifted
                    for area in chart["ranges"]
                    if (shifted := _shift_area(area, sheet, mapper, col_delete, row_delete)) is not None
                ],
            }
            for chart in other["charts"]
        ]
        other["pivots"] = [
            {
                **pivot,
                "source": (
                    shifted
                    if (shifted := _shift_area(pivot["source"], sheet, mapper, col_delete, row_delete)) is not None
                    else pivot["source"]
                ),
                "output": pivot["output"],
            }
            for pivot in other["pivots"]
        ]
    out["names"] = [
        {
            **item,
            "content": _rewrite_formula(
                str(item["content"]),
                item["scope"] if item["scope"] != "global" else str(item["base"][0]),
                sheet,
                mapper,
                deleted_col=col_delete,
                deleted_row=row_delete,
                row_edit=row_edit,
                col_edit=col_edit,
            ),
        }
        for item in out["names"]
    ]
    out["databases"] = [
        {**item, "area": shifted}
        for item in out["databases"]
        if (shifted := _shift_area(item["area"], sheet, mapper, col_delete, row_delete)) is not None
    ]
    body["used"] = "<shifted>"
    return out


def _shift_area(
    area: tuple[Any, ...],
    sheet: str,
    mapper: Any,
    deleted_col: int | None,
    deleted_row: int | None = None,
) -> tuple[Any, ...] | None:
    name, sc, sr, ec, er = area
    if name != sheet:
        return area
    mapped = _map_range_ends((int(sc), int(sr)), (int(ec), int(er)), mapper, deleted_col, deleted_row)
    if mapped is None:
        return None
    (start_col, start_row), (end_col, end_row) = mapped
    return (name, start_col, start_row, end_col, end_row)


def _rename_token(text: str, old: str, new: str) -> str:
    def repl(match: re.Match[str]) -> str:
        if _prefix_sheet(match.group(0)) != old:
            return match.group(0)
        return f"{match.group(1)}{quote_sheet_name(new)}."

    return _sub_outside_strings(_SHEET_DOT_RE, repl, text)


def _rename_area(area: tuple[Any, ...], old: str, new: str) -> tuple[Any, ...]:
    if area and area[0] == old:
        return (new, *area[1:])
    return area


def _rename_sheet_in_snap(snap: CalcSnap, old: str, new: str) -> CalcSnap:
    out = copy.deepcopy(snap)
    if out.get("active_sheet") == old:
        out["active_sheet"] = new
    out["sheets"] = [{**item, "name": new if item["name"] == old else item["name"]} for item in out["sheets"]]
    body = out["by_sheet"].pop(old)
    out["by_sheet"][new] = body
    for sheet_name, sheet in out["by_sheet"].items():
        for cell in sheet["cells"].values():
            if cell["type"] == "FORMULA":
                cell["formula"] = _rename_token(str(cell["formula"]), old, new)
        sheet["validation"] = [
            {
                **item,
                **{key: _rename_token(str(item[key]), old, new) for key in ("formula1", "formula2")},
            }
            for item in sheet["validation"]
        ]
        sheet["print_areas"] = [_rename_area(area, old, new) for area in sheet["print_areas"]]
        sheet["charts"] = [
            {**chart, "ranges": [_rename_area(area, old, new) for area in chart["ranges"]]}
            for chart in sheet["charts"]
        ]
        sheet["pivots"] = [
            {**pivot, "source": _rename_area(pivot["source"], old, new), "output": _rename_area(pivot["output"], old, new)}
            for pivot in sheet["pivots"]
        ]
    names = []
    for item in out["names"]:
        scope = new if item["scope"] == old else item["scope"]
        base_sheet = new if item["base"][0] == old else item["base"][0]
        names.append({
            **item,
            "scope": scope,
            "content": _rename_token(str(item["content"]), old, new),
            "base": (base_sheet, item["base"][1], item["base"][2]),
        })
    out["names"] = names
    out["databases"] = [{**item, "area": _rename_area(item["area"], old, new)} for item in out["databases"]]
    return out


def _deleted_ref(formula: str, formula_sheet: str, deleted: str) -> str:
    def repl(match: re.Match[str]) -> str:
        token = match.group("ref")
        axis = _AXIS_REF_PARSE_RE.match(token)
        if axis is not None:
            prefix = axis.group("prefix")
            target = _prefix_sheet(prefix) if prefix else formula_sheet
            if target != deleted:
                return token
            return f"{prefix or ''}#REF!:#REF!"
        if ":" not in token:
            cell = _parse_one_ref(token)
            prefix = cell.group("prefix")
            target = _prefix_sheet(prefix) if prefix else formula_sheet
            if target != deleted:
                return token
            return _ref_error(prefix, cell.group("row"))
        left_text, right_text = token.split(":", 1)
        left = _parse_one_ref(left_text)
        right = _parse_one_ref(right_text)
        prefix = left.group("prefix")
        target = _prefix_sheet(prefix) if prefix else (
            _prefix_sheet(right.group("prefix")) if right.group("prefix") else formula_sheet
        )
        if target != deleted:
            return token
        return f"{_ref_error(prefix, left.group('row'))}:{_ref_error(right.group('prefix'), right.group('row'))}"

    return _sub_outside_strings(_FORMULA_REF_RE, repl, formula)


def _delete_sheet_in_snap(snap: CalcSnap, deleted: str) -> CalcSnap:
    out = copy.deepcopy(snap)
    out["sheets"] = [item for item in out["sheets"] if item["name"] != deleted]
    out["by_sheet"].pop(deleted, None)
    out["names"] = [
        {**item, "content": _deleted_ref(str(item["content"]), item["scope"] if item["scope"] != "global" else str(item["base"][0]), deleted)}
        for item in out["names"]
        if item["scope"] != deleted
    ]
    out["databases"] = [item for item in out["databases"] if item["area"][0] != deleted]
    for sheet_name, sheet in out["by_sheet"].items():
        for cell in sheet["cells"].values():
            if cell["type"] != "FORMULA":
                continue
            old_formula = str(cell["formula"])
            cell["formula"] = _deleted_ref(old_formula, sheet_name, deleted)
            if "#REF!" in str(cell["formula"]) and "#REF!" not in old_formula:
                cell["error"] = _REF_ERROR
        sheet["charts"] = [
            {**chart, "ranges": [area for area in chart["ranges"] if area[0] != deleted]}
            for chart in sheet["charts"]
        ]
        sheet["pivots"] = [pivot for pivot in sheet["pivots"] if pivot["source"][0] != deleted]
        sheet["print_areas"] = [area for area in sheet["print_areas"] if area[0] != deleted]
    return out


def _drop_sheet(snap: CalcSnap, name: str) -> CalcSnap:
    out = copy.deepcopy(snap)
    out["sheets"] = [item for item in out["sheets"] if item["name"] != name]
    out["by_sheet"].pop(name, None)
    out["names"] = [item for item in out["names"] if item["scope"] != name]
    return out


def _move_sheet_in_snap(snap: CalcSnap, name: str, position: int) -> CalcSnap:
    out = copy.deepcopy(snap)
    sheets = [item for item in out["sheets"] if item["name"] != name]
    moved = next(item for item in snap["sheets"] if item["name"] == name)
    sheets.insert(position, moved)
    out["sheets"] = sheets
    return out


def _rename_name_in_snap(snap: CalcSnap, scope: str, old: str, new: str) -> CalcSnap:
    out = copy.deepcopy(snap)
    for item in out["names"]:
        if item["scope"] == scope and item["name"] == old:
            item["name"] = new
    out["names"].sort(key=lambda item: (item["scope"], item["name"]))
    ident_re = re.compile(rf"(?<![\w.$]){re.escape(old)}(?![\w.(])")
    for sheet_name, sheet in out["by_sheet"].items():
        if scope != "global" and sheet_name != scope:
            continue
        for cell in sheet["cells"].values():
            if cell["type"] == "FORMULA":
                cell["formula"] = _sub_outside_strings(ident_re, new, str(cell["formula"]))
    return out


def _expected_before(before: CalcSnap, allowed: Allowed) -> CalcSnap:
    expected = before
    if allowed.insert_row is not None:
        expected = _apply_row_insert(expected, allowed.insert_row[0], allowed.insert_row[1])
    if allowed.delete_row is not None:
        expected = apply_row_delete(expected, allowed.delete_row[0], allowed.delete_row[1])
    if allowed.insert_col is not None:
        expected = _apply_col_insert(expected, allowed.insert_col[0], allowed.insert_col[1])
    if allowed.delete_col is not None:
        expected = _apply_col_delete(expected, allowed.delete_col[0], allowed.delete_col[1])
    if allowed.name_renamed is not None:
        expected = _rename_name_in_snap(expected, *allowed.name_renamed)
    if allowed.sheet_renamed is not None:
        expected = _rename_sheet_in_snap(expected, *allowed.sheet_renamed)
    if allowed.sheet_moved is not None:
        expected = _move_sheet_in_snap(expected, *allowed.sheet_moved)
    if allowed.sheet_deleted is not None:
        expected = _delete_sheet_in_snap(expected, allowed.sheet_deleted)
    if allowed.sheet_created is not None:
        expected = copy.deepcopy(expected)
        expected["sheets"] = list(expected["sheets"]) + [{"name": allowed.sheet_created, "visible": True, "protected": False}]
    if allowed.sheet_copied is not None:
        src, dst = allowed.sheet_copied
        expected = _copy_sheet_in_snap(expected, src, dst)
    return expected


def _increment_db_name(existing: set[str], old: str) -> str:
    """Next database-range name LibreOffice uses when a sheet is copied.

    ``lcl_IncrementNumberInNamedRange`` (``sc/source/core/tool/dbdata.cxx:1763-1801``)
    turns ``OrderTable`` into ``OrderTable_2`` and ``OrderTable_2`` into ``OrderTable_3``.
    """
    prefix = old
    number = 1
    cut = old.rfind("_")
    if cut != -1:
        tail = old[cut + 1 :]
        if tail.isdigit() and str(int(tail)) == tail:
            prefix = old[: cut + 1]
            number = int(tail)
        else:
            prefix = old + "_"
    else:
        prefix = old + "_"
    while True:
        number += 1
        candidate = f"{prefix}{number}"
        if candidate not in existing:
            return candidate


def _copy_sheet_in_snap(snap: CalcSnap, src: str, dst: str) -> CalcSnap:
    """Snapshot after ``sheet_copy``: the new sheet, its local names, and copied database ranges.

    ``ScDocument::CopyTab`` copies used names with ``bGlobalNamesToLocal``
    (``sc/source/core/data/documen2.cxx:918-923``, ``CopyAdjustRangeName`` in
    ``document10.cxx:889-893``) and copies database ranges onto the new sheet
    (``ScDBCollection::CopyToTable``, ``sc/source/core/tool/dbdata.cxx:2394-2412``).
    """
    out = copy.deepcopy(snap)
    src_info = next(item for item in out["sheets"] if item["name"] == src)
    out["sheets"] = list(out["sheets"]) + [{**src_info, "name": dst}]
    out["by_sheet"][dst] = copy.deepcopy(out["by_sheet"][src])
    new_names = []
    for item in out["names"]:
        new_names.append(item)
        local_on_src = item["scope"] == src
        global_refs_src = item["scope"] == "global" and _rename_token(str(item["content"]), src, dst) != item["content"]
        if local_on_src or global_refs_src:
            # CopyUsedNames keeps the name's column and row and moves the tab to the new sheet
            # (sc/source/core/tool/rangenam.cxx:793-796).
            new_names.append({
                **item,
                "scope": dst,
                "content": _rename_token(str(item["content"]), src, dst),
                "base": (dst, item["base"][1], item["base"][2]),
            })
    new_names.sort(key=lambda item: (item["scope"], item["name"]))
    out["names"] = new_names
    existing_db = {str(item["name"]) for item in out["databases"]}
    new_dbs = list(out["databases"])
    for item in out["databases"]:
        if item["area"][0] != src:
            continue
        new_name = _increment_db_name(existing_db, str(item["name"]))
        existing_db.add(new_name)
        new_dbs.append({**item, "name": new_name, "area": (dst, *item["area"][1:])})
    new_dbs.sort(key=lambda item: item["name"])
    out["databases"] = new_dbs
    return out


def _cf_rule_relative(rule: dict[str, Any], sheet: str, origin_col: int, origin_row: int) -> dict[str, Any]:
    """Rewrite a rule's formulas relative to the box corner of its ranges.

    Snapshot text is already re-anchored to that corner. Color-scale and
    data-bar ``getFormula()`` values are plain numbers or empty
    (``sc/source/ui/unoobj/condformatuno.cxx:1049``, ``:1425``), so only
    classic ``formula1``/``formula2`` hold references.
    """

    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col - origin_col, row - origin_row)

    def moved(formula: str) -> str:
        return _rewrite_formula(formula, sheet, sheet, mapper, relative_to_origin=True, loose=True)

    out_rule = dict(rule)
    for key in ("formula1", "formula2"):
        if key in out_rule:
            out_rule[key] = moved(str(out_rule[key]))
    return out_rule


def _conditional_by_cell(entries: Sequence[dict[str, Any]], sheet: str) -> dict[str, list[dict[str, Any]]]:
    """Expand conditional-format range entries into a per-cell map ``cell_addr -> list[rule]``.

    Overlapping ``sheet.ConditionalFormats`` entries that carry the same rule
    (such as fragments left by LibreOffice's ``handleOneRange`` typo in
    ``sc/source/core/tool/rangelst.cxx:577``, ``nDeleteRow1+1`` instead of
    ``nDeleteRow2+1``) do not duplicate that rule on the overlap cell, while
    duplicate rules inside one entry stay distinct: a cell keeps as many copies
    of a rule as the entry holding the most.
    """
    by_cell: dict[str, list[dict[str, Any]]] = {}
    for item in entries:
        ranges = item.get("ranges", [])
        origin_col, origin_row = _cf_box_corner(ranges) if ranges else (0, 0)
        rules = [_cf_rule_relative(rule, sheet, origin_col, origin_row) for rule in item.get("rules", [])]
        for addr in sorted(merged_addrs(ranges)):
            cell_rules = by_cell.setdefault(addr, [])
            for rule in rules:
                if cell_rules.count(rule) < rules.count(rule):
                    cell_rules.append(rule)
    return by_cell


def _row_data_key(cells: dict[str, Any], sheet: str, row: int, start_col: int, end_col: int) -> tuple[Any, ...]:
    """Identify a row's data inside a sorted range, even when some cells are blank."""
    if all(format_address(col, row) in cells for col in range(start_col, end_col + 1)):
        return row_signature(cells, sheet, row, start_col, end_col)
    return tuple(cells.get(format_address(col, row), {}).get("shown", "") for col in range(start_col, end_col + 1))


def _mask_snapshot(snap: CalcSnap, allowed: Allowed) -> CalcSnap:
    masked = copy.deepcopy(snap)
    if allowed.active_sheet or allowed.sheet_deleted is not None:
        masked.pop("active_sheet", None)
    if allowed.sheet_visible or allowed.sheet_protected:
        for item in masked["sheets"]:
            if item["name"] in allowed.sheet_visible:
                item["visible"] = "<allowed>"
            if item["name"] in allowed.sheet_protected:
                item["protected"] = "<allowed>"
    if allowed.names:
        masked["names"] = [item for item in masked["names"] if (item["scope"], item["name"]) not in allowed.names]
    if allowed.database_filters:
        for item in masked["databases"]:
            if item["name"] in allowed.database_filters:
                item["fields"] = "<allowed>"
    if allowed.sheet_created is not None:
        masked = _drop_sheet(masked, allowed.sheet_created)
    for sheet_name, sheet in list(masked["by_sheet"].items()):
        if allowed.comments:
            sheet["comments"] = [item for item in sheet["comments"] if (sheet_name, item["cell"]) not in allowed.comments]
        if allowed.merges:
            sheet["merges"] = [label for label in sheet["merges"] if (sheet_name, label) not in allowed.merges]
        if allowed.validation:
            sheet["validation"] = [item for item in sheet["validation"] if (sheet_name, item["cell"]) not in allowed.validation]
        # Compare conditional formatting by which cells carry which rules, not how ranges are split.
        cf_by_cell = _conditional_by_cell(sheet["conditional"], sheet_name)
        if allowed.conditional:
            cf_by_cell = {
                addr: rules for addr, rules in cf_by_cell.items() if (sheet_name, addr) not in allowed.conditional
            }
        sheet["conditional"] = cf_by_cell
        if allowed.pivots:
            sheet["pivots"] = [item for item in sheet["pivots"] if (sheet_name, item["name"]) not in allowed.pivots]
        if allowed.col_widths:
            sheet["col_widths"] = [
                (col_idx, width) for col_idx, width in sheet["col_widths"] if (sheet_name, col_idx) not in allowed.col_widths
            ]
        if allowed.row_heights:
            sheet["row_heights"] = [
                (row_idx, height)
                for row_idx, height in sheet["row_heights"]
                if (sheet_name, row_idx) not in allowed.row_heights
            ]
        if allowed.filter_rows is not None and allowed.filter_rows[0] == sheet_name:
            _name, first, last = allowed.filter_rows
            for key in ("hidden_rows", "filtered_rows"):
                sheet[key] = [idx for idx in sheet[key] if not first <= idx <= last]
            sheet["filter"] = "<allowed>"
        if allowed.sort_rows is not None and allowed.sort_rows[0] == sheet_name:
            _name, start_col, first, end_col, last = allowed.sort_rows
            for key in ("hidden_rows", "filtered_rows"):
                outside = [idx for idx in sheet[key] if not first <= idx <= last]
                hidden_data = sorted(
                    (
                        _row_data_key(sheet["cells"], sheet_name, idx, start_col, end_col)
                        for idx in sheet[key]
                        if first <= idx <= last
                    ),
                    key=repr,
                )
                sheet[key] = {"outside": outside, "sorted_data": hidden_data}
        cells = sheet["cells"]
        drop: list[str] = []
        for addr, cell in cells.items():
            allow_content, allow_look = _cell_allowed(allowed, sheet_name, addr)
            if allowed.formula_results and cell["type"] == "FORMULA":
                cell["data"] = "<result>"
                cell["shown"] = "<result>"
                cell["error"] = "<result>"
            if allow_content and allow_look:
                drop.append(addr)
                continue
            if allow_content:
                for key in ("formula", "data", "type", "error", "shown", "array"):
                    cell[key] = "<allowed>"
                cell.pop("runs", None)
            if allow_look:
                cell["look"] = "<allowed>"
                cell["shown"] = "<allowed>"
                cell.pop("runs", None)
        for addr in drop:
            del cells[addr]
        used_ok = any(name == sheet_name for name, _addr in allowed.cells | allowed.content | allowed.look)
        if any(name == sheet_name for name, _piv in allowed.pivots):
            used_ok = True
        for struct_op in (allowed.insert_row, allowed.delete_row, allowed.insert_col, allowed.delete_col):
            if struct_op is not None and struct_op[0] == sheet_name:
                used_ok = True
        if used_ok:
            sheet["used"] = "<allowed>"
            # Extending the used area appends default-height (idx, None) rows; keep custom heights checked.
            sheet["row_heights"] = [(idx, height) for idx, height in sheet["row_heights"] if height is not None]
    return masked


def _blank_cell(look: dict[str, Any]) -> dict[str, Any]:
    return {
        "formula": "",
        "data": "",
        "type": "EMPTY",
        "error": 0,
        "shown": "",
        "array": None,
        "look": copy.deepcopy(look),
    }


def _used_contains(sheet: dict[str, Any], addr: str) -> bool:
    """True when *addr* lies inside the sheet's snapshotted used area."""
    used = sheet.get("used")
    if not isinstance(used, str) or used[:1] == "<":
        return True
    col, row = parse_address(addr)
    (sc, sr), (ec, er) = parse_range_string(used)
    return sc <= col <= ec and sr <= row <= er


def _fill_allowed_absences(before: CalcSnap, after: CalcSnap, allowed: Allowed) -> None:
    """Compare a missing allowed cell with a blank cell on the other side.

    Writing beside the used area adds a cell that was absent; clearing a plain
    cell removes it. A missing before-side cell is a default-look blank, so a
    write that also changes formatting is still reported. A missing after-side
    cell uses the default look when the address is still inside the after used
    area, and keeps the before look when clearing shrank the used area and left
    a formatted blank outside the snapshot.
    """
    addresses = allowed.cells | allowed.content | allowed.look
    for sheet_name, addr in addresses:
        before_sheet = before.get("by_sheet", {}).get(sheet_name)
        after_sheet = after.get("by_sheet", {}).get(sheet_name)
        if not isinstance(before_sheet, dict) or not isinstance(after_sheet, dict):
            continue
        before_cell = before_sheet["cells"].get(addr)
        after_cell = after_sheet["cells"].get(addr)
        if before_cell is None and after_cell is not None:
            look = before_sheet.get("default_look") or after_cell["look"]
            before_sheet["cells"][addr] = _blank_cell(look)
        elif after_cell is None and before_cell is not None:
            if _used_contains(after_sheet, addr):
                look = after_sheet.get("default_look") or before_cell["look"]
            else:
                look = before_cell["look"]
            after_sheet["cells"][addr] = _blank_cell(look)


def _ref_sheet(token: str, formula_sheet: str) -> str | None:
    axis = _AXIS_REF_PARSE_RE.match(token)
    if axis is not None:
        prefix = axis.group("prefix")
        return _prefix_sheet(prefix) if prefix else formula_sheet
    if ":" not in token:
        cell = _parse_one_ref(token)
        prefix = cell.group("prefix")
        return _prefix_sheet(prefix) if prefix else formula_sheet
    left = _parse_one_ref(token.split(":", 1)[0])
    right = _parse_one_ref(token.split(":", 1)[1])
    prefix = left.group("prefix")
    return _prefix_sheet(prefix) if prefix else (
        _prefix_sheet(right.group("prefix")) if right.group("prefix") else formula_sheet
    )


def _addr_in_ref(token: str, col: int, row: int) -> bool:
    """True when 0-based *col*, *row* lies inside *token*."""
    axis = _AXIS_REF_PARSE_RE.match(token)
    if axis is not None:
        if axis.group("col") is not None:
            start_col = column_to_index(axis.group("col"))
            end_col = column_to_index(axis.group("col2"))
            return min(start_col, end_col) <= col <= max(start_col, end_col)
        start_row = int(axis.group("row")) - 1
        end_row = int(axis.group("row2")) - 1
        return min(start_row, end_row) <= row <= max(start_row, end_row)
    if ":" not in token:
        cell = _parse_one_ref(token)
        return column_to_index(cell.group("col")) == col and int(cell.group("row")) - 1 == row
    left = _parse_one_ref(token.split(":", 1)[0])
    right = _parse_one_ref(token.split(":", 1)[1])
    sc, sr = column_to_index(left.group("col")), int(left.group("row")) - 1
    ec, er = column_to_index(right.group("col")), int(right.group("row")) - 1
    return min(sc, ec) <= col <= max(sc, ec) and min(sr, er) <= row <= max(sr, er)


def _token_reads_edited(
    snap: CalcSnap,
    token: str,
    formula_sheet: str,
    edited: set[tuple[str, str]],
    seen: set[tuple[str, str]],
) -> bool:
    sheet = _ref_sheet(token, formula_sheet)
    if sheet is None:
        return False
    for edit_sheet, addr in edited:
        if edit_sheet != sheet:
            continue
        col, row = parse_address(addr)
        if _addr_in_ref(token, col, row):
            return True
    body = snap.get("by_sheet", {}).get(sheet, {})
    for addr, cell in body.get("cells", {}).items():
        if cell.get("type") != "FORMULA" or (sheet, addr) in seen:
            continue
        col, row = parse_address(addr)
        if not _addr_in_ref(token, col, row):
            continue
        seen.add((sheet, addr))
        if _formula_reads_edited(snap, sheet, str(cell["formula"]), edited, seen):
            return True
    return False


def _formula_reads_edited(
    snap: CalcSnap,
    sheet: str,
    formula: str,
    edited: set[tuple[str, str]],
    seen: set[tuple[str, str]],
) -> bool:
    """True when *formula* reads an edited cell, a name over one, or another formula that does."""
    for match in _FORMULA_REF_RE.finditer(formula):
        if _token_reads_edited(snap, match.group("ref"), sheet, edited, seen):
            return True
    for item in snap.get("names", []):
        name = str(item["name"])
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w(])", formula) is None:
            continue
        formula_sheet = str(item["scope"]) if item["scope"] != "global" else str(item["base"][0])
        for match in _FORMULA_REF_RE.finditer(str(item.get("content", ""))):
            if _token_reads_edited(snap, match.group("ref"), formula_sheet, edited, seen):
                return True
    return False


def _ignore_general_formula_formats(before: CalcSnap, after: CalcSnap, allowed: Allowed) -> None:
    """Ignore a General-to-other number format on a formula the edit wrote or that reads an edited cell.

    LibreOffice can give a formula the percent format of an input it reads
    (``=SUM(TaxRate)`` becomes ``0.00%`` while ``TaxRate`` is ``0%``). A format
    change on a formula the edit did not write and that does not read an edited
    cell is still a neighbour fault.
    """
    edited = set(allowed.cells | allowed.content | allowed.look)
    for sheet_name, after_sheet in after.get("by_sheet", {}).items():
        before_sheet = before.get("by_sheet", {}).get(sheet_name)
        if not isinstance(before_sheet, dict) or not isinstance(after_sheet, dict):
            continue
        for addr, after_cell in after_sheet.get("cells", {}).items():
            if after_cell.get("type") != "FORMULA":
                continue
            before_cell = before_sheet.get("cells", {}).get(addr)
            before_fmt = (before_cell or {}).get("look", {}).get("number_format")
            if before_fmt not in (None, "General"):
                continue
            written = (sheet_name, addr) in edited
            reads = _formula_reads_edited(after, sheet_name, str(after_cell.get("formula", "")), edited, {(sheet_name, addr)})
            if not written and not reads:
                continue
            after_cell["look"] = {**after_cell["look"], "number_format": before_fmt or "General"}


def calc_differences(before: CalcSnap, after: CalcSnap, allowed: Allowed | None = None) -> list[str]:
    """Return differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    expected = _expected_before(before, rule)
    after_cmp = copy.deepcopy(after)
    expected_cmp = copy.deepcopy(expected)
    _fill_allowed_absences(expected_cmp, after_cmp, rule)
    if rule.formula_results:
        _ignore_general_formula_formats(expected_cmp, after_cmp, rule)
    diffs = roundtrip_differences(_mask_snapshot(expected_cmp, rule), _mask_snapshot(after_cmp, rule))
    if rule.sheet_copied is not None:
        _src, dst = rule.sheet_copied
        if dst not in after["by_sheet"]:
            diffs.append(f"copied sheet {dst!r} missing")
    if rule.sheet_created is not None and rule.sheet_created not in after["by_sheet"]:
        diffs.append(f"created sheet {rule.sheet_created!r} missing")
    return diffs


def _xlsx_builtin_name(name: str) -> bool:
    """True for Excel built-in defined names that exist only after an ``.xlsx`` reload.

    OOXML import stores ``_xlnm.Print_Area``
    (``sc/source/filter/oox/defnamesbuffer.cxx`` ``DefinedName::createNameObject``).
    Some reloads report ``Excel_BuiltIn_Print_Area``
    (``sc/source/filter/excel/xltools.cxx`` ``maDefNamePrefix``).
    """
    return name.startswith("_xlnm.") or name.startswith("Excel_BuiltIn_")


def calc_save_snapshots(ctx: Any, doc: Any) -> dict[str, CalcSnap]:
    """Save *doc* as ``.ods`` and ``.xlsx``, reopen each hidden, and snapshot it."""
    out: dict[str, CalcSnap] = {}
    with reloaded_as(ctx, doc, ".ods", "calc8") as ods_doc:
        out[".ods"] = calc_snapshot(ods_doc, materialize_comments=True)
    xlsx_loader = reloaded_as(ctx, doc, ".xlsx", "Calc MS Excel 2007 XML")
    with xlsx_loader as xlsx_doc:
        snap = calc_snapshot(xlsx_doc, materialize_comments=True)
        snap["format"] = ".xlsx"
        snap["file_problems"] = check_saved_file(xlsx_loader.path)
        # .xlsx reload reports every named-range base on sheet 0 and omits Calc's NamedRangeFlag bits;
        # OOXML pivot reload also reserves two header rows above getOutputRange().
        for item in snap["names"]:
            item.pop("base", None)
            item.pop("flags", None)
        for sheet_snap in snap["by_sheet"].values():
            for pivot in sheet_snap["pivots"]:
                pivot.pop("output", None)
        out[".xlsx"] = snap
    return out


def _strip_xlsx_only_fields(snap: CalcSnap, *, strip_base: bool, strip_flags: bool, strip_pivot_output: bool) -> CalcSnap:
    stripped = copy.deepcopy(snap)
    for item in stripped.get("names", []):
        if strip_base:
            item.pop("base", None)
        if strip_flags:
            item.pop("flags", None)
    if strip_pivot_output:
        for sheet_snap in stripped.get("by_sheet", {}).values():
            for pivot in sheet_snap.get("pivots", []):
                pivot.pop("output", None)
    return stripped


_LIST_KEY_FIELDS = {
    "sheets": "name",
    "databases": "name",
    "charts": "name",
    "pivots": "name",
    "comments": "cell",
    "validation": "cell",
}


def _key_list(path: str, value: Any) -> dict[Any, Any] | None:
    if not isinstance(value, list):
        return None
    if not value:
        return {}
    part = path.rsplit(".", 1)[-1]
    if part == "names":
        return {(item["scope"], item["name"]): item for item in value}
    if part == "shapes":
        return {(item["name"] or f"#{idx}"): item for idx, item in enumerate(value)}
    if part == "merges":
        return {item: item for item in value}
    field = _LIST_KEY_FIELDS.get(part)
    if field is None:
        return None
    return {item[field]: item for item in value}


def _save_walk(open_0: Any, open_1: Any, saved_0: Any, saved_1: Any, path: str, diffs: list[str]) -> None:
    if open_0 == open_1:
        if saved_0 != saved_1:
            diffs.extend(roundtrip_differences({path or "root": saved_0}, {path or "root": saved_1}))
        return
    keyed = [_key_list(path, item) if item != "<absent>" else {} for item in (open_0, open_1, saved_0, saved_1)]
    if all(item is not None for item in keyed) and any(isinstance(src, list) or src == "<absent>" for src in (open_0, open_1, saved_0, saved_1)):
        open_0, open_1, saved_0, saved_1 = keyed
    if isinstance(open_0, dict) and isinstance(open_1, dict) and isinstance(saved_0, dict) and isinstance(saved_1, dict):
        keys = list(open_0) + [key for key in open_1 if key not in open_0]
        keys.extend(key for key in saved_0 if key not in keys)
        keys.extend(key for key in saved_1 if key not in keys)
        for key in keys:
            _save_walk(
                open_0.get(key, "<absent>"),
                open_1.get(key, "<absent>"),
                saved_0.get(key, "<absent>"),
                saved_1.get(key, "<absent>"),
                f"{path}.{key}" if path else str(key),
                diffs,
            )
        return
    if open_0 == "<absent>" and saved_0 == "<absent>":
        if saved_1 != open_1:
            diffs.extend(roundtrip_differences({path or "root": saved_1}, {path or "root": open_1}))
        return
    if saved_0 == open_0:
        if saved_1 != open_1:
            diffs.extend(roundtrip_differences({path or "root": saved_1}, {path or "root": open_1}))
        return
    if saved_1 == saved_0:
        diffs.append(f"{path}: open document changed but saved file matched unedited baseline")


def _dollar_sheet_refs(formula: str) -> str:
    if not (formula.startswith("=") or formula.startswith("{=")):
        return formula
    return _sub_outside_strings(_SHEET_DOT_RE, r"$\2.", formula)


def _learn_export_maps(open_snap: CalcSnap, saved_snap: CalcSnap) -> tuple[dict[tuple[str, Any], Any], dict[Any, Any]]:
    look_maps: dict[tuple[str, Any], Any] = {}
    look_conflict: set[tuple[str, Any]] = set()
    op_maps: dict[Any, Any] = {}
    op_conflict: set[Any] = set()
    for sheet_name, open_sheet in open_snap.get("by_sheet", {}).items():
        saved_sheet = saved_snap.get("by_sheet", {}).get(sheet_name)
        if not isinstance(saved_sheet, dict):
            continue
        open_default = open_sheet.get("default_look")
        saved_default = saved_sheet.get("default_look")
        if isinstance(open_default, dict) and isinstance(saved_default, dict):
            for field, open_val in open_default.items():
                saved_val = saved_default.get(field)
                key = (field, open_val)
                if key in look_maps and look_maps[key] != saved_val:
                    look_conflict.add(key)
                else:
                    look_maps[key] = saved_val
        for addr, open_cell in open_sheet.get("cells", {}).items():
            saved_cell = saved_sheet.get("cells", {}).get(addr)
            if saved_cell is None:
                continue
            for field, open_val in open_cell["look"].items():
                saved_val = saved_cell["look"].get(field)
                key = (field, open_val)
                if key in look_maps and look_maps[key] != saved_val:
                    look_conflict.add(key)
                else:
                    look_maps[key] = saved_val
        saved_val = {item["cell"]: item for item in saved_sheet.get("validation", [])}
        for item in open_sheet.get("validation", []):
            other = saved_val.get(item["cell"])
            if other is None or other["operator"] == item["operator"]:
                continue
            if item["operator"] in op_maps and op_maps[item["operator"]] != other["operator"]:
                op_conflict.add(item["operator"])
            else:
                op_maps[item["operator"]] = other["operator"]
        open_cf = open_sheet.get("conditional", [])
        saved_cf = saved_sheet.get("conditional", [])
        if len(open_cf) == len(saved_cf):
            for open_item, saved_item in zip(open_cf, saved_cf):
                for open_rule, saved_rule in zip(open_item.get("rules", []), saved_item.get("rules", [])):
                    if "style" in open_rule and open_rule.get("style") != saved_rule.get("style"):
                        key = ("cf_style", open_rule.get("style"))
                        if key in look_maps and look_maps[key] != saved_rule.get("style"):
                            look_conflict.add(key)
                        else:
                            look_maps[key] = saved_rule.get("style")
                    # Conditional-format <dxf> styles in .xlsx omit an inherited Default-style
                    # font theme, so a reloaded style carries CharColorTheme=-1 instead of 0.
                    open_sl = open_rule.get("style_look")
                    saved_sl = saved_rule.get("style_look")
                    if isinstance(open_sl, dict) and isinstance(saved_sl, dict) and "CharColorTheme" in open_sl:
                        open_val = open_sl["CharColorTheme"]
                        saved_val = saved_sl.get("CharColorTheme")
                        sl_key = ("cf_style_look.CharColorTheme", open_val)
                        if sl_key in look_maps and look_maps[sl_key] != saved_val:
                            look_conflict.add(sl_key)
                        else:
                            look_maps[sl_key] = saved_val
    for key in look_conflict:
        look_maps.pop(key, None)
    for key in op_conflict:
        op_maps.pop(key, None)
    return look_maps, op_maps


def _align_open_to_saved(
    snap: CalcSnap, look_maps: dict[tuple[str, Any], Any], op_maps: dict[Any, Any], *, is_xlsx: bool
) -> CalcSnap:
    aligned = copy.deepcopy(snap)
    for sheet in aligned.get("by_sheet", {}).values():
        default_look = sheet.get("default_look")
        if isinstance(default_look, dict):
            for field, value in list(default_look.items()):
                mapped = look_maps.get((field, value))
                if mapped is not None:
                    default_look[field] = mapped
        for cell in sheet.get("cells", {}).values():
            look = cell["look"]
            for field, value in list(look.items()):
                mapped = look_maps.get((field, value))
                if mapped is not None:
                    look[field] = mapped
            # .xlsx reload stores a sheet-qualified reference as =$Sheet.A1 even
            # when the open formula was =Sheet.A1.
            if is_xlsx:
                cell["formula"] = _dollar_sheet_refs(str(cell["formula"]))
            runs = cell.get("runs")
            if runs:
                mapped_runs = []
                for run in runs:
                    parts = list(run)
                    # runs are (text, weight, posture, link, CharColor, CharHeight, CharFontName, ...)
                    if len(parts) > 6:
                        mapped_font = look_maps.get(("CharFontName", parts[6]))
                        if mapped_font is not None:
                            parts[6] = mapped_font
                    mapped_runs.append(tuple(parts))
                cell["runs"] = mapped_runs
        for item in sheet.get("validation", []):
            mapped = op_maps.get(item["operator"])
            if mapped is not None:
                item["operator"] = mapped
        for item in sheet.get("conditional", []):
            for rule in item.get("rules", []):
                mapped = look_maps.get(("cf_style", rule.get("style")))
                if mapped is not None:
                    rule["style"] = mapped
                sl = rule.get("style_look")
                if isinstance(sl, dict) and "CharColorTheme" in sl:
                    sl_mapped = look_maps.get(("cf_style_look.CharColorTheme", sl["CharColorTheme"]))
                    if sl_mapped is not None:
                        sl["CharColorTheme"] = sl_mapped
    return aligned


def _chart_name_map(open_snap: CalcSnap, saved_snap: CalcSnap) -> dict[tuple[str, str], str]:
    """Map open chart names to saved names when a sheet has the same chart count on both sides."""
    mapping: dict[tuple[str, str], str] = {}
    for sheet_name, open_sheet in open_snap.get("by_sheet", {}).items():
        saved_sheet = saved_snap.get("by_sheet", {}).get(sheet_name)
        if not isinstance(saved_sheet, dict):
            continue
        open_charts = open_sheet.get("charts", [])
        saved_charts = saved_sheet.get("charts", [])
        if len(open_charts) != len(saved_charts):
            continue
        for open_chart, saved_chart in zip(open_charts, saved_charts):
            mapping[(sheet_name, str(open_chart["name"]))] = str(saved_chart["name"])
    return mapping


def _align_chart_names(snap: CalcSnap, mapping: dict[tuple[str, str], str]) -> CalcSnap:
    aligned = copy.deepcopy(snap)
    for sheet_name, sheet in aligned.get("by_sheet", {}).items():
        charts = []
        for chart in sheet.get("charts", []):
            renamed = mapping.get((sheet_name, str(chart["name"])))
            charts.append({**chart, "name": renamed} if renamed is not None else chart)
        charts.sort(key=lambda item: item["name"])
        sheet["charts"] = charts
    return aligned


_NAME_ERROR = 525  # #NAME?; .xlsx reload reports a broken #ref! token this way


def _normalize_broken_refs(snap: CalcSnap) -> CalcSnap:
    """LibreOffice rewrites a #REF! formula on save; the cell is broken on both sides.

    ``.xlsx`` reload stores ``#REF!`` as ``#ref!``, which Calc reports as #NAME?.
    A formula that only reads such a cell also comes back as #NAME?.
    """
    out = copy.deepcopy(snap)
    for sheet in out.get("by_sheet", {}).values():
        for cell in sheet.get("cells", {}).values():
            if cell["type"] != "FORMULA":
                continue
            formula = re.sub(r'"[^"]*"', "", str(cell["formula"]))
            broken = "#REF!" in formula.upper()
            if broken:
                cell["formula"] = "=#REF!"
            if broken or cell.get("error") in (_REF_ERROR, _NAME_ERROR):
                cell["error"] = _REF_ERROR
                cell["shown"] = "#REF!"
    return out


def _has_xlsx_cf_style(snap: CalcSnap) -> bool:
    """True when any conditional rule carries a synthetic .xlsx style name (``ConditionalStyle_N``).

    An ``.ods`` file that already has those style names stays ``.ods`` when the save format is known.
    """
    for sheet in snap.get("by_sheet", {}).values():
        for item in sheet.get("conditional", []):
            for rule in item.get("rules", []):
                style = rule.get("style")
                if isinstance(style, str) and _XLSX_CF_STYLE_RE.match(style):
                    return True
    return False


def _strip_cf_style_names(snap: CalcSnap) -> None:
    """Replace rule ``style`` names with a placeholder when comparing against an .xlsx save that renumbers them."""
    for sheet in snap.get("by_sheet", {}).values():
        for item in sheet.get("conditional", []):
            for rule in item.get("rules", []):
                if rule.get("style"):
                    rule["style"] = "<cf_style>"


def _xlsx_border_class(width: int) -> str:
    """Map a Calc border width (1/100 mm) to its Excel/OOXML width class.

    OOXML border export quantizes widths in twips against EXC_BORDER_* thresholds
    (sc/source/filter/excel/xestyle.cxx:1683-1692, sc/source/filter/inc/xlconst.hxx:248-251)
    and reloads fixed API_LINE_* widths (sc/source/filter/inc/stylesbuffer.hxx:63-67).
    """
    if width <= 0:
        return "none"
    twips = round(width * 1440 / 2540)
    if twips < 15:
        return "hair"
    if twips < 35:
        return "thin"
    if twips < 50:
        return "medium"
    return "thick"


def _normalize_rich_cell_looks(
    open_0: CalcSnap,
    open_1: CalcSnap,
    saved_0: CalcSnap,
    saved_1: CalcSnap,
    *,
    is_xlsx: bool,
) -> None:
    """Compare rich-text cells by their ``runs`` where LibreOffice fills missing cell-level fonts.

    Cells with multiple styled portions leave cell-level ``CharFontName`` empty while open and
    reload the sheet default font on save, so ignore saved ``CharFontName`` only when the same
    cell's open ``CharFontName`` is ``''``. On ``.xlsx``, also omit cell-level ``CharWeight``
    and ``CharPosture`` because ``runs`` carries both and ``.xlsx`` promotes the first run.
    """
    if is_xlsx:
        for snap in (open_0, open_1, saved_0, saved_1):
            for sheet in snap.get("by_sheet", {}).values():
                for cell in sheet.get("cells", {}).values():
                    if cell.get("runs"):
                        # Cells from one format group share a look dict in the snapshot; copy before mutating.
                        cell["look"] = {k: v for k, v in cell["look"].items() if k not in ("CharWeight", "CharPosture")}

    for o_snap, s_snap in ((open_0, saved_0), (open_1, saved_1)):
        for sheet_name, o_sheet in o_snap.get("by_sheet", {}).items():
            s_sheet = s_snap.get("by_sheet", {}).get(sheet_name)
            if not isinstance(s_sheet, dict):
                continue
            s_cells = s_sheet.get("cells", {})
            for addr, o_cell in o_sheet.get("cells", {}).items():
                if o_cell.get("runs") and o_cell["look"].get("CharFontName") == "":
                    s_cell = s_cells.get(addr)
                    if s_cell is not None and s_cell.get("runs"):
                        o_cell["look"] = {k: v for k, v in o_cell["look"].items() if k != "CharFontName"}
                        s_cell["look"] = {k: v for k, v in s_cell["look"].items() if k != "CharFontName"}


def _covered_merge_addrs(merges: Sequence[str]) -> set[str]:
    """Return every A1 cell inside *merges* except each merge's top-left cell."""
    covered: set[str] = set()
    for label in merges:
        (start_col, start_row), (end_col, end_row) = parse_range_string(label)
        for row in range(start_row, end_row + 1):
            for col in range(start_col, end_col + 1):
                if col != start_col or row != start_row:
                    covered.add(format_address(col, row))
    return covered


def _normalize_xlsx_filter_fields(
    fields: Sequence[dict[str, Any]],
    cells: dict[str, Any] | None = None,
    start_col: int = 0,
) -> None:
    """Compare numeric filter strings as numbers, including formatted texts such as ``'16,002'``."""
    for item in fields:
        if item.get("numeric") or not isinstance(item.get("value"), str):
            continue
        text = item["value"].strip()
        if not text:
            continue
        try:
            num = float(text)
        except ValueError:
            num = None
        if num is not None and math.isfinite(num):
            item["numeric"] = True
            item["value"] = num
            continue
        if cells is None:
            continue
        # A formatted number reloads as its shown text. Match that text in the
        # filtered column and compare the cell's number.
        col = start_col + int(item.get("field", 0))
        for addr, cell in cells.items():
            cell_col, _row = parse_address(addr)
            if cell_col != col:
                continue
            if str(cell.get("shown", "")) == text and isinstance(cell.get("data"), (int, float)):
                item["numeric"] = True
                item["value"] = cell["data"]
                break


def _normalize_xlsx_pivot_fields(pivots: Sequence[dict[str, Any]]) -> None:
    """Normalize ``.xlsx`` pivot fields whose OOXML representation differs without changing the table."""
    for pivot in pivots:
        for field in pivot.get("fields", ()):
            orient = field.get("orientation")
            func = str(field.get("function", ""))
            if orient == "HIDDEN" and func in ("AUTO", "NONE"):
                field["function"] = "NONE"
            elif orient == "DATA":
                prefix = _XLSX_PIVOT_FUNC_PREFIXES.get(func)
                name = str(field.get("name", ""))
                if prefix and name.startswith(prefix):
                    field["name"] = name[len(prefix) :]


def _normalize_xlsx_snap(snap: CalcSnap, *, is_open: bool) -> None:
    """Apply per-snapshot ``.xlsx`` format normalizations before save-diffing."""
    _strip_cf_style_names(snap)
    for sheet in snap.get("by_sheet", {}).values():
        sheet.pop("filtered_rows", None)
        covered = _covered_merge_addrs(sheet.get("merges", ()))
        if covered:
            cells = sheet.get("cells", {})
            for addr in covered:
                cell = cells.get(addr)
                if cell is None:
                    continue
                if cell.get("type") == "EMPTY":
                    del cells[addr]
                    continue
                # A covered filled cell takes the merge's top-left look and shown text on .xlsx reload.
                cell["look"] = {}
                cell["shown"] = ""
        for cell in sheet.get("cells", {}).values():
            # Cells from one format group share a look dict in the snapshot; copy before mutating.
            look = dict(cell["look"])
            if "borders" in look:
                look["borders"] = tuple((_xlsx_border_class(int(w)), int(c)) for w, c in look["borders"])
            if is_open and "\n" in str(cell.get("shown", "")):
                # OOXML export forces wrapText=1 on cells containing line breaks
                # (sc/source/filter/excel/xestyle.cxx:1517, XclExpCellAlign::FillFromItemSet).
                look["IsTextWrapped"] = True
            cell["look"] = look
        filt = sheet.get("filter")
        used = sheet.get("used")
        start_col = 0
        if isinstance(used, str) and used[:1] != "<":
            (start_col, _sr), (_ec, _er) = parse_range_string(used)
        if isinstance(filt, dict) and isinstance(filt.get("fields"), list):
            _normalize_xlsx_filter_fields(filt["fields"], sheet.get("cells", {}), start_col)
        pivots = sheet.get("pivots", ())
        for pivot in pivots:
            if isinstance(pivot.get("filter"), list):
                _normalize_xlsx_filter_fields(pivot["filter"])
        _normalize_xlsx_pivot_fields(pivots)
    for db in snap.get("databases", ()):
        if isinstance(db.get("fields"), list):
            area = db.get("area")
            start_col = int(area[1]) if isinstance(area, tuple) and len(area) > 1 else 0
            sheet_name = area[0] if isinstance(area, tuple) else None
            cells = snap.get("by_sheet", {}).get(sheet_name, {}).get("cells", {}) if sheet_name else None
            _normalize_xlsx_filter_fields(db["fields"], cells, start_col)


def _normalize_xlsx_pair(open_0: CalcSnap, open_1: CalcSnap, saved_0: CalcSnap, saved_1: CalcSnap) -> None:
    """Apply cross-snapshot ``.xlsx`` tolerances (column width rounding, wrapped merge row height, shape anchor shift)."""
    for o_snap, s_snap in ((open_0, saved_0), (open_1, saved_1)):
        for sheet_name, s_sheet in s_snap.get("by_sheet", {}).items():
            o_sheet = o_snap.get("by_sheet", {}).get(sheet_name)
            if not isinstance(o_sheet, dict):
                continue
            o_widths = dict(o_sheet.get("col_widths", ()))
            s_sheet["col_widths"] = [
                (col, o_widths[col] if col in o_widths and abs(w - o_widths[col]) <= _XLSX_COL_WIDTH_TOLERANCE else w)
                for col, w in s_sheet.get("col_widths", ())
            ]

    for sheet_name, o1_sheet in open_1.get("by_sheet", {}).items():
        o0_sheet = open_0.get("by_sheet", {}).get(sheet_name)
        s0_sheet = saved_0.get("by_sheet", {}).get(sheet_name)
        s1_sheet = saved_1.get("by_sheet", {}).get(sheet_name)
        if not all(isinstance(s, dict) for s in (o0_sheet, s0_sheet, s1_sheet)):
            continue
        assert isinstance(o0_sheet, dict) and isinstance(s0_sheet, dict) and isinstance(s1_sheet, dict)

        # OOXML export forces customHeight=1 on rows containing a wrapped merged base cell
        # (sc/source/filter/excel/xetable.cxx:2174-2175, XclExpRow::InsertCell).
        o1_cells = o1_sheet.get("cells", {})
        wrapped_merge_rows: set[int] = set()
        for label in o1_sheet.get("merges", ()):
            (sc, sr), _end = parse_range_string(label)
            if o1_cells.get(format_address(sc, sr), {}).get("look", {}).get("IsTextWrapped") is True:
                wrapped_merge_rows.add(sr)
        if wrapped_merge_rows:
            o0_h = dict(o0_sheet.get("row_heights", ()))
            o1_h = dict(o1_sheet.get("row_heights", ()))
            s0_h = dict(s0_sheet.get("row_heights", ()))
            s1_sheet["row_heights"] = [
                (
                    r,
                    None
                    if r in wrapped_merge_rows and o0_h.get(r) is None and o1_h.get(r) is None and s0_h.get(r) is None and h is not None
                    else h,
                )
                for r, h in s1_sheet.get("row_heights", ())
            ]

        # When an untouched page-anchored shape sits below an optimal-height row whose rich-text
        # content changed, OOXML re-anchors it against font metrics that differ on Arial reload.
        o0_shapes = o0_sheet.get("shapes", [])
        o1_shapes = o1_sheet.get("shapes", [])
        s0_shapes = s0_sheet.get("shapes", [])
        s1_shapes = s1_sheet.get("shapes", [])
        if o0_shapes == o1_shapes and len(s0_shapes) == len(s1_shapes) == len(o0_shapes):
            o0_cells = o0_sheet.get("cells", {})
            opt_rows = {r for r, h in o1_sheet.get("row_heights", ()) if h is None}
            changed_rich_rows: set[int] = set()
            for addr in set(o0_cells) | set(o1_cells):
                c0, c1 = o0_cells.get(addr), o1_cells.get(addr)
                if c0 != c1 and ((c0 and c0.get("runs")) or (c1 and c1.get("runs"))):
                    row = parse_address(addr)[1]
                    if row in opt_rows:
                        changed_rich_rows.add(row)
            if changed_rich_rows:
                for o1_shp, s0_shp, s1_shp in zip(o1_shapes, s0_shapes, s1_shapes):
                    a0, a1 = s0_shp.get("anchor"), s1_shp.get("anchor")
                    if o1_shp.get("anchor") is not None or a0 is None or a1 is None or a0[1] == a1[1]:
                        continue
                    above = sum(1 for r in changed_rich_rows if r < max(a0[1], a1[1]))
                    if (
                        above > 0
                        and s0_shp["place"][0] == s1_shp["place"][0]
                        and s0_shp["size"] == s1_shp["size"]
                        and abs(s1_shp["place"][1] - s0_shp["place"][1]) <= _XLSX_RICH_ROW_SHAPE_Y_TOL * above
                    ):
                        s1_shp["place"] = s0_shp["place"]

    for snap in (open_0, open_1, saved_0, saved_1):
        for sheet in snap.get("by_sheet", {}).values():
            for shape in sheet.get("shapes", []):
                shape.pop("anchor", None)


def _pivot_header_texts(snap: CalcSnap, source: tuple[Any, ...]) -> tuple[str, ...]:
    """Shown text of each header cell in a pivot table's source range."""
    src_sheet, start_col, start_row, end_col, _end_row = source
    cells = snap.get("by_sheet", {}).get(src_sheet, {}).get("cells", {})
    return tuple(
        str(cells.get(format_address(col, int(start_row)), {}).get("shown", ""))
        for col in range(int(start_col), int(end_col) + 1)
    )


def _find_pivot(snap: CalcSnap, sheet_name: str, pivot_name: str) -> tuple[str, dict[str, Any]] | None:
    """Locate *pivot_name* on *sheet_name* (or across sheets if its host sheet was renamed)."""
    by_sheet = snap.get("by_sheet", {})
    if sheet_name in by_sheet:
        for pivot in by_sheet[sheet_name].get("pivots", []):
            if pivot.get("name") == pivot_name:
                return sheet_name, pivot
        return None
    for other_name, sheet in by_sheet.items():
        for pivot in sheet.get("pivots", []):
            if pivot.get("name") == pivot_name:
                return other_name, pivot
    return None


def _strip_edited_pivot_fields(open_0: CalcSnap, open_1: CalcSnap, saved_0: CalcSnap, saved_1: CalcSnap) -> None:
    """Drop ``fields`` for any pivot table whose source header text changed between *open_0* and *open_1*.

    After saving and reloading, LibreOffice rebuilds pivot fields from the edited header row
    under the new name (or drops the old field), while the unrefreshed open pivot still holds
    the old field name.
    """
    for sheet_name, open_sheet_1 in open_1.get("by_sheet", {}).items():
        for pivot_1 in open_sheet_1.get("pivots", []):
            pivot_name = str(pivot_1["name"])
            found_0 = _find_pivot(open_0, sheet_name, pivot_name)
            if found_0 is None:
                continue
            sheet_0_name, pivot_0 = found_0
            if _pivot_header_texts(open_0, pivot_0["source"]) == _pivot_header_texts(open_1, pivot_1["source"]):
                continue
            pivot_0.pop("fields", None)
            pivot_1.pop("fields", None)
            for snap, s_name in ((saved_0, sheet_0_name), (saved_1, sheet_name)):
                hit = _find_pivot(snap, s_name, pivot_name)
                if hit is not None:
                    hit[1].pop("fields", None)


def _is_xlsx_save(saved_0: CalcSnap, saved_1: CalcSnap) -> bool:
    """True when the saved pair comes from an ``.xlsx`` reload."""
    if saved_0.get("format") == ".xlsx" or saved_1.get("format") == ".xlsx":
        return True
    if _has_xlsx_cf_style(saved_0) or _has_xlsx_cf_style(saved_1):
        return True
    for snap in (saved_0, saved_1):
        names = snap.get("names", [])
        if any(_xlsx_builtin_name(str(item["name"])) for item in names):
            return True
        if names and not any("base" in item for item in names):
            return True
    return False


def _round_xlsx_floats(snap: CalcSnap) -> None:
    """``.xlsx`` stores about 15 significant digits, so last-bit time values must compare equal."""
    for sheet in snap.get("by_sheet", {}).values():
        for cell in sheet.get("cells", {}).values():
            data = cell.get("data")
            if isinstance(data, float) and math.isfinite(data):
                cell["data"] = float(f"{data:.15g}")


def _normalize_ods_filters(snap: CalcSnap) -> None:
    """``.ods`` reload can also store a numeric filter criterion as text."""
    for sheet in snap.get("by_sheet", {}).values():
        filt = sheet.get("filter")
        used = sheet.get("used")
        start_col = 0
        if isinstance(used, str) and used[:1] != "<":
            (start_col, _sr), (_ec, _er) = parse_range_string(used)
        if isinstance(filt, dict) and isinstance(filt.get("fields"), list):
            _normalize_xlsx_filter_fields(filt["fields"], sheet.get("cells", {}), start_col)
        for pivot in sheet.get("pivots", ()):
            if isinstance(pivot.get("filter"), list):
                _normalize_xlsx_filter_fields(pivot["filter"])
    for db in snap.get("databases", ()):
        if isinstance(db.get("fields"), list):
            area = db.get("area")
            start_col = int(area[1]) if isinstance(area, tuple) and len(area) > 1 else 0
            sheet_name = area[0] if isinstance(area, tuple) else None
            cells = snap.get("by_sheet", {}).get(sheet_name, {}).get("cells", {}) if sheet_name else None
            _normalize_xlsx_filter_fields(db["fields"], cells, start_col)


def calc_save_differences(history: list[CalcSnap], initial_saved: CalcSnap, final_saved: CalcSnap, _fmt: str = "") -> list[str]:
    """Compare the saved-file delta against the open-document delta, using the unedited saved copy as the baseline."""
    diffs: list[str] = []
    open_0 = _normalize_broken_refs(history[0])
    open_1 = _normalize_broken_refs(history[-1])
    saved_0 = _normalize_broken_refs(initial_saved)
    saved_1 = _normalize_broken_refs(final_saved)
    is_xlsx = _fmt == ".xlsx" if _fmt else _is_xlsx_save(saved_0, saved_1)
    for snap in (open_0, open_1, saved_0, saved_1):
        snap.pop("format", None)
        snap.pop("file_problems", None)
        # Excel built-in names exist only after an .xlsx reload; drop them on every side.
        snap["names"] = [item for item in snap["names"] if not _xlsx_builtin_name(str(item["name"]))]
    # An .xlsx snapshot omits named-range base/flags and pivot output rows; leave them out of the open side too.
    saved_names = [*saved_0["names"], *saved_1["names"]]
    strip_base = is_xlsx or (bool(saved_names) and not any("base" in item for item in saved_names))
    strip_flags = bool(saved_names) and not any("flags" in item for item in saved_names)
    saved_pivots = [
        p for snap in (saved_0, saved_1) for s in snap.get("by_sheet", {}).values() for p in s.get("pivots", [])
    ]
    strip_pivot_output = bool(saved_pivots) and not any("output" in p for p in saved_pivots)
    if strip_base or strip_flags or strip_pivot_output:
        open_0 = _strip_xlsx_only_fields(
            open_0, strip_base=strip_base, strip_flags=strip_flags, strip_pivot_output=strip_pivot_output
        )
        open_1 = _strip_xlsx_only_fields(
            open_1, strip_base=strip_base, strip_flags=strip_flags, strip_pivot_output=strip_pivot_output
        )
    _normalize_rich_cell_looks(open_0, open_1, saved_0, saved_1, is_xlsx=is_xlsx)
    if is_xlsx:
        # .xlsx reload numbers conditional styles anew on each save, marks hidden rows as filtered only
        # inside the autofilter range (sc/source/filter/oox/worksheethelper.cxx:1268-1281), quantizes
        # border widths to Excel classes, copies merged top-left styles onto covered empty cells,
        # wraps cells with line breaks, reloads numeric filters as strings, normalizes unused/data
        # pivot fields, rounds column widths by <=2, and shifts cell-anchored chart/shape anchors.
        for snap, is_open in ((open_0, True), (open_1, True), (saved_0, False), (saved_1, False)):
            _normalize_xlsx_snap(snap, is_open=is_open)
            _round_xlsx_floats(snap)
        _normalize_xlsx_pair(open_0, open_1, saved_0, saved_1)
    else:
        for snap in (open_0, open_1, saved_0, saved_1):
            _normalize_ods_filters(snap)
    _strip_edited_pivot_fields(open_0, open_1, saved_0, saved_1)
    for snap in (open_0, open_1, saved_0, saved_1):
        snap["sheet_order"] = [item["name"] for item in snap["sheets"]]
    look_maps, op_maps = _learn_export_maps(open_0, saved_0)
    open_0 = _align_open_to_saved(open_0, look_maps, op_maps, is_xlsx=is_xlsx)
    open_1 = _align_open_to_saved(open_1, look_maps, op_maps, is_xlsx=is_xlsx)
    # .xlsx reload renames Chart_0 to Object 1; learn that from the unedited saved copy.
    chart_names = _chart_name_map(open_0, saved_0)
    open_0 = _align_chart_names(open_0, chart_names)
    open_1 = _align_chart_names(open_1, chart_names)
    for snap in (open_0, open_1, saved_0, saved_1):
        for sheet_name, sheet in snap.get("by_sheet", {}).items():
            sheet["conditional"] = _conditional_by_cell(sheet.get("conditional", []), sheet_name)
    if not is_xlsx:
        # XMLComplexColorExport::doExport (xmloff/source/text/XMLComplexColorExport.cxx:38-40)
        # omits <loext:char-complex-color> when ThemeColorType::Unknown, so .ods reload re-inherits
        # the Default cell style's CharColorTheme even when an explicit RGB CharColor saved cleanly.
        # Applies to both cell looks and conditional-format style looks.
        for s_name, s1 in open_1.get("by_sheet", {}).items():
            saved_sheet = saved_1.get("by_sheet", {}).get(s_name, {})
            saved_cells = saved_sheet.get("cells", {})
            for addr, c1 in s1.get("cells", {}).items():
                sc1 = saved_cells.get(addr)
                if sc1 is None:
                    continue
                ol1, sl1 = c1.get("look", {}), sc1.get("look", {})
                if (
                    ol1.get("CharColorTheme") == -1
                    and sl1.get("CharColorTheme") == THEME_DARK1
                    and sl1.get("CharColor") == ol1.get("CharColor")
                ):
                    # Cells with one format share a look dictionary, so build a new one for this cell.
                    sc1["look"] = {**sl1, "CharColorTheme": -1}
            saved_cf = saved_sheet.get("conditional", {})
            for addr, o_rules in s1.get("conditional", {}).items():
                s_rules = saved_cf.get(addr)
                if not isinstance(s_rules, list) or len(s_rules) != len(o_rules):
                    continue
                updated_rules: list[dict[str, Any]] | None = None
                for idx, (o_rule, s_rule) in enumerate(zip(o_rules, s_rules)):
                    ol1 = o_rule.get("style_look")
                    sl1 = s_rule.get("style_look")
                    if (
                        isinstance(ol1, dict)
                        and isinstance(sl1, dict)
                        and ol1.get("CharColorTheme") == -1
                        and sl1.get("CharColorTheme") == THEME_DARK1
                        and sl1.get("CharColor") == ol1.get("CharColor")
                    ):
                        if updated_rules is None:
                            updated_rules = list(s_rules)
                        updated_rules[idx] = {**s_rule, "style_look": {**sl1, "CharColorTheme": -1}}
                if updated_rules is not None:
                    saved_cf[addr] = updated_rules
    _save_walk(open_0, open_1, saved_0, saved_1, "", diffs)
    for prob in new_file_problems(initial_saved.get("file_problems", ()), final_saved.get("file_problems", ())):
        diffs.append(f"saved_file: {prob}")
    return diffs


CALC_APP: App[CalcSnap, Allowed] = App(
    doc_type="calc",
    snapshot=calc_snapshot,
    differences=calc_differences,
    save_snapshots=calc_save_snapshots,
    save_differences=calc_save_differences,
    # Calc's undo actions switch the view to the sheet being undone (e.g. ScSimpleUndo::ShowTable,
    # sc/source/ui/undo/undobase.cxx), so rolling back an edit on another sheet may leave that
    # sheet active while every cell, formula, and sheet property must match the baseline.
    undo_allowed=Allowed(active_sheet=True),
    undo_each_step=True,
    live_check=stale_formula_results,
)


def _set_list_validation(cell: Any, formula: str) -> None:
    validation = cell.getPropertyValue("Validation")
    # A plain "LIST" string is ignored and Type stays ANY (TableValidation.idl Type is ValidationType).
    validation.setPropertyValue("Type", uno.Enum("com.sun.star.sheet.ValidationType", "LIST"))
    validation.setFormula1(formula)
    cell.setPropertyValue("Validation", validation)


def build_basic_document(ctx: Any, doc: Any) -> None:
    """Three-sheet workbook with values, formulas, names, filter, merge, CF, validation, chart, pivot, and comments."""
    sheets = doc.getSheets()
    sales = sheets.getByIndex(0)
    sales.setName("Sales")
    if sheets.getCount() == 1:
        sheets.insertNewByName("Costs", 1)
        sheets.insertNewByName("Summary", 2)
    costs = sheets.getByName("Costs")
    summary = sheets.getByName("Summary")

    sales.getCellRangeByName("A1:D1").setFormulaArray((("Item", "Qty", "Price", "Total"),))
    sales.getCellRangeByName("A2").setString("Apples")
    sales.getCellRangeByName("B2").setValue(3)
    sales.getCellRangeByName("C2").setValue(1.5)
    sales.getCellRangeByName("D2").setFormula("=B2*C2")
    sales.getCellRangeByName("A3").setString("Pears")
    sales.getCellRangeByName("B3").setValue(5)
    sales.getCellRangeByName("C3").setValue(2)
    sales.getCellRangeByName("D3").setFormula("=B3*C3")
    sales.getCellRangeByName("A4").setString("Plums")
    sales.getCellRangeByName("B4").setValue(2)
    sales.getCellRangeByName("C4").setValue(3)
    sales.getCellRangeByName("D4").setFormula("=B4*C4")
    sales.getCellRangeByName("E1").setFormula("=SUM(D2:D4)")
    sales.getCellRangeByName("A5").setString("007")
    sales.getCellRangeByName("B5").setFormula("=DATE(2026;1;15)")
    sales.getCellRangeByName("E2:E4").setFormulaArray((("",), ("",), ("",)))
    sales.getCellRangeByName("H2:H4").setArrayFormula("=B2:B4*2")
    sales.getCellRangeByName("I2").setString("Note")
    sales.getCellRangeByName("F1:G1").merge(True)
    sales.getCellRangeByName("F1").setString("Sales board")
    sales.getCellRangeByName("F3:G3").setFormulaArray((("Region", "Score"),))
    sales.getCellRangeByName("F4").setString("East")
    sales.getCellRangeByName("G4").setValue(10)
    sales.getCellRangeByName("F5").setString("West")
    sales.getCellRangeByName("G5").setValue(20)
    sales.getCellRangeByName("F6").setString("East")
    sales.getCellRangeByName("G6").setValue(30)

    costs.getCellRangeByName("A1").setString("Item")
    costs.getCellRangeByName("B1").setString("Cost")
    costs.getCellRangeByName("A2").setString("Apples")
    costs.getCellRangeByName("B2").setValue(0.4)
    costs.getCellRangeByName("A3").setString("Pears")
    costs.getCellRangeByName("B3").setValue(0.6)
    costs.getCellRangeByName("C1").setFormula("=Sales.E1")
    costs.getCellRangeByName("D1").setFormula("=SUM(Sales.D1:E4)")
    costs.getCellRangeByName("B2").setPropertyValue("CharWeight", 150.0)
    costs.getCellRangeByName("B2").setPropertyValue("CellBackColor", 0xFF0000)
    costs.getCellRangeByName("B2").setPropertyValue("IsCellBackgroundTransparent", False)

    summary.getCellRangeByName("A1").setFormula("=Sales.E1")
    summary.getCellRangeByName("A2").setFormula("=Costs.B2+Costs.B3")

    doc.NamedRanges.addNewByName("QtyBlock", "$Sales.$B$2:$B$4", sales.getCellByPosition(0, 0).getCellAddress(), 0)
    sales.NamedRanges.addNewByName("LocalQty", "$Sales.$B$2", sales.getCellByPosition(0, 0).getCellAddress(), 0)

    area = sales.getCellRangeByName("A1:D4").getRangeAddress()
    doc.DatabaseRanges.addNewByName("SalesData", area)
    doc.DatabaseRanges.getByName("SalesData").setPropertyValue("AutoFilter", True)

    sales.getCellRangeByName("A1").setPropertyValue("CharWeight", 150.0)
    sales.getCellRangeByName("C2").setPropertyValue("CellBackColor", 0xFFFF00)
    sales.getCellRangeByName("C2").setPropertyValue("IsCellBackgroundTransparent", False)
    sales.getCellRangeByName("D2").setPropertyValue("CellStyle", "Result")

    # Excel workbooks give the Default cell style black RGB + theme color 1 (Dark1 = 0 in LO's
    # ThemeColorType); also give one cell a theme font color (Accent 1) and one a theme fill (Accent 2).
    theme_ccs = _make_theme_complex_colors(doc, sales, (THEME_DARK1, THEME_ACCENT1, THEME_ACCENT2))
    default_style = doc.getStyleFamilies().getByName("CellStyles").getByName("Default")
    default_style.setPropertyValue("CharColor", 0x000000)
    default_style.setPropertyValue("CharComplexColor", theme_ccs[THEME_DARK1])

    themed_fg = sales.getCellRangeByName("B1")
    themed_fg.setPropertyValue("CharColor", ACCENT1_RGB)
    themed_fg.setPropertyValue("CharComplexColor", theme_ccs[THEME_ACCENT1])

    themed_bg = sales.getCellRangeByName("C1")
    themed_bg.setPropertyValue("CellBackColor", ACCENT2_RGB)
    themed_bg.setPropertyValue("CellBackgroundComplexColor", theme_ccs[THEME_ACCENT2])
    themed_bg.setPropertyValue("IsCellBackgroundTransparent", False)
    sales.getColumns().getByIndex(0).Width = 4000
    sales.getRows().getByIndex(9).IsVisible = False
    print_area = sales.getCellRangeByName("A1:D4").getRangeAddress()
    sales.setPrintAreas((print_area,))
    _set_list_validation(sales.getCellRangeByName("A2"), '"Apples";"Pears";"Plums"')

    TestingFactory.execute_tool(
        doc, ctx, "conditional_formatting_add",
        {"range": ["Sales.B2:B4"], "operator": "GREATER", "formula1": "4", "style": "Result"},
        doc_type="calc",
    )
    TestingFactory.execute_tool(
        doc, ctx, "chart_upsert",
        {"data_range": "Sales.A1:B4", "chart_type": "bar"},
        doc_type="calc",
    )
    TestingFactory.execute_tool(
        doc, ctx, "pivot_table_create",
        {
            "name": "SalesPivot",
            "source_range": "A1:D4",
            "source_sheet": "Sales",
            "destination_sheet": "Summary",
            "destination_cell": "C1",
            "row_fields": ["Item"],
            "column_fields": [],
            "data_fields": ["Total"],
            "page_fields": [],
        },
        doc_type="calc",
    )
    TestingFactory.execute_tool(
        doc, ctx, "sheet_apply_filter",
        {"range": ["Sales.F3:G6"], "has_header": True, "criteria": [{"field": 0, "operator": "EQUAL", "value": "East"}]},
        doc_type="calc",
    )
    sales.getAnnotations().insertNew(sales.getCellByPosition(0, 1).getCellAddress(), "Check apples")
    costs.getAnnotations().insertNew(costs.getCellByPosition(1, 1).getCellAddress(), "Cost note")
    doc.calculateAll()
    doc.getUndoManager().clear()


def qualify(sheet: str, addr: str) -> str:
    return f"{quote_sheet_name(sheet)}.{addr}"


def _sheet_names(view: CalcSnap) -> set[str]:
    return {item["name"] for item in view["sheets"]}


def merged_addrs(labels: list[str]) -> set[str]:
    occupied: set[str] = set()
    for label in labels:
        (start_col, start_row), (end_col, end_row) = parse_range_string(label)
        for row in range(start_row, end_row + 1):
            for col in range(start_col, end_col + 1):
                occupied.add(format_address(col, row))
    return occupied


def occupied_addrs(sheet_body: dict[str, Any]) -> set[str]:
    """Return every A1 address on *sheet_body* covered by a populated cell or merge."""
    return set(sheet_body["cells"]) | merged_addrs(sheet_body["merges"])


def empty_cell(view: CalcSnap, sheet: str) -> str | None:
    body = view["by_sheet"][sheet]
    occupied = occupied_addrs(body)
    blocked_rows = set(body["hidden_rows"]) | set(body["filtered_rows"])
    for row in range(1, 12):
        if (row - 1) in blocked_rows:
            continue
        for col in range(0, 10):
            addr = format_address(col, row - 1)
            if addr not in occupied:
                return addr
    return None


def value_cells(view: CalcSnap) -> list[tuple[str, str, Any]]:
    found = []
    for sheet, body in view["by_sheet"].items():
        if sheet == "Summary":
            continue
        for addr, cell in body["cells"].items():
            if cell["type"] == "VALUE" and isinstance(cell["data"], float):
                found.append((sheet, addr, cell["data"]))
    return found


def text_cells(view: CalcSnap) -> list[tuple[str, str, str]]:
    found = []
    for sheet, body in view["by_sheet"].items():
        for addr, cell in body["cells"].items():
            if cell["type"] == "TEXT" and cell["shown"]:
                found.append((sheet, addr, cell["shown"]))
    return found


def _formula_cells(view: CalcSnap) -> list[tuple[str, str, str]]:
    found = []
    for sheet, body in view["by_sheet"].items():
        for addr, cell in body["cells"].items():
            if cell["type"] == "FORMULA" and str(cell["formula"]).startswith("=") and cell.get("array") is None:
                found.append((sheet, addr, cell["formula"]))
    return found


def _make_write_value(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    # Pin the write to Costs.B2 so planted neighbour faults on Sales never land on the edited cell.
    del rng
    costs = view["by_sheet"].get("Costs", {}).get("cells", {}).get("B2")
    if costs is None or costs["type"] != "VALUE":
        return None
    sheet, addr, old = "Costs", "B2", costs["data"]
    new_value = float(int(old) + 4)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["data"] == new_value and cell["type"] == "VALUE"

    return Call(
        args={"range": [qualify(sheet, addr)], "values": new_value},
        allowed=Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed=landed,
    )


def _make_write_block(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet = "Costs"
    if sheet not in view["by_sheet"]:
        return None
    values = [["Kiwi", 1.1], ["Fig", 1.2]]
    targets = [("A2", "Kiwi"), ("B2", 1.1), ("A3", "Fig"), ("B3", 1.2)]
    allowed = frozenset((sheet, addr) for addr, _val in targets)

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        return (
            cells.get("A2", {}).get("shown") == "Kiwi"
            and cells.get("B2", {}).get("data") == 1.1
            and cells.get("A3", {}).get("shown") == "Fig"
            and cells.get("B3", {}).get("data") == 1.2
        )

    return Call(args={"range": ["Costs.A2:B3"], "values": values}, allowed=Allowed(content=allowed, formula_results=True), landed=landed)


def _make_write_text_007(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet = "Sales"
    if sheet not in view["by_sheet"]:
        return None
    addr = empty_cell(view, sheet)
    if addr is None:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["type"] == "TEXT" and cell["shown"] == "007"

    return Call(
        args={"range": [qualify(sheet, addr)], "values": "'007"},
        allowed=Allowed(cells=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_write_date(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet = "Sales"
    if sheet not in view["by_sheet"]:
        return None
    addr = empty_cell(view, sheet)
    if addr is None:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        fmt = "" if cell is None else str(cell["look"]["number_format"])
        return (
            cell is not None
            and cell["type"] == "VALUE"
            and cell["data"] == _DATE_SERIAL_2026_03_01
            and any(token in fmt.upper() for token in ("YY", "DD", "MM"))
        )

    return Call(
        args={"range": [qualify(sheet, addr)], "values": "2026-03-01"},
        allowed=Allowed(cells=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _sales_b2_is_value(view: CalcSnap) -> bool:
    cell = view["by_sheet"].get("Sales", {}).get("cells", {}).get("B2")
    return cell is not None and cell["type"] == "VALUE"


def _make_write_formula(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = _formula_cells(view)
    if not candidates:
        return None
    sheet, addr, _formula = rng.choice(candidates)
    # After a row insert Sales.B2 is the header Qty, so =B2*2 would be an error.
    new_formula = "=B2*2" if sheet == "Sales" and _sales_b2_is_value(view) else "=1+1"

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["formula"] == new_formula

    return Call(
        args={"range": [qualify(sheet, addr)], "values": new_formula},
        allowed=Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed=landed,
    )


def _make_fill_down(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or not _sales_b2_is_value(view):
        return None
    addrs = ("E2", "E3", "E4")
    expected = {"E2": "=B2*2", "E3": "=B3*2", "E4": "=B4*2"}

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"]["Sales"]["cells"]
        return all(cells.get(addr, {}).get("formula") == expected[addr] for addr in addrs)

    return Call(
        args={"range": ["Sales.E2:E4"], "values": "=B2*2"},
        allowed=Allowed(cells=frozenset(("Sales", addr) for addr in addrs), formula_results=True),
        landed=landed,
    )


def _make_clear_range(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sales = view["by_sheet"].get("Sales")
    if sales is None:
        return None
    cell = sales["cells"].get("C2")
    if cell is None or cell["look"]["IsCellBackgroundTransparent"] is True:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        after_cell = after["by_sheet"]["Sales"]["cells"].get("C2")
        return (
            after_cell is not None
            and after_cell["shown"] == ""
            and after_cell["look"]["IsCellBackgroundTransparent"] is False
        )

    return Call(
        args={"range": ["Sales.C2"], "values": ""},
        allowed=Allowed(content=frozenset({("Sales", "C2")}), formula_results=True),
        landed=landed,
    )


def _make_copy_block(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or "Summary" not in view["by_sheet"]:
        return None
    dest = view["by_sheet"]["Summary"]["cells"]
    if any(addr in dest for addr in ("A4", "B4", "A5", "B5")):
        return None
    allowed_cells = frozenset(("Summary", addr) for addr in ("A4", "B4", "A5", "B5"))

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        src = before["by_sheet"]["Sales"]["cells"]
        dst = after["by_sheet"]["Summary"]["cells"]
        pairs = (("A1", "A4"), ("B1", "B4"), ("A2", "A5"), ("B2", "B5"))
        return all(
            dst.get(dest, {}).get("shown") == src.get(origin, {}).get("shown")
            and dst.get(dest, {}).get("data") == src.get(origin, {}).get("data")
            and dst.get(dest, {}).get("look") == src.get(origin, {}).get("look")
            for origin, dest in pairs
        )

    return Call(
        args={"range": ["Summary.A4"], "source": "Sales.A1:B2"},
        allowed=Allowed(
            cells=allowed_cells,
            formula_results=True,
            comments=frozenset({("Summary", "A5")}),
            validation=frozenset({("Summary", "A5")}),
            conditional=allowed_cells,
        ),
        landed=landed,
    )


def pivot_header_cells(view: CalcSnap) -> set[tuple[str, str]]:
    """Return ``(sheet, addr)`` for every header cell of every pivot table's source range."""
    headers: set[tuple[str, str]] = set()
    for body in view["by_sheet"].values():
        for pivot in body["pivots"]:
            src_sheet, start_col, start_row, end_col, _end_row = pivot["source"]
            for col in range(int(start_col), int(end_col) + 1):
                headers.add((str(src_sheet), format_address(col, int(start_row))))
    return headers


def _make_replace_text(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    pivot_headers = pivot_header_cells(view)
    counts: dict[str, list[tuple[str, str]]] = {}
    for sheet, addr, text in text_cells(view):
        counts.setdefault(text, []).append((sheet, addr))
    unique = [
        (text, locs[0])
        for text, locs in counts.items()
        if len(locs) == 1 and text.isalpha() and len(text) >= 4 and locs[0] not in pivot_headers
    ]
    if not unique:
        return None
    text, (sheet, addr) = rng.choice(unique)
    replacement = f"{text}X"

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["shown"] == replacement

    return Call(
        args={"search": text, "replace": replacement, "sheet": sheet},
        allowed=Allowed(content=frozenset({(sheet, addr)}), formula_results=True),
        landed=landed,
    )


def _make_bold(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = [
        (sheet, addr)
        for sheet, addr, _text in text_cells(view)
        if view["by_sheet"][sheet]["cells"][addr]["look"].get("CharWeight", 100.0) <= 100.0
    ]
    if not candidates:
        return None
    sheet, addr = rng.choice(candidates)

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_cell = before["by_sheet"][sheet]["cells"][addr]
        after_cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        if after_cell is None:
            return False
        return after_cell["look"]["CharWeight"] > 100.0 and after_cell["formula"] == before_cell["formula"]

    return Call(
        args={"range": [qualify(sheet, addr)], "bold": True},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_number_format(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = [
        (sheet, addr, val)
        for sheet, addr, val in value_cells(view)
        if view["by_sheet"][sheet]["cells"][addr]["look"]["number_format"] != "0.00"
    ]
    if not candidates:
        return None
    sheet, addr, _val = rng.choice(candidates)

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_cell = before["by_sheet"][sheet]["cells"][addr]
        after_cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        if after_cell is None:
            return False
        return after_cell["data"] == before_cell["data"] and after_cell["look"]["number_format"] == "0.00"

    return Call(
        args={"range": [qualify(sheet, addr)], "number_format": "0.00"},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_merge(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None
    occupied = occupied_addrs(view["by_sheet"]["Sales"])
    pair = None
    # Merging empty cells does not extend the used area, so a pair below it would not appear in the snapshot.
    _start, (_end_col, last_row) = parse_range_string(view["by_sheet"]["Sales"]["used"])
    for row in range(6, min(last_row + 2, 12)):
        left, right = format_address(7, row - 1), format_address(8, row - 1)
        if left not in occupied and right not in occupied:
            pair = (left, right, f"{left}:{right}")
            break
    if pair is None:
        return None
    left, right, label = pair

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        sales = after["by_sheet"]["Sales"]
        return label in sales["merges"] and all(
            sales["cells"].get(addr, {}).get("formula", "") == "" for addr in (left, right)
        )

    return Call(
        args={"range": [f"Sales.{label}"]},
        allowed=Allowed(
            cells=frozenset({("Sales", left), ("Sales", right)}),
            merges=frozenset({("Sales", label)}),
        ),
        landed=landed,
    )


def sales_data(view: CalcSnap) -> tuple[str, int, int, int, int] | None:
    tables = [item for item in view["databases"] if item["name"] == "SalesData"]
    if not tables:
        return None
    sheet, start_col, start_row, end_col, end_row = tables[0]["area"]
    return str(sheet), int(start_col), int(start_row), int(end_col), int(end_row)


def _make_insert_row(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    area = sales_data(view)
    if area is None or area[0] not in view["by_sheet"]:
        return None
    sheet = area[0]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_area = sales_data(before)
        after_area = sales_data(after)
        if before_area is None or after_area is None:
            return False
        return (
            after_area[0] == before_area[0]
            and after_area[1] == before_area[1]
            and after_area[2] == before_area[2] + 1
            and after_area[3] == before_area[3]
            and after_area[4] == before_area[4] + 1
        )

    return Call(
        args={"structure_type": "rows", "start": 1, "count": 1, "sheet": sheet},
        allowed=Allowed(insert_row=(sheet, 0), formula_results=True),
        landed=landed,
    )


def _make_delete_column(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or not view["by_sheet"]["Sales"]["merges"]:
        return None
    # After one delete the first merge starts at column E, and a second delete would remove it.
    (start_col, _start_row), _end = parse_range_string(view["by_sheet"]["Sales"]["merges"][0])
    if start_col <= 4:
        return None

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_merges = before["by_sheet"].get("Sales", {}).get("merges") or []
        after_merges = after["by_sheet"].get("Sales", {}).get("merges") or []
        if not before_merges:
            return False
        (start_col, start_row), (end_col, end_row) = parse_range_string(before_merges[0])
        shifted = format_range(start_col - 1, start_row, end_col - 1, end_row)
        return shifted in after_merges

    return Call(
        args={"structure_type": "columns", "start": "E", "count": 1, "sheet": "Sales", "confirm": True},
        allowed=Allowed(delete_col=("Sales", 4), formula_results=True),
        landed=landed,
    )


def row_signature(cells: dict[str, Any], sheet: str, row: int, start_col: int, end_col: int) -> tuple[Any, ...]:
    parts: list[Any] = []
    for col in range(start_col, end_col + 1):
        cell = cells[format_address(col, row)]
        formula = str(cell["formula"])
        # Row numbers are stored relative to this cell so a moved formula still matches after a sort.
        # Absolute rows stay put, and a text such as Q1 is not a formula.
        if cell["type"] == "FORMULA":
            relative = _rewrite_formula(
                formula, sheet, sheet, lambda col_i, r: (col_i, r - row), keep_absolute_rows=True
            )
        else:
            relative = formula
        parts.extend((relative, cell["shown"], cell["data"], cell["look"]))
    return tuple(parts)


def _make_sort(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    area = sales_data(view)
    if area is None:
        return None
    sheet, start_col, start_row, end_col, end_row = area
    if sheet not in view["by_sheet"] or end_row <= start_row:
        return None
    cells = view["by_sheet"][sheet]["cells"]
    data_rows = range(start_row + 1, end_row + 1)
    qty_col = start_col + 1
    if any(format_address(qty_col, row) not in cells for row in data_rows):
        return None
    addrs = [format_address(col, row) for row in data_rows for col in range(start_col, end_col + 1)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        after_cells = after["by_sheet"].get(sheet, {}).get("cells", {})
        before_cells = before["by_sheet"][sheet]["cells"]
        header = start_row
        if any(
            after_cells.get(format_address(col, header), {}).get("shown")
            != before_cells.get(format_address(col, header), {}).get("shown")
            for col in range(start_col, end_col + 1)
        ):
            return False
        before_rows = sorted(
            (row_signature(before_cells, sheet, row, start_col, end_col) for row in data_rows),
            key=repr,
        )
        after_rows = [row_signature(after_cells, sheet, row, start_col, end_col) for row in data_rows]
        qty_values = [after_cells[format_address(qty_col, row)]["data"] for row in data_rows]
        comments = after["by_sheet"][sheet]["comments"]
        apples_row = next(
            (row for row in data_rows if after_cells.get(format_address(start_col, row), {}).get("shown") == "Apples"),
            None,
        )
        comment_moved = apples_row is not None and any(
            item["cell"] == format_address(start_col, apples_row) and item["text"] == "Check apples"
            for item in comments
        )
        return sorted(after_rows, key=repr) == before_rows and qty_values == sorted(qty_values) and comment_moved

    return Call(
        args={
            "range": [f"{sheet}.{format_range(start_col, start_row, end_col, end_row)}"],
            "sort_column": 1,
            "has_header": True,
        },
        allowed=Allowed(
            cells=frozenset((sheet, addr) for addr in addrs),
            formula_results=True,
            comments=frozenset((sheet, addr) for addr in addrs),
            validation=frozenset((sheet, addr) for addr in addrs),
            sort_rows=(sheet, start_col, start_row + 1, end_col, end_row),
        ),
        landed=landed,
    )


def filter_header_is_region(view: CalcSnap) -> bool:
    sales = view["by_sheet"].get("Sales")
    if sales is None:
        return False
    return sales["cells"].get("F3", {}).get("shown") == "Region"


def _make_filter(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if not filter_header_is_region(view):
        return None
    sales = view["by_sheet"]["Sales"]
    current = sales.get("filter") or {}
    fields = current.get("fields") or []
    if fields and fields[0].get("value") == "West":
        return None
    expected_hidden = [
        r for r in range(3, 6) if sales["cells"].get(format_address(5, r), {}).get("shown") != "West"
    ]

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        in_range = [r for r in after["by_sheet"]["Sales"]["filtered_rows"] if 3 <= r <= 5]
        return in_range == expected_hidden

    return Call(
        args={"range": ["Sales.F3:G6"], "has_header": True, "criteria": [{"field": 0, "operator": "EQUAL", "value": "West"}]},
        allowed=Allowed(filter_rows=("Sales", 3, 5)),
        landed=landed,
    )


def _make_clear_filter(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if not filter_header_is_region(view):
        return None
    sales = view["by_sheet"]["Sales"]
    if not any(3 <= r <= 5 for r in sales["filtered_rows"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return not any(3 <= r <= 5 for r in after["by_sheet"]["Sales"]["filtered_rows"])

    return Call(
        args={"range": ["Sales.F3:G6"], "has_header": True},
        allowed=Allowed(filter_rows=("Sales", 3, 5)),
        landed=landed,
    )


def _make_sheet_create(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    name = f"Extra{rng.randrange(10, 99)}"
    if name in _sheet_names(view):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return name in _sheet_names(after) and not after["by_sheet"][name]["cells"]

    return Call(args={"sheet": name}, allowed=Allowed(sheet_created=name), landed=landed)


def _make_sheet_rename(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    names = _sheet_names(view)
    if "Costs" not in names or "CostsX" in names:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        names_after = _sheet_names(after)
        return "Costs" not in names_after and "CostsX" in names_after

    return Call(
        args={"old_name": "Costs", "new_name": "CostsX"},
        allowed=Allowed(sheet_renamed=("Costs", "CostsX")),
        landed=landed,
    )


def _make_sheet_copy(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    names = _sheet_names(view)
    if "Costs" not in names or "CostsCopy" in names:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return "CostsCopy" in _sheet_names(after)

    return Call(args={"source": "Costs", "new_name": "CostsCopy"}, allowed=Allowed(sheet_copied=("Costs", "CostsCopy")), landed=landed)


def _make_sheet_move(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if len(view["sheets"]) < 2:
        return None
    name = view["sheets"][-1]["name"]
    if view["sheets"][0]["name"] == name:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return after["sheets"][0]["name"] == name

    return Call(args={"sheet": name, "position": 0}, allowed=Allowed(sheet_moved=(name, 0)), landed=landed)


def _make_sheet_delete(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    extras = [item["name"] for item in view["sheets"] if item["name"] not in ("Sales", "Costs", "Summary")]
    if extras:
        target = extras[0]
    elif any(item["name"] == "Summary" for item in view["sheets"]) and len(view["sheets"]) > 1:
        target = "Summary"
    else:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return target not in _sheet_names(after)

    return Call(args={"sheet": target}, allowed=Allowed(sheet_deleted=target), landed=landed)


def _make_add_comment(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    occupied = {(sheet, item["cell"]) for sheet, body in view["by_sheet"].items() for item in body["comments"]}
    candidates = [(sheet, addr) for sheet, addr, _text in text_cells(view) if (sheet, addr) not in occupied]
    if not candidates:
        return None
    sheet, addr = rng.choice(candidates)
    note = f"Note {rng.randrange(100, 999)}"

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_n = sum(len(body["comments"]) for body in before["by_sheet"].values())
        after_comments = [item for body in after["by_sheet"].values() for item in body["comments"]]
        return len(after_comments) == before_n + 1 and any(item["cell"] == addr and item["text"] == note for item in after["by_sheet"][sheet]["comments"])

    return Call(
        args={"cell": qualify(sheet, addr), "text": note},
        allowed=Allowed(comments=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_add_name(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    name = f"EditName{rng.randrange(10, 99)}"
    if any(item["name"] == name for item in view["names"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return any(item["name"] == name and item["content"] == "$Sales.$A$1" for item in after["names"])

    return Call(
        args={"name": name, "content": "$Sales.$A$1"},
        allowed=Allowed(names=frozenset({("global", name)})),
        landed=landed,
    )


WRITE_VALUE = Action("write_value", "write_range", "cells", _make_write_value)
WRITE_BLOCK = Action("write_block", "write_range", "cells", _make_write_block)
WRITE_TEXT_007 = Action("write_text_007", "write_range", "cells", _make_write_text_007)
WRITE_DATE = Action("write_date", "write_range", "cells", _make_write_date)
WRITE_FORMULA = Action("write_formula", "write_range", "cells", _make_write_formula)
FILL_DOWN = Action("fill_down", "write_range", "cells", _make_fill_down)
CLEAR_RANGE = Action("clear_range", "write_range", "cells", _make_clear_range)
COPY_BLOCK = Action("copy_block", "write_range", "cells", _make_copy_block)
REPLACE_TEXT = Action("replace_text", "replace_cells", "cells", _make_replace_text)
SET_BOLD = Action("set_bold", "set_style", "look", _make_bold)
SET_NUMBER_FORMAT = Action("set_number_format", "set_style", "look", _make_number_format)
MERGE_CELLS = Action("merge_cells", "merge_cells", "structure", _make_merge)
INSERT_ROW = Action("insert_row", "insert_structure", "structure", _make_insert_row)
DELETE_COLUMN = Action("delete_column", "delete_structure", "structure", _make_delete_column)
SORT_RANGE = Action("sort_range", "sort_range", "cells", _make_sort)
APPLY_FILTER = Action("apply_filter", "sheet_apply_filter", "filter", _make_filter)
CLEAR_FILTER = Action("clear_filter", "sheet_clear_filter", "filter", _make_clear_filter)
SHEET_CREATE = Action("sheet_create", "sheet_create", "sheets", _make_sheet_create)
SHEET_RENAME = Action("sheet_rename", "sheet_rename", "sheets", _make_sheet_rename)
SHEET_COPY = Action("sheet_copy", "sheet_copy", "sheets", _make_sheet_copy)
SHEET_MOVE = Action("sheet_move", "sheet_move", "sheets", _make_sheet_move)
SHEET_DELETE = Action("sheet_delete", "sheet_delete", "sheets", _make_sheet_delete)
ADD_COMMENT = Action("add_comment", "cell_comment_add", "comments", _make_add_comment)
ADD_NAME = Action("add_name", "named_range_add", "names", _make_add_name)

CALC_ACTIONS: tuple[Action[CalcSnap, Allowed], ...] = (
    WRITE_VALUE,
    WRITE_BLOCK,
    WRITE_TEXT_007,
    WRITE_DATE,
    WRITE_FORMULA,
    FILL_DOWN,
    CLEAR_RANGE,
    COPY_BLOCK,
    REPLACE_TEXT,
    SET_BOLD,
    SET_NUMBER_FORMAT,
    MERGE_CELLS,
    INSERT_ROW,
    DELETE_COLUMN,
    SORT_RANGE,
    APPLY_FILTER,
    CLEAR_FILTER,
    SHEET_CREATE,
    SHEET_RENAME,
    SHEET_COPY,
    SHEET_MOVE,
    SHEET_DELETE,
    ADD_COMMENT,
    ADD_NAME,
)

def reset_basic_calc(ctx: Any, doc: Any) -> None:
    """Reset *doc* to an empty Calc workbook and rebuild the basic three-sheet fixture."""
    reset_native_doc(doc, "calc", ctx)
    build_basic_document(ctx, doc)


@contextmanager
def open_basic_calc(ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
    """Open a visible Calc workbook, build the basic workbook, and yield ``(doc, reset)``."""
    # Visible document: Calc undo for sheet insert/move and filter returns at once with no view
    # (sc/source/ui/undo/undotab.cxx:161-165 ScUndoInsertTab::Undo, 596-600 ScUndoMoveTab::DoChange;
    # sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        def _reset() -> None:
            reset_basic_calc(ctx, doc)

        _reset()
        yield doc, _reset


def sample_calc_snapshot() -> CalcSnap:
    """Pure-Python Calc snapshot for the unit guard, with extra fixture state so every Calc action finds a target without LibreOffice."""

    def look(**overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "CellStyle": "Default",
            "CharFontName": "Liberation Sans",
            "CharHeight": 10.0,
            "CharWeight": 100.0,
            "CharPosture": "NONE",
            "CharUnderline": 0,
            "CharColor": 0,
            "CharColorTheme": THEME_DARK1,
            "CellBackColor": -1,
            "CellBackColorTheme": -1,
            "IsCellBackgroundTransparent": True,
            "HoriJustify": 0,
            "VertJustify": 0,
            "IsTextWrapped": False,
            "borders": ((0, 0), (0, 0), (0, 0), (0, 0)),
            "number_format": "General",
        }
        base.update(overrides)
        return base

    def cell(
        formula: str,
        data: Any,
        shown: str,
        *,
        cell_type: str = "VALUE",
        array: str | None = None,
        **look_overrides: Any,
    ) -> dict[str, Any]:
        return {
            "formula": formula,
            "data": data,
            "type": cell_type,
            "error": 0,
            "shown": shown,
            "array": array,
            "look": look(**look_overrides),
        }

    def empty_sheet(used: str, cells: dict[str, dict[str, Any]], **extra: Any) -> dict[str, Any]:
        sheet: dict[str, Any] = {
            "used": used,
            "cells": cells,
            "merges": [],
            "col_widths": [(0, 4000)],
            "default_width": 2258,
            "row_heights": [(0, None)],
            "hidden_rows": [],
            "filtered_rows": [],
            "hidden_cols": [],
            "default_look": look(),
            "validation": [],
            "print_areas": [],
            "conditional": [],
            "filter": None,
            "comments": [],
            "shapes": [],
            "charts": [],
            "pivots": [],
        }
        sheet.update(extra)
        return sheet

    border_all = ((49, 0), (49, 0), (49, 0), (49, 0))
    sales = empty_sheet(
        "A1:I6",
        {
            "A1": cell("Item", "Item", "Item", cell_type="TEXT", CharWeight=150.0),
            "B1": cell("Qty", "Qty", "Qty", cell_type="TEXT", CharColor=ACCENT1_RGB, CharColorTheme=THEME_ACCENT1),
            "C1": cell(
                "Price",
                "Price",
                "Price",
                cell_type="TEXT",
                CellBackColor=ACCENT2_RGB,
                CellBackColorTheme=THEME_ACCENT2,
                IsCellBackgroundTransparent=False,
            ),
            "D1": cell("Total", "Total", "Total", cell_type="TEXT"),
            "E1": cell("=SUM(D2:D4)", 20.5, "20.5", cell_type="FORMULA"),
            "F1": cell("Sales board", "Sales board", "Sales board", cell_type="TEXT"),
            "A2": cell("Apples", "Apples", "Apples", cell_type="TEXT"),
            "B2": cell("3", 3.0, "3"),
            "C2": cell("1.5", 1.5, "1.5", CellBackColor=0xFFFF00, IsCellBackgroundTransparent=False, number_format="#,##0"),
            "D2": cell("=B2*C2", 4.5, "4.5", cell_type="FORMULA", CellStyle="Result"),
            "H2": cell("{=B2:B4*2}", 6.0, "6", cell_type="FORMULA", array="H2:H4"),
            "I2": cell("Note", "Note", "Note", cell_type="TEXT"),
            "A3": cell("Pears", "Pears", "Pears", cell_type="TEXT"),
            "B3": cell("5", 5.0, "5"),
            "C3": cell("2", 2.0, "2", number_format="0%"),
            "D3": cell("=B3*C3", 10.0, "10", cell_type="FORMULA"),
            "H3": cell("{=B2:B4*2}", 10.0, "10", cell_type="FORMULA", array="H2:H4"),
            "F3": cell("Region", "Region", "Region", cell_type="TEXT"),
            "G3": cell("Score", "Score", "Score", cell_type="TEXT"),
            "A4": cell("Plums", "Plums", "Plums", cell_type="TEXT"),
            "B4": cell("2", 2.0, "2"),
            "C4": cell("3", 3.0, "3"),
            "D4": cell("=B4*C4", 6.0, "6", cell_type="FORMULA"),
            "H4": cell("{=B2:B4*2}", 4.0, "4", cell_type="FORMULA", array="H2:H4"),
            "F4": cell("East", "East", "East", cell_type="TEXT"),
            "G4": cell("10", 10.0, "10"),
            "A5": cell("007", "007", "007", cell_type="TEXT"),
            "F5": cell("West", "West", "West", cell_type="TEXT"),
            "G5": cell("20", 20.0, "20"),
            "F6": cell("East", "East", "East", cell_type="TEXT"),
            "G6": cell("30", 30.0, "30"),
        },
        merges=["F1:G1"],
        hidden_rows=[9],
        filtered_rows=[4],
        conditional=[
            {
                "ranges": ["B2:B4"],
                "rules": [
                    {"type": 0, "operator": 2, "formula1": "4", "formula2": "0", "style": "Result"},
                    {"type": 0, "operator": 4, "formula1": "2", "formula2": "0", "style": "Bad"},
                ],
            }
        ],
        filter={"range": "F3:G6", "has_header": True, "criteria": [(0, "EQUAL", "East")]},
        comments=[{"cell": "A2", "author": "", "text": "Check apples"}],
        charts=[{"name": "Chart_0", "ranges": [("Sales", 0, 0, 1, 3)]}],
    )
    costs = empty_sheet(
        "A1:D3",
        {
            "A1": cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": cell("Cost", "Cost", "Cost", cell_type="TEXT"),
            "C1": cell("=Sales.E1", 20.5, "20.5", cell_type="FORMULA"),
            "D1": cell("=SUM(Sales.D1:E4)", 20.5, "20.5", cell_type="FORMULA"),
            "A2": cell("Apples", "Apples", "Apples", cell_type="TEXT", borders=border_all),
            "B2": cell("0.4", 0.4, "0.4", CharWeight=150.0, CellBackColor=0xFF0000, IsCellBackgroundTransparent=False, borders=border_all),
            "A3": cell("Pears", "Pears", "Pears", cell_type="TEXT", borders=border_all),
            "B3": cell("0.6", 0.6, "0.6", borders=border_all),
        },
        comments=[{"cell": "B2", "author": "", "text": "Cost note"}],
    )
    summary = empty_sheet(
        "A1:A2",
        {
            "A1": cell("=Sales.E1", 20.5, "20.5", cell_type="FORMULA"),
            "A2": cell("=Costs.B2+Costs.B3", 1.0, "1", cell_type="FORMULA"),
        },
        pivots=[
            {
                "name": "SalesPivot",
                "source": ("Sales", 0, 0, 3, 3),
                # Stale 8-row output (vs 3 items + 4 = 7) so pivot_refresh finds a target in the guard.
                "output": ("Summary", 2, 0, 3, 7),
                "fields": [
                    {"name": "Item", "orientation": "ROW", "function": "AUTO"},
                    {"name": "Total", "orientation": "DATA", "function": "SUM"},
                ],
                "filter": [],
            }
        ],
    )
    hidden_sheet = empty_sheet("A1:A1", {})
    protected_sheet = empty_sheet("A1:A1", {})
    return {
        # Active sheet is Costs (not visible[0]) so both sheet_switch and sheet_switch_back find a target.
        "active_sheet": "Costs",
        "sheets": [
            {"name": "Sales", "visible": True, "protected": False},
            {"name": "Costs", "visible": True, "protected": False},
            {"name": "Summary", "visible": True, "protected": False},
            {"name": "HiddenSheet", "visible": False, "protected": False},
            {"name": "ProtectedSheet", "visible": True, "protected": True},
        ],
        "names": [
            {"scope": "global", "name": "QtyBlock", "content": "$Sales.$B$2:$B$4", "base": ("Sales", 0, 0), "flags": 0},
            {"scope": "Sales", "name": "LocalQty", "content": "$Sales.$B$2", "base": ("Sales", 0, 0), "flags": 0},
        ],
        "databases": [{"name": "SalesData", "area": ("Sales", 0, 0, 3, 3), "auto_filter": True}],
        "by_sheet": {
            "Sales": sales,
            "Costs": costs,
            "Summary": summary,
            "HiddenSheet": hidden_sheet,
            "ProtectedSheet": protected_sheet,
        },
    }
