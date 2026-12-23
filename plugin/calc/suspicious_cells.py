# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cells in a sheet that work but look wrong. Pure Python, no UNO."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Sequence

from plugin.calc.address_utils import split_sheet_prefix
from plugin.contrib.oddcell import oddcell_rules as rules

# Thresholds come from a trial on real workbooks; loosening them for recall adds
# false alarms, which cost more than missed cells.
MIN_END_RUN = 5  # matching formulas required right before a typed last cell
MAX_GAP = 3  # maximum contiguous typed numbers inside a formula run
MIN_AROUND = 4  # combined matching formulas on both sides; matches oddcell_rules.py:103 (< 4)

# Group 1 is text to skip: a string literal, or a quoted file name in an external
# reference ('file:///x.ods'#$Sheet1.A1). Otherwise the match is a sheet qualifier
# before a cell, whole-column, or whole-row reference; one after "#" names a sheet
# of that other file.
_QUALIFIER = re.compile(r"""("(?:[^"]|"")*"|'(?:[^']|'')*'(?![.']))|(?<![#$\w.])\$?(?:'(?:[^']|'')+'|[^\W\d]\w*)\.(?=\$?(?:[A-Za-z]{1,3}(?:\$?[0-9]|:)|[0-9]+:))""")

_CellKind = tuple[str, str | None]


class SuspiciousCell(NamedTuple):
    """A sheet cell that computes without error but breaks its local pattern."""

    row: int
    column: int
    kind: str  # "typed", "range", or "different"
    confidence: str  # "likely" or "maybe"
    reason: str


def suspicious_cells(formulas: Sequence[Sequence[str]], values: Sequence[Sequence[Any]], sheet_name: str, first_row: int = 0, first_column: int = 0) -> list[SuspiciousCell]:
    """Find suspicious cells in a block shaped like ``getFormulaArray`` and ``getDataArray``.

    *sheet_name* is the unquoted name of the sheet the block is on.
    *first_row* and *first_column* are 0-based sheet offsets for the block origin.
    Returns findings sorted by ``(row, column, kind, confidence, reason)``.
    """
    # Calc's getFormulaArray() wraps array formulas in "{=...}" via
    # ScFormulaCell::GetFormula (sc/source/core/data/formulacell.cxx) and keeps
    # explicit qualifiers for the current sheet. Unwrap array formulas so Odd Cell
    # and _typed_runs classify them as formulas rather than typed numbers, and drop
    # own-sheet qualifiers so =Sheet1.A2 on Sheet1 reads like =A2 for both rule sets
    # (reason text quotes this normalized formula).
    unwrapped = [[_unqualify(f[1:-1] if f.startswith("{=") and f.endswith("}") else f, sheet_name) for f in row] for row in formulas]
    runs = _typed_runs(unwrapped, values, first_row, first_column)
    found: dict[tuple[int, int], SuspiciousCell] = {}
    for finding in rules.check(unwrapped, values, first_row, first_column):
        # Skip erroring formulas: getDataArray() gives void/None for them via
        # ScRangeToSequence::FillMixedArray (sc/source/core/tool/rangeseq.cxx),
        # and detect_errors owns cells showing an error. We also pass no errors=
        # to check(), so Odd Cell's "error" kind never appears.
        if values[finding.row - first_row][finding.column - first_column] is None:
            continue
        # Drop "text" (numbers stored as text): it was noisy on real workbooks, with
        # nearly all reports coming from a few files. Keep Odd Cell's "typed" findings
        # only when _typed_runs agrees, so one-cell gaps go through the same
        # neighbor-reference and input-band guards as wider gaps.
        if finding.kind != "text" and (finding.kind != "typed" or (finding.row, finding.column) in runs):
            confidence = "maybe" if finding.kind == "different" else "likely"
            found[finding.row, finding.column] = SuspiciousCell(finding.row, finding.column, finding.kind, confidence, f"{finding.title}. {finding.detail}")
    for (row, col), where in runs.items():
        if where != "single":
            reason = "A number between formulas." if where == "gap" else "A number at the end of a run of formulas."
            found.setdefault((row, col), SuspiciousCell(row, col, "typed", "likely", reason))
    return sorted(found.values())


def _unqualify(formula: str, sheet_name: str) -> str:
    """Drop *sheet_name* qualifiers, so ``=Sheet1.A2`` on Sheet1 reads as ``=A2``."""

    def drop(m: re.Match[str]) -> str:
        return "" if not m.group(1) and split_sheet_prefix(m.group(0) + "A1")[0] == sheet_name else m.group(0)

    return _QUALIFIER.sub(drop, formula) if formula.startswith("=") else formula


def _count(line: Sequence[_CellKind], index: int, step: int, own: str | None) -> int:
    """Count consecutive formula cells matching *own* starting at *index* in direction *step*."""
    n = 0
    while 0 <= index < len(line) and line[index] == ("formula", own):
        n += 1
        index += step
    return n


def _reads(formula: str, cells: Sequence[tuple[int, int]]) -> bool:
    """Return True when *formula*'s same-sheet references cover any cell in *cells* (making it an input)."""
    boxes: list[tuple[int, int, int, int]] = []
    matches = [m for m in rules.REFERENCE.finditer(formula) if m.group(4)]
    pts: list[tuple[int, int, int, int]] = [(int(m.group(6)) - 1, rules.column_number(m.group(4)), m.start(), m.end()) for m in matches]
    idx = 0
    while idx < len(pts):
        r, c, start, end = pts[idx]
        if idx + 1 < len(pts) and formula[end : pts[idx + 1][2]] == ":":
            r2, c2 = pts[idx + 1][0], pts[idx + 1][1]
            idx += 1
        else:
            r2, c2 = r, c
        if formula[start - 1] != ".":
            boxes.append((min(r, r2), min(c, c2), max(r, r2), max(c, c2)))
        idx += 1
    return any(top <= r <= bottom and left <= c <= right for top, left, bottom, right in boxes for r, c in cells)


def _typed_runs(formulas: Sequence[Sequence[str]], values: Sequence[Sequence[Any]], first_row: int = 0, first_column: int = 0) -> dict[tuple[int, int], str]:
    """Find typed gaps (1 to MAX_GAP cells) and typed end cells in formula runs.

    Returns ``{(row, column): "single" | "gap" | "end"}`` in 0-based sheet coordinates.
    """
    height = len(values)
    width = len(values[0]) if height else 0

    # Mirrors the nested at() in oddcell_rules.py:70-79, which cannot be imported because
    # it is local to check() and the vendored file is kept verbatim.
    def at(r: int, c: int) -> _CellKind:
        f, v = formulas[r][c], values[r][c]
        if rules.is_formula(f):
            return "formula", rules.relative(f, r + first_row, c + first_column)
        if rules.is_number(v):
            return "number", None
        return ("text" if v not in ("", None) else "empty"), None

    cells = [[at(r, c) for c in range(width)] for r in range(height)]
    found: dict[tuple[int, int], str] = {}
    for down in (True, False):
        outer, inner = (width, height) if down else (height, width)
        for a in range(outer):
            line = [cells[b][a] if down else cells[a][b] for b in range(inner)]
            b = 0
            while b < inner:
                if line[b][0] != "number" or b == 0 or line[b - 1][0] != "formula":
                    b += 1
                    continue
                e = b
                while e < inner and line[e][0] == "number":
                    e += 1
                own = line[b - 1][1]
                before = _count(line, b - 1, -1, own)
                spots = [(i, a) if down else (a, i) for i in range(b, e)]
                here = [(r + first_row, c + first_column) for r, c in spots]
                before_cell = (b - 1, a) if down else (a, b - 1)
                if e < inner and line[e] == ("formula", own) and e - b <= MAX_GAP:
                    after = _count(line, e, 1, own)
                    after_cell = (e, a) if down else (a, e)
                    if before + after >= MIN_AROUND and not _reads(formulas[before_cell[0]][before_cell[1]], here) and not _reads(formulas[after_cell[0]][after_cell[1]], here) and not _input_band(cells, [before_cell, *spots, after_cell], down, closed=True):
                        if e - b > 1:
                            found.update((h, "gap") for h in here)
                        else:
                            found.setdefault(here[0], "single")
                elif e - b == 1 and before >= MIN_END_RUN and (e == inner or line[e][0] == "empty"):
                    if not _reads(formulas[before_cell[0]][before_cell[1]], here) and not _input_band(cells, [before_cell, *spots], down, closed=False):
                        found.setdefault(here[0], "end")
                b = e
    return found


def _input_band(cells: Sequence[Sequence[_CellKind]], line: Sequence[tuple[int, int]], down: bool, closed: bool) -> bool:
    """Return True when an adjacent parallel strip has the same formula/number shape (a row or column of inputs)."""
    height = len(cells)
    width = len(cells[0]) if height else 0
    for side in (-1, 1):
        near = [(r, c + side) if down else (r + side, c) for r, c in line]
        kinds = [cells[r][c][0] if 0 <= r < height and 0 <= c < width else "empty" for r, c in near]
        if closed:
            if kinds[0] == kinds[-1] == "formula" and set(kinds[1:-1]) == {"number"}:
                return True
        elif kinds[0] == "formula" and set(kinds[1:]) == {"number"}:
            return True
    return False
