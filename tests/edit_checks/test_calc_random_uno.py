# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Nightly chains and planted faults for random-target Calc edits."""

from __future__ import annotations

import random
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.calc import CALC_APP, Allowed, calc_snapshot
from tests.edit_checks.calc_random import CALC_RANDOM_ACTIONS
from tests.edit_checks.calc_workbooks import open_workbook
from tests.edit_checks.core import Action, Call, PlantedFault, check_edits, run_with_fault

_CHAIN_SEED = 11
_CHAIN_LEN = 3


def _chain(ctx: Any, workbook: str) -> None:
    rng = random.Random(_CHAIN_SEED)
    actions = [rng.choice(CALC_RANDOM_ACTIONS) for _ in range(_CHAIN_LEN)]
    with open_workbook(ctx, workbook) as (doc, _reset):
        failures = check_edits(ctx, doc, CALC_APP, actions, seed=_CHAIN_SEED)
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


def _copy_budget(view: Any, _rng: Any) -> Call[Any, Any] | None:
    if "Budget" not in view["by_sheet"] or any(item["name"] == "BudgetCopy" for item in view["sheets"]):
        return None

    def landed(_before: Any, after: Any) -> bool:
        return "BudgetCopy" in {item["name"] for item in after["sheets"]}

    return Call(
        args={"source": "Budget", "new_name": "BudgetCopy"},
        allowed=Allowed(sheet_copied=("Budget", "BudgetCopy")),
        landed=landed,
    )


def _replace_food(view: Any, _rng: Any) -> Call[Any, Any] | None:
    cell = view["by_sheet"].get("Budget", {}).get("cells", {}).get("A4")
    if cell is None or cell.get("shown") != "Food":
        return None

    def landed(_before: Any, after: Any) -> bool:
        return after["by_sheet"]["Budget"]["cells"].get("A4", {}).get("shown") == "FoodX"

    return Call(
        args={"search": "Food", "replace": "FoodX", "sheet": "Budget"},
        allowed=Allowed(content=frozenset({("Budget", "A4")}), formula_results=True),
        landed=landed,
    )


COPY_BUDGET = Action("copy_budget_sheet", "sheet_copy", "sheets", _copy_budget)
REPLACE_FOOD = Action("replace_food", "replace_cells", "cells", _replace_food)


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
    fault = PlantedFault(
        name="copied sheet formulas still read the old sheet",
        caught_by=frozenset({"neighbours", "landed"}),
        action=COPY_BUDGET,
        apply=_fault_copied_formulas_keep_old_sheet,
    )
    with open_workbook(ctx, "budget") as (doc, _reset):
        failures = run_with_fault(ctx, doc, CALC_APP, fault, seed=3)
    caught = {item.check for item in failures}
    assert caught & fault.caught_by, failures


@native_test
def test_replace_that_changes_a_formula_is_caught_uno(ctx: Any) -> None:
    fault = PlantedFault(
        name="replace changes a formula",
        caught_by=frozenset({"neighbours"}),
        action=REPLACE_FOOD,
        apply=_fault_replace_changes_formula,
    )
    with open_workbook(ctx, "budget") as (doc, _reset):
        before = calc_snapshot(doc)
        assert before["by_sheet"]["Budget"]["cells"]["A4"]["shown"] == "Food"
        failures = run_with_fault(ctx, doc, CALC_APP, fault, seed=3)
    caught = {item.check for item in failures}
    assert caught & fault.caught_by, failures
