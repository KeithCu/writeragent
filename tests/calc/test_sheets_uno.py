# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from pathlib import Path
import os
import tempfile

import uno
from com.sun.star.awt import Rectangle

from plugin.doc.compound_undo import undo_titles
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    calc_formula_grammar_access,
    execute_calc_tool as _execute_calc_tool,
    with_native_doc,
)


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
def test_sheet_move_and_copy_report_chart_names_and_keep_shape_names_uno(ctx, doc):
    """LibreOffice renames the charts of a moved or copied sheet, and a shape whose name another sheet also uses."""
    sheets = doc.getSheets()
    sheets.insertNewByName("Other", 1)
    sheet = sheets.getByName("Sheet1")
    sheet.getCellRangeByName("A1:B3").setDataArray((("k", "v"), ("a", 1), ("b", 2)))
    address = sheet.getCellRangeByName("A1:B3").getRangeAddress()
    for name in ("Ch", "Ch2"):
        sheet.getCharts().addNewByName(name, Rectangle(1000, 1000, 5000, 3000), (address,), True, True)
    for page_sheet in (sheet, sheets.getByName("Other")):
        shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
        page_sheet.getDrawPage().add(shape)
        shape.Name = "Box3"

    def shape_names_of(name):
        page = sheets.getByName(name).getDrawPage()
        return [page.getByIndex(i).Name for i in range(page.getCount())]

    def chart_names_of(name):
        return list(sheets.getByName(name).getCharts().getElementNames())

    before = shape_names_of("Sheet1")
    um = doc.getUndoManager()
    um.clear()
    moved = _execute_calc_tool(doc, ctx, "sheet_move", {"sheet": "Sheet1", "position": 1})
    assert moved.get("status") == "ok", moved
    moved_names = chart_names_of("Sheet1")
    assert moved["renamed_charts"] == dict(zip(["Ch", "Ch2"], moved_names)), moved
    assert shape_names_of("Sheet1") == before
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    copied = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Sheet1", "new_name": "Copy"})
    assert copied.get("status") == "ok", copied
    assert copied["renamed_charts"] == dict(zip(moved_names, chart_names_of("Copy"))), copied
    # LibreOffice's own copy keeps shape names, which is why sheet_copy has no restore.
    assert shape_names_of("Copy") == before


@native_test
def test_sheet_move_undo_keeps_redo_with_reused_shape_name_uno(ctx):
    """LibreOffice renames "Box3" during the move because Other also uses it.

    The workbook is visible: a hidden one skips the native move on Undo.
    """
    desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, ())
    try:
        doc.getCurrentController().getFrame().activate()
        sheets = doc.getSheets()
        sheets.insertNewByName("Other", 1)
        for name in ("Sheet1", "Other"):
            shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
            sheets.getByName(name).getDrawPage().add(shape)
            shape.Name = "Box3"

        def state():
            return (list(sheets.getElementNames()), sheets.getByName("Sheet1").getDrawPage().getByIndex(0).Name)

        um = doc.getUndoManager()
        um.clear()
        moved = _execute_calc_tool(doc, ctx, "sheet_move", {"sheet": "Sheet1", "position": 1})
        assert moved.get("status") == "ok", moved

        um.undo()
        assert state() == (["Sheet1", "Other"], "Box3")
        assert undo_titles(doc) == ()
        assert um.isRedoPossible()

        um.redo()
        assert state() == (["Other", "Sheet1"], "Box3")
        assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    finally:
        TestingFactory.close_doc(doc)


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
@with_native_doc("calc", hidden=False, reuse=False)
def test_sheet_copy_redo_restores_conditional_format_refs_uno(ctx, doc):
    """Redo of sheet_copy replays the conditional-format restore (visible doc needed for ScUndoCopyTab::Redo)."""
    sheets = doc.getSheets()
    sheets.getByIndex(0).setName("Sales")
    sheets.insertNewByName("Costs", 1)
    costs = sheets.getByName("Costs")
    cond_formula = uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")
    for rng_str, col, formula in (("B1:B2", 1, "Sales.A1>1"), ("D1:D2", 3, "$Sales.A1>0")):
        rng = costs.getCellRangeByName(rng_str)
        cf = rng.getPropertyValue("ConditionalFormat")
        cf.addNew(
            (
                create_property_value("Operator", cond_formula),
                create_property_value("Formula1", formula),
                create_property_value("StyleName", "Accent"),
                create_property_value(
                    "SourcePosition",
                    uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=col, Row=0),
                ),
            )
        )
        rng.setPropertyValue("ConditionalFormat", cf)

    um = doc.getUndoManager()
    um.clear()
    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "Copy", "position": 0})
    assert res.get("status") == "ok", res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    def _copy_rules() -> tuple[str, str]:
        copied = sheets.getByName("Copy")
        return (
            str(copied.getCellRangeByName("B1:B2").getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1()),
            str(copied.getCellRangeByName("D1:D2").getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1()),
        )

    assert _copy_rules() == ("Sales.A1>1", "$Sales.A1>0")
    um.undo()
    assert not sheets.hasByName("Copy")
    um.redo()
    assert sheets.hasByName("Copy")
    assert _copy_rules() == ("Sales.A1>1", "$Sales.A1>0")
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)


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
    """Copying Costs to end, position 0, or middle keeps cross-sheet formulas, 3-D spans, global/local names, CFs, and validations right."""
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

    # Multi-sheet 3-D span ending on Costs (must not expand to include Third on copy).
    costs.getCellRangeByName("B8").setFormula("=SUM(Sales.A1:Costs.A1)")

    # Existing deleted-sheet #REF! on source must stay intact.
    sheets.insertNewByName("Gone", 3)
    costs.getCellRangeByName("B10").setFormula("=IFERROR($Gone.A1;42)+Costs.A1")
    sheets.removeByName("Gone")

    # Sheet-local named ranges plus global names whose reference position sits on sheet 0 (as .xlsx imports produce).
    sales_pos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=0)
    base_pos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0)
    costs.NamedRanges.addNewByName("LocalSales", "Sales.$A$1", base_pos, 0)
    costs.NamedRanges.addNewByName("LocalAbsSales", "$Sales.$A$1", base_pos, 0)
    costs.NamedRanges.addNewByName("LocalSelf", "Costs.$A$1", base_pos, 0)
    costs.NamedRanges.addNewByName("Span", "$Sales.$A$1:$Costs.$A$1", base_pos, 0)
    doc.NamedRanges.addNewByName("Rate", "$Costs.$A$1", sales_pos, 0)
    doc.NamedRanges.addNewByName("Total", "$Costs.$A$1+$Sales.$A$1", sales_pos, 0)
    costs.getCellRangeByName("B5").setFormula("=LocalSales*3")
    costs.getCellRangeByName("B6").setFormula("=Rate*2")
    costs.getCellRangeByName("B7").setFormula("=Total")
    costs.getCellRangeByName("B9").setFormula("=SUM(Span)")

    # Two separate conditional formats on unprotected Costs (including one with ';' argument separators).
    cond_greater = uno.Enum("com.sun.star.sheet.ConditionOperator", "GREATER")
    cond_formula = uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")
    rng_cf1 = costs.getCellRangeByName("A1:A2")
    cf1 = rng_cf1.getPropertyValue("ConditionalFormat")
    cf1.addNew(
        (
            create_property_value("Operator", cond_greater),
            create_property_value("Formula1", "Sales.A1"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", base_pos),
        )
    )
    cf1.addNew(
        (
            create_property_value("Operator", cond_formula),
            create_property_value("Formula1", "Sales.A1+Costs.A1>10"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", base_pos),
        )
    )
    rng_cf1.setPropertyValue("ConditionalFormat", cf1)

    d1_pos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=3, Row=0)
    rng_cf2 = costs.getCellRangeByName("D1:D2")
    cf2 = rng_cf2.getPropertyValue("ConditionalFormat")
    cf2.addNew(
        (
            create_property_value("Operator", cond_formula),
            create_property_value("Formula1", "IF(Sales.A1>1;1;0)"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", d1_pos),
        )
    )
    rng_cf2.setPropertyValue("ConditionalFormat", cf2)

    e1_pos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=4, Row=0)
    rng_cf3 = costs.getCellRangeByName("E1:E2")
    cf3 = rng_cf3.getPropertyValue("ConditionalFormat")
    cf3.addNew(
        (
            create_property_value("Operator", cond_formula),
            create_property_value("Formula1", "$Sales.A1>0"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", e1_pos),
        )
    )
    rng_cf3.setPropertyValue("ConditionalFormat", cf3)

    # Validations including ';' argument separators (cross-sheet and self-sheet).
    val_list = uno.Enum("com.sun.star.sheet.ValidationType", "LIST")
    val_whole = uno.Enum("com.sun.star.sheet.ValidationType", "WHOLE")
    cond_equal = uno.Enum("com.sun.star.sheet.ConditionOperator", "EQUAL")
    for vaddr, vtype, op, vf1 in (
        ("F1", val_list, None, "Sales.A1:A2"),
        ("F2", val_list, None, "Costs.A1:A2"),
        ("F3", val_whole, cond_equal, "IF(Sales.A1>1;5;6)"),
        ("F4", val_list, None, "OFFSET(Costs.A1;0;0;2;1)"),
    ):
        cell = costs.getCellRangeByName(vaddr)
        val = cell.getPropertyValue("Validation")
        val.setPropertyValue("Type", vtype)
        if op is not None:
            val.setOperator(op)
        val.setSourcePosition(cell.getCellAddress())
        val.setFormula1(vf1)
        cell.setPropertyValue("Validation", val)

    doc.calculateAll()
    assert costs.getCellRangeByName("B1").getValue() == 20.0
    assert costs.getCellRangeByName("B8").getValue() == 15.0
    assert costs.getCellRangeByName("B9").getValue() == 15.0
    b10 = costs.getCellRangeByName("B10")
    b10_expected = (b10.getValue(), b10.getString())
    assert "#REF!" in b10.getFormula(), b10.getFormula()
    um = doc.getUndoManager()
    um.clear()

    # Copy to end (default position), to position 0, and to middle (between Costs and Third).
    res_end = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyEnd"})
    assert res_end.get("status") == "ok", res_end
    assert "Could not adjust" not in res_end.get("message", ""), res_end
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    res_zero = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyZero", "position": 0})
    assert res_zero.get("status") == "ok", res_zero
    assert "Could not adjust" not in res_zero.get("message", ""), res_zero
    assert len(undo_titles(doc) or ()) == 2, undo_titles(doc)

    costs_pos = int(sheets.getByName("Costs").getRangeAddress().Sheet)
    res_mid = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyMid", "position": costs_pos + 1})
    assert res_mid.get("status") == "ok", res_mid
    assert "Could not adjust" not in res_mid.get("message", ""), res_mid
    assert len(undo_titles(doc) or ()) == 3, undo_titles(doc)
    doc.calculateAll()

    for copy_name in ("CopyEnd", "CopyZero", "CopyMid"):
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
        assert copied.getCellRangeByName("B6").getValue() == 10.0, copy_name
        assert copied.getCellRangeByName("B7").getValue() == 15.0, copy_name
        assert copied.getCellRangeByName("B8").getFormula() == "=SUM(Sales.A1:Costs.A1)", copy_name
        assert copied.getCellRangeByName("B8").getValue() == 15.0, copy_name
        assert copied.getCellRangeByName("B9").getValue() == 15.0, copy_name
        copied_b10 = copied.getCellRangeByName("B10")
        assert copied_b10.getFormula() == f"=IFERROR($#REF!.A1;42)+{copy_name}.A1", copy_name
        assert (copied_b10.getValue(), copied_b10.getString()) == b10_expected, copy_name

        arr = copied.getCellRangeByName("C1:C2")
        assert arr.getArrayFormula() == f"{{=Sales.A1:A2+{copy_name}.A1:A2}}", copy_name
        assert arr.getDataArray() == ((15.0,), (26.0,)), copy_name

        assert copied.NamedRanges.getByName("LocalSales").getContent() == "Sales.$A$1", copy_name
        assert copied.NamedRanges.getByName("LocalAbsSales").getContent() == "$Sales.$A$1", copy_name
        assert copied.NamedRanges.getByName("LocalSelf").getContent() == f"{copy_name}.$A$1", copy_name
        assert copied.NamedRanges.getByName("Span").getContent() == "$Sales.$A$1:$Costs.$A$1", copy_name
        assert copied.NamedRanges.getByName("Rate").getContent() == f"${copy_name}.$A$1", copy_name
        assert copied.NamedRanges.getByName("Total").getContent() == f"${copy_name}.$A$1+$Sales.$A$1", copy_name

        copied_cf1 = copied.getCellRangeByName("A1:A2").getPropertyValue("ConditionalFormat")
        assert copied_cf1.getByIndex(0).getFormula1() == "Sales.A1", copy_name
        assert copied_cf1.getByIndex(1).getFormula1() == f"Sales.A1+{copy_name}.A1>10", copy_name
        copied_cf2 = copied.getCellRangeByName("D1:D2").getPropertyValue("ConditionalFormat")
        assert copied_cf2.getByIndex(0).getFormula1() == "IF(Sales.A1>1;1;0)", copy_name
        copied_cf3 = copied.getCellRangeByName("E1:E2").getPropertyValue("ConditionalFormat")
        assert copied_cf3.getByIndex(0).getFormula1() == "$Sales.A1>0", copy_name

        v1 = copied.getCellRangeByName("F1").getPropertyValue("Validation")
        v2 = copied.getCellRangeByName("F2").getPropertyValue("Validation")
        v3 = copied.getCellRangeByName("F3").getPropertyValue("Validation")
        v4 = copied.getCellRangeByName("F4").getPropertyValue("Validation")
        assert int(v1.getSourcePosition().Sheet) == copy_idx and v1.getFormula1() == "Sales.A1:A2", copy_name
        assert int(v2.getSourcePosition().Sheet) == copy_idx and v2.getFormula1() == f"{copy_name}.A1:A2", copy_name
        assert int(v3.getSourcePosition().Sheet) == copy_idx and v3.getFormula1() == "IF(Sales.A1>1;5;6)", copy_name
        assert int(v4.getSourcePosition().Sheet) == copy_idx and v4.getFormula1() == f"OFFSET({copy_name}.A1;0;0;2;1)", copy_name

    # Mutating CopyEnd.A1 proves copied global names read CopyEnd (Rate) and CopyEnd+Sales (Total).
    copy_end = sheets.getByName("CopyEnd")
    copy_end.getCellRangeByName("A1").setValue(100)
    doc.calculateAll()
    assert copy_end.getCellRangeByName("B6").getValue() == 200.0
    assert copy_end.getCellRangeByName("B7").getValue() == 110.0

    # Undo removes CopyMid cleanly (undoing the A1 edit first, then CopyMid).
    um.undo()
    um.undo()
    assert not sheets.hasByName("CopyMid")
    assert sheets.hasByName("Costs") and sheets.hasByName("CopyEnd") and sheets.hasByName("CopyZero")


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_reports_unfixable_refs_on_protected_copy_uno(ctx, doc):
    """On a protected copy, shifted array formulas and conditional formats are preserved intact and named in the answer."""
    sheets = doc.getSheets()
    sheets.getByIndex(0).setName("Sales")
    sheets.insertNewByName("Costs", 1)
    sheets.insertNewByName("Third", 2)
    costs = sheets.getByName("Costs")
    costs.getCellRangeByName("C1:C2").setArrayFormula("=Sales.A1:A2*2")

    rng_cf = costs.getCellRangeByName("A1:A2")
    cf = rng_cf.getPropertyValue("ConditionalFormat")
    cf.addNew(
        (
            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "GREATER")),
            create_property_value("Formula1", "Sales.A1"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0)),
        )
    )
    rng_cf.setPropertyValue("ConditionalFormat", cf)
    costs.protect("pw")

    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyProt"})
    assert res.get("status") == "ok", res
    msg = res.get("message", "")
    assert "Could not adjust" in msg, res
    assert "array formula C1:C2" in msg, res
    assert "conditional format on CopyProt.A1:A2" in msg, res
    # The conditional format must still exist on the protected copy (not wiped by a failed setter).
    assert int(sheets.getByName("CopyProt").ConditionalFormats.getLength()) == 1


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_preserves_external_ranges_and_unloaded_links_uno(ctx, doc):
    """External ranges (including same-named external sheets and mixed self-refs) stay right; unloaded links are not erased."""
    ext_url = "file:///tmp/wa-calc-sheet-copy-ext-cache.ods"
    ext_costs_url = "file:///tmp/wa-calc-sheet-copy-ext-costs.ods"
    for url, tab in ((ext_url, "Ext"), (ext_costs_url, "Costs")):
        ext_cache = doc.ExternalDocLinks.addDocLink(url).addSheetCache(tab, True)
        ext_cache.setCellValue(0, 0, 100.0)
        ext_cache.setCellValue(0, 1, 101.0)
        ext_cache.setCellValue(0, 2, 102.0)

    sheets = doc.getSheets()
    sales = sheets.getByIndex(0)
    sales.setName("Sales")
    sheets.insertNewByName("Costs", 1)
    sheets.insertNewByName("Third", 2)
    costs = sheets.getByName("Costs")
    sales.getCellRangeByName("A1").setValue(10)
    costs.getCellRangeByName("A1").setValue(1)

    ext_cases = (
        ("G1", f"=SUM('{ext_url}'#$Ext.A1:A3)", 303.0),
        ("G2", f"=SUM('{ext_url}'#$Ext.A1:A3)+Costs.A1", 304.0),
        # External sheet shares the copied sheet's name ('Costs'): must take the text path and stay 303.
        ("G3", f"=SUM('{ext_costs_url}'#$Costs.A1:A3)", 303.0),
        # Absolute self-ref ($Costs.A1) as .xlsx produces: must take the text path and stay 314.
        ("G4", f"=SUM('{ext_url}'#$Ext.A1:A3)+$Costs.A1+$Sales.A1", 314.0),
    )
    for addr, formula, _expected in ext_cases:
        cell = costs.getCellRangeByName(addr)
        cell.setFormula(formula)
        # Match interactive Calc's sheet-relative second corner on an external range
        # (RelativeSheet=-1 on Costs idx 1 -> external sheet idx 0), which CopyTab shifts on copy.
        updated = []
        for tok in cell.getTokens():
            data = tok.Data
            if data is not None and type(data).__name__.endswith("ExternalReference"):
                comp = data.Reference
                r2 = comp.Reference2
                r2.Flags = int(r2.Flags) | 0x10  # ReferenceFlags.SHEET_RELATIVE
                r2.RelativeSheet = -1
                r2.Sheet = 0
                comp.Reference2 = r2
                data.Reference = comp
                tok = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=tok.OpCode, Data=data)
            updated.append(tok)
        cell.setTokens(tuple(updated))

    doc.calculateAll()
    for addr, _formula, expected in ext_cases:
        c = costs.getCellRangeByName(addr)
        assert c.getValue() == expected, (addr, c.getFormula(), c.getValue(), c.getString())

    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyZero", "position": 0})
    assert res.get("status") == "ok", res
    assert "Could not adjust" not in res.get("message", ""), res
    doc.calculateAll()
    copied = sheets.getByName("CopyZero")
    assert copied.getCellRangeByName("G1").getValue() == 303.0, copied.getCellRangeByName("G1").getFormula()
    assert copied.getCellRangeByName("G2").getValue() == 304.0, copied.getCellRangeByName("G2").getFormula()
    assert copied.getCellRangeByName("G2").getFormula() == f"=SUM('{ext_url}'#$Ext.A1:A3)+CopyZero.A1"
    assert copied.getCellRangeByName("G3").getValue() == 303.0, copied.getCellRangeByName("G3").getFormula()
    assert copied.getCellRangeByName("G4").getValue() == 314.0, copied.getCellRangeByName("G4").getFormula()

    # Unloaded external link (never cached) mixed with self-ref + shifted cross-sheet ref:
    # token writeback would turn the link into #NAME?; sheet_copy must restore the source text and name the cell.
    missing_formula = "='file:///tmp/wa-nonexistent-external-link.ods'#$S.A1+Costs.A1+Sales.A1"
    costs.getCellRangeByName("G5").setFormula(missing_formula)
    res_end = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyEnd"})
    assert res_end.get("status") == "ok", res_end
    assert "Could not adjust" in res_end.get("message", ""), res_end
    assert "formula G5" in res_end.get("message", ""), res_end
    copy_end_g5 = sheets.getByName("CopyEnd").getCellRangeByName("G5").getFormula()
    assert copy_end_g5 == missing_formula, copy_end_g5
    assert "#NAME?" not in copy_end_g5


@native_test
@with_native_doc("calc", reuse=False)
def test_sheet_copy_preserves_overlapping_conditional_formats_uno(ctx, doc):
    """Overlapping conditional formats (using ScConditionEntryObj native-grammar path) keep both rules and their formulas."""
    sheets = doc.getSheets()
    sales = sheets.getByIndex(0)
    sales.setName("Sales")
    sheets.insertNewByName("Costs", 1)
    sheets.insertNewByName("Third", 2)
    costs = sheets.getByName("Costs")
    sales.getCellRangeByName("A1").setValue(10)
    sales.getCellRangeByName("A2").setValue(2)
    sales.getCellRangeByName("A3").setValue(1)
    costs.getCellRangeByName("A1").setValue(5)

    # Rule 1 on A1:A3 via ConditionalFormat property (API grammar ';').
    rng_a = costs.getCellRangeByName("A1:A3")
    cf_a = rng_a.getPropertyValue("ConditionalFormat")
    cf_a.addNew(
        (
            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
            create_property_value("Formula1", "IF(Sales.A1>1;Sales.A2<5;Costs.A1>0)"),
            create_property_value("StyleName", "Accent"),
            create_property_value("SourcePosition", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0)),
        )
    )
    rng_a.setPropertyValue("ConditionalFormat", cf_a)

    # Rule 2 on overlapping A2:B3 via XConditionalFormats so both rules coexist on A2:A3.
    ranges_b = doc.createInstance("com.sun.star.sheet.SheetCellRanges")
    ranges_b.addRangeAddress(costs.getCellRangeByName("A2:B3").getRangeAddress(), False)
    cf_b_id = costs.ConditionalFormats.createByRange(ranges_b)
    cf_b = [cf for cf in costs.ConditionalFormats.getConditionalFormats() if int(cf.ID) == int(cf_b_id)][0]
    cf_b.createEntry(0, 0)  # ConditionEntryType.CONDITION
    entry_b = cf_b.getByIndex(0)
    entry_b.setPropertyValue("Operator", 9)  # ConditionOperator2.FORMULA
    entry_b.setPropertyValue("StyleName", "Accent")
    entry_b.setPropertyValue("Formula1", "AND(Sales.A1>1,Sales.A3>0)")

    src_formulas = [str(cf.getByIndex(0).getPropertyValue("Formula1")) for cf in costs.ConditionalFormats.getConditionalFormats()]
    assert len(src_formulas) == 2, src_formulas

    for name, extra in (("CopyEnd", {}), ("CopyZero", {"position": 0})):
        res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": name, **extra})
        assert res.get("status") == "ok", res
        assert "Could not adjust" not in res.get("message", ""), res
        copied = sheets.getByName(name)
        copied_cfs = copied.ConditionalFormats.getConditionalFormats()
        assert len(copied_cfs) == 2, name
        copied_formulas = [str(cf.getByIndex(0).getPropertyValue("Formula1")) for cf in copied_cfs]
        expected = [f.replace("Costs.", f"{name}.") for f in src_formulas]
        assert copied_formulas == expected, (name, copied_formulas, expected)


def _add_overlapping_formula_cf(doc, sheet, row: int, api_formula: str) -> str:
    """Create a rule on A<row+1>:A<row+3> and overlap it so sheet_copy takes ScConditionEntryObj."""
    rng_addr = sheet.getCellRangeByPosition(0, row, 0, row + 2)
    cf = rng_addr.getPropertyValue("ConditionalFormat")
    cf.addNew(
        (
            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
            create_property_value("Formula1", api_formula),
            create_property_value("StyleName", "Accent"),
            create_property_value(
                "SourcePosition",
                uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=row),
            ),
        )
    )
    rng_addr.setPropertyValue("ConditionalFormat", cf)
    overlap = doc.createInstance("com.sun.star.sheet.SheetCellRanges")
    overlap.addRangeAddress(sheet.getCellRangeByPosition(1, row, 1, row + 1).getRangeAddress(), False)
    overlap.addRangeAddress(sheet.getCellRangeByPosition(0, row + 1, 0, row + 2).getRangeAddress(), False)
    sheet.ConditionalFormats.createByRange(overlap)
    return f"A{row + 1}:A{row + 3}"


def _cf_formulas_by_row(sheet) -> dict[int, str]:
    out: dict[int, str] = {}
    for cf in sheet.ConditionalFormats.getConditionalFormats():
        if int(cf.getCount()) == 0:
            continue
        addr = cf.Range.getRangeAddresses()[0]
        if int(addr.StartColumn) == 0:
            out[int(addr.StartRow)] = str(cf.getByIndex(0).getPropertyValue("Formula1"))
    return out


def _add_cf_entries(doc, sheet, rng_str: str, entries: list[tuple[str, str]]) -> None:
    """Create a sheet-level conditional format on *rng_str* without replacing overlapping rules."""
    ranges = doc.createInstance("com.sun.star.sheet.SheetCellRanges")
    ranges.addRangeAddress(sheet.getCellRangeByName(rng_str).getRangeAddress(), False)
    cf_id = sheet.ConditionalFormats.createByRange(ranges)
    cf_obj = [c for c in sheet.ConditionalFormats.getConditionalFormats() if int(c.ID) == int(cf_id)][0]
    for i, (formula, style) in enumerate(entries):
        cf_obj.createEntry(0, i)  # ConditionEntryType.CONDITION
        entry = cf_obj.getByIndex(i)
        entry.setPropertyValue("Operator", 9)  # ConditionOperator2.FORMULA
        entry.setPropertyValue("StyleName", style)
        entry.setPropertyValue("Formula1", formula)


def _cf_formula_by_range_str(sheet, rng_label: str) -> str:
    for cf in sheet.ConditionalFormats.getConditionalFormats():
        if str(cf.Range.getRangeAddressesAsString()).endswith(rng_label):
            return str(cf.getByIndex(0).getPropertyValue("Formula1"))
    raise AssertionError(f"No conditional format on {rng_label}")


@native_test
def test_sheet_copy_overlapping_conditional_formats_keep_document_syntax_uno(ctx):
    """Overlapping conditional formats preserve document syntax across Calc A1, Excel A1, and R1C1."""
    grammar_raw = calc_formula_grammar_access(ctx, False).getPropertyValue("Grammar")
    grammar_before = 0 if grammar_raw is None else int(grammar_raw)
    desktop = get_desktop(ctx)
    fd, ext_path = tempfile.mkstemp(suffix=".ods")
    os.close(fd)
    ext_uri = Path(ext_path).as_uri()
    ext_doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),))
    try:
        ext_doc.getSheets().getByIndex(0).getCellRangeByName("A1").setValue(7)
        ext_doc.storeToURL(ext_uri, ())
        TestingFactory.close_doc(ext_doc)
        ext_doc = None

        def _set_grammar(code: int) -> None:
            upd = calc_formula_grammar_access(ctx, True)
            upd.setPropertyValue("Grammar", code)
            upd.commitChanges()

        def _new_book():
            d = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, (create_property_value("Hidden", True),))
            shs = d.getSheets()
            shs.getByIndex(0).setName("Sales")
            shs.insertNewByName("Costs", 1)
            shs.insertNewByName("Third", 2)
            return d, shs, shs.getByName("Costs")

        # Calc A1: SUM(Sales.A1:B2)+Costs.A1>1 at end & 0; $Costs.A1+Sales.A1>1, local names, and apostrophe copy name.
        _set_grammar(0)
        doc, sheets, costs = _new_book()
        try:
            sales = sheets.getByName("Sales")
            third = sheets.getByName("Third")
            sales.NamedRanges.addNewByName("SalesOne", "$Sales.$A$1", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=0), 0)
            sales.NamedRanges.addNewByName("SalesTwo", "$Sales.$A$2", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=0, Column=0, Row=0), 0)
            costs.NamedRanges.addNewByName("LocalN", "$Costs.$A$1", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0), 0)
            costs.NamedRanges.addNewByName("LocalTwo", "$Costs.$A$2", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=0), 0)
            third.NamedRanges.addNewByName("ThirdOne", "$Third.$A$1", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=2, Column=0, Row=0), 0)
            third.NamedRanges.addNewByName("ThirdTwo", "$Third.$A$2", uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=2, Column=0, Row=0), 0)

            _add_overlapping_formula_cf(doc, costs, 0, api_formula="SUM(Sales.A1:B2)+Costs.A1>1")
            _add_overlapping_formula_cf(doc, costs, 10, api_formula="$Costs.A1+Sales.A1>1")
            _add_overlapping_formula_cf(doc, costs, 20, api_formula="LocalN+Costs.A1>1")
            _add_overlapping_formula_cf(doc, costs, 30, api_formula="Sales.SalesTwo+Sales.A1>1")
            _add_overlapping_formula_cf(doc, costs, 40, api_formula="Third.ThirdTwo+Sales.A1>1")
            _add_overlapping_formula_cf(doc, costs, 50, api_formula="LocalN+Sales.A1>1")

            for name, extra in (("CopyEnd", {}), ("CopyZero", {"position": 0})):
                res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": name, **extra})
                assert res.get("status") == "ok", res
                assert "Could not adjust" not in res.get("message", ""), res
                got = _cf_formulas_by_row(sheets.getByName(name))
                assert got[0] == f"SUM(Sales.A1:B2)+{name}.A1>1", (name, got[0])
                assert got[20] == f"LocalN+{name}.A1>1", (name, got[20])
                if name == "CopyZero":
                    assert got[30] == "Sales.SalesTwo+Sales.A1>1", got[30]
                    assert got[40] == "Third.ThirdTwo+Sales.A1>1", got[40]
                    assert got[50] == "LocalN+Sales.A1>1", got[50]

            res_self = _execute_calc_tool(
                doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopySelf", "position": int(costs.getRangeAddress().Sheet)}
            )
            assert res_self.get("status") == "ok", res_self
            assert "Could not adjust" not in res_self.get("message", ""), res_self
            got_self = _cf_formulas_by_row(sheets.getByName("CopySelf"))
            assert got_self[0] == "SUM(Sales.A1:B2)+CopySelf.A1>1", got_self[0]
            assert got_self[10] == "$Costs.A1+Sales.A1>1", got_self[10]
            assert got_self[20] == "LocalN+CopySelf.A1>1", got_self[20]
            assert got_self[30] == "Sales.SalesTwo+Sales.A1>1", got_self[30]
            assert got_self[40] == "Third.ThirdTwo+Sales.A1>1", got_self[40]
            assert got_self[50] == "LocalN+Sales.A1>1", got_self[50]

            res_ap = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "Costs' copy"})
            assert res_ap.get("status") == "ok", res_ap
            assert "Could not adjust" not in res_ap.get("message", ""), res_ap
            got_ap = _cf_formulas_by_row(sheets.getByName("Costs' copy"))
            assert got_ap[0] == "SUM(Sales.A1:B2)+'Costs'' copy'.A1>1", got_ap[0]
        finally:
            TestingFactory.close_doc(doc)

        # Calc A1 non-overlapping duplicate rules: CopyConditionalFormat merges equal formats (repro B).
        doc, sheets, costs = _new_book()
        try:
            for col_rng, formula in (
                ("A1:A3", "Sales.A1>1"),
                ("C1:C3", "Sales.C1>1"),
                ("E1:E3", "Sales.$B$9>5"),
                ("G1:G3", "Sales.$B$8>7"),
            ):
                rng = costs.getCellRangeByName(col_rng)
                cf = rng.getPropertyValue("ConditionalFormat")
                start = rng.getRangeAddress()
                cf.addNew(
                    (
                        create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
                        create_property_value("Formula1", formula),
                        create_property_value("StyleName", "Accent"),
                        create_property_value(
                            "SourcePosition",
                            uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=int(start.StartColumn), Row=0),
                        ),
                    )
                )
                rng.setPropertyValue("ConditionalFormat", cf)
            res_dup = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyDup"})
            assert res_dup.get("status") == "ok", res_dup
            assert "Could not adjust" not in res_dup.get("message", ""), res_dup
            copied_dup = sheets.getByName("CopyDup")
            def dup_f(r: str) -> str:
                return str(copied_dup.getCellRangeByName(r).getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1())
            assert dup_f("A1:A3") == "Sales.A1>1", dup_f("A1:A3")
            # A1:A3 and C1:C3 merge into one conditional format anchored at A1.
            assert dup_f("C1:C3") == "Sales.A1>1", dup_f("C1:C3")
            assert dup_f("E1:E3") == "Sales.$B$9>5", dup_f("E1:E3")
            assert dup_f("G1:G3") == "Sales.$B$8>7", dup_f("G1:G3")
        finally:
            TestingFactory.close_doc(doc)

        # Excel A1: SUM(Sales.A1:B2)+Costs.A1>1 at end & 0; non-overlapping $Sales.A1>0 at 0; external-file rule; apostrophe copy name.
        _set_grammar(1)
        doc, sheets, costs = _new_book()
        try:
            _add_overlapping_formula_cf(doc, costs, 0, api_formula="SUM(Sales.A1:B2)+Costs.A1>1")
            _add_overlapping_formula_cf(
                doc, costs, 10, api_formula=f"'{ext_uri}'#$Sheet1.A1+Costs.A1>0"
            )
            _add_cf_entries(doc, costs, "E1:E2", [("Sales!A1>0", "Accent")])
            for name, extra in (("CopyEnd", {}), ("CopyZero", {"position": 0})):
                res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": name, **extra})
                assert res.get("status") == "ok", res
                assert "Could not adjust" not in res.get("message", ""), res
                got = _cf_formulas_by_row(sheets.getByName(name))
                assert got[0] == f"SUM(Sales!A1:B2)+{name}!A1>1", (name, got[0])
                assert got[10] == f"['{ext_uri}']Sheet1!A1+{name}!A1>0", (name, got[10])
                assert _cf_formula_by_range_str(sheets.getByName(name), "E1:E2") == "Sales!A1>0", name

            res_ap = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "Costs' copy"})
            assert res_ap.get("status") == "ok", res_ap
            assert "Could not adjust" not in res_ap.get("message", ""), res_ap
            got_ap = _cf_formulas_by_row(sheets.getByName("Costs' copy"))
            assert got_ap[0] == "SUM(Sales!A1:B2)+'Costs'' copy'!A1>1", got_ap[0]
            assert got_ap[10] == f"['{ext_uri}']Sheet1!A1+'Costs'' copy'!A1>0", got_ap[10]
        finally:
            TestingFactory.close_doc(doc)

        # Excel R1C1: SUM(Sales.A1:B2)+Costs.A1>1 at end & 0; non-overlapping Sales!RC[-4]>0 at end & 0; R1C1 position 0 and Sales:Costs span named.
        _set_grammar(2)
        doc, sheets, costs = _new_book()
        try:
            r0 = _add_overlapping_formula_cf(doc, costs, 0, api_formula="SUM(Sales.A1:B2)+Costs.A1>1")
            r_span = _add_overlapping_formula_cf(doc, costs, 10, api_formula="SUM(Sales.A11:Costs.A11)>1")
            _add_cf_entries(doc, costs, "E1:E2", [("Sales!RC[-4]>0", "Accent")])
            res_end = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyEnd"})
            assert res_end.get("status") == "ok", res_end
            assert r_span in res_end.get("message", ""), res_end
            assert r0 not in res_end.get("message", ""), res_end
            got_end = _cf_formulas_by_row(sheets.getByName("CopyEnd"))
            assert got_end[0] == "SUM(Sales!RC:R[1]C[1])+CopyEnd!RC>1", got_end[0]
            # A formula that cannot be adjusted keeps the text LibreOffice's own copy gave it.
            assert got_end[10] == "SUM(Third:CopyEnd!RC:RC)>1", got_end[10]
            assert _cf_formula_by_range_str(sheets.getByName("CopyEnd"), "E1:E2") == "Sales!RC[-4]>0"

            res_zero = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyZero", "position": 0})
            assert res_zero.get("status") == "ok", res_zero
            assert r0 in res_zero.get("message", ""), res_zero
            assert r_span in res_zero.get("message", ""), res_zero
            got_zero = _cf_formulas_by_row(sheets.getByName("CopyZero"))
            assert got_zero[0] == "SUM(#REF!!RC:R[1]C[1])+CopyZero!RC>1", got_zero[0]
            assert got_zero[10] == "SUM(#REF!:CopyZero!RC:RC)>1", got_zero[10]
            assert _cf_formula_by_range_str(sheets.getByName("CopyZero"), "E1:E2") == "Sales!RC[-4]>0"
        finally:
            TestingFactory.close_doc(doc)

        # Merged duplicates overlapping the next format (repros A and B) must not shift or crash.
        for code, sep in ((0, "."), (1, "!")):
            _set_grammar(code)
            doc, sheets, costs = _new_book()
            try:
                _add_cf_entries(doc, costs, "A1:A3", [(f"Sales{sep}A1>1", "Accent")])
                _add_cf_entries(doc, costs, "C1:C3", [(f"Sales{sep}C1>1", "Accent")])
                _add_cf_entries(doc, costs, "C1:C5", [(f"Sales{sep}B9>5", "Good")])
                res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyDupOverlap"})
                assert res.get("status") == "ok", res
                assert "Could not adjust" not in res.get("message", ""), res
                got_c1c5 = _cf_formula_by_range_str(sheets.getByName("CopyDupOverlap"), "C1:C5")
                assert got_c1c5 == f"Sales{sep}B9>5", (code, got_c1c5)
            finally:
                TestingFactory.close_doc(doc)

        _set_grammar(0)
        doc, sheets, costs = _new_book()
        try:
            _add_cf_entries(doc, costs, "A1:A3", [("Sales.A1>1", "Accent"), ("Sales.A1>2", "Good")])
            _add_cf_entries(doc, costs, "C1:C3", [("Sales.C1>1", "Accent"), ("Sales.C1>2", "Good")])
            _add_cf_entries(doc, costs, "C1:C5", [("Sales.B9>5", "Good")])
            res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "CopyMultiDup"})
            assert res.get("status") == "ok", res
            assert "Could not adjust" not in res.get("message", ""), res
            got_c1c5 = _cf_formula_by_range_str(sheets.getByName("CopyMultiDup"), "C1:C5")
            assert got_c1c5 == "Sales.B9>5", got_c1c5
        finally:
            TestingFactory.close_doc(doc)
    finally:
        if ext_doc is not None:
            TestingFactory.close_doc(ext_doc)
        restore = calc_formula_grammar_access(ctx, True)
        restore.setPropertyValue("Grammar", grammar_before)
        restore.commitChanges()
        if os.path.exists(ext_path):
            os.unlink(ext_path)


@native_test
def test_sheet_copy_excel_syntax_plain_conditional_formats_keep_sheets_uno(ctx):
    """Plain rules in Excel A1 and R1C1 documents keep multi-sheet spans and ``$Sheet`` references."""
    grammar_raw = calc_formula_grammar_access(ctx, False).getPropertyValue("Grammar")
    grammar_before = 0 if grammar_raw is None else int(grammar_raw)

    def _set_grammar(code: int) -> None:
        upd = calc_formula_grammar_access(ctx, True)
        upd.setPropertyValue("Grammar", code)
        upd.commitChanges()

    formulas = {
        "A11:A13": "SUM(Sales.A11:Costs.A11)>1",
        "A21:A23": "SUM(Costs.A21:Third.A21)>1",
        "A31:A33": "$Costs.A31+Sales.A31>1",
        "A41:A43": "SUM(Sales.A41:Costs.B42)+Costs.C1>1",
        "A51:A53": "Sales.A51+Costs.A51>1",
    }
    # Only a relative self-reference outside a span follows the copy.
    expected = {**formulas, "A41:A43": "SUM(Sales.A41:Costs.B42)+Copy.C1>1", "A51:A53": "Sales.A51+Copy.A51>1"}
    try:
        for code in (1, 2):
            _set_grammar(code)
            # Visible: ScUndoCopyTab::Redo needs a view.
            doc = get_desktop(ctx).loadComponentFromURL("private:factory/scalc", "_blank", 0, ())
            try:
                sheets = doc.getSheets()
                sheets.getByIndex(0).setName("Sales")
                sheets.insertNewByName("Costs", 1)
                sheets.insertNewByName("Third", 2)
                costs = sheets.getByName("Costs")
                for rng_str, formula in formulas.items():
                    rng = costs.getCellRangeByName(rng_str)
                    start = rng.getRangeAddress()
                    cf = rng.getPropertyValue("ConditionalFormat")
                    cf.addNew(
                        (
                            create_property_value("Operator", uno.Enum("com.sun.star.sheet.ConditionOperator", "FORMULA")),
                            create_property_value("Formula1", formula),
                            create_property_value("StyleName", "Accent"),
                            create_property_value(
                                "SourcePosition",
                                uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=1, Column=0, Row=int(start.StartRow)),
                            ),
                        )
                    )
                    rng.setPropertyValue("ConditionalFormat", cf)

                def _rules(name: str) -> dict[str, str]:
                    sheet = sheets.getByName(name)
                    return {
                        r: str(sheet.getCellRangeByName(r).getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1())
                        for r in formulas
                    }

                um = doc.getUndoManager()
                # Position 1 is the source's own index; 3 appends, which shifts Third past the last sheet.
                for position in (1, 3):
                    um.clear()
                    res = _execute_calc_tool(doc, ctx, "sheet_copy", {"source": "Costs", "new_name": "Copy", "position": position})
                    assert res.get("status") == "ok", res
                    assert "Could not adjust" not in res.get("message", ""), (code, position, res)
                    assert _rules("Copy") == expected, (code, position, _rules("Copy"))
                    um.undo()
                    um.redo()
                    assert _rules("Copy") == expected, (code, position, _rules("Copy"))
                    assert len(undo_titles(doc) or ()) == 1, (code, position, undo_titles(doc))
                    um.undo()
                    assert not sheets.hasByName("Copy"), (code, position)
            finally:
                TestingFactory.close_doc(doc)
    finally:
        _set_grammar(grammar_before)
