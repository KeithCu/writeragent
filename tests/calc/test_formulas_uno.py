# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from com.sun.star.table import CellAddress

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    execute_calc_tool as _execute_calc_tool,
    with_native_doc,
)


@native_test
@with_native_doc("calc")
def test_write_formula_range(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(doc, ctx, "write_range", {"range": "A1", "values": "Hello"})
    assert res.get("status") == "ok", f"write_range failed: {res}"
    assert active_sheet.getCellByPosition(0, 0).getString() == "Hello", "Value mismatch"

    # Batch write
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["B1", "B2"], "values": "Batch"})
    assert active_sheet.getCellByPosition(1, 0).getString() == "Batch", "Batch write cell 1 failed"
    assert active_sheet.getCellByPosition(1, 1).getString() == "Batch", "Batch write cell 2 failed"

    # Single cell: commas in comments / prose must not split into multiple "cells"
    comment = "Note: see section 3, paragraph 2."
    res_comment = _execute_calc_tool(doc, ctx, "write_range", {"range": "C1", "values": comment})
    assert res_comment.get("status") == "ok", f"write_range comment failed: {res_comment}"
    assert active_sheet.getCellByPosition(2, 0).getString() == comment, "Comma in single-cell comment mangled"

    jp_sentence = "Hello ケイス, this is a test."
    res_jp = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D1"], "values": jp_sentence})
    assert res_jp.get("status") == "ok", f"write_range JP sentence failed: {res_jp}"
    assert active_sheet.getCellByPosition(3, 0).getString() == jp_sentence, "Comma in single-cell prose mangled"

    # Two cells in one contiguous range: delimited text is refused; send a 2-D array.
    res_refused = _execute_calc_tool(doc, ctx, "write_range", {"range": "E1:F1", "values": "Left,Right"})
    assert res_refused.get("status") == "error", res_refused
    assert res_refused.get("code") == "INVALID_PARAM", res_refused
    assert active_sheet.getCellByPosition(4, 0).getString() == ""
    assert active_sheet.getCellByPosition(5, 0).getString() == ""

    res_two = _execute_calc_tool(doc, ctx, "write_range", {"range": "E1:F1", "values": [["Left", "Right"]]})
    assert res_two.get("status") == "ok", f"write_range two-cell 2-D array failed: {res_two}"
    assert active_sheet.getCellByPosition(4, 0).getString() == "Left"
    assert active_sheet.getCellByPosition(5, 0).getString() == "Right"


@native_test
@with_native_doc("calc")
def test_write_2d_array_from_anchor_cell(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()

    # Raw CSV string at an anchor cell is refused without writing anything.
    res_csv = _execute_calc_tool(doc, ctx, "write_range", {
        "values": "Name,Age\nAlice,30\nBob,25",
        "range": "E1",
    })
    assert res_csv.get("status") == "error", res_csv
    assert res_csv.get("code") == "INVALID_PARAM", res_csv
    assert active_sheet.getCellByPosition(4, 0).getString() == ""  # E1
    assert active_sheet.getCellByPosition(4, 1).getString() == ""  # E2
    assert active_sheet.getCellByPosition(5, 1).getString() == ""  # F2

    res1 = _execute_calc_tool(doc, ctx, "write_range", {
        "values": [["Name", "Age"], ["Alice", 30], ["Bob", 25]],
        "range": "E1",
    })
    assert res1.get("status") == "ok", f"2-D array write failed: {res1}"
    assert active_sheet.getCellByPosition(4, 0).getString() == "Name"  # E1
    assert active_sheet.getCellByPosition(5, 1).getValue() == 30.0     # F2
    assert active_sheet.getCellByPosition(5, 2).getValue() == 25.0     # F3

    res3 = _execute_calc_tool(doc, ctx, "write_range", {
        "values": [["Person", "Description"], ["Carol", "Smart, Funny, Tall"]],
        "range": "E5",
    })
    assert res3.get("status") == "ok", f"2-D array with comma text failed: {res3}"
    assert active_sheet.getCellByPosition(5, 5).getString() == "Smart, Funny, Tall"  # F6

    res_multiline = _execute_calc_tool(doc, ctx, "write_range", {
        "values": [["Line one\nLine two"]],
        "range": "H1",
    })
    assert res_multiline.get("status") == "ok", res_multiline
    assert active_sheet.getCellByPosition(7, 0).getString() == "Line one\nLine two"  # H1
    assert active_sheet.getCellByPosition(7, 1).getString() == ""  # H2


@native_test
@with_native_doc("calc")
def test_write_formula_range_compound_undo(ctx, doc):
    """Bulk write_range should group undo (one step reverts all ranges)."""
    active_sheet = doc.getCurrentController().getActiveSheet()
    _execute_calc_tool(doc, ctx, "write_range", {"range": ["G1", "G2"], "values": "undo-test"})
    assert active_sheet.getCellByPosition(6, 0).getString() == "undo-test"
    assert active_sheet.getCellByPosition(6, 1).getString() == "undo-test"

    um = doc.getUndoManager()
    assert um is not None, "Expected UndoManager on Calc document"
    assert um.isUndoPossible(), "Expected compound undo step after write_range"
    um.undo()
    assert active_sheet.getCellByPosition(6, 0).getString() == "", "G1 should revert after single undo"
    assert active_sheet.getCellByPosition(6, 1).getString() == "", "G2 should revert after single undo"


@native_test
@with_native_doc("calc")
def test_cross_sheet_formula(ctx, doc):
    sheets = doc.getSheets()

    # Create Sheet2 if it doesn't exist
    if not sheets.hasByName("Sheet2"):
        sheets.insertNewByName("Sheet2", sheets.getCount())

    sheet2 = sheets.getByName("Sheet2")
    # Set a target value
    sheet2.getCellByPosition(0, 0).setValue(100.0) # Sheet2.A1 = 100

    # Active sheet is usually Sheet1
    active_sheet = doc.getCurrentController().getActiveSheet()

    res = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["D1"],
        "values": "=Sheet2.A1 * 2"
    })

    assert res.get("status") == "ok", f"write_range failed: {res}"

    # Verify the formula is set and evaluates properly
    cell = active_sheet.getCellByPosition(3, 0) # D1
    assert cell.getFormula() == "=Sheet2.A1*2" or cell.getFormula() == "=Sheet2.A1 * 2"

    # Wait for formula recalculation or force if necessary.
    # Usually in LibreOffice UNO it computes immediately, but we can verify formula strings safely.
    assert cell.getValue() == 200.0, f"Cross-sheet formula did not compute to 200.0, got {cell.getValue()}"


def _formula_compact(cell) -> str:
    """Compare formulas without LO spacing differences."""
    return (cell.getFormula() or "").replace(" ", "")


@native_test
@with_native_doc("calc")
def test_write_formula_range_source_copies_block_and_adjusts_refs(ctx, doc):
    """source-only copy uses source extent; relative refs shift, $ stay."""
    active = doc.getCurrentController().getActiveSheet()
    active.getCellByPosition(0, 0).setValue(10.0)  # A1
    active.getCellByPosition(0, 1).setValue(20.0)  # A2
    write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["B1"],
        "values": "=A1*2",
    })
    assert write.get("status") == "ok", f"seed formula failed: {write}"
    write_abs = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["C1"],
        "values": "=$A$1*2",
    })
    assert write_abs.get("status") == "ok", f"seed absolute failed: {write_abs}"
    active.getCellByPosition(3, 0).setString("x")  # D1
    active.getCellByPosition(4, 0).setString("y")  # E1

    res = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["B2"],
        "source": "B1",
    })
    assert res.get("status") == "ok", f"source copy failed: {res}"
    assert res.get("rows_copied") == 1
    assert res.get("cols_copied") == 1
    assert _formula_compact(active.getCellByPosition(1, 1)) == "=A2*2"
    assert active.getCellByPosition(1, 1).getValue() == 40.0

    res_abs = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["C2"],
        "source": "C1",
    })
    assert res_abs.get("status") == "ok", f"absolute copy failed: {res_abs}"
    assert _formula_compact(active.getCellByPosition(2, 1)) == "=$A$1*2"
    assert active.getCellByPosition(2, 1).getValue() == 20.0

    res_block = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["D5"],
        "source": "D1:E1",
    })
    assert res_block.get("status") == "ok", f"block copy failed: {res_block}"
    assert res_block.get("rows_copied") == 1
    assert res_block.get("cols_copied") == 2
    assert active.getCellByPosition(3, 4).getString() == "x"
    assert active.getCellByPosition(4, 4).getString() == "y"


@native_test
@with_native_doc("calc")
def test_write_formula_range_source_cross_sheet(ctx, doc):
    """Sheet1.A1:C3 → Sample.A1 copies the 3×3 block onto the new tab."""
    sheets = doc.getSheets()
    src_name = doc.getCurrentController().getActiveSheet().getName()
    src = sheets.getByName(src_name)
    for row in range(3):
        for col in range(3):
            src.getCellByPosition(col, row).setValue(float(row * 3 + col + 1))

    created = _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Sample"})
    assert created.get("status") == "ok", f"sheet_create failed: {created}"
    assert "no cells copied" in created.get("message", "")
    sample = sheets.getByName("Sample")
    assert sample.getCellByPosition(0, 0).getValue() == 0.0

    res = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["Sample.A1"],
        "source": f"{src_name}.A1:C3",
    })
    assert res.get("status") == "ok", f"cross-sheet source copy failed: {res}"
    assert res.get("rows_copied") == 3
    assert res.get("cols_copied") == 3
    for row in range(3):
        for col in range(3):
            expected = float(row * 3 + col + 1)
            got = sample.getCellByPosition(col, row).getValue()
            assert got == expected, f"Sample cell ({col},{row}) expected {expected}, got {got}"


@native_test
@with_native_doc("calc")
def test_list_calc_functions(ctx, doc):
    # Test listing all functions (no filter)
    res = _execute_calc_tool(doc, ctx, "list_functions", {})
    assert res.get("status") == "ok", f"list_functions failed: {res}"
    functions = res.get("functions", [])
    assert len(functions) > 100, f"Expected many functions, got {len(functions)}"

    # Test filtering by name
    res_filter = _execute_calc_tool(doc, ctx, "list_functions", {"filter": "SUM"})
    assert res_filter.get("status") == "ok", f"list_functions with filter failed: {res_filter}"
    filtered_funcs = res_filter.get("functions", [])
    assert len(filtered_funcs) > 0, "No functions returned for filter 'SUM'"
    for f in filtered_funcs:
        assert "SUM" in f["name"].upper() or "SUM" in f["description"].upper(), f"Function {f['name']} does not contain 'SUM'"

    # Test filtering by description (e.g. 'hyperbolic')
    res_desc = _execute_calc_tool(doc, ctx, "list_functions", {"filter": "hyperbolic"})
    assert res_desc.get("status") == "ok", f"list_functions with description filter failed: {res_desc}"
    desc_funcs = res_desc.get("functions", [])
    assert len(desc_funcs) > 0, "No functions returned for description filter 'hyperbolic'"
    for f in desc_funcs:
        assert "HYPERBOLIC" in f["name"].upper() or "HYPERBOLIC" in f["description"].upper(), f"Function {f['name']} does not contain 'hyperbolic'"


@native_test
@with_native_doc("calc")
def test_evaluate_formula(ctx, doc):
    from plugin.calc.formulas import EvaluateFormula
    from plugin.framework.tool import ToolContext

    tctx = ToolContext(doc, ctx, "calc", {}, "test")
    eval_tool = EvaluateFormula()

    # Simple valid formula evaluation
    res = eval_tool.execute(tctx, formula="=2+3", cell="A1")
    assert res.get("status") == "ok", f"evaluate_formula failed: {res}"
    assert res.get("result") == 5.0, f"Expected 5.0, got {res.get('result')}"
    assert res.get("result_type") == "formula", f"Expected formula type, got {res.get('result_type')}"

    # Text formula evaluation
    res_text = eval_tool.execute(tctx, formula='=CONCATENATE("Hello"; " "; "World")', cell="A1")
    assert res_text.get("status") == "ok", f"evaluate_formula text failed: {res_text}"
    assert res_text.get("result") == "Hello World", f"Expected 'Hello World', got {res_text.get('result')}"

    # Relative formula evaluation utilizing copied sheet cell values
    active_sheet = doc.getCurrentController().getActiveSheet()
    active_sheet.getCellByPosition(0, 0).setValue(10.0) # A1
    active_sheet.getCellByPosition(1, 0).setValue(20.0) # B1

    res_rel = eval_tool.execute(tctx, formula="=A1+B1", cell="C1")
    assert res_rel.get("status") == "ok", f"evaluate_formula relative failed: {res_rel}"
    assert res_rel.get("result") == 30.0, f"Expected 30.0, got {res_rel.get('result')}"

    # Error formula evaluation (e.g. division by zero)
    res_err = eval_tool.execute(tctx, formula="=1/0", cell="A1")
    assert res_err.get("status") == "error", f"Expected error status, got {res_err}"
    assert res_err.get("code") == "CALC_ERROR", f"Expected CALC_ERROR, got {res_err}"
    assert "error_code" in res_err, f"Expected error_code in response: {res_err}"
    assert "#DIV/0!" in res_err.get("message", ""), f"Expected division by zero message, got {res_err.get('message')}"

    # Cross-sheet formula and sheet-local named range with a relative sheet part (Src.$A$1)
    # on the active sheet must keep pointing at Src on the copy rather than shifting to Decoy.
    # With Src(0)=20, Decoy(1)=2000, active(2) copied to 3 (+1), unrestored refs shift to Decoy.A1.
    sheets = doc.getSheets()
    sheets.insertNewByName("Src", 0)
    sheets.insertNewByName("Decoy", 1)
    sheets.getByName("Src").getCellByPosition(0, 0).setValue(20.0)
    sheets.getByName("Decoy").getCellByPosition(0, 0).setValue(2000.0)
    active_sheet.getCellByPosition(3, 0).setFormula("=Src.A1")  # D1
    assert active_sheet.getCellByPosition(3, 0).getValue() == 20.0
    active_idx = active_sheet.getRangeAddress().Sheet
    active_sheet.NamedRanges.addNewByName("LocalRel", "Src.$A$1", CellAddress(Sheet=active_idx, Column=0, Row=0), 0)
    active_sheet.getCellByPosition(3, 1).setFormula("=LocalRel")  # D2
    assert active_sheet.getCellByPosition(3, 1).getValue() == 20.0

    um = doc.getUndoManager() if hasattr(doc, "getUndoManager") else None
    titles_before = list(um.getAllUndoActionTitles()) if um else []
    was_modified = doc.isModified() if hasattr(doc, "isModified") else False

    res_cross = eval_tool.execute(tctx, formula="=D1", cell="E1")
    assert res_cross.get("status") == "ok", f"evaluate_formula cross-sheet failed: {res_cross}"
    assert res_cross.get("result") == 20.0, f"Expected 20.0, got {res_cross.get('result')}"

    res_nr_direct = eval_tool.execute(tctx, formula="=LocalRel", cell="E1")
    assert res_nr_direct.get("status") == "ok", f"evaluate_formula local named range failed: {res_nr_direct}"
    assert res_nr_direct.get("result") == 20.0, f"Expected 20.0, got {res_nr_direct.get('result')}"
    res_nr_cell = eval_tool.execute(tctx, formula="=D2", cell="E1")
    assert res_nr_cell.get("status") == "ok", f"evaluate_formula cell using local named range failed: {res_nr_cell}"
    assert res_nr_cell.get("result") == 20.0, f"Expected 20.0, got {res_nr_cell.get('result')}"

    # Numeric zero formula evaluation
    res_zero = eval_tool.execute(tctx, formula="=1-1", cell="A1")
    assert res_zero.get("status") == "ok", f"evaluate_formula zero failed: {res_zero}"
    assert res_zero.get("result") == 0.0, f"Expected 0.0, got {res_zero.get('result')}"
    assert isinstance(res_zero.get("result"), float), "Expected float 0.0"

    # String zero formula evaluation
    res_str_zero = eval_tool.execute(tctx, formula='="0"', cell="A1")
    assert res_str_zero.get("status") == "ok", f"evaluate_formula string zero failed: {res_str_zero}"
    assert res_str_zero.get("result") == "0", f"Expected '0', got {res_str_zero.get('result')}"
    assert isinstance(res_str_zero.get("result"), str), "Expected string '0'"

    # Verify no temporary evaluation sheet was left behind
    sheet_names = doc.getSheets().getElementNames()
    assert not any(name.startswith("__wa_eval_copy_") for name in sheet_names), f"Leftover eval sheets: {sheet_names}"

    # Verify undo history and modified status are unchanged
    titles_after = list(um.getAllUndoActionTitles()) if um else []
    assert titles_after == titles_before, f"Undo actions changed: {titles_after} vs {titles_before}"
    if hasattr(doc, "isModified"):
        assert doc.isModified() == was_modified, f"isModified changed from {was_modified} to {doc.isModified()}"

    # With AutoCalc off, evaluate_formula still calculates the copy; only the live cells
    # the formula reads (and == forced formulas) recalculate, while other dirty live cells
    # and isAutomaticCalculationEnabled / isModified stay unchanged.
    active_sheet.getCellByPosition(0, 0).setValue(10.0)
    active_sheet.getCellByPosition(1, 0).setValue(20.0)
    active_sheet.getCellByPosition(2, 0).setFormula("=A1+B1")
    src_sheet = sheets.getByName("Src")
    src_sheet.getCellByPosition(0, 0).setValue(1.0)
    src_sheet.getCellByPosition(2, 0).setFormula("=A1*10")  # C1
    src_sheet.getCellByPosition(3, 0).setFormula("=A1*7")   # D1
    doc.calculate()
    assert active_sheet.getCellByPosition(2, 0).getValue() == 30.0
    assert src_sheet.getCellByPosition(2, 0).getValue() == 10.0
    assert src_sheet.getCellByPosition(3, 0).getValue() == 7.0
    doc.enableAutomaticCalculation(False)
    try:
        active_sheet.getCellByPosition(0, 0).setValue(100.0)
        src_sheet.getCellByPosition(0, 0).setValue(5.0)
        assert active_sheet.getCellByPosition(2, 0).getValue() == 30.0
        assert src_sheet.getCellByPosition(2, 0).getValue() == 10.0
        assert src_sheet.getCellByPosition(3, 0).getValue() == 7.0
        doc.setModified(False)
        res_ac_sum = eval_tool.execute(tctx, formula="=A1+B1", cell="E1")
        assert res_ac_sum.get("status") == "ok", f"evaluate_formula AutoCalc off failed: {res_ac_sum}"
        assert res_ac_sum.get("result") == 120.0, f"Expected 120.0, got {res_ac_sum.get('result')}"
        res_ac_err = eval_tool.execute(tctx, formula="=1/0", cell="E1")
        assert res_ac_err.get("status") == "error" and res_ac_err.get("code") == "CALC_ERROR"
        assert res_ac_err.get("error_code") == 532
        res_ac_other = eval_tool.execute(tctx, formula="=Src.C1", cell="E1")
        assert res_ac_other.get("status") == "ok", f"evaluate_formula other-sheet AutoCalc off failed: {res_ac_other}"
        assert res_ac_other.get("result") == 50.0, f"Expected 50.0, got {res_ac_other.get('result')}"
        assert doc.isAutomaticCalculationEnabled() is False
        assert doc.isModified() is False
        assert active_sheet.getCellByPosition(2, 0).getValue() == 30.0
        assert src_sheet.getCellByPosition(3, 0).getValue() == 7.0
    finally:
        doc.enableAutomaticCalculation(True)
