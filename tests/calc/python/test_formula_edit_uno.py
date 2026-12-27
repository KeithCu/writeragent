# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for joined string literals in =PY() formulas."""

from __future__ import annotations

import os
import tempfile

import uno

from plugin.calc.python.editor import apply_cell_save
from plugin.calc.python.formula_edit import MAX_LITERAL_UNITS, PyFormula
from plugin.framework.text_tokens import utf16_units
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.testing_utils import TestingFactory


@native_test(nightly=True)
@repo_venv_in_profile()
@with_native_doc("calc")
def test_long_multiline_py_runs_and_reloads_in_xlsx_document(ctx, doc):
    """Long tab-indented =PY() code with quotes, emoji, and if-block runs and reloads in an .xlsx doc."""
    desktop = get_desktop(ctx)
    xlsx_filter = (create_property_value("FilterName", "Calc MS Excel 2007 XML"),)
    hidden = (create_property_value("Hidden", True),)

    lines = [f'note_{i} = "val_{i}_\U0001F600"' for i in range(60)]
    code = (
        "if data > 0:\n"
        + "".join(f"\t{line}\n" for line in lines)
        + "\tresult = data * 10 + len(note_59)\n"
        + "else:\n"
        + "\tresult = 0"
    )
    assert utf16_units(code) > MAX_LITERAL_UNITS

    with tempfile.TemporaryDirectory() as tmpdir:
        seed_url = uno.systemPathToFileUrl(os.path.join(tmpdir, "seed.xlsx"))
        saved_url = uno.systemPathToFileUrl(os.path.join(tmpdir, "saved.xlsx"))
        doc.storeToURL(seed_url, xlsx_filter)

        xlsx_doc = desktop.loadComponentFromURL(seed_url, "_blank", 0, hidden)
        reloaded = None
        try:
            sheet = xlsx_doc.getSheets().getByIndex(0)

            sheet.getCellByPosition(0, 0).setValue(7)  # A1
            c1 = sheet.getCellByPosition(2, 0)
            outcome = apply_cell_save(
                xlsx_doc,
                c1,
                parsed_parts=None,
                new_code=code,
                save_as_plain=False,
                data_binding_text="A1",
            )
            assert outcome.get("ok") is True, outcome
            xlsx_doc.calculateAll()

            assert c1.getError() == 0, (c1.getError(), c1.getFormula())
            assert c1.getValue() == 78.0, (c1.getValue(), c1.getString())
            parsed = PyFormula.parse(c1.getFormula())
            assert parsed is not None, c1.getFormula()
            assert parsed.code == code

            xlsx_doc.storeToURL(saved_url, xlsx_filter)
            reloaded = desktop.loadComponentFromURL(saved_url, "_blank", 0, hidden)
            reloaded.calculateAll()

            reloaded_c1 = reloaded.getSheets().getByIndex(0).getCellByPosition(2, 0)
            assert reloaded_c1.getError() == 0, (reloaded_c1.getError(), reloaded_c1.getFormula())
            assert reloaded_c1.getValue() == 78.0, (reloaded_c1.getValue(), reloaded_c1.getString())
            reloaded_parsed = PyFormula.parse(reloaded_c1.getFormula())
            assert reloaded_parsed is not None, reloaded_c1.getFormula()
            assert reloaded_parsed.code == code
        finally:
            if reloaded is not None:
                TestingFactory.close_doc(reloaded)
            TestingFactory.close_doc(xlsx_doc)
