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

from plugin.calc.address_utils import format_address, format_range, format_range_address
from plugin.calc.calc_utils import query_interface
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, App, Call
from tests.writer.doc_builders import reloaded_as
from tests.writer.roundtrip import differences as roundtrip_differences

CalcSnap = dict[str, Any]

_VOLATILE_RE = re.compile(r"\b(NOW|TODAY|RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.IGNORECASE)
_CELL_FLAGS = 1 | 2 | 4 | 16  # VALUE | DATETIME | STRING | FORMULA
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


@dataclass(frozen=True)
class Allowed:
    """What one Calc edit may change in a snapshot."""

    cells: frozenset[tuple[str, str]] = frozenset()
    content: frozenset[tuple[str, str]] = frozenset()
    look: frozenset[tuple[str, str]] = frozenset()
    formula_results: bool = False
    formula_texts: bool = False
    sheets: bool = False
    names: bool = False
    comments: bool = False
    charts: bool = False
    pivots: bool = False
    merges: bool = False
    visibility: bool = False
    structure: bool = False
    from_row: tuple[str, int] | None = None
    from_col: tuple[str, int] | None = None


NO_CHANGE = Allowed()


def _enum_value(item: Any) -> Any:
    """UNO enums compare by ``.value``; ints and strings pass through."""
    if isinstance(item, (str, int, float, bool)) or item is None:
        return item
    return item.value


def _addr_tuple(addr: Any) -> tuple[int, int, int, int, int]:
    return (int(addr.Sheet), int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow))


def _range_a1(addr: Any) -> str:
    return format_range_address(addr, collapse_single=True)


def _used_address(sheet: Any) -> Any:
    cursor = sheet.createCursor()
    cursor.gotoStartOfUsedArea(False)
    cursor.gotoEndOfUsedArea(True)
    addr = cursor.getRangeAddress()
    # A reload can report a sheet-sized used area; cap so merge and cell walks stay bounded.
    if int(addr.EndColumn) > 64:
        addr.EndColumn = 64
    if int(addr.EndRow) > 256:
        addr.EndRow = 256
    return addr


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
    array_formula = sheet.getCellByPosition(col, row).getArrayFormula()
    end_col, end_row = col, row
    while sheet.getCellByPosition(end_col + 1, row).getArrayFormula() == array_formula:
        end_col += 1
    while sheet.getCellByPosition(col, end_row + 1).getArrayFormula() == array_formula:
        end_row += 1
    return format_range(col, row, end_col, end_row, collapse_single=True)


def _content_coords(used_range: Any, origin_col: int, origin_row: int) -> set[tuple[int, int]]:
    coords: set[tuple[int, int]] = set()
    found = used_range.queryContentCells(_CELL_FLAGS)
    for addr in found.getRangeAddresses():
        for row in range(int(addr.StartRow), int(addr.EndRow) + 1):
            for col in range(int(addr.StartColumn), int(addr.EndColumn) + 1):
                coords.add((col, row))
    del origin_col, origin_row
    return coords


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


def _named_entries(container: Any, scope: str) -> list[dict[str, Any]]:
    entries = []
    for name in container.getElementNames():
        named = container.getByName(name)
        pos = named.getReferencePosition()
        entries.append({
            "scope": scope,
            "name": str(name),
            "content": str(named.getContent()),
            "base": (int(pos.Sheet), int(pos.Column), int(pos.Row)),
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
            "area": _addr_tuple(db_range.getDataArea()),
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
    while row <= last or row <= used_end + 32:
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
        if row > used_end + 32 and visible and optimal and not is_filtered and row > last:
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
    while col <= last or col <= used_end + 8:
        item = cols.getByIndex(col)
        width = int(item.Width)
        visible = bool(item.IsVisible)
        if not visible:
            hidden.append(col)
            last = max(last, col)
        if width != default_width or not visible:
            widths.append((col, width))
        if col > used_end and visible and width == default_width and col > last:
            break
        col += 1
    return widths, hidden


def _sheet_snapshot(doc: Any, sheet: Any, format_cache: dict[int, str], *, materialize_comments: bool) -> dict[str, Any]:
    used = _used_address(sheet)
    used_range = sheet.getCellRangeByPosition(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow)
    formulas = used_range.getFormulaArray()
    data = used_range.getDataArray()
    content = _content_coords(used_range, int(used.StartColumn), int(used.StartRow))

    look_by_cell: dict[tuple[int, int], dict[str, Any]] = {}
    groups = used_range.getUniqueCellFormatRanges()
    look_blocks: list[dict[str, Any]] = []
    default_look = _cell_look(
        doc, sheet.getCellByPosition(int(used.EndColumn) + 2, int(used.EndRow) + 2), format_cache
    )
    for group_idx in range(groups.getCount()):
        group = groups.getByIndex(group_idx)
        if group.getCount() == 0:
            continue
        representative = group.getByIndex(0).getCellByPosition(0, 0)
        look = _cell_look(doc, representative, format_cache)
        addresses = [_range_a1(addr) for addr in group.getRangeAddresses()]
        look_blocks.append({"ranges": addresses, "look": look})
        if look == default_look:
            continue
        for addr in group.getRangeAddresses():
            for row in range(int(addr.StartRow), min(int(addr.EndRow), int(used.EndRow)) + 1):
                for col in range(int(addr.StartColumn), min(int(addr.EndColumn), int(used.EndColumn)) + 1):
                    look_by_cell[(col, row)] = look

    cells: dict[str, Any] = {}
    for row_off, formula_row in enumerate(formulas):
        row = int(used.StartRow) + row_off
        for col_off, formula in enumerate(formula_row):
            col = int(used.StartColumn) + col_off
            cell = sheet.getCellByPosition(col, row)
            look = look_by_cell.get((col, row), default_look)
            if (col, row) not in content and look == default_look:
                continue
            formula_text = str(formula)
            raw_data = data[row_off][col_off]
            shown = str(cell.getString())
            error = int(cell.getError())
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
        cursor = sheet.createCursorByRange(sheet.getCellByPosition(col, row))
        cursor.collapseToMergedArea()
        merged = cursor.getRangeAddress()
        if int(merged.StartColumn) != int(merged.EndColumn) or int(merged.StartRow) != int(merged.EndRow):
            label = format_range_address(merged)
            if label not in seen_merges:
                seen_merges.add(label)
                merges.append(label)

    validation = []
    for col, row in sorted(content):
        validation_obj = sheet.getCellByPosition(col, row).getPropertyValue("Validation")
        vtype = validation_obj.getPropertyValue("Type")
        if str(_enum_value(vtype)) == "ANY":
            continue
        validation.append({
            "cell": format_address(col, row),
            "type": str(_enum_value(vtype)),
            "formula1": str(validation_obj.getFormula1()),
            "operator": str(_enum_value(validation_obj.getOperator())),
        })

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
        charts.append({"name": str(name), "ranges": [_addr_tuple(addr) for addr in chart.getRanges()]})
    charts.sort(key=lambda item: item["name"])

    pivots = []
    tables = sheet.getDataPilotTables()
    for name in tables.getElementNames():
        table = tables.getByName(name)
        pivots.append({
            "name": str(name),
            "source": _addr_tuple(table.getSourceRange()),
            "output": _addr_tuple(table.getOutputRange()),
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
        style = "" if cell["look"] is None else str(cell["look"].get("CellStyle", ""))
        if style.startswith("Pivot Table") or str(cell["shown"]) in {"#SPILL!", "Err:520"}:
            cells.pop(addr, None)

    heights, hidden_rows, filtered_rows = _scan_rows(sheet, int(used.EndRow))
    widths, hidden_cols = _scan_cols(sheet, int(used.EndColumn))
    return {
        "used": _range_a1(used),
        "cells": cells,
        "look_blocks": look_blocks,
        "merges": merges,
        "col_widths": widths,
        "row_heights": heights,
        "hidden_rows": hidden_rows,
        "filtered_rows": filtered_rows,
        "hidden_cols": hidden_cols,
        "validation": validation,
        "print_areas": [_addr_tuple(addr) for addr in sheet.getPrintAreas()],
        "conditional": _conditional_entries(sheet),
        "filter": _sheet_filter(sheet, used, filtered_rows=filtered_rows),
        "comments": comments,
        "shapes": shapes,
        "charts": charts,
        "pivots": pivots,
    }


def calc_snapshot(doc: Any, *, materialize_comments: bool = False) -> CalcSnap:
    """Plain nested snapshot of a Calc workbook that ``differences`` can compare."""
    doc.calculateAll()
    sheets = doc.getSheets()
    format_cache: dict[int, str] = {}
    sheet_list = []
    by_sheet: dict[str, Any] = {}
    names = _named_entries(doc.NamedRanges, "global")
    for idx in range(sheets.getCount()):
        sheet = sheets.getByIndex(idx)
        name = str(sheet.getName())
        sheet_list.append({
            "name": name,
            "visible": bool(sheet.getPropertyValue("IsVisible")),
            "protected": bool(sheet.isProtected()),
        })
        names.extend(_named_entries(sheet.NamedRanges, name))
        by_sheet[name] = _sheet_snapshot(doc, sheet, format_cache, materialize_comments=materialize_comments)
    names.sort(key=lambda item: (item["scope"], item["name"]))
    return {
        "sheets": sheet_list,
        "names": names,
        "databases": _database_entries(doc),
        "by_sheet": by_sheet,
    }


def _cell_allowed(allowed: Allowed, sheet: str, addr: str, col: int, row: int) -> tuple[bool, bool]:
    key = (sheet, addr)
    content = key in allowed.cells or key in allowed.content
    look = key in allowed.cells or key in allowed.look
    if allowed.from_row is not None and allowed.from_row[0] == sheet and row >= allowed.from_row[1]:
        content = look = True
    if allowed.from_col is not None and allowed.from_col[0] == sheet and col >= allowed.from_col[1]:
        content = look = True
    return content, look


def _parse_addr(addr: str) -> tuple[int, int]:
    col = 0
    idx = 0
    while idx < len(addr) and addr[idx].isalpha():
        col = col * 26 + (ord(addr[idx].upper()) - 64)
        idx += 1
    return col - 1, int(addr[idx:]) - 1


def _mask_snapshot(snap: CalcSnap, allowed: Allowed) -> CalcSnap:
    masked = copy.deepcopy(snap)
    if allowed.sheets:
        masked["sheets"] = "<allowed>"
        masked["databases"] = "<allowed>"
        masked["names"] = "<allowed>"
    if allowed.names:
        masked["names"] = "<allowed>"
    if allowed.structure:
        masked["databases"] = "<allowed>"
    for sheet_name, sheet in list(masked["by_sheet"].items()):
        if allowed.sheets and sheet_name not in {item["name"] if isinstance(item, dict) else item for item in (snap["sheets"] if isinstance(snap["sheets"], list) else [])}:
            masked["by_sheet"][sheet_name] = "<allowed>"
            continue
        if not isinstance(sheet, dict):
            continue
        if allowed.comments:
            sheet["comments"] = "<allowed>"
        if allowed.charts:
            sheet["charts"] = "<allowed>"
        if allowed.pivots:
            sheet["pivots"] = "<allowed>"
        if allowed.merges or allowed.structure:
            sheet["merges"] = "<allowed>"
            sheet["used"] = "<allowed>"
        if allowed.visibility:
            sheet["hidden_rows"] = "<allowed>"
            sheet["filtered_rows"] = "<allowed>"
            sheet["filter"] = "<allowed>"
        if allowed.structure:
            for key in ("look_blocks", "col_widths", "row_heights", "hidden_cols", "validation", "print_areas", "conditional", "shapes"):
                sheet[key] = "<allowed>"
        cells = sheet["cells"]
        drop: list[str] = []
        for addr, cell in cells.items():
            col, row = _parse_addr(addr)
            allow_content, allow_look = _cell_allowed(allowed, sheet_name, addr, col, row)
            if allowed.formula_texts and str(cell["formula"]).startswith("="):
                allow_content = True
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
            if allow_look:
                cell["look"] = "<allowed>"
                cell["shown"] = "<allowed>"
        for addr in drop:
            del cells[addr]
        if allowed.cells or allowed.content or allowed.look or allowed.from_row is not None or allowed.from_col is not None:
            sheet["used"] = "<allowed>"
            sheet["validation"] = "<allowed>"
    if allowed.sheets:
        # Keep sheet snapshots comparable by name after a create/rename/copy/move/delete.
        masked["by_sheet"] = "<allowed>"
    return masked


def _drop_look_blocks(snap: CalcSnap) -> CalcSnap:
    """Per-cell look is the neighbour check; unique-format range grouping changes when a neighbour is written."""
    stripped = copy.deepcopy(snap)
    by_sheet = stripped["by_sheet"]
    if isinstance(by_sheet, dict):
        for sheet in by_sheet.values():
            if isinstance(sheet, dict):
                sheet.pop("look_blocks", None)
    return stripped


def _drop_blank_default_cells(snap: CalcSnap) -> CalcSnap:
    """An empty default-look cell is the same as an absent cell after a clear or undo."""
    cleaned = copy.deepcopy(snap)
    by_sheet = cleaned["by_sheet"]
    if not isinstance(by_sheet, dict):
        return cleaned
    for sheet in by_sheet.values():
        if not isinstance(sheet, dict):
            continue
        cells = sheet["cells"]
        for addr, cell in list(cells.items()):
            look = cell["look"]
            if (
                cell["type"] == "EMPTY"
                and cell["shown"] == ""
                and look is not None
                and look.get("number_format") == "General"
                and look.get("CellStyle") == "Default"
                and look.get("CharWeight") == 100.0
                and look.get("IsCellBackgroundTransparent") is True
            ):
                del cells[addr]
    return cleaned


def calc_differences(before: CalcSnap, after: CalcSnap, allowed: Allowed | None = None) -> list[str]:
    """Return differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    return roundtrip_differences(
        _drop_blank_default_cells(_drop_look_blocks(_mask_snapshot(before, rule))),
        _drop_blank_default_cells(_drop_look_blocks(_mask_snapshot(after, rule))),
    )


def calc_save_snapshots(ctx: Any, doc: Any) -> dict[str, CalcSnap]:
    """Save *doc* as ``.ods`` and ``.xlsx``, reopen each hidden, and snapshot it."""
    out: dict[str, CalcSnap] = {}
    with reloaded_as(ctx, doc, ".ods", "calc8") as ods_doc:
        out[".ods"] = calc_snapshot(ods_doc, materialize_comments=True)
    with reloaded_as(ctx, doc, ".xlsx", "Calc MS Excel 2007 XML") as xlsx_doc:
        out[".xlsx"] = calc_snapshot(xlsx_doc, materialize_comments=True)
    return out


def _save_walk(open_0: Any, open_1: Any, saved_0: Any, saved_1: Any, path: str, diffs: list[str]) -> None:
    if open_0 == open_1:
        if saved_0 != saved_1:
            diffs.extend(roundtrip_differences({path or "root": saved_0}, {path or "root": saved_1}))
        return
    if isinstance(open_0, dict) and isinstance(open_1, dict) and isinstance(saved_0, dict) and isinstance(saved_1, dict):
        keys = list(open_0) + [key for key in open_1 if key not in open_0]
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
    if saved_1 == saved_0:
        diffs.append(f"{path}: open document changed but saved file matched unedited baseline")
        return
    if isinstance(open_1, dict) and isinstance(saved_1, dict):
        for key in ("formula", "data", "type", "error"):
            if key in open_1 and saved_1.get(key) != open_1.get(key):
                diffs.append(f"{path}.{key}: saved {saved_1.get(key)!r} != open {open_1.get(key)!r}")


def calc_save_differences(history: list[CalcSnap], initial_saved: CalcSnap, final_saved: CalcSnap) -> list[str]:
    """Compare the saved-file delta against the open-document delta, using the unedited saved copy as the baseline."""
    diffs: list[str] = []
    _save_walk(
        _drop_blank_default_cells(_drop_look_blocks(history[0])),
        _drop_blank_default_cells(_drop_look_blocks(history[-1])),
        _drop_blank_default_cells(_drop_look_blocks(initial_saved)),
        _drop_blank_default_cells(_drop_look_blocks(final_saved)),
        "",
        diffs,
    )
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
    validation.setPropertyValue("Type", "LIST")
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
        return cells.get("A2", {}).get("shown") == "Kiwi" and cells.get("B3", {}).get("data") == 1.2

    return Call(args={"range": ["Costs.A2:B3"], "values": values}, allowed=Allowed(cells=allowed, formula_results=True), landed=landed)


def _make_write_text_007(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    sheet, addr = "Sales", "A6"
    if sheet not in view["by_sheet"]:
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
    sheet, addr = "Sales", "B6"
    if sheet not in view["by_sheet"]:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        return (
            cell is not None
            and cell["type"] == "VALUE"
            and isinstance(cell["data"], float)
            and cell["shown"] != "2026-03-01"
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

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        cells = after["by_sheet"]["Sales"]["cells"]
        return all(cells.get(addr, {}).get("formula", "").startswith("=") for addr in addrs)

    return Call(
        args={"range": ["Sales.E2:E4"], "values": "=B2*2"},
        allowed=Allowed(cells=frozenset(("Sales", addr) for addr in addrs), formula_results=True),
        landed=landed,
    )


def _make_clear_range(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or "I2" not in _sheet_cells(view, "Sales"):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return "I2" not in after["by_sheet"]["Sales"]["cells"] or after["by_sheet"]["Sales"]["cells"]["I2"]["shown"] == ""

    return Call(
        args={"range": ["Sales.I2"], "values": ""},
        allowed=Allowed(cells=frozenset({("Sales", "I2")})),
        landed=landed,
    )


def _make_copy_block(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"] or "Costs" not in view["by_sheet"]:
        return None
    targets = [("A1",), ("B1",), ("A2",), ("B2",)]
    allowed = frozenset(("Summary", addr[0]) for addr in (("A4",), ("B4",), ("A5",), ("B5",)))
    del targets

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        src = before["by_sheet"]["Sales"]["cells"]
        dst = after["by_sheet"]["Summary"]["cells"]
        return dst.get("A4", {}).get("shown") == src.get("A1", {}).get("shown") and dst.get("B5", {}).get("data") == src.get("B2", {}).get("data")

    return Call(
        args={"range": ["Summary.A4"], "source": "Sales.A1:B2"},
        allowed=Allowed(cells=allowed, formula_results=True, comments=True, structure=True),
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
        if (view["by_sheet"][sheet]["cells"][addr]["look"] or {}).get("CharWeight", 100.0) <= 100.0
    ]
    if not candidates:
        return None
    sheet, addr = rng.choice(candidates)

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_cell = before["by_sheet"][sheet]["cells"][addr]
        after_cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        if after_cell is None or after_cell["look"] is None:
            return False
        return after_cell["look"]["CharWeight"] > 100.0 and after_cell["formula"] == before_cell["formula"]

    return Call(
        args={"range": [_qualify(sheet, addr)], "bold": True},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_number_format(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    candidates = _value_cells(view)
    if not candidates:
        return None
    sheet, addr, _val = rng.choice(candidates)

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_cell = before["by_sheet"][sheet]["cells"][addr]
        after_cell = after["by_sheet"].get(sheet, {}).get("cells", {}).get(addr)
        if after_cell is None or after_cell["look"] is None:
            return False
        return after_cell["data"] == before_cell["data"] and after_cell["look"]["number_format"] != before_cell["look"]["number_format"]

    return Call(
        args={"range": [_qualify(sheet, addr)], "number_format": "0.00"},
        allowed=Allowed(look=frozenset({(sheet, addr)})),
        landed=landed,
    )


def _make_merge(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return "H6:I6" in after["by_sheet"]["Sales"]["merges"]

    return Call(
        args={"range": ["Sales.H6:I6"]},
        allowed=Allowed(
            cells=frozenset({("Sales", "H6"), ("Sales", "I6")}),
            merges=True,
            look=frozenset({("Sales", "H6"), ("Sales", "I6")}),
        ),
        landed=landed,
    )


def _make_insert_row(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Costs" not in view["by_sheet"]:
        return None

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        return after["by_sheet"]["Costs"]["cells"].get("A3", {}).get("shown") == before["by_sheet"]["Costs"]["cells"].get("A2", {}).get("shown")

    return Call(
        args={"structure_type": "rows", "start": 2, "count": 1, "sheet": "Costs"},
        allowed=Allowed(
            from_row=("Costs", 1),
            formula_texts=True,
            formula_results=True,
            names=True,
            comments=True,
            charts=True,
            pivots=True,
            merges=True,
            structure=True,
            visibility=True,
        ),
        landed=landed,
    )


def _make_delete_column(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        return "I2" in before["by_sheet"]["Sales"]["cells"] and "I2" not in after["by_sheet"]["Sales"]["cells"]

    return Call(
        args={"structure_type": "columns", "start": "I", "count": 1, "sheet": "Sales", "confirm": True},
        allowed=Allowed(
            from_col=("Sales", 8),
            formula_texts=True,
            formula_results=True,
            names=True,
            comments=True,
            charts=True,
            pivots=True,
            merges=True,
            structure=True,
        ),
        landed=landed,
    )


def _make_sort(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None
    addrs = [format_address(col, row) for row in range(0, 4) for col in range(0, 4)]

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        before_qty = [before["by_sheet"]["Sales"]["cells"][f"B{row}"]["data"] for row in (2, 3, 4)]
        after_qty = [after["by_sheet"]["Sales"]["cells"][f"B{row}"]["data"] for row in (2, 3, 4)]
        return after_qty == sorted(before_qty) and after["by_sheet"]["Sales"]["cells"]["A1"]["shown"] == "Item"

    return Call(
        args={"range": ["Sales.A1:D4"], "sort_column": 1, "has_header": True},
        allowed=Allowed(cells=frozenset(("Sales", addr) for addr in addrs), formula_results=True, comments=True),
        landed=landed,
    )


def _make_filter(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if "Sales" not in view["by_sheet"]:
        return None

    def landed(before: CalcSnap, after: CalcSnap) -> bool:
        return after["by_sheet"]["Sales"]["filtered_rows"] != before["by_sheet"]["Sales"]["filtered_rows"]

    return Call(
        args={"range": ["Sales.F3:G6"], "has_header": True, "criteria": [{"field": 0, "operator": "EQUAL", "value": "West"}]},
        allowed=Allowed(visibility=True),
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
        allowed=Allowed(visibility=True),
        landed=landed,
    )


def _make_sheet_create(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    name = f"Extra{rng.randrange(10, 99)}"
    if any(item["name"] == name for item in view["sheets"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return any(item["name"] == name for item in after["sheets"])

    return Call(args={"sheet": name}, allowed=Allowed(sheets=True), landed=landed)


def _make_sheet_rename(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if not any(item["name"] == "Costs" for item in view["sheets"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        names = [item["name"] for item in after["sheets"]]
        return "Costs" not in names and "CostsX" in names

    return Call(
        args={"old_name": "Costs", "new_name": "CostsX"},
        allowed=Allowed(sheets=True, formula_texts=True, names=True, charts=True, pivots=True),
        landed=landed,
    )


def _make_sheet_copy(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if not any(item["name"] == "Costs" for item in view["sheets"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return any(item["name"] == "CostsCopy" for item in after["sheets"])

    return Call(args={"source": "Costs", "new_name": "CostsCopy"}, allowed=Allowed(sheets=True), landed=landed)


def _make_sheet_move(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    del rng
    if len(view["sheets"]) < 2:
        return None
    name = view["sheets"][-1]["name"]

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return after["sheets"][0]["name"] == name

    return Call(args={"sheet": name, "position": 0}, allowed=Allowed(sheets=True, formula_texts=True), landed=landed)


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
        return all(item["name"] != target for item in after["sheets"])

    return Call(args={"sheet": target}, allowed=Allowed(sheets=True, formula_texts=True, names=True, pivots=True), landed=landed)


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
        allowed=Allowed(comments=True),
        landed=landed,
    )


def _make_add_name(view: CalcSnap, rng: random.Random) -> Call[CalcSnap, Allowed] | None:
    name = f"EditName{rng.randrange(10, 99)}"
    if any(item["name"] == name for item in view["names"]):
        return None

    def landed(_before: CalcSnap, after: CalcSnap) -> bool:
        return any(item["name"] == name for item in after["names"])

    return Call(args={"name": name, "content": "$Sales.$A$1"}, allowed=Allowed(names=True), landed=landed)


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
