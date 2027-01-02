# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import pipeline orchestration and helpers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugin.calc.calc_utils import restore_copied_formulas
from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.pipeline import (
    _unique_sheet_name,
    fetch_actual_values,
    run_sheet_conversion,
    selection_range_address,
)
from plugin.framework.errors import CalcError
from tests.doc_stubs import CalcDocStub, CalcSheetStub, CalcSheetsStub


def _stub_copy_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """CalcDocStub lacks FormulaParser/NamedRanges/ConditionalFormats; keep formula restore only."""
    monkeypatch.setattr(
        "plugin.calc.spreadsheet_import.preserve.restore_copied_sheet_refs",
        lambda _doc, src, dst, *, retarget_self=True, undo_title=None: (
            restore_copied_formulas(src, dst, retarget_self=retarget_self),
            [],
        ),
    )


def test_fetch_actual_values_bulk_read():
    sheet = MagicMock()
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (
        ("Q1 2026", 0.0, "", None),
    )
    sheet.getCellByPosition.return_value.getError.return_value = 0
    addresses = ["A1", "B1", "C1", "D1"]

    res = fetch_actual_values(sheet, addresses)

    assert res == {"A1": "Q1 2026", "B1": 0.0, "C1": "", "D1": None}
    sheet.getCellRangeByPosition.assert_called_once_with(0, 0, 3, 0)
    # Only the None entry queries getError; non-None cells stay on the bulk fast path.
    sheet.getCellByPosition.assert_called_once_with(3, 0)


def test_fetch_actual_values_resolves_formula_error_codes():
    sheet = MagicMock()
    sheet.getCellRangeByPosition.return_value.getDataArray.return_value = (
        (None, None, None, None),
    )
    errors = {(0, 0): 532, (1, 0): 519, (2, 0): 32767, (3, 0): 0}
    sheet.getCellByPosition.side_effect = lambda c, r: SimpleNamespace(getError=lambda: errors[(c, r)])

    res = fetch_actual_values(sheet, ["A1", "B1", "C1", "D1"])

    assert res == {"A1": "#DIV/0!", "B1": "#VALUE!", "C1": "#N/A", "D1": None}


def test_fetch_actual_values_empty():
    sheet = MagicMock()
    res = fetch_actual_values(sheet, [])
    assert res == {}
    sheet.getCellRangeByPosition.assert_not_called()


def test_unique_sheet_name():
    sheets = CalcSheetsStub([CalcSheetStub("PythonImport")])
    assert _unique_sheet_name(sheets, "PythonImport") == "PythonImport 2"
    assert _unique_sheet_name(sheets, "OtherSheet") == "OtherSheet"


def test_run_sheet_conversion_unique_target_sheet(monkeypatch):
    _stub_copy_refs(monkeypatch)
    sheet1 = CalcSheetStub("Sheet1", data=[[10.0]])
    existing_py_import = CalcSheetStub("PythonImport")
    doc = CalcDocStub(sheets=[sheet1, existing_py_import], active_sheet="Sheet1")
    sheets = doc.getSheets()

    res = run_sheet_conversion(doc, sheet1, scope="selection", verify=False)

    assert res["status"] == "ok"
    assert sheets.hasByName("PythonImport")
    assert sheets.getByName("PythonImport") is existing_py_import
    # The new sheet starts as a copy of the source.
    assert sheets.getByName("PythonImport 2").getCellByPosition(0, 0).getValue() == 10.0


def test_selection_range_address():
    single = SimpleNamespace(getRangeAddress=lambda: "single")
    assert selection_range_address(single) == "single"

    multi_single = SimpleNamespace(getRangeAddresses=lambda: ["single_in_list"])
    assert selection_range_address(multi_single) == "single_in_list"

    multi_several = SimpleNamespace(getRangeAddresses=lambda: [1, 2])
    with pytest.raises(ValueError, match="one contiguous range"):
        selection_range_address(multi_several)

    non_cell = SimpleNamespace()
    with pytest.raises(ValueError, match="not a shape or object"):
        selection_range_address(non_cell)


def _verify_sheet_and_doc(monkeypatch, c1_formula: str):
    sheet1 = CalcSheetStub("Sheet1", data=[[10.0, 999.0, 10.0]])
    sheet1.getCellByPosition(1, 0).setFormula("=ABS(A1)")
    sheet1.getCellByPosition(2, 0).setFormula(c1_formula)
    orig_range = sheet1.getCellRangeByPosition(0, 0, 2, 0)
    monkeypatch.setattr(
        sheet1,
        "getCellRangeByPosition",
        lambda *_args: SimpleNamespace(
            getDataArray=lambda: ((10.0, 999.0, 10.0),),
            getFormulaArray=orig_range.getFormulaArray,
            getRangeAddress=orig_range.getRangeAddress,
        ),
    )
    doc = CalcDocStub(sheets=[sheet1], active_sheet="Sheet1", selection="A1:C1")
    doc.calculateAll = MagicMock()
    return sheet1, doc


def test_run_sheet_conversion_restores_formula_on_verification_failure(monkeypatch):
    _stub_copy_refs(monkeypatch)
    # A1=10.0, B1="=ABS(A1)" (cached 999.0 -> fails), C1="=ABS(A1)" (cached 10.0 -> passes).
    sheet1, doc = _verify_sheet_and_doc(monkeypatch, "=ABS(A1)")
    monkeypatch.setattr(
        "plugin.calc.spreadsheet_import.pipeline.fetch_actual_values",
        lambda _sheet, addrs: {a: 10.0 for a in addrs},
    )

    res = run_sheet_conversion(doc, sheet1, scope="selection", output_mode="new_sheet", vectorize=False, verify=True)

    assert res["status"] == "partial"
    assert len(res["failed_verifications"]) == 1
    assert res["failed_verifications"][0]["address"] == "B1"
    target_sheet = doc.getSheets().getByName("PythonImport")
    assert target_sheet.getCellByPosition(1, 0).getFormula() == "=ABS(A1)"
    assert target_sheet.getCellByPosition(2, 0).getFormula().startswith("=PY(")
    assert res["report"]["converted"] == ["C1"]
    assert "B1" in res["report"]["pass_through"]
    assert {"address": "B1", "reason": "VERIFY_MISMATCH", "function": ""} in res["report"]["skipped"]
    assert res["report"]["conversion_rate"] == 0.5
    assert "1 / 2" in res["summary"]
    assert doc.calculateAll.call_count == 2


def test_run_sheet_conversion_re_verifies_after_restore(monkeypatch):
    _stub_copy_refs(monkeypatch)
    # Pass 1: B1 mismatches and is restored; C1 passes on pass 1 (10.0) but mismatches on pass 2 (20.0)
    # after B1's restore triggers recalculation, so C1 is also restored.
    sheet1, doc = _verify_sheet_and_doc(monkeypatch, "=ABS(B1)")
    pass_num = 0

    def _fetch(_sheet, addrs):
        nonlocal pass_num
        pass_num += 1
        val_c1 = 10.0 if pass_num == 1 else 20.0
        return {a: (10.0 if a == "B1" else val_c1) for a in addrs}

    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.fetch_actual_values", _fetch)

    res = run_sheet_conversion(doc, sheet1, scope="selection", output_mode="new_sheet", vectorize=False, verify=True)

    assert res["status"] == "partial"
    assert [m["address"] for m in res["failed_verifications"]] == ["B1", "C1"]
    target_sheet = doc.getSheets().getByName("PythonImport")
    assert target_sheet.getCellByPosition(1, 0).getFormula() == "=ABS(A1)"
    assert target_sheet.getCellByPosition(2, 0).getFormula() == "=ABS(B1)"
    assert res["report"]["converted"] == []
    assert res["report"]["conversion_rate"] == 0.0
    assert doc.calculateAll.call_count == 3


def _labeled_sheet_and_doc(monkeypatch, *, selection: str = "A1:C2", formula: str = "=ROUND(A2*B2;2)"):
    grid = (("Price", "Qty", ""), (2.5, 4.0, 10.0))
    sheet1 = CalcSheetStub("Sheet1", data=[list(row) for row in grid])
    sheet1.getCellByPosition(2, 1).setFormula(formula)
    orig_range_fn = sheet1.getCellRangeByPosition

    def _range(c1: int, r1: int, c2: int, r2: int):
        orig = orig_range_fn(c1, r1, c2, r2)
        sub = tuple(tuple(grid[r][c] for c in range(c1, c2 + 1)) for r in range(r1, r2 + 1))
        return SimpleNamespace(
            getDataArray=lambda: sub,
            getFormulaArray=orig.getFormulaArray,
            getRangeAddress=orig.getRangeAddress,
        )

    monkeypatch.setattr(sheet1, "getCellRangeByPosition", _range)
    doc = CalcDocStub(sheets=[sheet1], active_sheet="Sheet1", selection=selection)
    return sheet1, doc


def test_run_sheet_conversion_shared_mode_omits_input_names(monkeypatch):
    _stub_copy_refs(monkeypatch)
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.python_session_mode", lambda: "shared")
    sheet1, doc = _labeled_sheet_and_doc(monkeypatch)

    res = run_sheet_conversion(doc, sheet1, scope="sheet", output_mode="new_sheet", vectorize=False, verify=False)

    assert res["status"] == "ok"
    target = doc.getSheets().getByName("PythonImport")
    parsed = PyFormula.parse(target.getCellByPosition(2, 1).getFormula())
    assert parsed is not None
    assert parsed.code == "calc.round_(data[0] * data[1], 2)"


def test_run_sheet_conversion_isolated_selection_reads_headers_outside_selection(monkeypatch):
    _stub_copy_refs(monkeypatch)
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.python_session_mode", lambda: "isolated")
    sheet1, doc = _labeled_sheet_and_doc(monkeypatch, selection="C2:C2")

    res = run_sheet_conversion(doc, sheet1, scope="selection", output_mode="new_sheet", vectorize=False, verify=False)

    assert res["status"] == "ok"
    target = doc.getSheets().getByName("PythonImport")
    parsed = PyFormula.parse(target.getCellByPosition(2, 1).getFormula())
    assert parsed is not None
    assert parsed.code == "price, qty = data\ncalc.round_(price * qty, 2)"


def test_run_sheet_conversion_shared_mode_writes_if_block_without_names(monkeypatch):
    _stub_copy_refs(monkeypatch)
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.python_session_mode", lambda: "shared")
    sheet1, doc = _labeled_sheet_and_doc(monkeypatch, formula="=IF(A2>B2;ABS(A2);B2)")

    res = run_sheet_conversion(doc, sheet1, scope="sheet", output_mode="new_sheet", vectorize=False, verify=False)

    assert res["status"] == "ok"
    target = doc.getSheets().getByName("PythonImport")
    parsed = PyFormula.parse(target.getCellByPosition(2, 1).getFormula())
    assert parsed is not None
    assert parsed.code == (
        "if data[0] > data[1]:\n"
        "\tnp.abs(calc.num(data[0], 1))\n"
        "else:\n"
        "\tdata[1]"
    )


def test_run_sheet_conversion_statements_false_keeps_one_expression(monkeypatch):
    _stub_copy_refs(monkeypatch)
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.python_session_mode", lambda: "shared")
    sheet1, doc = _labeled_sheet_and_doc(monkeypatch, formula="=IF(A2>B2;ABS(A2);B2)")

    res = run_sheet_conversion(
        doc,
        sheet1,
        scope="sheet",
        output_mode="new_sheet",
        vectorize=False,
        verify=False,
        statements=False,
    )

    assert res["status"] == "ok"
    target = doc.getSheets().getByName("PythonImport")
    parsed = PyFormula.parse(target.getCellByPosition(2, 1).getFormula())
    assert parsed is not None
    assert "if data[0] > data[1]:" not in parsed.code
    assert parsed.code == "np.abs(calc.num(data[0], 1)) if data[0] > data[1] else data[1]"


def test_run_sheet_conversion_refuses_read_only_doc(monkeypatch):
    sheet1 = CalcSheetStub("Sheet1", data=[[10.0]])
    doc = CalcDocStub(sheets=[sheet1], active_sheet="Sheet1")
    monkeypatch.setattr(doc, "isReadonly", lambda: True)

    with pytest.raises(CalcError) as exc_info:
        run_sheet_conversion(doc, sheet1, output_mode="in_place", verify=False)

    assert exc_info.value.code == "READ_ONLY"


def test_run_sheet_conversion_in_place_checks_protected_sheet(monkeypatch):
    sheet1 = CalcSheetStub("Sheet1", data=[[-5.0, 5.0], [1.0, 2.0]])
    sheet1.getCellByPosition(1, 0).setFormula("=ABS(A1)")
    doc = CalcDocStub(sheets=[sheet1], active_sheet="Sheet1")
    monkeypatch.setattr(sheet1, "isProtected", lambda: True)

    checked: list[object] = []

    def _refuse_locked(_doc, *, cell_range=None, allow_unlocked=True):
        if cell_range is not None:
            checked.append(cell_range)
            raise CalcError("protected", code="CELLS_PROTECTED")

    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.check_editable", _refuse_locked)
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.range_has_locked_cell", lambda _cell: True)

    with pytest.raises(CalcError) as exc_info:
        run_sheet_conversion(doc, sheet1, output_mode="in_place", vectorize=False, verify=False)

    assert exc_info.value.code == "CELLS_PROTECTED"
    assert len(checked) == 1
    assert sheet1.getCellByPosition(1, 0).getFormula() == "=ABS(A1)"

    # When target cells are unlocked, check_editable is not triggered for them and conversion succeeds.
    checked.clear()
    monkeypatch.setattr("plugin.calc.spreadsheet_import.pipeline.range_has_locked_cell", lambda _cell: False)
    res = run_sheet_conversion(doc, sheet1, output_mode="in_place", vectorize=False, verify=False)
    assert res["status"] == "ok"
    assert checked == []
    assert sheet1.getCellByPosition(1, 0).getFormula().startswith("=PY(")
