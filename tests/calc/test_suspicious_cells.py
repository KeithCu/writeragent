# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cells that work but look wrong (no soffice)."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.address_utils import format_address
from plugin.calc.suspicious_cells import suspicious_cells


def look(rows: list[list[Any]], first_row: int = 0, first_column: int = 0) -> list[tuple[str, str, str]]:
    """Cells as typed, in the shapes of getFormulaArray and getDataArray. A formula's value is 1."""
    formulas = [[c if isinstance(c, str) else str(c) for c in row] for row in rows]
    values = [[1.0 if isinstance(c, str) and c.startswith(("=", "{=")) else c if isinstance(c, str) else float(c) for c in row] for row in rows]
    return [(format_address(s.column, s.row), s.kind, s.confidence) for s in suspicious_cells(formulas, values, first_row, first_column)]


def products(n: int, **change: Any) -> list[list[Any]]:
    """C = A * B, with some cells of column C replaced."""
    rows: list[list[Any]] = [[f"item {i}", 2, f"=B{i + 1}*7"] for i in range(n)]
    for name, cell in change.items():
        rows[int(name[1:]) - 1][2] = cell
    return rows


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (products(12), []),
        (products(12, C5=17), [("C5", "typed", "likely")]),
        (products(12, C5="=B5+7"), [("C5", "different", "maybe")]),
        ([[1], [2], [3], [4], ["=SUM(A1:A3)"]], [("A5", "range", "likely")]),
        # Two and three side by side: Odd Cell alone finds none of them
        (products(12, C5=17, C6=18), [("C5", "typed", "likely"), ("C6", "typed", "likely")]),
        (products(12, C5=17, C6=18, C7=19), [("C5", "typed", "likely"), ("C6", "typed", "likely"), ("C7", "typed", "likely")]),
        # Four are a block of their own
        (products(14, C5=1, C6=2, C7=3, C8=4), []),
        # The last cell, after five formulas or more
        (products(9, C9=17), [("C9", "typed", "likely")]),
        (products(5, C5=17), []),
        (products(9, C8=17, C9=18), []),
        # An array formula reads {=...} and is not a typed number
        (products(9, C9="{=SUM(B1:B8*7)}"), []),
        # A number that is text is not reported
        ([[1], [2], ["3"], [4]], []),
    ],
)
def test_suspicious_cells(rows: list[list[Any]], expected: list[tuple[str, str, str]]) -> None:
    assert look(rows) == expected


def test_along_a_row() -> None:
    row = [f"={format_address(i, 0)}*7" for i in range(10)]
    assert look([[2] * 10, [*row[:9], 17]]) == [("J2", "typed", "likely")]
    assert look([[2] * 10, [*row[:4], 17, 18, *row[6:]]]) == [("E2", "typed", "likely"), ("F2", "typed", "likely")]


def test_a_number_the_formulas_read_is_an_input() -> None:
    # Each formula reads the cell below: the last one is where the chain starts
    rows = [[f"=A{i + 2}+1"] for i in range(8)] + [[100]]
    assert look(rows) == []


def test_a_number_inside_a_neighbor_range_is_an_input() -> None:
    # Each formula in column B reads the row below via a range covering B itself
    rows: list[list[Any]] = [[1, f"=SUM(A{i + 2}:C{i + 2})", 1] for i in range(8)] + [[1, 100, 1]]
    assert look(rows) == []


def test_a_row_of_inputs_is_not_a_mistake() -> None:
    # Two input rows between rows of formulas, in every column
    def formulas(r: int) -> list[str]:
        return [f"={format_address(c, r + 20)}*7" for c in range(6)]

    rows: list[list[Any]] = [formulas(r) for r in range(3)] + [[1, 2, 3, 4, 5, 6], [6, 5, 4, 3, 2, 1]] + [formulas(r) for r in range(5, 8)]
    assert look(rows) == []


def test_part_of_a_sheet() -> None:
    rows = [[f"=B{i + 11}*7"] for i in range(8)] + [[17]]
    assert look(rows, first_row=10, first_column=2) == [("C19", "typed", "likely")]


def test_empty() -> None:
    assert look([]) == []
    assert look([[""]]) == []
