# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-then-write over a folder of real Excel files, set in ``WRITERAGENT_EXCEL_FILES``.

For every ``.xlsx`` in the folder, the cells are read with ``read_range`` and written back
unchanged with ``write_range``: block by block, then one cell of each kind alone, then the first
formula of each filled-down column over that column. A printed line per kind of write says
``same`` or ``VISIBLE`` with what changed. Writes that the tool turns down have a line for each
reason: ``refused`` with the tool's code, or ``FAILED`` with an error the tool did not plan for. A
workbook with a sheet beyond the snapshot's size limit is ``too big``. The test fails on
``VISIBLE`` and ``FAILED``. The files stay out of the repository: see
docs/tests/excel-files-round-trip.md.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import uno

from plugin.calc.address_utils import format_address, format_range, parse_address, quote_sheet_name
from plugin.framework.uno_context import create_property_value
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import Allowed, calc_differences, calc_snapshot, open_basic_calc
from tests.writer.test_corpus_uno import _opened

# read_range shows at most 80 cells in full.
_BLOCK_COLUMNS, _BLOCK_ROWS = 8, 10
_SINGLE_CELLS_PER_SHEET = 12
_FILL_ROWS = 40
# An unchanged write leaves every formula as it was, so only volatile functions can move a result.
_RESULTS_MAY_MOVE = Allowed(formula_results=True)


def _filled(body: dict[str, Any]) -> dict[tuple[int, int], dict[str, Any]]:
    return {parse_address(addr): cell for addr, cell in body["cells"].items() if cell["formula"]}


def _blocks(_doc: Any, _sheet: str, body: dict[str, Any]) -> list[str]:
    found = sorted({(row // _BLOCK_ROWS, col // _BLOCK_COLUMNS) for col, row in _filled(body)})
    return [
        format_range(c * _BLOCK_COLUMNS, r * _BLOCK_ROWS, (c + 1) * _BLOCK_COLUMNS - 1, (r + 1) * _BLOCK_ROWS - 1) for r, c in found
    ]


def _one_of_each_kind(_doc: Any, _sheet: str, body: dict[str, Any]) -> list[str]:
    """The first cell of each look, type, mix of runs, comment, and text that reads like something else."""
    comments = {item["cell"] for item in body["comments"]}
    picked: dict[str, str] = {}
    for (col, row), cell in _filled(body).items():
        addr = format_address(col, row)
        text = cell["shown"] if cell["type"] == "TEXT" else ""
        kind = (cell["type"], cell["look"], "runs" in cell, addr in comments, bool(cell["array"]), text[:1] == "=", text[:1].isdigit())
        picked.setdefault(repr(kind), addr)
    return list(picked.values())[:: max(1, len(picked) // _SINGLE_CELLS_PER_SHEET)]


def _filled_down(doc: Any, sheet: str, body: dict[str, Any]) -> list[str]:
    """Ranges of one column whose formulas are one formula filled down."""
    parser = doc.createInstance("com.sun.star.sheet.FormulaParser")
    at = uno.createUnoStruct("com.sun.star.table.CellAddress")
    at.Sheet = doc.getSheets().getByName(sheet).getRangeAddress().Sheet
    formulas: dict[tuple[int, int], str] = {}
    for (col, row), cell in _filled(body).items():
        if cell["type"] == "FORMULA" and not cell["array"]:
            at.Column, at.Row = col, row
            # Tokens hold references relative to the cell, so a filled-down copy has the same ones.
            formulas[col, row] = repr(parser.parseFormula(cell["formula"][1:], at))
    ranges: list[str] = []
    end = (-1, -1)
    for col, row in sorted(formulas):
        if col == end[0] and row <= end[1]:
            continue
        last = row
        while last - row < _FILL_ROWS and formulas.get((col, last + 1)) == formulas[col, row]:
            last += 1
        end = (col, last)
        if last > row:
            ranges.append(format_range(col, row, col, last))
    return ranges


def _sent_back(payload: dict[str, Any]) -> list[list[Any]]:
    """The rows a model sends back: the formula where ``read_range`` gives one, else the value."""
    rows = [list(row) for row in payload["rows"]]
    first_col, first_row = parse_address(payload["origin"])
    for addr, formula in payload.get("formulas", {}).items():
        col, row = parse_address(addr)
        rows[row - first_row][col - first_col] = formula
    return rows


def _write_back(ctx: Any, doc: Any, address: str, fill: bool) -> dict[str, Any]:
    def tool(name: str, **args: Any) -> dict[str, Any]:
        return TestingFactory.execute_tool(doc, ctx, name, {"range": [address], **args}, doc_type="calc")

    read = tool("read_range")
    if read.get("status") != "ok":
        return read
    values = _sent_back(read["result"][0]["result"][0])
    return tool("write_range", values=values[0][0] if fill else values)


def _check_file(ctx: Any, path: Path) -> Iterator[tuple[str, str, str]]:
    """Yield ``(what was written, outcome, detail)`` for each kind of write and each reason a write was turned down."""
    # One open document for all three: LibreOffice can read the formatted text of a cell
    # differently the next time it opens the same .xlsx.
    with _opened(ctx, path) as doc:
        try:
            before = calc_snapshot(doc, materialize_comments=True)
        except RuntimeError as exc:
            yield "workbook", "too big", str(exc)
            return
        for kind, addresses in _KINDS.items():
            places = [f"{quote_sheet_name(sheet)}.{addr}" for sheet, body in before["by_sheet"].items() for addr in addresses(doc, sheet, body)]
            turned_down: dict[tuple[str, str], list[str]] = {}
            for place in places:
                wrote = _write_back(ctx, doc, place, fill=addresses is _filled_down)
                if wrote.get("status") != "ok":
                    code = str(wrote.get("code"))
                    failed = code in ("None", "TOOL_EXECUTION_ERROR")
                    reason = ("FAILED", str(wrote.get("message"))) if failed else ("refused", code)
                    turned_down.setdefault(reason, []).append(place)
            for (outcome, reason), where in turned_down.items():
                yield f"{len(where)} of {len(places)} {kind}", outcome, f"{reason[:300]} (first: {where[0]})"
            after = calc_snapshot(doc, materialize_comments=True)
            changed = calc_differences(before, after, _RESULTS_MAY_MOVE)
            yield f"{len(places)} {kind}", "VISIBLE" if changed else "same", "; ".join(changed)[:600]
            before = after


_KINDS: dict[str, Callable[[Any, str, dict[str, Any]], list[str]]] = {
    "blocks": _blocks,
    "single cells": _one_of_each_kind,
    "filled formulas": _filled_down,
}


@native_test
def test_small_workbook_comes_back_the_same_and_a_lost_link_shows_uno(ctx: Any) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        path = Path(work) / "small.xlsx"
        with open_basic_calc(ctx) as (doc, _reset):
            cell = doc.getSheets().getByName("Sales").getCellRangeByName("A20")
            link = doc.createInstance("com.sun.star.text.TextField.URL")
            link.setPropertyValue("URL", "https://example.org/")
            link.setPropertyValue("Representation", "a link")
            cell.insertTextContent(cell.createTextCursor(), link, False)
            doc.storeToURL(uno.systemPathToFileUrl(str(path)), (create_property_value("FilterName", "Calc MS Excel 2007 XML"),))
            before = calc_snapshot(doc)
            cell.setString("a link")
            assert any(".A20.runs" in line for line in calc_differences(before, calc_snapshot(doc)))
        outcomes = list(_check_file(ctx, path))
        assert [outcome for _what, outcome, _detail in outcomes] == ["same"] * len(_KINDS), outcomes


@native_test(timeout=7200)
def test_excel_files_uno(ctx: Any) -> None:
    folder = os.environ.get("WRITERAGENT_EXCEL_FILES")
    if not folder:
        raise unittest.SkipTest("set WRITERAGENT_EXCEL_FILES to a folder of .xlsx files")
    sources = sorted(Path(folder).glob("*.xlsx"))
    assert sources, f"no .xlsx files in {folder}"
    totals: Counter[str] = Counter()
    damaged: list[str] = []
    for source in sources:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            copy = Path(work) / "in.xlsx"
            shutil.copyfile(source, copy)
            for what, outcome, detail in _check_file(ctx, copy):
                line = f"{source.name} {what}: {outcome} {detail}".rstrip()
                print(line, flush=True)
                totals[outcome] += 1
                if outcome in ("VISIBLE", "FAILED"):
                    damaged.append(line)
    print(dict(totals), flush=True)
    assert not damaged, "\n".join(damaged)
