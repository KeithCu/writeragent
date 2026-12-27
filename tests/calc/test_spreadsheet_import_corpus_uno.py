# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO verification on a corpus-style income statement sheet."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from plugin.framework.uno_context import get_desktop
from plugin.testing_runner import native_test
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.testing_utils import TestingFactory

_CORPUS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "spreadsheet_import_corpus"


@native_test(nightly=True)
@repo_venv_in_profile()
def test_corpus_income_statement_verify(ctx):
    import uno

    desktop = get_desktop(ctx)
    path = _CORPUS_DIR / "3 Statement Model.xlsx"
    assert path.is_file(), f"Missing corpus fixture: {path}"

    hidden_prop = uno.createUnoStruct(
        "com.sun.star.beans.PropertyValue",
        Name="Hidden",
        Value=True,
    )
    file_url = uno.systemPathToFileUrl(str(path.resolve()))
    doc = desktop.loadComponentFromURL(file_url, "_blank", 0, (hidden_prop,))
    assert doc is not None, f"Failed to load corpus workbook: {path}"

    try:
        from plugin.calc.spreadsheet_import.pipeline import run_sheet_conversion

        sheets = doc.getSheets()
        assert sheets.hasByName("Income Statement"), f"Missing 'Income Statement' sheet in {path}"
        sheet = sheets.getByName("Income Statement")
        res = run_sheet_conversion(
            doc,
            sheet,
            scope="sheet",
            output_mode="new_sheet",
            vectorize=True,
            verify=True,
        )
        report = res.get("report", {})
        converted = report.get("converted", [])
        failed = res.get("failed_verifications", [])
        skipped = report.get("skipped", [])
        # 44 of the sheet's 109 formulas call a function and convert; the other 65 (such as =C13/C7) stay native Calc.
        attempted = len(converted) + len(failed)
        assert attempted >= 40, (
            f"Too few formulas converted in {path}: converted={len(converted)} "
            f"failed={len(failed)} skipped={len(skipped)}"
        )
        pass_rate = len(converted) / attempted
        assert pass_rate >= 0.90, f"verify pass rate {pass_rate:.1%}: {failed[:5]}"
    finally:
        TestingFactory.close_doc(doc)


@native_test(nightly=True)
@repo_venv_in_profile()
def test_corpus_all_sheets_named_matches_shared_and_roundtrips_ods(ctx):
    import uno

    from plugin.calc.python.formula_edit import PyFormula
    from plugin.calc.spreadsheet_import.pipeline import fetch_actual_values, run_sheet_conversion
    from plugin.framework.config import save

    desktop = get_desktop(ctx)
    hidden_prop = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True)
    workbooks = sorted(_CORPUS_DIR.glob("*.xlsx"))
    assert len(workbooks) == 5, f"Expected 5 corpus workbooks, got {workbooks}"

    saw_named_formula = False
    verified_ods_roundtrip = False
    tmpdir = tempfile.mkdtemp(prefix="wa_converter_names_")
    try:
        for path in workbooks:
            file_url = uno.systemPathToFileUrl(str(path.resolve()))
            doc = desktop.loadComponentFromURL(file_url, "_blank", 0, (hidden_prop,))
            assert doc is not None, f"Failed to load corpus workbook: {path}"
            try:
                sheets = doc.getSheets()
                source_names = list(sheets.getElementNames())
                for sheet_name in source_names:
                    sheet = sheets.getByName(sheet_name)

                    save({"scripting.python_session_mode": "shared"})
                    before_shared = set(sheets.getElementNames())
                    res_shared = run_sheet_conversion(
                        doc, sheet, scope="sheet", output_mode="new_sheet", vectorize=True, verify=True
                    )
                    shared_new = (set(sheets.getElementNames()) - before_shared).pop()
                    sheets.removeByName(shared_new)

                    save({"scripting.python_session_mode": "isolated"})
                    before_isolated = set(sheets.getElementNames())
                    res_isolated = run_sheet_conversion(
                        doc, sheet, scope="sheet", output_mode="new_sheet", vectorize=True, verify=True
                    )
                    iso_new = (set(sheets.getElementNames()) - before_isolated).pop()
                    iso_sheet = sheets.getByName(iso_new)

                    shared_conv = res_shared["report"]["converted"]
                    iso_conv = res_isolated["report"]["converted"]
                    shared_fail = res_shared["failed_verifications"]
                    iso_fail = res_isolated["failed_verifications"]
                    assert iso_conv == shared_conv, f"{path.name} / {sheet_name}: converted mismatch"
                    assert iso_fail == shared_fail, f"{path.name} / {sheet_name}: failed_verifications mismatch"

                    sheet_has_named = False
                    for addr in iso_conv:
                        parsed = PyFormula.parse(iso_sheet.getCellRangeByName(addr).getFormula())
                        if parsed is not None and "\n" in parsed.code and " = data" in parsed.code.splitlines()[0]:
                            saw_named_formula = True
                            sheet_has_named = True
                            break

                    if sheet_has_named and not verified_ods_roundtrip:
                        expected_vals = fetch_actual_values(iso_sheet, iso_conv)
                        ods_url = uno.systemPathToFileUrl(str(Path(tmpdir) / "named_roundtrip.ods"))
                        doc.storeToURL(ods_url, ())
                        reloaded = desktop.loadComponentFromURL(ods_url, "_blank", 0, (hidden_prop,))
                        assert reloaded is not None, "Failed to reload saved .ods"
                        try:
                            reloaded.calculateAll()
                            reloaded_sheet = reloaded.getSheets().getByName(iso_new)
                            actual_vals = fetch_actual_values(reloaded_sheet, iso_conv)
                            assert actual_vals == expected_vals, f"ODS round-trip mismatch on {path.name} / {sheet_name}"
                            verified_ods_roundtrip = True
                        finally:
                            TestingFactory.close_doc(reloaded)

                    sheets.removeByName(iso_new)
            finally:
                TestingFactory.close_doc(doc)

        assert saw_named_formula, "Expected at least one named formula across the corpus"
        assert verified_ods_roundtrip, "Expected to verify ODS round-trip for a named sheet"
    finally:
        save({"scripting.python_session_mode": "isolated"})
        shutil.rmtree(tmpdir, ignore_errors=True)
