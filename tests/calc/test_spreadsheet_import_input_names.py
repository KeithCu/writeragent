# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for deriving readable Python input names from sheet labels."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.address_utils import parse_address
from plugin.calc.spreadsheet_import.input_names import MAX_LABEL_CELLS, free_name, label_name, sheet_input_names


def _grid(cells: dict[str, Any]) -> tuple[tuple[Any, ...], ...]:
    if not cells:
        return (("",),)
    parsed = {parse_address(addr): val for addr, val in cells.items()}
    max_col = max(col for col, _row in parsed)
    max_row = max(row for _col, row in parsed)
    return tuple(
        tuple(parsed.get((col, row), "") for col in range(max_col + 1))
        for row in range(max_row + 1)
    )


def _reader(sheets: dict[str, dict[str, Any]], calls: list[tuple[str, int, int]] | None = None):
    grids = {name.upper(): _grid(cells) for name, cells in sheets.items()}

    def read(sheet_name: str, end_col: int, end_row: int):
        if calls is not None:
            calls.append((sheet_name, end_col, end_row))
        grid = grids.get(sheet_name.upper())
        if grid is None:
            return None
        return tuple(
            tuple(grid[r][c] if r < len(grid) and c < len(grid[r]) else "" for c in range(end_col + 1))
            for r in range(end_row + 1)
        )

    return read


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Investment Weight (x)", "investment_weight"),
        ("Growth %", "growth_pct"),
        ("R&D", "r_and_d"),
        ("Item #", "item_no"),
        ("Cost of goods sold and other of things", "cost_of_goods_sold"),
        ("Cash in", "cash_in"),
        ("One two three four five six seven eight nine", None),
        ("n/a", None),
        ("3rd party", None),
        ("FY24", None),
        ("Q1", None),
        ("Jan", None),
        ("Monday", None),
        ("Year 3", None),
        ("2024E", None),
        ("Max", "max_"),
        ("Data", "data_"),
        ("价格", "价格"),
        ("Ağırlıklar", "ağırlıklar"),
        ("Total m²", "total_m2"),
        ("Metric \U00010400", None),
    ],
)
def test_label_name(label: str, expected: str | None):
    assert label_name(label) == expected


def test_free_name():
    assert free_name("lambda") == "lambda_"
    assert free_name("calc") == "calc_"
    assert free_name("price") == "price"


def test_header_above_and_label_at_left():
    reader = _reader({"Sheet1": {"A1": "Price", "B1": "Qty", "A5": "Discount", "C5": 0.1}})
    names = sheet_input_names(
        {"C2": ("data[0] * data[1]", ["A2", "B2"]), "D10": ("data[0] * data[1]", ["C5", "B2"])},
        "Sheet1",
        reader,
    )
    assert names["C2"] == ["price", "qty"]
    assert names["D10"] == ["discount", "qty"]


def test_filled_down_moving_input_prefers_header_over_left_label():
    reader = _reader({"Sheet1": {"A2": "Row label", "A3": "Row label 2", "B1": "Amount", "C1": "Rate"}})
    names = sheet_input_names(
        {
            "D2": ("data[0] * data[1]", ["B2", "C2"]),
            "D3": ("data[0] * data[1]", ["B3", "C3"]),
        },
        "Sheet1",
        reader,
    )
    assert names["D2"] == ["amount", "rate"]
    assert names["D3"] == ["amount", "rate"]


def test_filled_right_under_year_headers_takes_left_labels():
    reader = _reader({"Sheet1": {"A2": "Revenue", "A3": "Growth", "B1": "FY23", "C1": "FY24", "D1": "FY25"}})
    names = sheet_input_names(
        {
            "C4": ("data[0] * (1 + data[1])", ["B2", "C3"]),
            "D4": ("data[0] * (1 + data[1])", ["C2", "D3"]),
        },
        "Sheet1",
        reader,
    )
    assert names["C4"] == ["revenue", "growth"]
    assert names["D4"] == ["revenue", "growth"]


def test_unfilled_own_row_prefers_header_other_row_prefers_left_label():
    reader = _reader({
        "Sheet1": {
            "A2": "Left Same",
            "B1": "Header Same",
            "A5": "Left Other",
            "B4": "Header Other",
        }
    })
    names = sheet_input_names(
        {"D2": ("data[0] + data[1]", ["B2", "B5"])},
        "Sheet1",
        reader,
    )
    assert names["D2"] == ["header_same", "left_other"]


def test_unit_text_between_label_and_value_takes_leftmost_text():
    reader = _reader({"Sheet1": {"A2": "Weight", "B2": "kg", "A3": "Price", "B3": "USD"}})
    names = sheet_input_names(
        {"D5": ("data[0] * data[1]", ["C2", "C3"])},
        "Sheet1",
        reader,
    )
    assert names["D5"] == ["weight", "price"]


def test_range_starting_on_header_and_stacked_titles():
    reader = _reader({
        "Sheet1": {
            "A1": "Sales",
            "A2": 10.0,
            "A3": 20.0,
            "B1": "Annual",
            "B2": "Cost",
            "B3": 5.0,
            "B4": 6.0,
        }
    })
    names = sheet_input_names(
        {"D5": ("calc.sum_(data[0]) - calc.sum_(data[1])", ["A1:A3", "B3:B4"])},
        "Sheet1",
        reader,
    )
    assert names["D5"] == ["sales", "annual"]


def test_duplicate_name_endings_and_three_way_collision():
    reader = _reader({"Sheet1": {"A1": "Start", "B1": "End", "A10": "Balance", "C1": "Tier"}})
    names = sheet_input_names(
        {
            "E2": ("f(data[0], data[1], data[2])", ["A2", "A2:A2", "B2"]),
            "E3": ("g(data[0], data[1])", ["A3", "A2"]),
            "E10": ("h(data[0], data[1])", ["B10", "C10"]),
            "E6": ("k(data[0], data[1], data[2])", ["C2", "C3", "C4"]),
        },
        "Sheet1",
        reader,
    )
    assert names["E2"] == ["start", "start_cell", "end"]
    assert names["E3"] == ["start", "start_above"]
    assert names["E10"] == ["balance_left", "balance"]
    assert names["E6"] == [None, None, None]


def test_named_range_and_table_column():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({}, calls)
    names = sheet_input_names(
        {"D2": ("data[0] + data[1]", ["SARON_FLOOR", "SALES[PRICE]"])},
        "Sheet1",
        reader,
    )
    assert names["D2"] == ["saron_floor", "price"]
    assert calls == []


def test_other_sheet_uses_formula_spelling():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({"Historical FS": {"A3": "Net Profit", "A4": "Revenue"}}, calls)
    names = sheet_input_names(
        {"C5": ("data[0] / data[1]", ["'Historical FS'.C3", "'Historical FS'.C4"])},
        "Summary",
        reader,
    )
    assert names["C5"] == ["net_profit", "revenue"]
    assert calls == [("Historical FS", 2, 3)]


def test_block_gives_table_or_sheet_name_without_reading():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({}, calls)
    names = sheet_input_names(
        {"E1": ("f(data[0], data[1])", ["A1:C5", "'Tax Rates'.A1:B10"])},
        "Sheet1",
        reader,
    )
    assert names["E1"] == ["table", "tax_rates"]
    assert calls == []


def test_fewer_than_half_named_returns_all_none():
    reader = _reader({"Sheet1": {"A1": "Price"}})
    names = sheet_input_names(
        {"E2": ("data[0] + data[1] + data[2]", ["A2", "B2", "C2"])},
        "Sheet1",
        reader,
    )
    assert names["E2"] == [None, None, None]


def test_input_moving_both_ways_gets_none():
    reader = _reader({"Sheet1": {"A2": "Row", "A3": "Row2", "B1": "Col", "C1": "Col2", "A10": "Tax"}})
    names = sheet_input_names(
        {
            "D2": ("data[0] + data[1]", ["B2", "$B$10"]),
            "E2": ("data[0] + data[1]", ["C2", "$B$10"]),
            "D3": ("data[0] + data[1]", ["B3", "$B$10"]),
        },
        "Sheet1",
        reader,
    )
    assert names["D2"] == [None, "tax"]
    assert names["E2"] == [None, "tax"]
    assert names["D3"] == [None, "tax"]


def test_filled_run_shares_first_cell_names_far_down():
    grid_cells: dict[str, Any] = {"A1": "Price", "B1": "Qty"}
    for row in range(2, 310):
        grid_cells[f"A{row}"] = float(row)
        grid_cells[f"B{row}"] = float(row)
    # Put a blank gap and misleading text far down so only the head cell's names match.
    grid_cells["A150"] = ""
    grid_cells["A151"] = ""
    grid_cells["A152"] = ""
    grid_cells["A153"] = ""
    grid_cells["B200"] = "Wrong Header"
    reader = _reader({"Sheet1": grid_cells})
    formulas = {f"C{row}": ("data[0] * data[1]", [f"A{row}", f"B{row}"]) for row in range(2, 305)}
    names = sheet_input_names(formulas, "Sheet1", reader)
    assert names["C2"] == ["price", "qty"]
    assert names["C304"] == ["price", "qty"]


def test_reader_reads_only_to_furthest_input_clipped_to_sheet_bounds():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({"Sheet1": {"A1": "Price", "B1": "Qty"}}, calls)
    names = sheet_input_names(
        {"Z100": ("data[0] * data[1]", ["A2", "B50"])},
        "Sheet1",
        reader,
        sheet_bounds={"SHEET1": (10, 20)},
    )
    assert calls == [("Sheet1", 1, 20)]
    assert names["Z100"] == ["price", None]

    calls.clear()
    names = sheet_input_names(
        {"Z100": ("data[0] * data[1]", ["A2", "B3"])},
        "Sheet1",
        reader,
    )
    assert calls == [("Sheet1", 1, 2)]
    assert names["Z100"] == ["price", "qty"]


def test_above_max_label_cells_skips_reader():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({"Sheet1": {"A1": "Price", "B1": "Qty"}}, calls)
    # Col 1000 (ALM) * row 1001 > 1_000_000.
    assert 1001 * 1001 > MAX_LABEL_CELLS
    names = sheet_input_names(
        {"C2": ("data[0] + data[1]", ["A2", "ALM1001"])},
        "Sheet1",
        reader,
    )
    assert calls == []
    assert names["C2"] == [None, None]


def test_ranges_starting_on_row_one_header_read_second_row():
    calls: list[tuple[str, int, int]] = []
    reader = _reader({"Sheet1": {"A1": "Price", "B1": "Qty", "A2": 1.0, "B2": 2.0, "A3": 3.0, "B3": 4.0}}, calls)
    names = sheet_input_names(
        {"D2": ("calc.sumproduct(data[0], data[1])", ["A1:A3", "B1:B3"])},
        "Sheet1",
        reader,
    )
    assert calls == [("Sheet1", 1, 1)]
    assert names["D2"] == ["price", "qty"]


def test_growing_ranges_keep_header_cell_looks_linear():
    rows = 2_000

    def _run(text_col: bool, make_refs):
        looks = [0]

        class _CountingRow(tuple):
            def __getitem__(self, idx):
                looks[0] += 1
                return tuple.__getitem__(self, idx)

        raw = [("Customer", "Amount", "Out")] + [
            (f"cust{r % 500}" if text_col else float(r), float(r), 0.0)
            for r in range(2, rows + 2)
        ]
        grid = tuple(_CountingRow(row) for row in raw)
        formulas = {f"C{r}": ("calc.sum_(data[0]) / data[1]", make_refs(r)) for r in range(2, rows + 2)}
        result = sheet_input_names(formulas, "Sheet1", lambda _s, _c, end_r: grid[: end_r + 1])
        return result, looks[0]

    num_names, num_looks = _run(False, lambda r: [f"$B$2:B{r}", f"A{r}"])
    assert num_names["C2001"] == ["amount", "customer"]
    assert num_looks < rows * 50, f"expected linear cell looks, got {num_looks}"

    txt_names, txt_looks = _run(True, lambda r: [f"$A$2:A{r}", f"A{r}"])
    assert txt_names["C2001"] == [None, None]
    assert txt_looks < rows * 50, f"expected linear cell looks, got {txt_looks}"
