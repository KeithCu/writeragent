# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc application adapter, basic workbook, and starter edit actions for :mod:`tests.edit_checks`."""

from __future__ import annotations

import copy
import random
import re
from dataclasses import dataclass
from typing import Any

import uno
from com.sun.star.sheet.FormulaResult import ERROR as FORMULA_RESULT_ERROR

from plugin.calc.address_utils import (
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
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, App, Call
from tests.writer.doc_builders import reloaded_as
from tests.writer.roundtrip import differences as roundtrip_differences

CalcSnap = dict[str, Any]

_VOLATILE_RE = re.compile(r"\b(NOW|TODAY|RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.IGNORECASE)
_CELL_FLAGS = 1 | 2 | 4 | 16  # VALUE | DATETIME | STRING | FORMULA
_USED_COL_CAP = 64
_USED_ROW_CAP = 256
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
# Sheet-qualified or bare A1 refs inside formulas and named-range contents.
_FORMULA_REF_RE = re.compile(
    r"(?P<prefix>\$?(?:'(?:[^']|'')+'|[A-Za-z_][A-Za-z0-9_]*)\s*[.!])?"
    r"(?P<acol>\$?)(?P<col>[A-Za-z]{1,3})(?P<arow>\$?)(?P<row>[1-9][0-9]{0,6})"
    r"(?![A-Za-z0-9_(])"
)
_SHEET_DOT_RE = re.compile(r"(?<!\$)((?:'(?:[^']|'')+'|[A-Za-z_][A-Za-z0-9_]*))\.")
_REF_ERROR = 524  # formula error code for #REF!, seen live after delete_column
_DATE_SERIAL_2026_03_01 = 46082.0  # LibreOffice epoch 1899-12-30


@dataclass(frozen=True)
class Allowed:
    """What one Calc edit may change in a snapshot."""

    cells: frozenset[tuple[str, str]] = frozenset()
    content: frozenset[tuple[str, str]] = frozenset()
    look: frozenset[tuple[str, str]] = frozenset()
    formula_results: bool = False
    names: frozenset[tuple[str, str]] = frozenset()
    comments: frozenset[tuple[str, str]] = frozenset()
    merges: frozenset[tuple[str, str]] = frozenset()
    validation: frozenset[tuple[str, str]] = frozenset()
    conditional_sheet: str | None = None
    visibility_sheet: str | None = None
    insert_row: tuple[str, int] | None = None
    delete_col: tuple[str, int] | None = None
    sheet_created: str | None = None
    sheet_copied: tuple[str, str] | None = None
    sheet_renamed: tuple[str, str] | None = None
    sheet_moved: tuple[str, int] | None = None
    sheet_deleted: str | None = None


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


def _used_address(sheet: Any) -> tuple[Any, bool]:
    cursor = sheet.createCursor()
    cursor.gotoStartOfUsedArea(False)
    cursor.gotoEndOfUsedArea(True)
    addr = cursor.getRangeAddress()
    cut = False
    # A reload can report a sheet-sized used area; cap so merge and cell walks stay bounded.
    if int(addr.EndColumn) > _USED_COL_CAP:
        addr.EndColumn = _USED_COL_CAP
        cut = True
    if int(addr.EndRow) > _USED_ROW_CAP:
        addr.EndRow = _USED_ROW_CAP
        cut = True
    return addr, cut


def _format_string(doc: Any, key: int, cache: dict[int, str]) -> str:
    if key not in cache:
        cache[key] = str(doc.getNumberFormats().getByKey(key).getPropertyValue("FormatString"))
    return cache[key]


def _border_tuple(cell: Any) -> tuple[Any, ...]:
    border = cell.getPropertyValue("TableBorder2")
    sides = (border.TopLine, border.BottomLine, border.LeftLine, border.RightLine)
    return tuple((int(side.LineWidth), int(side.Color)) for side in sides)


def _protection_tuple(cell: Any) -> tuple[bool, bool, bool, bool]:
    prot = cell.getPropertyValue("CellProtection")
    return (bool(prot.IsLocked), bool(prot.IsFormulaHidden), bool(prot.IsHidden), bool(prot.IsPrintHidden))


def _cell_look(doc: Any, cell: Any, format_cache: dict[int, str]) -> dict[str, Any]:
    look = {name: _enum_value(cell.getPropertyValue(name)) for name in _LOOK_PROPS}
    if look["CellStyle"] == "":
        look["CellStyle"] = "Default"
    look["borders"] = _border_tuple(cell)
    look["protection"] = _protection_tuple(cell)
    look["number_format"] = _format_string(doc, int(cell.getPropertyValue("NumberFormat")), format_cache)
    return look


def _mask_volatile(formula: str, data: Any, shown: str, error: int) -> tuple[Any, str, int]:
    if formula.startswith("=") and _VOLATILE_RE.search(formula):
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
    for item in fd2.getFilterFields2():
        fields.append({
            "field": int(item.Field),
            "operator": int(item.Operator),
            "connection": str(_enum_value(item.Connection)),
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


def _conditional_entries(sheet: Any) -> list[dict[str, Any]]:
    # sheet.ConditionalFormats sees color scales and data bars; the range ConditionalFormat property does not.
    out = []
    for fmt in sheet.ConditionalFormats.getConditionalFormats():
        ranges = [_range_a1(addr) for addr in fmt.getPropertyValue("Range").getRangeAddresses()]
        rules = []
        for idx in range(fmt.getCount()):
            entry = fmt.getByIndex(idx)
            # sheet.ConditionalFormats entries are ConditionFormatEntry services, not TableConditionalEntry.
            rule: dict[str, Any] = {"type": int(entry.getType())}
            if rule["type"] == 0:
                rule["operator"] = int(entry.getPropertyValue("Operator"))
                rule["formula1"] = str(entry.getPropertyValue("Formula1") or "")
                rule["formula2"] = str(entry.getPropertyValue("Formula2") or "")
                rule["style"] = str(entry.getPropertyValue("StyleName") or "")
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


def _scan_rows(sheet: Any, used_end: int) -> tuple[list[Any], list[int], list[int]]:
    rows = sheet.getRows()
    heights: list[Any] = []
    hidden: list[int] = []
    filtered: list[int] = []
    row = 0
    last = used_end
    # Heights stay near the used area; keep walking for a hidden or filtered row past that window.
    height_limit = used_end + 32
    while row <= last or row <= height_limit:
        item = rows.getByIndex(row)
        visible = bool(item.IsVisible)
        is_filtered = bool(item.IsFiltered)
        optimal = bool(item.OptimalHeight)
        if not visible:
            hidden.append(row)
            last = max(last, row)
        if is_filtered:
            filtered.append(row)
            last = max(last, row)
        if not optimal:
            heights.append((row, int(item.Height)))
            last = max(last, row)
        elif row <= used_end:
            heights.append((row, None))
        if row > height_limit and visible and optimal and not is_filtered and row > last:
            break
        row += 1
    quiet = 0
    limit = min(max(row, used_end + 64), 1048575)
    while row <= limit:
        item = rows.getByIndex(row)
        visible = bool(item.IsVisible)
        is_filtered = bool(item.IsFiltered)
        if not visible:
            hidden.append(row)
            quiet = 0
        elif is_filtered:
            filtered.append(row)
            quiet = 0
        else:
            quiet += 1
            if quiet >= 32:
                break
        row += 1
    return heights, hidden, filtered


def _scan_cols(sheet: Any, used_end: int) -> tuple[list[tuple[int, int]], list[int]]:
    cols = sheet.getColumns()
    widths: list[tuple[int, int]] = []
    hidden: list[int] = []
    col = 0
    last = used_end
    default_width = int(cols.getByIndex(min(used_end + 8, 64)).Width)
    width_limit = used_end + 8
    while col <= last or col <= width_limit:
        item = cols.getByIndex(col)
        width = int(item.Width)
        visible = bool(item.IsVisible)
        if not visible:
            hidden.append(col)
            last = max(last, col)
        if width != default_width or not visible:
            widths.append((col, width))
        if col > width_limit and visible and width == default_width and col > last:
            break
        col += 1
    quiet = 0
    limit = min(max(col, used_end + 16), 16383)
    while col <= limit:
        item = cols.getByIndex(col)
        visible = bool(item.IsVisible)
        if not visible:
            hidden.append(col)
            quiet = 0
        else:
            quiet += 1
            if quiet >= 8:
                break
        col += 1
    return widths, hidden


def _validation_entry(cell: Any, col: int, row: int) -> dict[str, Any] | None:
    validation_obj = cell.getPropertyValue("Validation")
    vtype = validation_obj.getPropertyValue("Type")
    if str(_enum_value(vtype)) == "ANY":
        return None
    return {
        "cell": format_address(col, row),
        "type": str(_enum_value(vtype)),
        "formula1": str(validation_obj.getFormula1()),
        "operator": str(_enum_value(validation_obj.getOperator())),
    }


def _sheet_snapshot(doc: Any, sheet: Any, format_cache: dict[int, str], *, materialize_comments: bool) -> dict[str, Any]:
    used, used_cut = _used_address(sheet)
    used_range = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
    formulas = used_range.getFormulaArray()
    data = used_range.getDataArray()
    content = _content_coords(used_range)
    error_cells = _coords_from_query(used_range.queryFormulaCells(FORMULA_RESULT_ERROR))

    look_by_cell: dict[tuple[int, int], dict[str, Any]] = {}
    validation: list[dict[str, Any]] = []
    groups = used_range.getUniqueCellFormatRanges()
    default_look = _cell_look(
        doc, sheet.getCellByPosition(int(used.EndColumn) + 2, int(used.EndRow) + 2), format_cache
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
            cell = sheet.getCellByPosition(col, row)
            formula_text = str(formula)
            raw_data = data[row_off][col_off]
            shown = str(cell.getString())
            error = int(cell.getError()) if (col, row) in error_cells else 0
            raw_data, shown, error = _mask_volatile(formula_text, raw_data, shown, error)
            cells[format_address(col, row)] = {
                "formula": formula_text,
                "data": raw_data,
                "type": str(_enum_value(cell.getType())),
                "error": error,
                "shown": shown,
                "array": _array_extent(sheet, col, row, formula_text) if formula_text.startswith("{") else None,
                "look": look,
            }

    merges: list[str] = []
    seen_merges: set[str] = set()
    merge_coords = set(content) | set(look_by_cell)
    used_cells = (int(used.EndColumn) - int(used.StartColumn) + 1) * (int(used.EndRow) - int(used.StartRow) + 1)
    # Empty merged blocks sit inside a small used area even when the cells have no content.
    if used_cells <= 400:
        for col in range(int(used.StartColumn), int(used.EndColumn) + 1):
            for row in range(int(used.StartRow), int(used.EndRow) + 1):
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
            "name": str(shape.getPropertyValue("Name")),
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
        })
    pivots.sort(key=lambda item: item["name"])
    # Pivot output cells recalculate to #SPILL! or a header label across save/undo; keep the table metadata.
    for pivot in pivots:
        _sheet, start_col, start_row, end_col, end_row = pivot["output"]
        # Page-field rows sit above getOutputRange(); xlsx reload also rewrites C1 between Filter and #SPILL!.
        for row in range(max(0, start_row - 2), end_row + 1):
            for col in range(start_col, end_col + 1):
                cells.pop(format_address(col, row), None)
    for addr, cell in list(cells.items()):
        style = str(cell["look"].get("CellStyle", ""))
        if style.startswith("Pivot Table") or str(cell["shown"]) in {"#SPILL!", "Err:520"}:
            cells.pop(addr, None)

    heights, hidden_rows, filtered_rows = _scan_rows(sheet, int(used.EndRow))
    widths, hidden_cols = _scan_cols(sheet, int(used.EndColumn))
    snap = {
        "used": _range_a1(used),
        "cells": cells,
        "merges": merges,
        "col_widths": widths,
        "row_heights": heights,
        "hidden_rows": hidden_rows,
        "filtered_rows": filtered_rows,
        "hidden_cols": hidden_cols,
        "validation": validation,
        "print_areas": [_addr_tuple(addr, doc) for addr in sheet.getPrintAreas()],
        "conditional": _conditional_entries(sheet),
        "filter": _sheet_filter(sheet, used, filtered_rows=filtered_rows),
        "comments": comments,
        "shapes": shapes,
        "charts": charts,
        "pivots": pivots,
    }
    if used_cut:
        snap["used_cut"] = True
    return snap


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
    return {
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


def _parse_addr(addr: str) -> tuple[int, int]:
    return parse_address(addr)


def _prefix_sheet(prefix: str | None) -> str | None:
    if not prefix:
        return None
    name, _rest = split_sheet_prefix(prefix + "A1")
    return name


def _rewrite_formula(formula: str, formula_sheet: str, edited: str, mapper: Any) -> str:
    def repl(match: re.Match[str]) -> str:
        prefix = match.group("prefix")
        target = _prefix_sheet(prefix) if prefix else formula_sheet
        if target != edited:
            return match.group(0)
        col = column_to_index(match.group("col"))
        row = int(match.group("row")) - 1
        mapped = mapper(col, row)
        if mapped is None:
            return f"{prefix or ''}#REF!{match.group('row')}"
        new_col, new_row = mapped
        return f"{prefix or ''}{match.group('acol')}{index_to_column(new_col)}{match.group('arow')}{new_row + 1}"

    return _FORMULA_REF_RE.sub(repl, formula)


def _shift_addr_label(label: str, mapper: Any) -> str | None:
    (sc, sr), (ec, er) = parse_range_string(label)
    start = mapper(sc, sr)
    end = mapper(ec, er)
    if start is None or end is None:
        return None
    return format_range(start[0], start[1], end[0], end[1], collapse_single=":" not in label)


def _shift_index(index: int, at: int, delta: int) -> int | None:
    if delta < 0 and index == at:
        return None
    if index >= at:
        return index + delta
    return index


def _apply_row_insert(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    """Shift *sheet* down by one row at 0-based *at*, including refs on other sheets."""

    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col, row + 1 if row >= at else row)

    return _apply_structure(snap, sheet, mapper, row_at=at, col_at=None, delta=1)


def _apply_col_delete(snap: CalcSnap, sheet: str, at: int) -> CalcSnap:
    def mapper(col: int, row: int) -> tuple[int, int] | None:
        if col == at:
            return None
        return (col - 1 if col > at else col, row)

    return _apply_structure(snap, sheet, mapper, row_at=None, col_at=at, delta=-1)


def _apply_structure(
    snap: CalcSnap,
    sheet: str,
    mapper: Any,
    *,
    row_at: int | None,
    col_at: int | None,
    delta: int,
) -> CalcSnap:
    out = copy.deepcopy(snap)
    body = out["by_sheet"][sheet]
    new_cells: dict[str, Any] = {}
    for addr, cell in body["cells"].items():
        col, row = _parse_addr(addr)
        mapped = mapper(col, row)
        if mapped is None:
            continue
        moved = dict(cell)
        moved["formula"] = _rewrite_formula(str(cell["formula"]), sheet, sheet, mapper)
        if "#REF!" in str(moved["formula"]) and "#REF!" not in str(cell["formula"]):
            moved["error"] = _REF_ERROR
        if moved.get("array"):
            moved["array"] = _shift_addr_label(str(moved["array"]), mapper)
        new_cells[format_address(*mapped)] = moved
    body["cells"] = new_cells
    body["comments"] = [
        {**item, "cell": format_address(*mapped)}
        for item in body["comments"]
        if (mapped := mapper(*_parse_addr(item["cell"]))) is not None
    ]
    body["validation"] = [
        {**item, "cell": format_address(*mapped)}
        for item in body["validation"]
        if (mapped := mapper(*_parse_addr(item["cell"]))) is not None
    ]
    body["merges"] = [label for item in body["merges"] if (label := _shift_addr_label(item, mapper))]
    new_cf = []
    for item in body["conditional"]:
        ranges = [label for raw in item["ranges"] if (label := _shift_addr_label(raw, mapper))]
        if ranges:
            new_cf.append({**item, "ranges": ranges})
    body["conditional"] = new_cf
    if row_at is not None:
        body["hidden_rows"] = [idx + 1 if idx >= row_at else idx for idx in body["hidden_rows"]]
        body["filtered_rows"] = [idx + 1 if idx >= row_at else idx for idx in body["filtered_rows"]]
        body["row_heights"] = [((idx + 1 if idx >= row_at else idx), height) for idx, height in body["row_heights"]]
        # The inserted row keeps the default height, which the snapshot records as None.
        body["row_heights"].append((row_at, None))
        body["row_heights"].sort()
    if col_at is not None:
        body["hidden_cols"] = [shifted for idx in body["hidden_cols"] if (shifted := _shift_index(idx, col_at, delta)) is not None]
        body["col_widths"] = [
            (shifted, width)
            for idx, width in body["col_widths"]
            if (shifted := _shift_index(idx, col_at, delta)) is not None
        ]
    body["print_areas"] = [_shift_area(area, sheet, mapper) for area in body["print_areas"]]
    body["charts"] = [
        {**chart, "ranges": [_shift_area(area, sheet, mapper) for area in chart["ranges"]]}
        for chart in body["charts"]
    ]
    for other_name, other in out["by_sheet"].items():
        if other_name == sheet:
            continue
        for cell in other["cells"].values():
            old_formula = str(cell["formula"])
            cell["formula"] = _rewrite_formula(old_formula, other_name, sheet, mapper)
            if "#REF!" in str(cell["formula"]) and "#REF!" not in old_formula:
                cell["error"] = _REF_ERROR
        other["charts"] = [
            {**chart, "ranges": [_shift_area(area, sheet, mapper) for area in chart["ranges"]]}
            for chart in other["charts"]
        ]
        other["pivots"] = [
            {
                **pivot,
                "source": _shift_area(pivot["source"], sheet, mapper),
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
            ),
        }
        for item in out["names"]
    ]
    out["databases"] = [
        {**item, "area": _shift_area(item["area"], sheet, mapper)}
        for item in out["databases"]
    ]
    body["used"] = "<shifted>"
    return out


def _shift_area(area: tuple[Any, ...], sheet: str, mapper: Any) -> tuple[Any, ...]:
    name, sc, sr, ec, er = area
    if name != sheet:
        return area
    start = mapper(int(sc), int(sr))
    end = mapper(int(ec), int(er))
    if start is None:
        start = (max(int(sc) - 1, 0), int(sr))
    if end is None:
        end = (max(int(ec) - 1, 0), int(er))
    return (name, start[0], start[1], end[0], end[1])


def _rename_token(text: str, old: str, new: str) -> str:
    quoted_old = quote_sheet_name(old)
    quoted_new = quote_sheet_name(new)
    text = text.replace(f"${quoted_old}.", f"${quoted_new}.")
    text = text.replace(f"{quoted_old}.", f"{quoted_new}.")
    if quoted_old != old:
        text = text.replace(f"${old}.", f"${quoted_new}.")
        text = text.replace(f"{old}.", f"{quoted_new}.")
    return text


def _rename_area(area: tuple[Any, ...], old: str, new: str) -> tuple[Any, ...]:
    if area and area[0] == old:
        return (new, *area[1:])
    return area


def _rename_sheet_in_snap(snap: CalcSnap, old: str, new: str) -> CalcSnap:
    out = copy.deepcopy(snap)
    out["sheets"] = [{**item, "name": new if item["name"] == old else item["name"]} for item in out["sheets"]]
    body = out["by_sheet"].pop(old)
    out["by_sheet"][new] = body
    for sheet_name, sheet in out["by_sheet"].items():
        for cell in sheet["cells"].values():
            cell["formula"] = _rename_token(str(cell["formula"]), old, new)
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
        prefix = match.group("prefix")
        target = _prefix_sheet(prefix) if prefix else formula_sheet
        if target != deleted:
            return match.group(0)
        return f"{prefix or ''}#REF!{match.group('row')}"

    return _FORMULA_REF_RE.sub(repl, formula)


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


def _expected_before(before: CalcSnap, allowed: Allowed) -> CalcSnap:
    expected = before
    if allowed.insert_row is not None:
        expected = _apply_row_insert(expected, allowed.insert_row[0], allowed.insert_row[1])
    if allowed.delete_col is not None:
        expected = _apply_col_delete(expected, allowed.delete_col[0], allowed.delete_col[1])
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
        _src, dst = allowed.sheet_copied
        expected = copy.deepcopy(expected)
        expected["sheets"] = list(expected["sheets"]) + [{"name": dst, "visible": True, "protected": False}]
    return expected


def _mask_snapshot(snap: CalcSnap, allowed: Allowed) -> CalcSnap:
    masked = copy.deepcopy(snap)
    if allowed.names:
        masked["names"] = [item for item in masked["names"] if (item["scope"], item["name"]) not in allowed.names]
    if allowed.sheet_created is not None:
        masked = _drop_sheet(masked, allowed.sheet_created)
    if allowed.sheet_copied is not None:
        masked = _drop_sheet(masked, allowed.sheet_copied[1])
    for sheet_name, sheet in list(masked["by_sheet"].items()):
        if not isinstance(sheet, dict):
            continue
        if allowed.comments:
            sheet["comments"] = [item for item in sheet["comments"] if (sheet_name, item["cell"]) not in allowed.comments]
        if allowed.merges:
            sheet["merges"] = [label for label in sheet["merges"] if (sheet_name, label) not in allowed.merges]
        if allowed.validation:
            sheet["validation"] = [item for item in sheet["validation"] if (sheet_name, item["cell"]) not in allowed.validation]
        if allowed.conditional_sheet == sheet_name:
            sheet["conditional"] = "<allowed>"
        if allowed.visibility_sheet == sheet_name:
            sheet["hidden_rows"] = "<allowed>"
            sheet["filtered_rows"] = "<allowed>"
            sheet["filter"] = "<allowed>"
        cells = sheet["cells"]
        drop: list[str] = []
        for addr, cell in cells.items():
            allow_content, allow_look = _cell_allowed(allowed, sheet_name, addr)
            if allowed.formula_results and cell["type"] == "FORMULA":
                cell["data"] = "<result>"
                cell["shown"] = "<result>"
            if allow_content and allow_look:
                drop.append(addr)
                continue
            if allow_content:
                for key in ("formula", "data", "type", "error", "shown", "array"):
                    cell[key] = "<allowed>"
            if allow_look:
                cell["look"] = "<allowed>"
                cell["shown"] = "<allowed>"
        for addr in drop:
            del cells[addr]
        used_ok = any(name == sheet_name for name, _addr in allowed.cells | allowed.content | allowed.look)
        if allowed.insert_row is not None and allowed.insert_row[0] == sheet_name:
            used_ok = True
        if allowed.delete_col is not None and allowed.delete_col[0] == sheet_name:
            used_ok = True
        if used_ok:
            sheet["used"] = "<allowed>"
    return masked


def calc_differences(before: CalcSnap, after: CalcSnap, allowed: Allowed | None = None) -> list[str]:
    """Return differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    expected = _expected_before(before, rule)
    diffs = roundtrip_differences(_mask_snapshot(expected, rule), _mask_snapshot(after, rule))
    if rule.sheet_copied is not None:
        src, dst = rule.sheet_copied
        if dst not in after["by_sheet"] or src not in before["by_sheet"]:
            diffs.append(f"copied sheet {dst!r} missing")
        else:
            src_body = before["by_sheet"][src]
            dst_body = after["by_sheet"][dst]
            src_names = [item["name"] for item in before["sheets"]]
            dst_idx = next(idx for idx, item in enumerate(after["sheets"]) if item["name"] == dst)
            # CopyTab updates copied formulas by the tab delta
            # (sc/source/core/data/documen2.cxx:932-937 ScDocument::CopyTab).
            delta = dst_idx - src_names.index(src)
            expected_cells = copy.deepcopy(src_body["cells"])
            dest_cells = copy.deepcopy(dst_body["cells"])
            for addr, cell in expected_cells.items():
                old_formula = str(cell["formula"])
                new_formula = _shift_formula_tabs(old_formula, src_names, delta)
                if new_formula != old_formula:
                    cell["formula"] = new_formula
                    cell["data"] = "<copy-ref>"
                    cell["shown"] = "<copy-ref>"
                    cell["error"] = "<copy-ref>"
                    if addr in dest_cells:
                        dest_cells[addr]["data"] = "<copy-ref>"
                        dest_cells[addr]["shown"] = "<copy-ref>"
                        dest_cells[addr]["error"] = "<copy-ref>"
            diffs.extend(
                roundtrip_differences(
                    {"cells": expected_cells, "comments": src_body["comments"], "validation": src_body["validation"]},
                    {"cells": dest_cells, "comments": dst_body["comments"], "validation": dst_body["validation"]},
                )
            )
    if rule.sheet_created is not None and rule.sheet_created not in after["by_sheet"]:
        diffs.append(f"created sheet {rule.sheet_created!r} missing")
    return diffs


def calc_save_snapshots(ctx: Any, doc: Any) -> dict[str, CalcSnap]:
    """Save *doc* as ``.ods`` and ``.xlsx``, reopen each hidden, and snapshot it."""
    out: dict[str, CalcSnap] = {}
    with reloaded_as(ctx, doc, ".ods", "calc8") as ods_doc:
        out[".ods"] = calc_snapshot(ods_doc, materialize_comments=True)
    with reloaded_as(ctx, doc, ".xlsx", "Calc MS Excel 2007 XML") as xlsx_doc:
        snap = calc_snapshot(xlsx_doc, materialize_comments=True)
        # .xlsx reload reports every named-range base on sheet 0, even after a sheet move.
        # Excel_BuiltIn_Print_Area is an export-only name that tracks the print area.
        snap["names"] = [item for item in snap["names"] if not str(item["name"]).startswith("Excel_BuiltIn_")]
        for item in snap["names"]:
            item.pop("base", None)
        out[".xlsx"] = snap
    return out


def _strip_name_base(snap: CalcSnap) -> CalcSnap:
    stripped = copy.deepcopy(snap)
    for item in stripped.get("names", []):
        item.pop("base", None)
    return stripped


def _key_list(value: Any) -> dict[Any, Any] | None:
    if not isinstance(value, list):
        return None
    if not value:
        return {}
    if all(isinstance(item, dict) and "cell" in item and "author" in item and "text" in item for item in value):
        return {item["cell"]: item for item in value}
    if all(isinstance(item, dict) and "scope" in item and "name" in item and "content" in item for item in value):
        return {(item["scope"], item["name"]): item for item in value}
    if all(isinstance(item, dict) and "name" in item and "ranges" in item for item in value):
        return {item["name"]: item for item in value}
    if all(isinstance(item, dict) and "name" in item and "visible" in item for item in value):
        return {item["name"]: item for item in value}
    if all(isinstance(item, dict) and "name" in item and "area" in item for item in value):
        return {item["name"]: item for item in value}
    if all(isinstance(item, dict) and "name" in item and "source" in item for item in value):
        return {item["name"]: item for item in value}
    if all(isinstance(item, dict) and "cell" in item and "type" in item and "formula1" in item for item in value):
        return {item["cell"]: item for item in value}
    if all(isinstance(item, dict) and "name" in item and "type" in item and "place" in item for item in value):
        return {item["name"] or f"#{idx}": item for idx, item in enumerate(value)}
    if all(isinstance(item, str) for item in value):
        return {item: item for item in value}
    return None


def _save_walk(open_0: Any, open_1: Any, saved_0: Any, saved_1: Any, path: str, diffs: list[str]) -> None:
    if open_0 == open_1:
        if saved_0 != saved_1:
            diffs.extend(roundtrip_differences({path or "root": saved_0}, {path or "root": saved_1}))
        return
    keyed = [_key_list(item) if item != "<absent>" else {} for item in (open_0, open_1, saved_0, saved_1)]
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
    return _SHEET_DOT_RE.sub(r"$\1.", formula)


def _shift_formula_tabs(formula: str, sheet_names: list[str], delta: int) -> str:
    def repl(match: re.Match[str]) -> str:
        prefix = match.group("prefix")
        if not prefix:
            return match.group(0)
        name = _prefix_sheet(prefix)
        if name not in sheet_names:
            return match.group(0)
        idx = sheet_names.index(name) + delta
        if not 0 <= idx < len(sheet_names):
            return f"{prefix}#REF!{match.group('row')}"
        quoted = quote_sheet_name(sheet_names[idx])
        lead = "$" if prefix.startswith("$") else ""
        sep = "." if prefix.rstrip().endswith(".") else "!"
        return f"{lead}{quoted}{sep}{match.group('acol')}{match.group('col')}{match.group('arow')}{match.group('row')}"

    return _FORMULA_REF_RE.sub(repl, formula)


def _learn_export_maps(open_snap: CalcSnap, saved_snap: CalcSnap) -> tuple[dict[tuple[str, Any], Any], dict[Any, Any], bool]:
    look_maps: dict[tuple[str, Any], Any] = {}
    look_conflict: set[tuple[str, Any]] = set()
    op_maps: dict[Any, Any] = {}
    op_conflict: set[Any] = set()
    dollar_formulas = False
    for sheet_name, open_sheet in open_snap.get("by_sheet", {}).items():
        saved_sheet = saved_snap.get("by_sheet", {}).get(sheet_name)
        if not isinstance(saved_sheet, dict):
            continue
        for addr, open_cell in open_sheet.get("cells", {}).items():
            saved_cell = saved_sheet.get("cells", {}).get(addr)
            if saved_cell is None:
                continue
            for field, open_val in open_cell["look"].items():
                saved_val = saved_cell["look"].get(field)
                if saved_val == open_val:
                    continue
                key = (field, open_val)
                if key in look_maps and look_maps[key] != saved_val:
                    look_conflict.add(key)
                else:
                    look_maps[key] = saved_val
            open_formula = str(open_cell["formula"])
            saved_formula = str(saved_cell["formula"])
            if saved_formula != open_formula and saved_formula == _dollar_sheet_refs(open_formula):
                dollar_formulas = True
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
    for key in look_conflict:
        look_maps.pop(key, None)
    for key in op_conflict:
        op_maps.pop(key, None)
    return look_maps, op_maps, dollar_formulas


def _align_open_to_saved(snap: CalcSnap, look_maps: dict[tuple[str, Any], Any], op_maps: dict[Any, Any], dollar_formulas: bool) -> CalcSnap:
    aligned = copy.deepcopy(snap)
    for sheet in aligned.get("by_sheet", {}).values():
        for cell in sheet.get("cells", {}).values():
            look = cell["look"]
            for field, value in list(look.items()):
                mapped = look_maps.get((field, value))
                if mapped is not None:
                    look[field] = mapped
            if dollar_formulas:
                cell["formula"] = _dollar_sheet_refs(str(cell["formula"]))
        for item in sheet.get("validation", []):
            mapped = op_maps.get(item["operator"])
            if mapped is not None:
                item["operator"] = mapped
        for item in sheet.get("conditional", []):
            for rule in item.get("rules", []):
                mapped = look_maps.get(("cf_style", rule.get("style")))
                if mapped is not None:
                    rule["style"] = mapped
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


def calc_save_differences(history: list[CalcSnap], initial_saved: CalcSnap, final_saved: CalcSnap) -> list[str]:
    """Compare the saved-file delta against the open-document delta, using the unedited saved copy as the baseline."""
    diffs: list[str] = []
    open_0 = _strip_name_base(history[0])
    open_1 = _strip_name_base(history[-1])
    saved_0 = _strip_name_base(initial_saved)
    saved_1 = _strip_name_base(final_saved)
    look_maps, op_maps, dollar_formulas = _learn_export_maps(open_0, saved_0)
    open_0 = _align_open_to_saved(open_0, look_maps, op_maps, dollar_formulas)
    open_1 = _align_open_to_saved(open_1, look_maps, op_maps, dollar_formulas)
    # .xlsx reload renames Chart_0 to Object 1; learn that from the unedited saved copy.
    chart_names = _chart_name_map(open_0, saved_0)
    open_0 = _align_chart_names(open_0, chart_names)
    open_1 = _align_chart_names(open_1, chart_names)
    _save_walk(open_0, open_1, saved_0, saved_1, "", diffs)
    return diffs


CALC_APP: App[CalcSnap, Allowed] = App(
    doc_type="calc",
    snapshot=calc_snapshot,
    differences=calc_differences,
    save_snapshots=calc_save_snapshots,
    save_differences=calc_save_differences,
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


def _sheet_cells(view: CalcSnap, sheet: str) -> dict[str, Any]:
    return view["by_sheet"][sheet]["cells"]


def _qualify(sheet: str, addr: str) -> str:
    return f"{sheet}.{addr}"


def _sheet_names(view: CalcSnap) -> set[str]:
    return {item["name"] for item in view["sheets"]}


def _empty_cell(view: CalcSnap, sheet: str, *, skip: frozenset[str] = frozenset()) -> str | None:
    occupied = set(view["by_sheet"][sheet]["cells"]) | set(skip)
    for row in range(1, 12):
        for col in range(0, 10):
            addr = format_address(col, row - 1)
            if addr not in occupied:
                return addr
    return None


def _value_cells(view: CalcSnap) -> list[tuple[str, str, Any]]:
    found = []
    for sheet, body in view["by_sheet"].items():
        if sheet == "Summary":
            continue
        for addr, cell in body["cells"].items():
            if cell["type"] == "VALUE" and isinstance(cell["data"], float):
                found.append((sheet, addr, cell["data"]))
    return found


def _text_cells(view: CalcSnap) -> list[tuple[str, str, str]]:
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
        args={"range": [_qualify(sheet, addr)], "values": new_value},
        allowed=Allowed(cells=frozenset({(sheet, addr)}), formula_results=True),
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

    return Call(args={"range": ["Costs.A2:B3"], "values": values}, allowed=Allowed(cells=allowed, formula_results=True), landed=landed)


def _make_write_text_007(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet = "Sales"
    if sheet not in view["by_sheet"]:
        return None
    addr = _empty_cell(view, sheet)
    if addr is None:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["type"] == "TEXT" and cell["shown"] == "007"

    return Call(
        args={"range": [_qualify(sheet, addr)], "values": "'007"},
        allowed=Allowed(cells=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_write_date(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet = "Sales"
    if sheet not in view["by_sheet"]:
        return None
    addr = _empty_cell(view, sheet)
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
        args={"range": [_qualify(sheet, addr)], "values": "2026-03-01"},
        allowed=Allowed(cells=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_write_formula(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = _formula_cells(view)
    if not candidates:
        return None
    sheet, addr, _formula = rng.choice(candidates)
    new_formula = "=B2*2" if sheet == "Sales" else "=1+1"

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return cell is not None and cell["formula"] == new_formula

    return Call(
        args={"range": [_qualify(sheet, addr)], "values": new_formula},
        allowed=Allowed(cells=frozenset({(sheet, addr)}), formula_results=True),
        landed=landed,
    )


def _make_fill_down(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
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
        return (
            dst.get("A4", {}).get("shown") == src.get("A1", {}).get("shown")
            and dst.get("B5", {}).get("data") == src.get("B2", {}).get("data")
            and dst.get("A4", {}).get("look", {}).get("CharWeight") == src.get("A1", {}).get("look", {}).get("CharWeight")
        )

    return Call(
        args={"range": ["Summary.A4"], "source": "Sales.A1:B2"},
        allowed=Allowed(
            cells=allowed_cells,
            formula_results=True,
            comments=frozenset({("Summary", "A5")}),
            validation=frozenset({("Summary", "A5")}),
            conditional_sheet="Summary",
        ),
        landed=landed,
    )


def _make_replace_text(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    counts: dict[str, list[tuple[str, str]]] = {}
    for sheet, addr, text in _text_cells(view):
        counts.setdefault(text, []).append((sheet, addr))
    unique = [(text, locs[0]) for text, locs in counts.items() if len(locs) == 1 and text.isalpha() and len(text) >= 4]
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
        for sheet, addr, _text in _text_cells(view)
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
        args={"range": [_qualify(sheet, addr)], "bold": True},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_number_format(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = [
        (sheet, addr, val)
        for sheet, addr, val in _value_cells(view)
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
        args={"range": [_qualify(sheet, addr)], "number_format": "0.00"},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_merge(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None
    occupied = set(view["by_sheet"]["Sales"]["cells"])
    pair = None
    for row in range(6, 12):
        left, right = format_address(7, row - 1), format_address(8, row - 1)
        if left not in occupied and right not in occupied:
            pair = (left, right, f"{left}:{right}")
            break
    if pair is None:
        return None
    left, right, label = pair

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return label in after["by_sheet"]["Sales"]["merges"]

    return Call(
        args={"range": [f"Sales.{label}"]},
        allowed=Allowed(
            cells=frozenset({("Sales", left), ("Sales", right)}),
            merges=frozenset({("Sales", label)}),
            look=frozenset({("Sales", left), ("Sales", right)}),
        ),
        landed=landed,
    )


def _make_insert_row(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        sales = after["by_sheet"]["Sales"]
        names = {(item["scope"], item["name"]): item["content"] for item in after["names"]}
        return (
            names.get(("Sales", "LocalQty")) == "$Sales.$B$3"
            and names.get(("global", "QtyBlock")) == "$Sales.$B$3:$B$5"
            and "F2:G2" in sales["merges"]
            and sales["cells"].get("E2", {}).get("formula") == "=SUM(D3:D5)"
            and sales["cells"].get("D3", {}).get("formula") == "=B3*C3"
            and after["by_sheet"]["Costs"]["cells"].get("C1", {}).get("formula") == "=Sales.E2"
        )

    return Call(
        args={"structure_type": "rows", "start": 1, "count": 1, "sheet": "Sales"},
        allowed=Allowed(insert_row=("Sales", 0), formula_results=True),
        landed=landed,
    )


def _make_delete_column(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or "E1" not in view["by_sheet"]["Sales"]["cells"]:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        sales = after["by_sheet"]["Sales"]
        return (
            "E1:F1" in sales["merges"]
            and sales["cells"].get("G2", {}).get("array") == "G2:G4"
            and after["by_sheet"]["Costs"]["cells"].get("C1", {}).get("formula") == "=Sales.#REF!1"
            and after["by_sheet"]["Summary"]["cells"].get("A1", {}).get("formula") == "=Sales.#REF!1"
        )

    return Call(
        args={"structure_type": "columns", "start": "E", "count": 1, "sheet": "Sales", "confirm": True},
        allowed=Allowed(delete_col=("Sales", 4), formula_results=True),
        landed=landed,
    )


def _make_sort(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    tables = [item for item in view["databases"] if item["name"] == "SalesData"]
    if not tables or "Sales" not in view["by_sheet"]:
        return None
    cells = view["by_sheet"]["Sales"]["cells"]
    if any(f"B{row}" not in cells for row in (2, 3, 4)):
        return None
    addrs = [format_address(col, row) for row in range(0, 4) for col in range(0, 4)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_cells = before["by_sheet"]["Sales"]["cells"]
        after_cells = after["by_sheet"]["Sales"]["cells"]
        before_rows = sorted(
            (before_cells[f"A{row}"]["shown"], before_cells[f"B{row}"]["data"], before_cells[f"C{row}"]["data"])
            for row in (2, 3, 4)
        )
        after_rows = [
            (after_cells[f"A{row}"]["shown"], after_cells[f"B{row}"]["data"], after_cells[f"C{row}"]["data"])
            for row in (2, 3, 4)
        ]
        formulas_ok = all(after_cells.get(f"D{row}", {}).get("formula") == f"=B{row}*C{row}" for row in (2, 3, 4))
        comments = after["by_sheet"]["Sales"]["comments"]
        comment_moved = any(item["cell"] == "A3" and item["text"] == "Check apples" for item in comments)
        return sorted(after_rows) == before_rows and after_rows == sorted(after_rows, key=lambda item: item[1]) and formulas_ok and comment_moved and after_cells["A1"]["shown"] == "Item"

    return Call(
        args={"range": ["Sales.A1:D4"], "sort_column": 1, "has_header": True},
        allowed=Allowed(
            cells=frozenset(("Sales", addr) for addr in addrs),
            formula_results=True,
            comments=frozenset({("Sales", "A2"), ("Sales", "A3")}),
            validation=frozenset({("Sales", "A2"), ("Sales", "A3")}),
        ),
        landed=landed,
    )


def _make_filter(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sales = view["by_sheet"].get("Sales")
    if sales is None:
        return None
    current = sales.get("filter") or {}
    fields = current.get("fields") or []
    if fields and fields[0].get("value") == "West":
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return after["by_sheet"]["Sales"]["filtered_rows"] == [3, 5]

    return Call(
        args={"range": ["Sales.F3:G6"], "has_header": True, "criteria": [{"field": 0, "operator": "EQUAL", "value": "West"}]},
        allowed=Allowed(visibility_sheet="Sales"),
        landed=landed,
    )


def _make_clear_filter(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sales = view["by_sheet"].get("Sales")
    if sales is None or not sales["filtered_rows"]:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return after["by_sheet"]["Sales"]["filtered_rows"] == []

    return Call(
        args={"range": ["Sales.F3:G6"], "has_header": True},
        allowed=Allowed(visibility_sheet="Sales"),
        landed=landed,
    )


def _make_sheet_create(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    name = f"Extra{rng.randrange(10, 99)}"
    if name in _sheet_names(view):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return name in _sheet_names(after)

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
    candidates = [(sheet, addr) for sheet, addr, _text in _text_cells(view) if (sheet, addr) not in occupied]
    if not candidates:
        return None
    sheet, addr = rng.choice(candidates)
    note = f"Note {rng.randrange(100, 999)}"

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_n = sum(len(body["comments"]) for body in before["by_sheet"].values())
        after_comments = [item for body in after["by_sheet"].values() for item in body["comments"]]
        return len(after_comments) == before_n + 1 and any(item["cell"] == addr and item["text"] == note for item in after["by_sheet"][sheet]["comments"])

    return Call(
        args={"cell": _qualify(sheet, addr), "text": note},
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
