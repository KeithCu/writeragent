# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests for finding VBA functions and the cells that call them."""

from __future__ import annotations

from plugin.calc.vba_import.scope import Blocker, Reason
from plugin.calc.vba_import.survey import survey
from plugin.calc.vba_import.translate import TranslatedFunction
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc

_HEADER = "Rem Attribute VBA_ModuleType={}\nOption VBASupport 1\n"


@native_test
@with_native_doc("calc")
def test_survey_uno(ctx, doc):
    modules = {
        "Taxes": _HEADER.format("VBAModule") + "Function Tax(x)\nTax = x * 0.2\nEnd Function\nFunction Stamp()\nStamp = Now\nEnd Function\nFunction Max(a, b)\nMax = a\nEnd Function\n",
        "Sheet1Code": _HEADER.format("VBADocumentModule") + "Function Hidden()\nEnd Function\n",
        "PlainBasic": "Function OwnBasic()\nEnd Function\n",
    }
    sheet = doc.Sheets.getByIndex(0)
    for row, formula in enumerate(("=Tax(3)", '="Tax("&IF(1;tax(2);0)', "=MAX(1;2)", '="Tax(1)"', "=STAMP()+TAX(1)")):
        sheet.getCellByPosition(1, row).setFormula(formula)
    library = doc.BasicLibraries.createLibrary("VBAProject")
    for name, text in modules.items():
        library.insertByName(name, text)
    try:
        found = {f.procedure.name: f for f in survey(doc)}
    finally:
        # Later tests get the same pooled document.
        doc.BasicLibraries.removeLibrary("VBAProject")

    assert list(found) == ["Tax", "Stamp", "Max"]
    name = sheet.getName()
    assert [(c.sheet, c.column, c.row) for c in found["Tax"].cells] == [(name, 1, 0), (name, 1, 1), (name, 1, 4)]
    assert [(c.column, c.row, c.formula.upper()) for c in found["Stamp"].cells] == [(1, 4, "=STAMP()+TAX(1)")]
    assert found["Max"].cells == []
    assert isinstance(found["Tax"].python, TranslatedFunction)
    # Line 5 in the editor: the two lines LibreOffice adds do not count.
    assert found["Stamp"].python == Blocker(5, Reason.CHANGES, "Now")
