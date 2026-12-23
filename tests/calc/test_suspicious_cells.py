# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cells that work but look wrong (no soffice)."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.address_utils import format_address
from plugin.calc.suspicious_cells import SuspiciousCell, suspicious_cells


def _raw(rows: list[list[Any]], first_row: int = 0, first_column: int = 0) -> list[SuspiciousCell]:
    """Run suspicious_cells on rows shaped like getFormulaArray and getDataArray. A formula's value is 1."""
    formulas = [[c if isinstance(c, str) else str(c) for c in row] for row in rows]
    values = [[1.0 if isinstance(c, str) and c.startswith(("=", "{=")) else c if isinstance(c, str) else float(c) for c in row] for row in rows]
    return suspicious_cells(formulas, values, "Sheet1", first_row, first_column)


def look(rows: list[list[Any]], first_row: int = 0, first_column: int = 0) -> list[tuple[str, str, str]]:
    """Cells as typed, mapped to (A1 address, kind, confidence)."""
    return [(format_address(s.column, s.row), s.kind, s.confidence) for s in _raw(rows, first_row, first_column)]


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
        # Gap requires at least four matching formulas around it
        ([["x", 2, "=B1*7"], ["x", 2, 17], ["x", 2, 18], ["x", 2, "=B4*7"], ["x", 2, "=B5*7"]], []),
        ([["x", 2, "=B1*7"], ["x", 2, "=B2*7"], ["x", 2, 17], ["x", 2, 18], ["x", 2, "=B5*7"], ["x", 2, "=B6*7"]], [("C3", "typed", "likely"), ("C4", "typed", "likely")]),
        # Four are a block of their own
        (products(14, C5=1, C6=2, C7=3, C8=4), []),
        # The last cell, after exactly five formulas or more, with edge or empty after it
        (products(6, C6=17), [("C6", "typed", "likely")]),
        (products(9, C9=17), [("C9", "typed", "likely")]),
        (products(5, C5=17), []),
        (products(9, C8=17, C9=18), []),
        (products(9, C9=17) + [["", "", "note"]], []),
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
    # End rule: each formula reads the cell below, so the last one starts the chain
    assert look([[f"=A{i + 2}+1"] for i in range(8)] + [[100]]) == []
    # Gap rule: one or two typed cells read by surrounding formulas
    assert look([[f"=B{i + 1}*$A$5"] for i in range(4)] + [[0.2]] + [[f"=B{i + 1}*$A$5"] for i in range(5, 9)]) == []
    assert look([[f"=B{i + 1}*$A$5"] for i in range(4)] + [[0.2], [0.3]] + [[f"=B{i + 1}*$A$5"] for i in range(6, 10)]) == []
    # Gap read only by the formula before it, and gap read only by the formula after it
    assert look([[f"=A{i + 2}+1"] for i in range(4)] + [[10], [20]] + [[f"=A{i + 2}+1"] for i in range(6, 10)]) == []
    assert look([[1]] + [[f"=A{i}+1"] for i in range(1, 5)] + [[10], [20]] + [[f"=A{i}+1"] for i in range(7, 11)]) == []


def test_a_number_inside_a_neighbor_range_is_an_input() -> None:
    # Each formula in column B reads the row below via a range covering B itself
    rows: list[list[Any]] = [[1, f"=SUM(A{i + 2}:C{i + 2})", 1] for i in range(8)] + [[1, 100, 1]]
    assert look(rows) == []


def test_other_sheet_reference_is_not_an_input_here() -> None:
    # Same A1 coordinates on another sheet do not make this sheet's A9 an input
    assert look([[f"=Sheet2.A{i + 2}+1"] for i in range(8)] + [[100]]) == [("A9", "typed", "likely")]
    assert look([[f"=SUM(Sheet2.$A$1:A{i + 2})"] for i in range(8)] + [[100]]) == [("A9", "typed", "likely")]


def test_input_bands_are_not_mistakes() -> None:
    def formulas(r: int) -> list[str]:
        return [f"={format_address(c, r + 20)}*7" for c in range(6)]

    # One or two input rows between rows of formulas, in every column
    assert look([formulas(r) for r in range(3)] + [[1, 2, 3, 4, 5, 6]] + [formulas(r) for r in range(4, 7)]) == []
    assert look([formulas(r) for r in range(3)] + [[1, 2, 3, 4, 5, 6], [6, 5, 4, 3, 2, 1]] + [formulas(r) for r in range(5, 8)]) == []
    # One input column between columns of formulas, across all rows
    col_band: list[list[Any]] = [[f"={format_address(c + 10, r)}*7" for c in range(3)] + [5 + r] + [f"={format_address(c + 10, r)}*7" for c in range(4, 7)] for r in range(6)]
    assert look(col_band) == []
    # Typed last column beside formula columns, and typed bottom row under formula columns
    assert look([[f"={format_address(c, r + 20)}*7" for c in range(6)] + [100 + r] for r in range(8)]) == []
    assert look([[f"={format_address(c + 10, r)}*7" for c in range(6)] for r in range(6)] + [[1, 2, 3, 4, 5, 6]]) == []
    # Single typed end cell next to a column whose formulas continue is still reported
    assert look([[2, f"=A{i + 1}*7", f"=B{i + 1}*2"] for i in range(8)] + [[2, 17, "=B9*2"]]) == [("B9", "typed", "likely")]


def test_part_of_a_sheet() -> None:
    assert look([[f"=B{i + 11}*7"] for i in range(8)] + [[17]], first_row=10, first_column=2) == [("C19", "typed", "likely")]
    assert look([[1], [2], [3], [4], ["=SUM(C11:C13)"]], first_row=10, first_column=2) == [("C15", "range", "likely")]
    diff_rows: list[list[Any]] = [[2, f"=B{i + 11}*7"] if i != 4 else [2, "=B15+7"] for i in range(12)]
    assert look(diff_rows, first_row=10, first_column=1) == [("C15", "different", "maybe")]


def test_reasons_are_non_empty() -> None:
    assert all(s.reason for s in _raw(products(12, C5=17, C6=18)))
    assert all(s.reason for s in _raw(products(9, C9=17)))


def test_empty() -> None:
    assert look([]) == []
    assert look([[""]]) == []


def test_formula_showing_an_error_is_not_reported() -> None:
    # getDataArray gives None for a formula whose result is an error
    formulas = [[f"=B{i}*7"] for i in range(1, 10)]
    formulas[4] = ["=1/0"]
    values: list[list[Any]] = [[1.0] for _idx in formulas]
    assert [(s.row, s.kind) for s in suspicious_cells(formulas, values, "Sheet1", 10, 2)] == [(14, "different")]
    values[4] = [None]
    assert suspicious_cells(formulas, values, "Sheet1", 10, 2) == []


@pytest.mark.parametrize(
    ("sheet_name", "qualifier"),
    [("Sheet1", "Sheet1."), ("Sheet1", "$Sheet1."), ("My Sheet", "'My Sheet'."), ("a.b", "'a.b'."), ("O'Brien", "$'O''Brien'."), ("Q1", "'Q1'."), ("Übersicht", "Übersicht.")],
)
def test_own_sheet_reference_is_an_input(sheet_name: str, qualifier: str) -> None:
    formulas = [[f"={qualifier}A{i}+1"] for i in range(2, 10)] + [["100"]]
    values = [[1.0]] * 8 + [[100.0]]
    assert suspicious_cells(formulas, values, sheet_name) == []
    # The same text on another sheet does not read this sheet's A9
    assert [(s.row, s.kind) for s in suspicious_cells(formulas, values, "Other")] == [(8, "typed")]


@pytest.mark.parametrize(
    ("base", "same_sheet", "other_sheet"),
    [
        ("=B{row}*7", "=Sheet1.B{row}*7", "=Sheet2.B{row}*7"),
        ("=SUM(B:B)", "=SUM(Sheet1.B:B)", "=SUM(Sheet2.B:B)"),
        ("=SUM(1:1)", "=SUM(Sheet1.1:1)", "=SUM(Sheet2.1:1)"),
    ],
)
def test_own_sheet_qualifier_is_not_a_different_formula(base: str, same_sheet: str, other_sheet: str) -> None:
    rows: list[list[Any]] = [["x", 2, base.format(row=i + 1)] for i in range(12)]
    rows[4][2] = same_sheet.format(row=5)
    assert look(rows) == []
    rows[4][2] = other_sheet.format(row=5)
    assert look(rows) == [("C5", "different", "maybe")]


def test_same_sheet_name_in_a_text_or_another_file_is_kept() -> None:
    external = "'file:///tmp/x.ods'#$Sheet1."
    assert look([[f"={external}A{i + 2}+1"] for i in range(8)] + [[100]]) == [("A9", "typed", "likely")]
    assert look(products(12, C5='="Sheet1.B5"')) == [("C5", "different", "maybe")]
    assert '"Sheet1.B5"' in _raw(products(12, C5='="Sheet1.B5"'))[0].reason
    # A dotted function name whose prefix matches the sheet name stays intact
    t_rows = [[f"=B{i}*7"] for i in range(1, 10)]
    t_rows[4] = ["=T.TEST(A1:A5,B1:B5,2,1)"]
    findings = suspicious_cells(t_rows, [[1.0] for _idx in t_rows], "T")
    assert len(findings) == 1 and "T.TEST(" in findings[0].reason
