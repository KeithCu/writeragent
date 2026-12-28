# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests that the everyday Calc workbooks build and survive save and reopen."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.calc import calc_save_differences, calc_save_snapshots, calc_snapshot
from tests.edit_checks.calc_workbooks import open_workbook


def _save_diffs(ctx: Any, doc: Any) -> list[str]:
    opened = calc_snapshot(doc, materialize_comments=True)
    saved = calc_save_snapshots(ctx, doc)
    diffs: list[str] = []
    for fmt, snap in saved.items():
        diffs.extend(f"{fmt}: {item}" for item in calc_save_differences([opened, opened], snap, snap, fmt))
    return diffs


@native_test
def test_budget_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "budget") as (doc, _reset):
        diffs = _save_diffs(ctx, doc)
    assert diffs == [], diffs


@native_test
def test_ledger_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "ledger") as (doc, _reset):
        diffs = _save_diffs(ctx, doc)
    assert diffs == [], diffs


@native_test
def test_mixed_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "mixed") as (doc, _reset):
        diffs = _save_diffs(ctx, doc)
    assert diffs == [], diffs
