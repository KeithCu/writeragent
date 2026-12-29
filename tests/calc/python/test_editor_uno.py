# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO: Edit Python in Cell follow-ref save keeps =PY($A$1) as a cell ref."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from com.sun.star.container import NoSuchElementException

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc


@native_test
@with_native_doc("calc")
def test_follow_ref_save_writes_code_cell_keeps_absolute_ref(ctx, doc):
    """Live Calc must keep $A$1 after follow-ref save (format_py_data_range strips $)."""
    from plugin.calc.python.editor import apply_cell_save
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref
    from plugin.calc.python.formula_locator_cache import resolve_code_ref_cell

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    data_cell = sheet.getCellByPosition(2, 0)
    code_cell.setString("result = 42")
    data_cell.setValue(1)
    formula_cell.setFormula("=PY($A$1; C1:C1)")

    stored = str(formula_cell.getFormula() or "")
    parts = PyFormula.parse(stored)
    assert parts is not None, stored
    assert py_code_arg_is_cell_ref(parts.code), parts.code

    resolved = resolve_code_ref_cell(doc, sheet, parts.code)
    assert resolved is not None
    addr = resolved.getCellAddress()
    assert int(addr.Column) == 0 and int(addr.Row) == 0

    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code="result = 99",
        save_as_plain=False,
        data_binding_text="C1:C1",
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result.get("ok") is True
    assert code_cell.getString() == "result = 99"
    after = str(formula_cell.getFormula() or "")
    reparsed = PyFormula.parse(after)
    assert reparsed is not None, after
    assert py_code_arg_is_cell_ref(reparsed.code), after
    assert "99" not in after
    # Same A1 (absolute $ kept when Calc still has it on the original formula).
    assert reparsed.code.replace("$", "") == parts.code.replace("$", "")
    if "$" in parts.code:
        assert "$" in reparsed.code, after
    assert "C1" in after


def _py_cell_error_code(cell) -> int:
    """Calc error constant, or 0 when the cell is not an error."""
    return int(cell.getError())


@native_test
@with_native_doc("calc")
def test_follow_ref_save_empty_data_still_evaluates(ctx, doc):
    """Native follow save always sends Data: '' — rewriting =PY($A$1) must not 508."""
    from plugin.calc.python.editor import apply_cell_save
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1)")
    doc.calculateAll()
    before_formula = str(formula_cell.getFormula() or "")
    assert formula_cell.getValue() == 42.0, formula_cell.getString()
    parts = PyFormula.parse(before_formula)
    assert parts is not None, before_formula
    assert py_code_arg_is_cell_ref(parts.code), parts.code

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
    assert result.get("ok") is True
    assert code_cell.getString() == "result = 99"
    after = str(formula_cell.getFormula() or "")
    reparsed = PyFormula.parse(after)
    assert reparsed is not None, after
    assert py_code_arg_is_cell_ref(reparsed.code), after
    assert after.count(")") == 1, after
    assert not after.endswith("))"), after
    doc.calculateAll()
    after_err = _py_cell_error_code(formula_cell)
    after_val = formula_cell.getValue()
    assert after_err == 0, (
        f"follow-ref save turned {before_formula!r} "
        f"into {after!r} (err={after_err}, val={after_val})"
    )
    assert float(after_val) == 99.0, f"after {after!r} val={after_val} err={after_err}"


def _addr_tuple(cell):
    addr = cell.getCellAddress()
    return (int(addr.Sheet), int(addr.Column), int(addr.Row))


def _follow_save_live(doc, formula_cell, code_cell, new_code, data_binding_text):
    from plugin.calc.python.editor import apply_cell_save
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref

    stored = str(formula_cell.getFormula() or "")
    parts = PyFormula.parse(stored)
    assert parts is not None, stored
    assert py_code_arg_is_cell_ref(parts.code), parts.code
    result = apply_cell_save(
        doc,
        formula_cell,
        parsed_parts=parts,
        new_code=new_code,
        save_as_plain=False,
        data_binding_text=data_binding_text,
        code_cell=code_cell,
        code_ref=parts.code,
    )
    assert result.get("ok") is True, result
    return stored, parts, str(formula_cell.getFormula() or "")


@native_test
@with_native_doc("calc")
def test_follow_sheet_qualified_refs(ctx, doc):
    """Sheet2.A1 vs Sheet1.A1 must not collapse; quoted sheet names resolve; missing sheets do not."""
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref
    from plugin.calc.python.formula_locator_cache import resolve_code_ref_cell

    sheets = doc.getSheets()
    if not sheets.hasByName("Sheet2"):
        sheets.insertNewByName("Sheet2", sheets.getCount())
    if not sheets.hasByName("My Sheet"):
        sheets.insertNewByName("My Sheet", sheets.getCount())
    sheet1 = sheets.getByIndex(0)
    sheet2 = sheets.getByName("Sheet2")
    named = sheets.getByName("My Sheet")

    code_a1 = sheet2.getCellByPosition(0, 0)
    formula_a1 = sheet1.getCellByPosition(0, 0)
    code_a1.setString("result = 7")
    formula_a1.setFormula("=PY(Sheet2.A1)")
    _unused_stored, parts, after = _follow_save_live(doc, formula_a1, code_a1, "result = 8", "")
    resolved = resolve_code_ref_cell(doc, sheet1, parts.code)
    assert resolved is not None
    assert _addr_tuple(resolved) == _addr_tuple(code_a1)
    assert _addr_tuple(resolved) != _addr_tuple(formula_a1)
    assert code_a1.getString() == "result = 8"
    assert "Sheet2" in after
    reparsed = PyFormula.parse(after)
    assert reparsed is not None
    assert py_code_arg_is_cell_ref(reparsed.code)
    assert after.count(")") == 1

    code_b2 = named.getCellByPosition(1, 1)
    formula_b1 = sheet1.getCellByPosition(1, 0)
    code_b2.setString("result = 3")
    formula_b1.setFormula("=PY('My Sheet'.$B$2; C1:C1)")
    _unused_stored, quoted_parts, quoted_after = _follow_save_live(
        doc, formula_b1, code_b2, "result = 4", "D1:D1"
    )
    resolved_b2 = resolve_code_ref_cell(doc, sheet1, quoted_parts.code)
    assert resolved_b2 is not None
    assert _addr_tuple(resolved_b2) == _addr_tuple(code_b2)
    assert code_b2.getString() == "result = 4"
    assert "My Sheet" in quoted_after
    assert "D1" in quoted_after
    assert quoted_after.count(")") == 1

    try:
        resolve_code_ref_cell(doc, sheet1, "Missing.A1")
    except NoSuchElementException:
        pass
    else:
        raise AssertionError("a missing sheet must raise")


@native_test
@with_native_doc("calc")
def test_follow_data_binding_change_clear_and_two_ranges(ctx, doc):
    """Data lives on the formula cell: change, clear, and two-range rewrite keep the code ref."""
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = np.sum(data)")
    formula_cell.setFormula("=PY($A$1; C1:C1)")
    _unused, parts, after_change = _follow_save_live(
        doc, formula_cell, code_cell, "result = np.mean(data)", "D1:D1"
    )
    assert "$A$1" in after_change or parts.code.replace("$", "") in after_change.replace("$", "")
    if "$" in parts.code:
        assert "$" in after_change, after_change
    assert "D1" in after_change
    assert "C1" not in after_change
    assert after_change.count(")") == 1
    assert "np.mean" not in after_change
    assert code_cell.getString() == "result = np.mean(data)"

    formula_cell.setFormula("=PY($A$1; C1:C1)")
    _unused, unused_parts, after_clear = _follow_save_live(
        doc, formula_cell, code_cell, "result = 2", ""
    )
    assert "C1" not in after_clear
    assert "$A$1" in after_clear or "A1" in after_clear
    assert after_clear.count(")") == 1
    assert not after_clear.endswith("))")
    reparsed = PyFormula.parse(after_clear)
    assert reparsed is not None
    assert py_code_arg_is_cell_ref(reparsed.code)

    formula_cell.setFormula("=PY($A$1; B1:B2; C1:C2)")
    _unused, unused_two, after_two = _follow_save_live(
        doc, formula_cell, code_cell, "result = data", "D1:D2, E1:E2"
    )
    assert "D1" in after_two and "E1" in after_two
    assert "B1" not in after_two
    assert after_two.count(")") == 1


@native_test
@with_native_doc("calc")
def test_follow_python_alias_and_relative_a1(ctx, doc):
    """=PYTHON($A$1) and relative =PY(A1) follow; mixed $ tokens stay on data rewrite."""
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    code_cell.setString("result = 5")
    formula_cell.setFormula("=PYTHON($A$1)")
    before = str(formula_cell.getFormula() or "")
    _unused, parts, after_alias = _follow_save_live(
        doc, formula_cell, code_cell, "result = 6", ""
    )
    assert code_cell.getString() == "result = 6"
    assert after_alias == before
    assert py_code_arg_is_cell_ref(PyFormula.parse(after_alias).code)

    formula_cell.setFormula("=PY(A1; C1:C1)")
    _unused_rel, rel_parts, after_rel = _follow_save_live(
        doc, formula_cell, code_cell, "result = 1", "D1:D1"
    )
    token = rel_parts.code
    assert token.replace("$", "") == "A1"
    assert token in after_rel
    assert "D1" in after_rel
    assert after_rel.count(")") == 1

    formula_cell.setFormula("=PY($A1; C1:C1)")
    _unused, mixed_parts, after_mixed = _follow_save_live(
        doc, formula_cell, code_cell, "result = 1", "E1:E1"
    )
    assert mixed_parts.code in after_mixed
    assert "E1" in after_mixed
    assert after_mixed.count(")") == 1


@native_test
@with_native_doc("calc")
def test_follow_ref_save_lifts_xl_and_cell_evaluates(ctx, doc):
    """Follow-ref save with xl_static_rewrite lifts xl("C1") onto =PY($A$1; C1) and evaluates."""
    from unittest.mock import patch

    from plugin.calc.python.editor import apply_cell_save
    from plugin.calc.python.formula_edit import PyFormula, py_code_arg_is_cell_ref

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(1, 0)
    data_cell = sheet.getCellByPosition(2, 0)
    data_cell.setValue(7)
    code_cell.setString("result = 42")
    formula_cell.setFormula("=PY($A$1)")
    doc.calculateAll()
    assert formula_cell.getValue() == 42.0, formula_cell.getString()
    parts = PyFormula.parse(str(formula_cell.getFormula() or ""))
    assert parts is not None
    assert py_code_arg_is_cell_ref(parts.code), parts.code

    with patch("plugin.calc.python.editor.get_config", return_value=True):
        result = apply_cell_save(
            doc,
            formula_cell,
            parsed_parts=parts,
            new_code='result = float(xl("C1"))',
            save_as_plain=True,
            data_binding_text="",
            code_cell=code_cell,
            code_ref=parts.code,
        )
    assert result.get("ok") is True, result
    assert code_cell.getString() == "result = float(data)"
    reparsed = PyFormula.parse(str(formula_cell.getFormula() or ""))
    assert reparsed is not None
    assert reparsed.data_args() == ["C1"]
    doc.calculateAll()
    assert _py_cell_error_code(formula_cell) == 0
    assert float(formula_cell.getValue()) == 7.0


def _parsed_formula(cell):
    from plugin.calc.python.formula_edit import PyFormula

    stored = str(cell.getFormula() or "")
    parts = PyFormula.parse(stored)
    assert parts is not None, stored
    return stored, parts


def _editor_save(doc, cell):
    from plugin.calc.python.editor import CellEditorSave, data_binding_display, load_python_cell_editor

    code, parts, code_cell, code_ref = load_python_cell_editor(doc, cell)
    save = CellEditorSave(
        doc,
        cell,
        parsed_parts=parts,
        code_cell=code_cell,
        code_ref=code_ref,
    )
    return save, code, data_binding_display(parts)


@native_test
@with_native_doc("calc")
def test_cell_editor_save_keeps_moved_ranges(ctx, doc):
    """Inserting a row moves the formula; Save with unchanged Data keeps the new ranges."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setValue(1)
    sheet.getCellByPosition(0, 1).setValue(2)
    cell = sheet.getCellByPosition(3, 4)
    cell.setFormula('=PY("result=1";A1:A2)')
    save, _code, data = _editor_save(doc, cell)
    sheet.getRows().insertByIndex(0, 1)
    outcome = save("result=2", False, data)
    assert outcome.get("ok") is True, outcome
    stored, parts = _parsed_formula(cell)
    assert parts.code == "result=2", stored
    assert parts.data_args() == ["A2:A3"], stored
    assert int(cell.getCellAddress().Row) == 5
    assert outcome.get("data_binding") == "A2:A3"


@native_test
@with_native_doc("calc")
def test_cell_editor_save_refuses_deleted_row_until_second_save(ctx, doc):
    """Deleting the open cell leaves the UNO object on the neighbour; first Save refuses."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(5, 5)
    cell.setFormula('=PY("result=1")')
    sheet.getCellByPosition(5, 6).setString("neighbour-F7")
    save, _code, data = _editor_save(doc, cell)
    sheet.getRows().removeByIndex(5, 1)
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    assert refused.get("message") == "This cell was moved or changed since you opened it"
    assert sheet.getCellByPosition(5, 5).getString() == "neighbour-F7"
    saved = save("result=2", False, data)
    assert saved.get("ok") is True, saved
    stored, parts = _parsed_formula(sheet.getCellByPosition(5, 5))
    assert parts.code == "result=2", stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_refuses_deleted_sheet_until_second_save(ctx, doc):
    """Deleting the open sheet leaves the UNO object on the same address of the remaining sheet."""
    sheets = doc.getSheets()
    if not sheets.hasByName("Sheet2"):
        sheets.insertNewByName("Sheet2", sheets.getCount())
    sheet1 = sheets.getByIndex(0)
    sheet1.getCellByPosition(0, 0).setString("sheet1-A1")
    cell = sheets.getByName("Sheet2").getCellByPosition(0, 0)
    cell.setFormula('=PY("result=1")')
    save, _code, data = _editor_save(doc, cell)
    sheets.removeByName("Sheet2")
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    assert refused.get("message") == "This cell was moved or changed since you opened it"
    assert sheets.getByIndex(0).getCellByPosition(0, 0).getString() == "sheet1-A1"
    saved = save("result=2", False, data)
    assert saved.get("ok") is True, saved
    stored, parts = _parsed_formula(sheets.getByIndex(0).getCellByPosition(0, 0))
    assert parts.code == "result=2", stored


@native_test
@with_native_doc("calc", reuse=False)
def test_cell_editor_save_closed_document(ctx, doc):
    """Save after close reports that the document was closed and does not write."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(0, 0)
    cell.setFormula('=PY("result=1")')
    save, _code, data = _editor_save(doc, cell)
    TestingFactory.close_doc(doc)
    outcome = save("result=2", False, data)
    assert outcome == {"type": "error", "message": "The document was closed."}


@native_test
@with_native_doc("calc")
def test_cell_editor_save_writes_changed_data_binding(ctx, doc):
    """A Data field the user edited is what Save writes."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(0, 0)
    cell.setFormula('=PY("result=1";A1:A2)')
    save, _code, _data = _editor_save(doc, cell)
    outcome = save("result=1", False, "B1:B2")
    assert outcome.get("ok") is True, outcome
    stored, parts = _parsed_formula(cell)
    assert parts.data_args() == ["B1:B2"], stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_refuses_deleted_row_when_neighbour_has_same_code(ctx, doc):
    """A filled-down =PY() column must not treat the neighbour as the open cell after a row delete."""
    sheet = doc.getSheets().getByIndex(0)
    for row in range(4, 7):
        sheet.getCellByPosition(3, row).setFormula('=PY("result=1";A%d)' % (row + 1))
    cell = sheet.getCellByPosition(3, 4)
    save, _code, data = _editor_save(doc, cell)
    sheet.getRows().removeByIndex(4, 1)
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    assert refused.get("message") == "This cell was moved or changed since you opened it"
    stored, parts = _parsed_formula(sheet.getCellByPosition(3, 4))
    assert parts.code == "result=1", stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_refuses_deleted_copied_sheet(ctx, doc):
    """Deleting a copied sheet leaves the UNO object on the original sheet at the same address."""
    sheets = doc.getSheets()
    sheet1 = sheets.getByIndex(0)
    sheet1.getCellByPosition(0, 0).setFormula('=PY("result=1";B1)')
    sheets.copyByName(sheet1.getName(), "Copy", sheets.getCount())
    cell = sheets.getByName("Copy").getCellByPosition(0, 0)
    save, _code, data = _editor_save(doc, cell)
    sheets.removeByName("Copy")
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    assert refused.get("message") == "This cell was moved or changed since you opened it"
    stored, parts = _parsed_formula(sheets.getByIndex(0).getCellByPosition(0, 0))
    assert parts.code == "result=1", stored


def _launched_editor(doc, cell):
    from plugin.calc.python import editor as ed

    code, parts, code_cell, code_ref = ed.load_python_cell_editor(doc, cell)
    with patch.object(ed, "launch_monaco_editor") as launch:
        ed._launch_editor_with_code(
            MagicMock(), doc, cell, initial_code=code, parsed_parts=parts, exe="python", code_cell=code_cell, code_ref=code_ref
        )
    return launch.call_args.kwargs["load_message"], launch.call_args.kwargs["on_save"]


@native_test
@with_native_doc("calc")
def test_refreshed_load_refuses_deleted_row(ctx, doc):
    """A row deleted before the load is re-read leaves the UNO object on the neighbour; first Save refuses."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(5, 5)
    cell.setFormula('=PY("result=1")')
    sheet.getCellByPosition(5, 6).setFormula('=PY("neighbour=1")')
    load, save = _launched_editor(doc, cell)
    sheet.getRows().removeByIndex(5, 1)
    load = load["_refresh"](load)
    assert load["code"] == "result=1"
    refused = save("result=2", False, "")
    assert refused.get("type") == "error", refused
    stored, parts = _parsed_formula(sheet.getCellByPosition(5, 5))
    assert parts.code == "neighbour=1", stored


@native_test
@with_native_doc("calc")
def test_refreshed_load_refuses_deleted_sheet(ctx, doc):
    """A sheet deleted before the load is re-read leaves the UNO object on another sheet; first Save refuses."""
    sheets = doc.getSheets()
    if not sheets.hasByName("Sheet2"):
        sheets.insertNewByName("Sheet2", sheets.getCount())
    sheets.getByIndex(0).getCellByPosition(0, 0).setString("sheet1-A1")
    cell = sheets.getByName("Sheet2").getCellByPosition(0, 0)
    cell.setFormula('=PY("result=1")')
    load, save = _launched_editor(doc, cell)
    sheets.removeByName("Sheet2")
    load = load["_refresh"](load)
    assert load["code"] == "result=1"
    refused = save("result=2", False, "")
    assert refused.get("type") == "error", refused
    assert sheets.getByIndex(0).getCellByPosition(0, 0).getString() == "sheet1-A1"


@native_test
@with_native_doc("calc")
def test_cell_editor_save_overwrite_keeps_moved_ranges(ctx, doc):
    """A confirmed overwrite of a cell that is still in place keeps the formula's moved ranges."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(3, 4)
    cell.setFormula('=PY("result=1";A1:A2)')
    save, _code, data = _editor_save(doc, cell)
    sheet.getRows().insertByIndex(0, 1)
    cell.setFormula('=PY("result=9";A2:A3)')
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    saved = save("result=2", False, data)
    assert saved.get("ok") is True, saved
    stored, parts = _parsed_formula(cell)
    assert parts.code == "result=2", stored
    assert parts.data_args() == ["A2:A3"], stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_overwrite_keeps_ranges_after_sheet_rename(ctx, doc):
    """Renaming the sheet and inserting a row: confirmed Save keeps the moved ranges."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(3, 4)
    cell.setFormula('=PY("result=1";A1:A2)')
    save, _code, data = _editor_save(doc, cell)
    sheet.setName("Input")
    sheet.getRows().insertByIndex(0, 1)
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    saved = save("result=2", False, data)
    assert saved.get("ok") is True, saved
    stored, parts = _parsed_formula(cell)
    assert parts.code == "result=2", stored
    assert parts.data_args() == ["A2:A3"], stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_overwrite_points_formula_at_moved_code_cell(ctx, doc):
    """After a row insert and a replaced formula, confirmed Save writes a ref to the code cell."""
    from plugin.calc.python.formula_locator_cache import resolve_code_ref_cell

    sheet = doc.getSheets().getByIndex(0)
    code_cell = sheet.getCellByPosition(0, 0)
    formula_cell = sheet.getCellByPosition(3, 0)
    code_cell.setString("result=1")
    formula_cell.setFormula("=PY($A$1;C1:C2)")
    save, _code, _data = _editor_save(doc, formula_cell)
    sheet.getRows().insertByIndex(0, 1)
    formula_cell.setString("note")
    sheet.getCellByPosition(0, 0).setString("HEADER")
    refused = save("result=2", True, "C5:C6")
    assert refused.get("type") == "error", refused
    saved = save("result=2", True, "C5:C6")
    assert saved.get("ok") is True, saved
    stored, parts = _parsed_formula(formula_cell)
    live_code = sheet.getCellByPosition(0, 1)
    resolved = resolve_code_ref_cell(doc, sheet, parts.code)
    assert live_code.getString() == "result=2", stored
    addr = resolved.getCellAddress()
    assert int(addr.Column) == 0 and int(addr.Row) == 1, stored


@native_test
@with_native_doc("calc")
def test_cell_editor_save_after_deleted_overwrite_follows_inserted_row(ctx, doc):
    """After overwriting a deleted cell, a later insert must move the live formula, not a dead object."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(3, 4)
    cell.setFormula('=PY("result=1")')
    sheet.getCellByPosition(3, 5).setString("n")
    save, _code, data = _editor_save(doc, cell)
    sheet.getRows().removeByIndex(4, 1)
    refused = save("result=2", False, data)
    assert refused.get("type") == "error", refused
    saved = save("result=2", False, data)
    assert saved.get("ok") is True, saved
    sheet.getRows().insertByIndex(0, 1)
    stored, parts = _parsed_formula(sheet.getCellByPosition(3, 5))
    assert parts.code == "result=2", stored
    again = save("result=3", False, data)
    assert again.get("ok") is True, again
    stored, parts = _parsed_formula(sheet.getCellByPosition(3, 5))
    assert parts.code == "result=3", stored
    neighbour = str(sheet.getCellByPosition(3, 4).getFormula() or "")
    assert "result=3" not in neighbour
