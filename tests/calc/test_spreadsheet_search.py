# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for shared Calc cell search helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from plugin.calc.calc_utils import FORMULA, TEXT
from plugin.calc.spreadsheet_search import configure_search_descriptor, search_spreadsheet_cells


class _FakeCell:
    def __init__(self, col: int, row: int, val: str, *, formula: str | None = None) -> None:
        self._col = col
        self._row = row
        self._val = val
        self._formula = formula

    def getCellAddress(self) -> SimpleNamespace:
        return SimpleNamespace(Column=self._col, Row=self._row)

    def getString(self) -> str:
        return self._val

    def getType(self) -> int:
        return FORMULA if self._formula is not None else TEXT

    def getFormula(self) -> str:
        return self._formula if self._formula is not None else self._val


class _FakeSearchDescriptor:
    def __init__(self) -> None:
        self.SearchString = ""
        self.SearchRegularExpression = False
        self.SearchCaseSensitive = False
        self.SearchFiltered = False


class _FakeSheet:
    def __init__(self, name: str, cells: list[_FakeCell] | None = None) -> None:
        self._name = name
        self._cells = cells or []
        self.find_next_calls = 0

    def getName(self) -> str:
        return self._name

    def createSearchDescriptor(self) -> _FakeSearchDescriptor:
        return _FakeSearchDescriptor()

    def findFirst(self, sd: Any) -> _FakeCell | None:
        if not self._cells:
            return None
        return self._cells[0]

    def findNext(self, cell: Any, sd: Any) -> _FakeCell | None:
        self.find_next_calls += 1
        try:
            idx = self._cells.index(cell)
        except ValueError:
            return None
        if idx + 1 < len(self._cells):
            return self._cells[idx + 1]
        return None


class _FakeSheetsCollection:
    def __init__(self, sheets: dict[str, _FakeSheet]) -> None:
        self._sheets = sheets

    def getElementNames(self) -> tuple[str, ...]:
        return tuple(self._sheets.keys())

    def getByName(self, name: str) -> _FakeSheet:
        return self._sheets[name]

    def hasByName(self, name: str) -> bool:
        return name in self._sheets


class _FakeController:
    def __init__(self, active_sheet: _FakeSheet) -> None:
        self._active_sheet = active_sheet

    def getActiveSheet(self) -> _FakeSheet:
        return self._active_sheet


class _FakeDoc:
    def __init__(self, sheets: list[_FakeSheet]) -> None:
        self._sheets = {s.getName(): s for s in sheets}
        self._controller = _FakeController(sheets[0] if sheets else _FakeSheet("Empty"))

    def getSheets(self) -> _FakeSheetsCollection:
        return _FakeSheetsCollection(self._sheets)

    def getCurrentController(self) -> _FakeController:
        return self._controller


def test_search_returns_one_row_per_adjacent_cell() -> None:
    # Regression for ScTable::SearchAll joining adjacent hits into ScCellRangeObj
    # which lacks getCellAddress()/getString().
    sheet = _FakeSheet("Sheet1", [_FakeCell(0, 0, "valA1"), _FakeCell(0, 1, "valA2")])
    doc = _FakeDoc([sheet])

    matches = search_spreadsheet_cells(doc, "val")
    assert len(matches) == 2
    assert matches[0] == {"sheet": "Sheet1", "cell": "A1", "value": "valA1"}
    assert matches[1] == {"sheet": "Sheet1", "cell": "A2", "value": "valA2"}


def test_search_respects_max_results() -> None:
    sheet = _FakeSheet(
        "Sheet1",
        [_FakeCell(0, 0, "1"), _FakeCell(0, 1, "2"), _FakeCell(0, 2, "3")],
    )
    doc = _FakeDoc([sheet])

    matches = search_spreadsheet_cells(doc, "pattern", max_results=2)
    assert len(matches) == 2
    assert [m["cell"] for m in matches] == ["A1", "A2"]


def test_search_stops_between_hits() -> None:
    sheet = _FakeSheet(
        "Sheet1",
        [_FakeCell(0, 0, "first"), _FakeCell(0, 1, "second")],
    )
    doc = _FakeDoc([sheet])

    # Stop after the first hit has been found and advanced
    class _StopAfterFirst:
        def is_cancelled(self) -> bool:
            return sheet.find_next_calls >= 1

    matches = search_spreadsheet_cells(doc, "p", cancel=_StopAfterFirst())
    assert len(matches) == 1
    assert matches[0]["cell"] == "A1"


def test_search_targets_named_sheet() -> None:
    sheet1 = _FakeSheet("First", [_FakeCell(0, 0, "one")])
    sheet2 = _FakeSheet("Second", [_FakeCell(1, 1, "two")])
    doc = _FakeDoc([sheet1, sheet2])

    matches = search_spreadsheet_cells(doc, "p", all_sheets=False, sheet_name="Second")
    assert len(matches) == 1
    assert matches[0] == {"sheet": "Second", "cell": "B2", "value": "two"}


def test_search_all_sheets_skips_underscore_sheets() -> None:
    sheet_vis = _FakeSheet("Visible", [_FakeCell(0, 0, "vis")])
    sheet_hid = _FakeSheet("_Hidden", [_FakeCell(0, 0, "hid")])
    doc = _FakeDoc([sheet_vis, sheet_hid])

    matches = search_spreadsheet_cells(doc, "p", all_sheets=True)
    assert len(matches) == 1
    assert matches[0]["sheet"] == "Visible"


def test_blank_pattern_returns_empty() -> None:
    sheet = _FakeSheet("Sheet1", [_FakeCell(0, 0, "anything")])
    doc = _FakeDoc([sheet])

    matches = search_spreadsheet_cells(doc, "")
    assert matches == []


@pytest.mark.parametrize(
    ("cell_val", "query", "expected_val"),
    [
        ("x" * 201, "x", "x" * 200 + "…"),
        ("x" * 200, "x", "x" * 200),
        ("apple", "apple", "apple"),
    ],
)
def test_search_hit_value_truncation(cell_val: str, query: str, expected_val: str) -> None:
    sheet = _FakeSheet("Sheet1", [_FakeCell(0, 0, cell_val)])
    doc = _FakeDoc([sheet])

    matches = search_spreadsheet_cells(doc, query)
    assert len(matches) == 1
    assert matches[0]["value"] == expected_val
    assert matches[0]["cell"] == "A1"
    assert "formula" not in matches[0]


def test_configure_search_descriptor_includes_filtered_rows() -> None:
    desc = _FakeSearchDescriptor()
    configure_search_descriptor(desc, "Adams")
    assert desc.SearchFiltered is True


def test_configure_search_descriptor_blank_regex_clears_search_filtered() -> None:
    # Regex ^$ is Calc's empty-cell search, which skips filtered rows when
    # SearchFiltered is true (ScTable::SearchRangeForEmptyCell).
    desc = _FakeSearchDescriptor()
    configure_search_descriptor(desc, "^$", regex=True)
    assert desc.SearchFiltered is False


def test_search_formula_hit_includes_formula() -> None:
    sheet = _FakeSheet("Sheet1", [_FakeCell(1, 10, "55", formula="=SUM(B3:B10)")])
    doc = _FakeDoc([sheet])

    matches = search_spreadsheet_cells(doc, "10")
    assert matches == [{"sheet": "Sheet1", "cell": "B11", "value": "55", "formula": "=SUM(B3:B10)"}]
