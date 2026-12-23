# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for spreadsheet import preserve (live PY formulas)."""

from __future__ import annotations

from plugin.calc.address_utils import format_address
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.ingest import ingest_sheet
from plugin.calc.spreadsheet_import.preserve import apply_formulas_to_sheet
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("calc")
def test_preserve_live_py_formulas_round_trip(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setValue(10.0)
    sheet.getCellByPosition(0, 1).setValue(20.0)
    # SUM with a direct text argument stays native (Calc gives #VALUE!).
    sheet.getCellByPosition(1, 0).setFormula('=SUM("3";A1:A2)')
    sheet.getCellByPosition(1, 1).setFormula('=PYTHON("np.sum(data)";A1:A2)')

    source_model = ingest_sheet(sheet)
    assert source_model.cells["B2"].type == "py_formula"

    formulas, _report = build_converted_output_model(source_model, vectorize=False)
    sheets = doc.getSheets()
    sheets.copyByName(sheet.getName(), "PythonImport", sheets.getCount())
    target = sheets.getByName("PythonImport")
    apply_formulas_to_sheet(target, formulas)

    assert list(formulas) == ["B2"]
    assert target.getCellByPosition(1, 0).getFormula() == '=SUM("3";A1:A2)'

    col, row = 1, 1
    src_formula = sheet.getCellByPosition(col, row).getFormula()
    tgt_formula = target.getCellByPosition(col, row).getFormula()
    src_p = PyFormula.parse(src_formula)
    tgt_p = PyFormula.parse(tgt_formula)
    assert src_p is not None and tgt_p is not None
    assert (src_p.code, src_p.data_args()) == (tgt_p.code, tgt_p.data_args())
    assert format_address(col, row) == "B2"


@native_test
@with_native_doc("calc")
def test_preserve_live_py_cell_ref_and_bank_ref(ctx, doc):
    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sheets.insertNewByName("py_code_Sheet1", sheets.getCount())
    bank = sheets.getByName("py_code_Sheet1")
    bank.getCellRangeByName("C1").setString("data * 3")

    sheet.getCellRangeByName("A1").setValue(2.0)
    sheet.getCellRangeByName("Z5").setString("data * 3")
    sheet.getCellRangeByName("B1").setFormula("=PY($Z$5;A1)")
    sheet.getCellRangeByName("C1").setFormula("=PY(py_code_Sheet1.C1;A1)")

    source_model = ingest_sheet(sheet)
    formulas, _report = build_converted_output_model(source_model, vectorize=False)
    sheets.copyByName(sheet.getName(), "PythonImport", sheets.getCount())
    target = sheets.getByName("PythonImport")
    apply_formulas_to_sheet(target, formulas)

    for addr, expected_ref in (("B1", "$Z$5"), ("C1", "py_code_Sheet1.C1")):
        parsed = PyFormula.parse(target.getCellRangeByName(addr).getFormula())
        assert parsed is not None, addr
        assert parsed.code_is_ref is True, (addr, parsed)
        assert parsed.code == expected_ref, (addr, parsed)
        assert parsed.data_args() == ["A1"], (addr, parsed)
