# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for Calc cell-comment read helpers (xlsx caption fallback)."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from plugin.calc.comments import ListCellComments, _annotation_text
from plugin.tests.testing_utils import mark_calc


def test_annotation_text_uses_get_string_when_present():
    sheet = MagicMock()
    cell = MagicMock()
    ann = MagicMock()
    ann.getString.return_value = "hello"
    cell.getAnnotation.return_value = ann
    sheet.getCellByPosition.return_value = cell

    got_ann, text = _annotation_text(sheet, 1, 2)

    assert got_ann is ann
    assert text == "hello"
    ann.getAnnotationShape.assert_not_called()


def test_annotation_text_falls_back_to_annotation_shape():
    # After reopening .xlsx, XSheetAnnotation.getString() is empty until the
    # caption is materialised via getAnnotationShape() (GetOrCreateCaption).
    sheet = MagicMock()
    cell = MagicMock()
    ann = MagicMock()
    ann.getString.return_value = ""
    shape = MagicMock()
    shape.getString.return_value = "from shape"
    ann.getAnnotationShape.return_value = shape
    cell.getAnnotation.return_value = ann
    sheet.getCellByPosition.return_value = cell

    got_ann, text = _annotation_text(sheet, 0, 0)

    assert got_ann is ann
    assert text == "from shape"
    ann.getAnnotationShape.assert_called_once()


def _list_one_comment(date_value):
    """Run cell_comment_list against one mocked annotation."""
    ctx = MagicMock()
    doc = mark_calc(MagicMock())
    ctx.doc = doc

    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"

    # cell_comment_list resolves sheet via CalcBridge.sheet_or_active
    def get_sheet_by_name(name):
        return sheet

    sheets = MagicMock()
    sheets.hasByName.return_value = True
    sheets.getByName.side_effect = get_sheet_by_name
    doc.getSheets.return_value = sheets

    controller = MagicMock()
    controller.getActiveSheet.return_value = sheet
    doc.getCurrentController.return_value = controller

    annotations = MagicMock()
    annotations.getCount.return_value = 1

    ann = MagicMock()
    pos = MagicMock()
    pos.Column = 0
    pos.Row = 0
    ann.getPosition.return_value = pos
    ann.getAuthor.return_value = "Author"
    ann.getIsVisible.return_value = False

    annotations.getByIndex.return_value = ann
    sheet.getAnnotations.return_value = annotations

    cell_ann = MagicMock()
    cell_ann.getDate.return_value = date_value
    cell_ann.getString.return_value = "Test comment"

    cell = MagicMock()
    cell.getAnnotation.return_value = cell_ann
    sheet.getCellByPosition.return_value = cell

    res = ListCellComments().execute(ctx, sheet="Sheet1")
    json.dumps(res)
    return res


def test_cell_comment_list_keeps_formatted_date_string():
    # XSheetAnnotation.getDate() is a formatted string, not a DateTime struct.
    # Treating it as a struct dropped every date (attribute access failed).
    res = _list_one_comment("10/24/2023 12:30 PM")

    assert res["status"] == "ok"
    assert res["comments"][0]["date"] == "10/24/2023 12:30 PM"
    assert res["comments"][0]["text"] == "Test comment"


def _doc_with_active_sheet(sheet: MagicMock) -> MagicMock:
    doc = mark_calc(MagicMock())
    doc.isReadonly.return_value = False
    sheet.isProtected.return_value = False
    sheet.getCellByPosition.return_value.getSpreadsheet.return_value = sheet
    doc.NamedRanges.hasByName.return_value = False
    sheet.NamedRanges.hasByName.return_value = False
    sheets = doc.getSheets.return_value
    sheets.hasByName.return_value = True
    sheets.getByName.return_value = sheet
    sheets.getCount.return_value = 0
    doc.getCurrentController.return_value.getActiveSheet.return_value = sheet
    return doc


def test_cell_comment_add_updates_lazy_xlsx_note():
    from plugin.calc.comments import AddCellComment

    ctx = MagicMock()
    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    doc = _doc_with_active_sheet(sheet)
    ctx.doc = doc

    cell = MagicMock()
    cell.getSpreadsheet.return_value = sheet
    cell_ann = MagicMock()
    cell_ann.getString.return_value = ""  # empty getString
    shape = MagicMock()
    shape.getString.return_value = "old note"  # lazy note in shape
    cell_ann.getAnnotationShape.return_value = shape
    cell.getAnnotation.return_value = cell_ann
    sheet.getCellByPosition.return_value = cell

    res = AddCellComment().execute(ctx, cell="A1", text="new text")
    assert res["status"] == "ok"
    cell_ann.setString.assert_called_once_with("new text")
    sheet.getAnnotations.return_value.insertNew.assert_not_called()
    um = doc.getUndoManager.return_value
    um.addUndoAction.assert_called_once()
    action = um.addUndoAction.call_args.args[0]
    action.undo()
    assert cell_ann.setString.call_args.args == ("old note",)
    action.redo()
    assert cell_ann.setString.call_args.args == ("new text",)


def test_cell_comment_add_inserts_new_when_no_note():
    from plugin.calc.comments import AddCellComment

    ctx = MagicMock()
    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    doc = _doc_with_active_sheet(sheet)
    ctx.doc = doc

    cell = MagicMock()
    cell.getSpreadsheet.return_value = sheet
    cell_addr = MagicMock()
    cell.getCellAddress.return_value = cell_addr
    cell_ann = MagicMock()
    cell_ann.getString.return_value = ""
    cell_ann.getAnnotationShape.return_value = None  # no shape either
    cell.getAnnotation.return_value = cell_ann
    sheet.getCellByPosition.return_value = cell

    def _insert_note(_addr, note_text):
        cell_ann.getString.return_value = note_text

    sheet.getAnnotations.return_value.insertNew.side_effect = _insert_note

    res = AddCellComment().execute(ctx, cell="A1", text="fresh text")
    assert res["status"] == "ok"
    sheet.getAnnotations.return_value.insertNew.assert_called_once_with(cell_addr, "fresh text")
    doc.getUndoManager.return_value.addUndoAction.assert_not_called()


def test_cell_comment_add_errors_when_insert_leaves_no_note():
    from plugin.calc.comments import AddCellComment

    ctx = MagicMock()
    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    doc = _doc_with_active_sheet(sheet)
    ctx.doc = doc

    cell = MagicMock()
    cell.getSpreadsheet.return_value = sheet
    cell.getCellAddress.return_value = MagicMock()
    cell_ann = MagicMock()
    cell_ann.getString.return_value = ""
    cell_ann.getAnnotationShape.return_value = None
    cell.getAnnotation.return_value = cell_ann
    sheet.getCellByPosition.return_value = cell

    res = AddCellComment().execute(ctx, cell="G4", text="nope")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "can't hold a comment" in res["message"]


def test_cell_comment_delete_found_and_not_found():
    from plugin.calc.comments import DeleteCellComment

    ctx = MagicMock()
    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    doc = _doc_with_active_sheet(sheet)
    ctx.doc = doc

    ann1 = MagicMock()
    ann1.getPosition.return_value = SimpleNamespace(Column=1, Row=2)
    ann2 = MagicMock()
    ann2.getPosition.return_value = SimpleNamespace(Column=0, Row=0)
    annotations = MagicMock()
    annotations.getCount.return_value = 2
    annotations.getByIndex.side_effect = [ann1, ann2]
    sheet.getAnnotations.return_value = annotations

    # Delete B3 (col=1, row=2)
    res = DeleteCellComment().execute(ctx, cell="B3")
    assert res["status"] == "ok"
    annotations.removeByIndex.assert_called_once_with(0)

    # Delete non-existent note
    annotations.removeByIndex.reset_mock()
    annotations.getByIndex.side_effect = [ann1, ann2]
    res_missing = DeleteCellComment().execute(ctx, cell="C5")
    assert res_missing["status"] == "error"
    assert "No comment found" in res_missing["message"]
    annotations.removeByIndex.assert_not_called()


def test_cell_comment_add_validation_and_resolution():
    from plugin.calc.comments import AddCellComment, DeleteCellComment

    ctx = MagicMock()
    doc = mark_calc(MagicMock())
    doc.isReadonly.return_value = False
    ctx.doc = doc

    sheet1 = MagicMock()
    sheet1.getName.return_value = "Sheet1"
    sheet1.isProtected.return_value = False
    data_sheet = MagicMock()
    data_sheet.getName.return_value = "Data Sheet"
    data_sheet.isProtected.return_value = False

    def get_sheet(name):
        if name == "Sheet1":
            return sheet1
        if name == "Data Sheet":
            return data_sheet
        return None

    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n in ("Sheet1", "Data Sheet")
    sheets.getByName.side_effect = get_sheet
    sheets.getElementNames.return_value = ("Sheet1", "Data Sheet")
    sheets.getCount.return_value = 0
    doc.NamedRanges.hasByName.return_value = False
    sheet1.NamedRanges.hasByName.return_value = False
    data_sheet.NamedRanges.hasByName.return_value = False
    doc.getSheets.return_value = sheets
    doc.getCurrentController.return_value.getActiveSheet.return_value = sheet1

    # Empty cell / text
    assert AddCellComment().execute(ctx, cell="", text="hi")["status"] == "error"
    assert AddCellComment().execute(ctx, cell="A1", text="")["status"] == "error"

    # Sheet qualified Sheet1.A10
    cell = MagicMock()
    cell.getSpreadsheet.return_value = sheet1
    cell.getAnnotation.return_value.getString.return_value = "exists"
    sheet1.getCellByPosition.return_value = cell
    res1 = AddCellComment().execute(ctx, cell="Sheet1.A10", text="note")
    assert res1["status"] == "ok"
    assert res1["sheet"] == "Sheet1"

    # 'Data Sheet'!B2
    data_cell = MagicMock()
    data_cell.getSpreadsheet.return_value = data_sheet
    data_cell.getAnnotation.return_value.getString.return_value = "exists"
    data_sheet.getCellByPosition.return_value = data_cell
    res2 = AddCellComment().execute(ctx, cell="'Data Sheet'!B2", text="note")
    assert res2["status"] == "ok"
    assert res2["sheet"] == "Data Sheet"

    # Prefix/sheet disagreement
    res_disagree = AddCellComment().execute(ctx, cell="Sheet1.A1", sheet="Data Sheet", text="note")
    assert res_disagree["status"] == "error"

    # Missing sheet
    res_missing = AddCellComment().execute_safe(ctx, cell="NoSheet.A1", text="note")
    assert res_missing["status"] == "error"
    assert res_missing["code"] == "UNO_OBJECT_ERROR"
    assert "Sheet1, Data Sheet" in res_missing["message"]
    assert "sheet_list" in res_missing["details"]["hint"]

    res_del_missing = DeleteCellComment().execute_safe(ctx, cell="NoSheet.A1")
    assert res_del_missing["status"] == "error"
    assert res_del_missing["code"] == "UNO_OBJECT_ERROR"
    assert "Sheet1, Data Sheet" in res_del_missing["message"]
    assert "sheet_list" in res_del_missing["details"]["hint"]


def test_cell_comment_list_sorted_by_row_col():
    ctx = MagicMock()
    doc = mark_calc(MagicMock())
    ctx.doc = doc

    sheet = MagicMock()
    sheet.getName.return_value = "Sheet1"
    doc.getSheets.return_value.hasByName.return_value = True
    doc.getSheets.return_value.getByName.return_value = sheet
    doc.getCurrentController.return_value.getActiveSheet.return_value = sheet

    ann_b2 = MagicMock()
    ann_b2.getPosition.return_value = SimpleNamespace(Column=1, Row=1)
    ann_a1 = MagicMock()
    ann_a1.getPosition.return_value = SimpleNamespace(Column=0, Row=0)
    ann_c1 = MagicMock()
    ann_c1.getPosition.return_value = SimpleNamespace(Column=2, Row=0)

    annotations = MagicMock()
    annotations.getCount.return_value = 3
    annotations.getByIndex.side_effect = [ann_b2, ann_a1, ann_c1]
    sheet.getAnnotations.return_value = annotations

    cell_mock = MagicMock()
    cell_mock.getAnnotation.return_value.getString.return_value = "txt"
    cell_mock.getAnnotation.return_value.getDate.return_value = "2024-01-01"
    sheet.getCellByPosition.return_value = cell_mock

    res = ListCellComments().execute(ctx, sheet="Sheet1")
    cells = [c["cell"] for c in res["comments"]]
    # A1 (0, 0), C1 (2, 0), B2 (1, 1)
    assert cells == ["A1", "C1", "B2"]


def test_cell_comment_add_bad_address_is_invalid_param():
    from unittest.mock import patch

    from plugin.app import get_tools

    ctx = SimpleNamespace(doc=MagicMock())
    bridge = MagicMock()
    bridge.resolve_cell.side_effect = ValueError("Invalid cell address")
    with (
        patch("plugin.calc.comments.CalcBridge", return_value=bridge),
        patch("plugin.calc.comments._annotation_text") as mock_ann,
    ):
        res = get_tools().get("cell_comment_add").execute_safe(ctx, cell="not an address", text="hi")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    mock_ann.assert_not_called()


def test_cell_comment_delete_not_found_code():
    from plugin.app import get_tools

    sheet = MagicMock()
    sheet.getAnnotations.return_value.getCount.return_value = 0
    ctx = SimpleNamespace(doc=_doc_with_active_sheet(sheet))

    res = get_tools().get("cell_comment_delete").execute_safe(ctx, cell="B3")
    assert res["status"] == "error"
    assert res["code"] == "COMMENT_NOT_FOUND"


def test_cell_comment_protected_sheet_returns_cells_protected():
    from plugin.app import get_tools

    sheet = MagicMock()
    sheet.getName.return_value = "Protected"
    doc = _doc_with_active_sheet(sheet)
    sheet.isProtected.return_value = True
    cell = sheet.getCellByPosition.return_value
    group = MagicMock()
    group.getPropertyValue.return_value = SimpleNamespace(IsLocked=True, IsHidden=False)
    cell.getUniqueCellFormatRanges.return_value.getCount.return_value = 1
    cell.getUniqueCellFormatRanges.return_value.getByIndex.return_value = group
    ctx = SimpleNamespace(doc=doc)

    res_add = get_tools().get("cell_comment_add").execute_safe(ctx, cell="A1", text="note")
    assert res_add["status"] == "error"
    assert res_add["code"] == "CELLS_PROTECTED"
    sheet.getAnnotations.return_value.insertNew.assert_not_called()

    res_del = get_tools().get("cell_comment_delete").execute_safe(ctx, cell="A1")
    assert res_del["status"] == "error"
    assert res_del["code"] == "CELLS_PROTECTED"
    sheet.getAnnotations.return_value.removeByIndex.assert_not_called()
