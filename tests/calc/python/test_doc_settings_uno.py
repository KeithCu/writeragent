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

from plugin.calc.python.doc_settings import read_calc_settings
from plugin.calc.python.function import build_cell_context
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.scripting.venv_worker import run_code_in_user_venv
from plugin.testing_runner import native_test
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.testing_utils import TestingFactory


def _new_calc(ctx):
    return get_desktop(ctx).loadComponentFromURL("private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),))


@native_test
def test_settings_block_reads_the_document_locale_and_options(ctx):
    doc = _new_calc(ctx)
    try:
        doc.setPropertyValue("CharLocale", uno.createUnoStruct("com.sun.star.lang.Locale", Language="de", Country="DE", Variant=""))
        doc.setPropertyValue("MatchWholeCell", False)
        doc.setPropertyValue("IgnoreCase", True)
        block = read_calc_settings(ctx, doc)
        assert block["null_date"] == [1899, 12, 30], block
        assert block["search"] == "wx", block
        assert block["ignore_case"] is True, block
        assert block["locale"] == "de-DE", block
        assert (block["decimal_sep"], block["group_sep"], block["date_order"]) == (",", ".", "DMY"), block
        assert block["months"][0] == "Januar" and len(block["months"]) == 12, block
        assert block["days"][0] == "Sonntag" and len(block["days"]) == 7, block
        assert block["currency"] == "€", block
    finally:
        TestingFactory.close_doc(doc)


@native_test(timeout=90)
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
