# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python diff and save-diff helpers in :mod:`tests.edit_checks.calc`."""

from __future__ import annotations

import copy
import random
from typing import Any

from tests.edit_checks.calc import (
    SORT_RANGE,
    calc_differences,
    calc_save_differences,
)


def _look(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "CellStyle": "Default",
        "CharFontName": "Liberation Sans",
        "CharHeight": 10.0,
        "CharWeight": 100.0,
        "CharPosture": "NONE",
        "CharColor": -1,
        "CellBackColor": -1,
        "IsCellBackgroundTransparent": True,
        "HoriJustify": "STANDARD",
        "VertJustify": 0,
        "IsTextWrapped": False,
        "borders": ((0, 0), (0, 0), (0, 0), (0, 0)),
        "protection": (True, False, False, False),
        "number_format": "General",
    }
    base.update(overrides)
    return base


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


def _sheet(cells: dict[str, dict[str, Any]], **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "used": "A1:D4",
        "cells": cells,
        "merges": [],
        "col_widths": [(0, 4000)],
        "default_width": 2258,
        "row_heights": [(0, None)],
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
    out.update(extra)
    return out


def test_calc_save_ignores_pivot_fields_when_source_header_edited() -> None:
    """Editing a pivot source header omits that pivot's fields from save comparison, while keeping untouched pivots strict."""
    sales_cells = {
        "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
        "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
        "C1": _cell("Price", "Price", "Price", cell_type="TEXT"),
        "D1": _cell("Total", "Total", "Total", cell_type="TEXT"),
        "A2": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
        "B2": _cell("3", 3.0, "3"),
    }
    pivot = {
        "name": "SalesPivot",
        "source": ("Sales", 0, 0, 3, 3),
        "output": ("Summary", 2, 0, 3, 6),
        "fields": [
            {"name": "Item", "orientation": "ROW", "function": "NONE"},
            {"name": "Total", "orientation": "DATA", "function": "SUM"},
        ],
    }
    open_0 = {
        "sheets": [
            {"name": "Sales", "visible": True, "protected": False},
            {"name": "Summary", "visible": True, "protected": False},
        ],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(sales_cells),
            "Summary": _sheet({}, pivots=[pivot]),
        },
    }
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["D1"] = _cell("TotalX", "TotalX", "TotalX", cell_type="TEXT")

    saved_0 = copy.deepcopy(open_0)
    saved_1 = copy.deepcopy(open_1)
    saved_1["by_sheet"]["Summary"]["pivots"][0]["fields"] = [
        {"name": "Item", "orientation": "ROW", "function": "NONE"},
        {"name": "TotalX", "orientation": "HIDDEN", "function": "NONE"},
    ]
    assert calc_save_differences([open_0, open_1], saved_0, saved_1) == []

    # When the source header was NOT edited, pivot field drift on save is still caught.
    data_edit = copy.deepcopy(open_0)
    data_edit["by_sheet"]["Sales"]["cells"]["B2"] = _cell("9", 9.0, "9")
    bad_saved = copy.deepcopy(data_edit)
    bad_saved["by_sheet"]["Summary"]["pivots"][0]["fields"][1]["orientation"] = "HIDDEN"
    assert calc_save_differences([open_0, data_edit], saved_0, bad_saved) != []


def test_calc_sort_filtered_range_tracks_hidden_data_and_ignores_xlsx_cf_style_names() -> None:
    """Sorting a filtered range compares which row data is hidden, and .xlsx save ignores ConditionalStyle_N renumbering."""
    cf_rule = {"type": 0, "operator": 2, "formula1": "4", "formula2": "0", "style": "Result"}
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [{"name": "SalesData", "area": ("Sales", 0, 0, 3, 3)}],
        "by_sheet": {
            "Sales": _sheet(
                {
                    "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
                    "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
                    "C1": _cell("Price", "Price", "Price", cell_type="TEXT"),
                    "D1": _cell("Total", "Total", "Total", cell_type="TEXT"),
                    "A2": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
                    "B2": _cell("3", 3.0, "3"),
                    "C2": _cell("1.5", 1.5, "1.5"),
                    "D2": _cell("=B2*C2", 4.5, "4.5", cell_type="FORMULA"),
                    "A3": _cell("Pears", "Pears", "Pears", cell_type="TEXT"),
                    "B3": _cell("5", 5.0, "5"),
                    "C3": _cell("2", 2.0, "2"),
                    "D3": _cell("=B3*C3", 10.0, "10", cell_type="FORMULA"),
                    "A4": _cell("Plums", "Plums", "Plums", cell_type="TEXT"),
                    "B4": _cell("2", 2.0, "2"),
                    "C4": _cell("3", 3.0, "3"),
                    "D4": _cell("=B4*C4", 6.0, "6", cell_type="FORMULA"),
                },
                hidden_rows=[3, 5, 9],
                filtered_rows=[3, 5],
                comments=[{"cell": "A2", "author": "A", "text": "Check apples"}],
                conditional=[{"ranges": ["B2:B4"], "rules": [copy.deepcopy(cf_rule)]}],
            )
        },
    }
    call = SORT_RANGE.make(before, random.Random(7))
    assert call is not None

    sorted_snap = copy.deepcopy(before)
    sorted_snap["by_sheet"]["Sales"]["cells"].update({
        "A2": _cell("Plums", "Plums", "Plums", cell_type="TEXT"),
        "B2": _cell("2", 2.0, "2"),
        "C2": _cell("3", 3.0, "3"),
        "D2": _cell("=B2*C2", 6.0, "6", cell_type="FORMULA"),
        "A3": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
        "B3": _cell("3", 3.0, "3"),
        "C3": _cell("1.5", 1.5, "1.5"),
        "D3": _cell("=B3*C3", 4.5, "4.5", cell_type="FORMULA"),
        "A4": _cell("Pears", "Pears", "Pears", cell_type="TEXT"),
        "B4": _cell("5", 5.0, "5"),
        "C4": _cell("2", 2.0, "2"),
        "D4": _cell("=B4*C4", 10.0, "10", cell_type="FORMULA"),
    })
    sorted_snap["by_sheet"]["Sales"]["comments"] = [{"cell": "A3", "author": "A", "text": "Check apples"}]
    # Plums moved from row 3 to row 1 and took its hidden/filtered state with it.
    sorted_snap["by_sheet"]["Sales"]["hidden_rows"] = [1, 5, 9]
    sorted_snap["by_sheet"]["Sales"]["filtered_rows"] = [1, 5]
    assert calc_differences(before, sorted_snap, call.allowed) == []

    # Keeping row 3 hidden now hides Pears instead of Plums, which must fail.
    wrong_hidden = copy.deepcopy(sorted_snap)
    wrong_hidden["by_sheet"]["Sales"]["hidden_rows"] = [3, 5, 9]
    wrong_hidden["by_sheet"]["Sales"]["filtered_rows"] = [3, 5]
    assert calc_differences(before, wrong_hidden, call.allowed) != []

    # Touching an outside hidden row (row 9) still fails.
    lost_outside = copy.deepcopy(sorted_snap)
    lost_outside["by_sheet"]["Sales"]["hidden_rows"] = [1, 5]
    assert calc_differences(before, lost_outside, call.allowed) != []

    # .xlsx save renumbers ConditionalStyle_N / ExtConditionalStyle_N, only marks hidden rows inside
    # the autofilter range in filtered_rows, and shifts chart cell anchors while keeping hidden_rows/place/size.
    chart_shape = {"type": "OLE2Shape", "name": "", "place": (100, 200), "size": (400, 300), "anchor": (0, 2, 0, 2)}
    before_with_shape = copy.deepcopy(before)
    before_with_shape["by_sheet"]["Sales"]["shapes"] = [copy.deepcopy(chart_shape)]
    sorted_with_shape = copy.deepcopy(sorted_snap)
    sorted_with_shape["by_sheet"]["Sales"]["shapes"] = [copy.deepcopy(chart_shape)]

    xlsx_0 = copy.deepcopy(before_with_shape)
    xlsx_0["format"] = ".xlsx"
    xlsx_0["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style"] = "ConditionalStyle_1"
    xlsx_1 = copy.deepcopy(sorted_with_shape)
    xlsx_1["format"] = ".xlsx"
    xlsx_1["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style"] = "ExtConditionalStyle_3"
    xlsx_1["by_sheet"]["Sales"]["filtered_rows"] = [5]  # row 1 moved outside F3:G6
    xlsx_1["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 3, 0, 3)
    assert calc_save_differences([before_with_shape, sorted_with_shape], xlsx_0, xlsx_1) == []

    # A wrong hidden_rows or moved shape place on .xlsx save is still caught.
    xlsx_wrong_hidden = copy.deepcopy(xlsx_1)
    xlsx_wrong_hidden["by_sheet"]["Sales"]["hidden_rows"] = [3, 5, 9]
    assert calc_save_differences([before_with_shape, sorted_with_shape], xlsx_0, xlsx_wrong_hidden) != []
    xlsx_wrong_place = copy.deepcopy(xlsx_1)
    xlsx_wrong_place["by_sheet"]["Sales"]["shapes"][0]["place"] = (999, 200)
    assert calc_save_differences([before_with_shape, sorted_with_shape], xlsx_0, xlsx_wrong_place) != []

    # Real style name or filtered_rows drift on .ods (non-.xlsx) is still caught.
    ods_bad = copy.deepcopy(sorted_snap)
    ods_bad["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style"] = "Bad"
    assert calc_save_differences([before, sorted_snap], before, ods_bad) != []
    ods_bad_filter = copy.deepcopy(sorted_snap)
    ods_bad_filter["by_sheet"]["Sales"]["filtered_rows"] = [5]
    assert calc_save_differences([before, sorted_snap], before, ods_bad_filter) != []


def test_calc_differences_compares_conditional_formatting_by_cell() -> None:
    """Splitting a conditional formatting range after undo passes when the same cells keep the same rules."""
    rule = {"type": 0, "operator": 2, "formula1": "4", "formula2": "0", "style": "Result"}
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {"B2": _cell("3", 3.0, "3"), "B3": _cell("5", 5.0, "5"), "B4": _cell("2", 2.0, "2")},
                conditional=[{"ranges": ["B2:B4"], "rules": [copy.deepcopy(rule)]}],
            )
        },
    }
    split_after_undo = copy.deepcopy(before)
    split_after_undo["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B4", "B2"], "rules": [copy.deepcopy(rule)]},
        {"ranges": ["B3"], "rules": [copy.deepcopy(rule)]},
    ]
    assert calc_differences(before, split_after_undo, None) == []

    # Dropping a cell's rule or changing a rule threshold still fails.
    dropped_b3 = copy.deepcopy(before)
    dropped_b3["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["B2", "B4"], "rules": [copy.deepcopy(rule)]}]
    assert calc_differences(before, dropped_b3, None) != []

    altered_rule = copy.deepcopy(split_after_undo)
    altered_rule["by_sheet"]["Sales"]["conditional"][1]["rules"][0]["formula1"] = "99"
    assert calc_differences(before, altered_rule, None) != []

    # Overlapping fragments with the identical rule (rangelst.cxx:577 row-trim overlap) match too.
    overlapping_after_undo = copy.deepcopy(before)
    overlapping_after_undo["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B3:B4"], "rules": [copy.deepcopy(rule)]},
        {"ranges": ["B3"], "rules": [copy.deepcopy(rule)]},
        {"ranges": ["B2:B3"], "rules": [copy.deepcopy(rule)]},
    ]
    assert calc_differences(before, overlapping_after_undo, None) == []

    # An extra distinct rule on the overlap cell is still caught.
    extra_rule = copy.deepcopy(overlapping_after_undo)
    extra_rule["by_sheet"]["Sales"]["conditional"][2]["rules"].append({**rule, "formula1": "3", "style": "Bad"})
    assert calc_differences(before, extra_rule, None) != []
