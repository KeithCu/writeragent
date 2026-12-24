# SPDX-License-Identifier: GPL-3.0-or-later
"""Write a DAG conversion report into the open Calc document on OnLoadFinished: ;-separated =PY formulas, with a spill clear before each rewrite."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.calc.excel_py_convert.models import find_sheet_ci
from plugin.calc.excel_py_convert.parse_excel_ooxml import row_col_1based, a1_span_bounds
from plugin.calc.python.spill import SPILL_CLEAR_FLAGS
from plugin.framework.errors import best_effort

if TYPE_CHECKING:
    from plugin.calc.excel_py_convert.models import ConversionReport

log = logging.getLogger(__name__)


def apply_dag_formulas_to_calc_doc(doc: Any, report: ConversionReport) -> list[str]:
    """Write converted formulas onto *doc*. Returns error strings. Preflights all sheets and formulas before mutating. If a write fails, the formulas already changed are restored."""
    errors: list[str] = []

    sheets = doc.getSheets()
    sheet_names = {str(n): str(n) for n in sheets.getElementNames()}

    planned_cells: list[tuple[Any, str, str, str]] = []
    for cell in report.cells:
        if not cell.converted or not cell.converted_code:
            continue
        name = find_sheet_ci(sheet_names, cell.sheet)
        if name is None:
            errors.append(f"unmapped sheet {cell.sheet!r} for cell {cell.cell}")
            continue
        sheet = sheets.getByName(name)
        # to_dag stores the ;-separated =PY formula on every converted cell, so this writes exactly what the report says.
        formula = cell.dag_formula
        if not formula:
            errors.append(f"{cell.sheet}!{cell.cell}: converted cell has no dag_formula")
            continue
        array_ref = cell.array_ref or ""
        if array_ref:
            bounds = a1_span_bounds(array_ref)
            a_row, a_col = row_col_1based(cell.cell)
            if bounds is None or not (
                bounds[0][0] <= a_col <= bounds[1][0]
                and bounds[0][1] <= a_row <= bounds[1][1]
            ):
                errors.append(f"{cell.sheet}!{cell.cell}: invalid array_ref {array_ref!r}")
                continue
            (c1, r1), (c2, r2) = bounds
            if c1 == c2 and r1 == r2:
                array_ref = ""
        planned_cells.append((sheet, cell.cell, formula, array_ref))

    if errors:
        return errors

    journal: list[tuple[str, str, Any]] = []

    def _rollback() -> list[str]:
        failed: list[str] = []
        for label, detail, fn in reversed(journal):
            try:
                fn()
            except Exception as exc:
                log.warning("excel_py apply: rollback %s failed for %s: %s", label, detail, exc)
                failed.append(f"rollback incomplete: {label} {detail}: {exc}")
        return failed

    for sheet, coord, formula, array_ref in planned_cells:
        try:
            uno_cell = sheet.getCellRangeByName(coord)
            prev_formula = uno_cell.getFormula()
            journal.append(("setFormula", coord, lambda c=uno_cell, prev=prev_formula: c.setFormula(prev)))
            if array_ref:
                sheet.getCellRangeByName(array_ref).clearContents(SPILL_CLEAR_FLAGS)
            uno_cell.setFormula(formula)
        except Exception as exc:
            errors.append(f"{sheet.getName()}!{coord}: {exc}")
            errors.extend(_rollback())
            best_effort(doc.calculateAll, "calculateAll after Excel PY apply rollback")
            return errors

    best_effort(doc.calculateAll, "calculateAll after Excel PY apply")
    return []
