# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("calc")
def test_analyzer_get_sheet_summary(ctx, doc):
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.analyzer import SheetAnalyzer

    active_sheet = doc.getCurrentController().getActiveSheet()
    bridge = CalcBridge(doc)
    analyzer = SheetAnalyzer(bridge)
    active_sheet.getCellByPosition(0, 0).setString("Header")
    active_sheet.getCellByPosition(1, 0).setValue(2024)
    active_sheet.getCellByPosition(0, 5).setString("TestEnd")
    summary = analyzer.get_sheet_summary()

    assert summary.get("sheet_name") == active_sheet.getName(), "Sheet name mismatch"
    assert (summary.get("row_count") or 0) >= 6, f"Row count mismatch: {summary}"
    assert "2024" in summary.get("headers", []), f"Header 2024 not found in: {summary}"
    assert summary.get("columns") == [
        {"col": "A", "header": "Header"},
        {"col": "B", "header": "2024"},
    ], summary
    assert summary.get("first_empty_col") == "C", summary
    assert summary.get("first_empty_row") == 7, summary


@native_test
@with_native_doc("calc")
def test_analyzer_get_sheet_summary_offset_and_empty_sheets_uno(ctx, doc):
    from plugin.calc.analyzer import SheetAnalyzer
    from plugin.calc.bridge import CalcBridge

    sheets = doc.getSheets()
    sheets.insertNewByName("OffsetSheet", sheets.getCount())
    offset_sheet = sheets.getByName("OffsetSheet")
    offset_sheet.getCellByPosition(1, 1).setString("Amount")
    offset_sheet.getCellByPosition(3, 1).setString("Notes")
    offset_sheet.getCellByPosition(1, 2).setValue(42)

    sheets.insertNewByName("EmptySheet", sheets.getCount())

    analyzer = SheetAnalyzer(CalcBridge(doc))
    offset_summary = analyzer.get_sheet_summary(sheet_name="OffsetSheet")
    assert offset_summary["used_range"] == "B2:D3", offset_summary
    assert offset_summary["headers"] == ["Amount", None, "Notes"], offset_summary
    assert offset_summary["columns"] == [
        {"col": "B", "header": "Amount"},
        {"col": "C", "header": None},
        {"col": "D", "header": "Notes"},
    ], offset_summary

    empty_summary = analyzer.get_sheet_summary(sheet_name="EmptySheet")
    assert empty_summary["headers"] == [None], empty_summary
    assert empty_summary["columns"] == [{"col": "A", "header": None}], empty_summary
