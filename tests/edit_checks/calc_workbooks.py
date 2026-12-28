# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Everyday Calc workbooks for the random-target fuzzer: budget, ledger, and mixed."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

import uno

from plugin.calc.address_utils import parse_address
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import _set_list_validation
from tests.testing_utils import reset_native_doc

WORKBOOK_NAMES: tuple[str, ...] = ("budget", "ledger", "mixed")
DEFAULT_WORKBOOK = "budget"


def _put(sheet: Any, addr: str, rows: list[list[Any]]) -> None:
    """Write *rows* of values and formulas starting at *addr*; ``None`` leaves a cell alone."""
    start_col, start_row = parse_address(addr)
    for row_off, row in enumerate(rows):
        for col_off, value in enumerate(row):
            if value is None:
                continue
            cell = sheet.getCellByPosition(start_col + col_off, start_row + row_off)
            if isinstance(value, str):
                if value.startswith("="):
                    cell.setFormula(value)
                else:
                    cell.setString(value)
            else:
                cell.setValue(value)


def _fmt(doc: Any, cell_range: Any, code: str) -> None:
    formats = doc.getNumberFormats()
    locale = uno.createUnoStruct("com.sun.star.lang.Locale")
    key = formats.queryKey(code, locale, False)
    cell_range.setPropertyValue("NumberFormat", formats.addNew(code, locale) if key == -1 else key)


def _tool(doc: Any, ctx: Any, name: str, **kwargs: Any) -> None:
    result = TestingFactory.execute_tool(doc, ctx, name, kwargs, doc_type="calc")
    assert result["status"] == "ok", result


def _sheets(doc: Any, *names: str) -> list[Any]:
    sheets = doc.getSheets()
    sheets.getByIndex(0).setName(names[0])
    for index, name in enumerate(names[1:]):
        sheets.insertNewByName(name, index + 1)
    return [sheets.getByName(name) for name in names]


def build_budget(ctx: Any, doc: Any) -> None:
    """Items by month, totals, shares, a running total, rates, and an overview that reads both."""
    budget, rates, overview = _sheets(doc, "Budget", "Rates", "Overview")
    rng = random.Random(1)
    _put(budget, "A1", [["Household budget"], ["Item", "Jan", "Feb", "Mar", "Apr", "Total", "Share", "Running"]])
    items = ["Rent", "Food", "Power", "Water", "Phone", "Fuel", "Books", "Travel"]
    for index, item in enumerate(items):
        row = index + 3
        months = [rng.randint(10, 900) for _ in range(4)]
        running = f"=F{row}" if index == 0 else f"=H{row - 1}+F{row}"
        _put(budget, f"A{row}", [[item, *months, f"=SUM(B{row}:E{row})", f"=F{row}/$F$11", running]])
    _put(budget, "A11", [["Total", *[f"=SUM({col}3:{col}10)" for col in "BCDEF"], "=SUM(G3:G10)"]])
    _put(
        budget,
        "A13",
        [
            ["With tax", "=F11*(1+$Rates.B2)"],
            ["Average", "=AVERAGE(F3:F10)"],
            ["Biggest", "=INDEX(A3:A10;MATCH(MAX(F3:F10);F3:F10;0))"],
        ],
    )
    _put(rates, "A1", [["Name", "Rate"], ["Tax", 0.2], ["Discount", 0.05], ["Reserve", 0.1]])
    origin = budget.getCellByPosition(0, 0).getCellAddress()
    doc.NamedRanges.addNewByName("Months", "$Budget.$B$3:$E$10", origin, 0)
    doc.NamedRanges.addNewByName("TaxRate", "$Rates.$B$2", origin, 0)
    _put(
        overview,
        "A1",
        [
            ["Yearly", "=$Budget.F11"],
            ["Tax", "=B1*TaxRate"],
            ["Food share", '=VLOOKUP("Food";$Budget.A3:G10;7;0)'],
            ["Sum of months", "=SUM(Months)"],
            ["Big items", '=COUNTIF($Budget.F3:F10;">1000")'],
            ["Check", '=IF(ROUND(B1-B4;6)=0;"ok";"differs")'],
            ["Net", "=B1-B1*$Rates.B3"],
        ],
    )
    budget.getCellRangeByName("A2:H2").CharWeight = 150.0
    budget.getCellRangeByName("A1:H1").merge(True)
    _fmt(doc, budget.getCellRangeByName("B3:F11"), "#,##0")
    _fmt(doc, budget.getCellRangeByName("G3:G11"), "0.0%")
    _fmt(doc, budget.getCellRangeByName("H3:H10"), "#,##0")
    _fmt(doc, rates.getCellRangeByName("B2:B4"), "0%")
    budget.getCellRangeByName("A11:H11").CellBackColor = 0xDDEEFF
    _tool(
        doc,
        ctx,
        "conditional_formatting_add",
        range=["Budget.F3:F10"],
        operator="GREATER",
        formula1="1500",
        bg_color="#ffc7ce",
    )
    budget.getAnnotations().insertNew(budget.getCellRangeByName("B4").getCellAddress(), "Estimate")
    doc.calculateAll()
    doc.getUndoManager().clear()


def build_ledger(ctx: Any, doc: Any) -> None:
    """Orders with dates and customers, a SUMIF report, a dropdown, and an AutoFilter."""
    orders, customers, report = _sheets(doc, "Orders", "Customers", "Report")
    rng = random.Random(2)
    regions = ["North", "South", "East", "West"]
    names = ["Adams", "Baker", "Clark", "Diaz", "Evans"]
    _put(orders, "A1", [["Id", "Date", "Customer", "Region", "Qty", "Price", "Amount", "Balance", "Flag"]])
    for index in range(18):
        row = index + 2
        balance = f"=G{row}" if index == 0 else f"=H{row - 1}+G{row}"
        _put(
            orders,
            f"A{row}",
            [[
                1000 + rng.randrange(900),
                46000.0 + rng.randrange(300),
                rng.choice(names),
                rng.choice(regions),
                rng.randint(1, 20),
                round(rng.uniform(2, 90), 2),
                f"=E{row}*F{row}",
                balance,
                f'=IF(G{row}>500;"big";"")',
            ]],
        )
    _fmt(doc, orders.getCellRangeByName("B2:B19"), "YYYY-MM-DD")
    _fmt(doc, orders.getCellRangeByName("F2:H19"), "#,##0.00")
    orders.getCellRangeByName("A1:I1").CharWeight = 150.0
    _put(
        customers,
        "A1",
        [["Customer", "Discount", "City"], *[[name, round(rng.uniform(0, 0.2), 2), rng.choice(["Troy", "Flint", "Novi"])] for name in names]],
    )
    _put(
        report,
        "A1",
        [
            ["Region", "Sales", "Orders", "Best"],
            *[
                [
                    region,
                    f"=SUMIF($Orders.D$2:D$19;A{index + 2};$Orders.G$2:G$19)",
                    f"=COUNTIF($Orders.D$2:D$19;A{index + 2})",
                    f"=SUMPRODUCT(($Orders.D$2:D$19=A{index + 2})*($Orders.G$2:G$19))",
                ]
                for index, region in enumerate(regions)
            ],
            ["All", "=SUM(B2:B5)", "=SUM(C2:C5)", "=SUM($Orders.G:G)"],
        ],
    )
    _put(
        report,
        "A9",
        [
            ["Newest", "=MAX($Orders.B2:B19)"],
            ["City", "=INDEX($Customers.C2:C6;MATCH($Orders.C2;$Customers.A2:A6;0))"],
            ["After discount", "=$Orders.G2*(1-VLOOKUP($Orders.C2;$Customers.A2:B6;2;0))"],
        ],
    )
    _fmt(doc, report.getCellRangeByName("B9"), "YYYY-MM-DD")
    doc.DatabaseRanges.addNewByName("OrderTable", orders.getCellRangeByName("A1:I19").getRangeAddress())
    doc.DatabaseRanges.getByName("OrderTable").AutoFilter = True
    _set_list_validation(orders.getCellRangeByName("D2:D19"), '"North";"South";"East";"West"')
    orders.getAnnotations().insertNew(orders.getCellRangeByName("C3").getCellAddress(), "Call back")
    doc.calculateAll()
    doc.getUndoManager().clear()


def build_mixed(ctx: Any, doc: Any) -> None:
    """Quoted sheet names, text numbers, an array formula, an error, merges, hidden axes, and a local name."""
    data, listing, notes = _sheets(doc, "Q1 data", "Bob's list", "Notes")
    rng = random.Random(3)
    _put(
        data,
        "A1",
        [
            ["Part", "Jan", "Feb", "Change", "Rank"],
            *[
                [
                    f"P-{index + 1:02d}",
                    rng.randint(5, 300),
                    rng.randint(5, 300),
                    f"=IFERROR(C{index + 2}/B{index + 2}-1;0)",
                    f"=RANK(C{index + 2};C$2:C$9)",
                ]
                for index in range(8)
            ],
        ],
    )
    data.getCellRangeByName("G2:G9").setArrayFormula("=B2:B9+C2:C9")
    _put(data, "G1", [["Both"]])
    _put(data, "A11", [["Sum", "=SUM(B2:B9)", "=SUM(C2:C9)", "=C11/B11-1"]])
    _fmt(doc, data.getCellRangeByName("D2:D11"), "0.0%")
    _put(
        listing,
        "A1",
        [
            ["Code", "Text number", "When", "Time", "Bad"],
            *[
                [
                    f"00{index}",
                    str(100 + index),
                    46100.0 + index * 7,
                    index / 24.0,
                    "=1/0" if index == 2 else f"=$'Q1 data'.B{index + 2}/10",
                ]
                for index in range(6)
            ],
        ],
    )
    _fmt(doc, listing.getCellRangeByName("C2:C7"), "MM/DD/YYYY")
    _fmt(doc, listing.getCellRangeByName("D2:D7"), "HH:MM")
    _put(listing, "A10", [["Longest", "=MAX($'Q1 data'.G2:G9)"], ["Cols", "=SUM($'Q1 data'.B:C)"], ["Quote", '="It\'s "&A2&" B2"']])
    listing.getRows().getByIndex(4).IsVisible = False
    _put(notes, "A1", [["Topic", "Note"], ["One", "Plain words here"], ["Two", "More words\nsecond line"]])
    _tool(doc, ctx, "insert_html", cell="Notes.B4", html="Some <b>bold</b> words")
    notes.getCellRangeByName("A6:C7").merge(True)
    _put(notes, "A6", [["Merged block"]])
    listing.NamedRanges.addNewByName(
        "LocalCodes", "$'Bob''s list'.$A$2:$A$7", listing.getCellByPosition(0, 0).getCellAddress(), 0
    )
    doc.NamedRanges.addNewByName("JanParts", "$'Q1 data'.$B$2:$B$9", data.getCellByPosition(0, 0).getCellAddress(), 0)
    _put(listing, "A14", [["Jan", "=SUM(JanParts)", "=AVERAGE(JanParts)"]])
    data.getColumns().getByIndex(5).IsVisible = False
    doc.calculateAll()
    doc.getUndoManager().clear()


BUILDERS: dict[str, Callable[[Any, Any], None]] = {
    "budget": build_budget,
    "ledger": build_ledger,
    "mixed": build_mixed,
}


def build_workbook(ctx: Any, doc: Any, name: str = DEFAULT_WORKBOOK) -> None:
    """Build the named everyday workbook on an empty Calc document."""
    BUILDERS[name](ctx, doc)


def reset_workbook(ctx: Any, doc: Any, name: str = DEFAULT_WORKBOOK) -> None:
    """Wipe *doc* and rebuild the named everyday workbook."""
    reset_native_doc(doc, "calc", ctx)
    build_workbook(ctx, doc, name)


def open_workbook(ctx: Any, name: str = DEFAULT_WORKBOOK) -> AbstractContextManager[tuple[Any, Callable[[], None]]]:
    """Open a visible Calc workbook, build *name*, and yield ``(doc, reset)``."""
    # Visible document: Calc undo for sheet insert/move and filter returns at once with no view
    # (sc/source/ui/undo/undotab.cxx:161-165 ScUndoInsertTab::Undo, 596-600 ScUndoMoveTab::DoChange;
    # sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
    @contextmanager
    def _open() -> Iterator[tuple[Any, Callable[[], None]]]:
        with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
            def _reset() -> None:
                reset_workbook(ctx, doc, name)

            _reset()
            yield doc, _reset

    return _open()
