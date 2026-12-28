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
    Allowed,
    _apply_col_delete,
    _apply_col_insert,
    _apply_row_insert,
    _copy_sheet_in_snap,
    _rewrite_formula,
    _stale_result_changed,
    apply_row_delete,
    calc_differences,
    calc_save_differences,
    stale_formula_results,
)
from tests.edit_checks.calc_actions import INSERT_COLUMN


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

    # Duplicate rules inside a later overlapping entry stay distinct from a single copy.
    other_rule = {**rule, "formula1": "1", "style": "Bad"}
    dup_expected = copy.deepcopy(before)
    dup_expected["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B2"], "rules": [copy.deepcopy(other_rule)]},
        {"ranges": ["B2"], "rules": [copy.deepcopy(rule), copy.deepcopy(rule)]},
    ]
    dup_lost = copy.deepcopy(before)
    dup_lost["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B2"], "rules": [copy.deepcopy(other_rule)]},
        {"ranges": ["B2"], "rules": [copy.deepcopy(rule)]},
    ]
    assert calc_differences(dup_expected, dup_lost, None) != []

    # The number of copies kept does not depend on which entry comes first.
    def _b2(*entries: list[dict[str, Any]]) -> Any:
        snap = copy.deepcopy(before)
        snap["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["B2"], "rules": copy.deepcopy(r)} for r in entries]
        return snap

    assert calc_differences(_b2([rule], [rule, rule]), _b2([rule, rule], [rule]), None) == []
    assert calc_differences(_b2([rule], [rule, rule]), _b2([rule], [rule]), None) != []


def _wb(sales_cells: dict[str, dict[str, Any]], **sheet_extra: Any) -> dict[str, Any]:
    return {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {"Sales": _sheet(sales_cells, **sheet_extra)},
    }


def _xlsx_copy(snap: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(snap)
    out["format"] = ".xlsx"
    return out


def test_calc_save_rich_text_compares_runs_not_cell_font_and_keeps_plain_strict() -> None:
    """Cells with styled runs ignore cell-level font fallbacks while checking runs; plain cells stay strict."""
    open_0 = _wb({"A1": _cell("Item", "Item", "Item", cell_type="TEXT")})
    rich = _cell("Bold and italic", "Bold and italic", "Bold and italic", cell_type="TEXT")
    rich["look"]["CharFontName"] = ""
    rich["runs"] = [("Bold", 150.0, "NONE"), (" and ", 100.0, "NONE"), ("italic", 100.0, "ITALIC")]
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["B1"] = rich

    # Pass: .ods fills Liberation Sans; .xlsx fills Arial and promotes bold to cell look, while runs match.
    ods_1 = copy.deepcopy(open_1)
    ods_1["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Liberation Sans"
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_1) == []

    xlsx_0 = _xlsx_copy(open_0)
    xlsx_1 = _xlsx_copy(open_1)
    xlsx_1["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Arial"
    xlsx_1["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharWeight"] = 150.0
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_1) == []

    # Fail: dropping bold in runs or losing runs fails on both formats.
    bad_runs = copy.deepcopy(xlsx_1)
    bad_runs["by_sheet"]["Sales"]["cells"]["B1"]["runs"][0] = ("Bold", 100.0, "NONE")
    assert calc_save_differences([open_0, open_1], xlsx_0, bad_runs) != []
    lost_runs = copy.deepcopy(ods_1)
    del lost_runs["by_sheet"]["Sales"]["cells"]["B1"]["runs"]
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), lost_runs) != []

    # Fail: a rich-text cell with a real open font name (Courier New) reloading as Liberation Sans fails on .ods and .xlsx.
    courier_1 = copy.deepcopy(open_1)
    courier_1["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Courier New"
    courier_ods_lost = copy.deepcopy(courier_1)
    courier_ods_lost["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Liberation Sans"
    assert calc_save_differences([open_0, courier_1], copy.deepcopy(open_0), courier_ods_lost) != []
    courier_xlsx_lost = _xlsx_copy(courier_1)
    courier_xlsx_lost["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Liberation Sans"
    assert calc_save_differences([open_0, courier_1], xlsx_0, courier_xlsx_lost) != []

    # Fail: a plain text cell without runs still fails if CharFontName or CharWeight changes on save.
    plain_1 = copy.deepcopy(open_0)
    plain_1["by_sheet"]["Sales"]["cells"]["B1"] = _cell("Plain", "Plain", "Plain", cell_type="TEXT")
    plain_1["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = ""
    plain_saved = copy.deepcopy(plain_1)
    plain_saved["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharFontName"] = "Liberation Sans"
    assert calc_save_differences([open_0, plain_1], copy.deepcopy(open_0), plain_saved) != []

    # Pass/Fail: untouched page-anchored shape Y-shift <=500 per changed rich-text optimal-height row passes on .xlsx,
    # while a large vertical move (90000), a cell-anchored open shape, an X shift, or no rich-text row above fails.
    shp = {"type": "OLE2Shape", "name": "", "place": (1000, 1000), "size": (4000, 3000), "anchor": None}
    o0_shp = _wb({"A1": _cell("Item", "Item", "Item", cell_type="TEXT")}, shapes=[copy.deepcopy(shp)])
    o1_shp = copy.deepcopy(o0_shp)
    o1_shp["by_sheet"]["Sales"]["cells"]["H1"] = copy.deepcopy(rich)
    x0_shp = _xlsx_copy(o0_shp)
    x0_shp["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 2, 0, 2)
    x1_shp = _xlsx_copy(o1_shp)
    x1_shp["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 1, 0, 1)
    x1_shp["by_sheet"]["Sales"]["shapes"][0]["place"] = (1000, 868)
    assert calc_save_differences([o0_shp, o1_shp], x0_shp, x1_shp) == []

    far_down_shift = copy.deepcopy(x1_shp)
    far_down_shift["by_sheet"]["Sales"]["shapes"][0]["place"] = (1000, 90000)
    assert calc_save_differences([o0_shp, o1_shp], x0_shp, far_down_shift) != []

    cell_anchored_o0 = copy.deepcopy(o0_shp)
    cell_anchored_o0["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 2, 0, 2)
    cell_anchored_o1 = copy.deepcopy(o1_shp)
    cell_anchored_o1["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 2, 0, 2)
    assert calc_save_differences([cell_anchored_o0, cell_anchored_o1], x0_shp, x1_shp) != []

    bad_x_shift = copy.deepcopy(x1_shp)
    bad_x_shift["by_sheet"]["Sales"]["shapes"][0]["place"] = (1200, 868)
    assert calc_save_differences([o0_shp, o1_shp], x0_shp, bad_x_shift) != []

    o1_plain_row0 = copy.deepcopy(o0_shp)
    o1_plain_row0["by_sheet"]["Sales"]["cells"]["H1"] = _cell("Hi", "Hi", "Hi", cell_type="TEXT")
    x1_plain_shift = _xlsx_copy(o1_plain_row0)
    x1_plain_shift["by_sheet"]["Sales"]["shapes"][0]["anchor"] = (0, 1, 0, 1)
    x1_plain_shift["by_sheet"]["Sales"]["shapes"][0]["place"] = (1000, 868)
    assert calc_save_differences([o0_shp, o1_plain_row0], x0_shp, x1_plain_shift) != []


def test_calc_save_xlsx_border_width_class_compares_by_excel_tier() -> None:
    """On .xlsx, border widths in the same Excel class match (49 vs 26 thin), while tier, none, color, and .ods diffs fail."""
    open_0 = _wb({"A2": _cell("Apples", "Apples", "Apples", cell_type="TEXT")})
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((49, 0xCC3300), (0, 0), (49, 0xCC3300), (0, 0))

    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((26, 0xCC3300), (0, 0), (26, 0xCC3300), (0, 0))
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok) == []

    # Fail: thin -> none, thin -> medium, color change, and .ods quantization all fail.
    thin_to_none = copy.deepcopy(xlsx_ok)
    thin_to_none["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((0, 0), (0, 0), (26, 0xCC3300), (0, 0))
    assert calc_save_differences([open_0, open_1], xlsx_0, thin_to_none) != []

    thin_to_medium = copy.deepcopy(xlsx_ok)
    thin_to_medium["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((62, 0xCC3300), (0, 0), (26, 0xCC3300), (0, 0))
    assert calc_save_differences([open_0, open_1], xlsx_0, thin_to_medium) != []

    wrong_color = copy.deepcopy(xlsx_ok)
    wrong_color["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((26, 0x000000), (0, 0), (26, 0xCC3300), (0, 0))
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong_color) != []

    ods_quantized = copy.deepcopy(open_1)
    ods_quantized["by_sheet"]["Sales"]["cells"]["A2"]["look"]["borders"] = ((26, 0xCC3300), (0, 0), (26, 0xCC3300), (0, 0))
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_quantized) != []


def test_calc_save_xlsx_covered_merge_cell_and_wrapped_merge_row_height() -> None:
    """On .xlsx, empty covered cells in a merge and forced custom height on a wrapped merged row pass, while unmerged or explicit height diffs fail."""
    open_0 = _wb({"F1": _cell("Sales board", "Sales board", "Sales board", cell_type="TEXT")}, merges=["F1:G1"])
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["F1"]["look"].update(IsTextWrapped=True, HoriJustify="RIGHT")

    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["G1"] = _cell("", "", "", cell_type="EMPTY")
    xlsx_ok["by_sheet"]["Sales"]["cells"]["G1"]["look"] = copy.deepcopy(open_1["by_sheet"]["Sales"]["cells"]["F1"]["look"])
    xlsx_ok["by_sheet"]["Sales"]["row_heights"] = [(0, 452)]
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok) == []

    # Fail: an unmerged empty formatted cell (H1) or a non-empty covered cell (G1) is still caught.
    stray_unmerged = copy.deepcopy(xlsx_ok)
    stray_unmerged["by_sheet"]["Sales"]["cells"]["H1"] = copy.deepcopy(xlsx_ok["by_sheet"]["Sales"]["cells"]["G1"])
    assert calc_save_differences([open_0, open_1], xlsx_0, stray_unmerged) != []

    non_empty_covered = copy.deepcopy(xlsx_ok)
    non_empty_covered["by_sheet"]["Sales"]["cells"]["G1"] = _cell("oops", "oops", "oops", cell_type="TEXT")
    assert calc_save_differences([open_0, open_1], xlsx_0, non_empty_covered) != []

    # Fail: an explicit open row-height change lost to 452 is still caught, and .ods still catches covered G1.
    explicit_open = copy.deepcopy(open_1)
    explicit_open["by_sheet"]["Sales"]["row_heights"] = [(0, 1200)]
    assert calc_save_differences([open_0, explicit_open], xlsx_0, xlsx_ok) != []

    ods_with_g1 = copy.deepcopy(open_1)
    ods_with_g1["by_sheet"]["Sales"]["cells"]["G1"] = copy.deepcopy(xlsx_ok["by_sheet"]["Sales"]["cells"]["G1"])
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_with_g1) != []


def test_calc_save_xlsx_filter_numbers_compared_as_numbers() -> None:
    """Numeric filter criteria reloaded as numeric strings ('15' vs 15.0) pass on .xlsx and .ods, while wrong values fail."""
    open_0 = _wb({"A1": _cell("Score", "Score", "Score", cell_type="TEXT")})
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["filter"] = {
        "header": True,
        "fields": [{"field": 0, "operator": 4, "connection": "", "numeric": True, "value": 15.0}],
    }
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["filter"]["fields"][0].update(numeric=False, value="15")
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok) == []

    # Fail: different number ('16'), non-numeric string, or .ods mismatch still fail.
    wrong_num = copy.deepcopy(xlsx_ok)
    wrong_num["by_sheet"]["Sales"]["filter"]["fields"][0]["value"] = "16"
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong_num) != []

    wrong_text = copy.deepcopy(xlsx_ok)
    wrong_text["by_sheet"]["Sales"]["filter"]["fields"][0]["value"] = "East"
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong_text) != []

    ods_str = copy.deepcopy(open_1)
    ods_str["by_sheet"]["Sales"]["filter"]["fields"][0].update(numeric=False, value="15")
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_str) == []
    ods_wrong = copy.deepcopy(open_1)
    ods_wrong["by_sheet"]["Sales"]["filter"]["fields"][0].update(numeric=False, value="16")
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_wrong) != []


def test_calc_save_xlsx_pivot_unused_auto_and_data_prefix() -> None:
    """On .xlsx, unused HIDDEN fields switching NONE<->AUTO and DATA '<Func> - ' prefixes pass, while active function/name drift fails."""
    open_0 = _wb({"A1": _cell("Item", "Item", "Item", cell_type="TEXT")})
    pivot = {
        "name": "SalesAvgPivot",
        "source": ("Sales", 0, 0, 3, 3),
        "fields": [
            {"name": "Item", "orientation": "ROW", "function": "NONE"},
            {"name": "Qty", "orientation": "HIDDEN", "function": "NONE"},
            {"name": "Total", "orientation": "DATA", "function": "AVERAGE"},
        ],
        "filter": [],
    }
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["pivots"] = [copy.deepcopy(pivot)]

    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["pivots"][0]["fields"][1]["function"] = "AUTO"
    xlsx_ok["by_sheet"]["Sales"]["pivots"][0]["fields"][2]["name"] = "Average - Total"
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok) == []

    # Fail: wrong prefix for function, wrong field name, active function change, or .ods mismatch fail.
    wrong_prefix = copy.deepcopy(xlsx_ok)
    wrong_prefix["by_sheet"]["Sales"]["pivots"][0]["fields"][2]["name"] = "Sum - Total"
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong_prefix) != []

    wrong_func = copy.deepcopy(xlsx_ok)
    wrong_func["by_sheet"]["Sales"]["pivots"][0]["fields"][2].update(function="SUM", name="Sum - Total")
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong_func) != []

    bad_hidden_func = copy.deepcopy(xlsx_ok)
    bad_hidden_func["by_sheet"]["Sales"]["pivots"][0]["fields"][1]["function"] = "SUM"
    assert calc_save_differences([open_0, open_1], xlsx_0, bad_hidden_func) != []

    ods_auto = copy.deepcopy(open_1)
    ods_auto["by_sheet"]["Sales"]["pivots"][0]["fields"][1]["function"] = "AUTO"
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_auto) != []


def test_calc_save_xlsx_multiline_wrap_and_col_width_rounding() -> None:
    """On .xlsx, line-break cells wrap on reload and column widths round by <=2, while single-line wrap, lost wrap, >2 width drift, and .ods fail."""
    shared_look = _look()
    a1 = _cell("Item", "Item", "Item", cell_type="TEXT")
    a1["look"] = shared_look
    open_0 = _wb({"A1": a1})
    open_1 = copy.deepcopy(open_0)
    a2 = _cell("Line 1\nLine 2", "Line 1\nLine 2", "Line 1\nLine 2", cell_type="TEXT")
    # Share the look dict between A1 and A2 as calc_snapshot does for format groups.
    a2["look"] = open_1["by_sheet"]["Sales"]["cells"]["A1"]["look"]
    open_1["by_sheet"]["Sales"]["cells"]["A2"] = a2
    open_1["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 1199)]

    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A2"]["look"] = _look(IsTextWrapped=True)
    xlsx_ok["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 1197)]  # diff == 2
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok) == []

    # Fail: width off by 3, multiline cell losing wrap, single-line cell gaining wrap, or .ods diff.
    width_off_3 = copy.deepcopy(xlsx_ok)
    width_off_3["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 1196)]
    assert calc_save_differences([open_0, open_1], xlsx_0, width_off_3) != []

    lost_wrap = copy.deepcopy(xlsx_ok)
    lost_wrap["by_sheet"]["Sales"]["cells"]["A2"]["look"]["IsTextWrapped"] = False
    assert calc_save_differences([open_0, open_1], xlsx_0, lost_wrap) != []

    single_open = copy.deepcopy(open_0)
    single_open["by_sheet"]["Sales"]["cells"]["A2"] = _cell("One line", "One line", "One line", cell_type="TEXT")
    single_wrapped = _xlsx_copy(single_open)
    single_wrapped["by_sheet"]["Sales"]["cells"]["A2"]["look"]["IsTextWrapped"] = True
    assert calc_save_differences([open_0, single_open], xlsx_0, single_wrapped) != []

    ods_rounded = copy.deepcopy(open_1)
    ods_rounded["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 1198)]
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_rounded) != []


def test_calc_save_ods_allows_cf_style_look_dark1_theme_inheritance() -> None:
    """In .ods, conditional style_look CharColorTheme 0 -> -1 passes when RGB CharColor matches, but fails on color drift or .xlsx."""
    open_0 = _wb({"C2": _cell("1.5", 1.5, "1.5")})
    cf_rule = {
        "type": 0,
        "operator": 2,
        "formula1": "2",
        "formula2": "",
        "style": "Good",
        "style_look": {
            "CharWeight": 100.0,
            "CharColor": 0x006100,
            "CharColorTheme": -1,
            "CellBackColor": 0xC6EFCE,
            "CellBackColorTheme": -1,
            "IsCellBackgroundTransparent": False,
        },
    }
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["C2:C3"], "rules": [copy.deepcopy(cf_rule)]}]

    ods_saved = copy.deepcopy(open_1)
    ods_saved["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style_look"]["CharColorTheme"] = 0
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_saved) == []

    # Fail: explicit RGB CharColor drifted in .ods, or .xlsx lost the theme clear, or open rule had a non-(-1) theme.
    ods_bad_color = copy.deepcopy(ods_saved)
    ods_bad_color["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style_look"]["CharColor"] = 0x990000
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_bad_color) != []

    xlsx_saved = _xlsx_copy(ods_saved)
    assert calc_save_differences([open_0, open_1], _xlsx_copy(open_0), xlsx_saved) != []

    open_themed = copy.deepcopy(open_1)
    open_themed["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["style_look"]["CharColorTheme"] = 4
    assert calc_save_differences([open_0, open_themed], copy.deepcopy(open_0), ods_saved) != []


def test_calc_save_ods_theme_tolerance_leaves_cells_sharing_a_look_alone() -> None:
    """The .ods theme 0 -> -1 tolerance for one cell does not rewrite another cell that shares its saved look."""
    plain = _cell("Two", "Two", "Two", cell_type="TEXT")
    plain["look"].update(CharColor=0x000000, CharColorTheme=0)
    open_0 = _wb({"A2": plain})
    # The edit adds A1, so the unedited copy teaches no export rewrite for theme -1.
    added = _cell("One", "One", "One", cell_type="TEXT")
    added["look"].update(CharColor=0x000000, CharColorTheme=-1)
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["A1"] = added

    saved_1 = copy.deepcopy(open_1)
    saved_cells = saved_1["by_sheet"]["Sales"]["cells"]
    saved_cells["A1"]["look"] = saved_cells["A2"]["look"]

    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), saved_1) == []


def test_calc_inserting_a_column_moves_the_references_of_a_conditional_format() -> None:
    rule = {"type": "FORMULA", "operator": 0, "formula1": "B2>3", "formula2": "", "style": "Result"}
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [{"name": "SalesData", "area": ("Sales", 0, 0, 1, 1)}],
        "by_sheet": {"Sales": _sheet({}, conditional=[{"ranges": ["B2"], "rules": [rule]}])},
    }
    call = INSERT_COLUMN.make(before, random.Random(0))
    assert call is not None

    def after(formula: str) -> list[str]:
        snap = copy.deepcopy(before)
        snap["by_sheet"]["Sales"].update(
            column_widths=[(0, None), *snap["by_sheet"]["Sales"].get("column_widths", [])],
            conditional=[{"ranges": ["C2"], "rules": [{**rule, "formula1": formula}]}],
        )
        snap["databases"] = [{"name": "SalesData", "area": ("Sales", 1, 0, 2, 1)}]
        return [d for d in calc_differences(before, snap, call.allowed) if "conditional" in d]

    assert after("C2>3") == []
    assert after("B2>3") != []


def test_calc_formula_ref_lookbehind_leaves_names_that_contain_an_address() -> None:
    """A name such as Assumptions2 is not rewritten as a cell reference when a column is inserted."""
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {
                    "A1": _cell("=Assumptions2+B1", 3.0, "3", cell_type="FORMULA"),
                    "B1": _cell("2", 2.0, "2"),
                }
            )
        },
    }
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"] = {
        "B1": _cell("=Assumptions2+C1", 3.0, "3", cell_type="FORMULA"),
        "C1": _cell("2", 2.0, "2"),
    }
    after["by_sheet"]["Sales"]["used"] = "<shifted>"
    after["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 4000)]
    allowed = Allowed(insert_col=("Sales", 0), formula_results=True)
    assert calc_differences(before, after, allowed) == []

    stale_name = copy.deepcopy(after)
    stale_name["by_sheet"]["Sales"]["cells"]["B1"]["formula"] = "=AssumptionT2+C1"
    assert calc_differences(before, stale_name, allowed) != []

    unicode_before = copy.deepcopy(before)
    unicode_before["by_sheet"]["Sales"]["cells"]["A1"]["formula"] = "=Größe2+B1"
    unicode_after = copy.deepcopy(after)
    unicode_after["by_sheet"]["Sales"]["cells"]["B1"]["formula"] = "=Größe2+C1"
    assert calc_differences(unicode_before, unicode_after, allowed) == []

    sheet_before = {
        "sheets": [
            {"name": "Sales", "visible": True, "protected": False},
            {"name": "Übersicht", "visible": True, "protected": False},
        ],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet({"A1": _cell("=$Übersicht.A1+B1", 3.0, "3", cell_type="FORMULA")}),
            "Übersicht": _sheet({"A1": _cell("1", 1.0, "1"), "B1": _cell("2", 2.0, "2")}),
        },
    }
    sheet_after = copy.deepcopy(sheet_before)
    sheet_after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] = "=$Übersicht.B1+B1"
    sheet_after["by_sheet"]["Übersicht"]["cells"] = {
        "B1": _cell("1", 1.0, "1"),
        "C1": _cell("2", 2.0, "2"),
    }
    sheet_after["by_sheet"]["Übersicht"]["used"] = "<shifted>"
    sheet_after["by_sheet"]["Übersicht"]["col_widths"] = [(0, 4000), (1, 4000)]
    assert calc_differences(sheet_before, sheet_after, Allowed(insert_col=("Übersicht", 0), formula_results=True)) == []


def test_calc_inserting_a_column_moves_validation_formulas() -> None:
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {"B2": _cell("3", 3.0, "3")},
                validation=[{
                    "cell": "C2",
                    "type": "LIST",
                    "formula1": "$B$2:$B$4",
                    "formula2": "$B$2",
                    "operator": "NONE",
                }],
            )
        },
    }
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"] = {"C2": _cell("3", 3.0, "3")}
    after["by_sheet"]["Sales"]["validation"] = [
        {"cell": "D2", "type": "LIST", "formula1": "$C$2:$C$4", "formula2": "$C$2", "operator": "NONE"}
    ]
    after["by_sheet"]["Sales"]["used"] = "<shifted>"
    after["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 4000)]
    assert calc_differences(before, after, Allowed(insert_col=("Sales", 0))) == []

    unmoved = copy.deepcopy(after)
    unmoved["by_sheet"]["Sales"]["validation"][0]["formula1"] = "$B$2:$B$4"
    assert calc_differences(before, unmoved, Allowed(insert_col=("Sales", 0))) != []

    unmoved_f2 = copy.deepcopy(after)
    unmoved_f2["by_sheet"]["Sales"]["validation"][0]["formula2"] = "$B$2"
    assert calc_differences(before, unmoved_f2, Allowed(insert_col=("Sales", 0))) != []


def test_calc_deleting_a_column_or_row_keeps_validation_dollar_ref_errors() -> None:
    before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {"A3": _cell("3", 3.0, "3"), "B1": _cell("1", 1.0, "1")},
                validation=[{
                    "cell": "B1",
                    "type": "LIST",
                    "formula1": "$A$3:$A$3",
                    "formula2": "",
                    "operator": "NONE",
                }],
            )
        },
    }
    col_after = copy.deepcopy(before)
    col_after["by_sheet"]["Sales"]["cells"] = {"A1": _cell("1", 1.0, "1")}
    col_after["by_sheet"]["Sales"]["validation"] = [
        {"cell": "A1", "type": "LIST", "formula1": "$#REF!$3:$#REF!$3", "formula2": "", "operator": "NONE"}
    ]
    col_after["by_sheet"]["Sales"]["used"] = "<shifted>"
    col_after["by_sheet"]["Sales"]["col_widths"] = []
    assert calc_differences(before, col_after, Allowed(delete_col=("Sales", 0))) == []

    row_after = copy.deepcopy(before)
    row_after["by_sheet"]["Sales"]["cells"] = {"B1": _cell("1", 1.0, "1")}
    row_after["by_sheet"]["Sales"]["validation"] = [
        {"cell": "B1", "type": "LIST", "formula1": "$A$#REF!:$A$#REF!", "formula2": "", "operator": "NONE"}
    ]
    assert calc_differences(before, row_after, Allowed(delete_row=("Sales", 2))) == []


def test_calc_renaming_a_sheet_moves_validation_formulas() -> None:
    before = {
        "sheets": [
            {"name": "Sales", "visible": True, "protected": False},
            {"name": "Costs", "visible": True, "protected": False},
        ],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet({"A1": _cell("1", 1.0, "1")}),
            "Costs": _sheet(
                {"A1": _cell("2", 2.0, "2")},
                validation=[
                    {"cell": "B1", "type": "LIST", "formula1": "$Sales.$A$1:$A$3", "formula2": "", "operator": "NONE"}
                ],
            ),
        },
    }
    after = copy.deepcopy(before)
    after["sheets"][0]["name"] = "SalesX"
    after["by_sheet"]["SalesX"] = after["by_sheet"].pop("Sales")
    after["by_sheet"]["Costs"]["validation"][0]["formula1"] = "$SalesX.$A$1:$A$3"
    assert calc_differences(before, after, Allowed(sheet_renamed=("Sales", "SalesX"))) == []

    stale = copy.deepcopy(after)
    stale["by_sheet"]["Costs"]["validation"][0]["formula1"] = "$Sales.$A$1:$A$3"
    assert calc_differences(before, stale, Allowed(sheet_renamed=("Sales", "SalesX"))) != []


def test_calc_conditional_formulas_compare_relative_to_the_box_corner() -> None:
    """A split range whose formula is relative to the box corner still matches the original rule."""
    rule = {"type": 0, "operator": 0, "formula1": "B2>3", "formula2": "", "style": "Result"}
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
    split = copy.deepcopy(before)
    split["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B4", "B2"], "rules": [{**rule, "formula1": "B2>3"}]},
        {"ranges": ["B3"], "rules": [{**rule, "formula1": "B3>3"}]},
    ]
    assert calc_differences(before, split, None) == []

    wrong = copy.deepcopy(split)
    wrong["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["formula1"] = "B2>9"
    assert calc_differences(before, wrong, None) != []

    # Absolute references stay put; only the relative ones follow the box corner.
    abs_rule = {"type": 0, "operator": 0, "formula1": "$B$2>3", "formula2": "", "style": "Result"}
    abs_before = copy.deepcopy(before)
    abs_before["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["B2:B4"], "rules": [copy.deepcopy(abs_rule)]}]
    abs_split = copy.deepcopy(abs_before)
    abs_split["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B4", "B2"], "rules": [copy.deepcopy(abs_rule)]},
        {"ranges": ["B3"], "rules": [copy.deepcopy(abs_rule)]},
    ]
    assert calc_differences(abs_before, abs_split, None) == []


def test_calc_conditional_formulas_match_after_range_holes() -> None:
    """A hole in the middle keeps the formula; a hole at the top re-anchors it to the new corner."""
    hole_rule = {"type": 0, "operator": 0, "formula1": "B2>3", "formula2": "", "style": "Result"}
    hole_before = {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {f"B{row}": _cell("3", 3.0, "3") for row in range(2, 8)},
                conditional=[{"ranges": ["B2:B7"], "rules": [copy.deepcopy(hole_rule)]}],
            )
        },
    }
    middle = copy.deepcopy(hole_before)
    middle["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B5:B7", "B2:B3"], "rules": [copy.deepcopy(hole_rule)]},
    ]
    assert calc_differences(hole_before, middle, Allowed(conditional=frozenset({("Sales", "B4")}))) == []

    top = copy.deepcopy(hole_before)
    top["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B3:B7"], "rules": [{**hole_rule, "formula1": "B3>3"}]},
    ]
    assert calc_differences(hole_before, top, Allowed(conditional=frozenset({("Sales", "B2")}))) == []


def test_calc_conditional_other_sheet_formulas_follow_the_box_corner() -> None:
    """A formula that reads another sheet still follows this sheet's box corner after a split."""
    other_rule = {"type": 0, "operator": 0, "formula1": "$Costs.B2>3", "formula2": "", "style": "Result"}
    other_before = {
        "sheets": [
            {"name": "Sales", "visible": True, "protected": False},
            {"name": "Costs", "visible": True, "protected": False},
        ],
        "names": [],
        "databases": [],
        "by_sheet": {
            "Sales": _sheet(
                {"B2": _cell("3", 3.0, "3"), "B3": _cell("5", 5.0, "5"), "B4": _cell("2", 2.0, "2")},
                conditional=[{"ranges": ["B2:B4"], "rules": [copy.deepcopy(other_rule)]}],
            ),
            "Costs": _sheet({"B2": _cell("3", 3.0, "3")}),
        },
    }
    other_split = copy.deepcopy(other_before)
    other_split["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B4"], "rules": [{**other_rule, "formula1": "$Costs.B4>3"}]},
        {"ranges": ["B2:B3"], "rules": [copy.deepcopy(other_rule)]},
    ]
    assert calc_differences(other_before, other_split, None) == []


class _StaleCell:
    def __init__(self, formula: str, value: float, shown: str, *, result_type: int = 1) -> None:
        self.formula = formula
        self.value = value
        self.shown = shown
        self.error = 0
        self.result_type = result_type

    def getFormula(self) -> str:
        return self.formula

    def getValue(self) -> float:
        return self.value

    def getError(self) -> int:
        return self.error

    def getString(self) -> str:
        return self.shown

    def getPropertyValue(self, name: str) -> int:
        assert name == "FormulaResultType2"
        return self.result_type


class _StaleCursor:
    def gotoStartOfUsedArea(self, _extend: bool) -> None:
        return None

    def gotoEndOfUsedArea(self, _extend: bool) -> None:
        return None

    def getRangeAddress(self) -> Any:
        return type("Addr", (), {"StartColumn": 0, "StartRow": 0, "EndColumn": 0, "EndRow": 0})()


class _StaleQuery:
    def getRangeAddresses(self) -> tuple[Any, ...]:
        return (type("Addr", (), {"StartColumn": 0, "StartRow": 0, "EndColumn": 0, "EndRow": 0})(),)


class _StaleRange:
    def queryContentCells(self, _flags: int) -> _StaleQuery:
        return _StaleQuery()


class _StaleSheet:
    def __init__(self, cell: _StaleCell) -> None:
        self._cell = cell

    def getName(self) -> str:
        return "Sales"

    def createCursor(self) -> _StaleCursor:
        return _StaleCursor()

    def getCellRangeByPosition(self, *_args: int) -> _StaleRange:
        return _StaleRange()

    def getCellByPosition(self, _col: int, _row: int) -> _StaleCell:
        return self._cell


class _StaleSheets:
    def __init__(self, sheet: _StaleSheet) -> None:
        self._sheet = sheet

    def getCount(self) -> int:
        return 1

    def getByIndex(self, _idx: int) -> _StaleSheet:
        return self._sheet


class _StaleDoc:
    def __init__(self, cell: _StaleCell, refreshed: tuple[float, str]) -> None:
        self.cell = cell
        self._refreshed = refreshed
        self.sheet = _StaleSheet(cell)

    def getSheets(self) -> _StaleSheets:
        return _StaleSheets(self.sheet)

    def calculateAll(self) -> None:
        self.cell.value, self.cell.shown = self._refreshed


def test_stale_formula_results_reports_changed_values_and_skips_volatile_and_tiny_drift() -> None:
    stale = stale_formula_results(_StaleDoc(_StaleCell("=B2*C2", 4.5, "4.5"), (9.0, "9")))
    assert stale and "Sales.A1" in stale[0]

    volatile = stale_formula_results(_StaleDoc(_StaleCell("=NOW()", 1.0, "1"), (2.0, "2")))
    assert volatile == []

    array_volatile = stale_formula_results(_StaleDoc(_StaleCell("{=NOW()}", 1.0, "1"), (2.0, "2")))
    assert array_volatile == []

    tiny = stale_formula_results(_StaleDoc(_StaleCell("=B2", 1.0, "1"), (1.0 + 1e-10, "1")))
    assert tiny == []

    rounding = stale_formula_results(_StaleDoc(_StaleCell("=B2", 0.5 - 1e-12, "0"), (0.5, "1")))
    assert rounding == []

    text = stale_formula_results(_StaleDoc(_StaleCell('=A1&"x"', 0.0, "old", result_type=2), (0.0, "new")))
    assert text and "Sales.A1" in text[0]
    assert _stale_result_changed(('=A1&"x"', 0.0, 0, "old", 2), ('=A1&"x"', 0.0, 0, "new", 2))
    assert not _stale_result_changed(("=B2", 1.0, 0, "1", 1), ("=B2", 1.0, 0, "1.0", 1))


def test_copy_sheet_moves_a_global_name_base_onto_the_new_sheet() -> None:
    snap = {
        "sheets": [
            {"name": "Budget", "visible": True, "protected": False},
            {"name": "Rates", "visible": True, "protected": False},
        ],
        "names": [{"scope": "global", "name": "TaxRate", "content": "$Rates.$B$2", "base": ("Budget", 0, 0), "flags": 0}],
        "databases": [],
        "by_sheet": {
            "Budget": {"cells": {}, "used": "A1:A1"},
            "Rates": {"cells": {}, "used": "A1:B2"},
        },
    }
    copied = _copy_sheet_in_snap(snap, "Rates", "RatesCopy")
    local = next(item for item in copied["names"] if item["scope"] == "RatesCopy")
    assert local["name"] == "TaxRate"
    assert local["content"] == "$RatesCopy.$B$2"
    assert local["base"] == ("RatesCopy", 0, 0)


def _struct_snap(cells: dict[str, dict[str, Any]], **extra: Any) -> dict[str, Any]:
    sheet = _sheet(cells, default_look=_look(), **extra)
    return {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": extra.pop("names", []) if "names" in extra else [],
        "databases": [],
        "by_sheet": {"Sales": sheet},
    }


def test_calc_differences_fills_a_missing_allowed_cell_with_a_blank() -> None:
    before = _struct_snap({"A1": _cell("1", 1.0, "1")})
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"]["C1"] = _cell("9", 9.0, "9")
    allowed = Allowed(content=frozenset({("Sales", "C1")}), formula_results=True)
    assert calc_differences(before, after, allowed) == []
    cleared = copy.deepcopy(before)
    del cleared["by_sheet"]["Sales"]["cells"]["A1"]
    assert calc_differences(before, cleared, Allowed(content=frozenset({("Sales", "A1")}))) == []
    leftover = copy.deepcopy(before)
    leftover["by_sheet"]["Sales"]["cells"]["A1"]["look"]["CharWeight"] = 150.0
    assert calc_differences(before, leftover, Allowed(content=frozenset({("Sales", "A1")}))) != []

    bold = _struct_snap({"A1": {**_cell("Item", "Item", "Item", cell_type="TEXT"), "look": _look(CharWeight=150.0)}})
    wiped = copy.deepcopy(bold)
    del wiped["by_sheet"]["Sales"]["cells"]["A1"]
    assert calc_differences(bold, wiped, Allowed(content=frozenset({("Sales", "A1")}))) != []
    written = copy.deepcopy(before)
    written["by_sheet"]["Sales"]["cells"]["C1"] = {**_cell("9", 9.0, "9"), "look": _look(CharWeight=150.0)}
    assert calc_differences(before, written, Allowed(content=frozenset({("Sales", "C1")}))) != []
    last_row = _struct_snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "A4": _cell("Rate", "Rate", "Rate", cell_type="TEXT"),
            "B4": {**_cell("0.1", 0.1, "10%", cell_type="VALUE"), "look": _look(number_format="0%")},
        },
        used="A1:B4",
    )
    cleared_last = copy.deepcopy(last_row)
    del cleared_last["by_sheet"]["Sales"]["cells"]["A4"]
    del cleared_last["by_sheet"]["Sales"]["cells"]["B4"]
    cleared_last["by_sheet"]["Sales"]["used"] = "A1:B3"
    assert calc_differences(
        last_row, cleared_last, Allowed(content=frozenset({("Sales", "A4"), ("Sales", "B4")}))
    ) == []


def test_calc_differences_masks_formula_error_with_results() -> None:
    before = _struct_snap({"A1": _cell("=1/0", 0.0, "#DIV/0!", cell_type="FORMULA")})
    before["by_sheet"]["Sales"]["cells"]["A1"]["error"] = 532
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"]["A1"]["error"] = 519
    assert calc_differences(before, after, Allowed(formula_results=True)) == []
    assert calc_differences(before, after) != []


def test_calc_quoted_sheet_name_is_not_read_as_a_cell() -> None:
    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col + 1, row)

    assert _rewrite_formula("=$'Q1 data'.B:C", "Sales", "Q1 data", mapper) == "=$'Q1 data'.C:D"
    assert "R1" not in _rewrite_formula("=$'Q1 data'.B2", "Sales", "Q1 data", mapper)


def test_calc_whole_column_reference_moves_on_insert() -> None:
    before = _struct_snap({"A1": _cell("=SUM($Orders.G:G)", 1.0, "1", cell_type="FORMULA")})
    before["sheets"].append({"name": "Orders", "visible": True, "protected": False})
    before["by_sheet"]["Orders"] = _sheet({"G1": _cell("1", 1.0, "1")}, default_look=_look())
    after = _apply_col_insert(before, "Orders", 1)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.H:H)"
    assert calc_differences(before, after, Allowed(insert_col=("Orders", 1))) == []
    stale = copy.deepcopy(after)
    stale["by_sheet"]["Sales"]["cells"]["A1"]["formula"] = "=SUM($Orders.G:G)"
    assert calc_differences(before, stale, Allowed(insert_col=("Orders", 1))) != []


def test_calc_inserted_cells_inherit_neighbour_look_and_validation() -> None:
    look = _look(CharWeight=150.0)
    before = _struct_snap(
        {"A1": {**_cell("Item", "Item", "Item", cell_type="TEXT"), "look": look}},
        validation=[{"cell": "A1", "type": "LIST", "formula1": '"A;B"', "formula2": "", "operator": "EQUAL"}],
    )
    after_row = _apply_row_insert(before, "Sales", 1)
    assert after_row["by_sheet"]["Sales"]["cells"]["A2"]["look"]["CharWeight"] == 150.0
    assert after_row["by_sheet"]["Sales"]["validation"][1]["cell"] == "A2"
    after_col = _apply_col_insert(before, "Sales", 1)
    assert after_col["by_sheet"]["Sales"]["cells"]["B1"]["look"]["CharWeight"] == 150.0
    first_row = _apply_row_insert(before, "Sales", 0)
    assert "A1" not in first_row["by_sheet"]["Sales"]["cells"] or first_row["by_sheet"]["Sales"]["cells"]["A1"]["type"] == "EMPTY"
    first_col = _apply_col_insert(before, "Sales", 0)
    assert first_col["by_sheet"]["Sales"]["cells"].get("A1", {}).get("type", "EMPTY") == "EMPTY"


def test_calc_structure_resorts_comments_and_validation() -> None:
    before = _struct_snap(
        {"A1": _cell("1", 1.0, "1"), "A2": _cell("2", 2.0, "2")},
        comments=[{"cell": "A1", "author": "A", "text": "one"}, {"cell": "A2", "author": "A", "text": "two"}],
        validation=[
            {"cell": "A1", "type": "LIST", "formula1": "1", "formula2": "", "operator": "EQUAL"},
            {"cell": "A2", "type": "LIST", "formula1": "2", "formula2": "", "operator": "EQUAL"},
        ],
    )
    after = apply_row_delete(before, "Sales", 0)
    assert [item["cell"] for item in after["by_sheet"]["Sales"]["comments"]] == ["A1"]
    assert [item["cell"] for item in after["by_sheet"]["Sales"]["validation"]] == ["A1"]
    assert after["by_sheet"]["Sales"]["comments"][0]["text"] == "two"


def test_calc_inserted_column_beside_hidden_keeps_default_width_unlisted() -> None:
    before = _struct_snap({"A1": _cell("1", 1.0, "1")}, hidden_cols=[5], col_widths=[(5, 2258)])
    after = _apply_col_insert(before, "Sales", 6)
    assert (6, 2258) not in after["by_sheet"]["Sales"]["col_widths"]
    hidden_insert = _apply_col_insert(before, "Sales", 5)
    assert 5 in hidden_insert["by_sheet"]["Sales"]["hidden_cols"]
    assert 6 in hidden_insert["by_sheet"]["Sales"]["hidden_cols"]


def test_calc_save_xlsx_rounds_time_floats_and_maps_run_fonts() -> None:
    open_0 = _wb({"A1": _cell("0.5", 0.123456789012345, "12:00")})
    open_0["by_sheet"]["Sales"]["cells"]["A1"]["runs"] = [("12:00", 100.0, "NONE", "", 0, 10.0, "Liberation Sans")]
    open_1 = copy.deepcopy(open_0)
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["data"] = float(f"{0.123456789012345:.15g}")
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["runs"] = [("12:00", 100.0, "NONE", "", 0, 10.0, "Arial")]
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["look"]["CharFontName"] = "Arial"
    xlsx_0["by_sheet"]["Sales"]["cells"]["A1"]["look"]["CharFontName"] = "Arial"
    xlsx_0["by_sheet"]["Sales"]["cells"]["A1"]["runs"] = [("12:00", 100.0, "NONE", "", 0, 10.0, "Arial")]
    xlsx_0["by_sheet"]["Sales"]["cells"]["A1"]["data"] = float(f"{0.123456789012345:.15g}")
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok, ".xlsx") == []
    wrong = copy.deepcopy(xlsx_ok)
    wrong["by_sheet"]["Sales"]["cells"]["A1"]["data"] = 0.5
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong, ".xlsx") != []


def test_calc_save_xlsx_ignores_look_of_a_filled_covered_merge_cell() -> None:
    open_0 = _wb(
        {
            "A1": _cell("top", "top", "top", cell_type="TEXT"),
            "B1": {**_cell("kept", "kept", "kept", cell_type="TEXT"), "look": _look(number_format="0%")},
        },
        merges=["A1:B1"],
    )
    open_1 = copy.deepcopy(open_0)
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["B1"]["look"] = _look(number_format="General")
    xlsx_ok["by_sheet"]["Sales"]["cells"]["B1"]["shown"] = "top"
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok, ".xlsx") == []
    changed = copy.deepcopy(xlsx_ok)
    changed["by_sheet"]["Sales"]["cells"]["B1"]["formula"] = "other"
    changed["by_sheet"]["Sales"]["cells"]["B1"]["data"] = "other"
    assert calc_save_differences([open_0, open_1], xlsx_0, changed, ".xlsx") != []


def test_calc_differences_ignores_general_formula_number_format() -> None:
    before = _struct_snap(
        {
            "A1": _cell("1", 1.0, "1"),
            "B1": _cell("=A1", 1.0, "1", cell_type="FORMULA"),
        }
    )
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"]["B1"]["look"]["number_format"] = "0%"
    assert calc_differences(before, after, Allowed(content=frozenset({("Sales", "A1")}), formula_results=True)) == []
    assert calc_differences(before, after) != []
    unread = _struct_snap({"H3": _cell("=1", 1.0, "1", cell_type="FORMULA")})
    unread_after = copy.deepcopy(unread)
    unread_after["by_sheet"]["Sales"]["cells"]["H3"]["look"]["number_format"] = "0%"
    assert calc_differences(
        unread, unread_after, Allowed(content=frozenset({("Sales", "A1")}), formula_results=True)
    ) != []


def test_rewrite_formula_leaves_a_name_that_looks_like_a_cell() -> None:
    def mapper(col: int, row: int) -> tuple[int, int]:
        return (col, row + 1)

    assert _rewrite_formula("=SUM(Q1_Sales)", "Budget", "Budget", mapper, relative_to_origin=True) == "=SUM(Q1_Sales)"
    assert _rewrite_formula("=SUM(H1Total)", "Budget", "Budget", mapper, relative_to_origin=True) == "=SUM(H1Total)"
    assert _rewrite_formula("=Q1+1", "Budget", "Budget", mapper, relative_to_origin=True) == "=Q2+1"


def test_calc_save_xlsx_treats_name_error_from_broken_ref_as_ref() -> None:
    """``.xlsx`` reload reports a #REF! cell and its dependents as #NAME?; both sides count as broken."""
    open_0 = _wb(
        {
            "A1": _cell("=SUM(A1:B2)", 1.0, "1", cell_type="FORMULA"),
            "B1": _cell("=A1", 1.0, "1", cell_type="FORMULA"),
        }
    )
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["A1"] = {
        **_cell("=SUM(B#REF!:B2)", None, "#REF!", cell_type="FORMULA"),
        "error": 524,
        "data": None,
    }
    open_1["by_sheet"]["Sales"]["cells"]["B1"] = {
        **_cell("=A1", None, "#REF!", cell_type="FORMULA"),
        "error": 524,
        "data": None,
    }
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["formula"] = "=SUM(#ref!)"
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["error"] = 525
    xlsx_ok["by_sheet"]["Sales"]["cells"]["A1"]["shown"] = "#NAME?"
    xlsx_ok["by_sheet"]["Sales"]["cells"]["B1"]["error"] = 525
    xlsx_ok["by_sheet"]["Sales"]["cells"]["B1"]["shown"] = "#NAME?"
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok, ".xlsx") == []
    lost = copy.deepcopy(xlsx_ok)
    lost["by_sheet"]["Sales"]["cells"]["B1"]["error"] = 0
    lost["by_sheet"]["Sales"]["cells"]["B1"]["shown"] = "1"
    lost["by_sheet"]["Sales"]["cells"]["B1"]["data"] = 1.0
    assert calc_save_differences([open_0, open_1], xlsx_0, lost, ".xlsx") != []


def test_calc_save_aligns_default_look_on_a_renamed_sheet() -> None:
    open_0 = _wb({"A1": _cell("1", 1.0, "1")}, default_look=_look())
    open_1 = copy.deepcopy(open_0)
    open_1["sheets"] = [{"name": "SalesX", "visible": True, "protected": False}]
    open_1["by_sheet"] = {"SalesX": copy.deepcopy(open_0["by_sheet"]["Sales"])}
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_0["by_sheet"]["Sales"]["default_look"] = _look(CharFontName="Arial", VertJustify=3)
    xlsx_0["by_sheet"]["Sales"]["cells"]["A1"]["look"] = _look(CharFontName="Arial", VertJustify=3)
    xlsx_ok = _xlsx_copy(open_1)
    xlsx_ok["by_sheet"]["SalesX"]["default_look"] = _look(CharFontName="Arial", VertJustify=3)
    xlsx_ok["by_sheet"]["SalesX"]["cells"]["A1"]["look"] = _look(CharFontName="Arial", VertJustify=3)
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_ok, ".xlsx") == []
    wrong = copy.deepcopy(xlsx_ok)
    wrong["by_sheet"]["SalesX"]["default_look"]["CharFontName"] = "Courier New"
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong, ".xlsx") != []


def test_calc_conditional_formulas_left_of_the_range_stay_distinct() -> None:
    rule = {"type": 0, "operator": 0, "formula1": "E3>1", "formula2": "", "style": "Result"}
    before = _struct_snap(
        {f"F{row}": _cell("3", 3.0, "3") for row in range(3, 11)},
        conditional=[{"ranges": ["F3:F10"], "rules": [copy.deepcopy(rule)]}],
        used="F3:F10",
    )
    moved = copy.deepcopy(before)
    moved["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["formula1"] = "D3>1"
    assert calc_differences(before, moved, None) != []
    cols = copy.deepcopy(before)
    cols["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["formula1"] = "COUNTIF(A:A;1)"
    other = copy.deepcopy(cols)
    other["by_sheet"]["Sales"]["conditional"][0]["rules"][0]["formula1"] = "COUNTIF(B:B;1)"
    assert calc_differences(cols, other, None) != []


def _orders_formula_snap(formula: str) -> dict[str, Any]:
    before = _struct_snap({"A1": _cell(formula, 1.0, "1", cell_type="FORMULA")})
    before["sheets"].append({"name": "Orders", "visible": True, "protected": False})
    before["by_sheet"]["Orders"] = _sheet(
        {"A1": _cell("Id", "Id", "Id", cell_type="TEXT"), "G1": _cell("1", 1.0, "1"), "H1": _cell("2", 2.0, "2")},
        default_look=_look(),
        used="A1:H4",
    )
    return before


def test_calc_row_delete_leaves_a_whole_column_reference() -> None:
    before = _orders_formula_snap("=SUM($Orders.G:G)")
    after = apply_row_delete(before, "Orders", 0)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.G:G)"


def test_calc_column_delete_shrinks_a_whole_column_range() -> None:
    before = _orders_formula_snap("=SUM($Orders.G:H)")
    after = _apply_col_delete(before, "Orders", 7)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.G:G)"


def test_calc_row_delete_shrinks_a_whole_row_range() -> None:
    before = _orders_formula_snap("=SUM($Orders.3:4)")
    after = apply_row_delete(before, "Orders", 3)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.3:3)"


def test_calc_column_delete_leaves_a_whole_row_reference() -> None:
    before = _orders_formula_snap("=SUM($Orders.3:4)")
    after = _apply_col_delete(before, "Orders", 0)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.3:4)"


def test_calc_column_delete_of_the_only_column_writes_ref_rows() -> None:
    before = _orders_formula_snap("=SUM($Orders.G:G)")
    after = _apply_col_delete(before, "Orders", 6)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.#REF!$1:#REF!$1048576)"


def test_calc_row_delete_of_the_only_row_writes_ref_columns() -> None:
    before = _orders_formula_snap("=SUM($Orders.3:3)")
    after = apply_row_delete(before, "Orders", 2)
    assert after["by_sheet"]["Sales"]["cells"]["A1"]["formula"] == "=SUM($Orders.$A#REF!:$XFD#REF!)"


def test_calc_insert_past_the_used_area_does_not_inherit_look_or_dropdown() -> None:
    look = _look(CharWeight=150.0)
    before = _struct_snap(
        {"A1": {**_cell("Item", "Item", "Item", cell_type="TEXT"), "look": look}},
        used="A1:A1",
        validation=[{"cell": "A1", "type": "LIST", "formula1": '"A;B"', "formula2": "", "operator": "EQUAL"}],
    )
    after = _apply_row_insert(before, "Sales", 1)
    assert "A2" not in after["by_sheet"]["Sales"]["cells"]
    assert [item["cell"] for item in after["by_sheet"]["Sales"]["validation"]] == ["A1"]


def test_calc_save_xlsx_dollars_sheet_refs_written_by_the_edit() -> None:
    open_0 = _wb({"A1": _cell("1", 1.0, "1")})
    open_0["sheets"].append({"name": "Overview", "visible": True, "protected": False})
    open_0["by_sheet"]["Overview"] = _sheet({"A1": _cell("1", 1.0, "1")}, default_look=_look())
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["cells"]["B1"] = _cell("=Overview.A1", 1.0, "1", cell_type="FORMULA")
    xlsx_0 = _xlsx_copy(open_0)
    xlsx_1 = _xlsx_copy(open_1)
    xlsx_1["by_sheet"]["Sales"]["cells"]["B1"]["formula"] = "=$Overview.A1"
    assert calc_save_differences([open_0, open_1], xlsx_0, xlsx_1, ".xlsx") == []
    wrong = copy.deepcopy(xlsx_1)
    wrong["by_sheet"]["Sales"]["cells"]["B1"]["formula"] = "=$Sales.A1"
    assert calc_save_differences([open_0, open_1], xlsx_0, wrong, ".xlsx") != []


def test_calc_save_ods_filter_formatted_number_matches_shown_text() -> None:
    open_0 = _wb(
        {
            "A1": _cell("Total", "Total", "Total", cell_type="TEXT"),
            "A2": {**_cell("16002", 16002.0, "16,002"), "look": _look(number_format="#,##0")},
        }
    )
    open_1 = copy.deepcopy(open_0)
    open_1["by_sheet"]["Sales"]["filter"] = {
        "header": True,
        "fields": [{"field": 0, "operator": 4, "connection": "", "numeric": True, "value": 16002.0}],
    }
    ods_1 = copy.deepcopy(open_1)
    ods_1["by_sheet"]["Sales"]["filter"]["fields"][0].update(numeric=False, value="16,002")
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), ods_1) == []
    wrong = copy.deepcopy(ods_1)
    wrong["by_sheet"]["Sales"]["filter"]["fields"][0]["value"] = "16,003"
    assert calc_save_differences([open_0, open_1], copy.deepcopy(open_0), wrong) != []
