# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import zipfile

import uno
from com.sun.star.table import CellAddress
from com.sun.star.table.CellContentType import EMPTY

from plugin.calc.address_utils import MAX_COL, MAX_ROW
from plugin.calc.calc_utils import CELL_CONTENT_FLAGS
from plugin.doc.compound_undo import undo_titles
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, execute_calc_tool as _execute_calc_tool, with_native_doc
from tests.writer.doc_builders import reloaded_as


@native_test
@with_native_doc("calc")
def test_add_and_list_named_ranges(ctx, doc):
    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("MyTestRange"):
        named_ranges.removeByName("MyTestRange")
    if named_ranges.hasByName("OtherRange"):
        named_ranges.removeByName("OtherRange")

    # 1. Add Named Range with flag
    res = _execute_calc_tool(
        doc, ctx, "named_range_add",
        {"name": "MyTestRange", "content": "$Sheet1.$A$1:$B$2", "flags": ["print_area"]}
    )
    assert res.get("status") == "ok", f"named_range_add failed: {res}"
    assert named_ranges.hasByName("MyTestRange"), "Named range was not created"

    # Add another
    res2 = _execute_calc_tool(
        doc, ctx, "named_range_add",
        {"name": "OtherRange", "content": "$Sheet1.$C$1"}
    )
    assert res2.get("status") == "ok", f"named_range_add failed: {res2}"

    # 2. List Named Ranges
    res_list = _execute_calc_tool(doc, ctx, "named_range_list", {"scope": "global"})
    assert res_list.get("status") == "ok"
    ranges = res_list.get("result", [])
    names = [r["name"] for r in ranges]
    assert "MyTestRange" in names
    assert "OtherRange" in names

    my_range = next(r for r in ranges if r["name"] == "MyTestRange")
    assert "$Sheet1.$A$1:$B$2" in my_range["content"]
    assert "print_area" in my_range["flags"]

    # Clean up
    if named_ranges.hasByName("MyTestRange"):
        named_ranges.removeByName("MyTestRange")
    if named_ranges.hasByName("OtherRange"):
        named_ranges.removeByName("OtherRange")


@native_test
@with_native_doc("calc")
def test_get_info_and_edit_named_range(ctx, doc):
    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("EditTestRange"):
        named_ranges.removeByName("EditTestRange")
    if named_ranges.hasByName("RenamedTestRange"):
        named_ranges.removeByName("RenamedTestRange")

    # Add range
    res_add = _execute_calc_tool(
        doc, ctx, "named_range_add",
        {"name": "EditTestRange", "content": "$Sheet1.$A$1:$C$5"}
    )
    assert res_add.get("status") == "ok"

    # Get info
    res_info = _execute_calc_tool(doc, ctx, "named_range_get_info", {"name": "EditTestRange"})
    assert res_info.get("status") == "ok"
    info = res_info.get("result", {})
    assert info.get("name") == "EditTestRange"
    assert info.get("scope") == "global"
    assert "referred_range" in info
    assert info["referred_range"]["rows"] == 5
    assert info["referred_range"]["columns"] == 3

    # Edit range: update content and rename
    res_edit = _execute_calc_tool(
        doc, ctx, "named_range_edit",
        {
            "name": "EditTestRange",
            "new_name": "RenamedTestRange",
            "content": "$Sheet1.$A$1:$B$2",
            "flags": ["filter_criteria"],
        }
    )
    assert res_edit.get("status") == "ok"
    assert not named_ranges.hasByName("EditTestRange")
    assert named_ranges.hasByName("RenamedTestRange")

    # Verify updated info
    res_info2 = _execute_calc_tool(doc, ctx, "named_range_get_info", {"name": "RenamedTestRange"})
    assert res_info2.get("status") == "ok"
    info2 = res_info2.get("result", {})
    assert info2.get("name") == "RenamedTestRange"
    assert info2["referred_range"]["rows"] == 2
    assert "filter_criteria" in info2["flags"]

    # Clean up
    if named_ranges.hasByName("RenamedTestRange"):
        named_ranges.removeByName("RenamedTestRange")


@native_test
@with_native_doc("calc")
def test_sheet_scoped_named_range(ctx, doc):
    sheets = doc.getSheets()
    sheet0 = sheets.getByIndex(0)
    sheet_name = sheet0.getName()

    # Ensure clean state
    if sheet0.NamedRanges.hasByName("LocalRange"):
        sheet0.NamedRanges.removeByName("LocalRange")

    # Add sheet-local named range
    res_add = _execute_calc_tool(
        doc, ctx, "named_range_add",
        {"name": "LocalRange", "content": "$A$1:$A$10", "scope": sheet_name}
    )
    assert res_add.get("status") == "ok"
    assert sheet0.NamedRanges.hasByName("LocalRange")

    # List sheet-scoped ranges
    res_list = _execute_calc_tool(doc, ctx, "named_range_list", {"scope": sheet_name})
    assert res_list.get("status") == "ok"
    names = [r["name"] for r in res_list.get("result", [])]
    assert "LocalRange" in names

    # Delete sheet-scoped range
    res_del = _execute_calc_tool(
        doc, ctx, "named_range_delete",
        {"name": "LocalRange", "scope": sheet_name}
    )
    assert res_del.get("status") == "ok"
    assert not sheet0.NamedRanges.hasByName("LocalRange")


@native_test
@with_native_doc("calc")
def test_create_from_titles(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    # Set headers in A1:B1 and data in A2:B5
    sheet.getCellByPosition(0, 0).setString("ColAlpha")
    sheet.getCellByPosition(1, 0).setString("ColBeta")
    for row in range(1, 5):
        sheet.getCellByPosition(0, row).setValue(row * 10)
        sheet.getCellByPosition(1, row).setValue(row * 20)

    named_ranges = doc.NamedRanges
    if named_ranges.hasByName("ColAlpha"):
        named_ranges.removeByName("ColAlpha")
    if named_ranges.hasByName("ColBeta"):
        named_ranges.removeByName("ColBeta")

    res = _execute_calc_tool(
        doc, ctx, "named_range_create_from_titles",
        {"range": ["A1:B5"], "border": "top", "scope": "global"}
    )
    assert res.get("status") == "ok", f"named_range_create_from_titles failed: {res}"
    assert named_ranges.hasByName("ColAlpha"), "ColAlpha named range was not created"
    assert named_ranges.hasByName("ColBeta"), "ColBeta named range was not created"

    # Clean up
    if named_ranges.hasByName("ColAlpha"):
        named_ranges.removeByName("ColAlpha")
    if named_ranges.hasByName("ColBeta"):
        named_ranges.removeByName("ColBeta")


@native_test
@with_native_doc("calc")
def test_delete_named_range(ctx, doc):
    named_ranges = doc.NamedRanges
    if not named_ranges.hasByName("DeleteTestRange"):
        addr = CellAddress(Sheet=0, Column=0, Row=0)
        named_ranges.addNewByName("DeleteTestRange", "$Sheet1.$A$1", addr, 0)

    res = _execute_calc_tool(doc, ctx, "named_range_delete", {"name": "DeleteTestRange"})
    assert res.get("status") == "ok", f"named_range_delete failed: {res}"
    assert not named_ranges.hasByName("DeleteTestRange"), "Named range was not deleted"


@native_test
@with_native_doc("calc")
def test_transparent_named_range_read_write(ctx, doc):
    named_ranges = doc.NamedRanges
    if not named_ranges.hasByName("TransparentRange"):
        addr = CellAddress(Sheet=0, Column=0, Row=9)
        named_ranges.addNewByName("TransparentRange", "$Sheet1.$A$10:$B$10", addr, 0)

    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 9).setString("Apple")
    sheet.getCellByPosition(1, 9).setString("Banana")

    # 1. Read using the named range
    res_read = _execute_calc_tool(doc, ctx, "read_range", {"range": ["TransparentRange"]})
    assert res_read.get("status") == "ok", f"read_range failed: {res_read}"

    result_data = res_read["result"][0]["result"][0]
    assert result_data["range"] == "TransparentRange"
    assert result_data["origin"] == "A10"
    assert result_data["rows"] == [["Apple", "Banana"]]

    # 2. Write using the named range
    res_write = _execute_calc_tool(doc, ctx, "write_range", {
        "range": ["TransparentRange"],
        "values": '["Cherry", "Date"]'
    })
    assert res_write.get("status") == "ok", f"write_range failed: {res_write}"
    assert sheet.getCellByPosition(0, 9).getString() == "Cherry"
    assert sheet.getCellByPosition(1, 9).getString() == "Date"

    # Clean up
    if named_ranges.hasByName("TransparentRange"):
        named_ranges.removeByName("TransparentRange")


@native_test
@with_native_doc("calc")
def test_create_from_titles_from_named_range(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellByPosition(0, 0).setString("ColAlpha")
    sheet.getCellByPosition(1, 0).setString("ColBeta")
    for row in range(1, 5):
        sheet.getCellByPosition(0, row).setValue(row * 10)
        sheet.getCellByPosition(1, row).setValue(row * 20)

    named_ranges = doc.NamedRanges
    for name in ("Table", "ColAlpha", "ColBeta"):
        if named_ranges.hasByName(name):
            named_ranges.removeByName(name)
    named_ranges.addNewByName("Table", "$Sheet1.$A$1:$B$5", CellAddress(Sheet=0, Column=0, Row=0), 0)
    try:
        res = _execute_calc_tool(
            doc, ctx, "named_range_create_from_titles",
            {"range": ["Table"], "border": "top", "scope": "global"},
        )
        assert res.get("status") == "ok", f"named_range_create_from_titles failed: {res}"
        assert named_ranges.hasByName("ColAlpha"), "ColAlpha named range was not created"
        assert named_ranges.hasByName("ColBeta"), "ColBeta named range was not created"

        res_two = _execute_calc_tool(
            doc, ctx, "named_range_create_from_titles",
            {"range": ["A1:B5", "C1:D5"], "border": "top", "scope": "global"},
        )
        assert res_two.get("status") == "error"
        assert res_two.get("code") == "INVALID_PARAM"
    finally:
        for name in ("Table", "ColAlpha", "ColBeta"):
            if named_ranges.hasByName(name):
                named_ranges.removeByName(name)


@native_test
@with_native_doc("calc")
def test_named_range_edit_is_one_undo_step_uno(ctx, doc):
    from plugin.doc.compound_undo import undo_titles

    named_ranges = doc.NamedRanges
    for name in ("UndoOld", "UndoNew"):
        if named_ranges.hasByName(name):
            named_ranges.removeByName(name)

    res_add = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "UndoOld", "content": "$Sheet1.$A$1:$B$2"})
    assert res_add.get("status") == "ok"
    try:
        before = undo_titles(doc)
        assert before is not None

        res = _execute_calc_tool(
            doc,
            ctx,
            "named_range_edit",
            {"name": "UndoOld", "new_name": "UndoNew", "content": "$Sheet1.$C$3:$D$4", "flags": ["print_area"]},
        )
        assert res.get("status") == "ok"

        after = undo_titles(doc)
        assert after is not None
        delta = after[: len(after) - len(before)]
        assert delta == ("WriterAgent: Edit named range",)

        doc.getUndoManager().undo()
        assert named_ranges.hasByName("UndoOld")
        assert not named_ranges.hasByName("UndoNew")
        assert named_ranges.getByName("UndoOld").getContent() == "$Sheet1.$A$1:$B$2"
    finally:
        for name in ("UndoOld", "UndoNew"):
            if named_ranges.hasByName(name):
                named_ranges.removeByName(name)


@native_test
@with_native_doc("calc")
def test_delete_named_range_used_by_formula_requires_confirm_uno(ctx, doc):
    named_ranges = doc.NamedRanges
    sheet = doc.getSheets().getByIndex(0)
    sn = sheet.getName()
    for name in ("TaxRate", "ShadowRate"):
        if named_ranges.hasByName(name):
            named_ranges.removeByName(name)
        if sheet.NamedRanges.hasByName(name):
            sheet.NamedRanges.removeByName(name)

    assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "TaxRate", "content": "0.1"}).get("status") == "ok"
    sheet.getCellRangeByName("C1").setFormula("=IFERROR(100*TaxRate;0)")
    sheet.getCellRangeByName("C2").setFormula("=100*TaxRate")
    doc.calculate()
    assert sheet.getCellRangeByName("C1").getValue() == 10.0

    try:
        # Both IFERROR and direct uses are caught, including when AutoCalculate is off.
        doc.enableAutomaticCalculation(False)
        try:
            refused = _execute_calc_tool(doc, ctx, "named_range_delete", {"name": "TaxRate"})
            assert refused.get("status") == "error" and refused.get("code") == "REFS_WOULD_BREAK", refused
            broken = refused.get("details", {}).get("broken_cells", [])
            assert f"{sn}.C1" in broken and f"{sn}.C2" in broken, refused
            assert named_ranges.hasByName("TaxRate")
        finally:
            doc.enableAutomaticCalculation(True)

        assert sheet.getCellRangeByName("C1").getValue() == 10.0
        assert sheet.getCellRangeByName("C2").getError() == 0

        # Deleting a sheet-local name that shadows a global one refuses with a rebind message (not #NAME?).
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "ShadowRate", "content": "0.1"}).get("status") == "ok"
        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "ShadowRate", "content": "0.5", "scope": sn}
        ).get("status") == "ok"
        sheet.getCellRangeByName("C3").setFormula("=100*ShadowRate")
        doc.calculate()
        assert sheet.getCellRangeByName("C3").getValue() == 50.0
        refused_shadow = _execute_calc_tool(doc, ctx, "named_range_delete", {"name": "ShadowRate", "scope": sn})
        assert refused_shadow.get("status") == "error" and refused_shadow.get("code") == "REFS_WOULD_BREAK", refused_shadow
        assert f"{sn}.C3" in refused_shadow.get("details", {}).get("broken_cells", []), refused_shadow
        assert sheet.NamedRanges.hasByName("ShadowRate")

        confirmed = _execute_calc_tool(doc, ctx, "named_range_delete", {"name": "TaxRate", "confirm": True})
        assert confirmed.get("status") == "ok", confirmed
        assert not named_ranges.hasByName("TaxRate")
        assert confirmed.get("warnings", [{}])[0].get("code") == "REFS_BROKEN"
    finally:
        for name in ("TaxRate", "ShadowRate"):
            if sheet.NamedRanges.hasByName(name):
                sheet.NamedRanges.removeByName(name)
            if named_ranges.hasByName(name):
                named_ranges.removeByName(name)


@native_test
def test_named_range_rename_updates_formulas_and_undoes_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        sheets = doc.getSheets()
        sales = sheets.getByIndex(0)
        sales.setName("Sales")
        sheets.insertNewByName("Summary", 1)
        sheets.insertNewByName("Costs", 2)
        summary = sheets.getByName("Summary")
        costs = sheets.getByName("Costs")

        sales.getCellRangeByName("A1").setValue(5)
        sales.getCellRangeByName("A2").setValue(7)
        costs.getCellRangeByName("A1").setValue(100)

        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Qty", "content": "$Sales.$A$1:$A$2"}).get("status") == "ok"
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "DoubleQty", "content": "SUM(Qty)*2"}).get("status") == "ok"
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Qty", "content": "$Costs.$A$1", "scope": "Costs"}).get("status") == "ok"

        sales.getCellRangeByName("B1").setFormula("=SUM(Qty)*2")
        summary.getCellRangeByName("B1").setFormula("=SUM(Qty)*3")
        sales.getCellRangeByName("C1:C2").setArrayFormula("=Qty*10")
        sales.getCellRangeByName("D1").setFormula("=DoubleQty")
        costs.getCellRangeByName("B1").setFormula("=Qty*2")
        doc.calculateAll()

        before = undo_titles(doc)
        assert before is not None

        res = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "Qty", "new_name": "Amount", "scope": "global"})
        assert res.get("status") == "ok", res
        doc.calculateAll()

        after = undo_titles(doc)
        assert after is not None
        assert after[: len(after) - len(before)] == ("WriterAgent: Edit named range",)

        assert doc.NamedRanges.hasByName("Amount") and not doc.NamedRanges.hasByName("Qty")
        assert sales.getCellRangeByName("B1").getFormula() == "=SUM(Amount)*2"
        assert sales.getCellRangeByName("B1").getValue() == 24.0
        assert summary.getCellRangeByName("B1").getFormula() == "=SUM(Amount)*3"
        assert summary.getCellRangeByName("B1").getValue() == 36.0
        assert sales.getCellRangeByName("C1:C2").getArrayFormula() == "{=Amount*10}"
        assert (sales.getCellRangeByName("C1").getValue(), sales.getCellRangeByName("C2").getValue()) == (50.0, 70.0)
        assert "Amount" in doc.NamedRanges.getByName("DoubleQty").getContent()
        assert sales.getCellRangeByName("D1").getValue() == 24.0
        # Costs has its own sheet-local Qty, so Costs.B1 must stay untouched.
        assert costs.getCellRangeByName("B1").getFormula() == "=Qty*2"
        assert costs.getCellRangeByName("B1").getValue() == 200.0

        doc.getUndoManager().undo()
        doc.calculateAll()

        assert doc.NamedRanges.hasByName("Qty") and not doc.NamedRanges.hasByName("Amount")
        assert sales.getCellRangeByName("B1").getFormula() == "=SUM(Qty)*2"
        assert sales.getCellRangeByName("B1").getValue() == 24.0
        assert summary.getCellRangeByName("B1").getFormula() == "=SUM(Qty)*3"
        assert summary.getCellRangeByName("B1").getValue() == 36.0
        assert sales.getCellRangeByName("C1:C2").getArrayFormula() == "{=Qty*10}"
        assert (sales.getCellRangeByName("C1").getValue(), sales.getCellRangeByName("C2").getValue()) == (50.0, 70.0)
        assert "Qty" in doc.NamedRanges.getByName("DoubleQty").getContent()
        assert sales.getCellRangeByName("D1").getValue() == 24.0
        assert costs.getCellRangeByName("B1").getFormula() == "=Qty*2"
        assert costs.getCellRangeByName("B1").getValue() == 200.0

        # Redo restores the rename and all formulas cleanly.
        doc.getUndoManager().redo()
        doc.calculateAll()
        assert doc.NamedRanges.hasByName("Amount") and not doc.NamedRanges.hasByName("Qty")
        assert sales.getCellRangeByName("B1").getFormula() == "=SUM(Amount)*2"
        assert sales.getCellRangeByName("B1").getValue() == 24.0
        assert summary.getCellRangeByName("B1").getFormula() == "=SUM(Amount)*3"
        assert sales.getCellRangeByName("C1:C2").getArrayFormula() == "{=Amount*10}"
        assert costs.getCellRangeByName("B1").getFormula() == "=Qty*2"

        # Renaming together with content in one call updates formulas and evaluates the new range; one Undo reverts both.
        res_both = _execute_calc_tool(
            doc,
            ctx,
            "named_range_edit",
            {"name": "Amount", "new_name": "Units", "content": "$Sales.$A$1:$A$1", "scope": "global"},
        )
        assert res_both.get("status") == "ok", res_both
        doc.calculateAll()
        assert doc.NamedRanges.hasByName("Units") and not doc.NamedRanges.hasByName("Amount")
        assert sales.getCellRangeByName("B1").getFormula() == "=SUM(Units)*2"
        assert sales.getCellRangeByName("B1").getValue() == 10.0
        assert summary.getCellRangeByName("B1").getFormula() == "=SUM(Units)*3"
        assert summary.getCellRangeByName("B1").getValue() == 15.0

        doc.getUndoManager().undo()
        doc.calculateAll()
        assert doc.NamedRanges.hasByName("Amount") and not doc.NamedRanges.hasByName("Units")
        assert sales.getCellRangeByName("B1").getFormula() == "=SUM(Amount)*2"
        assert sales.getCellRangeByName("B1").getValue() == 24.0
        assert summary.getCellRangeByName("B1").getValue() == 36.0


@native_test
def test_named_range_rename_cf_validation_and_shadow_conflicts_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        sheets = doc.getSheets()
        sales = sheets.getByIndex(0)
        sales.setName("Sales")
        sheets.insertNewByName("Summary", 1)
        summary = sheets.getByName("Summary")

        sales.getCellRangeByName("A1").setValue(5)
        sales.getCellRangeByName("A2").setValue(10)
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Qty", "content": "$Sales.$A$1"}).get("status") == "ok"
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "QtyList", "content": "$Sales.$A$1:$A$2"}).get("status") == "ok"
        summary.getCellRangeByName("B1").setFormula("=Qty*2")
        doc.calculateAll()

        # 1. Conditional format and validity list stay bound by TokenIndex across rename, .ods reload, and Undo.
        assert _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": ["Sales.E1:E3"], "operator": "GREATER", "formula1": "Qty", "style": "Good"},
        ).get("status") == "ok"
        f1 = sales.getCellRangeByName("F1")
        val = f1.getPropertyValue("Validation")
        val.setPropertyValue("Type", uno.Enum("com.sun.star.sheet.ValidationType", "LIST"))
        val.setFormula1("QtyList")
        f1.setPropertyValue("Validation", val)

        res_cf = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "Qty", "new_name": "Amount"})
        assert res_cf.get("status") == "ok", res_cf
        res_val = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "QtyList", "new_name": "AmountList"})
        assert res_val.get("status") == "ok", res_val
        doc.calculateAll()

        assert sales.getCellRangeByName("E1:E3").getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1() == "Amount"
        assert sales.getCellRangeByName("F1").getPropertyValue("Validation").getFormula1() == "AmountList"
        assert summary.getCellRangeByName("B1").getFormula() == "=Amount*2"
        assert summary.getCellRangeByName("B1").getValue() == 10.0

        with reloaded_as(ctx, doc, ".ods", "calc8") as ods:
            s_ods = ods.getSheets().getByName("Sales")
            assert s_ods.getCellRangeByName("E1:E3").getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1() == "Amount"
            assert s_ods.getCellRangeByName("F1").getPropertyValue("Validation").getFormula1() == "AmountList"

        doc.getUndoManager().undo()
        doc.getUndoManager().undo()
        doc.calculateAll()
        assert sales.getCellRangeByName("E1:E3").getPropertyValue("ConditionalFormat").getByIndex(0).getFormula1() == "Qty"
        assert sales.getCellRangeByName("F1").getPropertyValue("Validation").getFormula1() == "QtyList"
        assert summary.getCellRangeByName("B1").getFormula() == "=Qty*2"

        # 2. Global rename refused when a using sheet already has a local name with the new spelling.
        assert _execute_calc_tool(
            doc,
            ctx,
            "named_range_add",
            {"name": "Amount", "content": "$Summary.$A$1", "scope": "Summary"},
        ).get("status") == "ok"
        res_shadow = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "Qty", "new_name": "Amount", "scope": "global"})
        assert res_shadow.get("status") == "error" and res_shadow.get("code") == "INVALID_PARAM", res_shadow
        assert "shadow" in res_shadow.get("message", "").lower()
        assert doc.NamedRanges.hasByName("Qty") and summary.getCellRangeByName("B1").getFormula() == "=Qty*2"

        # 3. Sheet-scoped rename refused when that sheet uses a global name with the new spelling.
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "GlobalRate", "content": "0.2"}).get("status") == "ok"
        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "LocalRate", "content": "0.5", "scope": "Sales"}
        ).get("status") == "ok"
        sales.getCellRangeByName("G1").setFormula("=100*GlobalRate")
        doc.calculateAll()
        assert sales.getCellRangeByName("G1").getValue() == 20.0

        res_local_shadow = _execute_calc_tool(
            doc, ctx, "named_range_edit", {"name": "LocalRate", "new_name": "GlobalRate", "scope": "Sales"}
        )
        assert res_local_shadow.get("status") == "error" and res_local_shadow.get("code") == "INVALID_PARAM", res_local_shadow
        assert "shadow" in res_local_shadow.get("message", "").lower()
        assert sales.NamedRanges.hasByName("LocalRate") and not sales.NamedRanges.hasByName("GlobalRate")
        assert sales.getCellRangeByName("G1").getValue() == 20.0


@native_test
def test_named_range_rename_refuses_other_scope_spelling_conflicts_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        sheets = doc.getSheets()
        sales = sheets.getByIndex(0)
        sales.setName("Sales")
        sheets.insertNewByName("CFOnly", 1)
        cf_only = sheets.getByName("CFOnly")

        # 1. Global Derived = Qty*2 anchored on Sales, local Amount on Sales, no formula cells.
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Qty", "content": "$Sales.$A$1"}).get("status") == "ok"
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Derived", "content": "Qty*2"}).get("status") == "ok"
        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "Amount", "content": "$Sales.$A$2", "scope": "Sales"}
        ).get("status") == "ok"

        res_global = _execute_calc_tool(
            doc, ctx, "named_range_edit", {"name": "Qty", "new_name": "Amount", "scope": "global"}
        )
        assert res_global.get("status") == "error" and res_global.get("code") == "INVALID_PARAM", res_global
        assert "shadow" in res_global.get("message", "").lower()
        assert doc.NamedRanges.hasByName("Qty") and not doc.NamedRanges.hasByName("Amount")

        # 2. Sheet whose only use of the global name is a conditional format and which has a local target spelling.
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Metric", "content": "$Sales.$B$1"}).get("status") == "ok"
        assert _execute_calc_tool(
            doc,
            ctx,
            "conditional_formatting_add",
            {"range": ["CFOnly.B1:B3"], "operator": "GREATER", "formula1": "Metric", "style": "Good"},
        ).get("status") == "ok"
        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "Target", "content": "$CFOnly.$A$1", "scope": "CFOnly"}
        ).get("status") == "ok"

        res_cf = _execute_calc_tool(
            doc, ctx, "named_range_edit", {"name": "Metric", "new_name": "Target", "scope": "global"}
        )
        assert res_cf.get("status") == "error" and res_cf.get("code") == "INVALID_PARAM", res_cf
        assert "shadow" in res_cf.get("message", "").lower()
        assert doc.NamedRanges.hasByName("Metric") and not doc.NamedRanges.hasByName("Target")
        assert cf_only.NamedRanges.hasByName("Target")

        # 3. Sheet-local rename onto a global name used only by another global name.
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Rate", "content": "0.1"}).get("status") == "ok"
        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Twice", "content": "Rate*2"}).get("status") == "ok"
        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "LocalRate", "content": "0.5", "scope": "Sales"}
        ).get("status") == "ok"

        res_local = _execute_calc_tool(
            doc, ctx, "named_range_edit", {"name": "LocalRate", "new_name": "Rate", "scope": "Sales"}
        )
        assert res_local.get("status") == "error" and res_local.get("code") == "INVALID_PARAM", res_local
        assert "shadow" in res_local.get("message", "").lower()
        assert sales.NamedRanges.hasByName("LocalRate") and not sales.NamedRanges.hasByName("Rate")


@native_test
@with_native_doc("calc")
def test_named_range_content_must_parse_uno(ctx, doc):
    sheets = doc.getSheets()
    if not sheets.hasByName("Budget"):
        sheets.insertNewByName("Budget", sheets.getCount())
    if not sheets.hasByName("Bob's list"):
        sheets.insertNewByName("Bob's list", sheets.getCount())
    if not sheets.hasByName("My Sheet"):
        sheets.insertNewByName("My Sheet", sheets.getCount())
    if not sheets.hasByName("TblSheet"):
        sheets.insertNewByName("TblSheet", sheets.getCount())
    if not sheets.hasByName("Data 2"):
        sheets.insertNewByName("Data 2", sheets.getCount())
    named = doc.NamedRanges
    names = (
        "BadSheet",
        "BadQuote",
        "BadTail",
        "BadBang",
        "BadMixed",
        "GoodRange",
        "GoodQuoted",
        "GoodCol",
        "good",
        "GoodSum",
        "GoodNum",
        "GoodText",
        "GoodOffset",
        "GoodDiv",
        "GoodBroken",
        "GoodLn",
        "GoodTable",
        "GoodArity",
        "SkipLast",
        "Rate",
        "Twice",
        "EditTarget",
        "EditFormula",
    )
    for name in names:
        if named.hasByName(name):
            named.removeByName(name)
    sheet = sheets.getByIndex(0)
    last = sheet.getCellByPosition(MAX_COL, MAX_ROW)
    db_ranges = doc.DatabaseRanges
    if db_ranges.hasByName("Tbl"):
        db_ranges.removeByName("Tbl")

    try:
        miss = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadSheet", "content": "Bugdet.B2"})
        assert miss.get("status") == "error" and miss.get("code") == "INVALID_PARAM", miss
        assert "bugdet.b2" in miss.get("message", "").lower()
        assert "Available:" in miss.get("message", "")
        assert not named.hasByName("BadSheet")

        bang = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadBang", "content": "Bugdet!B2"})
        assert bang.get("status") == "error" and bang.get("code") == "INVALID_PARAM", bang
        assert "Available:" in bang.get("message", "")
        assert not named.hasByName("BadBang")

        quoted = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadQuote", "content": "$Bob's list.$B$2:$B$3"})
        assert quoted.get("status") == "error" and quoted.get("code") == "INVALID_PARAM", quoted
        assert "$bob" in quoted.get("message", "").lower()
        assert "$'Bob''s list'.$B$2:$B$3" in quoted.get("message", "")
        assert not named.hasByName("BadQuote")

        bang_quote = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadQuote", "content": "Bob's list!B2"})
        assert bang_quote.get("status") == "error" and bang_quote.get("code") == "INVALID_PARAM", bang_quote
        assert "'Bob''s list'!B2" in bang_quote.get("message", "")
        assert not named.hasByName("BadQuote")

        mixed = _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "BadMixed", "content": "$'My Sheet'.$B$2+Bugdet.B1"}
        )
        assert mixed.get("status") == "error" and mixed.get("code") == "INVALID_PARAM", mixed
        assert "$''My Sheet''" not in mixed.get("message", "")
        assert not named.hasByName("BadMixed")

        trailing = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadTail", "content": "$Budget.$A$1:$A$3x"})
        assert trailing.get("status") == "error" and trailing.get("code") == "INVALID_PARAM", trailing
        assert "$a$3x" in trailing.get("message", "").lower()
        assert not named.hasByName("BadTail")

        missing_join = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "BadSheet", "content": "$Q9 Data 2.$A$1"})
        assert missing_join.get("status") == "error" and missing_join.get("code") == "INVALID_PARAM", missing_join
        assert "Use " not in missing_join.get("message", "")
        assert not named.hasByName("BadSheet")

        in_string = _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "BadSheet", "content": 'IF($A$1="My Sheet.B2";My Sheet.B2;1)'}
        )
        assert in_string.get("status") == "error" and in_string.get("code") == "INVALID_PARAM", in_string
        assert 'IF($A$1="My Sheet.B2";\'My Sheet\'.B2;1)' in in_string.get("message", "")
        assert "\"'My Sheet'.B2\"" not in in_string.get("message", "")
        assert not named.hasByName("BadSheet")

        assert _execute_calc_tool(doc, ctx, "named_range_add", {"name": "EditTarget", "content": "$Sheet1.$A$1"}).get("status") == "ok"
        old = named.getByName("EditTarget").getContent()
        refused_edit = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "EditTarget", "content": "Bugdet.B2"})
        assert refused_edit.get("status") == "error" and refused_edit.get("code") == "INVALID_PARAM", refused_edit
        assert named.getByName("EditTarget").getContent() == old

        goods = (
            ("GoodRange", "$Sheet1.$B$2:$B$3"),
            ("GoodQuoted", "$'Bob''s list'.$B$2"),
            ("GoodCol", "$Sheet1.$A:$A"),
            ("good", "$Sheet1.$A$1"),
            ("GoodSum", "SUM(good)*2"),
            ("GoodNum", "0.19"),
            ("GoodText", '"text"'),
            ("GoodOffset", "OFFSET($Sheet1.$A$1;0;0;1;1)"),
            ("GoodDiv", "1/0"),
        )
        for name, content in goods:
            res = _execute_calc_tool(doc, ctx, "named_range_add", {"name": name, "content": content})
            assert res.get("status") == "ok", res
            assert named.hasByName(name)
            assert not res.get("warnings"), res

        sheet.getCellByPosition(1, 0).clearContents(CELL_CONTENT_FLAGS)
        ln = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "GoodLn", "content": "LN($Sheet1.$B$1)"})
        assert ln.get("status") == "ok", ln
        assert named.hasByName("GoodLn")
        assert not ln.get("warnings"), ln

        tbl_sheet = sheets.getByName("TblSheet")
        tbl_sheet.getCellByPosition(0, 0).setString("Amt")
        tbl_sheet.getCellByPosition(0, 1).setValue(3)
        db_ranges.addNewByName("Tbl", tbl_sheet.getCellRangeByPosition(0, 0, 0, 1).getRangeAddress())
        table = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "GoodTable", "content": "SUM(Tbl[Amt])"})
        assert table.get("status") == "ok", table
        assert named.hasByName("GoodTable")
        assert not table.get("warnings"), table

        broken = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "GoodBroken", "content": "=B2+"})
        assert broken.get("status") == "ok", broken
        assert named.hasByName("GoodBroken")
        warnings = broken.get("warnings") or []
        assert warnings and "Err:" in str(warnings[0]), broken
        assert last.getType() == EMPTY

        arity = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "GoodArity", "content": "SUBTOTAL(9)"})
        assert arity.get("status") == "ok", arity
        assert named.hasByName("GoodArity")
        assert not arity.get("warnings"), arity
        assert last.getType() == EMPTY

        last.setString("keep")
        try:
            skipped_last = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "SkipLast", "content": "=B2+"})
            assert skipped_last.get("status") == "ok", skipped_last
            assert named.hasByName("SkipLast")
            assert not skipped_last.get("warnings"), skipped_last
            assert last.getString() == "keep"
        finally:
            last.clearContents(CELL_CONTENT_FLAGS)

        local_broken = _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "Rate", "content": "=B2+", "scope": sheet.getName()}
        )
        assert local_broken.get("status") == "ok", local_broken
        shadowed = _execute_calc_tool(doc, ctx, "named_range_add", {"name": "Rate", "content": "5"})
        assert shadowed.get("status") == "ok", shadowed
        assert named.hasByName("Rate")
        assert not shadowed.get("warnings"), shadowed
        sheet.NamedRanges.removeByName("Rate")

        ctrl = doc.getCurrentController()
        before = ctrl.getSelection().getRangeAddress()
        added = _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "Twice", "content": "SUM($Sheet1.$A$1)*2"}
        )
        assert added.get("status") == "ok", added
        assert last.getType() == EMPTY
        doc.getUndoManager().undo()
        assert not named.hasByName("Twice")
        assert last.getType() == EMPTY
        after = ctrl.getSelection().getRangeAddress()
        assert (after.Sheet, after.StartColumn, after.StartRow) == (before.Sheet, before.StartColumn, before.StartRow)

        assert _execute_calc_tool(
            doc, ctx, "named_range_add", {"name": "EditFormula", "content": "SUM($Sheet1.$A$1)*2"}
        ).get("status") == "ok"
        old_formula = named.getByName("EditFormula").getContent()
        edited = _execute_calc_tool(doc, ctx, "named_range_edit", {"name": "EditFormula", "content": "SUM($Sheet1.$A$1)*3"})
        assert edited.get("status") == "ok", edited
        assert last.getType() == EMPTY
        doc.getUndoManager().undo()
        assert named.getByName("EditFormula").getContent() == old_formula
        assert last.getType() == EMPTY

        sheet.protect("")
        try:
            protected = _execute_calc_tool(
                doc, ctx, "named_range_add", {"name": "Twice", "content": "SUM($Sheet1.$A$1)*2"}
            )
            assert protected.get("status") == "ok", protected
            assert last.getType() == EMPTY
        finally:
            sheet.unprotect("")
            if named.hasByName("Twice"):
                named.removeByName("Twice")

        recording = bool(doc.RecordChanges)
        doc.RecordChanges = True
        try:
            tracked = _execute_calc_tool(
                doc, ctx, "named_range_add", {"name": "Twice", "content": "SUM($Sheet1.$A$1)*2"}
            )
            assert tracked.get("status") == "ok", tracked
            saved = reloaded_as(ctx, doc, ".ods", "calc8")
            with saved:
                with zipfile.ZipFile(saved.path) as zf:
                    xml = zf.read("content.xml").decode("utf-8")
                assert "table:cell-content-change" not in xml
        finally:
            doc.RecordChanges = recording
            if named.hasByName("Twice"):
                named.removeByName("Twice")
    finally:
        if sheet.isProtected():
            sheet.unprotect("")
        if db_ranges.hasByName("Tbl"):
            db_ranges.removeByName("Tbl")
        if last.getType() != EMPTY:
            last.clearContents(CELL_CONTENT_FLAGS)
        if sheet.NamedRanges.hasByName("Rate"):
            sheet.NamedRanges.removeByName("Rate")
        for name in names:
            if named.hasByName(name):
                named.removeByName(name)
