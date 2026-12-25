# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import uno
from com.sun.star.awt import Rectangle

from plugin.doc.compound_undo import undo_titles
from plugin.framework.uno_context import create_property_value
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


@native_test
@with_native_doc("calc")
def test_delete_sheet_referenced_by_chart_and_pivot_requires_confirm_uno(ctx, doc):
    sheets = doc.getSheets()
    assert _execute_calc_tool(doc, ctx, "sheet_create", {"sheet": "Src"}).get("status") == "ok"
    sheet1 = sheets.getByName("Sheet1")
    src = sheets.getByName("Src")
    sheet1.getCellRangeByName("A1:B3").setDataArray((("Cat", "Val"), ("A", 70), ("B", 80)))
    src.getCellRangeByName("A1:B3").setDataArray((("Cat", "Val"), ("A", 1), ("B", 2)))

    assert (
        _execute_calc_tool(
            doc,
            ctx,
            "chart_upsert",
            {"name": "SrcChart", "sheet": "Sheet1", "data_range": "Src.A1:B3", "chart_type": "bar"},
        ).get("status")
        == "ok"
    )

    # Separate-series chart whose categories live on Sheet1 and values live on Src.
    charts = sheet1.getCharts()
    charts.addNewByName(
        "SplitChart", Rectangle(1000, 1000, 8000, 6000), (sheet1.getCellRangeByName("A1:B3").getRangeAddress(),), True, True
    )
    split_doc = charts.getByName("SplitChart").getEmbeddedObject()
    dp_chart = split_doc.getDataProvider()
    ds = split_doc.getFirstDiagram().getCoordinateSystems()[0].getChartTypes()[0].getDataSeries()[0]
    for seq in ds.getDataSequences():
        vals = seq.getValues()
        if vals is not None:
            new_seq = dp_chart.createDataSequenceByRangeRepresentation("$Src.$B$2:$B$3")
            new_seq.Role = vals.Role
            seq.setValues(new_seq)

    assert (
        _execute_calc_tool(
            doc,
            ctx,
            "pivot_table_create",
            {
                "name": "SrcPivot",
                "source_range": "A1:B3",
                "source_sheet": "Src",
                "destination_sheet": "Sheet1",
                "destination_cell": "E1",
                "row_fields": ["Cat"],
                "data_fields": ["Val"],
            },
        ).get("status")
        == "ok"
    )

    refused = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": "Src"})
    assert refused.get("status") == "error" and refused.get("code") == "REFS_WOULD_BREAK", refused
    details = refused.get("details", {})
    assert details.get("broken_charts") == [
        {"name": "SplitChart", "sheet": "Sheet1"},
        {"name": "SrcChart", "sheet": "Sheet1"},
    ], refused
    assert details.get("broken_pivots") == [{"name": "SrcPivot", "sheet": "Sheet1"}], refused
    assert sheets.hasByName("Src")
    # SrcChart still points at Src (sheet index 1), not Sheet1.
    assert [int(r.Sheet) for r in charts.getByName("SrcChart").getRanges()] == [1]

    confirmed = _execute_calc_tool(doc, ctx, "sheet_delete", {"sheet": "Src", "confirm": True})
    assert confirmed.get("status") == "ok", confirmed
    assert not sheets.hasByName("Src")
    warnings = confirmed.get("warnings", [])
    assert warnings and warnings[0].get("code") == "REFS_BROKEN", confirmed
    warn_msg = warnings[0].get("message", "")
    assert "now show another sheet's cells" in warn_msg, confirmed
    assert "keep their numbers until the next refresh" in warn_msg, confirmed
    assert "Ctrl+Z may not restore their source" in warn_msg, confirmed
    assert confirmed.get("broken_charts") == [
        {"name": "SplitChart", "sheet": "Sheet1"},
        {"name": "SrcChart", "sheet": "Sheet1"},
    ], confirmed
    assert confirmed.get("broken_pivots") == [{"name": "SrcPivot", "sheet": "Sheet1"}], confirmed


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_preserves_cross_sheet_refs_at_end_and_position_zero_uno(ctx, doc):
    """Copying Costs to the end or position 0 keeps cross-sheet formulas, arrays, names, CFs, and validations pointing at Sales."""
    sheets = doc.getSheets()
    sales = sheets.getByIndex(0)
    sales.setName("Sales")
    sheets.insertNewByName("Costs", 1)
    sheets.insertNewByName("Third", 2)
    costs = sheets.getByName("Costs")
    third = sheets.getByName("Third")

    sales.getCellRangeByName("A1").setValue(10)
    sales.getCellRangeByName("A2").setValue(20)
    costs.getCellRangeByName("A1").setValue(5)
    costs.getCellRangeByName("A2").setValue(6)
    third.getCellRangeByName("A1").setValue(99)
    third.getCellRangeByName("A2").setValue(88)

    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["Costs.A2"], "values": 6}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "write_range", {"range": ["Costs.B1"], "values": "=Sales.A1*2"}).get("status") == "ok"
    costs.getCellRangeByName("B2").setFormula("=Sales.A1+Costs.A1")
    costs.getCellRangeByName("B3").setFormula("=Costs.A1*4")
    costs.getCellRangeByName("B4").setFormula("=$Sales.A1*2")
    costs.getCellRangeByName("C1:C2").setArrayFormula("=Sales.A1:A2+Costs.A1:A2")

    base_pos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0)
    costs.NamedRanges.addNewByName("LocalSales", "Sales.$A$1", base_pos, 0)
    costs.NamedRanges.addNewByName("LocalAbsSales", "$Sales.$A$1", base_pos, 0)
    costs.NamedRanges.addNewByName("LocalSelf", "Costs.$A$1", base_pos, 0)
    costs.getCellRangeByName("B5").setFormula("=LocalSales*3")

    rng_cf = costs.getCellRangeByName("A1:A2")
    cf = rng_cf.getPropertyValue("ConditionalFormat")
    cond_greater = uno.Enum("com.sun.star.sheet.ConditionOperator", "GREATER")
    cond_formula = uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")
    cf.addNew(
        (
            create_property_value("Operator", cond_greater),
            create_property_value("Formula1", "Sales.A1"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", base_pos),
        )
    )
    cf.addNew(
        (
            create_property_value("Operator", cond_formula),
            create_property_value("Formula1", "Sales.A1+Costs.A1>10"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", base_pos),
        )
    )
    rng_cf.setPropertyValue("ConditionalFormat", cf)

    val_list = uno.Enum("com.sun.star.sheet.ValidationType", "LIST")
    for vaddr, vf1 in (("F1", "Sales.A1:A2"), ("F2", "Costs.A1:A2")):
        cell = costs.getCellRangeByName(vaddr)
        val = cell.getPropertyValue("Validation")
        val.setPropertyValue("Type", val_list)
        val.setSourcePosition(cell.getCellAddress())
        val.setFormula1(vf1)
        cell.setPropertyValue("Validation", val)

    doc.calculateAll()
    assert costs.getCellRangeByName("B1").getValue() == 20.0
    um = doc.getUndoManager()
    um.clear()

    # Copy to end (default position).
    res_end = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyEnd"})
    assert res_end.get("status") == "ok", res_end
    assert "Could not adjust" not in res_end.get("message", ""), res_end
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    doc.calculateAll()

    # Copy to position 0 (before Sales).
    res_zero = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyZero", "position": 0})
    assert res_zero.get("status") == "ok", res_zero
    assert "Could not adjust" not in res_zero.get("message", ""), res_zero
    assert len(undo_titles(doc) or ()) == 2, undo_titles(doc)
    doc.calculateAll()

    for copy_name in ("CopyEnd", "CopyZero"):
        copied = sheets.getByName(copy_name)
        copy_idx = int(copied.getRangeAddress().Sheet)
        assert copied.getCellRangeByName("B1").getFormula() == "=Sales.A1*2", copy_name
        assert copied.getCellRangeByName("B1").getValue() == 20.0, copy_name
        assert copied.getCellRangeByName("B2").getFormula() == f"=Sales.A1+{copy_name}.A1", copy_name
        assert copied.getCellRangeByName("B2").getValue() == 15.0, copy_name
        assert copied.getCellRangeByName("B3").getFormula() == f"={copy_name}.A1*4", copy_name
        assert copied.getCellRangeByName("B3").getValue() == 20.0, copy_name
        assert copied.getCellRangeByName("B4").getFormula() == "=$Sales.A1*2", copy_name
        assert copied.getCellRangeByName("B4").getValue() == 20.0, copy_name
        assert copied.getCellRangeByName("B5").getValue() == 30.0, copy_name

        arr = copied.getCellRangeByName("C1:C2")
        assert arr.getArrayFormula() == f"{{=Sales.A1:A2+{copy_name}.A1:A2}}", copy_name
        assert arr.getDataArray() == ((15.0,), (26.0,)), copy_name

        assert copied.NamedRanges.getByName("LocalSales").getContent() == "Sales.$A$1", copy_name
        assert copied.NamedRanges.getByName("LocalAbsSales").getContent() == "$Sales.$A$1", copy_name
        assert copied.NamedRanges.getByName("LocalSelf").getContent() == f"{copy_name}.$A$1", copy_name

        copied_cf = copied.getCellRangeByName("A1:A2").getPropertyValue("ConditionalFormat")
        assert copied_cf.getByIndex(0).getFormula1() == "Sales.A1", copy_name
        assert copied_cf.getByIndex(1).getFormula1() == f"Sales.A1+{copy_name}.A1>10", copy_name

        v1 = copied.getCellRangeByName("F1").getPropertyValue("Validation")
        v2 = copied.getCellRangeByName("F2").getPropertyValue("Validation")
        assert int(v1.getSourcePosition().Sheet) == copy_idx and v1.getFormula1() == "Sales.A1:A2", copy_name
        assert int(v2.getSourcePosition().Sheet) == copy_idx and v2.getFormula1() == f"{copy_name}.A1:A2", copy_name

    # One undo removes CopyZero cleanly while leaving Costs and CopyEnd intact.
    um.undo()
    assert not sheets.hasByName("CopyZero")
    assert sheets.hasByName("Costs") and sheets.hasByName("CopyEnd")


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_reports_unfixable_refs_on_protected_copy_uno(ctx, doc):
    """When a copied sheet is protected, shifted array formulas cannot be rewritten and are named in the answer."""
    sheets = doc.getSheets()
    sheets.getByIndex(0).setName("Sales")
    sheets.insertNewByName("Costs", 1)
    sheets.insertNewByName("Third", 2)
    costs = sheets.getByName("Costs")
    costs.getCellRangeByName("C1:C2").setArrayFormula("=Sales.A1:A2*2")
    costs.protect("pw")

    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyProt"})
    assert res.get("status") == "ok", res
    assert "Could not adjust" in res.get("message", ""), res
    assert "array formula C1:C2" in res.get("message", ""), res
