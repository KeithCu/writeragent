# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalize existing PY formulas, copy the sheet and write the new formulas onto the copy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.address_utils import parse_address
from plugin.calc.calc_utils import CELL_FLAG_FORMULA
from plugin.calc.python.formula_edit import CALC_PYTHON_FN, PyFormula, assemble_python_formula, build_data_suffix

if TYPE_CHECKING:
    from collections.abc import Mapping


def normalized_py_formula(formula: str) -> str:
    """Return an existing ``=PY()``/``=PYTHON()`` as canonical ``=PY(…; ranges…)``.

    A formula that does not parse keeps its text. An unquoted first argument (a cell reference,
    named range, or Calc expression that supplies the script at runtime) stays unquoted because
    quoting it would execute the address or expression text as Python.
    """
    parsed = PyFormula.parse(formula)
    if parsed is None:
        return formula
    if not parsed.code_was_quoted and not parsed.code_is_ref:
        return assemble_python_formula(
            f"={CALC_PYTHON_FN}(",
            parsed.code,
            build_data_suffix(parsed.data_args()),
            quoted=False,
        )
    return PyFormula.compose(parsed.code, parsed.data_args(), code_is_ref=parsed.code_is_ref)


def copy_sheet(sheets: Any, source: Any, name: str) -> Any:
    """Copy *source* to the end of the workbook as *name*, with its formats, names, pivot tables and charts.

    Calc changes some references on the way: ``=Data.A6`` without a ``$`` before the sheet moves
    along to another sheet or ``#REF!``, and a range in another file loses its second corner. Those
    formulas get the source's text again.
    """
    sheets.copyByName(source.getName(), name, sheets.getCount())
    target = sheets.getByName(name)
    for block in source.queryContentCells(CELL_FLAG_FORMULA).getRangeAddresses():
        area = (block.StartColumn, block.StartRow, block.EndColumn, block.EndRow)
        wanted, copied = (sheet.getCellRangeByPosition(*area).getFormulaArray() for sheet in (source, target))
        for row, (wanted_row, copied_row) in enumerate(zip(wanted, copied), block.StartRow):
            for col, (formula, copy) in enumerate(zip(wanted_row, copied_row), block.StartColumn):
                if formula == copy:
                    continue
                cell = target.getCellByPosition(col, row)
                if formula.startswith("{="):
                    if cell.getFormula() == formula:
                        continue  # set with an earlier cell of the same array
                    cursor = target.createCursorByRange(cell)
                    cursor.collapseToCurrentArray()
                    cursor.setArrayFormula(formula[1:-1])
                else:
                    cell.setFormula(formula)
    return target


def apply_formulas_to_sheet(target_sheet: Any, formulas: Mapping[str, str]) -> None:
    """Write *formulas* (by cell address) onto *target_sheet*, which already holds everything else.

    The other cells are not touched: written again, a link to a missing file loses its stored value
    and an array formula turns into text.
    """
    for address, formula in formulas.items():
        col, row = parse_address(address)
        target_sheet.getCellByPosition(col, row).setFormula(formula)
