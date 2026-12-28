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
from com.sun.star.awt import Size
from com.sun.star.table import CellAddress


@native_test
@with_native_doc("calc")
def test_calc_comments(ctx, doc):
    # 1. Add a comment
    res_add = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "A10", "text": "This is a test comment"})
    assert res_add.get("status") == "ok", f"cell_comment_add failed: {res_add}"

    # 2. List comments to verify
    res_list = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
    assert res_list.get("status") == "ok", f"cell_comment_list failed: {res_list}"
    comments = res_list.get("comments", [])

    found = False
    for c in comments:
        if c.get("cell") == "A10" and c.get("text") == "This is a test comment":
            found = True
            break
    assert found, f"Comment not found in list: {comments}"

    # 3. Delete the comment
    res_delete = _execute_calc_tool(doc, ctx, "cell_comment_delete", {"cell": "A10"})
    assert res_delete.get("status") == "ok", f"cell_comment_delete failed: {res_delete}"

    # 4. Verify deletion
    res_list_after = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
    comments_after = res_list_after.get("comments", [])
    found_after = any(c.get("cell") == "A10" for c in comments_after)
    assert not found_after, "Comment was not deleted"


@native_test
@with_native_doc("calc")
def test_calc_comments_update_keeps_one_note(ctx, doc):
    res_add1 = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "B5", "text": "First note"})
    assert res_add1.get("status") == "ok"

    res_add2 = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "B5", "text": "Updated note"})
    assert res_add2.get("status") == "ok"

    res_list = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
    matching = [c for c in res_list.get("comments", []) if c.get("cell") == "B5"]
    assert len(matching) == 1
    assert matching[0]["text"] == "Updated note"


@native_test
@with_native_doc("calc")
def test_calc_comment_on_named_range_cell(ctx, doc):
    named_ranges = doc.NamedRanges
    for name in ("NoteCell", "NoteMulti"):
        if named_ranges.hasByName(name):
            named_ranges.removeByName(name)
    named_ranges.addNewByName("NoteCell", "$Sheet1.$B$7", CellAddress(Sheet=0, Column=1, Row=6), 0)
    named_ranges.addNewByName("NoteMulti", "$Sheet1.$A$1:$A$3", CellAddress(Sheet=0, Column=0, Row=0), 0)
    try:
        res_add = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "NoteCell", "text": "Named cell note"})
        assert res_add.get("status") == "ok", f"cell_comment_add failed: {res_add}"

        res_list = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
        assert res_list.get("status") == "ok"
        matching = [c for c in res_list.get("comments", []) if c.get("cell") == "B7"]
        assert len(matching) == 1 and matching[0]["text"] == "Named cell note"

        res_del = _execute_calc_tool(doc, ctx, "cell_comment_delete", {"cell": "NoteCell"})
        assert res_del.get("status") == "ok", f"cell_comment_delete failed: {res_del}"

        res_after = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
        assert not [c for c in res_after.get("comments", []) if c.get("cell") == "B7"]

        res_multi = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "NoteMulti", "text": "Should fail"})
        assert res_multi.get("status") == "error"
        assert "needs one cell" in res_multi.get("message", "")
    finally:
        for name in ("NoteCell", "NoteMulti"):
            if named_ranges.hasByName(name):
                named_ranges.removeByName(name)


@native_test
@with_native_doc("calc")
def test_calc_comments_refused_on_protected_sheet_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    assert _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "A1", "text": "Keep me"}).get("status") == "ok"
    sheet.protect("")
    try:
        res_add = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "B1", "text": "Blocked"})
        assert res_add.get("status") == "error" and res_add.get("code") == "CELLS_PROTECTED", res_add

        res_upd = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "A1", "text": "Overwritten"})
        assert res_upd.get("status") == "error" and res_upd.get("code") == "CELLS_PROTECTED", res_upd

        res_del = _execute_calc_tool(doc, ctx, "cell_comment_delete", {"cell": "A1"})
        assert res_del.get("status") == "error" and res_del.get("code") == "CELLS_PROTECTED", res_del

        listed = _execute_calc_tool(doc, ctx, "cell_comment_list", {})
        comments = {c["cell"]: c["text"] for c in listed.get("comments", [])}
        assert comments == {"A1": "Keep me"}, comments
    finally:
        sheet.unprotect("")


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_comment_update_is_one_undo_step_and_keeps_visibility_uno(ctx, doc):
    """Updating an existing cell comment records one undo step and preserves its visible state."""
    sheet = doc.getSheets().getByIndex(0)
    assert _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "C3", "text": "Original visible"}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "D4", "text": "Original hidden"}).get("status") == "ok"

    c3 = sheet.getCellByPosition(2, 2)
    d4 = sheet.getCellByPosition(3, 3)
    c3.getAnnotation().setIsVisible(True)
    shape = c3.getAnnotation().getAnnotationShape()
    shape.setSize(Size(9000, 5000))
    shape.setPropertyValue("FillColor", 0x00FF00)
    assert c3.getAnnotation().getIsVisible() is True
    assert d4.getAnnotation().getIsVisible() is False

    um = doc.getUndoManager()
    um.clear()
    res_vis = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "C3", "text": "Updated visible"})
    assert res_vis.get("status") == "ok", res_vis
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    assert c3.getAnnotation().getString() == "Updated visible"
    assert c3.getAnnotation().getIsVisible() is True
    shape_after = c3.getAnnotation().getAnnotationShape()
    assert (shape_after.getSize().Width, shape_after.getSize().Height) == (9000, 5000)
    assert int(shape_after.getPropertyValue("FillColor")) == 0x00FF00

    um.undo()
    assert c3.getAnnotation().getString() == "Original visible"
    assert c3.getAnnotation().getIsVisible() is True

    um.redo()
    assert c3.getAnnotation().getString() == "Updated visible"
    assert c3.getAnnotation().getIsVisible() is True

    um.clear()
    res_hid = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "D4", "text": "Updated hidden"})
    assert res_hid.get("status") == "ok", res_hid
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
    assert d4.getAnnotation().getString() == "Updated hidden"
    assert d4.getAnnotation().getIsVisible() is False

    um.undo()
    assert d4.getAnnotation().getString() == "Original hidden"
    assert d4.getAnnotation().getIsVisible() is False


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_comment_update_undo_after_cell_move_uno(ctx, doc):
    """Undoing a comment update after moving and un-moving the cell restores the original cell."""
    sheet = doc.getSheets().getByIndex(0)
    assert _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "C3", "text": "old"}).get("status") == "ok"
    assert _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "F9", "text": "other comment"}).get("status") == "ok"

    um = doc.getUndoManager()
    um.clear()

    res = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "C3", "text": "new"})
    assert res.get("status") == "ok", res

    sheet.moveRange(
        sheet.getCellByPosition(5, 8).getCellAddress(),
        sheet.getCellByPosition(2, 2).getRangeAddress(),
    )

    um.undo()
    um.undo()
    assert sheet.getCellByPosition(2, 2).getAnnotation().getString() == "old"
    assert sheet.getCellByPosition(5, 8).getAnnotation().getString() == "other comment"

    um.redo()
    assert sheet.getCellByPosition(2, 2).getAnnotation().getString() == "new"
    assert sheet.getCellByPosition(5, 8).getAnnotation().getString() == "other comment"


@native_test
@with_native_doc("calc")
def test_cell_comment_add_on_array_cell_is_refused_uno(ctx, doc):
    """cell_comment_add on a cell of an array formula answers an error and adds no comment."""
    sheet = doc.getSheets().getByIndex(0)
    for r in range(8):
        sheet.getCellByPosition(1, r + 1).setValue(r + 1)
        sheet.getCellByPosition(2, r + 1).setValue((r + 1) * 10)
    sheet.getCellRangeByName("G2:G9").setArrayFormula("=B2:B9+C2:C9")
    doc.calculateAll()
    before_formulas = sheet.getCellRangeByName("G2:G9").getFormulaArray()
    before_data = sheet.getCellRangeByName("G2:G9").getDataArray()

    res = _execute_calc_tool(doc, ctx, "cell_comment_add", {"cell": "G4", "text": "nope"})
    assert res.get("status") == "error", res
    assert "can't hold a comment" in (res.get("message") or ""), res
    assert sheet.getCellByPosition(6, 3).getAnnotation().getString() == ""
    assert sheet.getAnnotations().getCount() == 0
    assert sheet.getCellRangeByName("G2:G9").getFormulaArray() == before_formulas
    assert sheet.getCellRangeByName("G2:G9").getDataArray() == before_data
