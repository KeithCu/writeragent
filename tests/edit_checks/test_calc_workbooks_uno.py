# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests that the everyday Calc workbooks build and survive save and reopen."""

from __future__ import annotations

import copy
import re
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.calc import calc_differences, calc_save_snapshots, calc_snapshot
from tests.edit_checks.calc_workbooks import open_workbook

# Open-to-saved differences that LibreOffice itself makes on reload. Each pattern
# matches one whole difference line: path and exact change.
_XLSX_FONT = re.compile(
    r"by_sheet\..+\.(?:cells\.[A-Z]{1,3}[0-9]+\.look|default_look)\.CharFontName: 'Liberation Sans' -> 'Arial'"
)
_XLSX_VERT = re.compile(
    r"by_sheet\..+\.(?:cells\.[A-Z]{1,3}[0-9]+\.look|default_look)\.VertJustify: 0 -> 3"
)
_NAME_BASE = re.compile(r"names\[\d+\]\.base: .+ -> '<absent>'")
_NAME_FLAGS = re.compile(r"names\[\d+\]\.flags: 0 -> '<absent>'")
_CF_STYLE = re.compile(
    r"by_sheet\..+\.conditional\.[A-Z]{1,3}[0-9]+\[\d+\]\.style: 'WA CF bg #FFC7CE' -> 'ConditionalStyle_1'"
)
_VAL_OP = re.compile(r"by_sheet\..+\.validation\[\d+\]\.operator: 'NONE' -> 'EQUAL'")
_WRAP = re.compile(r"by_sheet\.Notes\.cells\.[A-Z]{1,3}[0-9]+\.look\.IsTextWrapped: False -> True")
_RUN_FONT = re.compile(r"by_sheet\.Notes\.cells\.[A-Z]{1,3}[0-9]+\.runs.+: 'Liberation Sans' -> 'Arial'")
_DATA = re.compile(r"by_sheet\.Bob's list\.cells\.[A-Z]{1,3}[0-9]+\.data: (.+) -> (.+)")
_XLSX_COMMON = (_XLSX_FONT, _XLSX_VERT)
_KNOWN_SAVE_DIFFS: dict[tuple[str, str], tuple[re.Pattern[str], ...]] = {
    ("budget", ".ods"): (),
    ("ledger", ".ods"): (_VAL_OP,),
    ("mixed", ".ods"): (),
    ("budget", ".xlsx"): (*_XLSX_COMMON, _CF_STYLE, _NAME_BASE, _NAME_FLAGS),
    ("ledger", ".xlsx"): (*_XLSX_COMMON, _VAL_OP),
    ("mixed", ".xlsx"): (*_XLSX_COMMON, _NAME_BASE, _NAME_FLAGS, _WRAP, _RUN_FONT, _DATA),
}


def _saved_cmp(saved: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(saved)
    out.pop("format", None)
    out.pop("file_problems", None)
    return out


def _same_at_15_digits(left: str, right: str) -> bool:
    try:
        return float(f"{float(left):.15g}") == float(f"{float(right):.15g}")
    except ValueError:
        return False


def _unexpected(workbook: str, fmt: str, diffs: list[str]) -> list[str]:
    known = _KNOWN_SAVE_DIFFS[(workbook, fmt)]
    remaining: list[str] = []
    for item in diffs:
        if any(pattern.fullmatch(item) for pattern in known if pattern is not _DATA):
            continue
        data = _DATA.fullmatch(item) if _DATA in known else None
        if data is not None and _same_at_15_digits(data.group(1), data.group(2)):
            continue
        remaining.append(item)
    return remaining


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
        del cells[addr]
        lost_cell = _unexpected(workbook, fmt, calc_differences(opened, damaged))
        assert lost_cell, (workbook, fmt, "lost cell was hidden")
        if workbook == "budget":
            lost_cf = _saved_cmp(snap)
            lost_cf["by_sheet"]["Budget"]["conditional"] = []
            assert _unexpected(workbook, fmt, calc_differences(opened, lost_cf)), (fmt, "lost conditional format was hidden")
        if workbook == "ledger":
            lost_drop = _saved_cmp(snap)
            lost_drop["by_sheet"]["Orders"]["validation"] = []
            assert _unexpected(workbook, fmt, calc_differences(opened, lost_drop)), (fmt, "lost dropdown was hidden")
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
