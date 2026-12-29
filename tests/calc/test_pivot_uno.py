# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from com.sun.star.sheet.FormulaResult import ERROR as RESULT_ERROR

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import execute_calc_tool as _execute_calc_tool, with_native_doc


@native_test
@with_native_doc("calc")
def test_calc_pivot_table(ctx, doc):
    sn = doc.getSheets().getByIndex(0).getName()
    res_write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": "A1:B6",
        "values": [
            ["Month", "Sales"],
            ["Jan", "100"],
            ["Feb", "150"],
            ["Mar", "200"],
            ["Apr", "250"],
            ["May", "300"],
        ],
    })
    assert res_write.get("status") == "ok", f"write_range failed: {res_write}"

    res = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_PivotTest",
        "source_range": "A1:B6",
        "source_sheet": sn,
        "destination_sheet": sn,
        "destination_cell": "D1",
        "row_fields": ["Month"],
        "column_fields": [],
        "data_fields": ["Sales"],
        "page_fields": [],
    })
    assert res.get("status") == "ok", f"pivot_table_create failed: {res}"

    res_list = _execute_calc_tool(doc, ctx, "pivot_table_list", {"sheet": sn})
    assert res_list.get("status") == "ok", f"pivot_table_list failed: {res_list}"
    names = [p.get("name") for p in res_list.get("pivot_tables", [])]
    assert "WA_PivotTest" in names, f"Expected WA_PivotTest in {names}"

    res_ref = _execute_calc_tool(doc, ctx, "pivot_table_refresh", {
        "name": "WA_PivotTest",
        "sheet": sn,
    })
    assert res_ref.get("status") == "ok", f"pivot_table_refresh failed: {res_ref}"

    # Insert second sheet and attempt creating duplicate pivot name WA_PivotTest on Sheet2
    if not doc.getSheets().hasByName("Sheet2"):
        doc.getSheets().insertNewByName("Sheet2", 1)

    res_dup = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_PivotTest",
        "source_range": "A1:B6",
        "source_sheet": sn,
        "destination_sheet": "Sheet2",
        "destination_cell": "A1",
        "data_fields": ["Sales"],
    })
    assert res_dup.get("status") == "error"
    msg = res_dup.get("message", "")
    assert "already exists" in msg, f"Unexpected duplicate error: {msg}"

    res_sheet2 = _execute_calc_tool(doc, ctx, "pivot_table_list", {"sheet": "Sheet2"})
    assert res_sheet2.get("status") == "ok", f"pivot_table_list failed: {res_sheet2}"
    sheet2_pivots = res_sheet2.get("pivot_tables", [])
    assert sheet2_pivots == [], f"Expected no pivot on Sheet2 after rejected duplicate, got {sheet2_pivots}"
    assert "WA_PivotTest" not in [p.get("name") for p in sheet2_pivots]

    res_nosheet = _execute_calc_tool(doc, ctx, "pivot_table_refresh", {
        "name": "WA_PivotTest",
        "sheet": "NoSuchSheet",
    })
    assert res_nosheet.get("status") == "error"
    assert res_nosheet.get("code") == "UNO_OBJECT_ERROR"
    assert "Available:" in res_nosheet.get("message", "")
    assert "hint" in res_nosheet.get("details", {})

    res_miss = _execute_calc_tool(doc, ctx, "pivot_table_refresh", {
        "name": "WA_PivotTestX",
    })
    assert res_miss.get("status") == "error"
    assert res_miss.get("code") == "PIVOT_TABLE_NOT_FOUND"
    assert "WA_PivotTest" in res_miss.get("details", {}).get("similar", [])

    res_create_nosheet = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_PivotMissingSrc",
        "source_range": "A1:B6",
        "source_sheet": "NoSuchSheet",
        "destination_sheet": sn,
        "destination_cell": "D15",
        "data_fields": ["Sales"],
    })
    assert res_create_nosheet.get("status") == "error"
    assert res_create_nosheet.get("code") == "UNO_OBJECT_ERROR"

    if not doc.getSheets().hasByName("_wa_hidden"):
        doc.getSheets().insertNewByName("_wa_hidden", 2)

    res_hidden = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_Hidden",
        "source_range": "A1:B6",
        "source_sheet": sn,
        "destination_sheet": "_wa_hidden",
        "destination_cell": "A1",
        "data_fields": ["Sales"],
    })
    assert res_hidden.get("status") == "ok", f"create on _wa_hidden failed: {res_hidden}"

    res_list_all = _execute_calc_tool(doc, ctx, "pivot_table_list", {})
    assert res_list_all.get("status") == "ok"
    all_names = [p.get("name") for p in res_list_all.get("pivot_tables", [])]
    assert "WA_Hidden" not in all_names, f"Internal sheet pivot leaked into list: {all_names}"

    res_bare_hidden = _execute_calc_tool(doc, ctx, "pivot_table_refresh", {"name": "WA_Hidden"})
    assert res_bare_hidden.get("status") == "error"
    assert res_bare_hidden.get("code") == "PIVOT_TABLE_NOT_FOUND"

    res_explicit_hidden = _execute_calc_tool(doc, ctx, "pivot_table_refresh", {
        "name": "WA_Hidden",
        "sheet": "_wa_hidden",
    })
    assert res_explicit_hidden.get("status") == "ok", f"explicit hidden refresh failed: {res_explicit_hidden}"

    res_range_dest = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_PivotRangeDest",
        "source_range": "A1:B6",
        "source_sheet": sn,
        "destination_sheet": sn,
        "destination_cell": "H20:I21",
        "row_fields": ["Month"],
        "data_fields": ["Sales"],
    })
    assert res_range_dest.get("status") == "ok", f"create with range dest failed: {res_range_dest}"

    res_list_sn = _execute_calc_tool(doc, ctx, "pivot_table_list", {"sheet": sn})
    assert res_list_sn.get("status") == "ok"
    by_name = {p["name"]: p for p in res_list_sn.get("pivot_tables", [])}
    assert by_name["WA_PivotRangeDest"]["output_range"].startswith("H20:")


@native_test
@with_native_doc("calc")
def test_pivot_create_on_apostrophe_sheet_uno(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("O'Brien", sheets.getCount())

    res_write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": "'O''Brien'.A1:B3",
        "values": [["Month", "Sales"], ["Jan", "100"], ["Feb", "150"]],
    })
    assert res_write.get("status") == "ok", f"write_range failed: {res_write}"

    res = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "ApostrophePivot",
        "source_range": "A1:B3",
        "source_sheet": "O'Brien",
        "destination_sheet": "O'Brien",
        "destination_cell": "D1",
        "row_fields": ["Month"],
        "data_fields": ["Sales"],
    })
    assert res.get("status") == "ok", f"pivot_table_create failed: {res}"

    sheet = sheets.getByName("O'Brien")
    rows = sheet.getCellRangeByName("D1:E6").getDataArray()
    assert any(row[0] == "Jan" for row in rows), f"Expected 'Jan' row in {rows}"
    assert any(250 in row for row in rows), f"Expected total 250 in {rows}"


@native_test
@with_native_doc("calc")
def test_pivot_create_is_one_undo_step_uno(ctx, doc):
    from plugin.doc.compound_undo import undo_titles

    sheets = doc.getSheets()
    sn = "PivotUndo"
    if sheets.hasByName(sn):
        sheets.removeByName(sn)
    sheets.insertNewByName(sn, sheets.getCount())
    sheet = sheets.getByName(sn)
    try:
        res_write = _execute_calc_tool(
            doc,
            ctx,
            "write_range",
            {
                "range": f"{sn}.A1:B4",
                "values": [["Month", "Sales"], ["Jan", "100"], ["Feb", "150"], ["Mar", "200"]],
            },
        )
        assert res_write.get("status") == "ok"

        before = undo_titles(doc)
        assert before is not None

        res = _execute_calc_tool(
            doc,
            ctx,
            "pivot_table_create",
            {
                "name": "WA_PivotUndo",
                "source_range": "A1:B4",
                "source_sheet": sn,
                "destination_sheet": sn,
                "destination_cell": "E1",
                "row_fields": ["Month"],
                "data_fields": ["Sales"],
            },
        )
        assert res.get("status") == "ok"

        after = undo_titles(doc)
        assert after is not None
        delta = after[: len(after) - len(before)]
        assert delta == ("WriterAgent: Create pivot table",)

        doc.getUndoManager().undo()
        res_list = _execute_calc_tool(doc, ctx, "pivot_table_list", {"sheet": sn})
        names = [p["name"] for p in res_list.get("pivot_tables", [])]
        assert "WA_PivotUndo" not in names
        assert sheet.getCellByPosition(4, 0).getString() == ""
    finally:
        if sheets.hasByName(sn):
            sheets.removeByName(sn)


@native_test
@with_native_doc("calc")
def test_pivot_create_refuses_occupied_destination_area_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sn = sheet.getName()
    res_write = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {
            "range": "A1:B4",
            "values": [["Month", "Sales"], ["Jan", "100"], ["Feb", "150"], ["Mar", "200"]],
        },
    )
    assert res_write.get("status") == "ok", res_write
    sheet.getCellRangeByName("E1").setString("Existing")

    res = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_BlockedPivot",
            "source_range": "A1:B4",
            "source_sheet": sn,
            "destination_sheet": sn,
            "destination_cell": "D1",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res.get("status") == "error" and res.get("code") == "SPILL_BLOCKED", res
    assert "E1" in res.get("details", {}).get("blocking_cells", []), res
    assert res.get("details", {}).get("needed_range", "").startswith("D1:"), res
    assert not sheet.getDataPilotTables().hasByName("WA_BlockedPivot")
    assert sheet.getCellRangeByName("E1").getString() == "Existing"
    assert sheet.getCellRangeByName("D1").getFormula() == ""

    # Sheet overflow must leave no stray pivot table behind, so retrying with the same name succeeds.
    res_overflow = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_OverflowPivot",
            "source_range": "A1:B4",
            "source_sheet": sn,
            "destination_sheet": sn,
            "destination_cell": "D1048575",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res_overflow.get("status") == "error", res_overflow
    assert not sheet.getDataPilotTables().hasByName("WA_OverflowPivot")

    res_retry = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_OverflowPivot",
            "source_range": "A1:B4",
            "source_sheet": sn,
            "destination_sheet": sn,
            "destination_cell": "J1",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res_retry.get("status") == "ok", res_retry


@native_test
@with_native_doc("calc")
def test_pivot_create_refuses_source_range_overlap_uno(ctx, doc):
    sheets = doc.getSheets()
    sheet = sheets.getByIndex(0)
    sn = sheet.getName()
    rows = [["Month", "Sales"], ["Jan", "100"], ["Feb", "150"], ["Mar", "200"]]
    assert _execute_calc_tool(doc, ctx, "write_range", {"range": "A1:B4", "values": rows}).get("status") == "ok"

    # Destination inside the empty tail of the source range would count its own output on refresh.
    res_inside = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_SelfOverlap",
            "source_range": "A1:B100",
            "source_sheet": sn,
            "destination_sheet": sn,
            "destination_cell": "A50",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res_inside.get("status") == "error" and res_inside.get("code") == "SPILL_BLOCKED", res_inside
    assert not sheet.getDataPilotTables().hasByName("WA_SelfOverlap")
    assert sheet.getCellRangeByName("A50").getFormula() == ""

    # Destination outside the source range still succeeds with the right totals.
    res_ok = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_OutsideSource",
            "source_range": "A1:B100",
            "source_sheet": sn,
            "destination_sheet": sn,
            "destination_cell": "D1",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res_ok.get("status") == "ok", res_ok
    dp = sheet.getDataPilotTables().getByName("WA_OutsideSource")
    ora = dp.getOutputRange()
    out_rows = sheet.getCellRangeByPosition(ora.StartColumn, ora.StartRow, ora.EndColumn, ora.EndRow).getDataArray()
    totals = {str(r[0]): r[1] for r in out_rows if len(r) >= 2}
    assert totals.get("Feb") == 150.0, totals
    assert totals.get("Total Result") == 450.0, totals

    # Destination anchored to the left of the source range grows into it and must also be refused.
    sheets.insertNewByName("PivotShift", sheets.getCount())
    sheet2 = sheets.getByName("PivotShift")
    assert (
        _execute_calc_tool(doc, ctx, "write_range", {"range": "PivotShift.B1:C4", "values": rows}).get("status") == "ok"
    )
    res_grow = _execute_calc_tool(
        doc,
        ctx,
        "pivot_table_create",
        {
            "name": "WA_GrowOverlap",
            "source_range": "B1:C100",
            "source_sheet": "PivotShift",
            "destination_sheet": "PivotShift",
            "destination_cell": "A50",
            "row_fields": ["Month"],
            "data_fields": ["Sales"],
        },
    )
    assert res_grow.get("status") == "error" and res_grow.get("code") == "SPILL_BLOCKED", res_grow
    assert not sheet2.getDataPilotTables().hasByName("WA_GrowOverlap")
    assert sheet2.getCellRangeByName("A50").getFormula() == ""


@native_test
@with_native_doc("calc")
def test_pivot_create_ten_times_has_no_output_errors_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sn = sheet.getName()
    res_write = _execute_calc_tool(
        doc,
        ctx,
        "write_range",
        {
            "range": "A1:B6",
            "values": [
                ["Month", "Sales"],
                ["Jan", 100],
                ["Feb", 150],
                ["Mar", 200],
                ["Apr", 250],
                ["May", 300],
            ],
        },
    )
    assert res_write.get("status") == "ok", res_write

    dp_tables = sheet.getDataPilotTables()
    for idx in range(10):
        pname = f"WA_CleanPivot_{idx}"
        dest_row = 1 + idx * 10
        res = _execute_calc_tool(
            doc,
            ctx,
            "pivot_table_create",
            {
                "name": pname,
                "source_range": "A1:B6",
                "source_sheet": sn,
                "destination_sheet": sn,
                "destination_cell": f"E{dest_row}",
                "row_fields": ["Month"],
                "data_fields": ["Sales"],
            },
        )
        assert res.get("status") == "ok", f"create #{idx} failed: {res}"
        dp = dp_tables.getByName(pname)
        ora = dp.getOutputRange()
        first_cell = sheet.getCellByPosition(ora.StartColumn, ora.StartRow)
        assert first_cell.getError() == 0, f"pivot #{idx} first cell error {first_cell.getError()} ({first_cell.getString()!r})"
        out_rng = sheet.getCellRangeByPosition(ora.StartColumn, ora.StartRow, ora.EndColumn, ora.EndRow)
        err_ranges = list(out_rng.queryFormulaCells(RESULT_ERROR).getRangeAddresses())
        assert not err_ranges, f"pivot #{idx} output had error cells: {out_rng.getDataArray()}"

    # Source containing a formula error triggers the post-insert refresh; releasing the
    # descriptor before refresh keeps the top-left Filter cell free of #SPILL! (Err:541).
    sheet.getCellRangeByName("B3").setFormula("=1/0")
    for idx in range(10):
        pname = f"WA_ErrSrcPivot_{idx}"
        dest_row = 1 + idx * 10
        res = _execute_calc_tool(
            doc,
            ctx,
            "pivot_table_create",
            {
                "name": pname,
                "source_range": "A1:B6",
                "source_sheet": sn,
                "destination_sheet": sn,
                "destination_cell": f"H{dest_row}",
                "row_fields": ["Month"],
                "data_fields": ["Sales"],
            },
        )
        assert res.get("status") == "ok", f"error-source create #{idx} failed: {res}"
        dp = dp_tables.getByName(pname)
        ora = dp.getOutputRange()
        first_cell = sheet.getCellByPosition(ora.StartColumn, ora.StartRow)
        assert first_cell.getError() == 0, (
            f"error-source pivot #{idx} first cell error {first_cell.getError()} ({first_cell.getString()!r})"
        )


def _tool_text(res):
    parts = [str(res.get("message", ""))]
    for warn in res.get("warnings") or []:
        parts.append(str(warn.get("message", "")))
    return " ".join(parts)


@native_test
@with_native_doc("calc")
def test_pivot_block_refuses_structure_and_names_sort_and_write_uno(ctx, doc):
    sn = doc.getSheets().getByIndex(0).getName()
    sheet = doc.getSheets().getByIndex(0)
    res_write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": "H1:I6",
        "values": [
            ["Month", "Sales"],
            ["Jan", "100"],
            ["Feb", "150"],
            ["Mar", "200"],
            ["Apr", "250"],
            ["May", "300"],
        ],
    })
    assert res_write.get("status") == "ok", res_write

    created = _execute_calc_tool(doc, ctx, "pivot_table_create", {
        "name": "WA_PivotArea",
        "source_range": "H1:I6",
        "source_sheet": sn,
        "destination_sheet": sn,
        "destination_cell": "A3",
        "row_fields": ["Month"],
        "data_fields": ["Sales"],
    })
    assert created.get("status") == "ok", created

    ora = sheet.getDataPilotTables().getByName("WA_PivotArea").getOutputRange()
    block = (
        int(ora.StartColumn),
        int(ora.StartRow),
        int(ora.EndColumn),
        int(ora.EndRow),
    )
    before = sheet.getCellRangeByPosition(*block).getDataArray()
    mid_row = block[1] + 2  # 1-based row inside the block, not the first row
    mid_col = "B"

    ins_row = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "rows", "start": mid_row})
    assert ins_row.get("status") == "error" and ins_row.get("code") == "PIVOT_TABLE", ins_row
    assert "WA_PivotArea" in ins_row.get("message", ""), ins_row
    del_row = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "rows", "start": mid_row})
    assert del_row.get("status") == "error" and del_row.get("code") == "PIVOT_TABLE", del_row
    assert "WA_PivotArea" in del_row.get("message", ""), del_row
    ins_col = _execute_calc_tool(doc, ctx, "insert_structure", {"structure_type": "columns", "start": mid_col})
    assert ins_col.get("status") == "error" and ins_col.get("code") == "PIVOT_TABLE", ins_col
    del_col = _execute_calc_tool(doc, ctx, "delete_structure", {"structure_type": "columns", "start": mid_col})
    assert del_col.get("status") == "error" and del_col.get("code") == "PIVOT_TABLE", del_col
    ora_same = sheet.getDataPilotTables().getByName("WA_PivotArea").getOutputRange()
    assert (
        int(ora_same.StartColumn),
        int(ora_same.StartRow),
        int(ora_same.EndColumn),
        int(ora_same.EndRow),
    ) == block
    assert sheet.getCellRangeByPosition(*block).getDataArray() == before

    above = _execute_calc_tool(
        doc, ctx, "insert_structure", {"structure_type": "rows", "start": block[1] + 1}
    )
    assert above.get("status") == "ok", above
    ora_moved = sheet.getDataPilotTables().getByName("WA_PivotArea").getOutputRange()
    assert int(ora_moved.StartRow) == block[1] + 1

    sort_range = (
        f"A{int(ora_moved.StartRow) + 1}:B{int(ora_moved.EndRow) + 1}"
    )
    sort_res = _execute_calc_tool(doc, ctx, "sort_range", {
        "range": [sort_range],
        "sort_column": 1,
        "ascending": True,
        "has_header": True,
    })
    assert sort_res.get("status") == "ok", sort_res
    assert any(w.get("code") == "PIVOT_TABLE_SORTED" for w in (sort_res.get("warnings") or [])), sort_res

    sort_again = _execute_calc_tool(doc, ctx, "sort_range", {
        "range": [sort_range],
        "sort_column": 1,
        "ascending": True,
        "has_header": True,
    })
    assert sort_again.get("status") == "ok", sort_again
    assert "no rows moved" in sort_again.get("message", ""), sort_again
    assert "WA_PivotArea" in sort_again.get("message", ""), sort_again

    merge_row = int(ora_moved.StartRow) + 3
    merge_range = f"A{merge_row}:B{merge_row}"
    merged = _execute_calc_tool(doc, ctx, "merge_cells", {"range": [merge_range]})
    assert merged.get("status") == "ok", merged
    assert any(
        w.get("code") == "PIVOT_TABLE_OVERWRITE" for w in (merged.get("warnings") or [])
    ), merged
    assert "WA_PivotArea" in _tool_text(merged), merged
    sort_merged = _execute_calc_tool(doc, ctx, "sort_range", {
        "range": [sort_range],
        "sort_column": 1,
        "ascending": False,
        "has_header": True,
    })
    assert sort_merged.get("status") == "ok", sort_merged
    assert "no rows moved" in sort_merged.get("message", ""), sort_merged
    assert "unmerge" in sort_merged.get("message", ""), sort_merged
    unmerged = _execute_calc_tool(doc, ctx, "merge_cells", {"range": [merge_range], "unmerge": True})
    assert unmerged.get("status") == "ok", unmerged
    assert any(
        w.get("code") == "PIVOT_TABLE_OVERWRITE" for w in (unmerged.get("warnings") or [])
    ), unmerged

    write_into = _execute_calc_tool(doc, ctx, "write_range", {
        "range": [f"A{int(ora_moved.StartRow) + 2}"],
        "values": "OVERWRITTEN",
    })
    assert write_into.get("status") == "ok", write_into
    assert "WA_PivotArea" in _tool_text(write_into), write_into
    write_beside = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["H10"],
        "values": "beside",
    })
    assert write_beside.get("status") == "ok", write_beside
    assert "WA_PivotArea" not in _tool_text(write_beside), write_beside
    assert not any(
        w.get("code") == "PIVOT_TABLE_OVERWRITE" for w in (write_beside.get("warnings") or [])
    ), write_beside

    src = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["M1:N1"],
        "values": [["x", "y"]],
    })
    assert src.get("status") == "ok", src
    copy_into = _execute_calc_tool(doc, ctx, "write_range", {
        "range": [f"A{int(ora_moved.StartRow) + 3}"],
        "source": "M1:N1",
    })
    assert copy_into.get("status") == "ok", copy_into
    assert any(
        w.get("code") == "PIVOT_TABLE_OVERWRITE" for w in (copy_into.get("warnings") or [])
    ), copy_into
