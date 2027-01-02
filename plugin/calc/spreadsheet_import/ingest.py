# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ingest Calc sheet snapshots into :class:`SheetModel`."""

from __future__ import annotations

import re
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

from plugin.calc.address_utils import A1_CELL_RE, format_address, format_range, split_sheet_prefix
from plugin.calc.bridge import used_range_address
from plugin.calc.error_detector import ErrorDetector, is_calc_error_display
from plugin.calc.python.cell_discovery import is_py_formula_text
from plugin.calc.python.formula_edit import normalize_formula_string
from plugin.calc.spreadsheet_import.graph import attach_graph_to_model
from plugin.calc.spreadsheet_import.models import CellRecord, CellType, SheetModel

_PROMPT_HEAD_RE = re.compile(r"^=\s*PROMPT\s*\(", re.IGNORECASE)
_NON_LOCAL_RE = re.compile(
    r"\"(?:[^\"]|\"\")*\"|(?P<sheet>\$?'(?:[^']|'')+'|\$?[^\W\d]\w*)[.!](?P<ref>\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)"
)


def _local_refs(formula_upper: str, sheet_upper: str) -> list[str]:
    # Refs to other sheets and text like "B2" name no cell on this sheet;
    # counting them would create false precedents and circular groups.
    def _mask(match: re.Match[str]) -> str:
        ref = match.group("ref")
        if ref is None:
            return " "
        return ref if split_sheet_prefix(match.group(0))[0] == sheet_upper else " "

    masked = _NON_LOCAL_RE.sub(_mask, formula_upper)
    return [f"{col}{row}" for col, row in A1_CELL_RE.findall(masked)]


def classify_cell(
    raw_val: Any,
    raw_formula: str,
    is_formula: Callable[[], bool] | None = None,
    error_display: Callable[[], str | None] | None = None,
) -> tuple[CellType, Any, str | None]:
    """Classify one cell from bulk ``getDataArray`` / ``getFormulaArray`` entries.

    ``is_formula`` asks the sheet whether the cell holds a formula. It is called only when the two
    entries cannot tell: a text cell "=B1" and a formula =B1 whose result is the text "=B1" read
    the same in both arrays.

    ``error_display`` resolves the canonical error token for a formula whose ``getDataArray``
    entry is ``None`` (``ScRangeToSequence::FillMixedArray``,
    ``sc/source/core/tool/rangeseq.cxx:269-273``, leaves error formulas empty).

    Returns ``(type, value, formula)``.
    """
    raw_text = raw_formula
    if raw_text.startswith("{") and raw_text.endswith("}"):
        # Array formulas keep the ``{=…}`` wrapper; normalize would strip the braces.
        return "array_formula", raw_val, raw_text
    if raw_text.startswith("=") and isinstance(raw_val, str) and raw_val == raw_text and not (is_formula is not None and is_formula()):
        # A text cell that starts with "=" (typed into a Text-formatted cell) reads the same in
        # getFormulaArray and getDataArray; a formula cell's data is its result, never its own text.
        return "constant", raw_val, None
    if raw_text.startswith("="):
        if is_py_formula_text(raw_text):
            return "py_formula", raw_val, raw_text
        if _PROMPT_HEAD_RE.match(normalize_formula_string(raw_text)):
            return "prompt", raw_val, raw_text
        if is_calc_error_display(raw_val) is not None:
            return "error", raw_val, raw_text
        if raw_val is None and error_display is not None:
            cell_err = error_display()
            if cell_err is not None:
                return "error", cell_err, raw_text
        return "formula", raw_val, raw_text
    if raw_val is not None and raw_val != "":
        return "constant", raw_val, None
    return "empty", None, None


def ingest_from_arrays(
    *,
    sheet_name: str,
    start_col: int,
    start_row: int,
    data_array: Sequence[Sequence[Any]],
    formula_array: Sequence[Sequence[str]],
    is_formula_at: Callable[[int, int], bool] | None = None,
    error_at: Callable[[int, int], str | None] | None = None,
) -> SheetModel:
    """Build a :class:`SheetModel` from mocked or UNO-fetched 2D arrays.

    ``is_formula_at(col, row)`` answers whether a cell holds a formula and ``error_at(col, row)``
    returns the canonical error token when a formula's ``getDataArray`` entry is ``None``; see
    ``classify_cell``.
    """
    if len(data_array) != len(formula_array):
        raise ValueError("data_array and formula_array row counts differ")

    end_row = start_row + max(len(data_array), 1) - 1
    end_col = start_col + max((len(r) for r in data_array), default=1) - 1
    used_range = format_range(start_col, start_row, end_col, end_row, collapse_single=True)
    cells: dict[str, CellRecord] = {}

    for row_idx, (data_row, formula_row) in enumerate(zip(data_array, formula_array, strict=True)):
        if len(formula_row) != len(data_row):
            raise ValueError(f"row {row_idx}: data and formula column counts differ")
        abs_row = start_row + row_idx
        for col_idx, (raw_val, raw_formula) in enumerate(zip(data_row, formula_row, strict=True)):
            abs_col = start_col + col_idx
            address = format_address(abs_col, abs_row)
            ask = (lambda c=abs_col, r=abs_row: is_formula_at(c, r)) if is_formula_at is not None else None
            ask_err = (lambda c=abs_col, r=abs_row: error_at(c, r)) if error_at is not None else None
            cell_type, value, formula = classify_cell(raw_val, raw_formula, ask, ask_err)
            cells[address] = CellRecord(address=address, type=cell_type, value=value, formula=formula)

    for cell in cells.values():
        if cell.formula:
            found = _local_refs(cell.formula.upper(), sheet_name.upper())
            # Self-refs (the cell's own address) and out-of-range refs are not precedents.
            cell.precedents = list(dict.fromkeys(ref for ref in found if ref in cells and ref != cell.address))

    model = SheetModel(sheet_name=sheet_name, used_range=used_range, cells=cells)
    return attach_graph_to_model(model)


def ingest_sheet(sheet: Any, *, range_addr: Any | None = None) -> SheetModel:
    """Ingest an open Calc sheet via bulk ``getDataArray`` / ``getFormulaArray``."""
    addr = range_addr if range_addr is not None else used_range_address(sheet)
    sheet_name = sheet.getName()

    cell_range = sheet.getCellRangeByPosition(addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow)
    data_array = cell_range.getDataArray()
    formula_array = cell_range.getFormulaArray()

    def is_formula_at(col: int, row: int) -> bool:
        return sheet.getCellByPosition(col, row).getType().value == "FORMULA"

    def error_at(col: int, row: int) -> str | None:
        return ErrorDetector.get_error_type(sheet.getCellByPosition(col, row)).get("code")

    return ingest_from_arrays(
        sheet_name=sheet_name,
        start_col=addr.StartColumn,
        start_row=addr.StartRow,
        data_array=data_array,
        formula_array=formula_array,
        is_formula_at=is_formula_at,
        error_at=error_at,
    )
