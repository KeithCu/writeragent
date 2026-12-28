# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Nightly chains and planted faults for random-target Calc edits."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.calc import CALC_APP, calc_snapshot
from tests.edit_checks.calc_random import CALC_RANDOM_ACTIONS, REPLACE, SHEET_COPY
from tests.edit_checks.calc_workbooks import open_workbook
from tests.edit_checks.core import Action, PlantedFault, check_edits, edit_rng, run_with_fault

_BY_NAME = {action.name: action for action in CALC_RANDOM_ACTIONS}
# Three edits for each workbook that always draw with the chain seed and are not known Undo failures.
_CHAIN_EDITS: dict[str, tuple[str, str, str]] = {
    "budget": ("random_sort", "random_sheet_copy", "random_clear"),
    "ledger": ("random_clear_filter", "random_sort", "random_sheet_copy"),
    "mixed": ("random_sheet_copy", "random_clear", "random_rename_name"),
}
_CHAIN_SEED = 11


def _chain(ctx: Any, workbook: str) -> None:
    actions = [_BY_NAME[name] for name in _CHAIN_EDITS[workbook]]
    skipped: list[str] = []
    with open_workbook(ctx, workbook) as (doc, _reset):
        failures = check_edits(ctx, doc, CALC_APP, actions, seed=_CHAIN_SEED, skipped=skipped)
    assert skipped == [], skipped
    assert failures == [], failures


@native_test
def test_budget_random_chain_of_three_uno(ctx: Any) -> None:
    _chain(ctx, "budget")


@native_test
def test_ledger_random_chain_of_three_uno(ctx: Any) -> None:
    _chain(ctx, "ledger")


@native_test
def test_mixed_random_chain_of_three_uno(ctx: Any) -> None:
    _chain(ctx, "mixed")


def _seed_for(action: Action[Any, Any], view: Any, wanted: dict[str, Any]) -> int:
    for seed in range(400):
        call = action.make(view, edit_rng(seed, action.name))
        if call is not None and all(call.args.get(key) == value for key, value in wanted.items()):
            return seed
    raise AssertionError(f"no seed made {action.name} with {wanted}")


def _fault_copied_formulas_keep_old_sheet(doc: Any) -> None:
    sheets = doc.getSheets()
    if not sheets.hasByName("BudgetCopy"):
        return
    copy = sheets.getByName("BudgetCopy")
    # Point a copied total back at the source sheet, the fault a copy must not leave behind.
    copy.getCellByPosition(5, 2).setFormula("=$Budget.B3")


def _fault_replace_changes_formula(doc: Any) -> None:
    budget = doc.getSheets().getByName("Budget")
    budget.getCellByPosition(5, 2).setFormula("=SUM(B3:E3)+1")


@native_test
def test_copied_sheet_formulas_still_reading_old_sheet_are_caught_uno(ctx: Any) -> None:
    with open_workbook(ctx, "budget") as (doc, _reset):
        view = calc_snapshot(doc)
        seed = _seed_for(SHEET_COPY, view, {"source": "Budget", "new_name": "BudgetCopy"})
        fault = PlantedFault(
            name="copied sheet formulas still read the old sheet",
            caught_by=frozenset({"neighbours"}),
            action=SHEET_COPY,
            apply=_fault_copied_formulas_keep_old_sheet,
        )
        clean = check_edits(ctx, doc, CALC_APP, [SHEET_COPY], seed=seed)
        assert clean == [], clean
        failures = run_with_fault(ctx, doc, CALC_APP, fault, seed=seed)
    caught = {item.check for item in failures}
    assert caught & fault.caught_by, failures
    assert any("BudgetCopy" in item.details for item in failures), failures


@native_test
def test_replace_that_changes_a_formula_is_caught_uno(ctx: Any) -> None:
    with open_workbook(ctx, "budget") as (doc, _reset):
        view = calc_snapshot(doc)
        seed = _seed_for(REPLACE, view, {"search": "Books", "sheet": "Budget"})
        clean = check_edits(ctx, doc, CALC_APP, [REPLACE], seed=seed)
        assert clean == [], clean
        fault = PlantedFault(
            name="replace changes a formula",
            caught_by=frozenset({"neighbours"}),
            action=REPLACE,
            apply=_fault_replace_changes_formula,
        )
        failures = run_with_fault(ctx, doc, CALC_APP, fault, seed=seed)
    caught = {item.check for item in failures}
    assert caught & fault.caught_by, failures
    assert any("Budget.cells.F3" in item.details for item in failures), failures
