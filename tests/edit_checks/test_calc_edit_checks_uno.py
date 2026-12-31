# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Calc edit checks, starter actions, and planted faults."""

from __future__ import annotations

import copy
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import patch

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import (
    APPLY_FILTER,
    CALC_ACTIONS,
    CALC_APP,
    CLEAR_FILTER,
    COPY_BLOCK,
    INSERT_ROW,
    MERGE_CELLS,
    REPLACE_TEXT,
    SET_BOLD,
    SHEET_CREATE,
    SORT_RANGE,
    WRITE_FORMULA,
    WRITE_VALUE,
    Allowed,
    CalcSnap,
    _rename_sheet_in_snap,
    calc_differences,
    calc_save_differences,
    calc_snapshot,
    reset_basic_calc,
)
from tests.edit_checks.calc_actions import (
    CALC_EXTRA_ACTIONS,
    CALC_KNOWN_FAILURES as KNOWN_FAILURES,
    CALC_SETUP_BEFORE as _SETUP_BEFORE,
    CF_ADD_FORMULA,
    CF_ADD_PARTIAL_OVERLAP,
    CF_REMOVE_ALL,
    SET_THEMED_FONT_COLOR,
)
from tests.edit_checks.calc_faults import (
    PLANTED_FAULTS,
    clean_calc_char_color_clears_theme,
    fault_calc_char_color_leaves_theme,
)
from tests.edit_checks.core import (
    Action,
    CheckName,
    Failure,
    apply_setup,
    check_edits,
    classify_known_failures,
    edit_rng,
    run_with_fault,
    split_by_format,
)

_SEED = 7
_BASELINE_CACHE: dict[int, tuple[dict[str, Any], dict[str, list[str]]]] = {}

# Every starter action plus 13 representative extra actions run .ods/.xlsx save/reopen in CI to
# stay under two minutes; the remaining 61 extra actions (including cell_comment_delete,
# conditional_formatting_remove, evaluate_formula, named_range_create_from_titles, named_range_delete,
# pivot_table_delete, pivot_table_refresh, sheet_protect, and sheet_switch) leave save checks to
# tests/edit_checks/runner.py while still checking landed, neighbours, undo, and refused here.
_CALC_SAVE_ACTIONS = frozenset({
    *(a.name for a in CALC_ACTIONS),
    "write_dynamic_array_sort",
    "write_duration",
    "insert_html_table",
    "set_borders_all",
    "set_themed_font_color",
    "set_themed_fill_color",
    "set_themed_range_color",
    "cf_add_inline",
    "delete_row_confirm",
    "sheet_hide",
    "name_edit_flags",
    "pivot_create_plain",
    "pivot_create_page_fields",
})

# Start of every diagnostic line each known failure may report.
_KNOWN_FAILURE_LINES: dict[tuple[str, CheckName], tuple[str, ...]] = {
    ("write_over_2000_cells", "undo"): (
        "undoing step",
        "by_sheet.Costs.used:",
        "by_sheet.Costs.cells.",
        "by_sheet.Costs.row_heights:",
    ),
    ("pivot_create_page_fields", "save.xlsx"): ("[.xlsx] by_sheet.Summary.pivots.SalesPagePivot.",),
    ("pivot_refresh", "undo"): ("undo list is empty after edit",),
    ("sheet_delete", "undo"): (
        "undoing step",
        "by_sheet.Summary.cells.C",
        "by_sheet.Summary.cells.D",
        "by_sheet.Summary.pivots: length 1 -> 0",
    ),
}


def _unexpected_known_lines(failures: Sequence[Failure]) -> list[str]:
    """Lines of known failures that differ from the recorded diagnostics."""
    return [
        f"{failure.action} [{check}]: {line}"
        for failure in failures
        for check, details in split_by_format(failure.check, failure.details).items()
        if (failure.action, check) in KNOWN_FAILURES
        for line in details.splitlines()
        if not line.startswith(_KNOWN_FAILURE_LINES.get((failure.action, cast("CheckName", check)), ()))
    ]


@dataclass(frozen=True)
class _BaselineResult:
    base_saved: dict[str, Any]
    by_action: dict[str, list[str]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


def _rebuild(ctx: Any, doc: Any) -> None:
    reset_basic_calc(ctx, doc)


def _ensure_baseline(
    ctx: Any,
    doc: Any,
    actions: Sequence[Action[CalcSnap, Allowed]],
    *,
    cached_saved: dict[str, Any] | None = None,
    update_cache: bool = True,
) -> _BaselineResult:
    """Run *actions* once per UNO context, caching save snapshots and per-action results."""
    _rebuild(ctx, doc)
    base_open = calc_snapshot(doc)
    base_saved = CALC_APP.save_snapshots(ctx, doc) if cached_saved is None else cached_saved
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    by_action: dict[str, list[str]] = {}
    needs_rebuild = False

    for action in actions:
        if needs_rebuild:
            _rebuild(ctx, doc)
        else:
            doc.getUndoManager().clear()
            doc.getCurrentController().setActiveSheet(doc.getSheets().getByName("Sales"))
        setup_calls = _SETUP_BEFORE.get(action.name, ())
        if setup_calls:
            apply_setup(ctx, doc, "calc", action.name, setup_calls)
            snap_for_make = calc_snapshot(doc)
            init_saved = None
        else:
            snap_for_make = base_open
            init_saved = base_saved
        call = action.make(snap_for_make, edit_rng(_SEED, action.name))
        assert call is not None, f"{action.name}.make() returned None on the basic document"
        ran_names.append(action.name)
        act_failures = check_edits(
            ctx,
            doc,
            CALC_APP,
            [action],
            seed=_SEED,
            initial_snapshot=snap_for_make,
            initial_saved=init_saved,
            check_save=action.name in _CALC_SAVE_ACTIONS,
        )
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, KNOWN_FAILURES)
        needs_rebuild = bool(setup_calls) or any(f.check in ("undo", "refused") for f in act_failures)

    if update_cache:
        _BASELINE_CACHE[id(ctx)] = (base_saved, by_action)
    return _BaselineResult(
        base_saved=base_saved,
        by_action=by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


def _assert_baseline(baseline: _BaselineResult) -> None:
    action_problems = classify_known_failures(baseline.ran_names, baseline.all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)
    unexpected = _unexpected_known_lines(baseline.all_failures)
    assert not unexpected, "known-failure diagnostics changed:\n" + "\n".join(unexpected)


@native_test(timeout=180)
def test_calc_starter_actions_uno(ctx: Any) -> None:
    """Each starter Calc action runs once on the basic workbook and passes or stands in KNOWN_FAILURES."""
    # Visible documents: Calc undo for sheet insert/move and filter returns at once with no view
    # (sc/source/ui/undo/undotab.cxx:161-165 ScUndoInsertTab::Undo, 596-600 ScUndoMoveTab::DoChange;
    # sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        baseline = _ensure_baseline(ctx, doc, CALC_ACTIONS)
    _assert_baseline(baseline)


@native_test(timeout=360)
def test_calc_extra_actions_uno(ctx: Any) -> None:
    """Each additional Calc action runs once on the basic workbook and passes or stands in KNOWN_FAILURES."""
    cached = _BASELINE_CACHE.get(id(ctx))
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        baseline = _ensure_baseline(
            ctx,
            doc,
            CALC_EXTRA_ACTIONS,
            cached_saved=None if cached is None else cached[0],
            update_cache=False,
        )
    _assert_baseline(baseline)


@native_test(timeout=240)
def test_calc_planted_faults_uno(ctx: Any) -> None:
    """Each planted Calc fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        cached = _BASELINE_CACHE.get(id(ctx))
        if cached is None:
            fault_actions = tuple(dict.fromkeys(fault.action for fault in PLANTED_FAULTS))
            baseline = _ensure_baseline(ctx, doc, fault_actions)
            base_saved = baseline.base_saved
            clean_problems_by_action = baseline.by_action
            needs_rebuild = baseline.needs_rebuild
        else:
            base_saved, clean_problems_by_action = cached
            _rebuild(ctx, doc)
            needs_rebuild = False

        fault_problems: list[str] = []
        for fault in PLANTED_FAULTS:
            base_problems = clean_problems_by_action.get(fault.action.name, ["base action did not run"])
            if base_problems:
                fault_problems.append(f"{fault.name} failed without fault:\n" + "\n".join(base_problems))
                continue
            if needs_rebuild:
                _rebuild(ctx, doc)
            else:
                doc.getUndoManager().clear()
            failures = run_with_fault(
                ctx, doc, CALC_APP, fault, seed=_SEED, initial_saved=base_saved
            )
            needs_rebuild = any(f.check in ("undo", "refused") for f in failures)
            caught = {f.check for f in failures}
            if not (caught & fault.caught_by):
                fault_problems.append(
                    f"{fault.name}: expected {sorted(fault.caught_by)}, got {sorted(caught)} ({failures!r})"
                )

    assert not fault_problems, "planted fault check failures:\n" + "\n".join(fault_problems)


def _conditional_diffs(before: CalcSnap, after: CalcSnap, allowed: Allowed | None) -> list[str]:
    return [diff for diff in calc_differences(before, after, allowed) if ".conditional." in diff]


@native_test
def test_calc_conditional_relative_rule_survives_range_holes_uno(ctx: Any) -> None:
    """A relative rule still matches after a middle cell, Undo of that hole, the top cell, and a row insert."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        sales = doc.getSheets().getByName("Sales")
        for row, value in ((5, 4), (6, 5), (7, 6)):
            sales.getCellByPosition(1, row - 1).setValue(value)
        added = TestingFactory.execute_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {
                "range": ["Sales.B5:B7"],
                "operator": "FORMULA",
                "formula1": "AND(B5>3;B5<9)",
                "style": "Bad",
            },
            doc_type="calc",
        )
        assert added.get("status") == "ok", added
        before = calc_snapshot(doc)
        cleared_middle = TestingFactory.execute_tool(
            doc, ctx, "conditional_formatting_remove", {"range": ["Sales.B6"]}, doc_type="calc"
        )
        assert cleared_middle.get("status") == "ok", cleared_middle
        after_middle = calc_snapshot(doc)
        assert _conditional_diffs(before, after_middle, Allowed(conditional=frozenset({("Sales", "B6")}))) == []

        doc.getUndoManager().undo()
        after_undo = calc_snapshot(doc)
        assert _conditional_diffs(before, after_undo, None) == []

        cleared_middle = TestingFactory.execute_tool(
            doc, ctx, "conditional_formatting_remove", {"range": ["Sales.B6"]}, doc_type="calc"
        )
        assert cleared_middle.get("status") == "ok", cleared_middle
        after_middle = calc_snapshot(doc)
        assert _conditional_diffs(before, after_middle, Allowed(conditional=frozenset({("Sales", "B6")}))) == []

        cleared_top = TestingFactory.execute_tool(
            doc, ctx, "conditional_formatting_remove", {"range": ["Sales.B5"]}, doc_type="calc"
        )
        assert cleared_top.get("status") == "ok", cleared_top
        after_top = calc_snapshot(doc)
        assert _conditional_diffs(after_middle, after_top, Allowed(conditional=frozenset({("Sales", "B5")}))) == []

        inserted = TestingFactory.execute_tool(
            doc,
            ctx,
            "insert_structure",
            {"structure_type": "rows", "start": 1, "count": 1, "sheet": "Sales"},
            doc_type="calc",
        )
        assert inserted.get("status") == "ok", inserted
        after_insert = calc_snapshot(doc)
        assert _conditional_diffs(after_top, after_insert, Allowed(insert_row=("Sales", 0), formula_results=True)) == []


@native_test
def test_calc_cf_overlap_insert_chain_uno(ctx: Any) -> None:
    """The formula, remove-all, partial-overlap, insert-row chain snapshots without crashing."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        failures = check_edits(
            ctx,
            doc,
            CALC_APP,
            [CF_ADD_FORMULA, CF_REMOVE_ALL, CF_ADD_PARTIAL_OVERLAP, INSERT_ROW],
            seed=1,
            check_save=False,
        )
    assert not failures, "conditional-format overlap chain failures:\n" + "\n".join(
        f"{item.action} [{item.check}]: {item.details}" for item in failures
    )


@native_test
def test_calc_short_chain_with_new_checks_uno(ctx: Any) -> None:
    """A three-edit Calc chain passes with per-step Undo and the stale-result check on."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        failures = check_edits(
            ctx,
            doc,
            CALC_APP,
            [WRITE_VALUE, SET_BOLD, WRITE_FORMULA],
            seed=_SEED,
            check_save=False,
        )
    assert not failures, "short Calc chain failures:\n" + "\n".join(
        f"{item.action} [{item.check}]: {item.details}" for item in failures
    )


@native_test
def test_calc_insert_then_sort_chain_uno(ctx: Any) -> None:
    """A row insert followed by a sort still finds SalesData and the moved rows."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        failures = check_edits(
            ctx, doc, CALC_APP, [INSERT_ROW, SORT_RANGE], seed=_SEED, check_save=False
        )
    assert not failures, "insert-then-sort chain failures:\n" + "\n".join(
        f"{item.action} [{item.check}]: {item.details}" for item in failures
    )


@native_test
def test_reset_basic_calc_clears_conditional_formats_outside_fixture_uno(ctx: Any) -> None:
    """A reused workbook must not keep a previous test's rule outside the fixture range."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        added = TestingFactory.execute_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": ["Sales.Z20"], "operator": "GREATER", "formula1": "0", "style": "Result"},
            doc_type="calc",
        )
        assert added.get("status") == "ok", added
        _rebuild(ctx, doc)
        sales = doc.getSheets().getByName("Sales")
        leftover = [
            (int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow))
            for fmt in sales.ConditionalFormats.getConditionalFormats()
            for addr in fmt.getPropertyValue("Range").getRangeAddresses()
        ]
        assert leftover == [(1, 1, 1, 3)], leftover
        assert sales.getCellRangeByName("Z20").getPropertyState("ConditionalFormat").value == "DEFAULT_VALUE"


@native_test
def test_calc_snapshot_stable_uno(ctx: Any) -> None:
    """Two snapshots of the unedited basic workbook compare equal, and an ordinary #SPILL! cell stays."""
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        _rebuild(ctx, doc)
        first = calc_snapshot(doc)
        second = calc_snapshot(doc)
        # Only the pivot's own cells are left out, so an ordinary cell showing #SPILL! must stay.
        doc.getSheets().getByName("Costs").getCellRangeByName("A5").setString("#SPILL!")
        third = calc_snapshot(doc)
    assert CALC_APP.differences(first, second, None) == []
    assert first["sheets"][0]["name"] == "Sales"
    assert "QtyBlock" in {item["name"] for item in first["names"]}
    assert first["by_sheet"]["Sales"]["charts"]
    assert first["by_sheet"]["Summary"]["pivots"]
    assert first["by_sheet"]["Sales"]["validation"] == [
        {
            "cell": "A2",
            "type": "LIST",
            "formula1": '"Apples";"Pears";"Plums"',
            "formula2": "0",
            "operator": "NONE",
        }
    ]
    assert "A5" in third["by_sheet"]["Costs"]["cells"]


def _look(**overrides: Any) -> dict[str, Any]:
    look = {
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
    look.update(overrides)
    return look


def _cell(formula: str, data: Any, shown: str, *, cell_type: str = "VALUE", look: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "formula": formula,
        "data": data,
        "type": cell_type,
        "error": 0,
        "shown": shown,
        "array": None,
        "look": _look() if look is None else look,
    }


def _sheet() -> dict[str, Any]:
    return {
        "used": "A1:B2",
        "cells": {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B2": _cell("3", 3.0, "3"),
        },
        "merges": [],
        "col_widths": [(0, 4000)],
        "default_width": 2258,
        # Live snapshots always carry default_look; insert inherit skips cells that match it.
        "default_look": _look(),
        "row_heights": [(0, None)],
        "hidden_rows": [9],
        "filtered_rows": [],
        "hidden_cols": [],
        "validation": [],
        "print_areas": [],
        "conditional": [],
        "filter": None,
        "comments": [{"cell": "A1", "author": "A", "text": "n"}],
        "shapes": [],
        "charts": [{"name": "Chart_0", "ranges": [("Sales", 0, 0, 1, 1)]}],
        "pivots": [],
    }


def _snap() -> dict[str, Any]:
    return {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [{"scope": "global", "name": "QtyBlock", "content": "$Sales.$B$2", "base": ("Sales", 0, 0)}],
        "databases": [],
        "by_sheet": {"Sales": _sheet()},
    }


@native_test
def test_calc_differences_allowances_uno(ctx: Any) -> None:
    """Written-cell and look allowances pass, neighbour and value changes fail, and save deltas must persist."""
    del ctx
    before = _snap()
    after = copy.deepcopy(before)
    after["by_sheet"]["Sales"]["cells"]["B2"] = _cell("8", 8.0, "8")
    assert calc_differences(before, after, Allowed(cells=frozenset({("Sales", "B2")}))) == []
    after["by_sheet"]["Sales"]["cells"]["A1"] = _cell("ItemX", "ItemX", "ItemX", cell_type="TEXT")
    assert calc_differences(before, after, Allowed(cells=frozenset({("Sales", "B2")}))) != []

    look_after = copy.deepcopy(before)
    look_after["by_sheet"]["Sales"]["cells"]["B2"]["look"] = _look(CharWeight=150.0)
    look_after["by_sheet"]["Sales"]["cells"]["B2"]["shown"] = "3.00"
    assert calc_differences(before, look_after, Allowed(look=frozenset({("Sales", "B2")}))) == []
    look_after["by_sheet"]["Sales"]["cells"]["B2"]["data"] = 4.0
    assert calc_differences(before, look_after, Allowed(look=frozenset({("Sales", "B2")}))) != []

    blank = copy.deepcopy(before)
    blank["by_sheet"]["Sales"]["cells"]["C9"] = _cell(
        "", "", "", cell_type="EMPTY", look=_look(borders=((50, 0),) * 4, CharPosture="ITALIC", CharHeight=30.0, IsTextWrapped=True)
    )
    assert calc_differences(before, blank, None) != []

    open_1 = copy.deepcopy(before)
    open_1["by_sheet"]["Sales"]["cells"]["B2"] = _cell("8", 8.0, "8")
    saved_1 = copy.deepcopy(open_1)
    assert calc_save_differences([before, open_1], before, saved_1) == []
    assert calc_save_differences([before, open_1], before, before) != []
    lost = copy.deepcopy(saved_1)
    lost["by_sheet"]["Sales"]["cells"]["A1"]["shown"] = "Gone"
    lost["by_sheet"]["Sales"]["cells"]["A1"]["formula"] = "Gone"
    lost["by_sheet"]["Sales"]["cells"]["A1"]["data"] = "Gone"
    assert calc_save_differences([before, open_1], before, lost) != []

    wrong_value = copy.deepcopy(open_1)
    wrong_value["by_sheet"]["Sales"]["cells"]["B2"] = _cell("999", 999.0, "999")
    assert calc_save_differences([before, open_1], before, wrong_value) != []

    comment_open = copy.deepcopy(before)
    comment_open["by_sheet"]["Sales"]["comments"].append({"cell": "B2", "author": "A", "text": "new"})
    comment_saved = copy.deepcopy(before)
    comment_saved["by_sheet"]["Sales"]["comments"] = [{"cell": "Z9", "author": "", "text": "garbage"}]
    assert calc_save_differences([before, comment_open], before, comment_saved) != []

    renamed_open = copy.deepcopy(before)
    renamed_open["by_sheet"]["CostsX"] = renamed_open["by_sheet"].pop("Sales")
    renamed_open["sheets"][0]["name"] = "CostsX"
    renamed_saved = copy.deepcopy(renamed_open)
    renamed_saved["by_sheet"]["CostsX"]["cells"] = {}
    renamed_saved["by_sheet"]["CostsX"]["comments"] = []
    assert calc_save_differences([before, renamed_open], before, renamed_saved) != []

    bold_open = copy.deepcopy(before)
    bold_open["by_sheet"]["Sales"]["cells"]["A1"]["look"]["CharWeight"] = 150.0
    bold_saved = copy.deepcopy(before)
    bold_saved["by_sheet"]["Sales"]["cells"]["A1"]["look"]["CharWeight"] = 50.0
    assert calc_save_differences([before, bold_open], before, bold_saved) != []

    new_open = copy.deepcopy(before)
    new_open["by_sheet"]["Sales"]["cells"]["A6"] = _cell(
        "007", "007", "007", cell_type="TEXT", look=_look(CharWeight=150.0, number_format="@")
    )
    new_saved = copy.deepcopy(new_open)
    new_saved["by_sheet"]["Sales"]["cells"]["A6"] = _cell("007", "007", "7", cell_type="TEXT")
    assert calc_save_differences([before, new_open], before, new_saved) != []

    xlsx_saved = copy.deepcopy(before)
    xlsx_saved["by_sheet"]["Sales"]["charts"] = [{"name": "Object 1", "ranges": [("Sales", 0, 0, 1, 1)]}]
    insert_open = copy.deepcopy(before)
    insert_open["by_sheet"]["Sales"]["charts"] = [{"name": "Chart_0", "ranges": [("Sales", 0, 1, 1, 2)]}]
    insert_saved = copy.deepcopy(xlsx_saved)
    insert_saved["by_sheet"]["Sales"]["charts"] = [{"name": "Object 1", "ranges": [("Sales", 0, 1, 1, 2)]}]
    assert calc_save_differences([before, insert_open], xlsx_saved, insert_saved) == []
    stale_saved = copy.deepcopy(xlsx_saved)
    assert calc_save_differences([before, insert_open], xlsx_saved, stale_saved) != []

    # .xlsx reload adds a built-in print-area name that tracks the sheet print area.
    print_open_0 = copy.deepcopy(before)
    print_open_0["by_sheet"]["Sales"]["print_areas"] = [("Sales", 0, 0, 3, 3)]
    print_open_1 = copy.deepcopy(print_open_0)
    print_open_1["by_sheet"]["Sales"]["print_areas"] = [("Sales", 0, 1, 3, 4)]
    print_saved_0 = copy.deepcopy(print_open_0)
    print_saved_0["names"].append({
        "scope": "Sales",
        "name": "_xlnm.Print_Area",
        "content": "$Sales.$A$1:$D$4",
        "base": ("Sales", 0, 0),
    })
    print_saved_1 = copy.deepcopy(print_open_1)
    print_saved_1["names"].append({
        "scope": "Sales",
        "name": "_xlnm.Print_Area",
        "content": "$Sales.$A$2:$D$5",
        "base": ("Sales", 0, 0),
    })
    assert calc_save_differences([print_open_0, print_open_1], print_saved_0, print_saved_1) == []
    builtin_saved_0 = copy.deepcopy(print_saved_0)
    builtin_saved_0["names"][-1]["name"] = "Excel_BuiltIn_Print_Area"
    builtin_saved_1 = copy.deepcopy(print_saved_1)
    builtin_saved_1["names"][-1]["name"] = "Excel_BuiltIn_Print_Area"
    assert calc_save_differences([print_open_0, print_open_1], builtin_saved_0, builtin_saved_1) == []
    lost_print = copy.deepcopy(print_saved_1)
    lost_print["by_sheet"]["Sales"]["print_areas"] = [("Sales", 0, 0, 3, 3)]
    assert calc_save_differences([print_open_0, print_open_1], print_saved_0, lost_print) != []

    # Deleting column E shrinks a print area that starts on E and a conditional range that ends on E.
    ranged = copy.deepcopy(before)
    ranged["by_sheet"]["Sales"]["print_areas"] = [("Sales", 4, 0, 6, 3)]
    ranged["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["C8:E9"], "rules": []}]
    shifted = copy.deepcopy(ranged)
    shifted["by_sheet"]["Sales"]["print_areas"] = [("Sales", 4, 0, 5, 3)]
    shifted["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["C8:D9"], "rules": []}]
    shifted["by_sheet"]["Sales"]["used"] = "<shifted>"
    assert calc_differences(ranged, shifted, Allowed(delete_col=("Sales", 4))) == []

    # A text Q1 looks like a cell reference; a row insert must leave it unchanged.
    q1 = copy.deepcopy(before)
    q1["by_sheet"]["Sales"]["cells"]["I3"] = _cell("Q1", "Q1", "Q1", cell_type="TEXT")
    q1_after = copy.deepcopy(q1)
    q1_after["by_sheet"]["Sales"]["cells"]["I4"] = q1_after["by_sheet"]["Sales"]["cells"].pop("I3")
    q1_after["by_sheet"]["Sales"]["hidden_rows"] = [10]
    q1_after["by_sheet"]["Sales"]["row_heights"] = [(0, None), (2, None)]
    q1_after["by_sheet"]["Sales"]["used"] = "<shifted>"
    assert calc_differences(q1, q1_after, Allowed(insert_row=("Sales", 2), formula_results=True)) == []

    def _sort_sheet(extra: dict[str, Any]) -> dict[str, Any]:
        cells = {
            "A1": _cell("Item", "Item", "Item", cell_type="TEXT"),
            "B1": _cell("Qty", "Qty", "Qty", cell_type="TEXT"),
            "C1": _cell("Code", "Code", "Code", cell_type="TEXT"),
            "D1": _cell("Total", "Total", "Total", cell_type="TEXT"),
            "A2": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
            "B2": _cell("3", 3.0, "3"),
            "A3": _cell("Pears", "Pears", "Pears", cell_type="TEXT"),
            "B3": _cell("5", 5.0, "5"),
            "A4": _cell("Plums", "Plums", "Plums", cell_type="TEXT"),
            "B4": _cell("2", 2.0, "2"),
        }
        cells.update(extra)
        sheet = _sheet()
        sheet["used"] = "A1:D4"
        sheet["cells"] = cells
        sheet["comments"] = [{"cell": "A2", "author": "A", "text": "Check apples"}]
        sheet["charts"] = []
        return {
            "sheets": [{"name": "Sales", "visible": True, "protected": False}],
            "names": [],
            "databases": [{"name": "SalesData", "area": ("Sales", 0, 0, 3, 3)}],
            "by_sheet": {"Sales": sheet},
        }

    # Text Q1 in the sort range must still count as landed after the rows move.
    q1_before = _sort_sheet({
        "C2": _cell("Q1", "Q1", "Q1", cell_type="TEXT"),
        "C3": _cell("Q2", "Q2", "Q2", cell_type="TEXT"),
        "C4": _cell("Q3", "Q3", "Q3", cell_type="TEXT"),
        "D2": _cell("4.5", 4.5, "4.5"),
        "D3": _cell("10", 10.0, "10"),
        "D4": _cell("6", 6.0, "6"),
    })
    q1_sorted = copy.deepcopy(q1_before)
    q1_sorted["by_sheet"]["Sales"]["cells"].update({
        "A2": _cell("Plums", "Plums", "Plums", cell_type="TEXT"),
        "B2": _cell("2", 2.0, "2"),
        "C2": _cell("Q3", "Q3", "Q3", cell_type="TEXT"),
        "D2": _cell("6", 6.0, "6"),
        "A3": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
        "B3": _cell("3", 3.0, "3"),
        "C3": _cell("Q1", "Q1", "Q1", cell_type="TEXT"),
        "D3": _cell("4.5", 4.5, "4.5"),
        "A4": _cell("Pears", "Pears", "Pears", cell_type="TEXT"),
        "B4": _cell("5", 5.0, "5"),
        "C4": _cell("Q2", "Q2", "Q2", cell_type="TEXT"),
        "D4": _cell("10", 10.0, "10"),
    })
    q1_sorted["by_sheet"]["Sales"]["comments"] = [{"cell": "A3", "author": "A", "text": "Check apples"}]
    q1_call = SORT_RANGE.make(q1_before, random.Random(7))
    assert q1_call is not None
    assert q1_call.landed(q1_before, q1_sorted)

    # LibreOffice keeps $E$1 when it sorts, so the landed check must keep that absolute row.
    abs_before = _sort_sheet({
        "C2": _cell("1.5", 1.5, "1.5"),
        "C3": _cell("2", 2.0, "2"),
        "C4": _cell("3", 3.0, "3"),
        "D2": _cell("=B2*$E$1", 6.0, "6", cell_type="FORMULA"),
        "D3": _cell("=B3*$E$1", 10.0, "10", cell_type="FORMULA"),
        "D4": _cell("=B4*$E$1", 4.0, "4", cell_type="FORMULA"),
        "E1": _cell("2", 2.0, "2"),
    })
    abs_sorted = copy.deepcopy(abs_before)
    abs_sorted["by_sheet"]["Sales"]["cells"].update({
        "A2": _cell("Plums", "Plums", "Plums", cell_type="TEXT"),
        "B2": _cell("2", 2.0, "2"),
        "C2": _cell("3", 3.0, "3"),
        "D2": _cell("=B2*$E$1", 4.0, "4", cell_type="FORMULA"),
        "A3": _cell("Apples", "Apples", "Apples", cell_type="TEXT"),
        "B3": _cell("3", 3.0, "3"),
        "C3": _cell("1.5", 1.5, "1.5"),
        "D3": _cell("=B3*$E$1", 6.0, "6", cell_type="FORMULA"),
        "A4": _cell("Pears", "Pears", "Pears", cell_type="TEXT"),
        "B4": _cell("5", 5.0, "5"),
        "C4": _cell("2", 2.0, "2"),
        "D4": _cell("=B4*$E$1", 10.0, "10", cell_type="FORMULA"),
    })
    abs_sorted["by_sheet"]["Sales"]["comments"] = [{"cell": "A3", "author": "A", "text": "Check apples"}]
    abs_call = SORT_RANGE.make(abs_before, random.Random(7))
    assert abs_call is not None
    assert abs_call.landed(abs_before, abs_sorted)

    # A second merge must stay inside the used area; H7:I7 is one row below A1:I6.
    merge_view = copy.deepcopy(before)
    merge_view["by_sheet"]["Sales"]["used"] = "A1:I6"
    merge_view["by_sheet"]["Sales"]["merges"] = ["H6:I6"]
    assert MERGE_CELLS.make(merge_view, random.Random(7)) is None

    # Replace includes a unique text whose row is filtered.
    replace_view = copy.deepcopy(before)
    replace_view["by_sheet"]["Sales"]["cells"]["A1"] = _cell("West", "West", "West", cell_type="TEXT")
    replace_view["by_sheet"]["Sales"]["filtered_rows"] = [0]
    replace_call = REPLACE_TEXT.make(replace_view, random.Random(0))
    assert replace_call is not None
    assert replace_call.allowed.content == {("Sales", "A1")}

    # A database range that lies entirely in the deleted column is dropped.
    db = copy.deepcopy(before)
    db["databases"] = [{"name": "OnlyE", "area": ("Sales", 4, 9, 4, 11)}]
    db_after = copy.deepcopy(db)
    db_after["databases"] = []
    db_after["by_sheet"]["Sales"]["used"] = "<shifted>"
    assert calc_differences(db, db_after, Allowed(delete_col=("Sales", 4))) == []

    def _three_sheets(snap: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(snap)
        for name in ("Costs", "Summary"):
            out["sheets"].append({"name": name, "visible": True, "protected": False})
            out["by_sheet"][name] = _sheet()
        return out

    def _with_formula(snap: dict[str, Any], formula: str) -> dict[str, Any]:
        out = copy.deepcopy(snap)
        out["by_sheet"]["Sales"]["cells"]["C1"] = _cell(formula, 1.0, "1", cell_type="FORMULA")
        return out

    # Save comparison keys sheets by name, so a lost sheet move must show in sheet_order.
    order_before = _three_sheets(before)
    moved = copy.deepcopy(order_before)
    moved["sheets"] = [moved["sheets"][-1], *moved["sheets"][:-1]]
    assert calc_save_differences([order_before, moved], order_before, moved) == []
    assert calc_save_differences([order_before, moved], order_before, order_before) != []

    # Named-range base is kept for .ods and omitted only when the saved copy has none.
    base_saved = copy.deepcopy(before)
    base_saved["names"][0]["base"] = ("Sales", 5, 5)
    assert calc_save_differences([before, before], before, base_saved) != []
    xlsx_saved_0 = copy.deepcopy(before)
    del xlsx_saved_0["names"][0]["base"]
    xlsx_open_1 = copy.deepcopy(before)
    xlsx_open_1["names"].append(
        {"scope": "global", "name": "New", "content": "$Sales.$A$1", "base": ("Sales", 0, 0)}
    )
    xlsx_saved_1 = copy.deepcopy(xlsx_saved_0)
    xlsx_saved_1["names"].append({"scope": "global", "name": "New", "content": "$Sales.$A$1"})
    assert calc_save_differences([before, xlsx_open_1], xlsx_saved_0, xlsx_saved_1) == []

    create_call = SHEET_CREATE.make(before, random.Random(7))
    assert create_call is not None
    created_name = str(create_call.args["sheet"])
    created = copy.deepcopy(before)
    created["sheets"].append({"name": created_name, "visible": True, "protected": False})
    created["by_sheet"][created_name] = {**_sheet(), "cells": {}}
    assert create_call.landed(before, created)
    created["by_sheet"][created_name]["cells"]["A1"] = _cell("x", "x", "x", cell_type="TEXT")
    assert not create_call.landed(before, created)

    filter_view = copy.deepcopy(before)
    filter_view["by_sheet"]["Sales"]["cells"]["F3"] = _cell("Region", "Region", "Region", cell_type="TEXT")
    filter_view["by_sheet"]["Sales"]["hidden_rows"] = [4, 9]
    filter_view["by_sheet"]["Sales"]["filtered_rows"] = [4]
    apply_call = APPLY_FILTER.make(filter_view, random.Random(7))
    clear_call = CLEAR_FILTER.make(filter_view, random.Random(7))
    assert apply_call is not None and clear_call is not None
    apply_after = copy.deepcopy(filter_view)
    apply_after["by_sheet"]["Sales"]["hidden_rows"] = [3, 5, 9]
    apply_after["by_sheet"]["Sales"]["filtered_rows"] = [3, 5]
    apply_after["by_sheet"]["Sales"]["filter"] = {"fields": [{"value": "West"}]}
    assert calc_differences(filter_view, apply_after, apply_call.allowed) == []
    apply_after["by_sheet"]["Sales"]["hidden_rows"] = [3, 5]
    assert calc_differences(filter_view, apply_after, apply_call.allowed) != []
    clear_after = copy.deepcopy(filter_view)
    clear_after["by_sheet"]["Sales"]["hidden_rows"] = [9]
    clear_after["by_sheet"]["Sales"]["filtered_rows"] = []
    clear_after["by_sheet"]["Sales"]["filter"] = None
    assert calc_differences(filter_view, clear_after, clear_call.allowed) == []
    clear_after["by_sheet"]["Sales"]["hidden_rows"] = []
    assert calc_differences(filter_view, clear_after, clear_call.allowed) != []

    copy_before = _three_sheets(before)
    copy_before["by_sheet"]["Summary"]["cells"] = {}
    copy_call = COPY_BLOCK.make(copy_before, random.Random(7))
    assert copy_call is not None
    copy_ok = copy.deepcopy(copy_before)
    copy_ok["by_sheet"]["Summary"]["conditional"] = [{"ranges": ["B5"], "rules": []}]
    assert calc_differences(copy_before, copy_ok, copy_call.allowed) == []
    copy_bad = copy.deepcopy(copy_before)
    copy_bad["by_sheet"]["Summary"]["conditional"] = [{"ranges": ["A1"], "rules": []}]
    assert calc_differences(copy_before, copy_bad, copy_call.allowed) != []

    merge_view = copy.deepcopy(before)
    merge_view["by_sheet"]["Sales"]["used"] = "A1:I6"
    merge_call = MERGE_CELLS.make(merge_view, random.Random(7))
    assert merge_call is not None
    merge_after = copy.deepcopy(merge_view)
    merge_after["by_sheet"]["Sales"]["merges"] = ["H6:I6"]
    assert merge_call.landed(merge_view, merge_after)
    merge_after["by_sheet"]["Sales"]["cells"]["H6"] = _cell("x", "x", "x", cell_type="TEXT")
    assert not merge_call.landed(merge_view, merge_after)

    assert len(_unexpected_known_lines([Failure("undo", "sheet_delete", "undo list is empty after edit")])) == 1
    assert not _unexpected_known_lines(
        [Failure("undo", "sheet_delete", "by_sheet.Summary.pivots: length 1 -> 0 ([None] -> [])")]
    )

    rename_before = _with_formula(_three_sheets(before), '=Costs.B2&"Costs.B2"&OtherCosts.B2&ÜCosts.B2')
    renamed = _rename_sheet_in_snap(rename_before, "Costs", "CostsX")
    assert renamed["by_sheet"]["Sales"]["cells"]["C1"]["formula"] == '=CostsX.B2&"Costs.B2"&OtherCosts.B2&ÜCosts.B2'

    dollar_open = _with_formula(before, "=Sales.A1")
    dollar_saved = _with_formula(before, "=$Sales.A1")
    dollar_open_1 = copy.deepcopy(dollar_open)
    dollar_saved_1 = copy.deepcopy(dollar_saved)
    c2 = _cell('=$Sales.A1&"Sales.A1"&ERROR.TYPE(A1)', 1.0, "1", cell_type="FORMULA")
    dollar_open_1["by_sheet"]["Sales"]["cells"]["C2"] = c2
    dollar_saved_1["by_sheet"]["Sales"]["cells"]["C2"] = copy.deepcopy(c2)
    assert calc_save_differences([dollar_open, dollar_open_1], dollar_saved, dollar_saved_1, ".xlsx") == []

    broken_open = _with_formula(before, '=IFERROR(A1;"#REF!")')
    broken_open_1 = _with_formula(before, '=IFERROR(B1;"#REF!")')
    broken_saved = copy.deepcopy(broken_open)
    assert calc_save_differences([broken_open, broken_open_1], broken_saved, broken_saved) != []

    # New Calc allowances: insert_col width inheritance, delete_row #REF!, name_renamed, sheet flags, widths/heights.
    ic_before = copy.deepcopy(before)
    ic_after = copy.deepcopy(before)
    ic_after["by_sheet"]["Sales"]["cells"] = {
        "B1": ic_before["by_sheet"]["Sales"]["cells"]["A1"],
        "C2": ic_before["by_sheet"]["Sales"]["cells"]["B2"],
    }
    ic_after["by_sheet"]["Sales"]["comments"] = [{"cell": "B1", "author": "A", "text": "n"}]
    ic_after["by_sheet"]["Sales"]["charts"] = [{"name": "Chart_0", "ranges": [("Sales", 1, 0, 2, 1)]}]
    ic_after["by_sheet"]["Sales"]["col_widths"] = [(0, 4000), (1, 4000)]
    ic_after["names"][0]["content"] = "$Sales.$C$2"
    assert calc_differences(ic_before, ic_after, Allowed(insert_col=("Sales", 0))) == []

    dr_before = _with_formula(before, "=B2+1")
    dr_after = copy.deepcopy(dr_before)
    del dr_after["by_sheet"]["Sales"]["cells"]["B2"]
    dr_after["by_sheet"]["Sales"]["cells"]["C1"] = _cell("=B#REF!+1", 0.0, "#REF!", cell_type="FORMULA")
    dr_after["by_sheet"]["Sales"]["cells"]["C1"]["error"] = 524
    dr_after["by_sheet"]["Sales"]["hidden_rows"] = [8]
    dr_after["by_sheet"]["Sales"]["charts"] = [{"name": "Chart_0", "ranges": [("Sales", 0, 0, 1, 0)]}]
    dr_after["names"][0]["content"] = "$Sales.$B$#REF!"
    assert calc_differences(dr_before, dr_after, Allowed(delete_row=("Sales", 1), formula_results=True)) == []

    nr_before = _with_formula(before, '=SUM(QtyBlock)&"QtyBlock"')
    nr_after = copy.deepcopy(nr_before)
    nr_after["names"][0]["name"] = "QtyBlock2"
    nr_after["by_sheet"]["Sales"]["cells"]["C1"]["formula"] = '=SUM(QtyBlock2)&"QtyBlock"'
    assert calc_differences(nr_before, nr_after, Allowed(name_renamed=("global", "QtyBlock", "QtyBlock2"))) == []
    nr_stale = copy.deepcopy(nr_after)
    nr_stale["by_sheet"]["Sales"]["cells"]["C1"]["formula"] = '=SUM(QtyBlock)&"QtyBlock"'
    assert calc_differences(nr_before, nr_stale, Allowed(name_renamed=("global", "QtyBlock", "QtyBlock2"))) != []

    flag_after = copy.deepcopy(before)
    flag_after["sheets"][0]["visible"] = False
    assert calc_differences(before, flag_after, Allowed(sheet_visible=frozenset({"Sales"}))) == []
    assert calc_differences(before, flag_after, Allowed(sheet_protected=frozenset({"Sales"}))) != []

    # Every extra Calc action returns None on an empty workbook.
    empty_wb: CalcSnap = {"active_sheet": None, "sheets": [], "names": [], "databases": [], "by_sheet": {}}
    rng_empty = random.Random(0)
    for action in CALC_EXTRA_ACTIONS:
        assert action.make(empty_wb, rng_empty) is None, f"{action.name} should return None on empty workbook"


@native_test(timeout=120)
def test_calc_theme_color_left_behind_fault_uno(ctx: Any) -> None:
    """Writing CharColor on a themed Calc cell without clearing CharComplexColor is caught open and in .xlsx."""
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        _rebuild(ctx, doc)
        base_open = calc_snapshot(doc)
        base_saved = CALC_APP.save_snapshots(ctx, doc)
        assert base_saved[".xlsx"].get("file_problems") == []

        call = SET_THEMED_FONT_COLOR.make(base_open, edit_rng(_SEED, SET_THEMED_FONT_COLOR.name))
        assert call is not None
        addr = str(call.args["range"][0]).split(".", 1)[-1]
        rgb = 0xCC3300

        def _clean_exec(target_doc: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            clean_calc_char_color_clears_theme(target_doc, addr, rgb)
            return {"status": "ok"}

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=_clean_exec):
            clean_failures = check_edits(
                ctx,
                doc,
                CALC_APP,
                [SET_THEMED_FONT_COLOR],
                seed=_SEED,
                initial_snapshot=base_open,
                initial_saved=base_saved,
            )
        assert clean_failures == [], clean_failures

        _rebuild(ctx, doc)

        def _fault_exec(target_doc: Any, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            fault_calc_char_color_leaves_theme(target_doc, addr, rgb)
            return {"status": "ok"}

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=_fault_exec):
            fault_failures = check_edits(
                ctx,
                doc,
                CALC_APP,
                [SET_THEMED_FONT_COLOR],
                seed=_SEED,
                initial_snapshot=base_open,
                initial_saved=base_saved,
            )
        caught = {f.check for f in fault_failures}
        assert "landed" in caught and "save" in caught, fault_failures
