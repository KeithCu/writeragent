# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python unit tests for :mod:`tests.edit_checks.calc_actions` and Calc filter starters."""

from __future__ import annotations

import copy
import random

import pytest

from plugin.calc.address_utils import format_address
from tests.edit_checks import calc, calc_actions as ca
from tests.edit_checks.core import Action


def _rng() -> random.Random:
    return random.Random(7)


def test_sort_filtered_rejects_wiped_region() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.SORT_FILTERED.make(v, _rng())
    assert call is not None
    after = copy.deepcopy(v)
    sc = after["by_sheet"]["Sales"]["cells"]
    sc["G4"], sc["G6"] = sc["G6"], sc["G4"]
    sc["F4"] = dict(sc["F4"], shown="LOST", formula="LOST", data="LOST")
    assert not call.landed(v, after)


def test_insert_html_rich_requires_styled_runs() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.INSERT_HTML_RICH.make(v, _rng())
    assert call is not None
    sh, addr = call.args["cell"].split(".")
    tok = call.args["html"].split("<b>")[1].split("<")[0]
    after = copy.deepcopy(v)
    after["by_sheet"][sh]["cells"][addr] = dict(v["by_sheet"]["Sales"]["cells"]["F5"], shown=f"{tok} and italic")
    assert not call.landed(v, after)


def test_insert_html_table_requires_exact_offset_cells() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.INSERT_HTML_TABLE.make(v, _rng())
    assert call is not None
    sh, orig = call.args["cell"].split(".")
    assert orig == "J2"
    tag = call.args["html"].split("<td>")[1].split("<")[0]
    after = copy.deepcopy(v)
    for (dc, dr), val in {(0, 1): "20", (1, 1): "10", (0, 2): "H2", (1, 2): tag}.items():
        after["by_sheet"][sh]["cells"][format_address(9 + dc, 1 + dr)] = dict(
            v["by_sheet"]["Sales"]["cells"]["F5"], shown=val, data=val, formula=val
        )
    assert not call.landed(v, after)


def test_cf_add_checks_formulas_and_inline_style_look() -> None:
    v = calc.sample_calc_snapshot()

    c_val = ca.CF_ADD_VALUE.make(v, _rng())
    assert c_val is not None
    a_val = copy.deepcopy(v)
    a_val["by_sheet"]["Sales"]["conditional"].append(
        {"ranges": ["C2:C4"], "rules": [{"type": 0, "operator": 6, "formula1": "100", "formula2": "200", "style": "Good"}]}
    )
    assert not c_val.landed(v, a_val)

    c_inl = ca.CF_ADD_INLINE.make(v, _rng())
    assert c_inl is not None
    a_inl = copy.deepcopy(v)
    a_inl["by_sheet"]["Sales"]["conditional"].append(
        {"ranges": ["G4:G6"], "rules": [{"type": 0, "operator": 2, "formula1": "15", "formula2": "0", "style": ""}]}
    )
    assert not c_inl.landed(v, a_inl)


def test_pivot_create_checks_source_orientations_and_missing_headers() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.PIVOT_CREATE_PLAIN.make(v, _rng())
    assert call is not None
    bad = copy.deepcopy(v)
    bad["by_sheet"]["Summary"]["pivots"].append(
        {"name": "CostsPivot", "source": ("Sales", 0, 0, 0, 0), "output": ("Summary", 9, 9, 9, 9), "fields": [], "filter": []}
    )
    assert not call.landed(v, bad)

    # Renaming header 'Item' -> 'ItemAll' on both sheets leaves all three pivot_create_* without valid field names.
    renamed = copy.deepcopy(v)
    for sh in ("Sales", "Costs"):
        for k in ("formula", "data", "shown"):
            renamed["by_sheet"][sh]["cells"]["A1"][k] = "ItemAll"
    for action in (ca.PIVOT_CREATE_PLAIN, ca.PIVOT_CREATE_DATA_FUNCTIONS, ca.PIVOT_CREATE_PAGE_FIELDS):
        assert action.make(renamed, _rng()) is None


def test_pivot_refresh_requires_stale_output_and_skips_up_to_date() -> None:
    v = calc.sample_calc_snapshot()
    # Sample has stale 8-row output (3 distinct items + 4 = 7 expected), so make() returns a Call that rejects a no-op.
    call = ca.PIVOT_REFRESH.make(v, _rng())
    assert call is not None
    assert not call.landed(v, v)

    refreshed = copy.deepcopy(v)
    refreshed["by_sheet"]["Summary"]["pivots"][0]["output"] = ("Summary", 2, 0, 3, 6)
    assert call.landed(v, refreshed)
    mutated_fields = copy.deepcopy(refreshed)
    mutated_fields["by_sheet"]["Summary"]["pivots"][0]["fields"][1]["function"] = "COUNT"
    assert not call.landed(v, mutated_fields)
    # Once up to date, pivot_refresh returns None rather than issuing a no-op.
    assert ca.PIVOT_REFRESH.make(refreshed, _rng()) is None


def test_write_over_2000_cells_checks_interior_cells() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.WRITE_OVER_2000_CELLS.make(v, _rng())
    assert call is not None
    after = copy.deepcopy(v)
    rows = call.args["values"]
    for r in range(105):
        for col in range(20):
            val = float(rows[r][col]) if (r, col) in ((0, 0), (104, 19)) else 0.0
            after["by_sheet"]["Costs"]["cells"][format_address(col, 10 + r)] = dict(
                v["by_sheet"]["Sales"]["cells"]["B2"], data=val, formula=str(int(val)), shown=str(int(val))
            )
    assert not call.landed(v, after)


def test_delete_row_refused_uses_row_delete_model_for_ranges_and_names() -> None:
    v = calc.sample_calc_snapshot()

    # No formula or named range references Costs row 3 once Summary is deleted -> returns None.
    no_sum = copy.deepcopy(v)
    no_sum["by_sheet"].pop("Summary")
    no_sum["sheets"] = [s for s in no_sum["sheets"] if s["name"] != "Summary"]
    assert ca.DELETE_ROW_REFUSED.make(no_sum, _rng()) is None

    # A range ref =SUM(Costs.B2:B3) shrinks cleanly to B2:B2 with no #REF! -> returns None.
    shrinking = copy.deepcopy(v)
    shrinking["by_sheet"]["Summary"]["cells"]["A2"]["formula"] = "=SUM(Costs.B2:B3)"
    assert ca.DELETE_ROW_REFUSED.make(shrinking, _rng()) is None

    # Already-broken #REF! does not count as a new refusal.
    pre_broken = copy.deepcopy(v)
    pre_broken["by_sheet"]["Summary"]["cells"]["A2"]["formula"] = "=Costs.B#REF!"
    assert ca.DELETE_ROW_REFUSED.make(pre_broken, _rng()) is None

    # A named range whose content becomes #REF! DOES trigger a refusal even with no formula reference.
    name_only = copy.deepcopy(v)
    name_only["by_sheet"]["Summary"]["cells"]["A2"]["formula"] = "=1"
    name_only["names"].append(
        {"scope": "global", "name": "CostRow3", "content": "$Costs.$B$3", "base": ("Costs", 0, 0), "flags": 0}
    )
    call_name = ca.DELETE_ROW_REFUSED.make(name_only, _rng())
    assert call_name is not None and call_name.expect_refused


def test_delete_row_confirm_tracks_shifted_b4() -> None:
    v = calc.sample_calc_snapshot()
    with_b4 = copy.deepcopy(v)
    with_b4["by_sheet"]["Costs"]["cells"]["B4"] = dict(
        v["by_sheet"]["Costs"]["cells"]["B3"], data=60.0, formula="60", shown="60"
    )
    call = ca.DELETE_ROW_CONFIRM.make(with_b4, _rng())
    assert call is not None
    after = calc.apply_row_delete(with_b4, "Costs", 2)
    assert call.landed(with_b4, after)
    assert calc.calc_differences(with_b4, after, call.allowed) == []


def test_filters_check_only_their_own_range() -> None:
    v = calc.sample_calc_snapshot()

    # After filter_second hides sheet row 2 (0-based), filters on F3:G6 (rows 3..5) ignore row 2.
    after_second = copy.deepcopy(v)
    after_second["by_sheet"]["Sales"]["filtered_rows"] = [2, 3, 4]

    c_multi = ca.FILTER_MULTI_CONDITIONS.make(after_second, _rng())
    assert c_multi is not None
    assert c_multi.landed(after_second, copy.deepcopy(after_second))
    assert calc.calc_differences(after_second, copy.deepcopy(after_second), c_multi.allowed) == []

    c_apply = calc.APPLY_FILTER.make(after_second, _rng())
    assert c_apply is not None
    a_apply = copy.deepcopy(after_second)
    a_apply["by_sheet"]["Sales"]["filtered_rows"] = [2, 3, 5]
    assert c_apply.landed(after_second, a_apply)
    assert calc.calc_differences(after_second, a_apply, c_apply.allowed) == []

    c_clear = calc.CLEAR_FILTER.make(after_second, _rng())
    assert c_clear is not None
    a_clear = copy.deepcopy(after_second)
    a_clear["by_sheet"]["Sales"]["filtered_rows"] = [2]
    assert c_clear.landed(after_second, a_clear)
    assert calc.calc_differences(after_second, a_clear, c_clear.allowed) == []

    # filter_second when Apples was moved to row 4 (index 3) and previously hidden by the F3:G6 filter:
    # showing row 3 again leaves [1, 2, 4] filtered overall ([1, 2] inside SalesData rows 1..3).
    swapped = copy.deepcopy(v)
    sc = swapped["by_sheet"]["Sales"]["cells"]
    for col in ("A", "B", "C", "D"):
        sc[f"{col}2"], sc[f"{col}4"] = sc[f"{col}4"], sc[f"{col}2"]
    swapped["by_sheet"]["Sales"]["filtered_rows"] = [3, 4]
    c_sec = ca.FILTER_SECOND.make(swapped, _rng())
    assert c_sec is not None
    a_sec = copy.deepcopy(swapped)
    a_sec["by_sheet"]["Sales"]["filtered_rows"] = [1, 2, 4]
    assert c_sec.landed(swapped, a_sec)
    assert calc.calc_differences(swapped, a_sec, c_sec.allowed) == []


def test_set_autofit_accepts_already_fitted_width() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.SET_AUTOFIT.make(v, _rng())
    assert call is not None and call.landed(v, v)


def test_set_borders_outline_checks_color_and_all_four_cells() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.SET_BORDERS_OUTLINE.make(v, _rng())
    assert call is not None
    after = copy.deepcopy(v)
    wrong_k, zero = (49, 0x123456), (0, 0)
    after["by_sheet"]["Costs"]["cells"]["A2"]["look"]["borders"] = (wrong_k, zero, wrong_k, zero)
    after["by_sheet"]["Costs"]["cells"]["B3"]["look"]["borders"] = (zero, wrong_k, zero, wrong_k)
    assert not call.landed(v, after)


def test_write_block_with_blanks_catches_lost_look_on_occupied_cells() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.WRITE_BLOCK_WITH_BLANKS.make(v, _rng())
    assert call is not None
    after = copy.deepcopy(v)
    after["by_sheet"]["Costs"]["cells"]["A3"]["look"]["CharWeight"] = 150.0
    assert calc.calc_differences(v, after, call.allowed) != []


def test_cf_partial_overlap_checks_added_rule_operator_and_formula() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.CF_ADD_PARTIAL_OVERLAP.make(v, _rng())
    assert call is not None
    orig = copy.deepcopy(v["by_sheet"]["Sales"]["conditional"][0]["rules"])

    def _after_with(new_rule: dict[str, object]) -> calc.CalcSnap:
        after = copy.deepcopy(v)
        after["by_sheet"]["Sales"]["conditional"] = [
            {"ranges": ["B3:B4"], "rules": copy.deepcopy(orig)},
            {"ranges": ["B2:B3"], "rules": [*copy.deepcopy(orig), new_rule]},
        ]
        return after

    assert call.landed(v, _after_with({"type": 0, "operator": 1, "formula1": "3", "formula2": "0", "style": "Bad"}))
    assert not call.landed(v, _after_with({"type": 0, "operator": 1, "formula1": "999", "formula2": "0", "style": "Bad"}))
    assert not call.landed(v, _after_with({"type": 0, "operator": 2, "formula1": "3", "formula2": "0", "style": "Bad"}))


def test_cf_partial_overlap_requires_rule_order_and_copies() -> None:
    """The new rule goes last, and every earlier rule keeps its place and its number of copies."""
    first: dict[str, object] = {"type": 0, "operator": 2, "formula1": "5", "formula2": "0", "style": "Good"}
    second: dict[str, object] = {**first, "formula1": "9"}
    new: dict[str, object] = {"type": 0, "operator": 1, "formula1": "3", "formula2": "0", "style": "Bad"}

    def outcome(prior: list[dict[str, object]], sub: list[dict[str, object]], tail: list[dict[str, object]]) -> tuple[bool, bool]:
        v = calc.sample_calc_snapshot()
        v["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["B2:B4"], "rules": prior}]
        call = ca.CF_ADD_PARTIAL_OVERLAP.make(v, _rng())
        assert call is not None
        after = copy.deepcopy(v)
        after["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["B4"], "rules": tail}, {"ranges": ["B2:B3"], "rules": sub}]
        return call.landed(v, after), calc.calc_differences(v, after, call.allowed) == []

    both = [first, second]
    assert outcome(both, [first, second, new], both) == (True, True)
    assert outcome(both, [second, first, new], both) == (False, True)
    assert outcome(both, [new, first, second], both) == (False, True)
    assert outcome([first, first], [first, new], [first, first]) == (False, True)
    # The rule is already there, so an edit that does nothing has not landed.
    assert outcome([first, new], [first, new], [first, new]) == (False, True)
    # The last row is outside the edited range: the neighbour check reports it.
    assert outcome(both, [first, second, new], [second, first]) == (True, False)


def test_cf_remove_one_lands_on_split_ranges() -> None:
    """Removing a rule from one range of a format lands there and must leave the format's other range alone."""
    v = calc.sample_calc_snapshot()
    rule0 = {"type": 0, "operator": 24, "formula1": "B2>3", "formula2": "", "style": "Bad"}
    rule1 = {"type": 0, "operator": 24, "formula1": "B2<9", "formula2": "", "style": "Good"}
    v["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B5:B7", "B2:B3"], "rules": [copy.deepcopy(rule0), copy.deepcopy(rule1)]},
    ]
    call = ca.CF_REMOVE_ONE.make(v, _rng())
    assert call is not None
    correct = copy.deepcopy(v)
    correct["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B2:B3"], "rules": [copy.deepcopy(rule0), copy.deepcopy(rule1)]},
        {"ranges": ["B5:B7"], "rules": [{**rule1, "formula1": "B5<9"}]},
    ]
    assert call.landed(v, correct)
    assert calc.calc_differences(v, correct, call.allowed) == []
    assert not call.landed(v, v)

    lost_on_both = copy.deepcopy(v)
    lost_on_both["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["B5:B7", "B2:B3"], "rules": [copy.deepcopy(rule1)]},
    ]
    assert calc.calc_differences(v, lost_on_both, call.allowed) != []


def test_cf_remove_one_lands_when_a_stale_entry_overlaps() -> None:
    """A leftover overlapping entry does not hide a correct removal of the first rule."""
    v = calc.sample_calc_snapshot()
    stale = {"type": 0, "operator": 24, "formula1": "B3>3", "formula2": "", "style": "Bad"}
    live0 = {"type": 0, "operator": 24, "formula1": "B2>3", "formula2": "", "style": "Bad"}
    live1 = {"type": 0, "operator": 1, "formula1": "3", "formula2": "0", "style": "Bad"}
    v["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["A3:A4"], "rules": [copy.deepcopy(stale)]},
        {"ranges": ["A2:A3"], "rules": [copy.deepcopy(live0), copy.deepcopy(live1)]},
    ]
    call = ca.CF_REMOVE_ONE.make(v, _rng())
    assert call is not None
    correct = copy.deepcopy(v)
    correct["by_sheet"]["Sales"]["conditional"] = [
        {"ranges": ["A3:A4"], "rules": [copy.deepcopy(stale)]},
        {"ranges": ["A2:A3"], "rules": [copy.deepcopy(live1)]},
    ]
    assert call.landed(v, correct)
    assert not call.landed(v, v)


@pytest.mark.parametrize(
    ("action", "field", "expected_val"),
    [
        (ca.NAME_EDIT_CONTENT, "content", "$Sales.$B$2:$B$3"),
        (ca.NAME_EDIT_BASE, "base", ("Sales", 1, 1)),
        (ca.NAME_EDIT_FLAGS, "flags", 2),
    ],
)
def test_name_edit_preserves_other_fields(
    action: Action[calc.CalcSnap, calc.Allowed], field: str, expected_val: object
) -> None:
    v = calc.sample_calc_snapshot()
    call = action.make(v, _rng())
    assert call is not None
    ok = copy.deepcopy(v)
    ok["names"][1][field] = expected_val
    assert call.landed(v, ok)

    corruptions = {"content": "$Sales.$A$1", "base": ("Sales", 9, 9), "flags": 7}
    for other_field, bad_val in corruptions.items():
        if other_field == field:
            continue
        corrupted = copy.deepcopy(ok)
        corrupted["names"][1][other_field] = bad_val
        assert not call.landed(v, corrupted)


def test_pivot_create_checks_output_start_cell() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.PIVOT_CREATE_PLAIN.make(v, _rng())
    assert call is not None
    piv = {
        "name": "CostsPivot",
        "source": ("Costs", 0, 0, 1, 2),
        "output": ("Summary", 2, 9, 3, 14),
        "fields": [
            {"name": "Item", "orientation": "ROW", "function": "AUTO"},
            {"name": "Cost", "orientation": "DATA", "function": "SUM"},
        ],
        "filter": [],
    }
    good = copy.deepcopy(v)
    good["by_sheet"]["Summary"]["pivots"].append(copy.deepcopy(piv))
    assert call.landed(v, good)

    shifted = copy.deepcopy(v)
    shifted["by_sheet"]["Summary"]["pivots"].append({**piv, "output": ("Summary", 5, 9, 6, 14)})
    assert not call.landed(v, shifted)


def test_comment_edit_preserves_author() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.COMMENT_EDIT.make(v, _rng())
    assert call is not None
    good = copy.deepcopy(v)
    good["by_sheet"]["Sales"]["comments"][0]["text"] = call.args["text"]
    assert call.landed(v, good)

    wrong_author = copy.deepcopy(good)
    wrong_author["by_sheet"]["Sales"]["comments"][0]["author"] = "Someone Else"
    assert not call.landed(v, wrong_author)


def test_name_create_from_titles_checks_ranges_and_metadata() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.NAME_CREATE_FROM_TITLES.make(v, _rng())
    assert call is not None
    good = copy.deepcopy(v)
    good["names"].extend([
        {"scope": "Costs", "name": "Item", "content": "$Costs.$A$2:$A$3", "base": ("Costs", 0, 0), "flags": 0},
        {"scope": "Costs", "name": "Cost", "content": "$Costs.$B$2:$B$3", "base": ("Costs", 1, 0), "flags": 0},
    ])
    assert call.landed(v, good)

    wrong_target = copy.deepcopy(v)
    wrong_target["names"].extend([
        {"scope": "Costs", "name": "Item", "content": "$Sales.$Z$99", "base": ("Costs", 0, 0), "flags": 0},
        {"scope": "Costs", "name": "Cost", "content": "$Sales.$Z$99", "base": ("Costs", 1, 0), "flags": 0},
    ])
    assert not call.landed(v, wrong_target)


def test_add_name_sheet_checks_base_and_flags() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.ADD_NAME_SHEET.make(v, _rng())
    assert call is not None
    good = copy.deepcopy(v)
    good["names"].append(
        {"scope": "Costs", "name": call.args["name"], "content": call.args["content"], "base": ("Costs", 0, 0), "flags": 0}
    )
    assert call.landed(v, good)

    wrong_meta = copy.deepcopy(v)
    wrong_meta["names"].append(
        {"scope": "Costs", "name": call.args["name"], "content": call.args["content"], "base": ("Costs", 5, 5), "flags": 7}
    )
    assert not call.landed(v, wrong_meta)


def test_pivot_create_checks_default_sum_function() -> None:
    v = calc.sample_calc_snapshot()
    call = ca.PIVOT_CREATE_PLAIN.make(v, _rng())
    assert call is not None
    piv = {
        "name": "CostsPivot",
        "source": ("Costs", 0, 0, 1, 2),
        "output": ("Summary", 2, 9, 3, 14),
        "fields": [
            {"name": "Item", "orientation": "ROW", "function": "AUTO"},
            {"name": "Cost", "orientation": "DATA", "function": "SUM"},
        ],
        "filter": [],
    }
    good = copy.deepcopy(v)
    good["by_sheet"]["Summary"]["pivots"].append(copy.deepcopy(piv))
    assert call.landed(v, good)

    counted = copy.deepcopy(good)
    counted["by_sheet"]["Summary"]["pivots"][-1]["fields"][1]["function"] = "COUNT"
    assert not call.landed(v, counted)


def test_replace_actions_skip_pivot_source_headers() -> None:
    """replace_text and replace_all_sheets never pick pivot source header cells and return None when only headers remain."""
    v = calc.sample_calc_snapshot()
    headers = calc.pivot_header_cells(v)
    assert ("Sales", "A1") in headers and ("Sales", "D1") in headers

    # replace_all_sheets skips "Item" (Sales.A1 is a pivot header) and picks a non-header shared word ("Apples").
    call_all = ca.REPLACE_ALL_SHEETS.make(v, _rng())
    assert call_all is not None
    assert call_all.args["search"] != "Item"
    assert not (call_all.allowed.content & headers)

    # replace_text skips all Sales pivot headers across seeds.
    for sd in range(30):
        call_one = calc.REPLACE_TEXT.make(v, random.Random(sd))
        assert call_one is not None
        assert not (call_one.allowed.content & headers)

    # When only pivot header words remain as candidates, both actions return None.
    only_headers = copy.deepcopy(v)
    only_headers["by_sheet"]["Sales"]["cells"] = {
        a: only_headers["by_sheet"]["Sales"]["cells"][a] for a in ("A1", "B1", "C1", "D1")
    }
    only_headers["by_sheet"]["Costs"]["cells"] = {"A1": only_headers["by_sheet"]["Costs"]["cells"]["A1"]}
    assert ca.REPLACE_ALL_SHEETS.make(only_headers, _rng()) is None
    assert calc.REPLACE_TEXT.make(only_headers, _rng()) is None


def test_sheet_switch_picks_non_first_sheet_so_switch_back_can_follow() -> None:
    """sheet_switch avoids visible[0] even when active is already visible[1], leaving sheet_switch_back a target."""
    v = calc.sample_calc_snapshot()
    assert v["active_sheet"] == "Costs"  # visible[1], while visible[0] is Sales
    call = ca.SHEET_SWITCH.make(v, _rng())
    assert call is not None
    assert call.args["sheet"] != "Sales"
    after_switch = copy.deepcopy(v)
    after_switch["active_sheet"] = call.args["sheet"]
    back_call = ca.SHEET_SWITCH_BACK.make(after_switch, _rng())
    assert back_call is not None and back_call.args["sheet"] == "Sales"
