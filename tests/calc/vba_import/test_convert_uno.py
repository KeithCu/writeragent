# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for converting the cells of a real document.

These tests drive LibreOffice from another process, where =PY() runs without the initialization
script, so every converted function gives an error here. That shows that a function with another answer
stays VBA; without an answer to compare with, the changes to the document can be checked.
"""

from __future__ import annotations

from unittest.mock import patch

from com.sun.star.lang import Locale
from com.sun.star.table import CellAddress
from com.sun.star.util import Date
from com.sun.star.util.NumberFormat import DATE, LOGICAL, TIME

from plugin.calc.vba_import import convert
from plugin.calc.vba_import.convert import apply, plan_conversion
from plugin.calc.vba_import.dialog import _loads_basic_code, report
from plugin.calc.vba_import.saved_answers import ERROR
from plugin.calc.vba_import.survey import survey
from plugin.framework.errors import ToolExecutionError
from plugin.scripting.document_scripts import get_calc_init_script, set_calc_init_script
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc

_SOURCE = """Rem Attribute VBA_ModuleType=VBAModule
Option VBASupport 1
Function Fee(x)
Fee = x * 2
End Function
Function Label(x)
Label = "v" & x
End Function
Function Extra(x)
Extra = x + Range("A1").Value
End Function
"""
_KEPT = ["=LABEL($'My dates'.A2)", "=LABEL($'My dates'.A3)", "=FEE(A3)", "=EXTRA(FEE(A1))", "=SUM(A1:A2)"]
_CHANGED = {"=FEE(A1)": '=PY("fee(data)"; A1)', "=FEE(A1*Sheet1.A1)": '=PY("fee(data)"; A1*Sheet1.A1)', '=IF(A1>1;LABEL("a;b")&FEE(A1);0)': '=IF(A1>1;PY("label(data)"; "a;b")&PY("fee(data)"; A1);0)'}


@native_test
@with_native_doc("calc")
def test_convert_cells_uno(ctx, doc):
    sheet = doc.Sheets.getByIndex(0)
    doc.Sheets.insertNewByName("My dates", 1)
    dates = doc.Sheets.getByName("My dates")
    formats = doc.getNumberFormats()
    dates.getCellRangeByName("A2").setValue(45418)
    dates.getCellRangeByName("A2").NumberFormat = formats.getStandardFormat(DATE, Locale())
    dates.getCellRangeByName("A3").NumberFormat = formats.getStandardFormat(TIME, Locale())
    sheet.getCellRangeByName("A1").setValue(3)
    sheet.getCellRangeByName("A3").setValue(1)
    sheet.getCellRangeByName("A3").NumberFormat = formats.getStandardFormat(LOGICAL, Locale())
    formulas = [*_CHANGED, *_KEPT]
    for row, formula in enumerate(formulas):
        sheet.getCellByPosition(1, row).setFormula(formula)
    sheet.getCellRangeByName("C1:C2").setArrayFormula("=FEE(A1:A2)")
    dates.getCellRangeByName("B1").setFormula("=FEE($A$1)")
    dates.protect("")
    doc.BasicLibraries.createLibrary("VBAProject").insertByName("M", _SOURCE)

    def now() -> list[str]:
        return [sheet.getCellByPosition(1, row).getFormula() for row in range(len(formulas))]

    before = now()
    calling = len(formulas) - 1 + 2 + 1  # all but SUM, the two cells of the array formula, and the protected one
    try:
        set_calc_init_script(doc, "fee = 5")
        with patch.object(convert, "_shown", lambda cell: 6.0):
            assert [o.why_not for o in plan_conversion(doc).outcomes][:2] == ["The initialization script already defines fee.", ""]
        set_calc_init_script(doc, "vba = 5")
        with patch.object(convert, "_shown", lambda cell: 6.0):
            assert plan_conversion(doc).outcomes[0].why_not == "The initialization script already defines vba."
        set_calc_init_script(doc, "x = 5")
        with patch.object(convert, "_shown", lambda cell: 6.0):  # every cell shows 6 before and after
            assert [o.why_not for o in plan_conversion(doc).outcomes][:2] == ["", ""]
        with patch.object(convert, "_shown", side_effect=[*[6.0] * calling, *[ERROR] * calling * 3]):  # the document first, then its copies
            wrong = plan_conversion(doc)
        assert [o.function.procedure.name for o in wrong.outcomes if not o.why_not] == []
        first = report(wrong, macros_on=True)[1].splitlines()[0]
        assert first == f"Fee stays VBA. {sheet.getName()}.B1 gave an error instead of 6.0. Cells that call it: 8.", first
        assert wrong.formulas == {} and wrong.script == "x = 5"
        assert now() == before

        with patch.object(convert, "_shown", lambda cell: ERROR):
            plan = plan_conversion(doc)
        undo = doc.getUndoManager()
        undo.lock()
        try:
            apply(doc, plan)
        except ToolExecutionError as error:
            assert error.code == "UNDO_UNAVAILABLE"
        else:
            raise AssertionError("changed the workbook with no way back")
        finally:
            undo.unlock()
        assert now() == before and get_calc_init_script(doc) == "x = 5"
        apply(doc, plan)
        changed = [f.replace("ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.", "") for f in now()]
        assert [f.lower() for f in changed] == [f.lower() for f in (*_CHANGED.values(), *before[len(_CHANGED) :])]
        assert sheet.getCellRangeByName("C1").getFormula().upper() == "{=FEE(A1:A2)}"
        assert dates.getCellRangeByName("B1").getFormula().upper() == "=FEE($A$1)"
        assert get_calc_init_script(doc).startswith("x = 5\n\n\n# --- VBA functions, converted by WriterAgent ---\nimport writeragent.scripting.vba as vba\n")
        undo.undo()
        assert now() == before and get_calc_init_script(doc) == "x = 5"
        undo.redo()
        assert get_calc_init_script(doc) == plan.script
        set_calc_init_script(doc, "x = 6")  # the user's own change stays
        undo.undo()
        assert now() == before and get_calc_init_script(doc) == "x = 6"
    finally:
        # Later tests get the same pooled document.
        doc.BasicLibraries.removeLibrary("VBAProject")
        set_calc_init_script(doc, "")
        doc.Sheets.removeByName("My dates")


@native_test
@with_native_doc("calc")
def test_formats_in_a_range_uno(ctx, doc):
    """The cells of a range can have different formats, and a formula shows a date without a format of its own."""
    sheet = doc.Sheets.getByIndex(0)
    formats = doc.getNumberFormats()
    for address, formula in (("A1", "1"), ("A2", "2"), ("B1", "=DATE(2024;1;2)"), ("C1", "=TRUE()"), ("D3", "3"), ("E1", '=""'), ("E2", "=1")):
        sheet.getCellRangeByName(address).setFormula(formula)
    sheet.getCellRangeByName("D3").NumberFormat = formats.getStandardFormat(DATE, Locale())
    doc.NamedRanges.addNewByName("MyPrices", f"$'{sheet.getName()}'.$D$1:$D$4", CellAddress(), 0)
    doc.NamedRanges.addNewByName("LeftOfMe", f"$'{sheet.getName()}'.$D1:$D4", CellAddress(), 0)  # other rows for each cell that uses it
    workbook = convert._Workbook(doc, {})
    try:
        found = {a: (workbook.has_format(sheet.getName(), a, DATE), workbook.has_format(sheet.getName(), a, LOGICAL)) for a in ("A1:A9", "$A$1:$B$2", "A1:C1", "D1:D2", "D1:D4", "MyPrices", "A1+1")}
        assert found == {"A1:A9": (False, False), "$A$1:$B$2": (True, False), "A1:C1": (True, True), "D1:D2": (False, False), "D1:D4": (True, False), "MyPrices": (True, False), "A1+1": (False, False)}, found
        # =PY() takes "" for a blank. VBA does not.
        taken = [a for a in ("A1:A9", "MyPrices", "LeftOfMe", "E1:E2", "E2", "A:A") if workbook.is_range(sheet.getName(), a)]
        assert taken == ["A1:A9", "MyPrices", "E2"], taken
    finally:
        doc.NamedRanges.removeByName("MyPrices")
        doc.NamedRanges.removeByName("LeftOfMe")


@native_test
@with_native_doc("calc")
def test_answers_that_converting_would_lose_uno(ctx, doc):
    """With macros off, a cell that keeps calling VBA shows an error when a cell that it uses changes."""
    sheet = doc.Sheets.getByIndex(0)
    formulas = {"A1": "5", "B1": "=FEE(A1)", "C1": "=SUM(B1)", "D1": "=EXTRA(C1)", "D2": "=EXTRA(A1)", "D3": '=IF(D1>0;EXTRA(5);"")', "D4": "=EXTRA()", "D5": "=IF(C1=C1;0;EXTRA(5))"}
    for address, formula in formulas.items():
        sheet.getCellRangeByName(address).setFormula(formula)
    doc.BasicLibraries.createLibrary("VBAProject").insertByName("M", _SOURCE)
    try:
        assert not doc.AllowMacroExecution
        workbook = convert._Workbook(doc, {f.procedure.name.lower(): f for f in survey(doc)})
        workbook.before = dict.fromkeys(workbook.cells, 1.0)  # an .xlsm file from Excel shows its saved answers
        lost = workbook.lost({(sheet.getName(), "B1"): ""})
        assert lost == [f"{sheet.getName()}.{address}" for address in ("D1", "D3")], lost
    finally:
        doc.BasicLibraries.removeLibrary("VBAProject")


@native_test
@with_native_doc("calc")
def test_dates_from_another_day_uno(ctx, doc):
    settings = doc.getNumberFormatSettings()
    first_day = settings.getPropertyValue("NullDate")
    try:
        settings.setPropertyValue("NullDate", Date(1, 1, 1904))
        plan_conversion(doc)
        raise AssertionError("converted")
    except convert.NotConverted as error:
        assert "1904-01-01" in str(error), error
    finally:
        settings.setPropertyValue("NullDate", first_day)


@native_test
def test_load_basic_code_option_uno(ctx):
    assert _loads_basic_code(ctx) is True


@native_test
@with_native_doc("calc")
def test_unsettled_named_ranges_uno(ctx, doc):
    sheet = doc.Sheets.getByIndex(0).getName()
    doc.Sheets.insertNewByName("Other", 1)
    cases = {
        "RelSheet": (f"{sheet}.$A$1", True),
        "RelRow": (f"${sheet}.$A1", True),
        "RelSheetRange": (f"{sheet}.$A$1:$A$9", True),
        "WholeColumn": (f"${sheet}.$A:$A", True),
        "FixedCell": (f"${sheet}.$A$1", False),
        "PlainNumber": ("0.2", False),
        "FormulaName": (f"${sheet}.$A$1*2", False),
    }
    try:
        for name, (content, _expected) in cases.items():
            doc.NamedRanges.addNewByName(name, content, CellAddress(), 0)
        workbook = convert._Workbook(doc, {})
        got = {name: workbook.is_unsettled("Other", name) for name in cases}
        expected = {name: flag for name, (_content, flag) in cases.items()}
        assert got == expected, got
    finally:
        for name in cases:
            if doc.NamedRanges.hasByName(name):
                doc.NamedRanges.removeByName(name)
        if doc.Sheets.hasByName("Other"):
            doc.Sheets.removeByName("Other")
