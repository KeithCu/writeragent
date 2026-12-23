# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for snapshotting live Calc =PY cells for Excel export."""

from __future__ import annotations

from plugin.calc.excel_py_convert.uno_snapshot import convert_uno_doc_to_excel
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("calc")
def test_convert_uno_doc_to_excel_reads_live_calc_formulas(ctx, doc):
    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sheets.insertNewByName("py_code_Sheet1", sheets.getCount())
    bank = sheets.getByName("py_code_Sheet1")
    bank.getCellRangeByName("B2").setString("long_script_body = 42")

    sheet.getCellRangeByName("A1").setValue(5.0)
    sheet.getCellRangeByName("Z5").setString("same_sheet_script = data * 2")
    sheet.getCellRangeByName("A2").setFormula('=PY("x = 1")')
    sheet.getCellRangeByName("B2").setFormula("=PY(py_code_Sheet1.B2)")
    sheet.getCellRangeByName("B3").setFormula("=PY($py_code_Sheet1.B2)")
    sheet.getCellRangeByName("C2").setFormula("=PY($Z$5;A1)")

    report = convert_uno_doc_to_excel(doc)
    assert report.ok, report.issues
    assert report.direction == "excel"
    by_cell = {cell.cell: cell for cell in report.cells}
    assert set(by_cell) == {"A2", "B2", "B3", "C2"}
    assert "x = 1" in by_cell["A2"].converted_code
    assert "long_script_body = 42" in by_cell["B2"].converted_code
    assert "long_script_body = 42" in by_cell["B3"].converted_code
    assert "same_sheet_script" in by_cell["C2"].converted_code
    assert by_cell["C2"].data_args == ["A1"]
