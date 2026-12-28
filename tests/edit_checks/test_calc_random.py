# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for random Calc targets and the expected fill, copy, and sort state."""

from __future__ import annotations

import copy
import random
from typing import Any

from plugin.calc.address_utils import column_to_index, format_address, parse_address, parse_range_string
from tests.edit_checks.calc import Allowed, apply_row_delete, calc_differences
from tests.edit_checks.calc_random import (
    _cells_match,
    _make_clear,
    _make_filter,
    _make_insert,
    _make_merge,
    _make_write_block,
    _make_write_value,
    _formula_shapes,
    _make_copy_block,
    _make_name,
    _make_replace,
    _make_sort,
    _make_style,
    draw_block,
    expected_copy,
    expected_fill,
    expected_sort,
    neighbour_box,
    used_box,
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
        "default_look": _look(),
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


def test_expected_fill_keeps_a_name_that_looks_like_a_cell() -> None:
    filled = expected_fill("=SUM(Q1_Sales)", 0, 0, 0, 2, "Budget")
    assert filled["A1"] == "=SUM(Q1_Sales)"
    assert filled["A2"] == "=SUM(Q1_Sales)"
    assert filled["A3"] == "=SUM(Q1_Sales)"
    shifted = expected_fill("=B3+$C$1+$Rates.$A$1+$Rates.B2", 1, 2, 2, 3, "Budget")
    assert shifted["B3"] == "=B3+$C$1+$Rates.$A$1+$Rates.B2"
    assert shifted["C4"] == "=C4+$C$1+$Rates.$A$1+$Rates.C3"


def test_expected_sort_keeps_other_sheet_refs_and_ranks_errors_after_text() -> None:
    view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
            "A2": _cell("Pear", "Pear", "Pear", cell_type="TEXT"),
            "B2": _cell("=$Rates.B2", 0.2, "20%", cell_type="FORMULA"),
            "A3": _cell("", "", ""),
            "B3": _cell("1", 1.0, "1"),
            "A4": {**_cell("=1/0", 0.0, "#DIV/0!", cell_type="FORMULA"), "error": 532},
            "B4": _cell("2", 2.0, "2"),
        }
    )
    view["by_sheet"]["Budget"]["cells"]["A3"]["type"] = "EMPTY"
    sorted_cells = expected_sort(view, "Budget", 0, 0, 1, 3, 0, has_header=True)
    assert sorted_cells["B2"]["formula"] == "=$Rates.B2"
    assert [sorted_cells[addr]["shown"] for addr in ("A2", "A3", "A4")] == ["Pear", "#DIV/0!", ""]
    blank_only = expected_sort(view, "Budget", 0, 0, 1, 3, 1, has_header=True)
    assert blank_only["B2"]["data"] == 0.2


def test_expected_copy_marks_a_ref_pushed_off_the_sheet() -> None:
    view = _snap({"A1": _cell("=SUM(A1:B2)", 1.0, "1", cell_type="FORMULA")}, used="A1:B2")
    copied = expected_copy(view, "Budget", 0, 0, 0, 0, "Budget", 0, 0)
    assert copied["A1"]["formula"] == "=SUM(A1:B2)"
    off = expected_copy(view, "Budget", 0, 0, 0, 0, "Budget", 0, 0)
    view["by_sheet"]["Budget"]["cells"]["A1"]["formula"] = "=A1"
    left = expected_copy(view, "Budget", 0, 0, 0, 0, "Budget", 0, 0)
    assert left["A1"]["formula"] == "=A1"
    view["by_sheet"]["Budget"]["cells"]["B1"] = _cell("=A1", 1.0, "1", cell_type="FORMULA")
    pushed = expected_copy(view, "Budget", 1, 0, 1, 0, "Budget", 0, 0)
    assert "#REF!" in pushed["A1"]["formula"]
    assert off["A1"]["formula"] == "=SUM(A1:B2)"
    assert copied["A1"]["formula"] == "=SUM(A1:B2)"


def test_formula_shapes_stay_outside_the_target_and_order_range_corners() -> None:
    view = _snap(
        {
            "A1": _cell("1", 1.0, "1"),
            "B1": _cell("2", 2.0, "2"),
            "A2": _cell("3", 3.0, "3"),
            "B2": _cell("4", 4.0, "4"),
        },
        used="A1:B2",
    )
    rng = random.Random(3)
    for _ in range(40):
        formula = _formula_shapes(view, "Budget", 0, 0, 0, 0, rng)
        if formula.startswith("=A1") or formula.startswith("=$A$1"):
            raise AssertionError(formula)
        if formula.startswith("=SUM(") and ":" in formula:
            left, right = formula[5:-1].split(":")
            left_col, left_row = parse_address(left)
            right_col, right_row = parse_address(right)
            assert left_col <= right_col and left_row <= right_row


def test_style_draws_inside_the_used_area_and_checks_every_cell() -> None:
    view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
            "A2": _cell("Pear", "Pear", "Pear", cell_type="TEXT"),
            "B2": _cell("3", 3.0, "3"),
        },
        used="A1:B2",
    )
    rng = random.Random(4)
    for _ in range(20):
        call = _make_style(view, rng)
        assert call is not None
        sheet_range = call.args["range"][0].split(".", 1)[1]
        (sc, sr), (ec, er) = parse_range_string(sheet_range)
        left, top, right, bottom = used_box(view, "Budget")
        assert left <= sc <= ec <= right
        assert top <= sr <= er <= bottom
    call = _make_style(view, random.Random(11))
    assert call is not None
    after = copy.deepcopy(view)
    assert call.landed(view, after) is False
    (sc, sr), (ec, er) = parse_range_string(call.args["range"][0].split(".", 1)[1])
    for row in range(sr, er + 1):
        for col in range(sc, ec + 1):
            addr = f"{'ABCDEFGHIJKLMNOPQRSTUVWXYZ'[col]}{row + 1}"
            look = after["by_sheet"]["Budget"]["cells"][addr]["look"]
            if call.args.get("bold"):
                look["CharWeight"] = 150.0
            elif "bg_color" in call.args:
                look["CellBackColor"] = int(str(call.args["bg_color"]).lstrip("#"), 16)
                look["IsCellBackgroundTransparent"] = False
            elif "font_size" in call.args:
                look["CharHeight"] = call.args["font_size"]
            elif "number_format" in call.args:
                look["number_format"] = call.args["number_format"]
            else:
                look["borders"] = ((49, 0), (49, 0), (49, 0), (49, 0))
    assert call.landed(view, after) is True
    first = f"{'ABCDEFGHIJKLMNOPQRSTUVWXYZ'[sc]}{sr + 1}"
    after["by_sheet"]["Budget"]["cells"][first]["look"] = dict(view["by_sheet"]["Budget"]["cells"][first]["look"])
    if (sc, sr) != (ec, er):
        assert call.landed(view, after) is False


def test_replace_skips_a_word_that_is_a_substring_of_another_cell() -> None:
    view = _snap(
        {
            "A1": _cell("West", "West", "West", cell_type="TEXT"),
            "A2": _cell("Newest", "Newest", "Newest", cell_type="TEXT"),
            "A3": _cell("Books", "Books", "Books", cell_type="TEXT"),
        },
        used="A1:A3",
    )
    seen: set[str] = set()
    for seed in range(40):
        call = _make_replace(view, random.Random(seed))
        if call is not None:
            seen.add(str(call.args["search"]))
    assert "West" not in seen
    assert "Books" in seen


def test_name_landed_compares_content_and_can_draw_a_cell_like_name() -> None:
    view = _snap({"A1": _cell("1", 1.0, "1")}, used="A1:A1")
    names: set[str] = set()
    for seed in range(80):
        call = _make_name(view, random.Random(seed))
        if call is not None:
            names.add(str(call.args["name"]))
            after = {
                **view,
                "names": [{"scope": "global", "name": call.args["name"], "content": "$Budget.$Z$99"}],
            }
            assert call.landed(view, after) is False
            good = {
                **view,
                "names": [{"scope": "global", "name": call.args["name"], "content": call.args["content"]}],
            }
            assert call.landed(view, good) is True
    assert names & {"Q1_Sales", "H1Total"}


def test_sort_skips_a_range_that_holds_an_array() -> None:
    array_cell = {**_cell("=A1:C3", 1.0, "1", cell_type="FORMULA"), "array": "A1:C3"}
    view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "A2": dict(array_cell),
            "A3": _cell("2", 2.0, "2"),
        },
        used="A1:A3",
    )
    assert _make_sort(view, random.Random(1)) is None
    plain = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "A2": _cell("2", 2.0, "2"),
            "A3": _cell("1", 1.0, "1"),
        },
        used="A1:A3",
    )
    assert _make_sort(plain, random.Random(1)) is not None


def test_copy_skips_a_source_that_overlaps_an_array() -> None:
    array_cell = {**_cell("=A1:C3", 1.0, "1", cell_type="FORMULA"), "array": "A1:C3"}
    neighbour = [f"{col}{row}" for col in "ABC" for row in "123"]
    view = _snap({addr: dict(array_cell) for addr in neighbour}, used="A1:B2")
    assert all(_make_copy_block(view, random.Random(seed)) is None for seed in range(20))
    plain = _snap({"A1": _cell("1", 1.0, "1"), "C3": _cell("2", 2.0, "2")}, used="A1:C3")
    assert any(_make_copy_block(plain, random.Random(seed)) is not None for seed in range(40))


def test_write_beside_the_used_area_is_allowed() -> None:
    write_before = _snap({"A1": _cell("1", 1.0, "1")}, used="A1:A1")
    write_after = copy.deepcopy(write_before)
    write_after["by_sheet"]["Budget"]["cells"]["B1"] = _cell("9", 9.0, "9")
    assert calc_differences(write_before, write_after, Allowed(content=frozenset({("Budget", "B1")}))) == []


def test_clear_of_a_plain_cell_is_allowed() -> None:
    clear_before = _snap({"A1": _cell("Item", "Item", "Item", cell_type="TEXT")}, used="A1:A1")
    clear_after = copy.deepcopy(clear_before)
    del clear_after["by_sheet"]["Budget"]["cells"]["A1"]
    assert calc_differences(clear_before, clear_after, Allowed(content=frozenset({("Budget", "A1")}))) == []


def test_style_can_change_a_formula_format_that_reads_the_styled_cell() -> None:
    style_view = _snap(
        {"F10": _cell("1", 1.0, "1"), "H10": _cell("=F10", 1.0, "1", cell_type="FORMULA")},
        used="A1:H10",
    )
    style_after = copy.deepcopy(style_view)
    style_after["by_sheet"]["Budget"]["cells"]["H10"]["look"]["number_format"] = "0%"
    style_after["by_sheet"]["Budget"]["cells"]["H10"]["shown"] = "100.00%"
    assert calc_differences(style_view, style_after, Allowed(look=frozenset({("Budget", "F10")}), formula_results=True)) == []
    unread = copy.deepcopy(style_view)
    unread["by_sheet"]["Budget"]["cells"]["H10"]["formula"] = "=1"
    unread_after = copy.deepcopy(unread)
    unread_after["by_sheet"]["Budget"]["cells"]["H10"]["look"]["number_format"] = "0%"
    assert calc_differences(unread, unread_after, Allowed(look=frozenset({("Budget", "F10")}), formula_results=True)) != []


def test_fill_formula_keeps_range_corners_in_order() -> None:
    fill_view = _snap(
        {
            "A1": _cell("1", 1.0, "1"),
            "B1": _cell("2", 2.0, "2"),
            "A2": _cell("3", 3.0, "3"),
            "B2": _cell("4", 4.0, "4"),
        },
        used="A1:B2",
    )
    fill_formula = _formula_shapes(fill_view, "Budget", 0, 0, 0, 0, random.Random(5))
    if fill_formula.startswith("=SUM(") and ":" in fill_formula:
        left, right = fill_formula[5:-1].split(":")
        left_col, left_row = parse_address(left)
        right_col, right_row = parse_address(right)
        assert left_col <= right_col and left_row <= right_row
    fill = expected_fill(fill_formula, 0, 0, 0, 1, "Budget")
    assert fill["A1"] == fill_formula
    assert fill["A2"] != ""


def test_copy_of_a_formula_off_the_sheet_marks_ref() -> None:
    copy_view = _snap({"B1": _cell("=A1", 1.0, "1", cell_type="FORMULA")}, used="A1:B1")
    copied = expected_copy(copy_view, "Budget", 1, 0, 1, 0, "Budget", 0, 0)
    assert copied["A1"]["formula"] == "=#REF!1"


def test_sort_moves_the_blank_with_its_row() -> None:
    sort_view = _snap(
        {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "A2": _cell("Pear", "Pear", "Pear", cell_type="TEXT"),
            "A3": _cell("", "", ""),
        },
        used="A1:A3",
    )
    sort_view["by_sheet"]["Budget"]["cells"]["A3"]["type"] = "EMPTY"
    sorted_cells = expected_sort(sort_view, "Budget", 0, 0, 0, 2, 0, has_header=True)
    assert sorted_cells["A2"]["shown"] == "Pear"
    assert sorted_cells["A3"]["shown"] == ""


def test_merge_draw_returns_a_range() -> None:
    merge_view = _snap({"A1": _cell("1", 1.0, "1"), "B1": _cell("2", 2.0, "2")}, used="A1:B1")
    merge_call = _make_merge(merge_view, random.Random(1))
    assert merge_call is not None
    assert merge_call.args["range"]


def test_row_delete_rewrites_a_formula_that_read_the_deleted_row() -> None:
    delete_view = _snap({"A1": _cell("1", 1.0, "1"), "A2": _cell("=A1", 1.0, "1", cell_type="FORMULA")}, used="A1:A2")
    deleted = apply_row_delete(delete_view, "Budget", 1)
    assert deleted["by_sheet"]["Budget"]["cells"]["A1"]["formula"] == "1"
    gone = apply_row_delete(delete_view, "Budget", 0)
    assert "#REF!" in gone["by_sheet"]["Budget"]["cells"]["A1"]["formula"]


def test_filter_draw_returns_criteria() -> None:
    filter_view = _snap(
        {"A1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"), "A2": _cell("4", 4.0, "4"), "A3": _cell("5", 5.0, "5")},
        used="A1:A3",
    )
    filter_call = _make_filter(filter_view, random.Random(0))
    assert filter_call is not None
    assert filter_call.args["criteria"]


def test_insert_draw_returns_a_row_or_column() -> None:
    insert_view = _snap(
        {"A1": {**_cell("Item", "Item", "Item", cell_type="TEXT"), "look": {**_look(), "CharWeight": 150.0}}},
        used="A1:A1",
    )
    insert_call = _make_insert(insert_view, random.Random(1))
    assert insert_call is not None
    assert insert_call.args["structure_type"] in ("rows", "columns")


def test_insert_draw_stays_inside_the_used_area() -> None:
    view = _snap({"A1": _cell("Item", "Item", "Item", cell_type="TEXT"), "C4": _cell("9", 9.0, "9")})
    sc, sr, ec, er = used_box(view, "Budget")
    for seed in range(400):
        call = _make_insert(view, random.Random(seed))
        assert call is not None
        if call.args["structure_type"] == "rows":
            assert sr <= call.args["start"] - 1 <= er
        else:
            assert sc <= column_to_index(call.args["start"]) <= ec


def test_clear_draw_skips_emptying_a_formatted_last_row() -> None:
    formatted = {**_look(), "number_format": "0%"}
    view = _snap(
        {
            "A1": _cell("1", 1.0, "1"),
            "A2": {**_cell("0.5", 0.5, "50%"), "look": formatted},
        },
        used="A1:A2",
    )
    drew_inside = False
    for seed in range(400):
        call = _make_clear(view, random.Random(seed))
        if call is None:
            continue
        _sheet, label = call.args["range"][0].split(".", 1)
        (left, top), (right, bottom) = parse_range_string(label)
        assert not (left <= 0 <= right and top <= 1 <= bottom)
        if top == 0 and bottom == 0:
            drew_inside = True
    assert drew_inside


def test_write_block_skips_blanks_that_empty_a_formatted_last_row() -> None:
    formatted = {**_look(), "number_format": "0%"}
    view = _snap(
        {
            "A1": _cell("1", 1.0, "1"),
            "B1": _cell("2", 2.0, "2"),
            "A2": _cell("3", 3.0, "3"),
            "B2": _cell("4", 4.0, "4"),
            "A3": {**_cell("0.5", 0.5, "50%"), "look": formatted},
            "B3": {**_cell("0.2", 0.2, "20%"), "look": formatted},
        },
        used="A1:B3",
    )
    drew = False
    for seed in range(400):
        call = _make_write_block(view, random.Random(seed))
        if call is None:
            continue
        drew = True
        _sheet, label = call.args["range"][0].split(".", 1)
        (left, top), (_right, _bottom) = parse_range_string(label)
        occupied = set(view["by_sheet"]["Budget"]["cells"])
        for row_off, line in enumerate(call.args["values"]):
            for col_off, item in enumerate(line):
                addr = format_address(left + col_off, top + row_off)
                if item is None:
                    occupied.discard(addr)
                else:
                    occupied.add(addr)
        last_col = max((parse_address(addr)[0] for addr in occupied), default=-1)
        last_row = max((parse_address(addr)[1] for addr in occupied), default=-1)
        for addr in ("A3", "B3"):
            if addr not in occupied:
                col, row = parse_address(addr)
                assert col <= last_col and row <= last_row
    assert drew


def test_write_and_clear_draws_return_a_range() -> None:
    write_before = _snap({"A1": _cell("1", 1.0, "1")}, used="A1:A1")
    clear_before = _snap({"A1": _cell("Item", "Item", "Item", cell_type="TEXT")}, used="A1:A1")
    write_call = _make_write_value(write_before, random.Random(1))
    clear_call = _make_clear(clear_before, random.Random(10))
    assert write_call is not None and write_call.args["range"]
    assert clear_call is not None and clear_call.args["range"]


def test_cells_match_compares_type_and_data_for_plain_cells() -> None:
    number = {"A1": _cell("5", 5.0, "5")}
    text = {"A1": _cell("5", "5", "5", cell_type="TEXT")}
    assert _cells_match(text, number) is False
    shown = {"A1": {**_cell("0.123", 0.123, "12%"), "look": {**_look(), "number_format": "0%"}}}
    drifted = {"A1": {**_cell("0.119", 0.119, "12%"), "look": {**_look(), "number_format": "0%"}}}
    assert _cells_match(drifted, shown) is False
    assert _cells_match(number, number) is True


def test_copy_landed_rejects_a_missing_conditional_format() -> None:
    rule = {"type": 0, "operator": 0, "formula1": "C3>0", "formula2": "", "style": "Result"}
    view = _snap({"A1": _cell("1", 1.0, "1"), "C3": _cell("2", 2.0, "2")}, used="A1:C3")
    view["by_sheet"]["Budget"]["conditional"] = [{"ranges": ["C3"], "rules": [rule]}]
    call = None
    dest_addr = ""
    for seed in range(120):
        drawn = _make_copy_block(view, random.Random(seed))
        if drawn is None:
            continue
        source = str(drawn.args["source"])
        dest = str(drawn.args["range"][0])
        if source == "Budget.C3:C3":
            call = drawn
            dest_addr = dest.split(".", 1)[1]
            break
    assert call is not None
    after = copy.deepcopy(view)
    after["by_sheet"]["Budget"]["cells"][dest_addr] = copy.deepcopy(view["by_sheet"]["Budget"]["cells"]["C3"])
    assert call.landed(view, after) is False
    dest_rule = {**rule, "formula1": f"{dest_addr}>0"}
    after["by_sheet"]["Budget"]["conditional"].append({"ranges": [dest_addr], "rules": [dest_rule]})
    assert call.landed(view, after) is True


def test_style_landed_rejects_an_extra_look_change() -> None:
    view = _snap({"A1": _cell("1", 1.0, "1")}, used="A1:A1")
    call = None
    for seed in range(40):
        drawn = _make_style(view, random.Random(seed))
        if drawn is not None and drawn.args.get("bold"):
            call = drawn
            break
    assert call is not None
    after = copy.deepcopy(view)
    after["by_sheet"]["Budget"]["cells"]["A1"]["look"]["CharWeight"] = 150.0
    assert call.landed(view, after) is True
    after["by_sheet"]["Budget"]["cells"]["A1"]["look"]["CharHeight"] = 30.0
    assert call.landed(view, after) is False
