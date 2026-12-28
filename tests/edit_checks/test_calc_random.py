# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for random Calc targets and the expected fill, copy, and sort state."""

from __future__ import annotations

import random
from typing import Any

from tests.edit_checks.calc_random import (
    draw_block,
    expected_copy,
    expected_fill,
    expected_sort,
    neighbour_box,
)


def _look() -> dict[str, Any]:
    return {
        "CellStyle": "Default",
        "CharFontName": "Liberation Sans",
        "CharHeight": 10.0,
        "CharWeight": 100.0,
        "CharPosture": "NONE",
        "CharUnderline": 0,
        "CharColor": 0,
        "CellBackColor": -1,
        "IsCellBackgroundTransparent": True,
        "HoriJustify": 0,
        "VertJustify": 0,
        "IsTextWrapped": False,
        "borders": ((0, 0), (0, 0), (0, 0), (0, 0)),
        "number_format": "General",
    }


def _cell(formula: str, data: Any, shown: str, *, cell_type: str = "VALUE") -> dict[str, Any]:
    return {
        "formula": formula,
        "data": data,
        "type": cell_type,
        "error": 0,
        "shown": shown,
        "array": None,
        "look": _look(),
    }


def _sheet(cells: dict[str, dict[str, Any]], used: str = "A1:C4") -> dict[str, Any]:
    return {
        "used": used,
        "cells": cells,
        "merges": [],
        "col_widths": [],
        "default_width": 2258,
        "row_heights": [],
        "hidden_rows": [],
        "filtered_rows": [],
        "hidden_cols": [],
        "validation": [],
        "print_areas": [],
        "conditional": [],
        "filter": None,
        "comments": [],
        "shapes": [],
        "charts": [],
        "pivots": [],
    }


def _snap(cells: dict[str, dict[str, Any]], *, used: str = "A1:C4", sheet: str = "Budget") -> dict[str, Any]:
    return {
        "active_sheet": sheet,
        "sheets": [{"name": sheet, "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {sheet: _sheet(cells, used=used)},
    }


def test_draw_block_stays_inside_or_beside_the_used_area() -> None:
    view = _snap({"A1": _cell("Item", "Item", "Item", cell_type="TEXT"), "C4": _cell("9", 9.0, "9")})
    left, top, right, bottom = neighbour_box(view, "Budget")
    assert (left, top, right, bottom) == (0, 0, 3, 4)
    rng = random.Random(7)
    for _ in range(40):
        drawn = draw_block(view, rng, min_w=1, min_h=1, max_w=2, max_h=2)
        assert drawn is not None
        sheet, sc, sr, ec, er = drawn
        assert sheet == "Budget"
        assert left <= sc <= ec <= right
        assert top <= sr <= er <= bottom


def test_expected_fill_shifts_relative_refs_and_keeps_dollars() -> None:
    filled = expected_fill("=B3+$C$1+$Rates.$A$1", 3, 2, 3, 4)
    assert filled["D3"] == "=B3+$C$1+$Rates.$A$1"
    assert filled["D4"] == "=B4+$C$1+$Rates.$A$1"
    assert filled["D5"] == "=B5+$C$1+$Rates.$A$1"
    across = expected_fill("=A1+$B$1", 0, 0, 2, 0)
    assert across["A1"] == "=A1+$B$1"
    assert across["B1"] == "=B1+$B$1"
    assert across["C1"] == "=C1+$B$1"


def test_expected_copy_moves_values_and_shifts_formulas() -> None:
    view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": _cell("=A1", "Item", "Item", cell_type="FORMULA"),
            "A2": _cell("10", 10.0, "10"),
        },
        used="A1:B2",
    )
    copied = expected_copy(view, "Budget", 0, 0, 1, 1, "Budget", 3, 2)
    assert copied["D3"]["shown"] == "Item"
    assert copied["E3"]["formula"] == "=D3"
    assert copied["D4"]["data"] == 10.0


def test_expected_sort_reorders_rows_and_keeps_formulas_relative() -> None:
    view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
            "C1": _cell("Twice", "Twice", "Twice", cell_type="TEXT"),
            "A2": _cell("Pear", "Pear", "Pear", cell_type="TEXT"),
            "B2": _cell("3", 3.0, "3"),
            "C2": _cell("=B2*2", 6.0, "6", cell_type="FORMULA"),
            "A3": _cell("Apple", "Apple", "Apple", cell_type="TEXT"),
            "B3": _cell("1", 1.0, "1"),
            "C3": _cell("=B3*2", 2.0, "2", cell_type="FORMULA"),
            "A4": _cell("Fig", "Fig", "Fig", cell_type="TEXT"),
            "B4": _cell("2", 2.0, "2"),
            "C4": _cell("=B4*2", 4.0, "4", cell_type="FORMULA"),
        }
    )
    sorted_cells = expected_sort(view, "Budget", 0, 0, 2, 3, 1, has_header=True)
    assert sorted_cells["A1"]["shown"] == "Item"
    assert [sorted_cells[addr]["shown"] for addr in ("A2", "A3", "A4")] == ["Apple", "Fig", "Pear"]
    assert [sorted_cells[addr]["data"] for addr in ("B2", "B3", "B4")] == [1.0, 2.0, 3.0]
    assert sorted_cells["C2"]["formula"] == "=B2*2"
    assert sorted_cells["C3"]["formula"] == "=B3*2"
    assert sorted_cells["C4"]["formula"] == "=B4*2"
