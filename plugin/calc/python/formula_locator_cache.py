# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Formula cell location for Calc =PY() formulas with array-formula origin detection.

Locations are memoized for one add-in execution (``bind_formula_locate_memo``); ``FormulaOrigin`` is
the record callers carry once they have located the cell.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Any, Iterator

from plugin.calc.address_utils import parse_address, split_sheet_prefix
from plugin.calc.calc_utils import CELL_FLAG_FORMULA
from plugin.calc.python.formula_edit import PyFormula
from plugin.framework.errors import uno_read

_Location = tuple[Any, Any, tuple[int, int]]
_LocateMemo = dict[tuple[int, str], _Location | None]


@dataclass(frozen=True, slots=True)
class FormulaOrigin:
    """The one =PY() cell this call runs in: sheet and cell objects, the sheet's name, 0-based row and column."""

    sheet: Any
    cell: Any
    sheet_name: str
    row: int
    col: int

    @classmethod
    def from_located(cls, located: _Location) -> FormulaOrigin:
        sheet, cell, (row, col) = located
        return cls(sheet, cell, uno_read(sheet.getName, ""), row, col)

# Rows read at a time while looking for the calling cell.
_LOCATE_ROWS = 50

# One memo per add-in execution (bind_formula_locate_memo); a None value means no unique origin.
_LOCATE_MEMO: contextvars.ContextVar[_LocateMemo | None] = contextvars.ContextVar("_LOCATE_MEMO", default=None)


class bind_formula_locate_memo:  # Named like a function: callers write ``with bind_formula_locate_memo():``.
    """Bind a fresh per-call formula location memo dictionary.

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _token: contextvars.Token[_LocateMemo | None] | None

    def __init__(self) -> None:
        self._token = None

    def __enter__(self) -> None:
        self._token = _LOCATE_MEMO.set({})

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if self._token is not None:
            _LOCATE_MEMO.reset(self._token)

def _code_strings_match(extracted: str | None, code_str: str) -> bool:
    if extracted is None:
        return False
    ext_norm = extracted.replace("\r\n", "\n").strip()
    code_norm = code_str.replace("\r\n", "\n").strip()
    return ext_norm == code_norm


def _resolve_ref_cell(sheet: Any, doc: Any | None, code_ref: str) -> Any | None:
    try:
        sheet_prefix, bare = split_sheet_prefix(code_ref.strip())
        bare = bare.replace("$", "").strip()
        if not bare:
            return None
        col, row = parse_address(bare)
        target_sheet = sheet
        if sheet_prefix and sheet.getName() != sheet_prefix:
            if doc is None:
                return None
            sheets = doc.getSheets()
            target_sheet = uno_read(lambda: sheets.getByName(sheet_prefix), None)
            if target_sheet is None:
                return None
        return target_sheet.getCellByPosition(col, row)
    except Exception:
        return None


def is_matching_py_formula(formula: str, code_str: str, *, sheet: Any | None = None, doc: Any | None = None) -> bool:
    """True if formula is a =PY() / =PYTHON() call whose code argument equals code_str."""
    if not formula or not code_str:
        return False
    if "PY" not in formula.upper():
        return False
    parsed = PyFormula.parse(formula)
    if parsed is None:
        return False
    if parsed.code_is_ref:
        if sheet is not None and parsed.code:
            ref_cell = _resolve_ref_cell(sheet, doc, parsed.code)
            if ref_cell is not None:
                cell_text = uno_read(ref_cell.getString, "")
                return _code_strings_match(cell_text, code_str)
        return False
    return _code_strings_match(parsed.code, code_str)


def iter_range_formula_texts(sheet: Any, cell_range: Any, *, skip_cell_errors: bool = False) -> Iterator[tuple[int, int, str]]:
    """Yield (row, col, formula_text). getFormulaArray() runs before the first yield.
    Fallback getFormula() errors propagate unless skip_cell_errors."""
    addr = cell_range.getRangeAddress()
    formula_matrix = uno_read(cell_range.getFormulaArray, None)
    if isinstance(formula_matrix, (list, tuple)) and len(formula_matrix) > 0:
        for r_idx, row_formulas in enumerate(formula_matrix):
            row = addr.StartRow + r_idx
            for c_idx, formula in enumerate(row_formulas):
                yield (row, addr.StartColumn + c_idx, str(formula or ""))
    else:
        for row in range(addr.StartRow, addr.EndRow + 1):
            for col in range(addr.StartColumn, addr.EndColumn + 1):
                try:
                    cell = sheet.getCellByPosition(col, row)
                    formula = cell.getFormula()
                except Exception:
                    if skip_cell_errors:
                        continue
                    raise
                yield (row, col, formula)


def _array_block_origin(sheet: Any, col: int, row: int) -> tuple[int, int] | None:
    """Return top-left (row, col) if cell is part of a multi-cell array formula block.

    Matches the cursor check in plugin/calc/manipulator.py _array_block.
    collapseToCurrentArray() on an ordinary cell collapses to that cell
    (End == Start); the getArrayFormula() check is what stops a fill-down
    from being treated as an array formula.
    """
    def _probe() -> tuple[int, int] | None:
        cursor = sheet.createCursorByRange(sheet.getCellRangeByPosition(col, row, col, row))
        cursor.collapseToCurrentArray()
        addr = cursor.getRangeAddress()
        if addr.StartColumn == addr.EndColumn and addr.StartRow == addr.EndRow:
            return None
        rng = sheet.getCellRangeByPosition(addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow)
        if not rng.getArrayFormula():
            return None
        return (addr.StartRow, addr.StartColumn)

    return uno_read(_probe, None)


def iter_matching_formula_origins(sheet: Any, code_str: str, doc: Any | None = None) -> Iterator[tuple[Any, int, int]]:
    """The matching formula origins on *sheet* as (cell, row, column), one per queryContentCells range or more.

    Duplicate ``=PY("same")`` cells are indistinguishable (XAddIn has no calling cell), so a caller that
    needs a unique origin stops at the second one: first-match would spill into the wrong formula.
    Formulas are read a block of rows at a time, so in a filled-down column that stop comes early.
    Matrix/array formulas are one origin (top-left).
    """
    formula_cells = sheet.queryContentCells(CELL_FLAG_FORMULA)
    for i in range(formula_cells.getCount()):
        addr = formula_cells.getByIndex(i).getRangeAddress()
        first: tuple[int, int] | None = None
        found: set[tuple[int, int]] = set()
        for start in range(addr.StartRow, addr.EndRow + 1, _LOCATE_ROWS):
            rows = sheet.getCellRangeByPosition(addr.StartColumn, start, addr.EndColumn, min(start + _LOCATE_ROWS - 1, addr.EndRow))
            for r, c, formula_str in iter_range_formula_texts(sheet, rows):
                if not is_matching_py_formula(formula_str, code_str, sheet=sheet, doc=doc):
                    continue
                if first is None:
                    first = (r, c)
                    continue
                for hit in ((r, c),) if found else (first, (r, c)):
                    origin = _array_block_origin(sheet, hit[1], hit[0]) or hit
                    if origin not in found:
                        found.add(origin)
                        yield sheet.getCellByPosition(origin[1], origin[0]), *origin
        if first is not None and not found:
            yield sheet.getCellByPosition(first[1], first[0]), *first


def collect_matching_formula_origins(sheet: Any, code_str: str, doc: Any | None = None) -> list[tuple[Any, int, int]]:
    """All matching formula origins on *sheet*; see ``iter_matching_formula_origins``."""
    return list(iter_matching_formula_origins(sheet, code_str, doc))


def locate_formula_cell_in_doc(doc: Any, code_str: str) -> _Location | None:
    """Find unique (sheet, cell, (row, col)) for this Python formula in *doc*.

    Returns None when zero or two+ origins match: XAddIn has no calling cell, so
    spilling from the first hit writes the wrong formula.
    """
    memo = _LOCATE_MEMO.get()
    key = (id(doc), code_str)
    if memo is not None and key in memo:
        return memo[key]

    sheets = doc.getSheets()
    origins = ((sheet, cell, (r, c)) for sheet in map(sheets.getByIndex, range(sheets.getCount())) for cell, r, c in iter_matching_formula_origins(sheet, code_str, doc))
    first, second = next(origins, None), next(origins, None)
    res = first if second is None else None
    if memo is not None:
        memo[key] = res
    return res
