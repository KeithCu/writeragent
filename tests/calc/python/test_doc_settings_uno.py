# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for the =PY() document settings block (plugin.calc.python.doc_settings)."""

from __future__ import annotations

import os
import shutil
import tempfile

import uno

from plugin.calc.python.doc_settings import _locale_block, read_calc_settings
from plugin.calc.python.function import build_cell_context
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.scripting.venv.doc_settings import DocSettings
from plugin.scripting.venv.number_format import format_value
from plugin.scripting.venv_worker import run_code_in_user_venv
from plugin.testing_runner import native_test
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.testing_utils import TestingFactory


def _new_calc(ctx):
    return get_desktop(ctx).loadComponentFromURL("private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),))


@native_test
def test_settings_block_reads_the_options_and_the_locale_setting(ctx):
    doc = _new_calc(ctx)
    try:
        # The document's language is not what number formats follow.
        doc.setPropertyValue("CharLocale", uno.createUnoStruct("com.sun.star.lang.Locale", Language="de", Country="DE", Variant=""))
        doc.setPropertyValue("MatchWholeCell", False)
        doc.setPropertyValue("IgnoreCase", True)
        block = read_calc_settings(ctx, doc)
        assert block["null_date"] == [1899, 12, 30], block
        assert block["search"] == "wx", block
        assert block["ignore_case"] is True, block
        cell = doc.getSheets().getByIndex(0).getCellRangeByName("A1")
        cell.setFormula('=TEXT(45292.5;"MMMM")')
        assert block["months"][0] == cell.getString(), (cell.getString(), block)
    finally:
        TestingFactory.close_doc(doc)


@native_test
def test_locale_block_has_the_data_number_formats_need(ctx):
    german = _locale_block(ctx, uno.createUnoStruct("com.sun.star.lang.Locale", Language="de", Country="DE", Variant=""))
    assert (german["decimal_sep"], german["group_sep"], german["second_sep"], german["date_order"]) == (",", ".", ",", "DMY"), german
    assert german["months"][0] == "Januar" and len(german["months"]) == 12, german
    assert german["days"][0] == "Sonntag" and len(german["days"]) == 7, german
    assert (german["general"], german["week_start"], german["week_min_days"], german["currency"]) == ("Standard", 1, 4, "€"), german
    czech = _locale_block(ctx, uno.createUnoStruct("com.sun.star.lang.Locale", Language="cs", Country="CZ", Variant=""))
    assert (czech["months"][1], czech["months_partitive"][1]) == ("únor", "února"), czech


# Codes seen in real sheets, and one for each kind of format.
_CODES = (
    "0", "000.00", "###.##", "#,##0.00", "$#,##0.00", '0.0,,"M"', "0.0%", "0.00E+00", "# ?/?", "# ??/??", "General", '"a"0"b"', "0.00_);(0.00)",
    '0;-0;"zero"', "[<=9999999]###-####;(###) ###-####", "[Red]0.0;[Blue]-0.0", "[$€-407]#,##0.00", "YYYY-MM-DD", "MMMM D, YYYY", "DDD, MMM D", "DDDD",
    "NNNNMMMM D", "QQ YYYY", "WW", "M/D/YY H:MM AM/PM", "HH:MM:SS", "MM:SS.00", "[H]:MM", "[MM]:SS", 'YYYY-MM-DD"T"HH:MM:SS', "@", "0/", "BOOLEAN",
)  # fmt: skip
_VALUES = (0.0, 1.0, -1.5, 0.285, 1234.5678, -12.34567, 45350.123456, 9876543.21)


@native_test
def test_text_formats_match_calc(ctx):
    """calc.fmt's formatter gives what TEXT() shows in this office's locale."""
    doc = _new_calc(ctx)
    try:
        block = DocSettings.from_wire(read_calc_settings(ctx, doc))
        sheet = doc.getSheets().getByIndex(0)
        cases = [(value, code) for code in _CODES for value in _VALUES]
        sheet.getCellRangeByPosition(0, 0, 1, len(cases) - 1).setDataArray(tuple(cases))
        results = sheet.getCellRangeByPosition(2, 0, 2, len(cases) - 1)
        results.setFormulaArray(tuple((f"=IFERROR(TEXT(A{i};B{i});FALSE())",) for i in range(1, len(cases) + 1)))
        doc.calculateAll()
        wrong = []
        for (value, code), (native,) in zip(cases, results.getDataArray()):
            ours = format_value(value, code, block.format_locale, block.serial_offset)
            if ours != (native if isinstance(native, str) else None):
                wrong.append((value, code, native, ours))
        assert not wrong, wrong
    finally:
        TestingFactory.close_doc(doc)


@native_test(nightly=True)
def test_converted_year_follows_a_1904_null_date(ctx):
    """A saved 1904 workbook's block reaches the helpers: a converted YEAR(A1) matches Calc's, and later calls reuse the block."""
    doc = _new_calc(ctx)
    tmp = tempfile.mkdtemp()
    url = uno.systemPathToFileUrl(os.path.join(tmp, "null-date-1904.ods"))
    try:
        doc.setPropertyValue("NullDate", uno.createUnoStruct("com.sun.star.util.Date", Year=1904, Month=1, Day=1))
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellRangeByName("A1").setValue(0)
        sheet.getCellRangeByName("B1").setFormula("=YEAR(A1)")
        doc.storeToURL(url, ())
        TestingFactory.close_doc(doc)
        doc = get_desktop(ctx).loadComponentFromURL(url, "_blank", 0, (create_property_value("Hidden", True),))
        tr = translate_formula("=YEAR(A1)", "C1")
        assert tr.ok, tr
        first = build_cell_context(ctx, doc, tr.code, on_main=True).calc_settings
        assert first is not None and first["null_date"] == [1904, 1, 1], first
        assert build_cell_context(ctx, doc, tr.code, on_main=True).calc_settings is first
        with repo_venv_in_profile():
            res = run_code_in_user_venv(tr.code, data=0.0, python_tool_domain="", one_figure=True, calc_settings=first)
        assert res.get("status") == "ok", res
        native = doc.getSheets().getByIndex(0).getCellRangeByName("B1").getValue()
        assert native == 1904 and res["result"] == native, (native, res)
    finally:
        TestingFactory.close_doc(doc)
        shutil.rmtree(tmp, ignore_errors=True)
