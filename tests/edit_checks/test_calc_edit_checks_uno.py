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
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import (
    CALC_ACTIONS,
    CALC_APP,
    INSERT_ROW,
    SORT_RANGE,
    Allowed,
    CalcSnap,
    build_basic_document,
    calc_differences,
    calc_save_differences,
    calc_snapshot,
)
from tests.edit_checks.calc_faults import PLANTED_FAULTS
from tests.edit_checks.faults import run_with_fault
from tests.edit_checks.core import Action, CheckName, Failure, check_edits
from tests.edit_checks.test_edit_checks_uno import classify_known_failures
from tests.testing_utils import reset_native_doc

# Known product failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("write_text_007", "undo"): "write_range of '007 leaves text format '@' on the cell after undo",
    ("sheet_copy", "neighbours"): "sheet_copy shifts relative sheet refs, so Costs.C1 =Sales.E1 becomes =Summary.E1",
    ("sheet_copy", "undo"): "sheet_copy records two undo steps ('Rename Sheet', 'Copy Sheet')",
    ("sheet_delete", "undo"): "sheet_delete undo restores the sheet without its pivot table",
}

_SEED = 7
_BASELINE_CACHE: dict[int, tuple[dict[str, Any], dict[str, list[str]]]] = {}


@dataclass(frozen=True)
class _BaselineResult:
    base_saved: dict[str, Any]
    by_action: dict[str, list[str]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


def _rebuild(ctx: Any, doc: Any) -> None:
    reset_native_doc(doc, "calc", ctx)
    build_basic_document(ctx, doc)


def _ensure_baseline(
    ctx: Any, doc: Any, actions: Sequence[Action[CalcSnap, Allowed]]
) -> _BaselineResult:
    """Run *actions* once per UNO context, caching save snapshots and per-action results."""
    _rebuild(ctx, doc)
    base_open = calc_snapshot(doc)
    base_saved = CALC_APP.save_snapshots(ctx, doc)
    all_failures: list[Failure] = []
    ran_names: list[str] = []
    by_action: dict[str, list[str]] = {}
    needs_rebuild = False

    for action in actions:
        if needs_rebuild:
            _rebuild(ctx, doc)
        else:
            doc.getUndoManager().clear()
        assert action.make(base_open, random.Random(_SEED)) is not None, (
            f"{action.name}.make() returned None on the basic document"
        )
        ran_names.append(action.name)
        act_failures = check_edits(ctx, doc, CALC_APP, [action], seed=_SEED, initial_saved=base_saved)
        all_failures.extend(act_failures)
        by_action[action.name] = classify_known_failures([action.name], act_failures, KNOWN_FAILURES)
        needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)

    _BASELINE_CACHE[id(ctx)] = (base_saved, by_action)
    return _BaselineResult(
        base_saved=base_saved,
        by_action=by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


@native_test(timeout=240)
def test_calc_starter_actions_uno(ctx: Any) -> None:
    """Each starter Calc action runs once on the basic workbook and passes or stands in KNOWN_FAILURES."""
    # Visible documents: Calc undo for sheet insert/move and filter returns at once with no view
    # (sc/source/ui/undo/undotab.cxx:161-165 ScUndoInsertTab::Undo, 596-600 ScUndoMoveTab::DoChange;
    # sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        baseline = _ensure_baseline(ctx, doc, CALC_ACTIONS)

    action_problems = classify_known_failures(baseline.ran_names, baseline.all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)
    # The known table matches on action and check only, so pin the sheet_copy neighbour lines.
    copy_neighbours = [
        failure
        for failure in baseline.all_failures
        if failure.action == "sheet_copy" and failure.check == "neighbours"
    ]
    assert copy_neighbours, "sheet_copy neighbours failure missing"
    for failure in copy_neighbours:
        for line in failure.details.splitlines():
            assert line.startswith("by_sheet.CostsCopy.cells.C1.") or line.startswith(
                "by_sheet.CostsCopy.cells.D1."
            ), line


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
def test_calc_snapshot_stable_uno(ctx: Any) -> None:
    """Two snapshots of the unedited basic workbook compare equal."""
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        _rebuild(ctx, doc)
        first = calc_snapshot(doc)
        second = calc_snapshot(doc)
    assert CALC_APP.differences(first, second, None) == []
    assert first["sheets"][0]["name"] == "Sales"
    assert "QtyBlock" in {item["name"] for item in first["names"]}
    assert first["by_sheet"]["Sales"]["charts"]
    assert first["by_sheet"]["Summary"]["pivots"]
    assert first["by_sheet"]["Sales"]["validation"] == [
        {"cell": "A2", "type": "LIST", "formula1": '"Apples";"Pears";"Plums"', "operator": "NONE"}
    ]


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

    # Deleting column E shrinks a print area that starts on E and a conditional range that ends on E.
    ranged = copy.deepcopy(before)
    ranged["by_sheet"]["Sales"]["print_areas"] = [("Sales", 4, 0, 6, 3)]
    ranged["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["C8:E9"], "rules": []}]
    shifted = copy.deepcopy(ranged)
    shifted["by_sheet"]["Sales"]["print_areas"] = [("Sales", 4, 0, 5, 3)]
    shifted["by_sheet"]["Sales"]["conditional"] = [{"ranges": ["C8:D9"], "rules": []}]
    shifted["by_sheet"]["Sales"]["used"] = "<shifted>"
    assert calc_differences(ranged, shifted, Allowed(delete_col=("Sales", 4))) == []
