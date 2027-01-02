# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for Calc auto-spill behavior."""

from __future__ import annotations

import functools
import json
import time
from collections.abc import Callable
from typing import Any

from com.sun.star.sheet.CellDeleteMode import UP
from com.sun.star.sheet.GeneralFunction import SUM
from com.sun.star.table.CellContentType import EMPTY

from plugin.calc.python.formula_locator_cache import FormulaOrigin, is_matching_py_formula
from plugin.calc.python.sheet_modify import ensure_sheet_modify_listener, flush_sheet_modify_pass_for_tests
from plugin.calc.python.spill import (
    SPILL_CLEAR_FLAGS,
    PreparedSpill,
    perform_deferred_spill,
    prepare_auto_spill,
    queue_deferred_spill_write,
)
from plugin.calc.python.workbook_state import WorkbookState
from plugin.doc.udprops import get_document_property
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile


def _spill_calc_test(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a Calc spill UNO test with soffice AutoCalc disabled.

    These tests call perform_deferred_spill from the test process, whose WorkbookState is separate
    from the one in soffice. When soffice interprets the formula it spills the same cells itself,
    and this process then sees them as user data and blocks the spill. With AutoCalc off a plain
    formula cell is never interpreted by a read (ScFormulaCell::NeedsInterpret,
    sc/inc/formulacell.hxx), and UNO setFormula passes bInteraction=false to
    ScDocFunc::SetFormulaCell (sc/source/ui/docshell/docfunc.cxx), so it is not interpreted there either.
    The pooled-doc reset (_reset_calc_doc in tests/testing_utils.py) turns AutoCalc back on.
    """

    @functools.wraps(fn)
    def _wrapper(ctx: Any, doc: Any) -> Any:
        doc.enableAutomaticCalculation(False)
        return fn(ctx, doc)

    return native_test(with_native_doc("calc")(_wrapper))


@_spill_calc_test
def test_blocked_respill_clears_previous_cells_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        assert sheet.getCellByPosition(0, 1).getValue() == 2.0
        assert sheet.getCellByPosition(0, 2).getValue() == 3.0

        # Block row 3 (A4) and try to spill 4 rows via late-collision path.
        sheet.getCellByPosition(0, 3).setValue(7.0)
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3], [4]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )

        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getType() == EMPTY
        assert sheet.getCellByPosition(0, 3).getValue() == 7.0
        st.flush_spill_registry()
        raw = get_document_property(doc, "WriterAgentSpillRegistry", "")
        data = json.loads(raw)
        assert data[f"{sheet_name}:0,0"]["rows"] == 1

        # Prepare-time release path: spill 3 rows again, then block and flush debounce token.
        sheet.getCellByPosition(0, 3).setString("")
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        sheet.getCellByPosition(0, 3).setValue(8.0)
        res = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, origin_cell, sheet_name, 0, 0),
            code,
            [[1], [2], [3], [4]],
        )
        assert res == "#SPILL!"
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getType() == EMPTY
        assert sheet.getCellByPosition(0, 3).getValue() == 8.0
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert data[f"{sheet_name}:0,0"]["rows"] == 1
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_blocked_respill_protected_sheet_keeps_record_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    sheet.getCellByPosition(0, 0).setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        sheet.getCellByPosition(0, 3).setValue(7.0)
        sheet.protect("")
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3], [4]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )

        # Protected cells cannot be cleared; record keeps ownership (rows == 3).
        assert sheet.getCellByPosition(0, 1).getValue() == 2.0
        assert sheet.getCellByPosition(0, 2).getValue() == 3.0
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert data[f"{sheet_name}:0,0"]["rows"] == 3

        # After unprotecting and freeing A4, the formula can reclaim its cells.
        sheet.unprotect("")
        sheet.getCellByPosition(0, 3).setString("")
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3], [4]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        assert sheet.getCellByPosition(0, 1).getValue() == 2.0
        assert sheet.getCellByPosition(0, 2).getValue() == 3.0
        assert sheet.getCellByPosition(0, 3).getValue() == 4.0
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert data[f"{sheet_name}:0,0"]["rows"] == 4
    finally:
        sheet.unprotect("")
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_insert_then_immediate_recalc_respills_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    sheet.getCellByPosition(0, 0).setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        ensure_sheet_modify_listener(ctx, doc, sheet)
        st.flush_spill_registry()
        saved_before = get_document_property(doc, "WriterAgentSpillRegistry", "")

        sheet.getRows().insertByIndex(0, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        origin_cell = sheet.getCellByPosition(0, 1)
        grid4 = [[10], [20], [30], [40]]
        prepared = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, origin_cell, sheet_name, 1, 0),
            code,
            grid4,
        )
        assert isinstance(prepared, PreparedSpill)
        assert get_document_property(doc, "WriterAgentSpillRegistry", "") == saved_before

        queue_deferred_spill_write(st, doc, prepared, grid4)
        st.debounce.flush_for_tests(f"spill:{sheet_name}:1:0")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert sheet.getCellByPosition(0, 0).getType() == EMPTY
        assert [sheet.getCellByPosition(0, r).getValue() for r in (2, 3, 4)] == [20.0, 30.0, 40.0]
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert list(data.keys()) == [f"{sheet_name}:1,0"]
        assert data[f"{sheet_name}:1,0"]["rows"] == 4

        # Two inserts in one debounce window with a prepare and queued write after each.
        sheet.getRows().insertByIndex(0, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        grid_a = [[100], [200], [300], [400]]
        prep_a = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, sheet.getCellByPosition(0, 2), sheet_name, 2, 0),
            code,
            grid_a,
        )
        assert isinstance(prep_a, PreparedSpill)
        queue_deferred_spill_write(st, doc, prep_a, grid_a)
        sheet.getRows().insertByIndex(0, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        grid_two = [[101], [202], [303], [404]]
        prep_b = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, sheet.getCellByPosition(0, 3), sheet_name, 3, 0),
            code,
            grid_two,
        )
        assert isinstance(prep_b, PreparedSpill)
        queue_deferred_spill_write(st, doc, prep_b, grid_two)
        st.debounce.flush_for_tests(f"spill:{sheet_name}:2:0")
        st.debounce.flush_for_tests(f"spill:{sheet_name}:3:0")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert [sheet.getCellByPosition(0, r).getValue() for r in (4, 5, 6)] == [202.0, 303.0, 404.0]

        # Delete rows above: still respills and clears the shrunk tail (A5).
        sheet.getRows().removeByIndex(0, 2)
        st.debounce.cancel(f"sheet:{sheet_name}")
        grid_del = [[7], [8], [9]]
        prep_del = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, sheet.getCellByPosition(0, 1), sheet_name, 1, 0),
            code,
            grid_del,
        )
        assert isinstance(prep_del, PreparedSpill)
        queue_deferred_spill_write(st, doc, prep_del, grid_del)
        st.debounce.flush_for_tests(f"spill:{sheet_name}:1:0")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert [sheet.getCellByPosition(0, r).getValue() for r in (2, 3)] == [8.0, 9.0]
        assert sheet.getCellByPosition(0, 4).getType() == EMPTY
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_insert_pass_first_then_recalc_write_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    sheet.getCellByPosition(0, 0).setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(
            sheet_name,
            0,
            0,
            [[1], [2], [3]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        ensure_sheet_modify_listener(ctx, doc, sheet)
        st.flush_spill_registry()
        saved_before = get_document_property(doc, "WriterAgentSpillRegistry", "")

        sheet.getRows().insertByIndex(0, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        origin_cell = sheet.getCellByPosition(0, 1)
        grid4 = [[10], [20], [30], [40]]
        prepared = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, origin_cell, sheet_name, 1, 0),
            code,
            grid4,
        )
        assert isinstance(prepared, PreparedSpill)
        assert get_document_property(doc, "WriterAgentSpillRegistry", "") == saved_before

        queue_deferred_spill_write(st, doc, prepared, grid4)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert (sheet_name, 0, 0) not in st.spills
        assert st.spills[(sheet_name, 1, 0)].rows == 3

        st.debounce.flush_for_tests(f"spill:{sheet_name}:1:0")
        assert sheet.getCellByPosition(0, 0).getType() == EMPTY
        assert [sheet.getCellByPosition(0, r).getValue() for r in (2, 3, 4)] == [20.0, 30.0, 40.0]
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert list(data.keys()) == [f"{sheet_name}:1,0"]
        assert data[f"{sheet_name}:1,0"]["rows"] == 4
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_adjacent_spills_survive_row_insert_recalc_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code_a = "result = [[1, 2]]"
    code_b = "result = [[3, 4, 5]]"
    sheet.getCellByPosition(0, 0).setFormula(f'=PY("{code_a}")')
    sheet.getCellByPosition(0, 1).setFormula(f'=PY("{code_b}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(sheet_name, 0, 0, [[1, 2]], doc=doc, sheet=sheet, code=code_a, key=key)
        perform_deferred_spill(sheet_name, 1, 0, [[3, 4, 5]], doc=doc, sheet=sheet, code=code_b, key=key)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        sheet.getRows().insertByIndex(0, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        prep_a = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, sheet.getCellByPosition(0, 1), sheet_name, 1, 0), code_a, [[10, 20]]
        )
        prep_b = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, sheet.getCellByPosition(0, 2), sheet_name, 2, 0), code_b, [[30, 40, 50]]
        )
        assert isinstance(prep_a, PreparedSpill)
        assert isinstance(prep_b, PreparedSpill)
        queue_deferred_spill_write(st, doc, prep_a, [[10, 20]])
        queue_deferred_spill_write(st, doc, prep_b, [[30, 40, 50]])
        st.debounce.flush_for_tests(f"spill:{sheet_name}:1:0")
        st.debounce.flush_for_tests(f"spill:{sheet_name}:2:0")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert sheet.getCellByPosition(1, 0).getType() == EMPTY
        assert sheet.getCellByPosition(2, 0).getType() == EMPTY
        assert sheet.getCellByPosition(1, 1).getValue() == 20.0
        assert sheet.getCellByPosition(1, 2).getValue() == 40.0
        assert sheet.getCellByPosition(2, 2).getValue() == 50.0
        st.flush_spill_registry()
        data = json.loads(get_document_property(doc, "WriterAgentSpillRegistry", ""))
        assert set(data.keys()) == {f"{sheet_name}:1,0", f"{sheet_name}:2,0"}
        assert data[f"{sheet_name}:1,0"]["cols"] == 2
        assert data[f"{sheet_name}:2,0"]["cols"] == 3
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_cut_formula_does_not_take_over_user_cells_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(sheet_name, 4, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        ensure_sheet_modify_listener(ctx, doc, sheet)
        sheet.getCellByPosition(5, 9).setValue(1.0)  # F10
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert st.used_ends[sheet_name] == (9, 5)

        sheet.getCellByPosition(3, 5).setValue(500.0)  # D6
        sheet.moveRange(
            sheet.getCellByPosition(3, 4).getCellAddress(),
            sheet.getCellRangeByPosition(0, 4, 0, 4).getRangeAddress(),
        )
        res = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, sheet.getCellByPosition(3, 4), sheet_name, 4, 3),
            code,
            [[1], [2], [3]],
        )
        assert res == "#SPILL!"
        st.debounce.flush_for_tests(f"spill:{sheet_name}:4:3")
        assert sheet.getCellByPosition(0, 5).getValue() == 2.0
        assert sheet.getCellByPosition(0, 6).getValue() == 3.0
        assert sheet.getCellByPosition(3, 5).getValue() == 500.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_growth_check_matches_cell_types_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3, 4]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        sheet.getAnnotations().insertNew(sheet.getCellByPosition(0, 1).getCellAddress(), "note")
        sheet.getCellByPosition(0, 2).setPropertyValue("CellBackColor", 0xFF0000)

        origin = FormulaOrigin(sheet, origin_cell, sheet_name, 0, 0)
        assert isinstance(prepare_auto_spill(ctx, doc, st, origin, code, [[1], [2], [3]]), PreparedSpill)

        sheet.getCellByPosition(0, 3).setFormula('=""')
        assert prepare_auto_spill(ctx, doc, st, origin, code, [[1], [2], [3], [4]]) == "#SPILL!"
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_paste_with_blank_corner_keeps_pasted_table_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheet.getCellByPosition(9, 30).setValue(1.0)  # J31 anchor keeps delta == (0, 0)

    code = "result = [[1, 2], [3, 4], [5, 6]]"
    sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(
            sheet_name,
            4,
            0,
            [[1, 2], [3, 4], [5, 6]],
            doc=doc,
            sheet=sheet,
            code=code,
            key=key,
        )
        assert (sheet_name, 4, 0) in st.spills
        st.used_ends[sheet_name] = (30, 9)

        # Source table at D5:E7 with blank top-left D5.
        sheet.getCellByPosition(4, 4).setString("Jan")
        sheet.getCellByPosition(3, 5).setString("Ann")
        sheet.getCellByPosition(4, 5).setValue(10.0)
        sheet.getCellByPosition(3, 6).setString("Bob")
        sheet.getCellByPosition(4, 6).setValue(20.0)

        sheet.copyRange(
            sheet.getCellByPosition(0, 4).getCellAddress(),
            sheet.getCellRangeByPosition(3, 4, 4, 6).getRangeAddress(),
        )
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (sheet_name, 4, 0) not in st.spills
        assert sheet.getCellByPosition(0, 4).getType() == EMPTY
        assert sheet.getCellByPosition(1, 4).getString() == "Jan"
        assert sheet.getCellByPosition(0, 5).getString() == "Ann"
        assert sheet.getCellByPosition(1, 5).getValue() == 10.0
        assert sheet.getCellByPosition(0, 6).getString() == "Bob"
        assert sheet.getCellByPosition(1, 6).getValue() == 20.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_delete_cells_up_keeps_pulled_values_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheet.getCellByPosition(9, 30).setValue(1.0)

    code = "result = [[1, 2, 3]]"
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)

        # Case 1: Delete Cells UP pulls empty A6 and user B6:C6=(100, 200) into row 5.
        sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')
        perform_deferred_spill(
            sheet_name, 4, 0, [[1, 2, 3]], doc=doc, sheet=sheet, code=code, key=key
        )
        assert (sheet_name, 4, 0) in st.spills
        assert sheet.getCellByPosition(1, 4).getValue() == 2.0
        sheet.getCellByPosition(1, 5).setValue(100.0)
        sheet.getCellByPosition(2, 5).setValue(200.0)
        st.used_ends[sheet_name] = (30, 9)

        sheet.removeRange(sheet.getCellRangeByPosition(0, 4, 2, 4).getRangeAddress(), UP)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (sheet_name, 4, 0) not in st.spills
        assert sheet.getCellByPosition(0, 4).getType() == EMPTY
        assert sheet.getCellByPosition(1, 4).getValue() == 100.0
        assert sheet.getCellByPosition(2, 4).getValue() == 200.0

        # Case 2: Delete Cells UP pulls =PY("other") into A5 and user B6:C6=(300, 400) into row 5.
        sheet.getCellRangeByPosition(0, 4, 2, 5).clearContents(SPILL_CLEAR_FLAGS)
        sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')
        perform_deferred_spill(
            sheet_name, 4, 0, [[1, 2, 3]], doc=doc, sheet=sheet, code=code, key=key
        )
        assert (sheet_name, 4, 0) in st.spills
        assert sheet.getCellByPosition(1, 4).getValue() == 2.0
        sheet.getCellByPosition(0, 5).setFormula('=PY("other")')
        sheet.getCellByPosition(1, 5).setValue(300.0)
        sheet.getCellByPosition(2, 5).setValue(400.0)
        st.used_ends[sheet_name] = (30, 9)

        sheet.removeRange(sheet.getCellRangeByPosition(0, 4, 2, 4).getRangeAddress(), UP)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (sheet_name, 4, 0) not in st.spills
        assert is_matching_py_formula(sheet.getCellByPosition(0, 4).getFormula(), "other", sheet=sheet, doc=doc)
        assert sheet.getCellByPosition(1, 4).getValue() == 300.0
        assert sheet.getCellByPosition(2, 4).getValue() == 400.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_delete_cells_up_then_respill_keeps_pulled_values_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheet.getCellByPosition(9, 30).setValue(1.0)

    code = "result = [[1, 2, 3]]"
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')
        perform_deferred_spill(
            sheet_name, 4, 0, [[1, 2, 3]], doc=doc, sheet=sheet, code=code, key=key
        )
        assert (sheet_name, 4, 0) in st.spills
        sheet.getCellByPosition(0, 5).setFormula('=PY("other")')
        sheet.getCellByPosition(1, 5).setValue(100.0)
        sheet.getCellByPosition(2, 5).setValue(200.0)
        st.used_ends[sheet_name] = (30, 9)

        sheet.removeRange(sheet.getCellRangeByPosition(0, 4, 2, 4).getRangeAddress(), UP)
        # Respill runs before the modify pass.
        perform_deferred_spill(
            sheet_name, 4, 0, [[7, 8, 9]], doc=doc, sheet=sheet, code="other", key=key
        )
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (sheet_name, 4, 0) not in st.spills
        assert sheet.getCellByPosition(1, 4).getValue() == 100.0
        assert sheet.getCellByPosition(2, 4).getValue() == 200.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_insert_respill_of_neighbour_formula_keeps_user_cells_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        # x at A5 (row 4) has spilled; y at A4 (row 3) is blocked by user data in B4:C4.
        sheet.getCellByPosition(0, 4).setFormula('=PY("x")')
        perform_deferred_spill(
            sheet_name, 4, 0, [[1, 2, 3]], doc=doc, sheet=sheet, code="x", key=key
        )
        assert (sheet_name, 4, 0) in st.spills
        sheet.getCellByPosition(0, 3).setFormula('=PY("y")')
        sheet.getCellByPosition(1, 3).setValue(100.0)
        sheet.getCellByPosition(2, 3).setValue(200.0)
        st.used_ends[sheet_name] = (4, 2)

        # Insert row above row 4: y shifts to A5 (row 4), x shifts to A6 (row 5).
        sheet.getRows().insertByIndex(3, 1)
        perform_deferred_spill(
            sheet_name, 4, 0, [[7, 8, 9]], doc=doc, sheet=sheet, code="y", key=key
        )
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (sheet_name, 4, 0) not in st.spills
        assert (sheet_name, 5, 0) in st.spills
        assert st.spills[(sheet_name, 5, 0)].code == "x"
        assert sheet.getCellByPosition(1, 4).getValue() == 100.0
        assert sheet.getCellByPosition(2, 4).getValue() == 200.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_constant_or_formula_over_origin_leaves_block_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheet.getCellByPosition(9, 30).setValue(1.0)
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        for replacement in ("42", "=SUM(1)"):
            sheet.getCellRangeByPosition(0, 4, 0, 6).clearContents(SPILL_CLEAR_FLAGS)
            code = f"result = [1, 2, {replacement!r}]"
            sheet.getCellByPosition(0, 4).setFormula(f'=PY("{code}")')
            perform_deferred_spill(
                sheet_name, 4, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key
            )
            assert (sheet_name, 4, 0) in st.spills
            assert sheet.getCellByPosition(0, 5).getValue() == 2.0
            st.used_ends[sheet_name] = (30, 9)

            if replacement == "42":
                sheet.getCellByPosition(0, 4).setValue(42.0)
            else:
                sheet.getCellByPosition(0, 4).setFormula(replacement)
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            assert (sheet_name, 4, 0) not in st.spills
            assert sheet.getCellByPosition(0, 5).getValue() == 2.0
            assert sheet.getCellByPosition(0, 6).getValue() == 3.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_emptied_or_edited_formula_still_clears_block_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheet.getCellByPosition(9, 30).setValue(1.0)
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)

        # 1. Empty origin after an earlier edited neighbour -> clears entire block.
        sheet.getCellByPosition(0, 4).setFormula('=PY("a")')
        perform_deferred_spill(sheet_name, 4, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code="a", key=key)
        assert (sheet_name, 4, 0) in st.spills
        st.used_ends[sheet_name] = (30, 9)
        sheet.getCellByPosition(0, 5).setValue(50.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        sheet.getCellByPosition(0, 4).setFormula("")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert (sheet_name, 4, 0) not in st.spills
        assert sheet.getCellByPosition(0, 5).getType() == EMPTY
        assert sheet.getCellByPosition(0, 6).getType() == EMPTY

        # 2. Code edit with pass first, after an earlier edited neighbour.
        sheet.getCellByPosition(0, 4).setFormula('=PY("b1")')
        perform_deferred_spill(sheet_name, 4, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code="b1", key=key)
        assert (sheet_name, 4, 0) in st.spills
        sheet.getCellByPosition(0, 5).setValue(60.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        sheet.getCellByPosition(0, 4).setFormula('=PY("b2")')
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert sheet.getCellByPosition(0, 6).getType() == EMPTY
        perform_deferred_spill(sheet_name, 4, 0, [[10], [20]], doc=doc, sheet=sheet, code="b2", key=key)
        assert sheet.getCellByPosition(0, 5).getValue() == 20.0
        assert sheet.getCellByPosition(0, 6).getType() == EMPTY

        # 3. Code edit with write first, after an earlier edited neighbour.
        sheet.getCellByPosition(0, 4).setFormula('=PY("c1")')
        perform_deferred_spill(sheet_name, 4, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code="c1", key=key)
        assert (sheet_name, 4, 0) in st.spills
        sheet.getCellByPosition(0, 5).setValue(70.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        sheet.getCellByPosition(0, 4).setFormula('=PY("c2")')
        perform_deferred_spill(sheet_name, 4, 0, [[11], [22]], doc=doc, sheet=sheet, code="c2", key=key)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert sheet.getCellByPosition(0, 5).getValue() == 22.0
        assert sheet.getCellByPosition(0, 6).getType() == EMPTY
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_delete_through_spill_body_keeps_shifted_user_data_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        sheet.getCellByPosition(0, 3).setValue(999.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        # Delete row 2 through the spill body: A4 (999.0) shifts up into A3.
        sheet.getRows().removeByIndex(1, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")

        # Recalc before the modify pass must block and preserve shifted user data.
        res = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, origin_cell, sheet_name, 0, 0),
            code,
            [[1], [2], [3]],
        )
        assert res == "#SPILL!"
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0

        # Late deferred spill before the pass also sees the collision and preserves A3.
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0

        # Blocked release already cleared A2 and set the record to 1 x 1; modify pass keeps it 1 x 1 and preserves A3.
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (1, 1)
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0

        # A 2-row result fits in the cleared A2 and preserves A3.
        perform_deferred_spill(sheet_name, 0, 0, [[10], [20]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(0, 1).getValue() == 20.0
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_delete_through_spill_body_with_nothing_below_refills_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    origin_cell = sheet.getCellByPosition(2, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        # Data on the left (A1:B3) and spill in C1:C3 with nothing below.
        for r in range(3):
            sheet.getCellByPosition(0, r).setValue(float(r + 1))
            sheet.getCellByPosition(1, r).setValue(float(r + 10))
        perform_deferred_spill(sheet_name, 0, 2, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        # Delete middle row: C1:C2 survives and refills on recalc before or after the pass.
        sheet.getRows().removeByIndex(1, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        prep = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, origin_cell, sheet_name, 0, 2), code, [[10], [20]]
        )
        assert isinstance(prep, PreparedSpill)
        perform_deferred_spill(sheet_name, 0, 2, [[10], [20]], doc=doc, sheet=sheet, code=code, key=key)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert sheet.getCellByPosition(2, 1).getValue() == 20.0
        assert (st.spills[(sheet_name, 0, 2)].rows, st.spills[(sheet_name, 0, 2)].cols) == (2, 1)
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_delete_shifts_dependent_user_formula_into_spill_body_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        sheet.getCellByPosition(0, 3).setFormula("=A1*2")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        # Delete row 2: =A1*2 shifts into A3 inside the old spill rectangle.
        sheet.getRows().removeByIndex(1, 1)
        st.debounce.cancel(f"sheet:{sheet_name}")
        res = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, origin_cell, sheet_name, 0, 0), code, [[1], [2], [3]]
        )
        assert res == "#SPILL!"
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 2).getFormula() == "=A1*2"
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_delete_shifts_constant_and_formula_keeps_constant_after_formula_cleared_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [1, 2, 3, 4]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3], [4]], doc=doc, sheet=sheet, code=code, key=key)
        sheet.getCellByPosition(0, 4).setValue(999.0)
        sheet.getCellByPosition(0, 5).setFormula("=SUM(D1:D9)")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        # Delete rows 2-3: A5 (999.0) shifts to A3 and A6 (=SUM(D1:D9)) shifts to A4.
        sheet.getRows().removeByIndex(1, 2)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (2, 1)

        # User clears the shifted-in formula at A4; A3 (999.0) is outside the shrunk record.
        sheet.getCellByPosition(0, 3).setFormula("")
        sheet.getCellByPosition(0, 3).setString("")
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        perform_deferred_spill(sheet_name, 0, 0, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_col_delete_through_spill_body_keeps_shifted_user_data_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [[1, 2, 3]]"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        perform_deferred_spill(sheet_name, 0, 0, [[1, 2, 3]], doc=doc, sheet=sheet, code=code, key=key)
        sheet.getCellByPosition(3, 0).setValue(888.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        # Delete column B through the spill body: D1 (888.0) shifts left into C1.
        sheet.getColumns().removeByIndex(1, 1)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (1, 2)
        assert sheet.getCellByPosition(1, 0).getValue() == 3.0
        assert sheet.getCellByPosition(2, 0).getValue() == 888.0
        res = prepare_auto_spill(
            ctx,
            doc,
            st,
            FormulaOrigin(sheet, origin_cell, sheet_name, 0, 0),
            code,
            [[1, 2, 3]],
        )
        assert res == "#SPILL!"
        assert sheet.getCellByPosition(2, 0).getValue() == 888.0
        perform_deferred_spill(sheet_name, 0, 0, [[10, 20]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(1, 0).getValue() == 20.0
        assert sheet.getCellByPosition(2, 0).getValue() == 888.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_scalar_or_empty_result_clears_stale_spill_uno(ctx, doc):
    from plugin.calc.python.function import build_cell_context, finalize_python_return

    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = get_val()"
    origin_cell = sheet.getCellByPosition(0, 0)
    origin_cell.setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)

        # 1. Multi-cell spill -> scalar result clears old spilled tail.
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(0, 1).getValue() == 2.0
        assert sheet.getCellByPosition(0, 2).getValue() == 3.0

        cell_ctx = build_cell_context(ctx, doc, code, on_main=True)
        assert finalize_python_return(cell_ctx, 42) == 42.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getType() == EMPTY
        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (1, 1)

        # 2. 2D multi-cell spill -> empty list result clears all spilled neighbours.
        perform_deferred_spill(sheet_name, 0, 0, [[10, 20], [30, 40]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(1, 0).getValue() == 20.0
        assert sheet.getCellByPosition(1, 1).getValue() == 40.0

        cell_ctx = build_cell_context(ctx, doc, code, on_main=True)
        assert finalize_python_return(cell_ctx, []) == ""
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(1, 0).getType() == EMPTY
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(1, 1).getType() == EMPTY
        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (1, 1)

        # 3. Edited formula to different scalar code clears tail with no leftover 3 x 1 record.
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        new_code = "result = 99"
        origin_cell.setFormula(f'=PY("{new_code}")')
        cell_ctx = build_cell_context(ctx, doc, new_code, on_main=True)
        assert finalize_python_return(cell_ctx, 99) == 99.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getType() == EMPTY
        assert (sheet_name, 0, 0) not in st.spills

        # 4. Scalar result respects _owned_rect after a row delete shifts user data into the old tail.
        origin_cell.setFormula(f'=PY("{code}")')
        perform_deferred_spill(sheet_name, 0, 0, [[1], [2], [3]], doc=doc, sheet=sheet, code=code, key=key)
        sheet.getCellByPosition(0, 3).setValue(999.0)
        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

        sheet.getRows().removeByIndex(1, 1)
        cell_ctx = build_cell_context(ctx, doc, code, on_main=True)
        assert finalize_python_return(cell_ctx, 7) == 7.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        assert sheet.getCellByPosition(0, 2).getValue() == 999.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_scalar_result_protected_sheet_keeps_record_uno(ctx, doc):
    from plugin.calc.python.function import build_cell_context, finalize_python_return

    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = get_val()"
    sheet.getCellByPosition(0, 0).setFormula(f'=PY("{code}")')

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        perform_deferred_spill(sheet_name, 0, 0, [[10], [20]], doc=doc, sheet=sheet, code=code, key=key)
        assert sheet.getCellByPosition(0, 1).getValue() == 20.0

        sheet.protect("")
        cell_ctx = build_cell_context(ctx, doc, code, on_main=True)
        assert finalize_python_return(cell_ctx, 42) == 42.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getValue() == 20.0
        rec = st.spills[(sheet_name, 0, 0)]
        assert (rec.rows, rec.cols) == (2, 1)

        sheet.unprotect("")
        assert finalize_python_return(cell_ctx, 42) == 42.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getType() == EMPTY
        rec_after = st.spills[(sheet_name, 0, 0)]
        assert (rec_after.rows, rec_after.cols) == (1, 1)
    finally:
        if sheet.isProtected():
            sheet.unprotect("")
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_code_in_cell_ref_auto_spills_uno(ctx, doc):
    from plugin.calc.python.function import build_cell_context, finalize_python_return

    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    sheets.insertNewByName("CodeSheet", 1)
    code_sheet = sheets.getByName("CodeSheet")

    code_same = "[[1, 2], [3, 4]]"
    sheet.getCellByPosition(3, 0).setString(code_same)  # D1
    sheet.getCellByPosition(0, 0).setFormula("=PY(D1)")  # A1

    code_cross = "[[10], [20]]"
    code_sheet.getCellByPosition(0, 0).setString(code_cross)  # CodeSheet.A1
    sheet.getCellByPosition(0, 4).setFormula("=PY(CodeSheet.A1)")  # A5

    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key
    try:
        cell_ctx = build_cell_context(ctx, doc, code_same, on_main=True)
        assert finalize_python_return(cell_ctx, [[1, 2], [3, 4]]) == 1.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")

        assert sheet.getCellByPosition(1, 0).getValue() == 2.0
        assert sheet.getCellByPosition(0, 1).getValue() == 3.0
        assert sheet.getCellByPosition(1, 1).getValue() == 4.0
        rec = st.spills[(sheet_name, 0, 0)]
        assert (rec.rows, rec.cols) == (2, 2)

        cross_ctx = build_cell_context(ctx, doc, code_cross, on_main=True)
        assert finalize_python_return(cross_ctx, [[10], [20]]) == 10.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:4:0")
        assert sheet.getCellByPosition(0, 5).getValue() == 20.0
        assert (st.spills[(sheet_name, 4, 0)].rows, st.spills[(sheet_name, 4, 0)].cols) == (2, 1)

        flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        assert (sheet_name, 0, 0) in st.spills
        assert (sheet_name, 4, 0) in st.spills

        # Edit the code cell to a smaller result without changing =PY(D1) formula text;
        # the old tail must clear via foreign + cleanup_orphans.
        smaller_code = "[[7], [8]]"
        sheet.getCellByPosition(3, 0).setString(smaller_code)
        smaller_ctx = build_cell_context(ctx, doc, smaller_code, on_main=True)
        assert finalize_python_return(smaller_ctx, [[7], [8]]) == 7.0
        st.debounce.flush_for_tests(f"spill:{sheet_name}:0:0")
        assert sheet.getCellByPosition(0, 1).getValue() == 8.0
        assert sheet.getCellByPosition(1, 0).getType() == EMPTY
        assert sheet.getCellByPosition(1, 1).getType() == EMPTY
        assert (st.spills[(sheet_name, 0, 0)].rows, st.spills[(sheet_name, 0, 0)].cols) == (2, 1)
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_and_col_insert_inside_spill_clears_shifted_tail_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key

    def _reset_sheet() -> None:
        sheet.getCellRangeByPosition(0, 0, 10, 25).clearContents(SPILL_CLEAR_FLAGS)
        st.spills.clear()
        st.used_ends.pop(sheet_name, None)

    def _respill(origin_row: int, origin_col: int, code: str, grid: list[list[Any]], *, pass_first: bool) -> None:
        if pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        else:
            st.debounce.cancel(f"sheet:{sheet_name}")
        origin_cell = sheet.getCellByPosition(origin_col, origin_row)
        prep = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, origin_cell, sheet_name, origin_row, origin_col), code, grid
        )
        assert isinstance(prep, PreparedSpill)
        perform_deferred_spill(
            sheet_name, origin_row, origin_col, grid, doc=doc, sheet=sheet, code=code, key=key
        )
        if not pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        for pass_first in (True, False):
            # 1. Row inserted inside a 4 x 1 block at B2:B5; old B6 clears and column SUM matches.
            _reset_sheet()
            code = "result = [[10], [20], [30], [40]]"
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            perform_deferred_spill(
                sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
            )
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            sheet.getRows().insertByIndex(3, 1)
            assert sheet.getCellByPosition(1, 5).getValue() == 40.0
            _respill(1, 1, code, [[100], [200], [300], [400]], pass_first=pass_first)
            assert [sheet.getCellByPosition(1, r).getValue() for r in (2, 3, 4)] == [200.0, 300.0, 400.0]
            assert sheet.getCellByPosition(1, 5).getType() == EMPTY
            assert sheet.getCellRangeByPosition(1, 0, 1, 19).computeFunction(SUM) == 900.0
            assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 1)

            # 2. Row inserted inside a 4 x 3 block at B2:D5; old B6:D6 clears and column SUMs match.
            _reset_sheet()
            code = "result = [[10, 11, 12], [20, 21, 22], [30, 31, 32], [40, 41, 42]]"
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            old_4x3 = [[10, 11, 12], [20, 21, 22], [30, 31, 32], [40, 41, 42]]
            new_4x3 = [[100, 101, 102], [200, 201, 202], [300, 301, 302], [400, 401, 402]]
            perform_deferred_spill(sheet_name, 1, 1, old_4x3, doc=doc, sheet=sheet, code=code, key=key)
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            sheet.getRows().insertByIndex(3, 1)
            assert [sheet.getCellByPosition(c, 5).getValue() for c in (1, 2, 3)] == [40.0, 41.0, 42.0]
            _respill(1, 1, code, new_4x3, pass_first=pass_first)
            for c in (1, 2, 3):
                assert sheet.getCellByPosition(c, 5).getType() == EMPTY
            assert sheet.getCellRangeByPosition(1, 0, 1, 19).computeFunction(SUM) == 900.0
            assert sheet.getCellRangeByPosition(2, 0, 2, 19).computeFunction(SUM) == 1004.0
            assert sheet.getCellRangeByPosition(3, 0, 3, 19).computeFunction(SUM) == 1008.0
            assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 3)

            # 3. Column inserted inside a 4 x 3 block at B2:D5; old E2:E5 clears.
            _reset_sheet()
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            perform_deferred_spill(sheet_name, 1, 1, old_4x3, doc=doc, sheet=sheet, code=code, key=key)
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            sheet.getColumns().insertByIndex(2, 1)
            assert [sheet.getCellByPosition(4, r).getValue() for r in (1, 2, 3, 4)] == [12.0, 22.0, 32.0, 42.0]
            _respill(1, 1, code, new_4x3, pass_first=pass_first)
            for r in (1, 2, 3, 4):
                assert sheet.getCellByPosition(4, r).getType() == EMPTY
            assert [sheet.getCellByPosition(3, r).getValue() for r in (1, 2, 3, 4)] == [102.0, 202.0, 302.0, 402.0]
            assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 3)

            # 4. Two rows inserted at once inside a 4 x 1 block at B2:B5; old B6:B7 both clear.
            _reset_sheet()
            code = "result = [[10], [20], [30], [40]]"
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            perform_deferred_spill(
                sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
            )
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            sheet.getRows().insertByIndex(3, 2)
            assert [sheet.getCellByPosition(1, r).getValue() for r in (5, 6)] == [30.0, 40.0]
            _respill(1, 1, code, [[100], [200], [300], [400]], pass_first=pass_first)
            assert [sheet.getCellByPosition(1, r).getValue() for r in (2, 3, 4)] == [200.0, 300.0, 400.0]
            assert sheet.getCellByPosition(1, 5).getType() == EMPTY
            assert sheet.getCellByPosition(1, 6).getType() == EMPTY
            assert sheet.getCellRangeByPosition(1, 0, 1, 19).computeFunction(SUM) == 900.0
            assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 1)
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_row_insert_preserves_user_data_below_spill_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [[10], [20], [30], [40]]"
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key

    def _reset_sheet() -> None:
        sheet.getCellRangeByPosition(0, 0, 10, 25).clearContents(SPILL_CLEAR_FLAGS)
        st.spills.clear()
        st.used_ends.pop(sheet_name, None)

    def _respill(*, pass_first: bool) -> None:
        if pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        else:
            st.debounce.cancel(f"sheet:{sheet_name}")
        origin_cell = sheet.getCellByPosition(1, 1)
        grid = [[100], [200], [300], [400]]
        prep = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, origin_cell, sheet_name, 1, 1), code, grid
        )
        assert isinstance(prep, PreparedSpill)
        perform_deferred_spill(sheet_name, 1, 1, grid, doc=doc, sheet=sheet, code=code, key=key)
        if not pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        for pass_first in (True, False):
            # 1. User's number right below the block (both distinct and equal to last spill value 40)
            # survives when a row is inserted inside the block.
            for user_val in (999.0, 40.0):
                _reset_sheet()
                sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
                perform_deferred_spill(
                    sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
                )
                sheet.getCellByPosition(1, 5).setValue(user_val)  # B6 right below B2:B5
                flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

                sheet.getRows().insertByIndex(3, 1)
                assert sheet.getCellByPosition(1, 5).getValue() == 40.0  # shifted spill tail
                assert sheet.getCellByPosition(1, 6).getValue() == user_val  # shifted user cell
                _respill(pass_first=pass_first)
                assert sheet.getCellByPosition(1, 5).getType() == EMPTY
                assert sheet.getCellByPosition(1, 6).getValue() == user_val

            # 2. Row inserted below the block, with user data right below (equal to 40) and further down:
            # nothing outside the block is cleared.
            _reset_sheet()
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            perform_deferred_spill(
                sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
            )
            sheet.getCellByPosition(1, 5).setValue(40.0)  # B6 right below block, equals last value
            sheet.getCellByPosition(1, 7).setValue(777.0)  # B8 further down
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            sheet.getRows().insertByIndex(6, 1)  # insert below B6, shifting B8 -> B9
            _respill(pass_first=pass_first)
            assert [sheet.getCellByPosition(1, r).getValue() for r in (2, 3, 4)] == [200.0, 300.0, 400.0]
            assert sheet.getCellByPosition(1, 5).getValue() == 40.0
            assert sheet.getCellByPosition(1, 8).getValue() == 777.0

            # Also insert right between the block and user data (at B6, shifting B6 -> B7, B9 -> B10),
            # with B6 equal to the block's current last value (400.0).
            sheet.getCellByPosition(1, 5).setValue(400.0)
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
            sheet.getRows().insertByIndex(5, 1)
            _respill(pass_first=pass_first)
            assert sheet.getCellByPosition(1, 5).getType() == EMPTY
            assert sheet.getCellByPosition(1, 6).getValue() == 400.0
            assert sheet.getCellByPosition(1, 9).getValue() == 777.0
    finally:
        WorkbookState.forget_key(key)


@_spill_calc_test
def test_dragged_spill_cell_survives_respill_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet_name = str(sheet.getName() or "Sheet1")
    code = "result = [[10], [20], [30], [40]]"
    st = WorkbookState.for_doc(doc)
    assert st is not None
    key = st.key

    def _reset_sheet() -> None:
        sheet.getCellRangeByPosition(0, 0, 10, 25).clearContents(SPILL_CLEAR_FLAGS)
        st.spills.clear()
        st.used_ends.pop(sheet_name, None)

    def _respill(*, pass_first: bool) -> None:
        if pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)
        else:
            st.debounce.cancel(f"sheet:{sheet_name}")
        origin_cell = sheet.getCellByPosition(1, 1)
        grid = [[100], [200], [300], [400]]
        prep = prepare_auto_spill(
            ctx, doc, st, FormulaOrigin(sheet, origin_cell, sheet_name, 1, 1), code, grid
        )
        assert isinstance(prep, PreparedSpill)
        perform_deferred_spill(sheet_name, 1, 1, grid, doc=doc, sheet=sheet, code=code, key=key)
        if not pass_first:
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

    try:
        ensure_sheet_modify_listener(ctx, doc, sheet)
        for pass_first in (True, False):
            # Dragging the last spilled cell (B5) three rows down to B8 with nothing below it
            # leaves the held XCellRange unchanged, so the record must not grow or clear B8.
            _reset_sheet()
            sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
            perform_deferred_spill(
                sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
            )
            flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

            src_range = sheet.getCellRangeByPosition(1, 4, 1, 4)
            dest_cell = sheet.getCellByPosition(1, 7)
            sheet.moveRange(dest_cell.getCellAddress(), src_range.getRangeAddress())
            assert sheet.getCellByPosition(1, 4).getType() == EMPTY
            assert sheet.getCellByPosition(1, 7).getValue() == 40.0

            _respill(pass_first=pass_first)
            assert sheet.getCellByPosition(1, 7).getValue() == 40.0
            assert [sheet.getCellByPosition(1, r).getValue() for r in (2, 3, 4)] == [200.0, 300.0, 400.0]
            assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 1)

            if pass_first:
                # Overwriting the dragged cell after the modify pass must also survive respill.
                _reset_sheet()
                sheet.getCellByPosition(1, 1).setFormula(f'=PY("{code}")')
                perform_deferred_spill(
                    sheet_name, 1, 1, [[10], [20], [30], [40]], doc=doc, sheet=sheet, code=code, key=key
                )
                flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

                src_range = sheet.getCellRangeByPosition(1, 4, 1, 4)
                dest_cell = sheet.getCellByPosition(1, 7)
                sheet.moveRange(dest_cell.getCellAddress(), src_range.getRangeAddress())
                flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

                sheet.getCellByPosition(1, 7).setValue(12345.0)
                flush_sheet_modify_pass_for_tests(ctx, doc, sheet, sheet_name=sheet_name)

                _respill(pass_first=True)
                assert sheet.getCellByPosition(1, 7).getValue() == 12345.0
                assert [sheet.getCellByPosition(1, r).getValue() for r in (2, 3, 4)] == [200.0, 300.0, 400.0]
                assert (st.spills[(sheet_name, 1, 1)].rows, st.spills[(sheet_name, 1, 1)].cols) == (4, 1)
    finally:
        WorkbookState.forget_key(key)


def _wait_for_value(pred: Callable[[], bool], description: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {description}")


def _sample_values(read: Callable[[], Any], count: int = 20, interval: float = 0.05) -> list[Any]:
    samples: list[Any] = []
    for _idx in range(count):
        samples.append(read())
        time.sleep(interval)
    return samples


@native_test(nightly=True)
@with_native_doc("calc", hidden=False, reuse=False)
def test_volatile_spill_settles_without_flicker_uno(ctx, doc):
    """A volatile spilling =PY() writes once and does not loop or flicker #SPILL!."""
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        c1 = sheet.getCellByPosition(2, 0)
        d1 = sheet.getCellByPosition(3, 0)
        c1.setFormula('=PY("import time; result = [[data, time.time()]]";RAND())')
        _wait_for_value(lambda: d1.getValue() > 0.0, "D1 timestamp")
        samples = _sample_values(d1.getValue)
        assert len(set(samples)) == 1, f"D1 changed across reads: {samples}"
        assert c1.getString() != "#SPILL!"


@native_test(nightly=True)
@with_native_doc("calc", hidden=False, reuse=False)
def test_two_volatile_spills_both_settle_uno(ctx, doc):
    """Two distinct volatile spilling =PY() formulas both write and stay settled."""
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        c1 = sheet.getCellByPosition(2, 0)
        d1 = sheet.getCellByPosition(3, 0)
        c3 = sheet.getCellByPosition(2, 2)
        d3 = sheet.getCellByPosition(3, 2)
        c1.setFormula('=PY("import time; result = [[data, time.time()]]";RAND())')
        c3.setFormula('=PY("import time; result = [[data, time.time() + 1.0]]";RAND())')
        _wait_for_value(lambda: d1.getValue() > 0.0 and d3.getValue() > 0.0, "D1 and D3 timestamps")
        samples = _sample_values(lambda: (d1.getValue(), d3.getValue()))
        assert len({s[0] for s in samples}) == 1, f"D1 changed across reads: {samples}"
        assert len({s[1] for s in samples}) == 1, f"D3 changed across reads: {samples}"
        assert c1.getString() != "#SPILL!"
        assert c3.getString() != "#SPILL!"


@native_test(nightly=True)
@with_native_doc("calc", hidden=False, reuse=False)
def test_dependent_spill_updates_on_unrelated_edit_uno(ctx, doc):
    """A non-volatile spilling =PY() reading a volatile spill updates once per edit and stays settled."""
    with repo_venv_in_profile():
        sheet = doc.getSheets().getByIndex(0)
        c1 = sheet.getCellByPosition(2, 0)
        d1 = sheet.getCellByPosition(3, 0)
        c3 = sheet.getCellByPosition(2, 2)
        d3 = sheet.getCellByPosition(3, 2)
        c1.setFormula('=PY("import time; result = [[data, time.time()]]";RAND())')
        c3.setFormula('=PY("result = [[data, data * 2]]";D1)')
        _wait_for_value(
            lambda: d1.getValue() > 0.0 and d3.getValue() == d1.getValue() * 2,
            "initial D1 and D3 values",
        )
        old_d1 = d1.getValue()
        sheet.getCellByPosition(25, 99).setValue(1)
        _wait_for_value(
            lambda: d1.getValue() > 0.0 and d1.getValue() != old_d1 and d3.getValue() == d1.getValue() * 2,
            "updated D1 and D3 values",
        )
        samples = _sample_values(lambda: (d1.getValue(), c3.getValue(), d3.getValue()))
        assert len(set(samples)) == 1, f"dependent spill changed across reads: {samples}"
        d1_val, c3_val, d3_val = samples[0]
        assert c3_val == d1_val
        assert d3_val == d1_val * 2
