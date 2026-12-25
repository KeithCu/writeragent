# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from plugin.doc.compound_undo import undo_titles
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import execute_calc_tool as _execute_calc_tool, with_native_doc


@native_test
@with_native_doc("calc")
def test_create_sheet(ctx, doc):
    res = _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "NewSheet"})
    assert res.get("status") == "ok", f"sheet_create failed: {res}"
    assert "no cells copied" in res.get("message", "")
    assert doc.getSheets().hasByName("NewSheet"), "Sheet not created"


@native_test
@with_native_doc("calc")
def test_rename_duplicate_sheet(ctx, doc):
    _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "SheetA"})
    _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "SheetB"})

    # Attempt to rename SheetB to SheetA
    res_dup = _execute_calc_tool(doc, ctx, "sheet_rename", {"old_name": "SheetB", "new_name": "SheetA"})
    assert res_dup.get("status") == "error"
    assert res_dup.get("code") == "INVALID_PARAM"
    assert doc.getSheets().hasByName("SheetB")


@native_test
@with_native_doc("calc")
def test_sheet_copy_move_hide_and_list_objects(ctx, doc):
    _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Extra"})
    copy_res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Extra", "new_name": "ExtraCopy"})
    assert copy_res.get("status") == "ok", copy_res
    move_res = _execute_calc_tool(doc, ctx, "sheet_move", {"sheet": "ExtraCopy", "position": 0})
    assert move_res.get("status") == "ok", move_res
    listed = _execute_calc_tool(doc, ctx, "sheet_list", {})
    assert listed.get("status") == "ok", listed
    rows = listed.get("result") or []
    assert rows and isinstance(rows[0], dict) and "visible" in rows[0]
    for name in ("Extra", "ExtraCopy"):
        hide_ok = _execute_calc_tool(doc, ctx, "sheet_hide", {"sheet": name, "visible": False})
        assert hide_ok.get("status") == "ok", hide_ok
    hide_err = _execute_calc_tool(doc, ctx, "sheet_hide", {"sheet": "Sheet1", "visible": False})
    assert hide_err.get("status") == "error", hide_err
    assert "only visible" in hide_err.get("message", "")


@native_test
@with_native_doc("calc")
def test_delete_only_visible_sheet_refused_uno(ctx, doc):
    assert _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "HiddenTab"}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "sheet_hide", {"sheet": "HiddenTab", "visible": False}).get("status") == "ok"

    for spelling in ("Sheet1", "sheet1"):
        res = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": spelling})
        assert res.get("status") == "error" and res.get("code") == "INVALID_PARAM", res
        assert "HiddenTab" in res.get("message", ""), res
    assert doc.getSheets().hasByName("Sheet1")
    assert doc.getSheets().getByName("HiddenTab").getPropertyValue("IsVisible") is False


@native_test
@with_native_doc("calc")
def test_delete_sheet_referenced_by_formula_requires_confirm_uno(ctx, doc):
    assert _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Src"}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Old"}).get("status") == "ok"
    sheets = doc.getSheets()
    src = sheets.getByName("Src")
    src.getCellRangeByName("A1").setValue(25)
    src.getCellRangeByName("A2").setValue(10)
    db_ranges = doc.DatabaseRanges
    if db_ranges.hasByName("SrcDB"):
        db_ranges.removeByName("SrcDB")
    db_ranges.addNewByName("SrcDB", src.getCellRangeByName("A1:A2").getRangeAddress())
    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("RelSrc"):
        named_ranges.removeByName("RelSrc")
    assert _execute_calc_tool(
        doc, ctx, "named_range_add", {"name": "RelSrc", "content": "$A$2", "base_cell": "Src.A1"}
    ).get("status") == "ok"
    sheet1 = sheets.getByName("Sheet1")
    sheet1.getCellRangeByName("B1").setFormula("=Src.A1*2")
    sheet1.getCellRangeByName("B2").setFormula("=SUM(SrcDB)")
    # Formula holding one dead #REF! reference alongside a live reference to Src.
    a1 = sheet1.getCellRangeByName("A1")
    a1.setFormula("=IFERROR($Old.A1;100)+$Src.A1")
    sheets.removeByName("Old")
    doc.calculate()
    assert sheet1.getCellRangeByName("B1").getValue() == 50.0
    assert sheet1.getCellRangeByName("B2").getValue() == 35.0
    assert a1.getValue() == 125.0, (a1.getFormula(), a1.getString(), a1.getValue())

    try:
        refused = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": "Src"})
        assert refused.get("status") == "error" and refused.get("code") == "REFS_WOULD_BREAK", refused
        broken = refused.get("details", {}).get("broken_cells", [])
        assert "Sheet1.A1" in broken and "Sheet1.B1" in broken and "Sheet1.B2" in broken, refused
        broken_names = refused.get("details", {}).get("broken_names", [])
        assert {"name": "RelSrc", "scope": "global"} in broken_names, refused
        assert sheets.hasByName("Src")
        # Formulas on Sheet1 must remain intact (not turned into #REF! or #NAME?).
        assert "#REF!" not in sheet1.getCellRangeByName("B1").getFormula()
        assert sheet1.getCellRangeByName("B1").getValue() == 50.0
        assert sheet1.getCellRangeByName("B2").getValue() == 35.0
        assert a1.getValue() == 125.0

        confirmed = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": "Src", "confirm": True})
        assert confirmed.get("status") == "ok", confirmed
        assert not sheets.hasByName("Src")
        assert confirmed.get("warnings", [{}])[0].get("code") == "REFS_BROKEN"
    finally:
        if db_ranges.hasByName("SrcDB"):
            db_ranges.removeByName("SrcDB")
        if named_ranges.hasByName("RelSrc"):
            named_ranges.removeByName("RelSrc")
        if sheets.hasByName("Old"):
            sheets.removeByName("Old")


@native_test
@with_native_doc("calc")
def test_delete_sheet_referenced_by_internal_sheet_requires_confirm_uno(ctx, doc):
    sheets = doc.getSheets()
    assert _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Src"}).get("status") == "ok"
    sheets.insertNewByName("_Data", sheets.getCount())
    sheets.getByName("Src").getCellRangeByName("A1").setValue(42)
    sheets.getByName("_Data").getCellRangeByName("A1").setFormula("=$Src.A1")
    doc.calculate()

    refused = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": "Src"})
    assert refused.get("status") == "error" and refused.get("code") == "REFS_WOULD_BREAK", refused
    assert "_Data.A1" in refused.get("details", {}).get("broken_cells", []), refused
    assert sheets.hasByName("Src")


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_is_one_undo_step_uno(ctx, doc):
    """sheet_copy groups Copy Sheet and Rename Sheet into one undo step."""
    sheets = doc.getSheets()
    um = doc.getUndoManager()
    um.clear()

    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Sheet1", "new_name": "Sheet1Copy"})
    assert res.get("status") == "ok", res
    assert sheets.hasByName("Sheet1Copy")
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    assert not sheets.hasByName("Sheet1Copy")
    assert sheets.getCount() == 1
