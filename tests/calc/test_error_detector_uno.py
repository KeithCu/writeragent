# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for detect_errors error.code matching Calc's displayed cell string."""

from plugin.calc.address_utils import parse_address, split_sheet_prefix
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import execute_calc_tool, with_native_doc


@native_test
@with_native_doc("calc")
def test_error_detect_code_matches_calc_cell_string(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    formulas = ("=1/0", "=SQRT(-1)", "=1+", "=NA()", "=A1:A2!B1:B2")
    for row_idx, formula in enumerate(formulas):
        sheet.getCellByPosition(0, row_idx).setFormula(formula)
    doc.calculateAll()

    res = execute_calc_tool(doc, ctx, "detect_errors", {"range": "A1:A5"})
    assert res.get("status") == "ok", f"detect_errors failed: {res}"
    errors = res["result"]["errors"]
    assert len(errors) == len(formulas)

    for item in errors:
        _sheet_name, bare = split_sheet_prefix(item["address"])
        col, row = parse_address(bare)
        displayed = sheet.getCellByPosition(col, row).getString()
        assert item["error"]["code"] == displayed


@native_test
@with_native_doc("calc")
def test_detect_and_explain_errors(ctx, doc):
    from plugin.calc.errors import DetectErrors
    from plugin.framework.tool import ToolContext

    active_sheet = doc.getCurrentController().getActiveSheet()

    # Test #DIV/0!
    active_sheet.getCellByPosition(8, 0).setFormula("=1/0")
    tctx = ToolContext(doc, ctx, "calc", {}, "test")
    res = DetectErrors().execute(tctx, range="I1")

    assert res.get("status") == "ok", f"detect_errors failed: {res}"
    assert res.get("result", {}).get("error_count", 0) > 0, "No errors detected"
    errors = res.get("result", {}).get("errors", [])
    err0 = errors[0].get("error", {}) if errors else {}
    assert err0.get("code") == "#DIV/0!", f"Expected #DIV/0!, got: {errors}"

    # Test #NAME?
    active_sheet.getCellByPosition(9, 0).setFormula("=UNKNOWN_NAME()")
    res2 = DetectErrors().execute(tctx, range="J1")
    assert res2.get("status") == "ok", f"detect_errors #NAME? failed: {res2}"
    assert res2.get("result", {}).get("error_count", 0) > 0, "No errors detected"
    errors = res2.get("result", {}).get("errors", [])
    err0 = errors[0].get("error", {}) if errors else {}
    assert err0.get("code") == "#NAME?", f"Expected #NAME?, got: {errors}"

    # Test #REF!
    active_sheet.getCellByPosition(10, 0).setFormula("=#REF!")
    res3 = DetectErrors().execute(tctx, range="K1")
    assert res3.get("status") == "ok", f"detect_errors #REF! failed: {res3}"
    assert res3.get("result", {}).get("error_count", 0) > 0, "No #REF! errors detected"
    errors = res3.get("result", {}).get("errors", [])
    err0 = errors[0].get("error", {}) if errors else {}
    assert err0.get("code") == "#REF!", f"Expected #REF!, got: {errors}"
    assert "#REF!" in errors[0].get("suggestion", ""), f"Suggestion does not mention #REF!: {errors[0].get('suggestion')}"
    # XFormulaQuery precedent enrichment
    assert "dependency_chain" in errors[0] or "precedents" in errors[0]


@native_test
@with_native_doc("calc")
def test_detect_errors_reports_suspicious_cells(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    sheet_name = sheet.getName()
    for row_idx in range(12):
        sheet.getCellByPosition(1, row_idx).setValue(row_idx + 1)
        sheet.getCellByPosition(2, row_idx).setFormula(f"=B{row_idx + 1}*2")
    sheet.getCellByPosition(2, 4).setValue(17)
    sheet.getCellByPosition(2, 8).setFormula("=1/0")
    doc.calculateAll()

    # Whole sheet: reports typed C5 in suspicious and #DIV/0! C9 only in errors.
    res = execute_calc_tool(doc, ctx, "detect_errors", {})
    assert res.get("status") == "ok", f"detect_errors failed: {res}"
    data = res["result"]
    assert [e["address"] for e in data["errors"]] == [f"{sheet_name}.C9"]
    assert data["suspicious_count"] == 1
    assert data["suspicious_truncated"] is False
    assert "suspicious_note" not in data
    assert len(data["suspicious"]) == 1
    hit = data["suspicious"][0]
    assert hit["address"] == f"{sheet_name}.C5"
    assert hit["formula"] == "17"
    assert hit["kind"] == "typed"
    assert hit["confidence"] == "likely"
    assert hit["reason"]

    # Range narrower than the formula run still detects C5 using sheet neighbours.
    narrow = execute_calc_tool(doc, ctx, "detect_errors", {"range": "C5"})
    assert narrow.get("status") == "ok", f"narrow detect_errors failed: {narrow}"
    assert narrow["result"]["errors"] == []
    assert [s["address"] for s in narrow["result"]["suspicious"]] == [f"{sheet_name}.C5"]
    assert narrow["result"]["suspicious_count"] == 1

    # Clean range has neither formula errors nor suspicious cells.
    clean = execute_calc_tool(doc, ctx, "detect_errors", {"range": "B1:B12"})
    assert clean.get("status") == "ok", f"clean detect_errors failed: {clean}"
    assert clean["result"]["errors"] == []
    assert clean["result"]["suspicious"] == []
    assert clean["result"]["suspicious_count"] == 0
    assert clean["result"]["suspicious_truncated"] is False


@native_test
@with_native_doc("calc")
def test_detect_errors_bare_range_stays_on_active_sheet(ctx, doc):
    controller = doc.getCurrentController()
    sheet1 = controller.getActiveSheet()
    sheet1_name = sheet1.getName()
    for row_idx in range(8):
        sheet1.getCellByPosition(0, row_idx).setValue(row_idx + 1)
        sheet1.getCellByPosition(1, row_idx).setFormula(f"=A{row_idx + 1}*2")
    sheet1.getCellByPosition(1, 3).setValue(17)
    sheet1.getCellByPosition(1, 6).setFormula("=1/0")

    sheets = doc.getSheets()
    sheets.insertNewByName("Other", sheets.getCount())
    other = sheets.getByName("Other")
    other.getCellByPosition(0, 0).setFormula("=1/0")
    doc.calculateAll()

    for ranges in (["B1:B8", "Other.A1"], ["Other.A1", "B1:B8"]):
        controller.setActiveSheet(sheet1)
        res = execute_calc_tool(doc, ctx, "detect_errors", {"range": ranges})
        assert res.get("status") == "ok", f"detect_errors failed for {ranges}: {res}"
        data = res["result"]
        assert {e["address"] for e in data["errors"]} == {f"{sheet1_name}.B7", "Other.A1"}
        assert [s["address"] for s in data["suspicious"]] == [f"{sheet1_name}.B4"]
        assert controller.getActiveSheet().getName() == sheet1_name
