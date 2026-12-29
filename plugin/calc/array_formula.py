# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Which formulas return an array, and where their result goes.

LibreOffice does not spill: ``=SORT(FILTER(...))`` written into one cell with
``setFormula`` shows a single value; the rest of the result is silently gone.
It has to be entered as an array formula on a range of the right size.

Detection is pure Python (no UNO). The write path measures size and calls
``setArrayFormula``. Adapted from nelson-mcp ``afc8cbd8`` / #2631.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

from plugin.calc.address_utils import MAX_COL, MAX_ROW
from plugin.calc.python.formula_edit import PyFormula, match_py_alias
from plugin.framework.errors import CalcError


class CellRect(NamedTuple):
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    def from_address(cls, addr: Any) -> CellRect:
        return cls(int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow))

    def overlaps(self, other: CellRect) -> bool:
        return (
            self.left <= other.right
            and other.left <= self.right
            and self.top <= other.bottom
            and other.top <= self.bottom
        )


# Functions whose result is an array when they are what the formula returns.
# Matching uses .upper(); names are the canonical English uppercase forms.
ARRAY_FUNCTIONS = frozenset({
    # Dynamic array functions
    "FILTER",
    "SORT",
    "SORTBY",
    "UNIQUE",
    "SEQUENCE",
    "RANDARRAY",
    # Matrix functions
    "TRANSPOSE",
    "MMULT",
    "MINVERSE",
    "FREQUENCY",
    "LINEST",
    "LOGEST",
    "TREND",
    "GROWTH",
    "MUNIT",
    # Shape / manipulation functions
    "CHOOSECOLS",
    "CHOOSEROWS",
    "HSTACK",
    "VSTACK",
    "TAKE",
    "DROP",
    "EXPAND",
    "WRAPROWS",
    "WRAPCOLS",
    "TOCOL",
    "TOROW",
    "TEXTSPLIT",
})

_ARRAY_PASSTHROUGH = frozenset({"IF", "IFS", "IFERROR", "IFNA", "LET", "CHOOSE", "SWITCH"})

# Cap on probe/result size to prevent out-of-memory on runaway arrays.
MAX_ARRAY_CELLS = 100_000

_CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(")


def skip_quoted(s: str, i: int) -> int:
    """Index after the closing quote; *i* points at the opening quote.

    The quote character is ``s[i]`` (``"`` or ``'``). A doubled quote is an
    escape (Calc ``""``, sheet-name ``''``), not the end. Unclosed runs to
    ``len(s)``.
    """
    q = s[i]
    j = i + 1
    n = len(s)
    while j < n:
        if s[j] == q:
            if j + 1 < n and s[j + 1] == q:
                j += 2
                continue
            return j + 1
        j += 1
    return n


def _scan_calls(formula: str) -> Iterator[tuple[str, int]]:
    text = formula[1:] if formula.startswith("=") else formula
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'":
            i = skip_quoted(text, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        else:
            match = _CALL.match(text, i)
            if match and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_.")):
                fn = match.group(1).upper().removeprefix("_XLFN.").removeprefix("_XLWS.")
                yield fn, depth
                # Land on '(' so this '(' counts on the next iteration.
                # =SUM(FILTER(...)) then yields FILTER at depth 1.
                i = match.end() - 1
                continue
        i += 1


def nests_py_call(formula: str) -> bool:
    """True when *formula* calls ``=PY`` / ``=PYTHON`` but is not one valid such call.

    Also true when a single ``=PY`` call does not parse (for example, unclosed
    or with undoubled quotes). Text inside quotes is ignored.
    """
    if "PY" not in formula.upper():
        return False
    calls = list(_scan_calls(formula))
    py_count = sum(match_py_alias(f"{name}(", require_equals=False) is not None for name, _depth in calls)
    if not py_count:
        return False
    top_count = sum(depth == 0 for _name, depth in calls)
    # PyFormula.parse also accepts =PY(..)+SUM(..) and =PY(..;PY(..)), so the calls are counted as well.
    return py_count > 1 or top_count != 1 or PyFormula.parse(formula) is None


def returns_array(formula: str, forced: bool | None = None) -> bool:
    """True when *formula* should be entered as an array formula.

    *forced* (the tool's ``array`` argument) wins when given. Otherwise a
    formula is an array formula when a function it calls at the top level
    returns an array, or when a passthrough function at the top level
    contains an array function call at any depth.
    """
    if forced is not None:
        return forced
    if not formula.startswith("=") or len(formula) <= 1:
        return False
    calls = list(_scan_calls(formula))
    top = {name for name, depth in calls if depth == 0}
    names = {name for name, _depth in calls}
    return bool(top & ARRAY_FUNCTIONS) or (
        bool(top & _ARRAY_PASSTHROUGH) and bool(names & ARRAY_FUNCTIONS)
    )


def plan_target(c1: int, r1: int, c2: int, r2: int, rows: int, cols: int) -> tuple[CellRect, list[str]]:
    """Determine the destination rectangle and any truncation/padding notes."""
    explicit = (c1, r1) != (c2, r2)
    notes: list[str] = []
    if explicit:
        height, width = r2 - r1 + 1, c2 - c1 + 1
        if height * width > MAX_ARRAY_CELLS:
            raise CalcError(f"The target range is {height} x {width} cells, over the {MAX_ARRAY_CELLS}-cell limit.")
        if rows > height or cols > width:
            notes.append(f"The result is {rows} x {cols} but the range is {height} x {width}: the rest is cut (result_does_not_fit).")
        elif rows < height or cols < width:
            # ScMatrixImpl::ValidColRowReplicated (sc/source/core/tool/scmatrix.cxx): a block repeats a one-row or one-column result.
            parts = []
            if rows == 1 < height or cols == 1 < width:
                parts.append("a single row or column is repeated")
            if 1 < rows < height or 1 < cols < width:
                parts.append("cells past the result show #N/A")
            notes.append(f"The result is {rows} x {cols}, smaller than the range: {' and '.join(parts)}.")
        target = CellRect(c1, r1, c2, r2)
    else:
        if rows * cols > MAX_ARRAY_CELLS:
            raise CalcError(f"The result is {rows} x {cols} cells, over the {MAX_ARRAY_CELLS}-cell limit.")
        end_col = c1 + cols - 1
        end_row = r1 + rows - 1
        if end_col > MAX_COL or end_row > MAX_ROW:
            raise CalcError(f"Result range passes sheet bounds: column {end_col} > {MAX_COL} or row {end_row} > {MAX_ROW}.")
        target = CellRect(c1, r1, end_col, end_row)
    return target, notes
