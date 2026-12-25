# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Calc edit checks, starter actions, and planted faults."""

from __future__ import annotations

import copy
import random
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import (
    CALC_ACTIONS,
    CALC_APP,
    Allowed,
    build_basic_document,
    calc_differences,
    calc_save_differences,
    calc_snapshot,
)
from tests.edit_checks.calc_faults import PLANTED_FAULTS, run_with_fault
from tests.edit_checks.core import CheckName, Failure, check_edits
from tests.edit_checks.test_edit_checks_uno import classify_known_failures
from tests.testing_utils import reset_native_doc

# Known product failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("write_text_007", "undo"): "write_range of '007 leaves text format '@' on the cell after undo",
    ("apply_filter", "undo"): "sheet_apply_filter undo leaves the new criteria and hidden rows in place",
    ("clear_filter", "undo"): "sheet_clear_filter undo does not restore the previous filter",
    ("sheet_create", "undo"): "sheet_create undo leaves the new sheet in the workbook",
    ("sheet_copy", "undo"): "sheet_copy records two undo steps ('Rename Sheet', 'Copy Sheet')",
    ("sheet_move", "save"): "sheet_move changes named-range base sheets in the open workbook but the .xlsx reload keeps the unedited names",
    ("sheet_move", "undo"): "sheet_move undo does not restore sheet order",
    ("sheet_delete", "undo"): "sheet_delete undo restores the sheet without its pivot table",
}

_SEED = 7
_BASELINE_CACHE: dict[int, tuple[dict[str, Any], dict[str, list[str]]]] = {}


def _rebuild(ctx: Any, doc: Any) -> None:
    reset_native_doc(doc, "calc", ctx)
    build_basic_document(ctx, doc)


@native_test(timeout=240)
def test_calc_starter_actions_uno(ctx: Any) -> None:
    """Each starter Calc action runs once on the basic workbook and passes or stands in KNOWN_FAILURES."""
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        _rebuild(ctx, doc)
        base_open = calc_snapshot(doc)
        base_saved = CALC_APP.save_snapshots(ctx, doc)
        all_failures: list[Failure] = []
        ran_names: list[str] = []
        by_action: dict[str, list[str]] = {}
        needs_rebuild = False

        for action in CALC_ACTIONS:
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

    action_problems = classify_known_failures(ran_names, all_failures, KNOWN_FAILURES)
    assert not action_problems, "edit-check action failures:\n" + "\n\n".join(action_problems)


@native_test(timeout=240)
def test_calc_planted_faults_uno(ctx: Any) -> None:
    """Each planted Calc fault is caught by its expected check, and its base action passes without the fault."""
    with TestingFactory.native_doc(ctx, doc_type="calc") as doc:
        cached = _BASELINE_CACHE.get(id(ctx))
        if cached is None:
            _rebuild(ctx, doc)
            base_saved = CALC_APP.save_snapshots(ctx, doc)
            clean_problems_by_action: dict[str, list[str]] = {}
            needs_rebuild = False
            for action in CALC_ACTIONS:
                if needs_rebuild:
                    _rebuild(ctx, doc)
                else:
                    doc.getUndoManager().clear()
                act_failures = check_edits(ctx, doc, CALC_APP, [action], seed=_SEED, initial_saved=base_saved)
                clean_problems_by_action[action.name] = classify_known_failures(
                    [action.name], act_failures, KNOWN_FAILURES
                )
                needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)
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
        "look_blocks": [{"ranges": ["A1:B2"], "look": _look()}],
        "merges": [],
        "col_widths": [(0, 4000)],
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
        "charts": [{"name": "Chart_0", "ranges": [(0, 0, 0, 1, 1)]}],
        "pivots": [],
    }


def _snap() -> dict[str, Any]:
    return {
        "sheets": [{"name": "Sales", "visible": True, "protected": False}],
        "names": [{"scope": "global", "name": "QtyBlock", "content": "$Sales.$B$2", "base": (0, 0, 0)}],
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
