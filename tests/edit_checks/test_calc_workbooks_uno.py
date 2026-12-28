# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests that the everyday Calc workbooks build and survive save and reopen."""

from __future__ import annotations

import copy
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.calc import calc_differences, calc_save_snapshots, calc_snapshot
from tests.edit_checks.calc_workbooks import open_workbook

# Open-to-saved differences that LibreOffice itself makes on reload. Each workbook
# test subtracts its list, then fails on anything else.
_XLSX_COMMON = (
    "CharFontName",
    "VertJustify",
    ".base:",
    ".flags:",
    "conditional",
    "validation",
    "operator",
    "Liberation Sans",
)
_KNOWN_SAVE_DIFFS: dict[tuple[str, str], tuple[str, ...]] = {
    ("budget", ".ods"): (),
    ("ledger", ".ods"): ("validation", "operator"),
    ("mixed", ".ods"): (),
    ("budget", ".xlsx"): _XLSX_COMMON,
    ("ledger", ".xlsx"): _XLSX_COMMON,
    ("mixed", ".xlsx"): (*_XLSX_COMMON, ".data:", "IsTextWrapped"),
}


def _saved_cmp(saved: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(saved)
    out.pop("format", None)
    out.pop("file_problems", None)
    return out


def _unexpected(workbook: str, fmt: str, diffs: list[str]) -> list[str]:
    known = _KNOWN_SAVE_DIFFS[(workbook, fmt)]
    return [item for item in diffs if not any(token in item for token in known)]


def _save_diffs(ctx: Any, doc: Any, workbook: str) -> list[str]:
    opened = calc_snapshot(doc, materialize_comments=True)
    saved = calc_save_snapshots(ctx, doc)
    diffs: list[str] = []
    for fmt, snap in saved.items():
        assert snap.get("file_problems", []) == [], snap.get("file_problems")
        remaining = calc_differences(opened, _saved_cmp(snap))
        diffs.extend(f"{fmt}: {item}" for item in _unexpected(workbook, fmt, remaining))
        damaged = _saved_cmp(snap)
        sheet = next(iter(damaged["by_sheet"]))
        cells = damaged["by_sheet"][sheet]["cells"]
        addr = next(iter(cells))
        cells[addr] = {**cells[addr], "formula": "damaged", "shown": "damaged", "data": "damaged", "type": "TEXT"}
        assert calc_differences(opened, damaged) != remaining
    return diffs


@native_test
def test_budget_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "budget") as (doc, _reset):
        diffs = _save_diffs(ctx, doc, "budget")
    assert diffs == [], diffs


@native_test
def test_ledger_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "ledger") as (doc, _reset):
        diffs = _save_diffs(ctx, doc, "ledger")
    assert diffs == [], diffs


@native_test
def test_mixed_workbook_saves_and_opens_uno(ctx: Any) -> None:
    with open_workbook(ctx, "mixed") as (doc, _reset):
        diffs = _save_diffs(ctx, doc, "mixed")
    assert diffs == [], diffs
