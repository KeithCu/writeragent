# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Preserve constants, normalize existing PY cells, enrich number formats, and write output onto the target sheet."""

from __future__ import annotations

from typing import Any

from plugin.calc.address_utils import parse_address
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.models import CellRecord, OutputCell, OutputSheetModel, SheetModel


def formula_output_cell(cell: CellRecord, formula: str | None) -> OutputCell:
    """Create an ``OutputCell`` holding *formula* in place of *cell*, with the cell's number format."""
    return OutputCell(address=cell.address, value=None, formula=formula, number_format=cell.number_format)


def output_cell_from_record(cell: CellRecord) -> OutputCell:
    """Convert *cell* to an ``OutputCell`` under the preserve rule.

    Every cell keeps its number format. A constant keeps its value; an existing ``=PY()``/``=PYTHON()``
    is rewritten as canonical ``=PY("…"; ranges…)``, and one that does not parse keeps
    its text; every other formula passes through.
    """
    if cell.type == "constant":
        return OutputCell(address=cell.address, value=cell.value, formula=None, number_format=cell.number_format)
    formula = cell.formula
    if cell.type == "py_formula" and formula:
        parsed = PyFormula.parse(formula)
        if parsed is not None:
            formula = PyFormula.compose(parsed.code, parsed.data_args())
    return formula_output_cell(cell, formula)


def enrich_number_formats(sheet: Any, model: SheetModel) -> None:
    """Fill ``number_format`` on ingested constants and formulas.

    Calc gives a formula cell the format of its result (=DATE() a date, =ISNUMBER() TRUE/FALSE)
    when it calculates it, but not a =PY() cell, so the format has to be copied.
    """
    for addr, record in model.cells.items():
        if record.type == "empty":
            continue
        col, row = parse_address(addr)
        record.number_format = int(sheet.getCellByPosition(col, row).getPropertyValue("NumberFormat"))


def array_formulas(sheet: Any, model: SheetModel) -> dict[tuple[int, int, int, int], str]:
    """The sheet's array formulas without their braces, by first column, first row, last column and last row."""
    found: dict[tuple[int, int, int, int], str] = {}
    seen: set[tuple[int, int]] = set()
    for addr, record in model.cells.items():
        col, row = parse_address(addr)
        if record.type != "array_formula" or (col, row) in seen:
            continue
        cursor = sheet.createCursorByRange(sheet.getCellByPosition(col, row))
        cursor.collapseToCurrentArray()
        area = cursor.getRangeAddress()
        found[area.StartColumn, area.StartRow, area.EndColumn, area.EndRow] = str(record.formula)[1:-1]
        seen.update((c, r) for c in range(area.StartColumn, area.EndColumn + 1) for r in range(area.StartRow, area.EndRow + 1))
    return found


def apply_output_to_sheet(target_sheet: Any, output: OutputSheetModel, arrays: dict[tuple[int, int, int, int], str]) -> None:
    """Write *output* onto *target_sheet* (per-cell number format, then value or formula), then
    the array formulas onto their ranges. Skip empty cells; the target must be fresh or already cleared."""
    for address, oc in output.cells.items():
        value = oc.value
        blank = value in (None, "")
        if not oc.formula and oc.number_format is None and blank:
            continue
        col, row = parse_address(address)
        cell = target_sheet.getCellByPosition(col, row)
        # Before the formula: a formula set in a General cell takes the format of its result, now and at the next calculation.
        if oc.number_format is not None:
            cell.setPropertyValue("NumberFormat", oc.number_format)
        # Do not str()/float() preserved values: leading zeros and formula-looking text stay as written.
        # Bools store 1.0/0.0 (setValue), not the text "True", the same as CellManipulator._classify_write_cell.
        if oc.formula:
            # Array formulas are written below: setFormula would store {=A1:A3*2} as text, one cell at a time.
            if not oc.formula.startswith("{="):
                cell.setFormula(oc.formula)
        elif isinstance(value, bool):
            cell.setValue(1.0 if value else 0.0)
        elif isinstance(value, (int, float)):
            cell.setValue(value)
        elif not blank:
            cell.setString(value if isinstance(value, str) else str(value))
    for area, formula in arrays.items():
        target_sheet.getCellRangeByPosition(*area).setArrayFormula(formula)
