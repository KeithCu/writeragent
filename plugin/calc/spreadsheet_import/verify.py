# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify converted cells against ingest snapshot oracles."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from plugin.calc.error_detector import is_calc_error_display
from plugin.calc.python.cell_discovery import is_py_formula_text
from plugin.calc.spreadsheet_import.models import ConversionReport, SheetModel, VerifyMismatch

if TYPE_CHECKING:
    from collections.abc import Mapping


def _values_equal(expected: Any, actual: Any) -> tuple[bool, str]:
    if expected is None and actual is None:
        return True, ""
    exp_err = is_calc_error_display(expected)
    act_err = is_calc_error_display(actual)
    if exp_err is not None or act_err is not None:
        return exp_err == act_err, f"error display {expected!r} vs {actual!r}"
    if isinstance(expected, str) or isinstance(actual, str):
        return str(expected) == str(actual), f"string {expected!r} vs {actual!r}"
    if isinstance(expected, bool) or isinstance(actual, bool):
        return bool(expected) == bool(actual), f"bool {expected!r} vs {actual!r}"
    if expected is None or actual is None:
        return expected == actual, f"none {expected!r} vs {actual!r}"
    try:
        exp_f = float(expected)
        act_f = float(actual)
        if math.isnan(exp_f) and math.isnan(act_f):
            return True, ""
        # Calc's own additions differ from Python's in the last digits of a large number.
        if math.isclose(exp_f, act_f, rel_tol=1e-13, abs_tol=1e-9):
            return True, ""
        return False, f"float {exp_f} vs {act_f}"
    except (TypeError, ValueError):
        return expected == actual, f"other {expected!r} vs {actual!r}"


def verify_converted_cells(
    source: SheetModel,
    formulas: Mapping[str, str],
    report: ConversionReport,
    *,
    actual_values: dict[str, Any],
) -> list[VerifyMismatch]:
    """Compare converted cell values against the source ingest oracle."""
    failed: list[VerifyMismatch] = []
    for addr in report.converted:
        formula = formulas.get(addr)
        if not formula or not is_py_formula_text(formula):
            failed.append(
                VerifyMismatch(
                    address=addr,
                    expected="=PY(...)",
                    actual=formula,
                    message="missing PY formula",
                )
            )
            continue
        expected = source.cells[addr].value
        actual = actual_values[addr]
        ok, msg = _values_equal(expected, actual)
        if not ok:
            failed.append(VerifyMismatch(address=addr, expected=expected, actual=actual, message=msg))
    return failed
