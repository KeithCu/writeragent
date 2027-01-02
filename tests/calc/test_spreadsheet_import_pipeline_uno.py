# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for the spreadsheet import pipeline."""

from __future__ import annotations

import contextlib
import os
import tempfile
from unittest.mock import patch

import uno
from com.sun.star.lang import Locale
from com.sun.star.table import CellAddress

from plugin.calc.python.cell_discovery import is_py_formula_text
from plugin.calc.python.formula_edit import MAX_LITERAL_UNITS, PyFormula
from plugin.calc.spreadsheet_import import pipeline as import_pipeline
from plugin.calc.spreadsheet_import.ingest import ingest_sheet
from plugin.calc.spreadsheet_import.preserve import copy_sheet
from plugin.chatbot.dialogs import load_writeragent_dialog
from plugin.framework.config import save
from plugin.framework.errors import CalcError
from plugin.framework.text_tokens import utf16_units
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.scripting.session_manager import python_session_mode
from plugin.testing_runner import native_test, setup, teardown
from plugin.tests.testing_utils import with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.testing_utils import TestingFactory

_cleanup = contextlib.ExitStack()


@setup
def use_repo_venv():
    """The converted cells need NumPy, which soffice's own Python lacks in CI."""
    _cleanup.enter_context(repo_venv_in_profile())


@teardown
def restore_venv():
    _cleanup.close()


def _run_conversion(doc, _ctx, **kwargs):
    from plugin.calc.spreadsheet_import.pipeline import run_sheet_conversion

    sheet = doc.getCurrentController().getActiveSheet()
    return run_sheet_conversion(doc, sheet, **kwargs)


@native_test
@with_native_doc("calc")
def test_convert_spreadsheet_to_python_basic(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()

    # Populate grid
    sheet.getCellByPosition(0, 0).setValue(10)  # A1
    sheet.getCellByPosition(0, 1).setValue(20)  # A2
    sheet.getCellByPosition(1, 0).setFormula("=ABS(A1)+ABS(A2)")  # B1
    sheet.getCellByPosition(1, 1).setFormula("=AVERAGE(A1:A2)")  # B2
    sheet.getCellByPosition(1, 2).setFormula("=EDATE(43831;2)")  # B3 (GRAM_API arrives as ...ANALYSIS.GETEDATE)
    sheet.getCellByPosition(1, 3).setFormula('=BIN2DEC("1010")')  # B4
    sheet.getCellByPosition(1, 4).setFormula("=DEC2BIN(10;8)")  # B5
    sheet.getCellByPosition(1, 5).setFormula("=ROWS(A1:.A4)")  # B6 (A3:A4 blank)

    res = _run_conversion(
        doc,
        ctx,
        scope="sheet",
        output_mode="new_sheet",
        vectorize=False,
        verify=False,
    )
    report = res.get("report", {})
    assert len(report.get("converted", [])) >= 6, f"Expected conversion, got report: {report}"

    # Verify sheet PythonImport was created
    sheets = doc.getSheets()
    assert sheets.hasByName("PythonImport")
    target_sheet = sheets.getByName("PythonImport")

    # Check that formulas became =PY(...)
    assert is_py_formula_text(target_sheet.getCellByPosition(1, 0).getFormula())
    assert is_py_formula_text(target_sheet.getCellByPosition(1, 1).getFormula())
    assert is_py_formula_text(target_sheet.getCellByPosition(1, 2).getFormula())
    assert is_py_formula_text(target_sheet.getCellByPosition(1, 3).getFormula())
    assert is_py_formula_text(target_sheet.getCellByPosition(1, 4).getFormula())
    b6_formula = target_sheet.getCellByPosition(1, 5).getFormula()
    assert is_py_formula_text(b6_formula)
    assert "calc.trimrange(data, 2, 2)" in b6_formula
    assert "A1:A4" in b6_formula
    assert target_sheet.getCellByPosition(1, 2).getValue() == 43891.0
    assert target_sheet.getCellByPosition(1, 3).getValue() == 10.0
    assert target_sheet.getCellByPosition(1, 4).getString() == "00001010"
    assert target_sheet.getCellByPosition(1, 5).getValue() == 2.0


@native_test
@with_native_doc("calc")
def test_convert_vectorized_columns_verify(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()

    for row in range(3):
        val = row + 1
        sheet.getCellByPosition(0, row).setValue(val)  # A1:A3 = 1, 2, 3
        sheet.getCellByPosition(1, row).setValue(val * 10)  # B1:B3 = 10, 20, 30
        sheet.getCellByPosition(7, row).setString(f"txt{val}")  # H1:H3 = txt1..3
        r1 = row + 1
        sheet.getCellByPosition(2, row).setFormula(f"=ABS(A{r1})*2")  # C
        sheet.getCellByPosition(3, row).setFormula(f"=ABS(A{r1})+ABS(B{r1})")  # D
        sheet.getCellByPosition(4, row).setFormula(f"=LEFT(H{r1};3)")  # E
        sheet.getCellByPosition(5, row).setFormula(f'=LEFT(H{r1};2)&"A{r1}"')  # F
        sheet.getCellByPosition(6, row).setFormula(f"=LEN(H{r1})")  # G

    res = _run_conversion(
        doc,
        ctx,
        scope="sheet",
        output_mode="new_sheet",
        vectorize=True,
        verify=True,
    )
    assert res["failed_verifications"] == [], f"Verification mismatches: {res['failed_verifications']}"

    target_sheet = doc.getSheets().getByName("PythonImport")
    c1_formula = target_sheet.getCellByPosition(2, 0).getFormula()
    assert "A1:A3" in c1_formula, f"Expected vectorized A1:A3 in C1, got {c1_formula}"


@native_test
@with_native_doc("calc")
def test_convert_api_grammar_financial_names(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    # GRAM_API spells PDURATION as DURATION, RRI as ZGZ, and EFFECT as EFFECTIVE (core_resource.hrc).
    sheet.getCellByPosition(0, 0).setFormula("=DURATION(0.025;2000;2200)")
    sheet.getCellByPosition(0, 1).setFormula("=ZGZ(8;10000;11000)")
    sheet.getCellByPosition(0, 2).setFormula("=EFFECTIVE(0.1;4)")

    res = _run_conversion(
        doc,
        ctx,
        scope="sheet",
        output_mode="new_sheet",
        vectorize=False,
        verify=False,
    )
    report = res.get("report", {})
    assert len(report.get("converted", [])) == 3, f"Expected 3 conversions, got report: {report}"

    target_sheet = doc.getSheets().getByName("PythonImport")
    f0 = target_sheet.getCellByPosition(0, 0).getFormula()
    f1 = target_sheet.getCellByPosition(0, 1).getFormula()
    f2 = target_sheet.getCellByPosition(0, 2).getFormula()
    assert "calc.pduration(" in f0, f"Expected calc.pduration in A1, got {f0}"
    assert "calc.rri(" in f1, f"Expected calc.rri in A2, got {f1}"
    assert "calc.effect(" in f2, f"Expected calc.effect in A3, got {f2}"
    assert abs(target_sheet.getCellByPosition(0, 0).getValue() - 3.859866162622648) < 1e-9
    assert abs(target_sheet.getCellByPosition(0, 1).getValue() - 0.011985024140399592) < 1e-9
    assert abs(target_sheet.getCellByPosition(0, 2).getValue() - 0.103812890625) < 1e-9


@native_test
@with_native_doc("calc")
def test_array_formulas_keep_working(ctx, doc):
    # Written cell by cell, {=A1:A3*2} became text, and the formulas that read it showed errors.
    sheet = doc.getCurrentController().getActiveSheet()
    for row in range(3):
        sheet.getCellByPosition(0, row).setValue(row + 1)  # A1:A3
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=A1:A3*2")
    sheet.getCellRangeByName("C1").setArrayFormula("=SUM(A1:A3*B1:B3)")
    sheet.getCellRangeByName("D1").setFormula("=SUM(B1:B3)")

    for output_mode, name in (("new_sheet", "PythonImport"), ("in_place", sheet.getName())):
        _run_conversion(doc, ctx, scope="sheet", output_mode=output_mode, vectorize=False, verify=False)
        target = doc.getSheets().getByName(name)
        assert target.getCellRangeByName("B1:B3").getArrayFormula() == "{=A1:A3*2}", output_mode
        assert [row[0] for row in target.getCellRangeByName("B1:B3").getDataArray()] == [2.0, 4.0, 6.0], output_mode
        assert target.getCellRangeByName("C1").getArrayFormula() == "{=SUM(A1:A3*B1:B3)}", output_mode
        assert target.getCellRangeByName("C1").getValue() == 28.0, output_mode


@native_test
@with_native_doc("calc")
def test_formulas_keep_their_number_format(ctx, doc):
    # On the new sheet a converted date showed as 46377, a price without its currency and TRUE as 1.
    # Without automatic calculation, a formula set in a General cell takes over the format of D5 at the next one.
    sheet = doc.getCurrentController().getActiveSheet()
    dollars, euros = (doc.getNumberFormats().addNew(f"[${sign}-409]#,##0.00", Locale()) for sign in "$€")
    sheet.getCellRangeByName("D5").setValue(1234.5)
    sheet.getCellRangeByName("D5").setPropertyValue("NumberFormat", dollars)
    sheet.getCellRangeByName("B1").setFormula("=ROUND(D5;1)")
    sheet.getCellRangeByName("B2").setFormula("=D5*2")
    sheet.getCellRangeByName("B3:B4").setArrayFormula("=D5:D6*3")
    sheet.getCellRangeByName("C1").setFormula("=DATE(2026;12;21)")
    sheet.getCellRangeByName("C2").setFormula("=ISNUMBER(3)")
    doc.calculateAll()
    sheet.getCellRangeByName("B1:B4").setPropertyValue("NumberFormat", euros)
    cells = ("B1", "B2", "B3", "B4", "C1", "C2")
    shown = [sheet.getCellRangeByName(address).getString() for address in cells]
    assert shown[:2] == ["€1,234.50", "€2,469.00"] and shown[5] == "TRUE", shown

    doc.enableAutomaticCalculation(False)
    report = _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=False)["report"]
    assert {"B1", "C1", "C2"} <= set(report["converted"]), report
    doc.calculateAll()
    target = doc.getSheets().getByName("PythonImport")
    assert [target.getCellRangeByName(address).getString() for address in cells] == shown


@native_test
@with_native_doc("calc")
def test_new_sheet_keeps_the_sheet_names(ctx, doc):
    # START on the sheet hides the document's START, and the new sheet used the document's.
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.setName("Q1 Plan")
    sheet.getCellRangeByName("A1").setValue(5)
    sheet.getCellRangeByName("A2").setValue(1000)
    doc.NamedRanges.addNewByName("START", "$'Q1 Plan'.$A$2", CellAddress(), 0)
    sheet.NamedRanges.addNewByName("START", "$'Q1 Plan'.$A$1", CellAddress(), 0)
    sheet.getCellRangeByName("B1").setFormula("=START*2")

    _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=False)
    target = doc.getSheets().getByName("PythonImport")
    assert target.getCellRangeByName("B1").getValue() == 10
    target.getCellRangeByName("A1").setValue(6)
    assert target.getCellRangeByName("B1").getValue() == 12


@native_test
@with_native_doc("calc")
def test_new_sheet_keeps_formats_names_and_pivot_tables(ctx, doc):
    # On a blank new sheet a date showed as 46378 and a name of the original sheet or its pivot table gave an error.
    import uno

    sheet = doc.getCurrentController().getActiveSheet()
    formats, locale = doc.getNumberFormats(), uno.createUnoStruct("com.sun.star.lang.Locale")
    percent = formats.queryKey("0.00%", locale, False)
    sheet.getCellRangeByName("A1:B4").setDataArray((("Kind", "Amount"), ("a", 1.0), ("b", 2.0), ("a", 4.0)))
    sheet.NamedRanges.addNewByName("amounts", f"$'{sheet.getName()}'.$B$2:$B$4", uno.createUnoStruct("com.sun.star.table.CellAddress"), 0)
    pivots = sheet.getDataPilotTables()
    descriptor = pivots.createDataPilotDescriptor()
    descriptor.setSourceRange(sheet.getCellRangeByName("A1:B4").getRangeAddress())
    fields = descriptor.getDataPilotFields()
    fields.getByIndex(0).Orientation = uno.Enum("com.sun.star.sheet.DataPilotFieldOrientation", "ROW")
    fields.getByIndex(1).Orientation = uno.Enum("com.sun.star.sheet.DataPilotFieldOrientation", "DATA")
    pivots.insertNewByName("pivot", sheet.getCellRangeByName("G1").getCellAddress(), descriptor)

    formulas = {
        "D1": "=DATE(2026;12;22)",
        "D2": "=ROUND(B2/B4;4)",
        "D3": "=SUM(amounts)",
        "D4": '=GETPIVOTDATA("Amount";$G$1)',
        "D5": "='file:///missing/book.ods'#$Sheet1.A1",
    }
    for address, formula in formulas.items():
        sheet.getCellRangeByName(address).setFormula(formula)
    sheet.getCellRangeByName("D2").NumberFormat = percent
    sheet.getCellRangeByName("D2").CellBackColor = 0xFFFF00
    sheet.getColumns().getByName("D").Width = 7000
    doc.calculateAll()

    _run_conversion(doc, ctx, output_mode="new_sheet", vectorize=False, verify=True)
    target = doc.getSheets().getByName("PythonImport")
    for address in ("D1", "D2", "D3"):
        assert "PY(" in target.getCellRangeByName(address).getFormula(), address
    for address in formulas:
        assert target.getCellRangeByName(address).getString() == sheet.getCellRangeByName(address).getString(), address
    assert target.getCellRangeByName("D3").getValue() == 7.0
    assert target.getCellRangeByName("D4").getValue() == 7.0
    assert target.getCellRangeByName("D2").CellBackColor == 0xFFFF00
    assert abs(target.getColumns().getByName("D").Width - 7000) < 20


@native_test
@with_native_doc("calc")
def test_new_sheet_keeps_relative_sheet_references(ctx, doc):
    # Copying a sheet turned =Data.A1 (no $ before the sheet) into a reference to another sheet or #REF!.
    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sheets.insertNewByName("Data", 1)
    sheets.insertNewByName("Other", 2)
    data = sheets.getByName("Data")
    data.getCellRangeByName("A1:A3").setDataArray(((1.0,), (2.0,), (4.0,)))
    sheet.getCellRangeByName("A1").setFormula("=Data.A1")
    sheet.getCellRangeByName("A2").setFormula("=ABS(Data.A2)")
    sheet.getCellRangeByName("B1:B3").setArrayFormula("=Data.A1:A3*2")

    _run_conversion(doc, ctx, output_mode="new_sheet", vectorize=False, verify=False)
    target = sheets.getByName("PythonImport")
    assert target.getCellRangeByName("A1").getFormula() == "=Data.A1"
    assert "Data.A2" in target.getCellRangeByName("A2").getFormula()
    assert target.getCellRangeByName("B1:B3").getArrayFormula() == "{=Data.A1:A3*2}"
    assert [row[0] for row in target.getCellRangeByName("B1:B3").getDataArray()] == [2.0, 4.0, 8.0]


@native_test
@with_native_doc("calc")
def test_converted_cells_can_be_copied_down(ctx, doc):
    # The $ signs were dropped, so a copy of =SUM($A$1:$A$3) read A2:A4.
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A1:B4").setDataArray(((1.0, 1.0), (2.0, 2.0), (4.0, 3.0), (8.0, 4.0)))
    for address, formula in (("D1", "=SUM($A$1:$A$3)*B1"), ("E1", "=VLOOKUP(B1;$B$1:$B$3;1)"), ("F1", "=SUM($A:$A)"), ("G1", "=ABS($A1)")):
        sheet.getCellRangeByName(address).setFormula(formula)
    _run_conversion(doc, ctx, output_mode="new_sheet", vectorize=False, verify=False)
    target = doc.getSheets().getByName("PythonImport")
    for each in (sheet, target):
        each.copyRange(each.getCellRangeByName("D2").getCellAddress(), each.getCellRangeByName("D1:G1").getRangeAddress())
        each.copyRange(each.getCellRangeByName("H1").getCellAddress(), each.getCellRangeByName("G1").getRangeAddress())
    doc.calculateAll()
    for address in ("D2", "E2", "F2", "G2", "H1"):
        assert "PY(" in target.getCellRangeByName(address).getFormula(), address
        assert target.getCellRangeByName(address).getValue() == sheet.getCellRangeByName(address).getValue(), address


@native_test
@with_native_doc("calc")
def test_lookup_of_an_empty_cell(ctx, doc):
    # An empty cell in a numeric range of 100 or more cells arrives as NaN, so a lookup that found one
    # gave #NUM!. In a short range it arrives as None, and arithmetic on it gave #VALUE!.
    sheet = doc.getCurrentController().getActiveSheet()
    rows = tuple((float(i), "" if i == 5 else i * 10.0) for i in range(1, 201))
    sheet.getCellRangeByName("A1:B200").setDataArray(rows)
    sheet.getCellRangeByName("B5").setString("")
    lookups = []
    for last in (200, 20):
        lookups += [
            f"INDEX(B1:B{last};5)",
            f"VLOOKUP(5;A1:B{last};2;0)",
            f"LOOKUP(5;A1:A{last};B1:B{last})",
            f"XLOOKUP(5;A1:A{last};B1:B{last})",
        ]
    uses = [
        "{0}", "{0}+1", "-{0}", "1/{0}", "{0}*2+{0}^2", 'IF({0}="";"empty";"full")', "IF({0}<>0;1;2)", "IF({0};1;2)",
        "IF({0}>1;1;2)", "IF({0}={0};1;2)", "IF(A1:A1=1;{0};0)", "CHOOSE(1;{0};3)", "IFERROR({0};7)", "ISBLANK({0})",
        "ISNUMBER({0})", "ISTEXT({0})", '{0}&"x"', "LEN({0})", "UPPER({0})", 'TEXT({0};"0.00")', "SUM({0};1)",
        "AVERAGE({0};1)", "MAX({0};-1)", "MIN({0};3)", "ROUND({0};2)", "COUNTIF(A1:A200;{0})",
        "VLOOKUP({0};A1:B200;2;0)", "MATCH({0};A1:A200;0)",
        'IFERROR(AVERAGE({0});"none")', "AVERAGEA({0};10)", "MAXA({0};-1)", "MINA({0};3)", "STDEVA({0};1;2)", "PRODUCT({0};5)",
        "SUMSQ({0};2)", "MEDIAN({0};4)", "STDEV({0};1;3)", "GEOMEAN({0};4;1)",
        "GCD({0};4)", "MULTINOMIAL({0};2)", "DEVSQ({0};2)", "AVEDEV({0};2)", "VARPA({0};2)", "AND({0};1)", "OR({0};0)",
    ]
    formulas = ["=" + use.format(lookup) for lookup in lookups for use in uses]
    formulas += ["=SUM(INDEX(B1:B200;0;1))", "=SUM(INDEX(A1:B200;5;0))", "=SUM(XLOOKUP(5;A1:A200;A1:B200))"]
    formulas += ["=HLOOKUP(20;A2:B200;4;0)", "=HLOOKUP(20;A2:B200;4;0)+1", "=HLOOKUP(20;A2:B20;4;0)"]
    formulas += ["=GEOMEAN(2;0;8)"]
    # An error in a computed array is not an empty cell.
    formulas += ['=IFERROR(INDEX(SQRT(A1:A3-2);1);"error")', '=IFERROR(LOOKUP(1;A1:A3;SQRT(A1:A3-2));"error")']
    for row, formula in enumerate(formulas):
        sheet.getCellByPosition(3, row).setFormula(formula)
    _run_conversion(doc, ctx, output_mode="new_sheet", vectorize=False, verify=False)
    target = doc.getSheets().getByName("PythonImport")
    doc.calculateAll()
    wrong = []
    for row, formula in enumerate(formulas):
        expected, actual = (each.getCellByPosition(3, row) for each in (sheet, target))
        assert "PY(" in actual.getFormula(), formula
        if (actual.getString(), actual.getValue()) != (expected.getString(), expected.getValue()):
            wrong.append(f"{formula}: {actual.getString()!r} instead of {expected.getString()!r}")
    assert not wrong, "\n".join(wrong)


@native_test
@with_native_doc("calc")
def test_a_value_in_a_far_corner_does_not_slow_a_selection(ctx, doc):
    # The copy read every cell up to the last used one: 140 million formulas for these few cells.
    from plugin.calc.spreadsheet_import.pipeline import run_sheet_conversion

    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sheets.insertNewByName("Data", 1)
    sheet.getCellRangeByName("B2").setFormula("=Data.A1")
    sheet.getCellRangeByName("C3").setFormula("=ABS(-2)")
    sheet.getCellRangeByName("ZZ199999").setFormula("=Data.A2")
    sheet.getCellRangeByName("ZZ200000").setValue(1.0)
    doc.getCurrentController().select(sheet.getCellRangeByName("A1:C3"))

    result = run_sheet_conversion(doc, sheet, scope="selection", vectorize=False, verify=False)
    assert result["status"] == "ok"
    target = sheets.getByName("PythonImport")
    assert target.getCellRangeByName("B2").getFormula() == "=Data.A1"
    assert is_py_formula_text(target.getCellRangeByName("C3").getFormula())
    assert target.getCellRangeByName("ZZ199999").getFormula() == "=Data.A2"
    assert target.getCellRangeByName("ZZ200000").getValue() == 1.0


@native_test
@with_native_doc("calc")
def test_paired_statistics_skip_text_and_empty_cells(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:B6").setDataArray((("Age", "Pay"), (1.0, 5.0), (2.0, 3.0), (4.0, 9.0), (7.0, 8.0), (3.0, 4.0)))
    sheet.getCellRangeByName("B7:B8").setDataArray(((6.0,), (7.0,)))
    sheet.getCellRangeByName("A8").setString("3")
    for row, name in enumerate(("COVAR", "COVARIANCE.S", "CORREL", "SLOPE", "INTERCEPT", "RSQ", "STEYX", "SUMXMY2")):
        sheet.getCellByPosition(2, row).setFormula(f"={name}(A1:A8;B1:B8)")
    assert [round(row[0], 9) for row in sheet.getCellRangeByName("C1:C2").getDataArray()] == [3.28, 4.1]

    result = _run_conversion(doc, ctx, output_mode="new_sheet", vectorize=False, verify=True)
    assert not result["failed_verifications"], result["failed_verifications"]
    assert "sample=True" in doc.getSheets().getByName("PythonImport").getCellRangeByName("C2").getFormula()


@native_test
@with_native_doc("calc")
def test_convert_input_names_isolated_mode(ctx, doc):
    save({"scripting.python_session_mode": "isolated"})
    try:
        sheet = doc.getCurrentController().getActiveSheet()
        sheet.getCellRangeByName("A1:B4").setDataArray(
            (("Price", "Qty"), (2.5, 4.0), (3.25, 3.0), (1.5, 6.0))
        )
        for row in range(2, 5):
            sheet.getCellRangeByName(f"C{row}").setFormula(f"=ROUND(A{row}*B{row};2)")
        doc.calculateAll()

        res = _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=True)
        assert res["failed_verifications"] == [], res["failed_verifications"]

        target = doc.getSheets().getByName("PythonImport")
        for row in range(2, 5):
            parsed = PyFormula.parse(target.getCellRangeByName(f"C{row}").getFormula())
            assert parsed is not None
            assert parsed.code == "price, qty = data\ncalc.round_(price * qty, 2)"
            assert target.getCellRangeByName(f"C{row}").getValue() == sheet.getCellRangeByName(f"C{row}").getValue()
    finally:
        save({"scripting.python_session_mode": "isolated"})


@native_test
@with_native_doc("calc")
def test_top_level_if_is_a_block_with_calcs_values(ctx, doc):
    prior_mode = python_session_mode()
    save({"scripting.python_session_mode": "isolated"})
    try:
        sheet = doc.getCurrentController().getActiveSheet()
        sheet.getCellRangeByName("A1:D4").setDataArray(
            (
                ("Sales", "Bonus", "Fruit", "Spare"),
                (120000.0, 10.0, "Apple", ""),
                (70000.0, 20.0, "Steak", ""),
                (10.0, 30.0, "Rock", ""),
            )
        )
        for row in range(2, 5):
            sheet.getCellRangeByName(f"F{row}").setFormula(
                f"=IF(A{row}>100000;A{row}*0.15+B{row}*0.05;IF(A{row}>50000;A{row}*0.1+B{row}*0.03;A{row}*0.05))"
            )
            sheet.getCellRangeByName(f"G{row}").setFormula(f'=IFS(C{row}="Apple";"Fruit";C{row}="Steak";"Meat")')
            sheet.getCellRangeByName(f"H{row}").setFormula(f"=IF(A{row}>50000;ABS(B{row}))")
            sheet.getCellRangeByName(f"I{row}").setFormula(f"=IF(A{row}>50000;D{row};ABS(B{row}))")
        doc.calculateAll()

        res = _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=True)
        assert res["failed_verifications"] == [], res["failed_verifications"]

        assert len(res["report"]["converted"]) == 12, res["report"]
        target = doc.getSheets().getByName("PythonImport")
        parsed = PyFormula.parse(target.getCellRangeByName("F2").getFormula())
        assert parsed is not None
        assert parsed.code == (
            "sales, bonus = data\n"
            "if sales > 100000:\n"
            "\tsales * 0.15 + bonus * 0.05\n"
            "elif sales > 50000:\n"
            "\tsales * 0.1 + bonus * 0.03\n"
            "else:\n"
            "\tsales * 0.05"
        )
        for col in "FGHI":
            for row in range(2, 5):
                addr = f"{col}{row}"
                expected_cell = sheet.getCellRangeByName(addr)
                actual_cell = target.getCellRangeByName(addr)
                assert (actual_cell.getString(), actual_cell.getValue(), actual_cell.getError()) == (
                    expected_cell.getString(),
                    expected_cell.getValue(),
                    expected_cell.getError(),
                ), addr

        res_expr = _run_conversion(
            doc,
            ctx,
            scope="sheet",
            output_mode="new_sheet",
            vectorize=False,
            verify=True,
            statements=False,
        )
        assert res_expr["failed_verifications"] == [], res_expr["failed_verifications"]
        target_expr = doc.getSheets().getByName("PythonImport 2")
        parsed_expr = PyFormula.parse(target_expr.getCellRangeByName("F2").getFormula())
        assert parsed_expr is not None
        assert "if sales > 100000:" not in parsed_expr.code
        assert "sales * 0.15 + bonus * 0.05 if sales > 100000" in parsed_expr.code
        expected_f2 = sheet.getCellRangeByName("F2")
        actual_f2 = target_expr.getCellRangeByName("F2")
        assert (actual_f2.getString(), actual_f2.getValue(), actual_f2.getError()) == (
            expected_f2.getString(),
            expected_f2.getValue(),
            expected_f2.getError(),
        )
    finally:
        save({"scripting.python_session_mode": prior_mode})


@native_test
@with_native_doc("calc")
def test_tab_indented_if_block_survives_ods_and_xlsx_reload(ctx, doc):
    prior_mode = python_session_mode()
    save({"scripting.python_session_mode": "isolated"})
    try:
        sheet = doc.getCurrentController().getActiveSheet()
        sheet.getCellRangeByName("A1:B4").setDataArray(
            (
                ("Sales", "Bonus"),
                (120000.0, 20.0),
                (70000.0, 10.0),
                (10.0, -30.0),
            )
        )
        for row in range(2, 5):
            sheet.getCellRangeByName(f"F{row}").setFormula(
                f"=IF(A{row}>50000;IF(B{row}>15;A{row}*0.1;A{row}*0.15);ABS(B{row}))"
            )
        doc.calculateAll()

        res = _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=True)
        assert res["failed_verifications"] == [], res["failed_verifications"]

        target = doc.getSheets().getByName("PythonImport")
        parsed_f2 = PyFormula.parse(target.getCellRangeByName("F2").getFormula())
        assert parsed_f2 is not None
        assert "\n\t\t" in parsed_f2.code, parsed_f2.code

        def _snapshot(ws):
            return {
                f"F{r}": (
                    ws.getCellRangeByName(f"F{r}").getFormula(),
                    ws.getCellRangeByName(f"F{r}").getString(),
                    ws.getCellRangeByName(f"F{r}").getValue(),
                    ws.getCellRangeByName(f"F{r}").getError(),
                )
                for r in range(2, 5)
            }

        live = _snapshot(target)
        desktop = get_desktop(ctx)
        with tempfile.TemporaryDirectory() as tmpdir:
            for ext, filter_name in (("ods", "calc8"), ("xlsx", "Calc MS Excel 2007 XML")):
                url = uno.systemPathToFileUrl(os.path.join(tmpdir, f"tabs.{ext}"))
                doc.storeToURL(url, (create_property_value("FilterName", filter_name),))
                reloaded = desktop.loadComponentFromURL(
                    url,
                    "_blank",
                    0,
                    (create_property_value("Hidden", True),),
                )
                try:
                    reloaded.calculateAll()
                    reloaded_target = reloaded.getSheets().getByName("PythonImport")
                    assert _snapshot(reloaded_target) == live, ext
                finally:
                    TestingFactory.close_doc(reloaded)
    finally:
        save({"scripting.python_session_mode": prior_mode})


@native_test
@with_native_doc("calc")
def test_long_formula_converts_inline_and_verifies(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("A2:C2").setDataArray(((10.0, 3.0, 1.0),))
    formula = "=" + "+".join(f"IF(A2>{n};B2*{n};C2)" for n in range(1, 25))
    sheet.getCellRangeByName("D2").setFormula(formula)
    doc.calculateAll()
    expected = sheet.getCellRangeByName("D2").getValue()

    res = _run_conversion(doc, ctx, scope="sheet", output_mode="new_sheet", vectorize=False, verify=True)
    assert res["failed_verifications"] == [], res["failed_verifications"]

    assert "D2" in res["report"]["converted"], res["report"]
    target = doc.getSheets().getByName("PythonImport")
    d2 = target.getCellRangeByName("D2")
    parsed = PyFormula.parse(d2.getFormula())
    assert parsed is not None, d2.getFormula()
    assert "\n" in parsed.code
    assert utf16_units(parsed.code) > MAX_LITERAL_UNITS
    assert d2.getError() == 0
    assert d2.getValue() == expected


@native_test
def test_converter_dialogs_load_uno(ctx):
    """Both converter XDL dialogs load via DialogProvider with their expected controls."""
    for dlg_name, controls in (
        ("SpreadsheetImportDialog", ("ScopeActive", "ScopeSelection", "ModeNew", "ModeReplace", "OptVerify", "OptVector", "BtnOK", "BtnCancel")),
        ("VbaReportDialog", ("SummaryLbl", "ReportEdit", "BtnOK", "BtnCancel")),
    ):
        dlg = load_writeragent_dialog(dlg_name, ctx=ctx)
        assert dlg is not None, f"Failed to load {dlg_name}"
        try:
            for ctrl_name in controls:
                assert dlg.getControl(ctrl_name) is not None, f"{dlg_name} missing {ctrl_name}"
            if dlg_name == "SpreadsheetImportDialog":
                assert dlg.getControl("ScopeActive").getState() is True
                assert dlg.getControl("ScopeSelection").getState() is False
                assert dlg.getControl("ModeNew").getState() is True
                assert dlg.getControl("ModeReplace").getState() is False
        finally:
            dlg.dispose()


@native_test
@with_native_doc("calc")
def test_convert_failure_rolls_back(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    sheet.getCellByPosition(0, 2).setValue(30)
    sheet.getCellByPosition(0, 3).setValue(40)
    cells = ("B1", "B2", "B3", "B4")
    sheet.getCellRangeByName("B1").setFormula("=ABS(A1)+ABS(A2)")
    sheet.getCellRangeByName("B2").setFormula("=ABS(A2)+ABS(A3)")
    sheet.getCellRangeByName("B3").setFormula("=ABS(A3)+ABS(A4)")
    sheet.getCellRangeByName("B4").setFormula("=ABS(A4)+ABS(A1)")

    before_formulas = [sheet.getCellRangeByName(addr).getFormula() for addr in cells]
    before_sheets = tuple(doc.getSheets().getElementNames())
    real_apply = import_pipeline.apply_formulas_to_sheet

    def _fail_halfway(target_sheet, formulas):
        items = list(formulas.items())
        assert len(items) >= 2, f"Expected at least 2 formulas, got {items}"
        real_apply(target_sheet, dict(items[: len(items) // 2]))
        raise RuntimeError("injected write failure")

    for output_mode in ("in_place", "new_sheet"):
        with patch.object(import_pipeline, "apply_formulas_to_sheet", side_effect=_fail_halfway):
            raised = None
            try:
                _run_conversion(doc, ctx, scope="sheet", output_mode=output_mode, vectorize=False, verify=False)
            except RuntimeError as exc:
                raised = exc
            assert raised is not None and "injected write failure" in str(raised), output_mode

        assert [sheet.getCellRangeByName(addr).getFormula() for addr in cells] == before_formulas, output_mode
        assert tuple(doc.getSheets().getElementNames()) == before_sheets, output_mode


@native_test
@with_native_doc("calc")
def test_convert_in_place_is_one_undo_step(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    sheet.getCellByPosition(0, 2).setValue(30)
    sheet.getCellByPosition(0, 3).setValue(40)
    cells = ("B1", "B2", "B3", "B4")
    sheet.getCellRangeByName("B1").setFormula("=ABS(A1)+ABS(A2)")
    sheet.getCellRangeByName("B2").setFormula("=ABS(A2)+ABS(A3)")
    sheet.getCellRangeByName("B3").setFormula("=ABS(A3)+ABS(A4)")
    sheet.getCellRangeByName("B4").setFormula("=ABS(A4)+ABS(A1)")

    before_formulas = [sheet.getCellRangeByName(addr).getFormula() for addr in cells]

    _run_conversion(doc, ctx, scope="sheet", output_mode="in_place", vectorize=False, verify=False)

    for addr in cells:
        formula = sheet.getCellRangeByName(addr).getFormula()
        assert is_py_formula_text(formula), f"{addr}: {formula}"

    doc.getUndoManager().undo()

    assert [sheet.getCellRangeByName(addr).getFormula() for addr in cells] == before_formulas


@native_test
@with_native_doc("calc")
def test_copy_sheet_preserves_local_named_range_cf_and_validation_uno(ctx, doc):
    sheets = doc.getSheets()
    first = sheets.getByIndex(0)
    first.setName("First")
    sheets.insertNewByName("Second", 1)
    sheets.insertNewByName("Third", 2)
    first.getCellRangeByName("A1").setValue(1.0)
    second = sheets.getByName("Second")
    second.getCellRangeByName("A1").setValue(42.0)

    first.NamedRanges.addNewByName(
        "LOCAL_REF",
        "Second.$A$1",
        uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=0),
        0,
    )
    first.getCellRangeByName("B1").setFormula("=LOCAL_REF")

    cf_cell = first.getCellRangeByName("A2")
    cf = cf_cell.getPropertyValue("ConditionalFormat")
    cf.addNew(
        (
            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
            create_property_value("Formula1", "Second.$A$1=42"),
            create_property_value("StyleName", "Accent"),
            create_property_value(
                "SourcePosition",
                uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=1),
            ),
        )
    )
    cf_cell.setPropertyValue("ConditionalFormat", cf)

    val_cell = first.getCellRangeByName("A3")
    val = val_cell.getPropertyValue("Validation")
    val.setPropertyValue("Type", uno.Enum("com.sun.star.sheet.ValidationType", "LIST"))
    val.setSourcePosition(val_cell.getCellAddress())
    val.setFormula1("Second.$A$1")
    val_cell.setPropertyValue("Validation", val)

    target = copy_sheet(doc, sheets, first, "PythonImport")
    doc.calculateAll()

    b1 = target.getCellRangeByName("B1")
    assert (b1.getValue(), b1.getError()) == (42.0, 0)
    # Read sheet.ConditionalFormats: the cell-level legacy getter shows Second.$A$1=42 on raw copies too.
    cf_formula = str(target.ConditionalFormats.getConditionalFormats()[0].getByIndex(0).getPropertyValue("Formula1"))
    assert cf_formula == "Second.$A$1=42", cf_formula
    copied_val = target.getCellRangeByName("A3").getPropertyValue("Validation")
    assert int(copied_val.getSourcePosition().Sheet) == 3, copied_val.getSourcePosition().Sheet
    assert str(copied_val.getFormula1()) == "Second.$A$1", copied_val.getFormula1()


@native_test
@with_native_doc("calc", hidden=False, reuse=False)
def test_new_sheet_conversion_redo_restores_conditional_format_refs_uno(ctx, doc):
    """Redo of new-sheet conversion replays the conditional-format restore (visible doc needed for ScUndoCopyTab::Redo)."""
    sheets = doc.getSheets()
    first = sheets.getByIndex(0)
    first.setName("First")
    sheets.insertNewByName("Second", 1)
    sheets.insertNewByName("Third", 2)
    sheets.getByName("Second").getCellRangeByName("A1").setValue(42.0)
    first.getCellRangeByName("B2").setFormula("=ABS(-5)")

    cf_cell = first.getCellRangeByName("A2")
    cf = cf_cell.getPropertyValue("ConditionalFormat")
    cf.addNew(
        (
            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
            create_property_value("Formula1", "Second.$A$1=42"),
            create_property_value("StyleName", "Accent"),
            create_property_value(
                "SourcePosition",
                uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=1),
            ),
        )
    )
    cf_cell.setPropertyValue("ConditionalFormat", cf)

    um = doc.getUndoManager()
    um.clear()
    res = import_pipeline.run_sheet_conversion(doc, first, output_mode="new_sheet", vectorize=False, verify=False)
    assert res["status"] == "ok", res

    def _cf_formula() -> str:
        target = sheets.getByName("PythonImport")
        return str(target.ConditionalFormats.getConditionalFormats()[0].getByIndex(0).getPropertyValue("Formula1"))

    assert _cf_formula() == "Second.$A$1=42"
    um.undo()
    assert not sheets.hasByName("PythonImport")
    um.redo()
    assert sheets.hasByName("PythonImport")
    assert _cf_formula() == "Second.$A$1=42"


@native_test
@with_native_doc("calc")
def test_in_place_conversion_refuses_protected_sheet_uno(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("Second", 1)
    second = sheets.getByName("Second")
    second.getCellRangeByName("B1").setFormula("=ABS(-5)")
    second.protect("")

    raised = None
    try:
        import_pipeline.run_sheet_conversion(doc, second, output_mode="in_place", vectorize=False, verify=False)
    except CalcError as exc:
        raised = exc

    assert raised is not None and raised.code == "CELLS_PROTECTED", raised
    assert second.getCellRangeByName("B1").getFormula() == "=ABS(-5)"


@native_test
@with_native_doc("calc")
def test_ingest_and_fetch_record_canonical_formula_errors_uno(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet.getCellRangeByName("F1").setFormula("=1/0")
    sheet.getCellRangeByName("F2").setFormula('=1+"abc"')
    sheet.getCellRangeByName("F3").setFormula("=NA()")
    doc.calculateAll()

    model = ingest_sheet(sheet)
    assert [(model.cells[addr].type, model.cells[addr].value) for addr in ("F1", "F2", "F3")] == [
        ("error", "#DIV/0!"),
        ("error", "#VALUE!"),
        ("error", "#N/A"),
    ]
    assert import_pipeline.fetch_actual_values(sheet, ["F1", "F2", "F3"]) == {
        "F1": "#DIV/0!",
        "F2": "#VALUE!",
        "F3": "#N/A",
    }
