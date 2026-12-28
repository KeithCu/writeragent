# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Monaco editor save modes (formula vs plain text)."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.python.editor import (
    apply_cell_save,
    data_binding_display,
    editor_load_save_as_plain,
    parts_after_save,
)
from plugin.calc.python.formula_edit import (
    PyFormula,
    build_editor_formula_save,
    py_code_arg_is_cell_ref,
)
from plugin.calc.python.formula_locator_cache import resolve_code_ref_cell
from plugin.tests.testing_utils import CalcCellStub, CalcDocStub, CalcSheetStub


def test_editor_load_save_as_plain_python_formula():
    parts = PyFormula.parse('=PYTHON("x"; A1:B10)')
    assert parts is not None
    assert editor_load_save_as_plain(parsed_parts=parts, initial_code="x") is False


def test_editor_load_save_as_plain_plain_string_cell():
    assert editor_load_save_as_plain(parsed_parts=None, initial_code="np.mean(data)") is True


def test_editor_load_save_as_plain_empty_cell():
    assert editor_load_save_as_plain(parsed_parts=None, initial_code="") is False
    assert editor_load_save_as_plain(parsed_parts=None, initial_code="   ") is False


def test_editor_load_save_as_plain_follow_code_ref():
    parts = PyFormula.parse("=PY($A$1; C1:C10)")
    assert parts is not None
    assert editor_load_save_as_plain(
        parsed_parts=parts, initial_code="result = 1", follow_code_ref=True
    ) is True


def test_build_editor_formula_save_new_cell_with_data_binding():
    result = build_editor_formula_save(
        parsed_parts=None,
        new_code="np.mean(data)",
        data_binding_text="A1:A10",
    )
    assert result == '=PY("np.mean(data)";A1:A10)'


def test_build_editor_formula_save_multi_range_from_textbox():
    result = build_editor_formula_save(
        parsed_parts=None,
        new_code="sum(d) for d in ranges",
        data_binding_text="A1:A5, C1:C5",
    )
    assert isinstance(result, str)
    assert "A1:A5" in result
    assert "C1:C5" in result


def test_build_editor_formula_save_clear_data_binding():
    parts = PyFormula.parse('=PYTHON("x"; A1:B10)')
    assert parts is not None
    result = build_editor_formula_save(
        parsed_parts=parts,
        new_code="x = 1",
        data_binding_text="",
    )
    assert result == '=PYTHON("x = 1")'


def test_build_editor_formula_save_untouched_data_box_keeps_empty_argument():
    parts = PyFormula.parse('=PY("x";;A1)')
    assert parts is not None
    result = build_editor_formula_save(
        parsed_parts=parts,
        new_code="y",
        data_binding_text=data_binding_display(parts),
    )
    assert result == '=PY("y";;A1)'
    again = parts_after_save(parts, {"type": "saved"}, data_binding_display(parts))
    assert again is not None
    assert again.data_args() == ["", "A1"]


@pytest.mark.parametrize("formula", ['=PY("d";A1;;B1)', '=PY("d";;A1;B1)'])
def test_repeated_saves_with_untouched_data_box_keep_empty_argument(formula):
    parts = PyFormula.parse(formula)
    box = data_binding_display(parts)
    for _idx in range(2):
        assert build_editor_formula_save(parsed_parts=parts, new_code="d", data_binding_text=box) == formula
        parts = parts_after_save(parts, {"type": "saved"}, box)


def test_follow_save_untouched_data_box_leaves_formula_with_empty_argument():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell, formula_cell = sheet.getCellByPosition(0, 0), sheet.getCellByPosition(1, 0)
    formula = "=PY($A$1;;C1)"
    formula_cell.setFormula(formula)
    parts = PyFormula.parse(formula)
    assert parts is not None
    apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="data[1]",
        save_as_plain=False,
        data_binding_text=data_binding_display(parts),
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert formula_cell.getFormula() == formula


def test_apply_cell_save_with_data_binding():
    doc = CalcDocStub()
    cell = doc.getSheets().getByIndex(0).getCellByPosition(0, 0)

    result = apply_cell_save(
        doc,
        cell,
        parsed_parts=None,
        new_code="np.sum(data)",
        save_as_plain=False,
        data_binding_text="D1:D10",
    )

    assert result == {"type": "saved", "ok": True, "save_as_plain": False}
    formula = cell.getFormula()
    assert "D1:D10" in formula
    assert "np.sum(data)" in formula
    assert doc.calculate_all_count == 1


def test_build_editor_formula_save_new_cell():
    result = build_editor_formula_save(
        parsed_parts=None,
        new_code="np.mean(data)",
    )
    assert result == '=PY("np.mean(data)")'


def test_build_editor_formula_save_preserves_data_suffix():
    parts = PyFormula.parse('=PYTHON("x"; A1:B10)')
    assert parts is not None
    result = build_editor_formula_save(
        parsed_parts=parts,
        new_code="np.sum(data)",
    )
    assert isinstance(result, str)
    assert "A1:B10" in result
    assert 'np.sum(data)' in result
    reparsed = PyFormula.parse(result)
    assert reparsed is not None
    assert reparsed.code == "np.sum(data)"


def test_apply_cell_save_formula_mode():
    doc = CalcDocStub()
    cell = doc.getSheets().getByIndex(0).getCellByPosition(0, 0)
    parts = PyFormula.parse('=PYTHON("old"; C1:C5)')
    assert parts is not None

    result = apply_cell_save(
        doc,
        cell,
        parsed_parts=parts,
        new_code="new",
        save_as_plain=False,
    )

    assert result == {"type": "saved", "ok": True, "save_as_plain": False}
    formula = cell.getFormula()
    assert formula.startswith("=")
    assert cell.getString() == ""
    assert "C1:C5" in formula
    assert "new" in formula
    reparsed = PyFormula.parse(formula)
    assert reparsed is not None
    assert reparsed.code == "new"
    assert doc.calculate_all_count == 1


def test_apply_cell_save_plain_text_mode():
    doc = CalcDocStub()
    cell = doc.getSheets().getByIndex(0).getCellByPosition(0, 0)
    parts = PyFormula.parse('=PYTHON("old"; C1:C5)')
    assert parts is not None
    code = "np.mean(data)\n"

    result = apply_cell_save(
        doc,
        cell,
        parsed_parts=parts,
        new_code=code,
        save_as_plain=True,
    )

    assert result["type"] == "saved"
    assert result["ok"] is True
    assert result["save_as_plain"] is True
    assert "Saved without =PY()" in result["status_ok_text"]
    assert cell.getString() == code
    assert cell.getFormula() == ""
    assert doc.calculate_all_count == 1


def test_follow_code_ref_save_writes_a1_keeps_formula_ref():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1; C1:C10)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None
    assert parts.code == "$A$1"

    resolved = resolve_code_ref_cell(doc, sheet, parts.code)
    assert resolved is code_cell

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 99",
        save_as_plain=False,
        data_binding_text="C1:C10",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    assert result["save_as_plain"] is False
    assert "without =PY()" not in result.get("status_ok_text", "")
    assert "Saved code in $A$1" in result.get("status_ok_text", "")
    assert formula_cell.getFormula().startswith("=PY(")
    assert code_cell.getString() == "result = 99"
    reparsed = PyFormula.parse(formula_cell.getFormula())
    assert reparsed is not None
    assert py_code_arg_is_cell_ref(reparsed.code)
    assert "C1:C10" in formula_cell.getFormula()
    assert "$A$1" in formula_cell.getFormula()
    assert formula_cell.getFormula().count(")") == 1
    assert "result = 99" not in formula_cell.getFormula()
    assert doc.calculate_all_count == 1


def test_self_ref_code_cell_does_not_take_follow_save_path():
    """=PY($A$1) in A1: the native editor defaults code_cell to the cell itself.

    Following it would setString() the code over the cell's own formula.
    """
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(0, 0)
    cell.setFormula("=PY($A$1)")
    parts = PyFormula.parse(cell.getFormula())
    assert parts is not None

    for code_cell in (cell, sheet.getCellByPosition(0, 0)):
        result = apply_cell_save(
            doc,
            cell,
            parsed_parts=parts,
            new_code="result = 5",
            save_as_plain=False,
            data_binding_text="",
            code_cell=code_cell,
            code_ref=parts.code,
        )
        assert "Saved code in" not in result.get("status_ok_text", "")
        assert cell.getFormula().startswith("=PY(")
        assert cell.getString() != "result = 5"


def test_follow_plain_flag_still_sends_data_text():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1; C1:C10)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None
    assert parts.code == "$A$1"

    resolved = resolve_code_ref_cell(doc, sheet, parts.code)
    assert resolved is code_cell

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 99",
        save_as_plain=True,
        data_binding_text="C1:C10",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    assert code_cell.getString() == "result = 99"
    formula = formula_cell.getFormula()
    assert "$A$1" in formula
    assert "C1:C10" in formula
    assert formula.count(")") == 1
    assert "result = 99" not in formula


def test_follow_code_ref_save_can_change_data_binding():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = np.sum(data)")
    formula_cell.setFormula("=PY($A$1; C1:C10)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = np.mean(data)",
        save_as_plain=False,
        data_binding_text="D1:D20",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    assert code_cell.getString() == "result = np.mean(data)"
    formula = formula_cell.getFormula()
    assert "$A$1" in formula
    assert "D1:D20" in formula
    assert "C1:C10" not in formula
    assert "np.mean" not in formula
    assert formula.count(")") == 1


def test_follow_code_ref_empty_data_keeps_formula_and_one_paren():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None
    original = formula_cell.getFormula()

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 99",
        save_as_plain=False,
        data_binding_text="",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    assert code_cell.getString() == "result = 99"
    assert formula_cell.getFormula() == original
    assert formula_cell.getFormula().count(")") == 1
    assert not str(formula_cell.getFormula()).endswith("))")


def _follow_save(formula, new_code, data_binding_text):
    doc = CalcDocStub()
    formula_sheet = doc.getSheets().getByIndex(0)
    formula_cell = formula_sheet.getCellByPosition(1, 0)
    formula_cell.setFormula(formula)
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None
    resolved = resolve_code_ref_cell(doc, formula_sheet, parts.code)
    assert resolved is not None
    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code=new_code,
        save_as_plain=False,
        data_binding_text=data_binding_text,
        code_cell=resolved,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    return doc, formula_cell, resolved, parts


def test_follow_preserves_relative_and_mixed_abs_tokens_on_data_change():
    for token in ("A1", "$A1", "A$1", "$A$1"):
        _unused_doc, formula_cell, code_cell, parts = _follow_save(
            f"=PY({token}; C1:C10)",
            "result = 1",
            "D1:D5",
        )
        assert parts.code == token
        formula = formula_cell.getFormula()
        assert token in formula
        assert "D1:D5" in formula
        assert "C1:C10" not in formula
        assert formula.count(")") == 1
        assert code_cell.getString() == "result = 1"


@pytest.mark.parametrize(
    ("data_sheet_name", "code_pos", "formula_pos", "code_ref"),
    [
        pytest.param("Sheet2", (0, 0), (1, 0), "Sheet2.A1", id="unquoted-sheet"),
        pytest.param("My Sheet", (1, 1), (0, 0), "'My Sheet'.$B$2", id="quoted-sheet"),
        pytest.param("O'Brien", (1, 1), (0, 0), "'O''Brien'.$B$2", id="apostrophe-sheet"),
    ],
)
def test_follow_sheet_qualified_ref_resolves(data_sheet_name, code_pos, formula_pos, code_ref):
    formula_sheet = CalcSheetStub("Sheet1")
    data_sheet = CalcSheetStub(data_sheet_name)
    doc = CalcDocStub(sheets=[formula_sheet, data_sheet])
    code_cell = data_sheet.getCellByPosition(*code_pos)
    code_cell.setString("result = 3")
    formula_cell = formula_sheet.getCellByPosition(*formula_pos)
    formula_cell.setFormula(f"=PY({code_ref}; C1:C10)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None
    assert parts.code == code_ref
    resolved = resolve_code_ref_cell(doc, formula_sheet, parts.code)
    assert resolved is code_cell

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 4",
        save_as_plain=False,
        data_binding_text="D1:D2",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result["ok"] is True
    assert code_cell.getString() == "result = 4"
    formula = formula_cell.getFormula()
    assert code_ref in formula
    assert "D1:D2" in formula
    assert formula.count(")") == 1


def test_follow_missing_sheet_raises():
    doc = CalcDocStub()
    with pytest.raises(Exception, match="Missing"):
        resolve_code_ref_cell(doc, doc.getSheets().getByIndex(0), "Missing.A1")


def test_follow_clear_data_rewrites_to_ref_only():
    _unused_doc, formula_cell, code_cell, unused_parts = _follow_save(
        "=PY($A$1; C1:C10)",
        "result = 2",
        "",
    )
    formula = formula_cell.getFormula()
    assert code_cell.getString() == "result = 2"
    assert "C1:C10" not in formula
    assert "$A$1" in formula
    assert formula.count(")") == 1
    assert not formula.endswith("))")
    reparsed = PyFormula.parse(formula)
    assert reparsed is not None
    assert py_code_arg_is_cell_ref(reparsed.code)


def test_follow_two_data_ranges_round_trip_and_edit():
    _unused_doc, formula_cell, code_cell, unused_parts = _follow_save(
        "=PY($A$1; B1:B10; C1:C10)",
        "result = data",
        "B1:B10, C1:C10",
    )
    assert "B1:B10" in formula_cell.getFormula()
    assert "C1:C10" in formula_cell.getFormula()
    assert code_cell.getString() == "result = data"

    _unused_doc, formula_cell, code_cell, unused_parts = _follow_save(
        "=PY($A$1; B1:B10; C1:C10)",
        "result = data",
        "D1:D5, E1:E5",
    )
    formula = formula_cell.getFormula()
    assert "$A$1" in formula
    assert "D1:D5" in formula
    assert "E1:E5" in formula
    assert "B1:B10" not in formula
    assert formula.count(")") == 1


def test_follow_python_alias_empty_data_keeps_formula():
    _unused_doc, formula_cell, code_cell, unused_parts = _follow_save(
        "=PYTHON($A$1)",
        "result = 4",
        "",
    )
    assert code_cell.getString() == "result = 4"
    assert formula_cell.getFormula() == "=PYTHON($A$1)"
    assert formula_cell.getFormula().count(")") == 1


def test_follow_alias_data_change_keeps_prefix():
    cases = (
        ("=PYTHON($A$1; C1:C10)", "=PYTHON("),
        ("=py($A$1; C1:C10)", "=py("),
        ("=PYTHON ($A$1; C1:C10)", "=PYTHON ("),
        ("=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON($A$1; C1:C10)", "=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON("),
    )
    for formula_in, expected_prefix in cases:
        _unused_doc, formula_cell, _unused_code_cell, _unused_parts = _follow_save(
            formula_in,
            "result = 1",
            "D1:D5",
        )
        formula = formula_cell.getFormula()
        assert formula.startswith(expected_prefix)
        assert "$A$1" in formula
        assert "D1:D5" in formula
        assert "C1:C10" not in formula
        assert formula.count(")") == 1


def test_text_cell_py_literal_is_not_a_formula():
    from unittest.mock import MagicMock
    from plugin.calc.python.editor import (
        _cell_formula_strings,
        _load_cell_editor_code,
        editor_load_save_as_plain,
    )

    cell1 = MagicMock()
    cell1.getType.return_value = 2
    cell1.getFormula.return_value = "PY(x)"
    cell1.getPropertyValue.return_value = "PY(x)"
    cell1.getString.return_value = "PY(x)"

    code1, parts1, _source1 = _load_cell_editor_code(cell1, _cell_formula_strings(cell1))
    assert code1 == "PY(x)"
    assert parts1 is None
    assert editor_load_save_as_plain(parsed_parts=None, initial_code="PY(x)") is True

    cell2 = MagicMock()
    cell2.getType.return_value = 2
    cell2.getFormula.return_value = '=PY("x")'
    cell2.getPropertyValue.return_value = '=PY("x")'
    cell2.getString.return_value = "literal text"

    code2, parts2, _source2 = _load_cell_editor_code(cell2, _cell_formula_strings(cell2))
    assert code2 == "literal text"
    assert parts2 is None

    cell_stub = CalcCellStub()
    cell_stub.setFormula('=PY("result = 1")')
    code_stub, parts_stub, _source_stub = _load_cell_editor_code(cell_stub, _cell_formula_strings(cell_stub))
    assert code_stub == "result = 1"
    assert parts_stub is not None


def test_get_active_calc_cell_uses_selection_sheet_index():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from plugin.calc.python.editor import _get_active_calc_cell

    sheet0 = CalcSheetStub("Sheet1")
    sheet1 = CalcSheetStub("Sheet2")
    sheet1.getCellByPosition(0, 0).setFormula('=PY("result = 2")')

    doc = CalcDocStub(sheets=[sheet0, sheet1], active_sheet=sheet0)

    ctrl = MagicMock()
    ctrl.getActiveSheet.return_value = sheet0
    ctrl.getModel.return_value = doc

    sel = MagicMock()
    sel.getRangeAddress.return_value = SimpleNamespace(
        Sheet=1, StartColumn=0, StartRow=0, EndColumn=0, EndRow=0
    )
    ctrl.getSelection.return_value = sel
    doc.getCurrentController = lambda: ctrl

    ctx = MagicMock()
    desktop = MagicMock()
    desktop.getCurrentComponent.return_value = doc
    desktop.getCurrentFrame.return_value.getController.return_value.getModel.return_value = doc
    smgr = MagicMock()
    smgr.createInstanceWithContext.return_value = desktop
    ctx.ServiceManager = smgr

    res = _get_active_calc_cell(ctx)
    assert res is not None
    model, cell = res
    assert cell.getFormula() == '=PY("result = 2")'
    assert cell._sheet is sheet1


def test_get_active_calc_cell_bad_sheet_does_not_use_active_sheet():
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from plugin.calc.python.editor import _get_active_calc_cell

    sheet0 = CalcSheetStub("Sheet1")
    sheet1 = CalcSheetStub("Sheet2")
    sheet1.getCellByPosition(0, 0).setFormula('=PY("result = 2")')

    # Case 1: Sheet=9 (only two sheets)
    doc1 = CalcDocStub(sheets=[sheet0, sheet1], active_sheet=sheet0)
    ctrl1 = MagicMock()
    ctrl1.getActiveSheet.return_value = sheet0
    ctrl1.getModel.return_value = doc1

    sel1 = MagicMock()
    sel1.getRangeAddress.return_value = SimpleNamespace(
        Sheet=9, StartColumn=0, StartRow=0, EndColumn=0, EndRow=0
    )
    ctrl1.getSelection.return_value = sel1
    doc1.getCurrentController = lambda: ctrl1

    ctx1 = MagicMock()
    desktop1 = MagicMock()
    desktop1.getCurrentComponent.return_value = doc1
    desktop1.getCurrentFrame.return_value.getController.return_value.getModel.return_value = doc1
    smgr1 = MagicMock()
    smgr1.createInstanceWithContext.return_value = desktop1
    ctx1.ServiceManager = smgr1

    assert _get_active_calc_cell(ctx1) is None

    # Case 2: Sheet=1 but getByIndex raises RuntimeError
    doc2 = CalcDocStub(sheets=[sheet0, sheet1], active_sheet=sheet0)
    mock_sheets = MagicMock()
    mock_sheets.getCount.return_value = 2
    mock_sheets.getByIndex.side_effect = RuntimeError("sheet access failure")
    doc2.getSheets = lambda: mock_sheets

    ctrl2 = MagicMock()
    ctrl2.getActiveSheet.return_value = sheet0
    ctrl2.getModel.return_value = doc2

    sel2 = MagicMock()
    sel2.getRangeAddress.return_value = SimpleNamespace(
        Sheet=1, StartColumn=0, StartRow=0, EndColumn=0, EndRow=0
    )
    ctrl2.getSelection.return_value = sel2
    doc2.getCurrentController = lambda: ctrl2

    ctx2 = MagicMock()
    desktop2 = MagicMock()
    desktop2.getCurrentComponent.return_value = doc2
    desktop2.getCurrentFrame.return_value.getController.return_value.getModel.return_value = doc2
    smgr2 = MagicMock()
    smgr2.createInstanceWithContext.return_value = desktop2
    ctx2.ServiceManager = smgr2

    assert _get_active_calc_cell(ctx2) is None


def test_follow_save_uses_one_undo_context():
    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1; C1:C10)")
    parts = PyFormula.parse(formula_cell.getFormula())
    assert parts is not None

    calls: list[tuple[str, Any]] = []

    class UndoManagerStub:
        def isLocked(self) -> bool:
            return False

        def enterUndoContext(self, title: str) -> None:
            calls.append(("enter", title))

        def leaveUndoContext(self) -> None:
            calls.append(("leave", None))

    um = UndoManagerStub()
    doc.getUndoManager = lambda: um

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 99",
        save_as_plain=False,
        data_binding_text="C1:C10",
        code_cell=code_cell,
        code_ref=parts.code,
    )

    assert result["ok"] is True
    enters = [c for c in calls if c[0] == "enter"]
    leaves = [c for c in calls if c[0] == "leave"]
    assert len(enters) == 1
    assert len(leaves) == 1
    assert calls[-1][0] == "leave"
    assert enters[0][1] and isinstance(enters[0][1], str)
    assert code_cell.getString() == "result = 99"
    assert formula_cell.getFormula().startswith("=PY(")


def test_plain_save_reconciles_geometric_registry():
    from unittest.mock import patch

    doc = CalcDocStub()
    cell = doc.getSheets().getByIndex(0).getCellByPosition(0, 0)
    with patch("plugin.calc.python.editor.after_py_cell_save") as mock_after:
        result = apply_cell_save(
            doc,
            cell,
            parsed_parts=None,
            new_code="x = 10",
            save_as_plain=True,
        )
        assert result["ok"] is True
        mock_after.assert_called_once_with(doc, cell)


def test_is_follow():
    from plugin.calc.python.editor import is_follow

    cell_a1 = CalcCellStub(col=0, row=0)
    cell_b1 = CalcCellStub(col=1, row=0)
    assert is_follow("$A$1", cell_a1, cell_b1) is True
    assert is_follow("A1", cell_a1, cell_a1) is False
    assert is_follow("$A$1", None, cell_b1) is False
    assert is_follow("", cell_a1, cell_b1) is False


def test_monaco_follow_on_save_updates_data_baseline():
    from unittest.mock import MagicMock, patch
    from plugin.calc.python.editor import _launch_editor_with_code

    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    code_cell.setString("result = data")
    formula_cell = sheet.getCellByPosition(1, 0)
    formula_cell.setFormula("=PY($A$1; C1:C2)")
    parsed = PyFormula.parse(formula_cell.getFormula())

    captured = {}

    def _fake_launch(_ctx, *, exe, load_message, on_save):
        captured["on_save"] = on_save

    with patch("plugin.calc.python.editor.launch_monaco_editor", side_effect=_fake_launch):
        _launch_editor_with_code(
            MagicMock(),
            doc,
            formula_cell,
            initial_code="result = data",
            parsed_parts=parsed,
            exe="/usr/bin/python3",
            code_cell=code_cell,
            code_ref="$A$1",
        )

    on_save = captured["on_save"]
    res1 = on_save("result = data", True, "D1:D2")
    assert res1["type"] == "saved"
    assert formula_cell.getFormula() == "=PY($A$1;D1:D2)"

    res2 = on_save("result = data", True, "C1:C2")
    assert res2["type"] == "saved"
    assert formula_cell.getFormula() == "=PY($A$1;C1:C2)"


def test_parts_after_save_preserves_dollar_and_error_keeps_old():
    from plugin.calc.python.editor import parts_after_save

    parsed = PyFormula.parse("=PY($A$1; $C$1)")
    assert parsed is not None
    updated = parts_after_save(parsed, {"type": "saved"}, "$C$1")
    assert updated is not None
    assert updated.data_suffix == ";$C$1)"

    err_kept = parts_after_save(updated, {"type": "error", "message": "boom"}, "D1")
    assert err_kept == updated


def test_monaco_unchanged_dollar_data_does_not_rewrite_formula_and_error_keeps_baseline():
    from unittest.mock import MagicMock, patch
    from plugin.calc.python.editor import _launch_editor_with_code

    doc = CalcDocStub()
    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    code_cell.setString("result = data")
    formula_cell = sheet.getCellByPosition(1, 0)
    formula_cell.setFormula("=PY($A$1; $C$1)")
    parsed = PyFormula.parse(formula_cell.getFormula())

    captured = {}

    def _fake_launch(_ctx, *, exe, load_message, on_save):
        captured["on_save"] = on_save

    with patch("plugin.calc.python.editor.launch_monaco_editor", side_effect=_fake_launch):
        _launch_editor_with_code(
            MagicMock(),
            doc,
            formula_cell,
            initial_code="result = data",
            parsed_parts=parsed,
            exe="/usr/bin/python3",
            code_cell=code_cell,
            code_ref="$A$1",
        )

    on_save = captured["on_save"]
    with patch.object(formula_cell, "setFormula", wraps=formula_cell.setFormula) as mock_set_formula:
        assert on_save("result = data", True, "$C$1")["type"] == "saved"
        assert on_save("result = data", True, "$C$1")["type"] == "saved"
        assert mock_set_formula.call_count == 0
    assert formula_cell.getFormula() == "=PY($A$1; $C$1)"

    assert on_save("result = data", True, "D1:D2")["type"] == "saved"
    assert formula_cell.getFormula() == "=PY($A$1;D1:D2)"

    with patch("plugin.calc.python.editor.apply_cell_save", return_value={"type": "error", "message": "boom"}):
        assert on_save("result = data", True, "E1:E2")["type"] == "error"

    with patch.object(formula_cell, "setFormula", wraps=formula_cell.setFormula) as mock_set_formula:
        assert on_save("result = data", True, "D1:D2")["type"] == "saved"
        assert mock_set_formula.call_count == 0
    assert formula_cell.getFormula() == "=PY($A$1;D1:D2)"
