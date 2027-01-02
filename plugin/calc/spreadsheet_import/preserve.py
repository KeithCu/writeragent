# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalize existing PY formulas, copy the sheet and write the new formulas onto the copy."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.calc.address_utils import parse_address
from plugin.calc.calc_utils import restore_copied_sheet_refs
from plugin.calc.python.formula_edit import CALC_PYTHON_FN, PyFormula, assemble_python_formula, build_data_suffix

if TYPE_CHECKING:
    from collections.abc import Mapping

log = logging.getLogger(__name__)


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


def copy_sheet(
    doc: Any,
    sheets: Any,
    source: Any,
    name: str,
    *,
    undo_title: str | None = None,
) -> Any:
    """Copy *source* to the end of the workbook as *name*, with its formats, names, pivot tables and charts.

    Calc shifts relative cross-sheet references in formulas, sheet-local named ranges,
    conditional formats, and validations on the way; ``restore_copied_sheet_refs`` repairs all
    of them while leaving pass-through formulas that explicitly name *source* pointing there.
    """
    sheets.copyByName(source.getName(), name, sheets.getCount())
    target = sheets.getByName(name)
    # The importer places a converted copy beside the original sheet, so pass-through formulas
    # that explicitly name *source* keep pointing at *source* rather than *target*.
    unfixed, unchecked = restore_copied_sheet_refs(
        doc, source, target, retarget_self=False, undo_title=undo_title
    )
    if unfixed:
        log.warning("Could not adjust shifted references on '%s': %s", name, ", ".join(unfixed))
    if unchecked:
        log.warning("Could not check formula thresholds on '%s': %s", name, ", ".join(unchecked))
    return target


def apply_formulas_to_sheet(target_sheet: Any, formulas: Mapping[str, str]) -> None:
    """Write *formulas* (by cell address) onto *target_sheet*, which already holds everything else.

    The other cells are not touched: written again, a link to a missing file loses its stored value
    and an array formula turns into text.
    """
    for address, formula in formulas.items():
        col, row = parse_address(address)
        target_sheet.getCellByPosition(col, row).setFormula(formula)
