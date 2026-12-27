# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Draw/Impress TableShape operations."""

from __future__ import annotations

import gc
import inspect
import json
import os
import tempfile
import types
from typing import Any

import uno
from com.sun.star.beans import PropertyValue

from plugin.draw.tables import insert_draw_table, iter_table_shapes
from plugin.framework.blocking_wait import automatic_gc_suspended
from plugin.framework.tool import ToolContext
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    close_draw_family_doc,
    settle_after_draw_family_close,
    with_native_doc,
)
from tests.draw.draw_tool_helpers import exec_tool_json, settled_shape


@native_test
@with_native_doc("draw")
def test_draw_table_insert_and_read(ctx: Any, doc: Any) -> None:
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["A", "B"], ["C", "D"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "ok", res
    assert res.get("cells_written") == 4, res

    res_list = json.loads(exec_tool_json(doc, ctx, "table_list", {}, doc_type="draw"))
    assert res_list.get("status") == "ok", res_list
    tables = res_list.get("tables", [])
    assert len(tables) == 1, res_list
    assert tables[0].get("rows") == 2
    assert tables[0].get("cols") == 2

    res_cells = json.loads(exec_tool_json(doc, ctx, "table_get_cells", {}, doc_type="draw"))
    assert res_cells.get("status") == "ok", res_cells
    assert res_cells.get("matrix") == [["A", "B"], ["C", "D"]]


@native_test
@with_native_doc("draw")
def test_draw_table_cell_get_string_available(ctx: Any, doc: Any) -> None:
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["A", "B"], ["C", "D"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "ok", res

    shapes = iter_table_shapes(doc)
    assert len(shapes) > 0, "No table shape found"
    entry = shapes[0]
    cell = entry["model"].getCellByPosition(0, 0)
    assert callable(getattr(cell, "getString", None))
    assert cell.getString() == "A"


@native_test
@with_native_doc("draw")
def test_draw_table_rejects_oversized_data(ctx: Any, doc: Any) -> None:
    page = doc.getCurrentController().getCurrentPage()
    if page is None:
        page = doc.getDrawPages().getByIndex(0)
    shape_count_before = page.getCount()
    undo_mgr = doc.getUndoManager()
    undo_count_before = len(undo_mgr.getAllUndoActionTitles())

    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 1, "columns": 1, "data": [["A", "B"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "error", res
    assert "data row 0 has 2 columns" in res.get("message", "")
    assert page.getCount() == shape_count_before
    assert len(undo_mgr.getAllUndoActionTitles()) == undo_count_before


@native_test
@with_native_doc("draw")
def test_draw_table_grows_to_20x10(ctx: Any, doc: Any) -> None:
    page = doc.getDrawPages().getByIndex(0)
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 20, "columns": 10, "data": [["corner"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "ok", res
    # Hold one TableShape wrapper across table_list and table_get_cells so repeated
    # page.getByIndex lookups reuse it instead of racing async ~SvxShape releases.
    table = settled_shape(page, res["index"])
    assert table.Name == res.get("name", ""), res

    res_list = json.loads(exec_tool_json(doc, ctx, "table_list", {}, doc_type="draw"))
    assert res_list.get("status") == "ok", res_list
    tables = res_list.get("tables", [])
    assert len(tables) == 1, res_list
    assert tables[0].get("rows") == 20
    assert tables[0].get("cols") == 10

    res_cells = json.loads(exec_tool_json(doc, ctx, "table_get_cells", {}, doc_type="draw"))
    assert res_cells.get("status") == "ok", res_cells
    matrix = res_cells.get("matrix", [])
    assert len(matrix) == 20
    assert all(len(row) == 10 for row in matrix)
    assert matrix[0][0] == "corner"


@native_test
@with_native_doc("impress")
def test_impress_table_insert_shares_size_evenly(ctx: Any, doc: Any) -> None:
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 6, "columns": 5, "x": 1400, "y": 4000, "width": 25200, "height": 8500},
            doc_type="impress",
        )
    )
    assert res.get("status") == "ok", res
    table = settled_shape(doc.getDrawPages().getByIndex(0), res["index"])
    columns = table.Model.getColumns()
    rows = table.Model.getRows()
    widths = [columns.getByIndex(i).Width for i in range(columns.getCount())]
    heights = [rows.getByIndex(i).Height for i in range(rows.getCount())]

    # LibreOffice gives the integer-division remainder to the last column or row.
    assert len(widths) == 5 and max(widths) - min(widths) < 5, widths
    assert len(heights) == 6 and max(heights) - min(heights) < 6, heights
    assert sum(widths) == 25200, widths
    assert sum(heights) == 8500, heights
    assert table.getSize().Width == 25200, table.getSize()


@native_test
@with_native_doc("draw")
def test_draw_table_structure_row_column_and_delete(ctx: Any, doc: Any) -> None:
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["A", "B"], ["C", "D"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "ok", res

    res_row = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "insert", "axis": "row", "index": 0},
            doc_type="draw",
        )
    )
    assert res_row.get("status") == "ok", res_row
    assert res_row.get("rows") == 3
    assert res_row.get("cols") == 2

    res_col = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "insert", "axis": "column", "index": 0},
            doc_type="draw",
        )
    )
    assert res_col.get("status") == "ok", res_col
    assert res_col.get("rows") == 3
    assert res_col.get("cols") == 3

    res_del_col = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "delete", "axis": "column", "index": 0},
            doc_type="draw",
        )
    )
    assert res_del_col.get("status") == "ok", res_del_col
    assert res_del_col.get("rows") == 3
    assert res_del_col.get("cols") == 2

    res_del_row = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "delete", "axis": "row", "index": 0},
            doc_type="draw",
        )
    )
    assert res_del_row.get("status") == "ok", res_del_row
    assert res_del_row.get("rows") == 2
    assert res_del_row.get("cols") == 2

    res_del = json.loads(exec_tool_json(doc, ctx, "table_delete", {}, doc_type="draw"))
    assert res_del.get("status") == "ok", res_del

    res_list = json.loads(exec_tool_json(doc, ctx, "table_list", {}, doc_type="draw"))
    assert res_list.get("status") == "ok", res_list
    assert res_list.get("tables") == []


@native_test
@with_native_doc("draw")
def test_draw_table_insert_is_one_undo_step(ctx: Any, doc: Any) -> None:
    undo_mgr = doc.getUndoManager()
    titles_before = list(undo_mgr.getAllUndoActionTitles())

    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["A", "B"], ["C", "D"]]},
            doc_type="draw",
        )
    )
    assert res.get("status") == "ok", res

    titles_after = list(undo_mgr.getAllUndoActionTitles())
    assert len(titles_after) == len(titles_before) + 1, (titles_before, titles_after)

    newest = titles_after[0]
    label = getattr(newest, "Title", newest)
    assert "WriterAgent: Insert table" in str(label), titles_after

    undo_mgr.undo()
    assert iter_table_shapes(doc) == []

    undo_mgr.redo()
    tables = iter_table_shapes(doc)
    assert len(tables) == 1
    assert tables[0]["shape"].getSize().Width == 20000
    res_cells = json.loads(exec_tool_json(doc, ctx, "table_get_cells", {}, doc_type="draw"))
    assert res_cells.get("status") == "ok", res_cells
    assert res_cells.get("matrix") == [["A", "B"], ["C", "D"]]


@native_test
@with_native_doc("draw")
def test_draw_table_insert_names_shape(ctx: Any, doc: Any) -> None:
    page = doc.getDrawPages().getByIndex(0)
    res1 = json.loads(exec_tool_json(doc, ctx, "table_insert", {"rows": 2, "columns": 2}, doc_type="draw"))
    assert res1.get("status") == "ok", f"insert first table: {res1!r}"
    # Keep table1 alive across the second insert (ensure_shape_name scans the page).
    table1 = settled_shape(page, res1["index"])
    res2 = json.loads(exec_tool_json(doc, ctx, "table_insert", {"rows": 2, "columns": 2}, doc_type="draw"))
    assert res2.get("status") == "ok", f"insert second table: {res2!r}"
    table2 = settled_shape(page, res2["index"])
    name1 = res1.get("name", "")
    name2 = res2.get("name", "")
    assert name1 and name2 and name1 != name2, f"table names: res1={res1!r} res2={res2!r}"
    assert table1.Name == name1, f"table1 name mismatch: actual={table1.Name!r} expected={name1!r}"
    assert table2.Name == name2, f"table2 name mismatch: actual={table2.Name!r} expected={name2!r}"


@native_test
@with_native_doc("draw")
def test_draw_table_insert_frees_its_frame_without_gc(ctx: Any, doc: Any) -> None:
    tctx = ToolContext(doc, ctx, "draw", {}, "test")
    with automatic_gc_suspended():
        res = insert_draw_table(tctx, rows=1, columns=1)
        cur = inspect.currentframe()
        leaked = [
            r.f_code.co_name
            for r in gc.get_referrers(tctx)
            if isinstance(r, types.FrameType) and r is not cur
        ]
    assert res.get("status") == "ok", res
    assert leaked == [], leaked


@native_test
@with_native_doc("draw")
def test_draw_table_insert_redo_preserves_z_order(ctx: Any, doc: Any) -> None:
    page = doc.getDrawPages().getByIndex(0)
    um = doc.getUndoManager()
    um.clear()

    tbl = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["A", "B"], ["C", "D"]]},
            doc_type="draw",
        )
    )
    assert tbl.get("status") == "ok", tbl

    ellipse = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "shape_upsert_many",
            {
                "shapes": [
                    {
                        "action": "create",
                        "shape_type": "ellipse",
                        "name": "TopEllipse",
                        "x": 1500,
                        "y": 1500,
                        "width": 4000,
                        "height": 3000,
                    }
                ]
            },
            doc_type="draw",
        )
    )
    assert ellipse.get("status") == "ok", ellipse

    table_name = tbl["name"]
    before_names = [settled_shape(page, i).Name for i in range(page.getCount())]
    assert before_names.index(table_name) < before_names.index("TopEllipse"), before_names

    while um.isUndoPossible():
        um.undo()
    while um.isRedoPossible():
        um.redo()

    after_names = [settled_shape(page, i).Name for i in range(page.getCount())]
    assert after_names.index(table_name) < after_names.index("TopEllipse"), after_names


def _assert_table_structure_matches_saved_size(ctx: Any, doc: Any, doc_type: str, formats: tuple[tuple[str, str], ...]) -> None:
    res = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 3, "columns": 3, "width": 15000, "height": 9000},
            doc_type=doc_type,
        )
    )
    assert res.get("status") == "ok", res
    page = doc.getDrawPages().getByIndex(0)
    tbl = settled_shape(page, res["index"])

    for args, check_desc in (
        ({"action": "insert", "axis": "row", "index": 1}, "insert row"),
        ({"action": "insert", "axis": "column", "index": 0}, "insert col 0"),
        ({"action": "delete", "axis": "column", "index": 2}, "delete col"),
    ):
        before = tbl.getSize()
        out = json.loads(exec_tool_json(doc, ctx, "table_manage_structure", args, doc_type=doc_type))
        assert out.get("status") == "ok", (check_desc, out)
        live = tbl.getSize()
        before_ext, live_ext = (
            (before.Height, live.Height) if args["axis"] == "row" else (before.Width, live.Width)
        )
        if args["action"] == "insert":
            assert live_ext > before_ext, (check_desc, before, live)
        else:
            assert live_ext < before_ext, (check_desc, before, live)

        with tempfile.TemporaryDirectory() as tmpdir:
            desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            for ext, filter_name in formats:
                path = os.path.join(tmpdir, f"tbl{ext}")
                url = uno.systemPathToFileUrl(path)
                doc.storeToURL(url, (PropertyValue(Name="FilterName", Value=filter_name),))
                reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),))
                try:
                    rpage = reloaded.getDrawPages().getByIndex(0)
                    rshapes = [rpage.getByIndex(i) for i in range(rpage.getCount())]
                    rtbl = next(s for s in rshapes if "TableShape" in s.getShapeType())
                    rsize = rtbl.getSize()
                    assert abs(live.Width - rsize.Width) <= 2 and abs(live.Height - rsize.Height) <= 2, (
                        doc_type,
                        check_desc,
                        ext,
                        (live.Width, live.Height),
                        (rsize.Width, rsize.Height),
                    )
                finally:
                    close_draw_family_doc(reloaded)
                    settle_after_draw_family_close()


@native_test(nightly=True)
@with_native_doc("impress", reuse=False)
def test_impress_table_structure_updates_live_shape_size_uno(ctx: Any, doc: Any) -> None:
    _assert_table_structure_matches_saved_size(
        ctx, doc, "impress", ((".odp", "impress8"), (".pptx", "Impress MS PowerPoint 2007 XML"))
    )
    default_tbl = json.loads(exec_tool_json(doc, ctx, "table_insert", {"rows": 3, "columns": 3}, doc_type="impress"))
    assert default_tbl.get("status") == "ok", default_tbl
    page = doc.getDrawPages().getByIndex(0)
    tbl = settled_shape(page, default_tbl["index"])
    appended = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "insert", "axis": "column", "index": 3, "name": default_tbl["name"]},
            doc_type="impress",
        )
    )
    assert appended.get("status") == "ok", appended
    right = tbl.getPosition().X + tbl.getSize().Width
    assert right <= page.Width, (right, page.Width)
    appended_row = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_manage_structure",
            {"action": "insert", "axis": "row", "index": 3, "name": default_tbl["name"]},
            doc_type="impress",
        )
    )
    assert appended_row.get("status") == "ok", appended_row
    bottom = tbl.getPosition().Y + tbl.getSize().Height
    assert bottom <= page.Height, (bottom, page.Height)


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_table_structure_updates_live_shape_size_uno(ctx: Any, doc: Any) -> None:
    _assert_table_structure_matches_saved_size(ctx, doc, "draw", ((".odg", "draw8"),))


@native_test
@with_native_doc("impress", reuse=False)
def test_table_set_cell_undo_redo_uno(ctx: Any, doc: Any) -> None:
    """table_set_cell on a slide table records one undo step, round-trips undo/redo, and skips no-ops."""
    tbl = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_insert",
            {"rows": 2, "columns": 2, "data": [["Old A1", "B1"], ["A2", "B2"]]},
            doc_type="impress",
        )
    )
    assert tbl.get("status") == "ok", tbl
    um = doc.getUndoManager()
    um.clear()

    edited = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_set_cell",
            {"name": tbl["name"], "cell": "A1", "text": "New A1"},
            doc_type="impress",
        )
    )
    assert edited.get("status") == "ok", edited
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles

    # No-op edit leaves no extra undo step.
    noop = json.loads(
        exec_tool_json(
            doc,
            ctx,
            "table_set_cell",
            {"name": tbl["name"], "cell": "A1", "text": "New A1"},
            doc_type="impress",
        )
    )
    assert noop.get("status") == "ok", noop
    assert tuple(um.getAllUndoActionTitles() or ()) == titles

    um.undo()
    read_back = json.loads(exec_tool_json(doc, ctx, "table_get_cells", {"name": tbl["name"]}, doc_type="impress"))
    assert read_back.get("status") == "ok" and read_back["matrix"][0][0] == "Old A1", read_back

    um.redo()
    read_redo = json.loads(exec_tool_json(doc, ctx, "table_get_cells", {"name": tbl["name"]}, doc_type="impress"))
    assert read_redo.get("status") == "ok" and read_redo["matrix"][0][0] == "New A1", read_redo
