# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalize existing PY formulas, copy the sheet and write the new formulas onto the copy."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.address_utils import parse_address
from plugin.calc.bridge import used_range_address
from plugin.calc.python.formula_edit import PyFormula

if TYPE_CHECKING:
    from collections.abc import Mapping


def normalized_py_formula(formula: str) -> str:
    """An existing ``=PY()``/``=PYTHON()`` as canonical ``=PY("…"; ranges…)``; one that does not parse keeps its text."""
    parsed = PyFormula.parse(formula)
    return formula if parsed is None else PyFormula.compose(parsed.code, parsed.data_args())


def copy_sheet(sheets: Any, source: Any, name: str) -> Any:
    """Copy *source* to the end of the workbook as *name*, with its formats, names, pivot tables and charts.

    Calc changes some references on the way: ``=Data.A6`` without a ``$`` before the sheet moves
    along to another sheet or ``#REF!``, and a range in another file loses its second corner. Those
    formulas get the source's text again.
    """
    sheets.copyByName(source.getName(), name, sheets.getCount())
    target = sheets.getByName(name)
    used = used_range_address(source)

    def formulas(sheet: Any) -> Any:
        return sheet.getCellRangeByPosition(0, 0, used.EndColumn, used.EndRow).getFormulaArray()

    for row, (wanted, copied) in enumerate(zip(formulas(source), formulas(target))):
        for col, formula in enumerate(wanted):
            if formula == copied[col]:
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
