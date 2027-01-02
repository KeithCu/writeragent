# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live check: shape_group builds ShapeCollection via the service manager."""

import os
import re
import shutil
import tempfile
from unittest.mock import patch
import zipfile

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue
from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER, AT_PARAGRAPH

from plugin.doc.compound_undo import UndoLock, undo_titles
from plugin.doc.text_helpers import iter_elements, iter_portions
from plugin.doc.undo import Undo
from plugin.draw import shapes as shapes_module
from plugin.draw.bridge import DrawBridge
from plugin.draw.pages import AddSlide
from plugin.draw.tables import insert_draw_table
from plugin.draw.shapes import (
    AlignShapes,
    ConnectShapes,
    CreateDiagram,
    DeleteShape,
    DeleteShapesMany,
    DistributeShapes,
    GetDrawSummary,
    GroupShapes,
    PageGetInfo,
    ShapeCount,
    UngroupShape,
    UpsertShape,
    UpsertShapesMany,
)
from plugin.draw.tree import GetDrawTree, custom_shape_geometry, find_shape_on_page, shape_bbox, shape_geometry
from plugin.framework.scratch_writer import close_scratch_document
from plugin.framework.tool import ToolContext
from plugin.writer.match_location import WriterHeaderFooterLookup
from plugin.testing_runner import native_test
from tests.draw.draw_tool_helpers import settle_urp, settled_shape, settled_shapes, settled_text
from tests.testing_utils import TestingFactory, close_draw_family_doc, logo_32_path, png_bytes, settle_after_draw_family_close, with_native_doc


def _group_two_rectangles(ctx, doc, doc_type):
    """Create two page shapes and group them. Returns the tool result and page."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    start = page.getCount()
    upsert = UpsertShape()
    created_shapes = []
    for x in (1000, 5000):
        created = upsert.execute(
            tctx,
            action="create",
            shape_type="rectangle",
            page=0,
            x=x,
            y=1000,
            width=2000,
            height=1500,
            fill_color="red",
        )
        assert created.get("status") == "ok", f"{doc_type} create rectangle x={x}: {created!r}"
        created_shapes.append(settled_shape(page, created["index"]))
    result = GroupShapes().execute(tctx, indices=[start, start + 1], page=0)
    assert result.get("status") == "ok", f"{doc_type} group [{start}, {start + 1}]: {result!r}"
    assert "unknown service" not in str(result.get("message", "")), f"{doc_type} group message: {result!r}"
    count_after = page.getCount()
    assert count_after == start + 1, f"{doc_type} page count after group: got={count_after} expected={start + 1}"
    grouped = settled_shape(page, start)
    shape_type = grouped.getShapeType()
    assert "Group" in shape_type, f"{doc_type} grouped shape_type={shape_type!r}"
    assert result.get("name") == grouped.Name != "", f"{doc_type} group name: result={result.get('name')!r} shape={grouped.Name!r}"
    return page, start, grouped


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group(ctx, doc):
    """Writer document factory cannot create ShapeCollection; grouping still works."""
    page, start, grouped = _group_two_rectangles(ctx, doc, "writer")
    # Confirms the result is a real group, not a leftover shape.
    page.ungroup(grouped)
    assert page.getCount() == start + 2


@native_test
@with_native_doc("draw")
def test_draw_shape_group(ctx, doc):
    page, start, grouped = _group_two_rectangles(ctx, doc, "draw")
    page.ungroup(grouped)
    assert page.getCount() == start + 2


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_shape_group(ctx, doc):
    """Calc document factory returns None for ShapeCollection."""
    page, start, grouped = _group_two_rectangles(ctx, doc, "calc")
    page.ungroup(grouped)
    assert page.getCount() == start + 2


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_shapes_target_active_sheet(ctx, doc):
    doc.getSheets().insertNewByName("Sheet2", 1)
    controller = doc.getCurrentController()
    sheet2 = doc.getSheets().getByIndex(1)
    controller.setActiveSheet(sheet2)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="calc", services=None, caller="test")
    result = UpsertShape().execute(tctx, action="create", shape_type="rectangle", x=100, y=100, width=5000, height=5000)

    assert result["status"] == "ok"
    assert sheet2.getDrawPage().getCount() == 1
    assert doc.getSheets().getByIndex(0).getDrawPage().getCount() == 0
    assert result["page"] == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_octagon_geometry_after_add(ctx, doc):
    """Writer reapplies CustomShapeGeometry after add so the geometry has Type plus Path or ViewBox."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="octagon",
        page=0,
        x=1000,
        y=1000,
        width=4000,
        height=4000,
    )
    assert created.get("status") == "ok", f"create writer octagon: {created!r}"
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = settled_shape(page, page.getCount() - 1)
    geom = shape.getPropertyValue("CustomShapeGeometry")
    names = {str(prop.Name) for prop in geom}
    assert "Type" in names, f"writer octagon geometry missing Type: names={names!r}"
    assert "Path" in names or "ViewBox" in names, f"writer octagon geometry missing Path/ViewBox: names={names!r}"


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_octagon_geometry_after_add(ctx, doc):
    """Draw reapplies CustomShapeGeometry after add so ViewBox and Path expand and shapes paint."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    # Keep each settled wrapper alive across subsequent creates and GetDrawTree.
    shapes = []
    for idx, shape_type in enumerate(("octagon", "round-rectangle", "trapezoid")):
        created = UpsertShape().execute(
            tctx,
            action="create",
            shape_type=shape_type,
            page=0,
            x=1000 + idx * 5000,
            y=1000,
            width=4000,
            height=4000,
            fill_color="#FF0000",
        )
        assert created.get("status") == "ok", f"create draw {shape_type}: {created!r}"
        shape = settled_shape(page, page.getCount() - 1)
        shapes.append(shape)
        geom = {str(prop.Name): prop.Value for prop in shape.getPropertyValue("CustomShapeGeometry")}
        assert geom.get("Type") == shape_type, f"draw {shape_type} geometry Type: geom={geom!r}"
        assert geom.get("ViewBox") is not None, f"draw {shape_type} missing ViewBox: geom={geom!r}"
        assert geom.get("Path"), f"draw {shape_type} missing Path: geom={geom!r}"
        fill_style = getattr(shape.getPropertyValue("FillStyle"), "value", None)
        assert fill_style == "SOLID", f"draw {shape_type} FillStyle={fill_style!r}"

    tree = GetDrawTree().execute(tctx, page=0)["tree"]
    assert len(tree) == 3, f"draw custom shape tree length: {tree!r}"
    for node in tree:
        assert node["style"]["FillStyle"] == "SOLID", f"tree FillStyle: {node!r}"
        assert "LineStyle" in node["style"], f"tree LineStyle missing: {node!r}"
        assert "custom_geometry_empty" not in node, f"tree custom_geometry_empty: {node!r}"


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_octagon_geometry_after_add(ctx, doc):
    """Impress reapplies CustomShapeGeometry after add so ViewBox and Path expand and shapes paint."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="octagon",
        page=0,
        x=1000,
        y=1000,
        width=4000,
        height=4000,
        fill_color="#FF0000",
    )
    assert created.get("status") == "ok", f"create impress octagon: {created!r}"
    shape = settled_shape(page, page.getCount() - 1)
    geom = {str(prop.Name): prop.Value for prop in shape.getPropertyValue("CustomShapeGeometry")}
    assert geom.get("Type") == "octagon", f"impress octagon geometry Type: geom={geom!r}"
    assert geom.get("ViewBox") is not None, f"impress octagon missing ViewBox: geom={geom!r}"
    assert geom.get("Path"), f"impress octagon missing Path: geom={geom!r}"
    fill_style = getattr(shape.getPropertyValue("FillStyle"), "value", None)
    assert fill_style == "SOLID", f"impress octagon FillStyle={fill_style!r}"


@native_test
@with_native_doc("draw")
def test_shape_upsert_axis_aligned_line(ctx, doc):
    """Horizontal and vertical lines have a zero side. Rectangles do not."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    horizontal = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=500,
        y=500,
        width=4000,
        height=0,
    )
    assert horizontal.get("status") == "ok", f"create horizontal line: {horizontal!r}"
    # Settle each newly created line and keep both wrappers alive through the test so an
    # async URP ~SvxShape release cannot detach a freshly fetched wrapper.
    h_shape = settled_shape(page, horizontal["index"])
    h_size = h_shape.getSize()
    assert h_size.Width == 4000, f"create horizontal line: size=({h_size.Width}, {h_size.Height})"
    assert h_size.Height == 0, f"create horizontal line: size=({h_size.Width}, {h_size.Height})"
    h_type = h_shape.getShapeType()
    assert "LineShape" in h_type, f"create horizontal line: shape_type={h_type!r}"

    vertical = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=800,
        y=800,
        width=0,
        height=2500,
    )
    assert vertical.get("status") == "ok", f"create vertical line: {vertical!r}"
    v_shape = settled_shape(page, vertical["index"])
    v_size = v_shape.getSize()
    assert v_size.Width == 0, f"create vertical line: size=({v_size.Width}, {v_size.Height})"
    assert v_size.Height == 2500, f"create vertical line: size=({v_size.Width}, {v_size.Height})"

    rejected = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=100,
        y=100,
        width=4000,
        height=0,
    )
    assert rejected.get("status") == "error", rejected


@native_test
@with_native_doc("impress")
def test_impress_shape_off_slide_warning(ctx, doc):
    """Off-slide positions (x=30000 on a ~28000 slide) return ok with a warning."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    upsert = UpsertShape()

    # Off-slide position x=30000 on standard ~28000-wide slide
    res_off = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=30000,
        y=1000,
        width=2000,
        height=1500,
    )
    assert res_off.get("status") == "ok", res_off
    assert "warnings" in res_off, res_off
    assert "Shape is outside the page bounds." in res_off["warnings"]

    # Normal position within slide boundaries has no warning
    res_in = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=1000,
        width=2000,
        height=1500,
    )
    assert res_in.get("status") == "ok", res_in
    assert "warnings" not in res_in, res_in


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_nested_group_shapes_summary_edit_delete(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    group_tool = GroupShapes()
    delete_tool = DeleteShape()
    summary_tool = GetDrawSummary()

    # Create four text shapes
    for y, text in ((1000, "text1"), (3000, "text2"), (5000, "text3"), (7000, "text4")):
        res = upsert.execute(
            tctx,
            action="create",
            shape_type="text",
            page=0,
            x=1000,
            y=y,
            width=2000,
            height=1000,
            text=text,
        )
        assert res.get("status") == "ok", res

    # Find rows by text to find the indices of the first two shapes
    summary = summary_tool.execute(tctx, page=0)
    assert summary.get("status") == "ok", summary
    text_to_idx = {s.get("text"): s["index"] for s in summary["shapes"]}
    assert "text1" in text_to_idx and "text2" in text_to_idx

    # Group the first two
    res_grp1 = group_tool.execute(tctx, indices=[text_to_idx["text1"], text_to_idx["text2"]], page=0)
    assert res_grp1.get("status") == "ok", res_grp1

    # Find the group and text3 to group them
    summary2 = summary_tool.execute(tctx, page=0)
    assert summary2.get("status") == "ok", summary2

    grp1_idx = None
    text3_idx = None
    for s in summary2["shapes"]:
        if isinstance(s["index"], int):
            if "GroupShape" in s["type"]:
                grp1_idx = s["index"]
            elif s.get("text") == "text3":
                text3_idx = s["index"]

    assert grp1_idx is not None and text3_idx is not None

    # Group that group with the third
    res_grp2 = group_tool.execute(tctx, indices=[grp1_idx, text3_idx], page=0)
    assert res_grp2.get("status") == "ok", res_grp2

    # Summary contains a two-dot path and a one-dot path
    summary3 = summary_tool.execute(tctx, page=0)
    assert summary3.get("status") == "ok", summary3

    indices = [s["index"] for s in summary3["shapes"]]
    one_dot_paths = [idx for idx in indices if isinstance(idx, str) and idx.count(".") == 1]
    two_dot_paths = [idx for idx in indices if isinstance(idx, str) and idx.count(".") == 2]
    assert len(one_dot_paths) >= 1
    assert len(two_dot_paths) >= 1

    top_summary = summary_tool.execute(tctx, page=0, top_level_only=True)
    assert top_summary.get("status") == "ok", top_summary
    top_indices = [s["index"] for s in top_summary["shapes"]]
    assert all(isinstance(idx, int) for idx in top_indices), top_indices
    assert len(top_indices) < len(indices)

    # Pick a two-dot path (the trailing child so deleting it removes that address from the summary)
    target_path = two_dot_paths[-1]

    # Settle after summary3 and hold the outer group, parent group, and child wrappers across
    # edit and delete so SdrObject::getUnoShape reuses them.
    _outer_group = settled_shape(page, int(target_path.split(".")[0]))
    _addr, child_shape, parent_group, find_err = find_shape_on_page(page, index=target_path)
    assert find_err is None, f"find {target_path!r}: {find_err!r}"
    assert child_shape is not None, f"find {target_path!r}: child_shape is None"
    assert parent_group is not None, f"find {target_path!r}: parent_group is None"

    # shape_upsert edit of the two-dot path with text="stripe" returns that path,
    # and the UNO child's getString() is "stripe"
    edit_res = upsert.execute(tctx, action="edit", index=target_path, text="stripe", page=0)
    assert edit_res.get("status") == "ok", f"edit {target_path!r}: {edit_res!r}"
    assert edit_res.get("index") == target_path, f"edit {target_path!r}: index={edit_res.get('index')!r}"
    assert child_shape.getString() == "stripe", f"post-edit {target_path!r}: text={child_shape.getString()!r}"

    # shape_delete of that path leaves page.getCount() unchanged, drops the inner
    # group's count by 1, and the next summary no longer contains that address.
    page_count_before = page.getCount()
    inner_count_before = parent_group.getCount()

    del_res = delete_tool.execute(tctx, index=target_path, page=0)
    assert del_res.get("status") == "ok", f"delete {target_path!r}: {del_res!r}"
    assert page.getCount() == page_count_before, f"after delete {target_path!r}: page count={page.getCount()}"
    assert parent_group.getCount() == inner_count_before - 1, (
        f"after delete {target_path!r}: inner count={parent_group.getCount()} expected={inner_count_before - 1}"
    )

    summary4 = summary_tool.execute(tctx, page=0)
    summary4_indices = [s["index"] for s in summary4["shapes"]]
    assert target_path not in summary4_indices


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_align_two_rectangles(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = doc.getDrawPages().getByIndex(0)
    start = page.getCount()
    upsert = UpsertShape()
    for x in (1000, 6000):
        out = upsert.execute(
            tctx,
            action="create",
            shape_type="rectangle",
            page=0,
            x=x,
            y=1000,
            width=2000,
            height=1500,
        )
        assert out.get("status") == "ok", out
    aligned = AlignShapes().execute(tctx, indices=[start, start + 1], alignment="left", page=0)
    assert aligned.get("status") == "ok", aligned


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_shape_diagram_one_node(ctx, doc):
    from plugin.draw.shapes import CreateDiagram

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="calc", services=None, caller="test")
    out = CreateDiagram().execute(
        tctx,
        page=0,
        layout="horizontal_flow",
        nodes=[{"id": "a", "text": "Only"}],
    )
    assert out.get("status") == "ok", out


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_shape_upsert_names_new_shapes(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    first = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, x=1000, y=1000, width=2000, height=1500)
    assert first.get("status") == "ok", f"create first rectangle: {first!r}"
    # Keep settled wrappers alive across subsequent creates and edits so SdrObject::getUnoShape reuses them.
    first_shape = settled_shape(page, first["index"])

    second = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, x=4000, y=1000, width=2000, height=1500)
    assert second.get("status") == "ok", f"create second rectangle: {second!r}"
    second_shape = settled_shape(page, second["index"])

    assert first["name"] and second["name"], f"created names: first={first!r} second={second!r}"
    assert first["name"] != second["name"], f"created names collide: first={first['name']!r} second={second['name']!r}"
    assert first["name"] == first_shape.Name, f"first name mismatch: result={first['name']!r} shape={first_shape.Name!r}"
    assert second["name"] == second_shape.Name, f"second name mismatch: result={second['name']!r} shape={second_shape.Name!r}"

    edited = upsert.execute(tctx, action="edit", page=0, name=first["name"], text="x")
    assert edited.get("status") == "ok", f"edit {first['name']!r}: {edited!r}"
    actual_text = first_shape.getString()
    assert actual_text == "x", f"post-edit text on {first['name']!r}: got={actual_text!r}"

    count_before = page.getCount()
    dup = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=7000,
        y=1000,
        width=2000,
        height=1500,
        name=first["name"],
    )
    assert dup.get("status") == "error", f"duplicate name create: {dup!r}"
    assert dup.get("code") == "INVALID_PARAM", f"duplicate name code: {dup!r}"
    assert page.getCount() == count_before, f"page count after duplicate name: got={page.getCount()} expected={count_before}"


@native_test
@with_native_doc("draw")
def test_shape_results_summarize_to_page_counts_uno(ctx, doc):
    from plugin.doc.specialized_catalog import InnerToolCall
    from plugin.doc.specialized_shapes_context import summarize_shape_calls
    from plugin.draw.shapes import ConnectShapes, CreateDiagram, UpsertShape

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = doc.getDrawPages().getByIndex(0)
    start_count = page.getCount()

    upsert = UpsertShape()
    r1 = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=1000,
        width=2000,
        height=1200,
        name="Start",
    )
    assert r1.get("status") == "ok", f"create Start rectangle: {r1!r}"
    r1_shape = settled_shape(page, r1["index"])
    r2 = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=5000,
        y=1000,
        width=2000,
        height=1200,
    )
    assert r2.get("status") == "ok", f"create second rectangle: {r2!r}"
    r2_shape = settled_shape(page, r2["index"])
    r3 = ConnectShapes().execute(tctx, start=start_count + 1, end="Start", page=0)
    assert r3.get("status") == "ok", f"connect shapes: {r3!r}"
    r4 = CreateDiagram().execute(
        tctx,
        page=0,
        layout="horizontal_flow",
        nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
        connections=[{"from": "a", "to": "b"}],
    )
    assert r4.get("status") == "ok", f"create diagram: {r4!r}"

    assert UpsertShape.name and ConnectShapes.name and CreateDiagram.name
    summary = summarize_shape_calls([
        InnerToolCall(UpsertShape.name, r1, True),
        InnerToolCall(UpsertShape.name, r2, True),
        InnerToolCall(ConnectShapes.name, r3, True),
        InnerToolCall(CreateDiagram.name, r4, True),
    ])
    assert summary["shapes_created"] == 4, f"summary shapes_created: {summary!r}"
    assert summary["connectors_created"] == 2, f"summary connectors_created: {summary!r}"
    assert summary["shapes_created"] + summary["connectors_created"] == page.getCount() - start_count, (
        f"summary total vs page count: summary={summary!r} delta={page.getCount() - start_count}"
    )
    assert summary["created_names"] == ["Start", r2["name"]], f"summary created_names: {summary!r}"
    assert summary["pages"] == [0], f"summary pages: {summary!r}"
    assert r1_shape.Name == "Start", f"r1 shape name: got={r1_shape.Name!r}"
    assert r2_shape.Name == r2["name"], f"held r2 shape name: got={r2_shape.Name!r} expected={r2['name']!r}"
    actual_r2_name = page.getByIndex(start_count + 1).Name
    assert actual_r2_name == r2["name"] != "", (
        f"r2 shape name at index {start_count + 1}: got={actual_r2_name!r} expected={r2['name']!r}"
    )


@native_test
@with_native_doc("draw")
def test_shape_upsert_fill_and_line_style_enums(ctx, doc):
    """FillStyle, LineStyle, and TextFitToSizeType enums apply and read back cleanly."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    rect_res = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=1000,
        width=3000,
        height=2000,
        fill_style="solid",
        fill_color="#FF0000",
        line_color="#0000FF",
        line_width=100,
        text="hi",
    )
    assert rect_res.get("status") == "ok", rect_res
    assert "warnings" not in rect_res, rect_res
    rect = settled_shape(page, rect_res["index"])
    assert rect.getPropertyValue("FillStyle") == uno.Enum("com.sun.star.drawing.FillStyle", "SOLID")
    assert rect.getPropertyValue("LineStyle") == uno.Enum("com.sun.star.drawing.LineStyle", "SOLID")
    assert rect.getPropertyValue("TextFitToSize") == uno.Enum("com.sun.star.drawing.TextFitToSizeType", "AUTOFIT")

    edit_res = upsert.execute(tctx, action="edit", page=0, index=rect_res["index"], fill_style="none")
    assert edit_res.get("status") == "ok", edit_res
    assert "warnings" not in edit_res, edit_res
    assert rect.getPropertyValue("FillStyle") == uno.Enum("com.sun.star.drawing.FillStyle", "NONE")
    # With LineStyle SOLID and line_width=100, BoundRect includes the stroke (~+100).
    assert edit_res["bbox"]["width"] >= 3090, edit_res["bbox"]

    # Clearing line_style to 'none' removes the outline and drops stroke padding even though LineWidth stays 100.
    noline_res = upsert.execute(tctx, action="edit", page=0, index=rect_res["index"], line_style="none")
    assert noline_res.get("status") == "ok", noline_res
    assert "warnings" not in noline_res, noline_res
    assert rect.getPropertyValue("LineStyle") == uno.Enum("com.sun.star.drawing.LineStyle", "NONE")
    assert abs(noline_res["bbox"]["width"] - 3000) <= 3, noline_res["bbox"]
    assert abs(noline_res["bbox"]["height"] - 2000) <= 3, noline_res["bbox"]

    line_res = upsert.execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=1000,
        y=4000,
        width=3000,
        height=0,
        line_color="#00FF00",
        line_width=50,
    )
    assert line_res.get("status") == "ok", line_res
    assert "warnings" not in line_res, line_res
    line = settled_shape(page, line_res["index"])
    assert line.getPropertyValue("LineStyle") == uno.Enum("com.sun.star.drawing.LineStyle", "SOLID")


@native_test
@with_native_doc("draw")
def test_shape_upsert_negative_size_and_line_direction(ctx, doc):
    """Negative width/height normalize span and preserve LineShape start->end direction."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    rtl_res = upsert.execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=5000,
        y=3000,
        width=-2890,
        height=0,
    )
    assert rtl_res.get("status") == "ok", rtl_res
    rtl_line = settled_shape(page, rtl_res["index"])
    assert (rtl_line.getPosition().X, rtl_line.getPosition().Y) == (2110, 3000)
    assert (rtl_line.getSize().Width, rtl_line.getSize().Height) == (2890, 0)
    rtl_poly = [[(p.X, p.Y) for p in seq] for seq in rtl_line.getPropertyValue("PolyPolygon")]
    assert rtl_poly == [[(5000, 3000), (2110, 3000)]]

    diag_res = upsert.execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=5000,
        y=3000,
        width=-2000,
        height=-1000,
    )
    assert diag_res.get("status") == "ok", diag_res
    diag_line = settled_shape(page, diag_res["index"])
    assert (diag_line.getPosition().X, diag_line.getPosition().Y) == (3000, 2000)
    assert (diag_line.getSize().Width, diag_line.getSize().Height) == (2000, 1000)
    diag_poly = [[(p.X, p.Y) for p in seq] for seq in diag_line.getPropertyValue("PolyPolygon")]
    assert diag_poly == [[(5000, 3000), (3000, 2000)]]

    rect_res = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=5000,
        y=3000,
        width=-2000,
        height=-1000,
    )
    assert rect_res.get("status") == "ok", rect_res
    rect = settled_shape(page, rect_res["index"])
    assert (rect.getPosition().X, rect.getPosition().Y) == (3000, 2000)
    assert (rect.getSize().Width, rect.getSize().Height) == (2000, 1000)

    rect_edit = upsert.execute(tctx, action="edit", page=0, index=rect_res["index"], width=-1500)
    assert rect_edit.get("status") == "ok", rect_edit
    assert (rect.getPosition().X, rect.getPosition().Y) == (1500, 2000)
    assert (rect.getSize().Width, rect.getSize().Height) == (1500, 1000)

    line_edit = upsert.execute(
        tctx,
        action="edit",
        page=0,
        index=rtl_res["index"],
        x=6000,
        y=4000,
        width=-1000,
        height=500,
    )
    assert line_edit.get("status") == "ok", line_edit
    assert (rtl_line.getPosition().X, rtl_line.getPosition().Y) == (5000, 4000)
    assert (rtl_line.getSize().Width, rtl_line.getSize().Height) == (1000, 500)
    edited_poly = [[(p.X, p.Y) for p in seq] for seq in rtl_line.getPropertyValue("PolyPolygon")]
    assert edited_poly == [[(6000, 4000), (5000, 4500)]]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_upsert_negative_line_direction(ctx, doc):
    """Writer lines with negative width preserve direction and stay in anchor coords."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    rtl_res = upsert.execute(
        tctx,
        action="create",
        shape_type="line",
        page=0,
        x=5000,
        y=3000,
        width=-2890,
        height=0,
    )
    assert rtl_res.get("status") == "ok", f"create rtl line: {rtl_res!r}"
    # Settle after create and keep this wrapper alive across both follow-up edits so
    # SdrObject::getUnoShape (svx/source/svdraw/svdobj.cxx) reuses it instead of racing with
    # an async URP ~SvxShape release (binaryurp/source/bridge.cxx: Bridge::makeReleaseCall).
    line = settled_shape(page, rtl_res["index"])
    pos1 = line.getPosition()
    size1 = line.getSize()
    assert abs(pos1.X - 2110) <= 2, f"create rtl line: pos=({pos1.X}, {pos1.Y}) size=({size1.Width}, {size1.Height})"
    assert abs(pos1.Y - 3000) <= 2, f"create rtl line: pos=({pos1.X}, {pos1.Y}) size=({size1.Width}, {size1.Height})"
    assert abs(size1.Width - 2890) <= 2, f"create rtl line: size=({size1.Width}, {size1.Height})"
    assert size1.Height == 0, f"create rtl line: size=({size1.Width}, {size1.Height})"
    poly1 = [[(p.X, p.Y) for p in seq] for seq in line.getPropertyValue("PolyPolygon")]
    assert len(poly1) == 1 and len(poly1[0]) == 2, f"create rtl line: poly={poly1!r}"
    assert poly1[0][0][0] > poly1[0][1][0], f"create rtl line: poly={poly1!r}"
    assert abs((poly1[0][0][0] - poly1[0][1][0]) - 2890) <= 2, f"create rtl line: poly={poly1!r}"

    # Edit with negative width only (no x/y): stays at Y without a margin jump and keeps RTL.
    edit_neg = upsert.execute(tctx, action="edit", page=0, index=rtl_res["index"], width=-1000)
    assert edit_neg.get("status") == "ok", edit_neg
    pos2 = line.getPosition()
    assert abs(pos2.Y - pos1.Y) <= 2
    assert abs(pos2.X - (pos1.X - 1000)) <= 2
    poly2 = [[(p.X, p.Y) for p in seq] for seq in line.getPropertyValue("PolyPolygon")]
    assert poly2[0][0][0] > poly2[0][1][0]
    assert abs((poly2[0][0][0] - poly2[0][1][0]) - 1000) <= 2

    # Edit with positive width only (no x/y): getPosition() stays unchanged and direction flips LTR.
    edit_pos = upsert.execute(tctx, action="edit", page=0, index=rtl_res["index"], width=1500)
    assert edit_pos.get("status") == "ok", edit_pos
    pos3 = line.getPosition()
    assert abs(pos3.X - pos2.X) <= 2
    assert abs(pos3.Y - pos2.Y) <= 2
    poly3 = [[(p.X, p.Y) for p in seq] for seq in line.getPropertyValue("PolyPolygon")]
    assert poly3[0][0][0] < poly3[0][1][0]
    assert abs((poly3[0][1][0] - poly3[0][0][0]) - 1500) <= 2


def _export_shape_svg(ctx, shape) -> str:
    """Export a single shape to SVG and return the XML string."""
    tmpdir = tempfile.mkdtemp(prefix="shape_svg_")
    try:
        out_path = os.path.join(tmpdir, "shape.svg")
        exporter = ctx.getServiceManager().createInstanceWithContext("com.sun.star.drawing.GraphicExportFilter", ctx)
        exporter.setSourceDocument(shape)
        exporter.filter(
            (
                PropertyValue(Name="URL", Value=uno.systemPathToFileUrl(out_path)),
                PropertyValue(Name="MediaType", Value="image/svg+xml"),
            )
        )
        with open(out_path, encoding="utf-8") as fh:
            return fh.read()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _svg_text_positions(ctx, shape) -> list[tuple[int, int]]:
    """Export a single shape to SVG and return (x, y) of each TextPosition element."""
    svg = _export_shape_svg(ctx, shape)
    positions: list[tuple[int, int]] = []
    for match in re.finditer(r'<tspan[^>]*class="TextPosition"[^>]*>', svg):
        tag = match.group(0)
        x_m = re.search(r'\bx="(-?\d+)"', tag)
        y_m = re.search(r'\by="(-?\d+)"', tag)
        if x_m and y_m:
            positions.append((int(x_m.group(1)), int(y_m.group(1))))
    return positions


def _svg_corner_distance(ctx, shape) -> float:
    """Minimum Euclidean distance from the fill path's top-left bounding corner to any path point."""
    import math

    svg = _export_shape_svg(ctx, shape)
    pts: list[tuple[float, float]] = []
    for path_match in re.finditer(r'<path[^>]*\bfill="(?!none)[^"]*"[^>]*\bd="([^"]+)"', svg):
        for x_s, y_s in re.findall(r"(-?\d+(?:\.\d+)?)[,\s]+(-?\d+(?:\.\d+)?)", path_match.group(1)):
            pts.append((float(x_s), float(y_s)))
    assert pts, f"No filled path points found in SVG: {svg[:500]}"
    min_x = min(x for x, _y in pts)
    min_y = min(y for _x, y in pts)
    return min(math.hypot(x - min_x, y - min_y) for x, y in pts)


def _iter_paragraphs_and_portions(shape):
    """Yield (paragraph, portion) pairs for all text in a shape."""
    for para, portions in settled_text(shape.getText()):
        for portion in portions:
            yield para, portion


@native_test
@with_native_doc("draw")
def test_shape_upsert_text_style_and_alignment(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    res = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=1000,
        width=8000,
        height=4000,
        text="Hi",
        font_size=18,
        bold=True,
        italic=True,
        h_align="left",
        v_align="top",
        corner_radius=500,
    )
    assert res.get("status") == "ok", res
    assert not res.get("warnings"), res

    shape = settled_shape(page, res["index"])
    italic_enum = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")
    items = list(_iter_paragraphs_and_portions(shape))
    assert items
    for para, port in items:
        assert port.getPropertyValue("CharWeight") == 150.0
        assert port.getPropertyValue("CharPosture") == italic_enum
        assert para.getPropertyValue("ParaAdjust") == 0
    assert shape.getPropertyValue("TextVerticalAdjust") == uno.Enum("com.sun.star.drawing.TextVerticalAdjust", "TOP")
    corner_dist = _svg_corner_distance(ctx, shape)
    assert 150 <= corner_dist <= 300, corner_dist

    positions = _svg_text_positions(ctx, shape)
    assert positions
    x0, y0 = positions[0]
    assert x0 < 8000 // 4, positions
    assert y0 < 4000 // 2, positions

    edit_res = upsert.execute(
        tctx,
        action="edit",
        page=0,
        index=res["index"],
        bold=False,
        h_align="right",
        v_align="bottom",
        corner_radius=0,
    )
    assert edit_res.get("status") == "ok", edit_res
    assert not edit_res.get("warnings"), edit_res
    for _para, port in _iter_paragraphs_and_portions(shape):
        assert port.getPropertyValue("CharWeight") == 100.0
    assert _svg_corner_distance(ctx, shape) < 20

    positions2 = _svg_text_positions(ctx, shape)
    assert positions2
    x1, y1 = positions2[0]
    assert x1 > 8000 // 2, positions2
    assert y1 > 4000 // 2, positions2


@native_test
@with_native_doc("draw")
def test_shape_upsert_corner_radius_on_ellipse_warns(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="ellipse",
        page=0,
        x=1000,
        y=1000,
        width=4000,
        height=2000,
        corner_radius=300,
    )
    assert res.get("status") == "ok", res
    warnings = res.get("warnings") or []
    assert any("corner_radius" in str(w) for w in warnings), res


@native_test
@with_native_doc("draw")
def test_shape_upsert_round_rectangle_corner_radius(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    default_res = upsert.execute(
        tctx,
        action="create",
        shape_type="round-rectangle",
        page=0,
        x=1000,
        y=1000,
        width=4000,
        height=2000,
    )
    assert default_res.get("status") == "ok", f"create default round-rectangle: {default_res!r}"
    assert not default_res.get("warnings"), f"create default round-rectangle warnings: {default_res!r}"
    # Settle and hold default_shape across the second create (ensure_shape_name scans the page)
    # and across SVG export so GraphicExportFilter.setSourceDocument receives a live wrapper.
    default_shape = settled_shape(page, default_res["index"])

    custom_res = upsert.execute(
        tctx,
        action="create",
        shape_type="round-rectangle",
        page=0,
        x=1000,
        y=4000,
        width=4000,
        height=2000,
        corner_radius=300,
    )
    assert custom_res.get("status") == "ok", f"create custom round-rectangle: {custom_res!r}"
    assert not custom_res.get("warnings"), f"create custom round-rectangle warnings: {custom_res!r}"
    custom_shape = settled_shape(page, custom_res["index"])

    default_dist = _svg_corner_distance(ctx, default_shape)
    custom_dist = _svg_corner_distance(ctx, custom_shape)
    assert 0 < custom_dist < default_dist, (
        f"round-rectangle corner distance: custom={custom_dist!r} default={default_dist!r}"
    )


def _check_custom_shape_text_defaults(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    # 1. Short label: centred horizontally and vertically with no warnings.
    res1 = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=1000,
        width=8000,
        height=4000,
        text="Hi",
        font_size=18,
    )
    assert res1.get("status") == "ok", res1
    assert not res1.get("warnings"), res1
    shape1 = settled_shape(page, res1["index"])
    pos1 = _svg_text_positions(ctx, shape1)
    assert len(pos1) == 1, pos1
    assert 3000 < pos1[0][0] < 4500, pos1
    assert 1500 < pos1[0][1] < 3000, pos1

    # 2. Long label with defaults: wraps across multiple lines.
    long_text = "Alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima"
    res2 = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=6000,
        width=8000,
        height=4000,
        text=long_text,
        font_size=18,
    )
    assert res2.get("status") == "ok", res2
    shape2 = settled_shape(page, res2["index"])
    pos2 = _svg_text_positions(ctx, shape2)
    assert len({y for _x, y in pos2}) >= 2, pos2

    # 3. Explicit overrides: top-left and unwrapped.
    res3 = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=11000,
        width=8000,
        height=4000,
        text=long_text,
        font_size=18,
        h_align="left",
        v_align="top",
        wrap_text=False,
    )
    assert res3.get("status") == "ok", res3
    shape3 = settled_shape(page, res3["index"])
    pos3 = _svg_text_positions(ctx, shape3)
    assert len({y for _x, y in pos3}) == 1, pos3
    assert pos3[0][0] < 1000, pos3
    assert pos3[0][1] < 1500, pos3

    # 4. Create empty (no text, no font_size), then edit text: keeps size and centring.
    res4 = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=16000,
        width=8000,
        height=4000,
    )
    assert res4.get("status") == "ok", f"{doc_type} create empty flowchart-process: {res4!r}"
    # Keep shape4 alive across the follow-up edit so SdrObject::getUnoShape reuses it.
    shape4 = settled_shape(page, res4["index"])
    sz4 = shape4.getSize()
    assert abs(sz4.Width - 8000) <= 2 and abs(sz4.Height - 4000) <= 2, (
        f"{doc_type} empty flowchart-process size: ({sz4.Width}, {sz4.Height})"
    )

    res4_edit = upsert.execute(
        tctx,
        action="edit",
        index=res4["index"],
        page=0,
        text="Hi",
        font_size=18,
    )
    assert res4_edit.get("status") == "ok", f"{doc_type} edit empty flowchart-process: {res4_edit!r}"
    pos4 = _svg_text_positions(ctx, shape4)
    assert len(pos4) == 1, f"{doc_type} post-edit text positions: {pos4!r}"
    assert 3000 < pos4[0][0] < 4500, f"{doc_type} post-edit x not centred: {pos4!r}"
    assert 1500 < pos4[0][1] < 3000, f"{doc_type} post-edit y not centred: {pos4!r}"

    # 5. rectangle and ellipse wrap long labels inside the shape at a fixed font_size.
    shapes5 = []
    for idx, shape_type in enumerate(("rectangle", "ellipse")):
        res5 = upsert.execute(
            tctx,
            action="create",
            shape_type=shape_type,
            page=0,
            x=10000,
            y=1000 + idx * 5000,
            width=8000,
            height=4000,
            text=long_text,
            font_size=18,
        )
        assert res5.get("status") == "ok", f"{doc_type} create {shape_type}: {res5!r}"
        shape5 = settled_shape(page, res5["index"])
        shapes5.append(shape5)
        pos5 = _svg_text_positions(ctx, shape5)
        assert len({y for _x, y in pos5}) >= 2, f"{doc_type} {shape_type} did not wrap: {pos5!r}"
        assert all(x >= 0 for x, _y in pos5), f"{doc_type} {shape_type} negative x: {pos5!r}"

    # 6. Empty custom shape keeps its size even after a raw setString("Hi").
    res6 = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=10000,
        y=11000,
        width=8000,
        height=4000,
    )
    assert res6.get("status") == "ok", res6
    shape6 = settled_shape(page, res6["index"])
    shape6.setString("Hi")
    sz6 = shape6.getSize()
    assert abs(sz6.Width - 8000) <= 2 and abs(sz6.Height - 4000) <= 2, (sz6.Width, sz6.Height)


@native_test
@with_native_doc("draw")
def test_fill_draw_fields_keeps_custom_shape_center(ctx, doc):
    from plugin.draw.field_fill import FillDrawFields

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=1000,
        width=8000,
        height=4000,
    )
    assert created.get("status") == "ok", f"create flowchart-process: {created!r}"
    # Settle after create and hold the wrapper across FillDrawFields and SVG export.
    shape = settled_shape(page, created["index"])
    filled = FillDrawFields().execute(tctx, page=0, fields=[{"name": created["name"], "value": "Hi"}])
    assert filled.get("status") == "ok", f"fill draw field {created['name']!r}: {filled!r}"
    pos = _svg_text_positions(ctx, shape)
    assert len(pos) == 1, f"filled text positions: {pos!r}"
    assert 3000 < pos[0][0] < 4500, f"filled text x not centred: {pos!r}"
    assert 1500 < pos[0][1] < 3000, f"filled text y not centred: {pos!r}"


@native_test
@with_native_doc("impress", reuse=False)
def test_placeholder_text_keeps_direct_right_alignment(ctx, doc):
    from plugin.draw.placeholders import SetPlaceholderText

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    # Look each shape up once and keep the proxies. Releasing a shape proxy over URP is asynchronous
    # (binaryurp/source/bridge.cxx: Bridge::makeReleaseCall), and a late SvxShape::~SvxShape
    # (svx/source/unodraw/unoshape.cxx) detaches a newer wrapper fetched for the same shape, which
    # GraphicExportFilter.setSourceDocument then rejects.
    shapes = [page.getByIndex(i) for i in range(page.getCount())]
    title_idx = next(i for i, shape in enumerate(shapes) if "TitleTextShape" in shape.getShapeType())
    title = shapes[title_idx]
    width = title.getSize().Width
    edit_res = UpsertShape().execute(tctx, action="edit", page=0, index=title_idx, h_align="right")
    assert edit_res.get("status") == "ok", edit_res

    set_res = SetPlaceholderText().execute(tctx, page=0, role="title", text="RightTitle")
    assert set_res.get("status") == "ok", set_res
    pos = _svg_text_positions(ctx, title)
    assert pos and pos[0][0] > width // 2, (pos, width)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_custom_shape_text_defaults(ctx, doc):
    _check_custom_shape_text_defaults(ctx, doc, "writer")


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_custom_shape_text_defaults(ctx, doc):
    _check_custom_shape_text_defaults(ctx, doc, "calc")


@native_test
@with_native_doc("draw")
def test_draw_custom_shape_text_defaults(ctx, doc):
    _check_custom_shape_text_defaults(ctx, doc, "draw")


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_custom_shape_text_defaults(ctx, doc):
    _check_custom_shape_text_defaults(ctx, doc, "impress")


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_custom_shape_empty_save_reload_keeps_center(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    upsert = UpsertShape()
    res = upsert.execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=1000,
        width=8000,
        height=4000,
    )
    assert res.get("status") == "ok", res

    tmpdir = tempfile.mkdtemp(prefix="shape_reload_")
    reloaded = None
    page2 = None
    reloaded_shape = None
    try:
        out_path = os.path.join(tmpdir, "shape.odg")
        doc.storeToURL(uno.systemPathToFileUrl(out_path), ())
        desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        reloaded = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(out_path),
            "_blank",
            0,
            (PropertyValue(Name="Hidden", Value=True),),
        )
        tctx2 = ToolContext(doc=reloaded, ctx=ctx, doc_type="draw", services=None, caller="test")
        # Hold the reloaded shape wrapper across the edit and SVG export so SdrObject::getUnoShape
        # reuses it instead of racing with an async URP ~SvxShape release.
        page2 = DrawBridge(reloaded).get_pages().getByIndex(0)
        reloaded_shape = page2.getByIndex(res["index"])
        res_edit = upsert.execute(
            tctx2,
            action="edit",
            index=res["index"],
            page=0,
            text="Hi",
            font_size=18,
        )
        assert res_edit.get("status") == "ok", f"edit reloaded shape index={res['index']}: {res_edit!r}"
        pos = _svg_text_positions(ctx, reloaded_shape)
        assert len(pos) == 1, f"reloaded text positions: {pos!r}"
        assert 3000 < pos[0][0] < 4500, f"reloaded text x not centred: {pos!r}"
        assert 1500 < pos[0][1] < 3000, f"reloaded text y not centred: {pos!r}"
    finally:
        reloaded_shape = None
        page2 = None
        if reloaded is not None:
            close_draw_family_doc(reloaded)
            reloaded = None
            settle_after_draw_family_close()
        shutil.rmtree(tmpdir, ignore_errors=True)


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_empty_placeholder_h_align_stays_empty(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    # Look each shape up once and keep the proxies alive across the edit so SdrObject::getUnoShape
    # (svx/source/svdraw/svdobj.cxx) reuses the same wrapper. Dropping a proxy over URP triggers an
    # async release (binaryurp/source/bridge.cxx: Bridge::makeReleaseCall) whose SvxShape::~SvxShape
    # (svx/source/unodraw/unoshape.cxx) can detach a newer wrapper, making SdXShape::getPropertyValue
    # (sd/source/ui/unoidl/unoobj.cxx) return None for IsEmptyPresentationObject.
    shapes = [page.getByIndex(i) for i in range(page.getCount())]
    title_idx = next(
        (i for i, shape in enumerate(shapes) if "TitleTextShape" in shape.getShapeType()),
        None,
    )
    assert title_idx is not None, (
        f"locate title placeholder on slide 0: no TitleTextShape in "
        f"{[(i, shape.getShapeType()) for i, shape in enumerate(shapes)]!r}"
    )
    title = shapes[title_idx]
    shape_type = title.getShapeType()

    before = title.getPropertyValue("IsEmptyPresentationObject")
    assert before is True, (
        f"pre-edit shape index={title_idx} type={shape_type!r}: IsEmptyPresentationObject={before!r}"
    )
    res = UpsertShape().execute(tctx, action="edit", index=title_idx, page=0, h_align="center")
    assert res.get("status") == "ok", f"edit h_align on shape index={title_idx} type={shape_type!r}: {res!r}"
    after = title.getPropertyValue("IsEmptyPresentationObject")
    assert after is True, (
        f"post-edit shape index={title_idx} type={shape_type!r}: IsEmptyPresentationObject={after!r}"
    )


@native_test
@with_native_doc("draw")
def test_shape_upsert_wrap_text_off_draw_custom_shape(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="flowchart-process",
        page=0,
        x=1000,
        y=1000,
        width=6000,
        height=3000,
        text="Hello world",
        wrap_text=False,
    )
    assert res.get("status") == "ok", res
    shape = settled_shape(page, res["index"])
    assert shape.getPropertyValue("TextWordWrap") is False


@native_test
@with_native_doc("draw")
def test_shape_upsert_arrowheads_line_and_connector(ctx, doc):
    from plugin.draw.tree import build_shape_tree

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    # Keep the settled wrappers alive across build_shape_tree and the follow-up edit so
    # SdrObject::getUnoShape reuses them instead of racing with an async URP ~SvxShape release.
    shapes = []
    for shape_type, y in (("line", 1000), ("connector", 3000)):
        created = upsert.execute(
            tctx,
            action="create",
            shape_type=shape_type,
            page=0,
            x=1000,
            y=y,
            width=4000,
            height=0 if shape_type == "line" else 1000,
            line_end="arrow",
            line_start="none",
        )
        assert created.get("status") == "ok", f"create {shape_type}: {created!r}"
        shape = settled_shape(page, created["index"])
        shapes.append(shape)

        line_end_name = shape.getPropertyValue("LineEndName")
        assert line_end_name == "Arrow", f"create {shape_type}: LineEndName={line_end_name!r}"
        line_end_coords = shape.getPropertyValue("LineEnd").Coordinates
        assert len(line_end_coords) > 0, f"create {shape_type}: LineEnd.Coordinates={line_end_coords!r}"
        line_end_width = shape.getPropertyValue("LineEndWidth")
        assert line_end_width >= 300, f"create {shape_type}: LineEndWidth={line_end_width!r}"
        line_start_name = shape.getPropertyValue("LineStartName")
        assert line_start_name == "", f"create {shape_type}: LineStartName={line_start_name!r}"
        line_start_coords = shape.getPropertyValue("LineStart").Coordinates
        assert len(line_start_coords) == 0, f"create {shape_type}: LineStart.Coordinates={line_start_coords!r}"

    tree = build_shape_tree(page)
    assert len(tree) == 2, f"tree after create: {tree!r}"
    for idx, node in enumerate(tree):
        style = node["style"]
        assert style.get("LineEndName") == "Arrow", f"tree after create index={idx}: style={style!r}"
        assert "LineStartName" not in style, f"tree after create index={idx}: style={style!r}"

    edited = upsert.execute(
        tctx,
        action="edit",
        index=0,
        page=0,
        line_end="none",
        line_start="arrow",
    )
    assert edited.get("status") == "ok", f"edit line: {edited!r}"
    line_shape = shapes[0]
    edit_end_name = line_shape.getPropertyValue("LineEndName")
    assert edit_end_name == "", f"edit line: LineEndName={edit_end_name!r}"
    edit_end_coords = line_shape.getPropertyValue("LineEnd").Coordinates
    assert len(edit_end_coords) == 0, f"edit line: LineEnd.Coordinates={edit_end_coords!r}"
    edit_start_name = line_shape.getPropertyValue("LineStartName")
    assert edit_start_name == "Arrow", f"edit line: LineStartName={edit_start_name!r}"
    edit_start_coords = line_shape.getPropertyValue("LineStart").Coordinates
    assert len(edit_start_coords) > 0, f"edit line: LineStart.Coordinates={edit_start_coords!r}"
    tree_after = build_shape_tree(page)
    style_after = tree_after[0]["style"]
    assert style_after.get("LineStartName") == "Arrow", f"tree after edit line: style={style_after!r}"
    assert "LineEndName" not in style_after, f"tree after edit line: style={style_after!r}"


def _connect_stacked_rectangles(ctx, doc, doc_type, **connect_args):
    """Connect A's bottom to the top of B, 4 mm lower and to the right. Returns the connector."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    for name, x, y in (("A", 8000, 3000), ("B", 11500, 4900)):
        res = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name=name, x=x, y=y, width=3000, height=1500)
        assert res["status"] == "ok", res
    res = ConnectShapes().execute(tctx, start="A", end="B", start_side="bottom", end_side="top", **connect_args)
    assert res["status"] == "ok", res
    page = DrawBridge(doc).get_pages().getByIndex(0) if doc_type == "draw" else doc.getDrawPage()
    return settled_shape(page, res["index"])


@native_test
def test_shape_connect_glue_sides_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="draw") as doc:
        conn = _connect_stacked_rectangles(ctx, doc, "draw")
        route = [(p.X, p.Y) for poly in conn.getPropertyValue("PolyPolygonBezier").Coordinates for p in poly]
        assert route and min(y for _x, y in route) >= 3000, f"route loops over A: {route}"
    # Writer re-binds one end after inserting, which must not drop that end's glue point.
    with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
        conn = _connect_stacked_rectangles(ctx, doc, "writer", LineStyle="DASH")
        assert conn.getPropertyValue("StartGluePointIndex") == 2
        assert conn.getPropertyValue("EndGluePointIndex") == 0
        assert conn.getPropertyValue("LineDash").DashLen == 200


@native_test
def test_new_connector_has_its_size_uno(ctx):
    """LibreOffice drops a connector of zero size when it opens the saved .odg, .odp, .ods or .odt."""
    for doc_type in ("draw", "impress", "calc", "writer"):
        with TestingFactory.native_doc(ctx, doc_type=doc_type) as doc:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
            page = DrawBridge(doc).get_pages().getByIndex(0)
            for name, width, height in (
                ("Down", 4000, 1000),
                ("Back", -2000, -1000),
                ("Horiz", 4000, 0),
                ("Vert", 0, 2500),
                ("NegHoriz", -4000, 0),
            ):
                res = UpsertShape().execute(
                    tctx, action="create", shape_type="connector", name=name, page=0, x=5000, y=5000, width=width, height=height
                )
                assert res["status"] == "ok", res
                conn = settled_shape(page, res["index"])
                start, end = conn.getPropertyValue("StartPosition"), conn.getPropertyValue("EndPosition")
                moved = (end.X - start.X, end.Y - start.Y)
                assert all(abs(got - want) <= 2 for got, want in zip(moved, (width, height))), f"{doc_type} {name}: {moved}"


@native_test
def test_diagram_connector_runs_straight_between_close_boxes_uno(ctx):
    for doc_type in ("draw", "calc"):
        with TestingFactory.native_doc(ctx, doc_type=doc_type) as doc:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
            nodes = [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}]
            res = CreateDiagram().execute(tctx, nodes=nodes, connections=[{"from": "a", "to": "b"}], layout="horizontal_flow")
            assert res["status"] == "ok", res
            conn = settled_shape(DrawBridge(doc).get_pages().getByIndex(0), res["connections"][0]["index"])
            route = [(p.X, p.Y) for poly in conn.getPropertyValue("PolyPolygonBezier").Coordinates for p in poly]
            assert route and max(y for _x, y in route) - min(y for _x, y in route) <= 2, f"{doc_type}: route loops: {route}"


@native_test
def test_connector_runs_straight_between_close_rotated_boxes_uno(ctx):
    for doc_type in ("draw", "calc"):
        with TestingFactory.native_doc(ctx, doc_type=doc_type) as doc:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
            page = DrawBridge(doc).get_pages().getByIndex(0)
            for name, x in (("R1", 2000), ("R2", 6800)):
                res = UpsertShape().execute(
                    tctx, action="create", shape_type="rectangle", name=name, page=0, x=x, y=10000, width=1000, height=4000, rotation_angle=90
                )
                assert res["status"] == "ok", res
            res = ConnectShapes().execute(tctx, start="R1", end="R2", page=0)
            assert res["status"] == "ok", res
            conn = settled_shape(page, res["index"])
            route = [(p.X, p.Y) for poly in conn.getPropertyValue("PolyPolygonBezier").Coordinates for p in poly]
            assert route and max(y for _x, y in route) - min(y for _x, y in route) <= 2, f"{doc_type}: route loops: {route}"
            if doc_type == "draw":
                table = doc.createInstance("com.sun.star.drawing.TableShape")
                page.add(table)
                table.setPosition(Point(10100, 11250))
                table.setSize(Size(3000, 1500))
                table.Name = "Tbl"
                # TableShape has no FrameRect in Draw; BoundRect keeps shape_connect working.
                res = ConnectShapes().execute(tctx, start="R2", end="Tbl", page=0)
                assert res["status"] == "ok", res


@native_test
@with_native_doc("draw")
def test_shape_connect_arrowhead_uno(ctx, doc):
    from plugin.draw.shapes import ConnectShapes
    from plugin.draw.tree import build_shape_tree
    from plugin.framework.tool import prepare_tool_call

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    rect_shapes = []
    for x in (1000, 6000):
        res = upsert.execute(
            tctx,
            action="create",
            shape_type="rectangle",
            page=0,
            x=x,
            y=1000,
            width=2000,
            height=1000,
        )
        assert res.get("status") == "ok", f"create rectangle x={x}: {res!r}"
        rect_shapes.append(settled_shape(page, res["index"]))

    connect = ConnectShapes()
    prep = prepare_tool_call(connect, tctx, "shape_connect", {"start": 0, "end": 1, "line_end": "arrow"})
    assert prep.error is None, prep.error
    assert not prep.ignored, prep.ignored
    titles_before = undo_titles(doc)
    assert titles_before is not None
    res_conn = connect.execute(tctx, **prep.kwargs)
    assert res_conn.get("status") == "ok", f"connect shapes: {res_conn!r}"
    titles_after = undo_titles(doc)
    assert titles_after is not None
    new_titles = titles_after[: len(titles_after) - len(titles_before)]
    assert new_titles == ("WriterAgent: Shape",), new_titles

    conn_shape = settled_shape(page, res_conn["index"])
    assert conn_shape.getPropertyValue("LineEndName") == "Arrow"
    assert len(conn_shape.getPropertyValue("LineEnd").Coordinates) > 0
    assert conn_shape.getPropertyValue("LineStartName") == ""
    assert conn_shape.getPropertyValue("StartShape") is not None
    assert conn_shape.getPropertyValue("EndShape") is not None

    tree = build_shape_tree(page)
    conn_node = tree[res_conn["index"]]
    assert conn_node["style"]["LineEndName"] == "Arrow"
    assert "LineStartName" not in conn_node["style"]


@native_test
@with_native_doc("draw")
def test_shape_create_diagram_glue_sides_uno(ctx, doc):
    from plugin.draw.tree import build_shape_tree
    from plugin.framework.tool import prepare_tool_call

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    tool = CreateDiagram()

    bad = prepare_tool_call(
        tool,
        tctx,
        "shape_create_diagram",
        {
            "layout": "horizontal_flow",
            "nodes": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            "connections": [{"from": "a", "to": "b", "start_side": "bogus"}],
        },
    )
    assert bad.error is None
    res_bad = tool.execute(tctx, **bad.kwargs)
    assert res_bad.get("status") == "error" and res_bad.get("code") == "INVALID_PARAM", res_bad
    assert page.getCount() == 0

    prep = prepare_tool_call(
        tool,
        tctx,
        "shape_create_diagram",
        {
            "layout": "horizontal_flow",
            "nodes": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}, {"id": "c", "text": "C"}],
            "connections": [
                {"from": "a", "to": "b", "start_side": "bottom", "end_side": "top"},
                {"from": "b", "to": "c"},
            ],
        },
    )
    assert prep.error is None, prep.error
    out = tool.execute(tctx, **prep.kwargs)
    assert out.get("status") == "ok", out

    explicit_idx = out["connections"][0]["index"]
    auto_idx = out["connections"][1]["index"]
    settled_shape(page, explicit_idx)
    tree = build_shape_tree(page)
    assert tree[explicit_idx]["start_side"] == "bottom"
    assert tree[explicit_idx]["end_side"] == "top"
    assert "start_side" not in tree[auto_idx]
    assert "end_side" not in tree[auto_idx]


@native_test
@with_native_doc("draw")
def test_shape_create_diagram_arrowheads_uno(ctx, doc):
    from plugin.draw.shapes import CreateDiagram
    from plugin.framework.tool import prepare_tool_call

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    tool = CreateDiagram()
    prep = prepare_tool_call(
        tool,
        tctx,
        "shape_create_diagram",
        {
            "layout": "horizontal_flow",
            "nodes": [
                {"id": "a", "text": "A"},
                {"id": "b", "text": "B"},
                {"id": "c", "text": "C"},
            ],
            "connections": [
                {"from": "a", "to": "b", "line_end": "arrow"},
                {"from": "b", "to": "c"},
            ],
        },
    )
    assert prep.error is None, prep.error
    out = tool.execute(tctx, **prep.kwargs)
    assert out.get("status") == "ok", out

    arrow_conn = settled_shape(page, out["connections"][0]["index"])
    # Both connectors come from the same CreateDiagram call, so the settle above covers plain_conn too.
    plain_conn = page.getByIndex(out["connections"][1]["index"])
    assert arrow_conn.getPropertyValue("LineEndName") == "Arrow"
    assert len(arrow_conn.getPropertyValue("LineEnd").Coordinates) > 0
    assert arrow_conn.getPropertyValue("LineStartName") == ""
    node_a = out["nodes"][0]
    assert arrow_conn.EndPosition.X > node_a["x"] + node_a["width"]

    assert plain_conn.getPropertyValue("LineEndName") == ""
    assert len(plain_conn.getPropertyValue("LineEnd").Coordinates) == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_shape_delete_writer_picture_while_recording_uno(ctx, doc):
    from plugin.framework.uno_context import execute_dispatch
    from plugin.writer.images.image_tools import insert_image_at_locator

    insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=15, height_mm=15)
    assert doc.getGraphicObjects().getCount() == 1
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = DeleteShape().execute(tctx, index=0)
        assert res["status"] == "ok"
        assert res["tracked"] is True and res["pending_review"] is True
        assert doc.getRedlines().getCount() >= 1

        execute_dispatch(ctx, doc.getCurrentController(), ".uno:RejectAllTrackedChanges")
        assert doc.getGraphicObjects().getCount() == 1

        res2 = DeleteShape().execute(tctx, index=0)
        assert res2["status"] == "ok" and res2["tracked"] is True
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:AcceptAllTrackedChanges")
        assert doc.getGraphicObjects().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("draw")
def test_shape_integer_colors_and_nested_arrowhead_uno(ctx, doc):
    from plugin.draw.shapes import CreateDiagram, UpsertShape
    from plugin.framework.tool import prepare_tool_call

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)

    upsert = UpsertShape()
    prep_shape = prepare_tool_call(
        upsert,
        tctx,
        "shape_upsert",
        {
            "action": "create",
            "shape_type": "rectangle",
            "x": 1000,
            "y": 1000,
            "width": 2000,
            "height": 1000,
            "line_color": 255,
            "fill_color": 0,
        },
    )
    assert prep_shape.error is None, prep_shape.error
    res_shape = upsert.execute(tctx, **prep_shape.kwargs)
    assert res_shape.get("status") == "ok", res_shape
    shape = settled_shape(page, res_shape["index"])
    assert int(shape.getPropertyValue("LineColor")) == 0x0000FF
    assert int(shape.getPropertyValue("FillColor")) == 0

    diagram = CreateDiagram()
    prep_diag = prepare_tool_call(
        diagram,
        tctx,
        "shape_create_diagram",
        {
            "layout": "horizontal_flow",
            "nodes": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            "connections": [{"from": "a", "to": "b", "line_end": "Arrow", "line_color": 255}],
        },
    )
    assert prep_diag.error is None, prep_diag.error
    res_diag = diagram.execute(tctx, **prep_diag.kwargs)
    assert res_diag.get("status") == "ok", res_diag
    conn = settled_shape(page, res_diag["connections"][0]["index"])
    assert conn.getPropertyValue("LineEndName") == "Arrow"
    assert int(conn.getPropertyValue("LineColor")) == 0x0000FF


def _check_group_index_and_duplicates(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    # Keep settled wrappers alive across subsequent creates, error checks, GroupShapes, and rename.
    created_shapes = []
    for i, name in enumerate(("A", "B", "C", "D")):
        created = UpsertShape().execute(
            tctx, action="create", shape_type="rectangle", page=0, name=name, x=1000 + 3000 * i, y=1000, width=2000, height=1500
        )
        assert created["status"] == "ok", f"{doc_type} create {name}: {created!r}"
        created_shapes.append(settled_shape(page, created["index"]))

    for refs in ([0, 0], [0, "0"], [0, "A"]):
        rejected = GroupShapes().execute(tctx, indices=refs, page=0)
        assert rejected["status"] == "error", (refs, rejected)
    aligned = AlignShapes().execute(tctx, indices=[1, "B"], alignment="left", page=0)
    assert aligned["status"] == "error", aligned
    spread = DistributeShapes().execute(tctx, indices=[0, 1, "A"], axis="horizontal", page=0)
    assert spread["status"] == "error", spread
    names_before = [page.getByIndex(i).Name for i in range(page.getCount())]
    assert names_before == ["A", "B", "C", "D"], f"{doc_type} names before group: {names_before!r}"

    result = GroupShapes().execute(tctx, indices=["C", 0], page=0)
    assert result["status"] == "ok", f"{doc_type} group ['C', 0]: {result!r}"
    assert result["index"] == 1, f"{doc_type} group index: {result!r}"
    group = settled_shape(page, result["index"])
    assert "GroupShape" in group.getShapeType(), f"{doc_type} group shape type: {group.getShapeType()!r}"
    assert group.Name == result["name"], (
        f"group.Name={group.Name!r} != result={result!r}; "
        f"page={[page.getByIndex(i).Name for i in range(page.getCount())]!r}"
    )
    group_member_names = sorted(group.getByIndex(i).Name for i in range(group.getCount()))
    assert group_member_names == ["A", "C"], f"{doc_type} group members: {group_member_names!r}"
    # An edit by the returned index must reach the group and leave D, the last shape, alone.
    renamed = UpsertShape().execute(tctx, action="edit", index=result["index"], name="Flag", page=0)
    assert renamed["status"] == "ok", f"{doc_type} rename group: {renamed!r}"
    names_after = [page.getByIndex(i).Name for i in range(page.getCount())]
    assert names_after == ["B", "Flag", "D"], f"{doc_type} names after rename: {names_after!r}"


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_group_index_and_duplicates(ctx, doc):
    _check_group_index_and_duplicates(ctx, doc, "draw")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_index_and_duplicates(ctx, doc):
    _check_group_index_and_duplicates(ctx, doc, "writer")


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_group_index_and_duplicates(ctx, doc):
    _check_group_index_and_duplicates(ctx, doc, "calc")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_of_text_frames_is_an_error(ctx, doc):
    """Writer's group() skips text frames and returns None when nothing else was passed."""
    text = doc.getText()
    frames = []
    for _idx in range(2):
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 3000, 2000))
        text.insertTextContent(text.getStart(), frame, False)
        frames.append(frame)
    page = doc.getDrawPage()
    # Keep page shape wrappers alive across GroupShapes so the post-tool page walk reuses them.
    page_shapes = [page.getByIndex(i) for i in range(page.getCount())]
    before = [s.Name for s in page_shapes]
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    result = GroupShapes().execute(tctx, indices=[0, 1], page=0)
    assert result["status"] == "error", f"group text frames: {result!r}"
    after = [page.getByIndex(i).Name for i in range(page.getCount())]
    assert after == before, f"after failed group: after={after!r} before={before!r}"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_delete_grouped_text_boxes_uno(ctx, doc):
    from tests.writer.docx_objects_fixture import build_grouped_text_boxes

    for anchor in (AT_PARAGRAPH, AS_CHARACTER):
        scratch = doc
        if anchor == AS_CHARACTER:
            desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            scratch = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, ())
        reloaded, docx_path = build_grouped_text_boxes(ctx, scratch, anchor_type=anchor)
        page = None
        group = None
        box0 = None
        box1 = None
        restored = None
        restored0 = None
        restored1 = None
        try:
            tctx = ToolContext(doc=reloaded, ctx=ctx, doc_type="writer", services=None, caller="test")
            page = reloaded.getDrawPage()
            # Keep group and member wrappers alive across DeleteShape(index="0.0").
            group = page.getByIndex(0)
            box0 = group.getByIndex(0)
            box1 = group.getByIndex(1)
            frame0 = box0.getPropertyValue("TextBoxContent").getName()
            frame1 = box1.getPropertyValue("TextBoxContent").getName()

            child_del = DeleteShape().execute(tctx, index="0.0")
            assert child_del["status"] == "error", child_del
            assert child_del["code"] == "TEXT_BOX_IN_GROUP"
            assert page.getCount() == 1
            assert group.getCount() == 2
            assert box0.getPropertyValue("TextBox") is True, f"box0 TextBox={box0.getPropertyValue('TextBox')!r}"
            assert box1.getPropertyValue("TextBox") is True, f"box1 TextBox={box1.getPropertyValue('TextBox')!r}"
            assert "in box 0" in box0.getString(), f"box0 string={box0.getString()!r}"
            assert "in box 1" in box1.getString(), f"box1 string={box1.getString()!r}"
            assert reloaded.getTextFrames().hasByName(frame0)

            before_titles = undo_titles(reloaded)
            assert before_titles is not None
            grp_del = DeleteShape().execute(tctx, index=0)
            assert grp_del["status"] == "ok", grp_del
            assert page.getCount() == 0
            assert not reloaded.getTextFrames().hasByName(frame0)
            assert not reloaded.getTextFrames().hasByName(frame1)
            after_titles = undo_titles(reloaded)
            assert after_titles is not None and len(after_titles) == len(before_titles) + 1

            reloaded.getUndoManager().undo()
            assert page.getCount() == 1
            restored = page.getByIndex(0)
            restored0 = restored.getByIndex(0)
            restored1 = restored.getByIndex(1)
            assert restored0.getPropertyValue("TextBox") is True
            assert restored1.getPropertyValue("TextBox") is True
            assert reloaded.getTextFrames().hasByName(frame0)
            assert reloaded.getTextFrames().hasByName(frame1)
            assert "in box 0" in restored0.getString()
            assert "in box 1" in restored1.getString()
        finally:
            restored1 = None
            restored0 = None
            restored = None
            box1 = None
            box0 = None
            group = None
            page = None
            try:
                close_scratch_document(reloaded)
            except Exception:
                pass
            if anchor == AS_CHARACTER:
                try:
                    close_scratch_document(scratch)
                except Exception:
                    pass
            if os.path.exists(docx_path):
                os.unlink(docx_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_frame_rejected_and_hidden_shape_warning_uno(ctx, doc):
    text = doc.getText()
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 3000, 2000))
    text.insertTextContent(text.getStart(), frame, False)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = doc.getDrawPage()
    r1 = UpsertShape().execute(tctx, action="create", shape_type="rectangle", x=1000, y=1000, width=2000, height=1000)
    assert r1["status"] == "ok", f"create first rectangle: {r1!r}"
    # Held so GroupShapes reuses this wrapper (SdrObject::getUnoShape).
    _shape1 = settled_shape(page, r1["index"])
    r2 = UpsertShape().execute(tctx, action="create", shape_type="rectangle", x=4000, y=1000, width=2000, height=1000)
    assert r2["status"] == "ok", f"create second rectangle: {r2!r}"
    shape2 = settled_shape(page, r2["index"])

    before_count = page.getCount()
    rejected = GroupShapes().execute(tctx, indices=[0, r1["index"]], page=0)
    assert rejected["status"] == "error", f"group frame + rectangle: {rejected!r}"
    assert rejected["code"] == "INVALID_PARAM", f"group frame + rectangle code: {rejected!r}"
    assert page.getCount() == before_count, f"page count after rejected group: {page.getCount()} != {before_count}"

    shape2.setPropertyValue("Visible", False)
    grouped = GroupShapes().execute(tctx, indices=[r1["index"], r2["index"]], page=0)
    assert grouped["status"] == "ok", f"group with hidden shape: {grouped!r}"
    assert grouped["message"] == "Grouped 1 shapes.", f"group message: {grouped!r}"
    assert any("Only 1 of 2 shapes were grouped" in w for w in grouped.get("warnings", [])), f"warnings: {grouped!r}"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_inline_shape_upsert_x_refused_uno(ctx, doc):
    from tests.writer.docx_objects_fixture import build_grouped_text_boxes

    text = doc.getText()
    cur = text.createTextCursor()
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(3000, 2000))
    shape.setPropertyValue("AnchorType", AS_CHARACTER)
    shape.setPropertyValue("TextAutoGrowHeight", False)
    text.insertTextContent(cur, shape, False)
    shape.setString("orig")
    orig_pos = shape.getPosition()

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    err = UpsertShape().execute(tctx, action="edit", index=0, x=orig_pos.X + 3000, text="nope")
    assert err["status"] == "error", err
    assert err["code"] == "INVALID_PARAM"
    assert err["details"]["parameter"] == "x"
    assert shape.getPosition().X == orig_pos.X
    assert shape.getString() == "orig"

    ok_y = UpsertShape().execute(tctx, action="edit", index=0, y=-1000)
    assert ok_y["status"] == "ok", ok_y
    assert shape.getPosition().Y == -1000

    orig_size = shape.getSize()
    orig_pos_y = shape.getPosition().Y
    err_neg_w = UpsertShape().execute(tctx, action="edit", index=0, width=-700, text="nope")
    assert err_neg_w["status"] == "error", err_neg_w
    assert err_neg_w["code"] == "INVALID_PARAM"
    assert err_neg_w["details"]["parameter"] == "width"
    assert shape.getSize().Width == orig_size.Width
    assert shape.getSize().Height == orig_size.Height
    assert shape.getString() == "orig"

    ok_neg_h = UpsertShape().execute(tctx, action="edit", index=0, height=-700)
    assert ok_neg_h["status"] == "ok", ok_neg_h
    assert shape.getSize().Height == 700
    assert shape.getPosition().Y == orig_pos_y - 700

    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.setSize(Size(2000, 0))
    line.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getEnd(), line, False)
    line_idx = doc.getDrawPage().getCount() - 1
    orig_poly = line.PolyPolygon
    orig_x0, orig_x1 = orig_poly[0][0].X, orig_poly[0][-1].X
    ok_line = UpsertShape().execute(tctx, action="edit", index=line_idx, width=-1500)
    assert ok_line["status"] == "ok", ok_line
    new_poly = line.PolyPolygon
    new_x0, new_x1 = new_poly[0][0].X, new_poly[0][-1].X
    assert (orig_x1 - orig_x0) * (new_x1 - new_x0) < 0

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    scratch = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, ())
    reloaded, docx_path = build_grouped_text_boxes(ctx, scratch, anchor_type=AS_CHARACTER)
    group = None
    child0 = None
    child = None
    try:
        gtctx = ToolContext(doc=reloaded, ctx=ctx, doc_type="writer", services=None, caller="test")
        # Hold the group and both child wrappers across the edits and AlignShapes.
        group = reloaded.getDrawPage().getByIndex(0)
        child0 = group.getByIndex(0)
        child = group.getByIndex(1)
        orig_x = child.getPosition().X
        ok_child = UpsertShape().execute(gtctx, action="edit", index="0.1", x=orig_x + 2000)
        assert ok_child["status"] == "ok", f"edit group child 0.1 x: {ok_child!r}"
        assert child.getPosition().X != orig_x, f"child 0.1 x unchanged: {child.getPosition().X}"

        x_before_neg_w = child.getPosition().X
        ok_child_neg_w = UpsertShape().execute(gtctx, action="edit", index="0.1", width=-1500)
        assert ok_child_neg_w["status"] == "ok", f"edit group child 0.1 neg width: {ok_child_neg_w!r}"
        assert abs(child.getSize().Width - 1500) <= 2, f"child 0.1 width: {child.getSize().Width}"
        assert abs((x_before_neg_w - child.getPosition().X) - 1500) <= 5, (
            f"child 0.1 x shift: before={x_before_neg_w} after={child.getPosition().X}"
        )

        assert child0.getPosition().X != child.getPosition().X
        ok_align = AlignShapes().execute(gtctx, indices=["0.0", "0.1"], alignment="left")
        assert ok_align["status"] == "ok", f"align group children left: {ok_align!r}"
        assert child0.getPosition().X == child.getPosition().X, (
            f"aligned x mismatch: child0={child0.getPosition().X} child1={child.getPosition().X}"
        )
    finally:
        child = None
        child0 = None
        group = None
        try:
            close_scratch_document(reloaded)
        except Exception:
            pass
        try:
            close_scratch_document(scratch)
        except Exception:
            pass
        if os.path.exists(docx_path):
            os.unlink(docx_path)


def _create_three_rect_group(tctx, page, doc_type):
    """Create three rectangles and group them, returning (group_idx, group, created_shapes).

    Callers keep the returned wrappers alive across subsequent tool calls so
    SdrObject::getUnoShape (svx/source/svdraw/svdobj.cxx) reuses them instead of
    racing with an async URP ~SvxShape release (binaryurp/source/bridge.cxx: Bridge::makeReleaseCall).
    """
    created_indices = []
    created_shapes = []
    for x in (1000, 4000, 7000):
        created = UpsertShape().execute(
            tctx,
            action="create",
            shape_type="rectangle",
            page=0,
            x=x,
            y=1000,
            width=1500,
            height=1200,
        )
        assert created["status"] == "ok", f"{doc_type} create rectangle x={x}: {created!r}"
        created_indices.append(created["index"])
        created_shapes.append(settled_shape(page, created["index"]))

    grouped = GroupShapes().execute(tctx, indices=created_indices, page=0)
    assert grouped["status"] == "ok", f"{doc_type} group {created_indices!r}: {grouped!r}"
    group_idx = grouped["index"]
    group = settled_shape(page, group_idx)
    return group_idx, group, created_shapes


def _assert_delete_group_member_undo_warning(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    start = page.getCount()
    group_idx, group, _created_shapes = _create_three_rect_group(tctx, page, doc_type)
    group_count = group.getCount()
    assert group_count == 3, f"{doc_type} after group index={group_idx}: getCount()={group_count!r}"

    titles_before = undo_titles(doc)
    res_member = DeleteShape().execute(tctx, index=f"{group_idx}.1", page=0)
    assert res_member["status"] == "ok", f"{doc_type} delete member {group_idx}.1: {res_member!r}"
    count_after_member = group.getCount()
    assert count_after_member == 2, (
        f"{doc_type} after delete member {group_idx}.1: getCount()={count_after_member!r}"
    )
    titles_after_member = undo_titles(doc)
    assert titles_after_member == titles_before, (
        f"{doc_type} after delete member {group_idx}.1: undo_titles={titles_after_member!r} expected={titles_before!r}"
    )
    assert "warning" in res_member, f"{doc_type} delete member {group_idx}.1: missing warning in {res_member!r}"

    titles_before_group = undo_titles(doc)
    res_group = DeleteShape().execute(tctx, index=group_idx, page=0)
    assert res_group["status"] == "ok", f"{doc_type} delete group index={group_idx}: {res_group!r}"
    assert "warning" not in res_group, f"{doc_type} delete group index={group_idx}: unexpected warning in {res_group!r}"
    titles_after_group = undo_titles(doc)
    assert len(titles_after_group) == len(titles_before_group) + 1, (
        f"{doc_type} after delete group index={group_idx}: undo_titles={titles_after_group!r} before={titles_before_group!r}"
    )
    count_after_delete = page.getCount()
    assert count_after_delete == start, (
        f"{doc_type} after delete group index={group_idx}: page.getCount()={count_after_delete!r} expected={start!r}"
    )

    doc.getUndoManager().undo()
    count_after_undo = page.getCount()
    assert count_after_undo == start + 1, (
        f"{doc_type} after undo delete group index={group_idx}: page.getCount()={count_after_undo!r} expected={start + 1!r}"
    )
    # Writer's SwFmDrawPage::remove (sw/source/core/unocore/unodraw.cxx) detaches the old
    # SwXShape, so refetch the restored group; Draw and Calc reuse the held group wrapper here.
    restored_group = page.getByIndex(group_idx)
    restored_count = restored_group.getCount()
    assert restored_count == 2, (
        f"{doc_type} after undo delete group index={group_idx}: restored getCount()={restored_count!r}"
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_delete_group_member_undo_warning_uno(ctx, doc):
    _assert_delete_group_member_undo_warning(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_delete_group_member_undo_warning_uno(ctx, doc):
    _assert_delete_group_member_undo_warning(ctx, doc, "draw")


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_delete_group_member_undo_warning_uno(ctx, doc):
    _assert_delete_group_member_undo_warning(ctx, doc, "calc")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_delete_group_member_while_recording_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    group_idx, _group, _created_shapes = _create_three_rect_group(tctx, page, "writer")

    solo = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=4000,
        width=1500,
        height=1200,
    )
    assert solo["status"] == "ok", f"writer create solo rectangle: {solo!r}"
    solo_idx = solo["index"]
    # Held so DeleteShape reuses this wrapper (SdrObject::getUnoShape).
    _solo_shape = settled_shape(page, solo_idx)

    was_recording = bool(doc.getPropertyValue("RecordChanges"))
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_member = DeleteShape().execute(tctx, index=f"{group_idx}.1", page=0)
        assert res_member["status"] == "ok", f"writer delete member {group_idx}.1 while recording: {res_member!r}"
        assert res_member["tracked"] is False, f"writer delete member tracked: {res_member!r}"
        assert "Ctrl+Z undoes it" not in res_member["warning"], f"writer delete member warning: {res_member!r}"

        count_before_solo_delete = page.getCount()
        res_solo = DeleteShape().execute(tctx, index=solo_idx, page=0)
        assert res_solo["status"] == "ok", f"writer delete solo index={solo_idx} while recording: {res_solo!r}"
        assert res_solo["tracked"] is False, f"writer delete solo tracked: {res_solo!r}"
        assert page.getCount() == count_before_solo_delete - 1, (
            f"writer page count after solo delete: got={page.getCount()} expected={count_before_solo_delete - 1}"
        )

        doc.getUndoManager().undo()
        assert page.getCount() == count_before_solo_delete, (
            f"writer page count after undo solo delete: got={page.getCount()} expected={count_before_solo_delete}"
        )
    finally:
        doc.setPropertyValue("RecordChanges", was_recording)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_inline_shape_align_distribute_uno(ctx, doc):
    text = doc.getText()
    text.setString("Hello world ")
    inline_shapes = []
    for _idx in range(2):
        shape = doc.createInstance("com.sun.star.drawing.CustomShape")
        shape.setSize(Size(1500, 1000))
        shape.setPropertyValue("AnchorType", AS_CHARACTER)
        text.insertTextContent(text.getEnd(), shape, False)
        inline_shapes.append(shape)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    rect_res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=6000,
        y=2000,
        width=2000,
        height=1500,
    )
    assert rect_res["status"] == "ok", f"create rectangle: {rect_res!r}"
    page = doc.getDrawPage()
    rect = settled_shape(page, rect_res["index"])
    all_shapes = [*inline_shapes, rect]
    orig_positions = [(s.getPosition().X, s.getPosition().Y) for s in all_shapes]
    indices = [0, 1, rect_res["index"]]

    for alignment in ("left", "center_horizontal", "right"):
        res = AlignShapes().execute(tctx, indices=indices, alignment=alignment, page=0)
        assert res["status"] == "error", res
        assert res["code"] == "INVALID_PARAM"
        assert res["details"]["parameter"] == "indices"
        assert [(s.getPosition().X, s.getPosition().Y) for s in all_shapes] == orig_positions

    res_dist = DistributeShapes().execute(tctx, indices=indices, axis="horizontal", page=0)
    assert res_dist["status"] == "error", res_dist
    assert res_dist["code"] == "INVALID_PARAM"
    assert res_dist["details"]["parameter"] == "indices"
    assert [(s.getPosition().X, s.getPosition().Y) for s in all_shapes] == orig_positions

    assert UpsertShape().execute(tctx, action="edit", index=0, y=-500)["status"] == "ok"
    assert UpsertShape().execute(tctx, action="edit", index=1, y=-1200)["status"] == "ok"
    assert inline_shapes[0].getPosition().Y != inline_shapes[1].getPosition().Y
    res_top = AlignShapes().execute(tctx, indices=[0, 1], alignment="top", page=0)
    assert res_top["status"] == "ok", res_top
    assert inline_shapes[0].getPosition().Y == inline_shapes[1].getPosition().Y


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_summary_lists_frames_without_geometry_uno(ctx, doc):
    """Writer TextFrames have no draw-page position; shape_get_summary lists them without geometry."""
    body = doc.getText()
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("Width", 2000)
    frame.setPropertyValue("Height", 1000)
    body.insertTextContent(body.getStart(), frame, False)
    frame.setName("Frame1")

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    rect = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=4000,
        y=2000,
        width=2000,
        height=1500,
    )
    assert rect["status"] == "ok", rect

    summary = GetDrawSummary().execute(tctx)
    assert summary["status"] == "ok", summary
    rows = summary["shapes"]
    frame_rows = [r for r in rows if r["type"] == "FrameShape"]
    rect_rows = [r for r in rows if r["type"] != "FrameShape"]
    assert len(frame_rows) == 1, rows
    assert frame_rows[0]["name"] == "Frame1"
    for key in ("x", "y", "width", "height"):
        assert key not in frame_rows[0]
    assert len(rect_rows) == 1, rows
    for key in ("x", "y", "width", "height"):
        assert key in rect_rows[0]


def _assert_polygon_placement(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="poly_closed",
        points=[[1000, 1000], [5000, 1000], [3000, 4000]],
        line_style="none",
    )
    assert res["status"] == "ok", res
    summary = GetDrawSummary().execute(tctx, match="poly_closed")
    assert len(summary["shapes"]) == 1
    row = summary["shapes"][0]
    assert "text" not in row
    assert abs(row["x"] - 1000) <= 1 and abs(row["y"] - 1000) <= 1, row
    bbox = row["bbox"]
    assert abs(bbox["x"] - 1000) <= 10 and abs(bbox["y"] - 1000) <= 10, bbox
    assert abs(bbox["width"] - 4000) <= 10 and abs(bbox["height"] - 3000) <= 10, bbox

    if doc_type == "writer":
        page = DrawBridge(doc).get_pages().getByIndex(0)
        shape = settled_shape(page, res["index"])
        frame = shape.getPropertyValue("FrameRect")
        lm = PageGetInfo().execute(tctx)["margins"]["left"]
        assert abs((frame.X - lm) - 1501) <= 2

    open_res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        closed=False,
        name="poly_open",
        points=[[1000, 1000], [3000, 2000], [4000, 1500]],
    )
    assert open_res["status"] == "ok", open_res
    open_row = GetDrawSummary().execute(tctx, match="poly_open")["shapes"][0]
    assert "PolyLineShape" in open_row["type"]
    assert "text" not in open_row
    assert abs(open_row["x"] - 1000) <= 1 and abs(open_row["y"] - 1000) <= 1, open_row

    # Adjacent filled polygons with line_style='none' keep LineStyle NONE (even with line_color/line_width),
    # do not pad bbox by line_width (only LO's inherent RecalcBoundRect margin: <=3 Draw, <=6 Writer),
    # and round-trip shared integer vertices (including y=2500 and [3137, 2917]) with zero drift.
    pts_a = [[1000, 1000], [5000, 1000], [3137, 2500]]
    pts_b = [[1000, 2500], [3137, 2500], [3137, 2917]]
    pts_c = [[3137, 2500], [5000, 2500], [3137, 2917]]
    page = DrawBridge(doc).get_pages().getByIndex(0)
    adj_a = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="adj_a",
        points=pts_a,
        fill_color="#FF0000",
        line_style="none",
    )
    adj_b = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="adj_b",
        points=pts_b,
        fill_color="#00FF00",
        line_color="#0000FF",
        line_width=200,
        line_style="none",
    )
    adj_c = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="adj_c",
        points=pts_c,
        fill_color="#0000FF",
        line_style="none",
    )
    for adj_res in (adj_a, adj_b, adj_c):
        assert adj_res["status"] == "ok", adj_res
    shape_a = settled_shape(page, adj_a["index"])
    shape_b = settled_shape(page, adj_b["index"])
    shape_c = settled_shape(page, adj_c["index"])

    none_style = uno.Enum("com.sun.star.drawing.LineStyle", "NONE")
    for s_obj in (shape_a, shape_b, shape_c):
        assert s_obj.getPropertyValue("LineStyle") == none_style
    assert 'stroke="none"' in _export_shape_svg(ctx, shape_b)

    bbox_tol = 6 if doc_type == "writer" else 3
    assert abs(adj_b["bbox"]["width"] - 2137) <= bbox_tol, adj_b["bbox"]
    assert abs(adj_b["bbox"]["height"] - 417) <= bbox_tol, adj_b["bbox"]

    poly_a = [(p.X, p.Y) for p in shape_a.getPropertyValue("PolyPolygon")[0][:3]]
    poly_b = [(p.X, p.Y) for p in shape_b.getPropertyValue("PolyPolygon")[0][:3]]
    poly_c = [(p.X, p.Y) for p in shape_c.getPropertyValue("PolyPolygon")[0][:3]]
    # Shared vertices [3137, 2500] and [3137, 2917] match identically across all touching faces.
    assert poly_a[2] == poly_b[1] == poly_c[0], (poly_a, poly_b, poly_c)
    assert poly_b[2] == poly_c[2], (poly_b, poly_c)

    ox, oy = poly_a[0][0] - 1000, poly_a[0][1] - 1000
    assert [(x - ox, y - oy) for x, y in poly_a] == [tuple(p) for p in pts_a]
    assert [(x - ox, y - oy) for x, y in poly_b] == [tuple(p) for p in pts_b]
    assert [(x - ox, y - oy) for x, y in poly_c] == [tuple(p) for p in pts_c]
    if doc_type == "draw":
        assert (ox, oy) == (0, 0)
        assert shape_b.getPosition().Y == 2500
        row_b = GetDrawSummary().execute(tctx, match="adj_b")["shapes"][0]
        assert row_b["y"] == 2500, row_b


@native_test
@with_native_doc("writer", reuse=False)
def test_polygon_placement_writer_uno(ctx, doc):
    _assert_polygon_placement(ctx, doc, "writer")


@native_test
@with_native_doc("writer", reuse=False)
def test_polygon_points_edit_failure_keeps_position_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)

    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="keep",
        points=[[3000, 4000], [6000, 4000], [4500, 6000]],
    )
    assert res["status"] == "ok", res

    shape = settled_shape(page, res["index"])
    pos_before = shape.getPosition()
    poly_before = [(int(p.X), int(p.Y)) for p in shape.getPropertyValue("PolyPolygon")[0]]

    raised = False
    try:
        UpsertShape().execute(
            tctx,
            action="edit",
            index=res["index"],
            points=[[0, 0], [2**40, 0], [100, 100]],
        )
    except Exception:
        raised = True
    assert raised, "expected out-of-range point coordinate to raise"

    shape_after = settled_shape(page, res["index"])
    pos_after = shape_after.getPosition()
    poly_after = [(int(p.X), int(p.Y)) for p in shape_after.getPropertyValue("PolyPolygon")[0]]
    assert abs(int(pos_after.X) - int(pos_before.X)) <= 1, (pos_before, pos_after)
    assert abs(int(pos_after.Y) - int(pos_before.Y)) <= 1, (pos_before, pos_after)
    assert len(poly_after) == len(poly_before), (poly_before, poly_after)
    for (ax, ay), (bx, by) in zip(poly_after, poly_before):
        assert abs(ax - bx) <= 1 and abs(ay - by) <= 1, (poly_before, poly_after)


@native_test
@with_native_doc("writer", reuse=False)
def test_polygon_batch_placement_writer_uno(ctx, doc):
    """UpsertShapesMany under lockControllers() places adjacent polygons and a line at the same layout origin as single upserts."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)

    pts_a = [[1000, 1000], [5000, 1000], [3137, 2500]]
    pts_b = [[1000, 2500], [3137, 2500], [3137, 2917]]
    pts_c = [[3137, 2500], [5000, 2500], [3137, 2917]]

    single = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="polygon",
        name="single_ref",
        points=pts_a,
        fill_color="#FF0000",
        line_style="none",
    )
    assert single["status"] == "ok", single
    ref_shape = settled_shape(page, single["index"])
    ref_poly = [(p.X, p.Y) for p in ref_shape.getPropertyValue("PolyPolygon")[0][:3]]
    ox, oy = ref_poly[0][0] - 1000, ref_poly[0][1] - 1000

    batch = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "polygon", "name": "batch_a", "points": pts_a, "fill_color": "#FF0000", "line_style": "none"},
            {"action": "create", "shape_type": "polygon", "name": "batch_b", "points": pts_b, "fill_color": "#00FF00", "line_style": "none"},
            {"action": "create", "shape_type": "polygon", "name": "batch_c", "points": pts_c, "fill_color": "#0000FF", "line_style": "none"},
            {"action": "create", "shape_type": "line", "name": "batch_line", "x": 5000, "y": 3000, "width": -2000, "height": 0},
        ],
    )
    assert batch["status"] == "ok", batch
    by_name = {entry["name"]: settled_shape(page, entry["index"]) for entry in batch["shapes"]}

    poly_a = [(p.X, p.Y) for p in by_name["batch_a"].getPropertyValue("PolyPolygon")[0][:3]]
    poly_b = [(p.X, p.Y) for p in by_name["batch_b"].getPropertyValue("PolyPolygon")[0][:3]]
    poly_c = [(p.X, p.Y) for p in by_name["batch_c"].getPropertyValue("PolyPolygon")[0][:3]]
    poly_line = [(p.X, p.Y) for p in by_name["batch_line"].getPropertyValue("PolyPolygon")[0]]

    # Batch origin matches the single-upsert origin and shared vertices coincide identically.
    assert poly_a == ref_poly, (poly_a, ref_poly)
    assert poly_a[2] == poly_b[1] == poly_c[0], (poly_a, poly_b, poly_c)
    assert poly_b[2] == poly_c[2], (poly_b, poly_c)
    assert [(x - ox, y - oy) for x, y in poly_a] == [tuple(p) for p in pts_a]
    assert [(x - ox, y - oy) for x, y in poly_b] == [tuple(p) for p in pts_b]
    assert [(x - ox, y - oy) for x, y in poly_c] == [tuple(p) for p in pts_c]
    assert [(x - ox, y - oy) for x, y in poly_line] == [(5000, 3000), (3000, 3000)]

    rows = {row["name"]: row for row in GetDrawSummary().execute(tctx, match="batch_*")["shapes"]}
    expected_xy = {
        "batch_a": (1000, 1000),
        "batch_b": (1000, 2500),
        "batch_c": (3137, 2500),
        "batch_line": (3000, 3000),
    }
    for name, (ex, ey) in expected_xy.items():
        row = rows[name]
        assert abs(row["x"] - ex) <= 1 and abs(row["y"] - ey) <= 1, (name, row, (ex, ey))


@native_test
@with_native_doc("draw", reuse=False)
def test_polygon_placement_draw_uno(ctx, doc):
    _assert_polygon_placement(ctx, doc, "draw")


def _assert_rotated_bbox(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        x=1000,
        y=1000,
        width=4000,
        height=2000,
        rotation_angle=30,
    )
    assert res["status"] == "ok", res
    bbox = res["bbox"]
    assert bbox["width"] >= 4465, bbox
    cx = bbox["x"] + bbox["width"] / 2
    cy = bbox["y"] + bbox["height"] / 2
    assert abs(cx - 3000) <= 10 and abs(cy - 2000) <= 10, bbox


@native_test
@with_native_doc("writer", reuse=False)
def test_rotated_bbox_writer_uno(ctx, doc):
    _assert_rotated_bbox(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_rotated_bbox_draw_uno(ctx, doc):
    _assert_rotated_bbox(ctx, doc, "draw")


@native_test
@with_native_doc("writer", reuse=False)
def test_origin_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    info = PageGetInfo().execute(tctx)
    lm, tm = info["margins"]["left"], info["margins"]["top"]

    r_margin = UpsertShape().execute(tctx, action="create", shape_type="rectangle", origin="margin", x=0, y=0, width=1000, height=1000)
    r_page = UpsertShape().execute(tctx, action="create", shape_type="rectangle", origin="page", x=lm, y=tm, width=1000, height=1000)
    assert r_margin["status"] == "ok" and r_page["status"] == "ok"

    page = DrawBridge(doc).get_pages().getByIndex(0)
    f_margin = settled_shape(page, r_margin["index"]).getPropertyValue("FrameRect")
    f_page = settled_shape(page, r_page["index"]).getPropertyValue("FrameRect")
    assert abs(f_margin.X - f_page.X) <= 1 and abs(f_margin.Y - f_page.Y) <= 1


@native_test
@with_native_doc("draw", reuse=False)
def test_origin_draw_refuses_margin_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    before = ShapeCount().execute(tctx)["count"]
    err = UpsertShape().execute(tctx, action="create", shape_type="rectangle", origin="margin", x=0, y=0, width=1000, height=1000)
    assert err["status"] == "error" and err["code"] == "INVALID_PARAM"
    assert ShapeCount().execute(tctx)["count"] == before


@native_test
@with_native_doc("draw", reuse=False)
def test_triangle_alias_and_unknown_preset_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    tri = UpsertShape().execute(tctx, action="create", shape_type="triangle", name="tri", x=1000, y=1000, width=2000, height=2000)
    assert tri["status"] == "ok", tri
    row = GetDrawSummary().execute(tctx, match="tri")["shapes"][0]
    assert row["custom_shape_type"] == "isosceles-triangle"
    assert row["bbox"]["width"] > 0

    before = ShapeCount().execute(tctx)["count"]
    bad = UpsertShape().execute(tctx, action="create", shape_type="octogon", x=1000, y=1000, width=2000, height=2000)
    assert bad["status"] == "error" and bad["code"] == "INVALID_PARAM"
    assert ShapeCount().execute(tctx)["count"] == before


def _assert_z_order(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="z_base", x=1000, y=1000, width=1000, height=1000)
    back = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="z_back", z="back", x=1200, y=1200, width=1000, height=1000)
    assert back["index"] == 0
    page = DrawBridge(doc).get_pages().getByIndex(0)
    assert page.getByIndex(0).Name == "z_back"

    front = UpsertShape().execute(tctx, action="edit", name="z_back", z="front")
    assert front["index"] == page.getCount() - 1
    assert page.getByIndex(page.getCount() - 1).Name == "z_back"


@native_test
@with_native_doc("writer", reuse=False)
def test_z_order_writer_uno(ctx, doc):
    _assert_z_order(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_z_order_draw_uno(ctx, doc):
    _assert_z_order(ctx, doc, "draw")


def _assert_flip_in_place(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    res = UpsertShape().execute(tctx, action="create", shape_type="right-triangle", name="rt", x=1000, y=1000, width=2000, height=2000)
    assert res["status"] == "ok", res
    page = DrawBridge(doc).get_pages().getByIndex(0)
    before_frame = settled_shape(page, res["index"]).getPropertyValue("FrameRect")

    flipped = UpsertShape().execute(tctx, action="edit", name="rt", flip_h=True)
    assert flipped["status"] == "ok", flipped
    shape = settled_shape(page, flipped["index"])
    after_frame = shape.getPropertyValue("FrameRect")
    assert abs(before_frame.X - after_frame.X) <= 1 and abs(before_frame.Y - after_frame.Y) <= 1
    angle_before = int(shape.getPropertyValue("RotateAngle"))

    row = GetDrawSummary().execute(tctx, match="rt")["shapes"][0]
    assert row.get("flip_h") is True

    refused = UpsertShape().execute(tctx, action="edit", name="rt", rotation_angle=30, rotation_origin="top_left")
    assert refused["status"] == "error" and refused["code"] == "INVALID_PARAM", refused
    after_refusal = settled_shape(page, flipped["index"])
    refused_frame = after_refusal.getPropertyValue("FrameRect")
    assert abs(after_frame.X - refused_frame.X) <= 1 and abs(after_frame.Y - refused_frame.Y) <= 1
    assert int(after_refusal.getPropertyValue("RotateAngle")) == angle_before


@native_test
@with_native_doc("writer", reuse=False)
def test_flip_h_right_triangle_writer_uno(ctx, doc):
    _assert_flip_in_place(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_flip_h_right_triangle_draw_uno(ctx, doc):
    _assert_flip_in_place(ctx, doc, "draw")


def _assert_gradient_and_transparency(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="grad_box",
        x=1000,
        y=1000,
        width=3000,
        height=2000,
        gradient=["red", "green", "blue"],
        gradient_angle=45,
        transparency=40,
        line_color="black",
        line_style="none",
    )
    assert res["status"] == "ok", res
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = settled_shape(page, res["index"])
    grad = shape.getPropertyValue("FillGradient")
    assert len(grad.ColorStops) == 3
    assert grad.Angle == 450
    assert shape.getPropertyValue("FillTransparence") == 40
    assert shape.getPropertyValue("LineStyle").value == "NONE"


@native_test
@with_native_doc("writer", reuse=False)
def test_gradient_and_transparency_writer_uno(ctx, doc):
    _assert_gradient_and_transparency(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_gradient_and_transparency_draw_uno(ctx, doc):
    _assert_gradient_and_transparency(ctx, doc, "draw")


@native_test
@with_native_doc("writer", reuse=False)
def test_upsert_many_writer_undo_and_rollback_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    base = ShapeCount().execute(tctx)["count"]
    batch = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "b1", "x": 1000, "y": 1000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "rectangle", "name": "b2", "x": 2500, "y": 1000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "rectangle", "name": "b3", "x": 4000, "y": 1000, "width": 1000, "height": 1000},
        ],
    )
    assert batch["status"] == "ok", batch
    assert ShapeCount().execute(tctx)["count"] == base + 3
    titles_before_undo = undo_titles(doc)
    doc.getUndoManager().undo()
    assert ShapeCount().execute(tctx)["count"] == base, f"before={titles_before_undo} after={undo_titles(doc)}"

    fail_batch = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "f1", "x": 1000, "y": 1000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "rectangle", "name": "f2", "x": 2500, "y": 1000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "octogon", "name": "f3", "x": 4000, "y": 1000, "width": 1000, "height": 1000},
        ],
    )
    assert fail_batch["status"] == "error"
    assert ShapeCount().execute(tctx)["count"] == base


def _assert_delete_many_undo(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="d_1", x=1000, y=1000, width=1000, height=1000)
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="d_2", x=2500, y=1000, width=1000, height=1000)
    count_before = ShapeCount().execute(tctx)["count"]
    deleted = DeleteShapesMany().execute(tctx, match="d_*")
    assert deleted["status"] == "ok" and deleted["deleted"] == 2
    assert ShapeCount().execute(tctx)["count"] == count_before - 2
    doc.getUndoManager().undo()
    assert ShapeCount().execute(tctx)["count"] == count_before


@native_test
@with_native_doc("writer", reuse=False)
def test_delete_many_writer_uno(ctx, doc):
    _assert_delete_many_undo(ctx, doc, "writer")

    # Writer pictures are refused by shape_delete_many.
    path = logo_32_path()
    assert path is not None
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    graphic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    graphic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(path))
    graphic.setName("pic_del_refuse")
    doc.getText().insertTextContent(doc.getText().getStart(), graphic, False)
    err = DeleteShapesMany().execute(tctx, match="pic_del_refuse")
    assert err["status"] == "error" and err["code"] == "INVALID_PARAM"


@native_test
@with_native_doc("draw", reuse=False)
def test_delete_many_draw_uno(ctx, doc):
    _assert_delete_many_undo(ctx, doc, "draw")


@native_test
@with_native_doc("draw", reuse=False)
def test_group_match_name_ungroup_and_nested_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="sky_a", x=1000, y=1000, width=1000, height=1000)
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="sky_b", x=2500, y=1000, width=1000, height=1000)
    UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="other_c", x=4000, y=1000, width=1000, height=1000)

    taken = GroupShapes().execute(tctx, match="sky_*", name="other_c")
    assert taken["status"] == "error" and taken["code"] == "INVALID_PARAM"

    grp = GroupShapes().execute(tctx, match="sky_*", name="sky")
    assert grp["status"] == "ok" and grp["name"] == "sky"
    assert ShapeCount().execute(tctx, match="sky_*")["count"] == 2

    # Nested group check: group 'sky' with 'other_c', then verify dotted index resolves.
    outer = GroupShapes().execute(tctx, indices=["sky", "other_c"], name="outer")
    assert outer["status"] == "ok", outer
    page = DrawBridge(doc).get_pages().getByIndex(0)
    addr, found, _p, err = find_shape_on_page(page, name="sky_a")
    assert err is None and isinstance(addr, str) and "." in addr and found is not None

    # Ungroup outer, then ungroup sky.
    un_outer = UngroupShape().execute(tctx, name="outer")
    assert un_outer["status"] == "ok" and set(un_outer["names"]) == {"sky", "other_c"}
    un_sky = UngroupShape().execute(tctx, name="sky")
    assert un_sky["status"] == "ok" and set(un_sky["names"]) == {"sky_a", "sky_b"}


@native_test
@with_native_doc("writer", reuse=False)
def test_page_get_info_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    info_m = PageGetInfo().execute(tctx, origin="margin", fit_width=16, fit_height=9)
    assert info_m["status"] == "ok", info_m
    p, m = info_m["paper"], info_m["margins"]
    assert info_m["printable"] == {"x": 0, "y": 0, "width": p["width"] - m["left"] - m["right"], "height": p["height"] - m["top"] - m["bottom"]}
    fit = info_m["fit"]
    assert fit["x"] >= 0 and fit["y"] >= 0
    assert fit["x"] + fit["width"] <= info_m["printable"]["width"]
    assert fit["y"] + fit["height"] <= info_m["printable"]["height"]

    info_p = PageGetInfo().execute(tctx, origin="page")
    assert info_p["printable"]["x"] == m["left"] and info_p["printable"]["y"] == m["top"]


@native_test
@with_native_doc("draw", reuse=False)
def test_page_get_info_draw_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    info = PageGetInfo().execute(tctx, fit_width=4, fit_height=3)
    assert info["status"] == "ok", info
    assert info["origin"] == "page"
    assert info["fit"]["width"] <= info["printable"]["width"]
    assert info["fit"]["height"] <= info["printable"]["height"]


@native_test
@with_native_doc("draw", reuse=False)
def test_failed_preset_draw_cleanup_leaves_no_undo_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    before = ShapeCount().execute(tctx)["count"]
    err = UpsertShape().execute(tctx, action="create", shape_type="octogon", x=1000, y=1000, width=2000, height=2000)
    assert err["status"] == "error" and err["code"] == "INVALID_PARAM"
    assert ShapeCount().execute(tctx)["count"] == before
    um = doc.getUndoManager()
    if um.isUndoPossible():
        um.undo()
    assert ShapeCount().execute(tctx)["count"] == before


@native_test
@with_native_doc("writer", reuse=False)
def test_z_order_front_with_writer_textbox_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    tb = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="tb_box", x=1000, y=1000, width=2000, height=1500)
    assert tb["status"] == "ok", tb
    page = DrawBridge(doc).get_pages().getByIndex(0)
    tb_shape = settled_shape(page, tb["index"])
    tb_shape.setPropertyValue("TextBox", True)

    front = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="front_box", z="front", x=1500, y=1200, width=2000, height=1500)
    assert front["status"] == "ok", front
    assert front["index"] == page.getCount() - 1
    assert page.getByIndex(page.getCount() - 1).Name == "front_box"
    assert page.getByIndex(0).Name == "tb_box"


def _assert_polygon_create_rotation(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    pts = [[1000, 1000], [6000, 1000], [3000, 4000]]
    created_rot = UpsertShape().execute(tctx, action="create", shape_type="polygon", points=pts, rotation_angle=90)
    assert created_rot["status"] == "ok", created_rot

    created_plain = UpsertShape().execute(tctx, action="create", shape_type="polygon", points=pts)
    assert created_plain["status"] == "ok", created_plain
    edited_rot = UpsertShape().execute(tctx, action="edit", name=created_plain["name"], rotation_angle=90)
    assert edited_rot["status"] == "ok", edited_rot

    a_box = created_rot["bbox"]
    b_box = edited_rot["bbox"]
    assert abs(a_box["width"] - b_box["width"]) <= 5, f"{doc_type}: a={a_box!r} b={b_box!r}"
    assert abs(a_box["height"] - b_box["height"]) <= 5, f"{doc_type}: a={a_box!r} b={b_box!r}"

    row = GetDrawSummary().execute(tctx, match=created_rot["name"])["shapes"][0]
    assert "rotation_angle" not in row, row
    assert abs(row["width"] - 3000) <= 5 and abs(row["height"] - 5000) <= 5, row


@native_test
@with_native_doc("draw", reuse=False)
def test_polygon_create_rotation_draw_uno(ctx, doc):
    _assert_polygon_create_rotation(ctx, doc, "draw")


@native_test
@with_native_doc("writer", reuse=False)
def test_polygon_create_rotation_writer_uno(ctx, doc):
    _assert_polygon_create_rotation(ctx, doc, "writer")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_delete_many_refuses_grouped_text_box_before_removing_plain_child_uno(ctx, doc):
    from tests.writer.docx_objects_fixture import build_grouped_text_boxes

    reloaded, docx_path = build_grouped_text_boxes(ctx, doc, anchor_type=AT_PARAGRAPH)
    page = None
    group = None
    rect = None
    try:
        tctx = ToolContext(doc=reloaded, ctx=ctx, doc_type="writer", services=None, caller="test")
        page = reloaded.getDrawPage()
        group = page.getByIndex(0)
        rect = reloaded.createInstance("com.sun.star.drawing.RectangleShape")
        rect.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", 1000, 1000))
        rect.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 1000, 1000))
        rect.Name = "plain_child"
        group.add(rect)
        plain_idx = next(i for i in range(group.getCount()) if group.getByIndex(i).Name == "plain_child")

        res = DeleteShapesMany().execute(tctx, indices=[f"0.{plain_idx}", "0.0"])
        assert res["status"] == "error", res
        assert res["code"] == "TEXT_BOX_IN_GROUP", res
        assert group.getCount() == 3
        assert any(group.getByIndex(i).Name == "plain_child" for i in range(group.getCount()))
    finally:
        rect = None
        group = None
        page = None
        try:
            close_scratch_document(reloaded)
        except Exception:
            pass
        if os.path.exists(docx_path):
            os.unlink(docx_path)


@native_test
@with_native_doc("draw", reuse=False)
def test_delete_many_skips_members_when_group_also_matched_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    for name, x in (("icon_a", 1000), ("icon_b", 4000)):
        r = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name=name, x=x, y=1000, width=1500, height=1500)
        assert r["status"] == "ok", r
    grp = GroupShapes().execute(tctx, indices=[0, 1], name="icon_grp")
    assert grp["status"] == "ok", grp
    r_c = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="icon_c", x=7000, y=1000, width=1500, height=1500)
    assert r_c["status"] == "ok", r_c

    del_res = DeleteShapesMany().execute(tctx, match="icon_*")
    assert del_res["status"] == "ok", del_res
    assert del_res["deleted"] == 2
    assert "warnings" not in del_res

    doc.getUndoManager().undo()
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shapes = settled_shapes(page)
    assert len(shapes) == 2
    restored_grp = next(s for s in shapes if s.Name == "icon_grp")
    assert restored_grp.getCount() == 2


@native_test
@with_native_doc("draw", reuse=False)
def test_upsert_many_updates_indices_after_z_reorder_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    res = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "shape_a", "x": 1000, "y": 1000, "width": 2000, "height": 1500},
            {"action": "create", "shape_type": "rectangle", "name": "shape_b", "x": 2000, "y": 2000, "width": 2000, "height": 1500, "z": "back"},
        ],
    )
    assert res["status"] == "ok", res
    assert not doc.hasControllersLocked()
    page = DrawBridge(doc).get_pages().getByIndex(0)
    for entry in res["shapes"]:
        assert page.getByIndex(entry["index"]).Name == entry["name"]


@native_test
@with_native_doc("writer", reuse=False)
def test_upsert_many_duplicate_name_rename_reports_tracked_index_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    for x in (1000, 3000):
        r = UpsertShape().execute(tctx, action="create", shape_type="rectangle", x=x, y=1000, width=1500, height=1500)
        assert r["status"] == "ok", r
    page = DrawBridge(doc).get_pages().getByIndex(0)
    page.getByIndex(0).Name = "Dup"
    page.getByIndex(1).Name = "Dup"

    res = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "edit", "index": 1, "x": 4500},
            {"action": "edit", "index": 1, "name": "Renamed"},
        ],
    )
    assert res["status"] == "ok", res
    assert res["shapes"][0]["index"] == 1
    assert page.getByIndex(res["shapes"][0]["index"]).Name == "Renamed"


@native_test
@with_native_doc("draw", reuse=False)
def test_upsert_many_auto_name_uses_batch_cache_after_rename_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    r = UpsertShape().execute(tctx, action="create", shape_type="rectangle", x=1000, y=1000, width=1000, height=1000)
    assert r["status"] == "ok", r
    assert r["name"] == "Shape1"

    res = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "edit", "index": 0, "name": "Renamed"},
            {"action": "create", "shape_type": "rectangle", "x": 4000, "y": 1000, "width": 1000, "height": 1000},
        ],
    )
    assert res["status"] == "ok", res
    assert res["shapes"][1]["name"] == "Shape2"
    page = DrawBridge(doc).get_pages().getByIndex(0)
    for entry in res["shapes"]:
        assert page.getByIndex(entry["index"]).Name == entry["name"]


@native_test
@with_native_doc("draw", reuse=False)
def test_group_match_ignores_existing_group_members_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    for name, x in (("icon_a", 1000), ("icon_b", 3000)):
        r = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name=name, x=x, y=1000, width=1500, height=1500)
        assert r["status"] == "ok", r
    grp = GroupShapes().execute(tctx, indices=[0, 1], name="grp")
    assert grp["status"] == "ok", grp
    for name, x in (("icon_c", 5000), ("icon_d", 7000)):
        r = UpsertShape().execute(tctx, action="create", shape_type="rectangle", name=name, x=x, y=1000, width=1500, height=1500)
        assert r["status"] == "ok", r

    res = GroupShapes().execute(tctx, match="icon_*")
    assert res["status"] == "ok", res
    page = DrawBridge(doc).get_pages().getByIndex(0)
    assert page.getByIndex(res["index"]).getCount() == 2


def _assert_rotation_origin(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    r1 = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="arm",
        x=6000,
        y=5000,
        width=4000,
        height=2000,
        rotation_angle=90,
        rotation_origin="top_left",
    )
    assert r1["status"] == "ok", r1
    b1 = r1["bbox"]
    assert abs(b1["x"] - 6000) <= 120 and abs(b1["y"] - 1000) <= 120, b1
    assert abs(b1["width"] - 2000) <= 120 and abs(b1["height"] - 4000) <= 120, b1

    r1_edit = UpsertShape().execute(
        tctx,
        action="edit",
        name="arm",
        rotation_angle=180,
        rotation_origin="top_left",
    )
    assert r1_edit["status"] == "ok", r1_edit
    b1e = r1_edit["bbox"]
    assert abs(b1e["x"] - 2000) <= 120 and abs(b1e["y"] - 3000) <= 120, b1e
    assert abs(b1e["width"] - 4000) <= 120 and abs(b1e["height"] - 2000) <= 120, b1e

    row = GetDrawSummary().execute(tctx, match="arm")["shapes"][0]
    assert abs(row["x"] - 2000) <= 5 and abs(row["y"] - 3000) <= 5, row
    assert abs(row["width"] - 4000) <= 5 and abs(row["height"] - 2000) <= 5, row
    assert row["rotation_angle"] == 180, row

    r2 = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="pivot_pt",
        x=12000,
        y=5000,
        width=4000,
        height=2000,
        rotation_angle=90,
        rotation_origin=[12000, 7000],
    )
    assert r2["status"] == "ok", r2
    b2 = r2["bbox"]
    assert abs(b2["x"] - 10000) <= 120 and abs(b2["y"] - 3000) <= 120, b2
    assert abs(b2["width"] - 2000) <= 120 and abs(b2["height"] - 4000) <= 120, b2


@native_test
@with_native_doc("writer", reuse=False)
def test_rotation_origin_writer_uno(ctx, doc):
    _assert_rotation_origin(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_rotation_origin_draw_uno(ctx, doc):
    _assert_rotation_origin(ctx, doc, "draw")


def _assert_rotated_summary_and_edit(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="rot30",
        x=1000,
        y=1000,
        width=4000,
        height=2000,
        rotation_angle=30,
    )
    assert created["status"] == "ok", created
    bbox0 = created["bbox"]

    row = GetDrawSummary().execute(tctx, match="rot30")["shapes"][0]
    assert abs(row["x"] - 1000) <= 3 and abs(row["y"] - 1000) <= 3, row
    assert abs(row["width"] - 4000) <= 3 and abs(row["height"] - 2000) <= 3, row
    assert row["rotation_angle"] == 30, row

    rt = UpsertShape().execute(
        tctx,
        action="edit",
        name="rot30",
        x=row["x"],
        y=row["y"],
        width=row["width"],
        height=row["height"],
    )
    assert rt["status"] == "ok", rt
    assert abs(rt["bbox"]["x"] - bbox0["x"]) <= 3 and abs(rt["bbox"]["y"] - bbox0["y"]) <= 3, (bbox0, rt["bbox"])
    assert abs(rt["bbox"]["width"] - bbox0["width"]) <= 3 and abs(rt["bbox"]["height"] - bbox0["height"]) <= 3

    moved = UpsertShape().execute(tctx, action="edit", name="rot30", x=2000)
    assert moved["status"] == "ok", moved
    assert abs((moved["bbox"]["x"] - bbox0["x"]) - 1000) <= 3, (bbox0, moved["bbox"])
    assert abs(moved["bbox"]["y"] - bbox0["y"]) <= 3, (bbox0, moved["bbox"])

    resized = UpsertShape().execute(tctx, action="edit", name="rot30", width=5000)
    assert resized["status"] == "ok", resized
    row2 = GetDrawSummary().execute(tctx, match="rot30")["shapes"][0]
    assert abs(row2["x"] - 2000) <= 3 and abs(row2["width"] - 5000) <= 3, row2


@native_test
@with_native_doc("writer", reuse=False)
def test_rotated_summary_and_edit_writer_uno(ctx, doc):
    _assert_rotated_summary_and_edit(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_rotated_summary_and_edit_draw_uno(ctx, doc):
    _assert_rotated_summary_and_edit(ctx, doc, "draw")


def _assert_flipped_rotated_size_edit(ctx, doc, doc_type: str) -> None:
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    um = doc.getUndoManager()
    cases = [
        ("fh_r30", {"flip_h": True, "rotation_angle": 30}),
        ("fv_r30", {"flip_v": True, "rotation_angle": 30}),
        ("fhv_r30", {"flip_h": True, "flip_v": True, "rotation_angle": 30}),
        ("fv_r0", {"flip_v": True}),
    ]
    for name, extra in cases:
        created = UpsertShape().execute(
            tctx,
            action="create",
            shape_type="right-triangle",
            name=name,
            x=5000,
            y=5000,
            width=4000,
            height=2000,
            **extra,
        )
        assert created["status"] == "ok", (doc_type, name, created)
        before = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        assert abs(before["x"] - 5000) <= 3 and abs(before["y"] - 5000) <= 3, (doc_type, name, "create", before)
        resized = UpsertShape().execute(tctx, action="edit", name=name, width=5000, height=3000)
        assert resized["status"] == "ok", (doc_type, name, resized)
        row = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        assert abs(row["x"] - before["x"]) <= 3 and abs(row["y"] - before["y"]) <= 3, (doc_type, name, before, row)
        assert abs(row["width"] - 5000) <= 3 and abs(row["height"] - 3000) <= 3, (doc_type, name, row)

        um.undo()
        undone = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        assert abs(undone["x"] - before["x"]) <= 3 and abs(undone["y"] - before["y"]) <= 3, (doc_type, name, "undo", before, undone)
        assert abs(undone["width"] - 4000) <= 3 and abs(undone["height"] - 2000) <= 3, (doc_type, name, "undo", undone)

        um.redo()
        redone = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        assert abs(redone["x"] - before["x"]) <= 3 and abs(redone["y"] - before["y"]) <= 3, (doc_type, name, "redo", before, redone)
        assert abs(redone["width"] - 5000) <= 3 and abs(redone["height"] - 3000) <= 3, (doc_type, name, "redo", redone)

    before_move = GetDrawSummary().execute(tctx, match="fhv_r30")["shapes"][0]
    moved = UpsertShape().execute(tctx, action="edit", name="fhv_r30", x=8000, y=7000)
    assert moved["status"] == "ok", (doc_type, moved)
    row_moved = GetDrawSummary().execute(tctx, match="fhv_r30")["shapes"][0]
    assert abs(row_moved["x"] - 8000) <= 3 and abs(row_moved["y"] - 7000) <= 3, (doc_type, row_moved)

    um.undo()
    move_undone = GetDrawSummary().execute(tctx, match="fhv_r30")["shapes"][0]
    assert abs(move_undone["x"] - before_move["x"]) <= 3 and abs(move_undone["y"] - before_move["y"]) <= 3, (doc_type, "move_undo", before_move, move_undone)
    um.redo()
    move_redone = GetDrawSummary().execute(tctx, match="fhv_r30")["shapes"][0]
    assert abs(move_redone["x"] - 8000) <= 3 and abs(move_redone["y"] - 7000) <= 3, (doc_type, "move_redo", move_redone)

    undo_cases = [
        ("rot_fh", {"flip_h": True, "rotation_angle": 30}, {"rotation_angle": 70}),
        ("rot_fv", {"flip_v": True, "rotation_angle": 30}, {"rotation_angle": 70}),
        ("rot_fhv", {"flip_h": True, "flip_v": True, "rotation_angle": 30}, {"rotation_angle": 70}),
        ("plain_fv", {}, {"width": 5000, "height": 3000, "flip_v": True}),
    ]
    for name, create_extra, edit_extra in undo_cases:
        created = UpsertShape().execute(
            tctx,
            action="create",
            shape_type="right-triangle",
            name=name,
            x=5000,
            y=5000,
            width=4000,
            height=2000,
            **create_extra,
        )
        assert created["status"] == "ok", (doc_type, name, created)
        before = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        edited = UpsertShape().execute(tctx, action="edit", name=name, **edit_extra)
        assert edited["status"] == "ok", (doc_type, name, edited)
        after = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        # Writer rounding moves a rotated box by up to 5.
        assert abs(after["x"] - before["x"]) <= 6 and abs(after["y"] - before["y"]) <= 6, (doc_type, name, "edit", before, after)

        um.undo()
        undone = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        for key in ("x", "y", "width", "height"):
            assert abs(undone[key] - before[key]) <= 3, (doc_type, name, "undo", key, before, undone)
        assert undone.get("rotation_angle", 0) == before.get("rotation_angle", 0), (doc_type, name, "undo_angle", before, undone)

        um.redo()
        redone = GetDrawSummary().execute(tctx, match=name)["shapes"][0]
        for key in ("x", "y", "width", "height"):
            assert abs(redone[key] - after[key]) <= 3, (doc_type, name, "redo", key, after, redone)
        assert redone.get("rotation_angle", 0) == after.get("rotation_angle", 0), (doc_type, name, "redo_angle", after, redone)


@native_test
@with_native_doc("draw", reuse=False)
def test_flipped_rotated_size_edit_draw_uno(ctx, doc):
    _assert_flipped_rotated_size_edit(ctx, doc, "draw")


@native_test
@with_native_doc("calc", reuse=False)
def test_flipped_rotated_size_edit_calc_uno(ctx, doc):
    _assert_flipped_rotated_size_edit(ctx, doc, "calc")


@native_test
@with_native_doc("writer", reuse=False)
def test_flipped_rotated_size_edit_writer_uno(ctx, doc):
    _assert_flipped_rotated_size_edit(ctx, doc, "writer")
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    mate = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="grp_mate",
        x=12000,
        y=5000,
        width=2000,
        height=2000,
    )
    assert mate["status"] == "ok", mate
    grouped = GroupShapes().execute(tctx, indices=["fv_r0", "grp_mate"], name="fv_grp")
    assert grouped["status"] == "ok", grouped
    page = DrawBridge(doc).get_pages().getByIndex(0)
    _, child, _, find_err = find_shape_on_page(page, name="fv_r0")
    assert not find_err and child is not None, find_err
    before = shape_geometry(child)
    assert before is not None
    resized = UpsertShape().execute(tctx, action="edit", name="fv_r0", width=6000, height=4000)
    assert resized["status"] == "ok", resized
    _, child, _, find_err = find_shape_on_page(page, name="fv_r0")
    assert not find_err and child is not None, find_err
    after = shape_geometry(child)
    assert after is not None
    assert abs(after["x"] - before["x"]) <= 3 and abs(after["y"] - before["y"]) <= 3, (before, after)


@native_test
@with_native_doc("writer", reuse=False)
def test_upsert_many_batch_and_group_by_name_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    base = ShapeCount().execute(tctx)["count"]

    items = [
        {
            "action": "create",
            "shape_type": "right-triangle",
            "name": f"tri_{i}",
            "x": 1000 + (i % 5) * 1600,
            "y": 1000 + (i // 5) * 1600,
            "width": 1400,
            "height": 1400,
            **({"text": "Label"} if i == 2 else {}),
            **({"rotation_angle": 30} if i == 4 else {}),
            **({"z": "back"} if i == 7 else {}),
        }
        for i in range(10)
    ]
    batch = UpsertShapesMany().execute(tctx, shapes=items)
    assert batch["status"] == "ok", batch
    assert not doc.hasControllersLocked()
    names = [entry["name"] for entry in batch["shapes"]]
    assert len(set(names)) == 10

    page = DrawBridge(doc).get_pages().getByIndex(0)
    for entry in batch["shapes"]:
        live = page.getByIndex(entry["index"])
        assert live.Name == entry["name"]
        live_bbox = shape_bbox(live, writer=True)
        assert live_bbox is not None, (entry["name"], entry["bbox"], live_bbox)
        # Writer stores geometry in twips and BoundRect converts to 1/100 mm, so allow
        # 1 unit for readback rounding; rotated tri_4 pins the post-layout refresh in
        # UpsertShapesMany (~250 units off pre-layout).
        assert all(
            abs(entry["bbox"][k] - live_bbox[k]) <= 1
            for k in ("x", "y", "width", "height")
        ), (entry["name"], entry["bbox"], live_bbox)

    # Duplicate explicit Name inside the same batch fails via the name cache, rolls back, and unlocks.
    dup_batch = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "dup_in_batch", "x": 1000, "y": 5000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "rectangle", "name": "dup_in_batch", "x": 2500, "y": 5000, "width": 1000, "height": 1000},
        ],
    )
    assert dup_batch["status"] == "error", dup_batch
    assert not doc.hasControllersLocked()
    assert ShapeCount().execute(tctx)["count"] == base + 10

    # Align and distribute by Name, then group the whole batch by Name.
    align_res = AlignShapes().execute(tctx, indices=names[:3], alignment="top")
    assert align_res["status"] == "ok", align_res
    dist_res = DistributeShapes().execute(tctx, indices=names[:4], axis="horizontal")
    assert dist_res["status"] == "ok", dist_res

    grp = GroupShapes().execute(tctx, indices=names, name="tri_group")
    assert grp["status"] == "ok" and grp["name"] == "tri_group", grp
    assert page.getByIndex(grp["index"]).getCount() == 10

    # Delete a small batch by Name.
    extra = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "del_a", "x": 1000, "y": 7000, "width": 1000, "height": 1000},
            {"action": "create", "shape_type": "rectangle", "name": "del_b", "x": 2500, "y": 7000, "width": 1000, "height": 1000},
        ],
    )
    assert extra["status"] == "ok", extra
    del_res = DeleteShapesMany().execute(tctx, indices=["del_a", "del_b"])
    assert del_res["status"] == "ok" and del_res["deleted"] == 2, del_res
    assert ShapeCount().execute(tctx)["count"] == base + 1


@native_test
@with_native_doc("writer", reuse=False)
def test_single_upsert_create_index_names_and_zero_rotation_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    base = ShapeCount().execute(tctx)["count"]

    # Unnamed single creates report the new end slot and unique Writer-assigned Names.
    first = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        x=1000,
        y=1000,
        width=1500,
        height=1000,
    )
    assert first["status"] == "ok", first
    assert first["index"] == base
    assert first["shape_count_after"] == base + 1
    assert first["name"]
    live_first = settled_shape(page, first["index"])
    assert live_first.Name == first["name"]

    second = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="ellipse",
        x=3000,
        y=1000,
        width=1500,
        height=1000,
        rotation_angle=0,
    )
    assert second["status"] == "ok", second
    assert second["index"] == base + 1
    assert second["shape_count_after"] == base + 2
    assert second["name"] and second["name"] != first["name"]
    live_second = settled_shape(page, second["index"])
    assert live_second.Name == second["name"]
    assert live_second.getPropertyValue("RotateAngle") == 0

    # Explicit unique Name succeeds; duplicate explicit Name is rejected.
    named = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="single_explicit",
        x=5000,
        y=1000,
        width=1500,
        height=1000,
        rotation_angle=45,
    )
    assert named["status"] == "ok", named
    assert named["index"] == base + 2
    assert named["shape_count_after"] == base + 3
    assert named["name"] == "single_explicit"
    live_named = settled_shape(page, named["index"])
    assert live_named.Name == "single_explicit"

    dup = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="single_explicit",
        x=7000,
        y=1000,
        width=1500,
        height=1000,
    )
    assert dup["status"] == "error" and dup["code"] == "INVALID_PARAM", dup
    assert ShapeCount().execute(tctx)["count"] == base + 3

    # Editing a rotated shape to rotation_angle=0 still clears the rotation.
    cleared = UpsertShape().execute(tctx, action="edit", name="single_explicit", rotation_angle=0)
    assert cleared["status"] == "ok", cleared
    assert live_named.getPropertyValue("RotateAngle") == 0

    # Create with explicit z='back' lands at slot 0; a following create without z appends at the end.
    back = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="single_back",
        x=1000,
        y=3000,
        width=1500,
        height=1000,
        z="back",
    )
    assert back["status"] == "ok", back
    assert back["index"] == 0
    assert back["shape_count_after"] == base + 4
    live_back = settled_shape(page, 0)
    assert live_back.Name == "single_back"

    tail = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        x=3000,
        y=3000,
        width=1500,
        height=1000,
    )
    assert tail["status"] == "ok", tail
    assert tail["index"] == base + 4
    assert tail["shape_count_after"] == base + 5
    live_tail = settled_shape(page, tail["index"])
    assert live_tail.Name == tail["name"]


@native_test
@with_native_doc("writer", reuse=False)
def test_single_upsert_create_one_undo_writer_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    base = ShapeCount().execute(tctx)["count"]
    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="single_undo_box",
        x=1000,
        y=1000,
        width=2000,
        height=1500,
        text="Hello",
        fill_color="#336699",
    )
    assert created["status"] == "ok", created
    assert ShapeCount().execute(tctx)["count"] == base + 1
    titles_before = undo_titles(doc)
    doc.getUndoManager().undo()
    assert ShapeCount().execute(tctx)["count"] == base, f"before={titles_before} after={undo_titles(doc)}"


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_upsert_line_color_preserves_dashed_outline_uno(ctx, doc):
    """Editing line_color keeps LineStyle.DASH and only turns LineStyle.NONE to SOLID."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    created = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        x=1000,
        y=1000,
        width=3000,
        height=2000,
        line_color="#0000FF",
        line_width=100,
    )
    assert created.get("status") == "ok", created
    shape = settled_shape(page, created["index"])
    dash_style = uno.Enum("com.sun.star.drawing.LineStyle", "DASH")
    none_style = uno.Enum("com.sun.star.drawing.LineStyle", "NONE")
    solid_style = uno.Enum("com.sun.star.drawing.LineStyle", "SOLID")
    shape.setPropertyValue("LineStyle", dash_style)

    edited = upsert.execute(tctx, action="edit", page=0, index=created["index"], line_color="#ff0000")
    assert edited.get("status") == "ok", edited
    assert shape.getPropertyValue("LineColor") == 0xFF0000
    assert shape.getPropertyValue("LineStyle") == dash_style

    shape.setPropertyValue("LineStyle", none_style)
    re_enabled = upsert.execute(tctx, action="edit", page=0, index=created["index"], line_color="#00ff00")
    assert re_enabled.get("status") == "ok", re_enabled
    assert shape.getPropertyValue("LineColor") == 0x00FF00
    assert shape.getPropertyValue("LineStyle") == solid_style


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_create_undo_removes_and_redo_restores_geometry_uno(ctx, doc):
    """Single shape_upsert create on Impress removes the shape on undo and restores geometry on redo."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    base = page.getCount()
    um = doc.getUndoManager()
    um.clear()

    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        name="UndoBox",
        x=2500,
        y=3500,
        width=4000,
        height=2200,
        text="Hello",
    )
    assert created.get("status") == "ok", created
    assert page.getCount() == base + 1
    titles = undo_titles(doc)
    assert titles is not None and len(titles) == 1, titles

    um.undo()
    assert page.getCount() == base

    um.redo()
    assert page.getCount() == base + 1
    restored = settled_shape(page, base)
    assert restored.Name == "UndoBox"
    assert restored.getString() == "Hello"
    pos = restored.getPosition()
    size = restored.getSize()
    assert (pos.X, pos.Y) == (2500, 3500)
    assert (size.Width, size.Height) == (4000, 2200)


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_create_undo_survives_cancelled_close_uno(ctx, doc):
    """A cancelled close (controller.suspend True then False) must leave shape-insert undo working."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    base = page.getCount()
    um = doc.getUndoManager()
    um.clear()

    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        name="KeepUndo",
        x=2000,
        y=2000,
        width=3000,
        height=2000,
    )
    assert created.get("status") == "ok", created
    assert page.getCount() == base + 1

    # Clear modified so SfxObjectShell::PrepareClose skips the save dialog while still firing OnPrepareUnload.
    doc.setModified(False)
    controller = doc.getCurrentController()
    assert controller.suspend(True)
    assert controller.suspend(False)

    um.undo()
    assert page.getCount() == base


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_create_undo_follows_shape_after_fallback_front_slide_insert_uno(ctx, doc):
    """Undo/redo of a created shape follows the shape onto slide 1 after a fallback slide_add(page=0)."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    pages = DrawBridge(doc).get_pages()
    um = doc.getUndoManager()
    um.clear()

    created = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        name="MovedShape",
        x=2000,
        y=2000,
        width=3000,
        height=2000,
    )
    assert created.get("status") == "ok", created

    # Lock undo around the fallback front insert so um.undo() exercises the earlier shape-insert action on slide 1.
    with UndoLock(doc), patch("plugin.draw.bridge._can_pump_for_view_switch", return_value=False):
        added = AddSlide().execute(tctx, page=0, activate=False, layout="blank")
    assert added.get("status") == "ok", added
    assert pages.getCount() == 2

    def _names_on(idx: int) -> list[str]:
        p = pages.getByIndex(idx)
        return [settled_shape(p, i).Name for i in range(p.getCount())]

    assert "MovedShape" in _names_on(1)
    assert "MovedShape" not in _names_on(0)
    count0_after_add = pages.getByIndex(0).getCount()
    count1_after_add = pages.getByIndex(1).getCount()

    um.undo()
    assert pages.getByIndex(1).getCount() == count1_after_add - 1
    assert pages.getByIndex(0).getCount() == count0_after_add
    assert "MovedShape" not in _names_on(1)
    assert "MovedShape" not in _names_on(0)

    um.redo()
    assert pages.getByIndex(1).getCount() == count1_after_add
    assert pages.getByIndex(0).getCount() == count0_after_add
    assert "MovedShape" in _names_on(1)
    assert "MovedShape" not in _names_on(0)


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_fill_color_survives_pptx_roundtrip_uno(ctx, doc):
    """Editing fill_color on a default-styled Impress shape clears FillComplexColor so .pptx keeps the colour."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(rect)
    rect.setSize(Size(4000, 2500))
    rect.Name = "FillTarget"

    edited = upsert.execute(
        tctx, action="edit", page=0, name="FillTarget", fill_color="#CC3300", line_color="#0055AA"
    )
    assert edited.get("status") == "ok", edited

    cleared = upsert.execute(
        tctx, action="create", shape_type="rectangle", page=0, name="NoFillBox", x=6000, y=1000, width=3000, height=2000, fill_color="none"
    )
    assert cleared.get("status") == "ok", cleared

    line = upsert.execute(
        tctx, action="create", shape_type="line", page=0, name="ColoredLine", x=1000, y=5000, width=4000, height=0, fill_color="#0055AA"
    )
    assert line.get("status") == "ok", line

    with tempfile.TemporaryDirectory() as tmpdir:
        pptx_path = os.path.join(tmpdir, "fill_check.pptx")
        url = uno.systemPathToFileUrl(pptx_path)
        doc.storeToURL(url, (PropertyValue(Name="FilterName", Value="Impress MS PowerPoint 2007 XML"),))
        desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),))
        try:
            rpage = reloaded.getDrawPages().getByIndex(0)
            rshapes = [rpage.getByIndex(i) for i in range(rpage.getCount())]
            by_name = {s.Name: s for s in rshapes}
            assert by_name["FillTarget"].getPropertyValue("FillColor") == 0xCC3300
            assert by_name["FillTarget"].getPropertyValue("LineColor") == 0x0055AA
            assert by_name["NoFillBox"].getPropertyValue("FillStyle") == uno.Enum("com.sun.star.drawing.FillStyle", "NONE")
            assert by_name["ColoredLine"].getPropertyValue("LineColor") == 0x0055AA
        finally:
            close_draw_family_doc(reloaded)
            settle_after_draw_family_close()


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_edit_undo_redo_and_noop_uno(ctx, doc):
    """shape_upsert(action='edit') records one undo step for geometry, fill, line, text, and rename; no-op leaves none; deleted shape is safe."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    um = doc.getUndoManager()

    created = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        name="EditTarget",
        x=2000,
        y=3000,
        width=4000,
        height=2500,
        fill_color="#336699",
        line_color="#112233",
        text="Initial",
    )
    assert created.get("status") == "ok", created
    shape_idx = created["index"]
    um.clear()

    # 1. Move + resize + rotate + fill + line + text + rename in one call -> one undo step.
    edited = upsert.execute(
        tctx,
        action="edit",
        page=0,
        index=shape_idx,
        name="RenamedTarget",
        x=7000,
        y=6000,
        width=5500,
        height=3000,
        rotation_angle=30,
        fill_color="#CC3300",
        line_color="#00AA55",
        line_width=80,
        text="Updated",
        bold=True,
    )
    assert edited.get("status") == "ok", edited
    titles = tuple(um.getAllUndoActionTitles() or ())
    assert len(titles) == 1, titles

    s = settled_shape(page, shape_idx)
    assert s.Name == "RenamedTarget"
    assert s.getString() == "Updated", f"got={s.getString()!r} fill={s.getPropertyValue('FillColor')!r} rot={s.getPropertyValue('RotateAngle')!r}"
    assert s.getPropertyValue("FillColor") == 0xCC3300
    assert s.getPropertyValue("LineColor") == 0x00AA55
    assert s.getPropertyValue("RotateAngle") == 3000
    after_pos = (s.getPosition().X, s.getPosition().Y)
    after_size = (s.getSize().Width, s.getSize().Height)

    # 2. No-op edit leaves no extra undo step.
    noop = upsert.execute(tctx, action="edit", page=0, name="RenamedTarget", fill_color="#CC3300")
    assert noop.get("status") == "ok", noop
    assert tuple(um.getAllUndoActionTitles() or ()) == titles

    # 3. Undo restores original geometry, fill, line, text, and name.
    um.undo()
    s = settled_shape(page, shape_idx)
    assert s.Name == "EditTarget"
    assert s.getString() == "Initial"
    assert s.getPropertyValue("FillColor") == 0x336699
    assert s.getPropertyValue("LineColor") == 0x112233
    assert s.getPropertyValue("RotateAngle") == 0
    assert (s.getPosition().X, s.getPosition().Y) == (2000, 3000)
    assert (s.getSize().Width, s.getSize().Height) == (4000, 2500)

    # 4. Redo restores all edited values.
    um.redo()
    s = settled_shape(page, shape_idx)
    assert s.Name == "RenamedTarget"
    assert s.getString() == "Updated", f"got={s.getString()!r} fill={s.getPropertyValue('FillColor')!r} rot={s.getPropertyValue('RotateAngle')!r}"
    assert s.getPropertyValue("FillColor") == 0xCC3300
    assert s.getPropertyValue("LineColor") == 0x00AA55
    assert s.getPropertyValue("RotateAngle") == 3000
    assert (s.getPosition().X, s.getPosition().Y) == after_pos
    assert (s.getSize().Width, s.getSize().Height) == after_size

    # 5. Deleting the shape under UndoLock and then running Undo must do nothing safely (no crash).
    with UndoLock(doc):
        page.remove(settled_shape(page, shape_idx))
    um.undo()
    assert all(settled_shape(page, i).Name != "EditTarget" for i in range(page.getCount()))


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_delete_then_edit_undo_keeps_deleted_uno(ctx, doc):
    """After shape_delete then shape_upsert(edit), document_undo undoes the move and keeps the deleted shape gone."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    r1 = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, name="ToDelete", x=1000, y=1000, width=2000, height=1500)
    r2 = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, name="ToMove", x=5000, y=2000, width=3000, height=2000)
    assert r1.get("status") == "ok" and r2.get("status") == "ok"
    doc.getUndoManager().clear()

    deleted = DeleteShape().execute(tctx, page=0, name="ToDelete")
    assert deleted.get("status") == "ok", deleted
    moved = upsert.execute(tctx, action="edit", page=0, name="ToMove", x=9000, y=6000)
    assert moved.get("status") == "ok", moved

    undone = Undo().execute(tctx, steps=1, include_user_edits=True)
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone

    names = [settled_shape(page, i).Name for i in range(page.getCount())]
    assert "ToDelete" not in names, names
    assert "ToMove" in names, names
    _idx, mover, _parent, err = find_shape_on_page(page, name="ToMove")
    assert not err and mover is not None
    assert (mover.getPosition().X, mover.getPosition().Y) == (5000, 2000)


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_format_and_text_edit_undo_redo_uno(ctx, doc):
    """Shape-level font_size/bold/text_color survive text edit Undo, and font_size/text_color edits round-trip Undo and Redo."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    um = doc.getUndoManager()

    created = upsert.execute(
        tctx,
        action="create",
        shape_type="rectangle",
        page=0,
        name="StyledBox",
        x=3000,
        y=4000,
        width=9000,
        height=3000,
        text="Hello",
        font_size=40,
        bold=True,
    )
    assert created.get("status") == "ok", created
    shape_idx = created["index"]

    shape = settled_shape(page, shape_idx)

    def _run_fmt() -> tuple[str, float, float, int]:
        port = settled_text(shape)[0][1][0]
        return (
            port.getString(),
            float(port.getPropertyValue("CharHeight")),
            float(port.getPropertyValue("CharWeight")),
            int(port.getPropertyValue("CharColor")),
        )

    orig_fmt = _run_fmt()
    assert orig_fmt[:3] == ("Hello", 40.0, 150.0), orig_fmt
    um.clear()

    # 1. Text edit on a shape with whole-box font_size=40, bold=True: Undo keeps 40pt bold.
    settle_urp()
    res_txt = upsert.execute(tctx, action="edit", page=0, name="StyledBox", text="New")
    assert res_txt.get("status") == "ok", res_txt
    um.undo()
    assert _run_fmt() == orig_fmt
    settle_urp()
    um.redo()
    assert _run_fmt()[0] == "New"
    settle_urp()
    um.undo()
    assert _run_fmt() == orig_fmt

    # 2. font_size edit (40 -> 10): Undo restores 40pt, Redo restores 10pt.
    um.clear()
    settle_urp()
    res_sz = upsert.execute(tctx, action="edit", page=0, name="StyledBox", font_size=10)
    assert res_sz.get("status") == "ok", res_sz
    assert _run_fmt()[1] == 10.0
    settle_urp()
    um.undo()
    assert _run_fmt() == orig_fmt
    settle_urp()
    um.redo()
    assert _run_fmt()[:3] == ("Hello", 10.0, 150.0)
    settle_urp()
    um.undo()

    # 3. text_color edit: Undo restores original colour, Redo restores blue.
    um.clear()
    res_col = upsert.execute(tctx, action="edit", page=0, name="StyledBox", text_color="#0000FF")
    assert res_col.get("status") == "ok", res_col
    assert _run_fmt()[3] == 0x0000FF
    settle_urp()
    um.undo()
    assert _run_fmt() == orig_fmt
    settle_urp()
    um.redo()
    assert _run_fmt()[3] == 0x0000FF


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_edit_same_name_and_group_delete_no_cross_slide_uno(ctx, doc):
    """Editing one of two same-named shapes restores that exact shape; deleting an edited group member never moves a namesake on another slide."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    pages = DrawBridge(doc).get_pages()
    p0 = pages.getByIndex(0)
    upsert = UpsertShape()
    um = doc.getUndoManager()

    # 1. Two rectangles with identical Name "Box" on slide 0; edit the second by index.
    r1 = doc.createInstance("com.sun.star.drawing.RectangleShape")
    r2 = doc.createInstance("com.sun.star.drawing.RectangleShape")
    p0.add(r1)
    p0.add(r2)
    r1.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", X=1000, Y=2000))
    r1.setSize(Size(3000, 2000))
    r1.Name = "Box"
    r2.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", X=9000, Y=2000))
    r2.setSize(Size(3000, 2000))
    r2.Name = "Box"
    idx1 = p0.getCount() - 2
    idx2 = p0.getCount() - 1
    um.clear()

    moved = upsert.execute(tctx, action="edit", page=0, index=idx2, x=15000)
    assert moved.get("status") == "ok", moved
    assert (settled_shape(p0, idx1).getPosition().X, settled_shape(p0, idx2).getPosition().X) == (1000, 15000)

    um.undo()
    assert (settled_shape(p0, idx1).getPosition().X, settled_shape(p0, idx2).getPosition().X) == (1000, 9000)

    um.redo()
    assert (settled_shape(p0, idx1).getPosition().X, settled_shape(p0, idx2).getPosition().X) == (1000, 15000)

    # 2. Group member "Logo" on slide 0 edited then deleted; slide 1 also has "Logo". Undo must leave slide 1 alone.
    add_res = AddSlide().execute(tctx, page=1, activate=False, layout="blank")
    assert add_res.get("status") == "ok", add_res
    p1 = pages.getByIndex(1)
    s1_logo = upsert.execute(tctx, action="create", shape_type="rectangle", page=1, name="Logo", x=2000, y=2000, width=2000, height=1500)
    assert s1_logo.get("status") == "ok", s1_logo

    g_logo = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, name="Logo", x=1000, y=6000, width=2000, height=1500)
    g_other = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, name="Other", x=5000, y=6000, width=2000, height=1500)
    assert g_logo.get("status") == "ok" and g_other.get("status") == "ok"
    grouped = GroupShapes().execute(tctx, page=0, indices=["Logo", "Other"], name="LogoGroup")
    assert grouped.get("status") == "ok", grouped
    um.clear()

    assert upsert.execute(tctx, action="edit", page=0, name="Logo", x=1500).get("status") == "ok"
    assert DeleteShape().execute(tctx, page=0, name="Logo").get("status") == "ok"
    um.undo()
    assert settled_shape(p1, s1_logo["index"]).getPosition().X == 2000

@native_test
@with_native_doc("draw", reuse=False)
def test_shape_edit_with_z_order_undoes_the_edited_shape_uno(ctx, doc):
    """A fill edit that also sends one of two same-named shapes to the back undoes and redoes that shape, renamed or not."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    um = doc.getUndoManager()
    for x, color in ((1000, 0x111111), (9000, 0x222222)):
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        page.add(rect)
        rect.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", X=x, Y=2000))
        rect.setSize(Size(3000, 2000))
        rect.Name = "Box"
        rect.FillColor = color

    def _state():
        return [(sh.Name, sh.FillColor, sh.getPosition().X, sh.getPropertyValue("ZOrder")) for sh in settled_shapes(page)]

    before = _state()
    for rename in ({}, {"name": "Renamed"}):
        um.clear()
        res = UpsertShape().execute(tctx, action="edit", page=0, index=1, fill_color="#ABCDEF", z="back", **rename)
        assert res.get("status") == "ok", res
        edited = _state()
        assert edited[0] == (rename.get("name", "Box"), 0xABCDEF, 9000, 0), edited

        um.undo()
        assert _state() == before, rename
        um.redo()
        assert _state() == edited, rename
        um.undo()
        assert _state() == before, rename


@native_test
@with_native_doc("impress", reuse=False)
def test_unnamed_placeholder_edit_with_z_order_undoes_the_edited_placeholder_uno(ctx, doc):
    """Moving one of two unnamed outline placeholders to the back undoes and redoes both placeholders."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    page.Layout = 3
    um = doc.getUndoManager()

    def _state():
        return [(sh.getShapeType(), sh.getPosition().X, sh.getSize().Width) for sh in settled_shapes(page)]

    before = _state()
    assert [row[0].rsplit(".", 1)[-1] for row in before] == ["TitleTextShape", "OutlinerShape", "OutlinerShape"], before
    um.clear()

    res = UpsertShape().execute(tctx, action="edit", page=0, index=2, x=500, z="back")
    assert res.get("status") == "ok", res
    edited = _state()
    assert edited[0][1] == 500, edited

    um.undo()
    assert _state() == before
    um.redo()
    assert _state() == edited


@native_test
@with_native_doc("draw", reuse=False)
def test_fill_color_edit_on_open_polygon_and_line_is_undoable_uno(ctx, doc):
    """fill_color on a line or open polygon records one step whether it recolours the line or clears the fill."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    um = doc.getUndoManager()
    creations = (
        {"shape_type": "polygon", "closed": False, "points": [[1000, 1000], [5000, 1000], [5000, 4000]]},
        {"shape_type": "line", "x": 1000, "y": 6000, "width": 4000, "height": 1000},
    )
    for creation in creations:
        created = upsert.execute(tctx, action="create", page=0, **creation)
        assert created.get("status") == "ok", created
        shape = settled_shape(page, created["index"])

        def _paint():
            return shape.getPropertyValue("LineColor"), shape.getPropertyValue("FillStyle").value

        before = _paint()
        for fill_color in ("#ABCDEF", "none"):
            um.clear()
            res = upsert.execute(tctx, action="edit", page=0, index=created["index"], fill_color=fill_color)
            assert res.get("status") == "ok", res
            assert _paint() != before, (creation["shape_type"], fill_color)
            assert len(tuple(um.getAllUndoActionTitles() or ())) == 1, (creation["shape_type"], fill_color)
            um.undo()
            assert _paint() == before, (creation["shape_type"], fill_color)


@native_test
@with_native_doc("impress", reuse=False)
def test_text_color_edit_undo_restores_theme_color_uno(ctx, doc):
    """Undoing a text_color edit puts back the theme colour link on the shape and its runs, with or without text."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()
    um = doc.getUndoManager()
    for text in ("Themed", ""):
        created = upsert.execute(tctx, action="create", shape_type="rectangle", page=0, x=1000, y=1000, width=4000, height=2000)
        assert created.get("status") == "ok", created
        shape = settled_shape(page, created["index"])
        shape.setString(text)
        shape.setPropertyValue("CharColorTheme", 5)

        def _themes():
            runs = []
            for _para, portions in settled_text(shape):
                for por in portions:
                    if por.getString():
                        runs.append(por.getPropertyValue("CharColorTheme"))
            return shape.getPropertyValue("CharColorTheme"), runs

        before = _themes()
        assert before == (5, [5] if text else []), before
        um.clear()

        settle_urp()
        res = upsert.execute(tctx, action="edit", page=0, index=created["index"], text_color="#0000FF")
        assert res.get("status") == "ok", res
        edited = _themes()
        assert edited == (-1, [-1] if text else []), edited

        settle_urp()
        um.undo()
        assert _themes() == before, text
        settle_urp()
        um.redo()
        assert _themes() == edited, text


def _write_theme_text_pptx(path: str) -> None:
    """Minimal .pptx with a text box named 'Box' whose run uses <a:schemeClr val='accent2'/>."""
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
            '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
            '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            "</Relationships>"
        ),
        "ppt/presentation.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
            ' xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
            '<p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst>'
            '<p:sldSz cx="9144000" cy="6858000" type="screen4x3"/><p:notesSz cx="6858000" cy="9144000"/>'
            "</p:presentation>"
        ),
        "ppt/_rels/presentation.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>'
            "</Relationships>"
        ),
        "ppt/slides/slide1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
            ' xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            "<p:cSld><p:spTree>"
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
            "<p:sp>"
            '<p:nvSpPr><p:cNvPr id="2" name="Box"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
            '<p:spPr><a:xfrm><a:off x="914400" y="914400"/><a:ext cx="3657600" cy="914400"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
            "<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r>"
            '<a:rPr lang="en-US" sz="2400"><a:solidFill><a:schemeClr val="accent2"/></a:solidFill></a:rPr>'
            "<a:t>Accent Text</a:t></a:r></a:p></p:txBody>"
            "</p:sp></p:spTree></p:cSld></p:sld>"
        ),
        "ppt/slides/_rels/slide1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
            "</Relationships>"
        ),
        "ppt/slideLayouts/slideLayout1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
            ' xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank">'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree></p:cSld>'
            "</p:sldLayout>"
        ),
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
            "</Relationships>"
        ),
        "ppt/slideMasters/slideMaster1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
            ' xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree></p:cSld>'
            '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2"'
            ' accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
            "</p:sldMaster>"
        ),
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
            "</Relationships>"
        ),
        "ppt/theme/theme1.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office">'
            '<a:themeElements><a:clrScheme name="Office">'
            '<a:dk1><a:srgbClr val="000000"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
            '<a:accent1><a:srgbClr val="4472C4"/></a:accent1><a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
            '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
            '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
            '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
            "</a:clrScheme>"
            '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
            '<a:fmtScheme name="Office"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
            '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
            "<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>"
            '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme>'
            "</a:themeElements></a:theme>"
        ),
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)


@native_test
def test_shape_text_color_clears_theme_pptx_roundtrip_uno(ctx):
    """Editing text_color on a .pptx shape clears schemeClr in saved slide XML and survives reload."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = os.path.join(tmpdir, "themed_text.pptx")
        out_path = os.path.join(tmpdir, "saved_text.pptx")
        _write_theme_text_pptx(src_path)
        doc = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(src_path),
            "_blank",
            0,
            (PropertyValue(Name="Hidden", Value=True),),
        )
        try:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
            res = UpsertShape().execute(tctx, action="edit", page=0, name="Box", text_color="#0000FF")
            assert res.get("status") == "ok", res

            out_url = uno.systemPathToFileUrl(out_path)
            doc.storeToURL(
                out_url,
                (PropertyValue(Name="FilterName", Value="Impress MS PowerPoint 2007 XML"),),
            )
            with zipfile.ZipFile(out_path) as zf:
                slide_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
            assert "0000FF" in slide_xml.upper(), slide_xml
            assert 'sz="2400"' in slide_xml, slide_xml
            assert "schemeClr" not in slide_xml, slide_xml
            assert "accent2" not in slide_xml, slide_xml

            reloaded = desktop.loadComponentFromURL(
                out_url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),)
            )
            try:
                rshape = reloaded.getDrawPages().getByIndex(0).getByIndex(0)
                rcur = rshape.getText().createTextCursor()
                rcur.gotoStart(False)
                rcur.gotoEnd(True)
                assert rcur.getPropertyValue("CharColor") == 0x0000FF
                assert rcur.getPropertyValue("CharColorTheme") == -1
            finally:
                rcur = rshape = None
                close_draw_family_doc(reloaded)
                reloaded = None
                settle_after_draw_family_close()
        finally:
            tctx = None
            close_draw_family_doc(doc)
            doc = None
            settle_after_draw_family_close()


@native_test
@with_native_doc("writer", reuse=False)
def test_shape_text_color_skips_writer_textbox_runs_and_redlines_uno(ctx, doc):
    """Editing text_color on a Writer TextBox=True shape leaves runs untouched and records no redlines."""
    shape = doc.createInstance("com.sun.star.drawing.RectangleShape")
    doc.getDrawPage().add(shape)
    shape.Name = "Box"
    shape.setPropertyValue("TextBox", True)
    text = shape.getText()
    text.setString("red green")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, True)
    cur.setPropertyValue("CharColor", 0xFF0000)
    cur.collapseToEnd()
    cur.goRight(1, False)
    cur.goRight(5, True)
    cur.setPropertyValue("CharColor", 0x00FF00)

    doc.setPropertyValue("RecordChanges", True)
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="Box", text_color="#0000FF")
    assert res.get("status") == "ok", res

    runs = []
    for _para, portions in settled_text(text):
        for por in portions:
            runs.append((por.getString(), por.getPropertyValue("CharColor")))
    assert ("red", 0xFF0000) in runs, runs
    assert ("green", 0x00FF00) in runs, runs
    assert doc.getRedlines().getCount() == 0


@native_test
@with_native_doc("impress", reuse=False)
def test_shape_character_properties_apply_to_existing_runs_uno(ctx, doc):
    """Editing character properties on an Impress shape changes runs that carry their own formatting."""
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = doc.createInstance("com.sun.star.drawing.TextShape")
    page.add(shape)
    shape.setSize(Size(6000, 2000))
    shape.Name = "TwoColorBox"
    text = shape.getText()
    text.setString("red green")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(3, True)
    cur.setPropertyValue("CharColor", 0xFF0000)
    cur.setPropertyValue("CharHeight", 24.0)
    cur.setPropertyValue("CharWeight", 150.0)
    cur.setPropertyValue("CharFontName", "Courier New")
    cur.collapseToEnd()
    cur.goRight(1, False)
    cur.goRight(5, True)
    cur.setPropertyValue("CharColor", 0x00FF00)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    res = UpsertShape().execute(
        tctx,
        action="edit",
        page=0,
        name="TwoColorBox",
        text_color="#0000FF",
        font_size=40,
        bold=False,
        italic=True,
        font_name="Liberation Serif",
    )
    assert res.get("status") == "ok", res

    runs = []
    for _para, portions in settled_text(text):
        for por in portions:
            if por.getString():
                props = ("CharColor", "CharHeight", "CharWeight", "CharFontName", "CharPosture")
                runs.append((por.getString(), *(por.getPropertyValue(p) for p in props)))
    assert runs, "expected text runs in shape"
    expected = (0x0000FF, 40.0, 100.0, "Liberation Serif", uno.Enum("com.sun.star.awt.FontSlant", "ITALIC"))
    assert all(run[1:] == expected for run in runs), runs


def _roundtrip_writer(ctx, doc, suffix, filter_name):
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    url = uno.systemPathToFileUrl(path)
    doc.storeToURL(url, (PropertyValue(Name="FilterName", Value=filter_name),))
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),))
    ctrl = reloaded.getCurrentController()
    if ctrl is not None:
        ctrl.getPropertyValue("PageCount")
    return reloaded, path


def _writer_frame_rects_by_name(doc):
    ctrl = doc.getCurrentController()
    if ctrl is not None:
        ctrl.getPropertyValue("PageCount")
    dp = doc.getDrawPage()
    out = {}
    for i in range(dp.getCount()):
        s = dp.getByIndex(i)
        fr = s.getPropertyValue("FrameRect")
        out[str(s.getName())] = (int(fr.X), int(fr.Y), int(fr.Width), int(fr.Height))
    return out


def _assert_horizontal_connector_touches(rects, conn_name, left_name, right_name, *, label, tol=50):
    cx, cy, cw, ch = rects[conn_name]
    lx, ly, lw, lh = rects[left_name]
    rx, ry, _rw, rh = rects[right_name]
    left_right = lx + lw
    left_mid_y = ly + lh // 2
    right_mid_y = ry + rh // 2
    exp_top = min(left_mid_y, right_mid_y)
    exp_bottom = max(left_mid_y, right_mid_y)
    assert abs(cx - left_right) <= tol, f"{label}: {conn_name} left={cx} != {left_name} right={left_right} ({rects})"
    assert abs((cx + cw) - rx) <= tol, f"{label}: {conn_name} right={cx + cw} != {right_name} left={rx} ({rects})"
    assert abs(cy - exp_top) <= tol, f"{label}: {conn_name} top={cy} != expected {exp_top} ({rects})"
    assert abs((cy + ch) - exp_bottom) <= tol, f"{label}: {conn_name} bottom={cy + ch} != expected {exp_bottom} ({rects})"


def _assert_vertical_connector_touches(rects, conn_name, top_name, bottom_name, *, label, tol=50):
    cx, cy, cw, ch = rects[conn_name]
    tx, ty, tw, th = rects[top_name]
    bx, by, bw, _bh = rects[bottom_name]
    top_bottom = ty + th
    top_mid_x = tx + tw // 2
    bot_mid_x = bx + bw // 2
    exp_left = min(top_mid_x, bot_mid_x)
    exp_right = max(top_mid_x, bot_mid_x)
    assert abs(cy - top_bottom) <= tol, f"{label}: {conn_name} top={cy} != {top_name} bottom={top_bottom} ({rects})"
    assert abs((cy + ch) - by) <= tol, f"{label}: {conn_name} bottom={cy + ch} != {bottom_name} top={by} ({rects})"
    assert abs(cx - exp_left) <= tol, f"{label}: {conn_name} left={cx} != expected {exp_left} ({rects})"
    assert abs((cx + cw) - exp_right) <= tol, f"{label}: {conn_name} right={cx + cw} != expected {exp_right} ({rects})"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_connector_geometry_and_roundtrip_uno(ctx, doc):
    from plugin.draw.shapes import ConnectShapes

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    connect = ConnectShapes()

    # Case 1: Box1 -> Oval (right and slightly below), default STANDARD connector.
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="Box1", x=1000, y=9000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="ellipse", name="Oval", x=6000, y=9500, width=3000, height=1500)["status"] == "ok"
    conn1 = connect.execute(tctx, start="Box1", end="Oval", line_end="arrow")
    assert conn1["status"] == "ok", conn1
    c1_name = conn1["name"]

    # Case 2: End shape above and left of start shape (OvalAboveLeft <- BoxBelowRight).
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="BoxBelowRight", x=6000, y=4000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="ellipse", name="OvalAboveLeft", x=1000, y=1000, width=3000, height=1500)["status"] == "ok"
    conn2 = connect.execute(tctx, start="BoxBelowRight", end="OvalAboveLeft", line_end="arrow")
    assert conn2["status"] == "ok", conn2
    c2_name = conn2["name"]

    # Case 3: Straight (LINE) and curved (CURVE) connectors on Writer.
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="L1", x=1000, y=13000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="L2", x=6000, y=13500, width=3000, height=1500)["status"] == "ok"
    conn_line = connect.execute(tctx, start="L1", end="L2", line_end="arrow")
    assert conn_line["status"] == "ok", conn_line
    conn_curve = connect.execute(tctx, start="L1", end="L2", line_end="arrow")
    assert conn_curve["status"] == "ok", conn_curve
    dp = doc.getDrawPage()
    dp.getByIndex(conn_line["index"]).setPropertyValue("EdgeKind", uno.Enum("com.sun.star.drawing.ConnectorType", "LINE"))
    dp.getByIndex(conn_curve["index"]).setPropertyValue("EdgeKind", uno.Enum("com.sun.star.drawing.ConnectorType", "CURVE"))
    # Trigger resync via a real edit so both EdgeKinds sync before roundtrip.
    assert upsert.execute(tctx, action="edit", name="L2", x=6500, y=14000)["status"] == "ok"

    def _check_all(target_doc, tag):
        rects = _writer_frame_rects_by_name(target_doc)
        _assert_horizontal_connector_touches(rects, c1_name, "Box1", "Oval", label=f"{tag} Box1->Oval")
        _assert_horizontal_connector_touches(rects, c2_name, "OvalAboveLeft", "BoxBelowRight", label=f"{tag} above+left")
        _assert_horizontal_connector_touches(rects, conn_line["name"], "L1", "L2", label=f"{tag} LINE")
        _assert_horizontal_connector_touches(rects, conn_curve["name"], "L1", "L2", label=f"{tag} CURVE")

    _check_all(doc, "LIVE")

    for tag, suffix, filt in (("ODT", ".odt", "writer8"), ("DOCX", ".docx", "MS Word 2007 XML")):
        reloaded, path = _roundtrip_writer(ctx, doc, suffix, filt)
        try:
            _check_all(reloaded, tag)
        finally:
            TestingFactory.close_doc(reloaded)
            if os.path.exists(path):
                os.unlink(path)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_diagram_connectors_roundtrip_uno(ctx, doc):
    from plugin.draw.shapes import CreateDiagram

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    out = CreateDiagram().execute(
        tctx,
        layout="horizontal_flow",
        nodes=[
            {"id": "a", "text": "Step 1"},
            {"id": "b", "text": "Step 2"},
            {"id": "c", "text": "Step 3"},
        ],
        connections=[
            {"from": "a", "to": "b", "line_end": "arrow"},
            {"from": "b", "to": "c", "line_end": "arrow"},
        ],
    )
    assert out["status"] == "ok", out
    node_names = [n["name"] for n in out["nodes"]]
    dp = doc.getDrawPage()
    conn_names = [str(dp.getByIndex(c["index"]).getName()) for c in out["connections"]]

    def _check_diagram(target_doc, tag):
        rects = _writer_frame_rects_by_name(target_doc)
        _assert_horizontal_connector_touches(rects, conn_names[0], node_names[0], node_names[1], label=f"{tag} a->b")
        _assert_horizontal_connector_touches(rects, conn_names[1], node_names[1], node_names[2], label=f"{tag} b->c")

    _check_diagram(doc, "LIVE")

    for tag, suffix, filt in (("ODT", ".odt", "writer8"), ("DOCX", ".docx", "MS Word 2007 XML")):
        reloaded, path = _roundtrip_writer(ctx, doc, suffix, filt)
        try:
            _check_diagram(reloaded, tag)
        finally:
            TestingFactory.close_doc(reloaded)
            if os.path.exists(path):
                os.unlink(path)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_move_connected_shape_updates_docx_uno(ctx, doc):
    from plugin.draw.shapes import ConnectShapes

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    connect = ConnectShapes()

    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="A", x=1000, y=5000, width=2000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="B", x=5000, y=6000, width=2000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="C", x=11000, y=5500, width=2000, height=1500)["status"] == "ok"
    c1 = connect.execute(tctx, start="A", end="B", line_end="arrow")
    c2 = connect.execute(tctx, start="B", end="C", line_end="arrow")
    assert c1["status"] == "ok" and c2["status"] == "ok"

    # Move B with shape_upsert and verify the .docx reflects the updated connector bounds.
    assert upsert.execute(tctx, action="edit", name="B", x=7000, y=7000)["status"] == "ok"
    reloaded1, path1 = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
    try:
        rects1 = _writer_frame_rects_by_name(reloaded1)
        _assert_horizontal_connector_touches(rects1, c1["name"], "A", "B", label="DOCX after shape_upsert")
        _assert_horizontal_connector_touches(rects1, c2["name"], "B", "C", label="DOCX after shape_upsert")
    finally:
        TestingFactory.close_doc(reloaded1)
        if os.path.exists(path1):
            os.unlink(path1)

    # Align and distribute A, B, C and verify the .docx reflects those moves too.
    assert AlignShapes().execute(tctx, indices=["A", "B", "C"], alignment="top")["status"] == "ok"
    assert DistributeShapes().execute(tctx, indices=["A", "B", "C"], axis="horizontal")["status"] == "ok"
    reloaded2, path2 = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
    try:
        rects2 = _writer_frame_rects_by_name(reloaded2)
        _assert_horizontal_connector_touches(rects2, c1["name"], "A", "B", label="DOCX after align+distribute")
        _assert_horizontal_connector_touches(rects2, c2["name"], "B", "C", label="DOCX after align+distribute")
    finally:
        TestingFactory.close_doc(reloaded2)
        if os.path.exists(path2):
            os.unlink(path2)

    # Partial failure in shape_upsert_many: earlier edit remains and its connector still updates in .docx.
    batch_res = UpsertShapesMany().execute(
        tctx,
        shapes=[
            {"action": "edit", "name": "B", "x": 6500, "y": 8000},
            {"action": "edit", "name": "NoSuchShape", "x": 1, "y": 1},
        ],
    )
    assert batch_res["status"] == "error", batch_res
    reloaded3, path3 = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
    try:
        rects3 = _writer_frame_rects_by_name(reloaded3)
        _assert_horizontal_connector_touches(rects3, c1["name"], "A", "B", label="DOCX after partial shape_upsert_many")
        _assert_horizontal_connector_touches(rects3, c2["name"], "B", "C", label="DOCX after partial shape_upsert_many")
    finally:
        TestingFactory.close_doc(reloaded3)
        if os.path.exists(path3):
            os.unlink(path3)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_vertical_connectors_and_page2_anchor_uno(ctx, doc):
    from plugin.draw.shapes import ConnectShapes, CreateDiagram

    # Add a second page so user-anchored page-2 shapes can be tested in the same document.
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Page 1", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    cur.setPropertyValue("BreakType", PAGE_BEFORE)
    text.insertString(cur, "Page 2", False)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    connect = ConnectShapes()

    # Stacked pair: one shape straight above the other.
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="StackTop", x=1000, y=1000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="StackBot", x=1005, y=5500, width=3000, height=1500)["status"] == "ok"
    stack_conn = connect.execute(tctx, start="StackTop", end="StackBot", line_end="arrow")
    assert stack_conn["status"] == "ok", stack_conn

    # Vertical-flow diagram: live and .odt touch both shapes.
    vdiag = CreateDiagram().execute(
        tctx,
        layout="vertical_flow",
        nodes=[
            {"id": "v1", "text": "V1"},
            {"id": "v2", "text": "V2"},
            {"id": "v3", "text": "V3"},
        ],
        connections=[
            {"from": "v1", "to": "v2", "line_end": "arrow"},
            {"from": "v2", "to": "v3", "line_end": "arrow"},
        ],
    )
    assert vdiag["status"] == "ok", vdiag
    v_nodes = [n["name"] for n in vdiag["nodes"]]
    dp = doc.getDrawPage()
    v_conns = [str(dp.getByIndex(c["index"]).getName()) for c in vdiag["connections"]]

    # Same centres again, with the connector running from the lower shape up.
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="UpTop", x=9000, y=1000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="UpBot", x=9000, y=5500, width=3000, height=1500)["status"] == "ok"
    up_conn = connect.execute(tctx, start="UpBot", end="UpTop", line_end="arrow")
    assert up_conn["status"] == "ok", up_conn

    # Page-2 shapes: connector inherits AnchorPageNo == 2 from its start shape.
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="P2Left", x=1000, y=1000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="P2Right", x=7000, y=1500, width=3000, height=1500)["status"] == "ok"
    by_name = {str(dp.getByIndex(i).getName()): dp.getByIndex(i) for i in range(dp.getCount())}
    by_name["P2Left"].setPropertyValue("AnchorPageNo", 2)
    by_name["P2Right"].setPropertyValue("AnchorPageNo", 2)
    p2_conn = connect.execute(tctx, start="P2Left", end="P2Right", line_end="arrow")
    assert p2_conn["status"] == "ok", p2_conn
    p2_conn_shape = dp.getByIndex(p2_conn["index"])
    assert p2_conn_shape.getPropertyValue("AnchorPageNo") == 2

    def _check_all(target_doc, tag):
        rects = _writer_frame_rects_by_name(target_doc)
        _assert_vertical_connector_touches(rects, stack_conn["name"], "StackTop", "StackBot", label=f"{tag} stacked")
        _assert_vertical_connector_touches(rects, up_conn["name"], "UpTop", "UpBot", label=f"{tag} upwards")
        _assert_vertical_connector_touches(rects, v_conns[0], v_nodes[0], v_nodes[1], label=f"{tag} vflow v1->v2")
        _assert_vertical_connector_touches(rects, v_conns[1], v_nodes[1], v_nodes[2], label=f"{tag} vflow v2->v3")
        _assert_horizontal_connector_touches(rects, p2_conn["name"], "P2Left", "P2Right", label=f"{tag} page2")

    _check_all(doc, "LIVE")

    for tag, suffix, filt in (("ODT", ".odt", "writer8"), ("DOCX", ".docx", "MS Word 2007 XML")):
        reloaded, path = _roundtrip_writer(ctx, doc, suffix, filt)
        try:
            _check_all(reloaded, tag)
        finally:
            TestingFactory.close_doc(reloaded)
            if os.path.exists(path):
                os.unlink(path)


@native_test
def test_writer_upsert_vertical_connector_docx_roundtrip_uno(ctx):
    """Vertical Writer connectors from shape_upsert survive .docx export and keep margin placement across Undo/Redo and moves."""

    def _bound_rects_by_name(target_doc):
        ctrl = target_doc.getCurrentController()
        if ctrl is not None:
            ctrl.getPropertyValue("PageCount")
        dp = target_doc.getDrawPage()
        out = {}
        for i in range(dp.getCount()):
            s = dp.getByIndex(i)
            br = s.getPropertyValue("BoundRect")
            out[str(s.getName())] = (int(br.X), int(br.Y), int(br.Width), int(br.Height))
        return out

    for origin in ("margin", "page"):
        with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
            tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
            upsert = UpsertShape()
            for name, x, height in (("Down", 3000, 2500), ("Up", 5000, -2500)):
                res = upsert.execute(
                    tctx,
                    action="create",
                    shape_type="connector",
                    name=name,
                    page=0,
                    x=x,
                    y=5000,
                    width=0,
                    height=height,
                    origin=origin,
                )
                assert res["status"] == "ok", f"{origin} {name}: {res!r}"

            live = _bound_rects_by_name(doc)
            reloaded, path = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
            try:
                reopened = _bound_rects_by_name(reloaded)
                for name in ("Down", "Up"):
                    lx, ly, lw, lh = live[name]
                    rx, ry, rw, rh = reopened[name]
                    assert rw < rh, f"{origin} {name} reopened not upright: {reopened[name]} (live {live[name]})"
                    assert all(abs(got - want) <= 20 for got, want in zip((rx, ry, rw, rh), (lx, ly, lw, lh))), (
                        f"{origin} {name}: reopened {reopened[name]} != live {live[name]}"
                    )
            finally:
                TestingFactory.close_doc(reloaded)
                if os.path.exists(path):
                    os.unlink(path)

            if origin == "margin":
                dp = doc.getDrawPage()
                count_before = dp.getCount()
                up_before = live["Up"]
                um = doc.getUndoManager()
                um.undo()
                assert dp.getCount() == count_before - 1, f"undo did not remove Up: {dp.getCount()} != {count_before - 1}"
                um.redo()
                assert dp.getCount() == count_before, f"redo did not restore Up: {dp.getCount()} != {count_before}"
                up_after = _bound_rects_by_name(doc)["Up"]
                assert all(abs(got - want) <= 20 for got, want in zip(up_after, up_before)), (
                    f"redo moved Up: {up_after} != {up_before}"
                )

                down_before = live["Down"]
                edit_res = upsert.execute(tctx, action="edit", name="Down", page=0, x=3500, y=5500)
                assert edit_res["status"] == "ok", edit_res
                down_after = _bound_rects_by_name(doc)["Down"]
                expected = (down_before[0] + 500, down_before[1] + 500, down_before[2], down_before[3])
                assert all(abs(got - want) <= 20 for got, want in zip(down_after, expected)), (
                    f"edit moved Down unexpectedly: {down_after} != {expected}"
                )


@native_test
@with_native_doc("writer")
def test_writer_upright_connector_keeps_margin_position_while_layout_is_pending_uno(ctx, doc):
    """An upright connector lands where it was asked to even when Writer has not laid it out before the position re-apply."""
    reapply = shapes_module._try_writer_reapply_position_after_anchor

    def _reapply_before_layout(shape, position, size):
        # Locked controllers hold the layout back, as a busy LibreOffice does now and then.
        doc.lockControllers()
        try:
            reapply(shape, position, size)
        finally:
            doc.unlockControllers()

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    with patch.object(shapes_module, "_try_writer_reapply_position_after_anchor", _reapply_before_layout):
        res = UpsertShape().execute(
            tctx, action="create", shape_type="connector", name="Down", page=0, x=3000, y=5000, width=0, height=2500, origin="margin"
        )
    assert res["status"] == "ok", res
    pos = settled_shape(doc.getDrawPage(), res["index"]).getPosition()
    assert abs(pos.X - 3000) <= 20 and abs(pos.Y - 5000) <= 20, (pos.X, pos.Y)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_connector_turned_upright_by_a_move_uno(ctx, doc):
    """A move that leaves a standard connector straight up and down makes it a LINE, and Undo restores the kind."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="A", x=1000, y=1000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="B", x=7000, y=5500, width=3000, height=1500)["status"] == "ok"
    res = ConnectShapes().execute(tctx, start="A", end="B")
    assert res["status"] == "ok", res
    conn = doc.getDrawPage().getByIndex(res["index"])
    assert conn.getPropertyValue("EdgeKind").value == "STANDARD"
    curve_res = ConnectShapes().execute(tctx, start="A", end="B")
    assert curve_res["status"] == "ok", curve_res
    curve = doc.getDrawPage().getByIndex(curve_res["index"])
    curve.setPropertyValue("EdgeKind", uno.Enum("com.sun.star.drawing.ConnectorType", "CURVE"))

    assert upsert.execute(tctx, action="edit", name="B", x=1000, y=5500)["status"] == "ok"
    assert conn.getPropertyValue("EdgeKind").value == "LINE"
    assert curve.getPropertyValue("EdgeKind").value == "CURVE"
    _assert_docx_rect_matches_live(ctx, doc, res["name"])

    um = doc.getUndoManager()
    um.undo()
    assert conn.getPropertyValue("EdgeKind").value == "STANDARD"
    um.redo()
    assert conn.getPropertyValue("EdgeKind").value == "LINE"
    _assert_vertical_connector_touches(_writer_frame_rects_by_name(doc), res["name"], "A", "B", label="after redo")


def _setup_writer_grouped_connector(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="G1", x=1000, y=5000, width=2000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="G2", x=1000, y=9000, width=2000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="T", x=9000, y=5500, width=2000, height=1500)["status"] == "ok"
    grp = GroupShapes().execute(tctx, indices=["G1", "G2"], name="Grp")
    assert grp["status"] == "ok", grp
    conn = ConnectShapes().execute(tctx, start="G1", end="T", line_end="arrow")
    assert conn["status"] == "ok", conn
    return tctx, conn["name"]


def _assert_docx_rect_matches_live(ctx, doc, name, *, tol=50):
    live = _writer_frame_rects_by_name(doc)[name]
    reloaded, path = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
    try:
        docx = _writer_frame_rects_by_name(reloaded)[name]
    finally:
        TestingFactory.close_doc(reloaded)
        if os.path.exists(path):
            os.unlink(path)
    for axis, live_v, docx_v in zip(("X", "Y", "Width", "Height"), live, docx):
        assert abs(docx_v - live_v) <= tol, f"{name} {axis}: docx={docx} live={live}"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_batch_edit_grouped_child_resyncs_connector_docx_uno(ctx, doc):
    tctx, conn_name = _setup_writer_grouped_connector(ctx, doc)
    res = UpsertShapesMany().execute(
        tctx,
        shapes=[{"action": "edit", "name": "G1", "x": 4500, "y": 8500}],
    )
    assert res["status"] == "ok", res
    edited_index = res["shapes"][0]["index"]
    assert isinstance(edited_index, str) and "." in edited_index, res
    _assert_docx_rect_matches_live(ctx, doc, conn_name)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_batch_fill_keeps_connector_node_distance_uno(ctx, doc):
    """A batch fill-color edit leaves a user-drawn connector's node distances unchanged."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="R1", x=2000, y=3000, width=3000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="R2", x=5800, y=3000, width=3000, height=1500)["status"] == "ok"
    page = doc.getDrawPage()
    shapes = {page.getByIndex(i).Name: page.getByIndex(i) for i in range(page.getCount())}
    conn = doc.createInstance("com.sun.star.drawing.ConnectorShape")
    page.add(conn)
    conn.StartShape = shapes["R1"]
    conn.EndShape = shapes["R2"]
    before = (int(conn.EdgeNode1HorzDist), int(conn.EdgeNode2HorzDist))
    res = UpsertShapesMany().execute(
        tctx,
        shapes=[{"action": "edit", "name": "R1", "fill_color": "#336699"}],
    )
    assert res["status"] == "ok", res
    after = (int(conn.EdgeNode1HorzDist), int(conn.EdgeNode2HorzDist))
    assert after == before, (before, after)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_move_group_resyncs_member_connector_docx_uno(ctx, doc):
    tctx, conn_name = _setup_writer_grouped_connector(ctx, doc)
    res = UpsertShape().execute(tctx, action="edit", name="Grp", x=4500, y=8500)
    assert res["status"] == "ok", res
    _assert_docx_rect_matches_live(ctx, doc, conn_name)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_docx_roundtrip_matches_live_uno(ctx, doc):
    _setup_writer_grouped_connector(ctx, doc)
    _assert_docx_rect_matches_live(ctx, doc, "Grp")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_diagram_sync_error_rolls_back_shapes_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    with patch("plugin.draw.shapes._sync_writer_connector", side_effect=RuntimeError("boom")):
        res = CreateDiagram().execute_safe(
            tctx,
            layout="horizontal_flow",
            nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
            connections=[{"from": "a", "to": "b", "line_end": "arrow"}],
        )
    assert res["status"] == "error", res
    assert doc.getDrawPage().getCount() == 0


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_batch_sync_error_preserves_item_failure_details_uno(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="A", x=1000, y=5000, width=2000, height=1500)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="B", x=5000, y=5500, width=2000, height=1500)["status"] == "ok"
    conn = ConnectShapes().execute(tctx, start="A", end="B", line_end="arrow")
    assert conn["status"] == "ok", conn

    with patch("plugin.draw.shapes._sync_writer_connector", side_effect=RuntimeError("boom")):
        res = UpsertShapesMany().execute_safe(
            tctx,
            shapes=[
                {"action": "edit", "name": "B", "x": 6500, "y": 7000},
                {"action": "edit", "name": "NoSuchShape", "x": 1, "y": 1},
            ],
        )
    assert res["status"] == "error", res
    assert res["details"]["item"] == 1, res
    assert res["details"]["applied_edits"] == ["B"], res


def _make_three_page_header_doc(doc, *, footer: bool = False):
    """Turn *doc* into a 3-page Writer doc with HeaderIsOn (and optional FooterIsOn)."""
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Page 1 body", False)
    for page_no in (2, 3):
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("BreakType", PAGE_BEFORE)
        text.insertString(cur, f"Page {page_no} body", False)
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    if footer:
        style.setPropertyValue("FooterIsOn", True)
    return style


def _flush_pages(doc):
    ctrl = doc.getCurrentController()
    if ctrl is not None:
        ctrl.getPropertyValue("PageCount")


def _named_draw_shapes(doc, name):
    _flush_pages(doc)
    dp = doc.getDrawPage()
    return [(i, dp.getByIndex(i)) for i in range(dp.getCount()) if dp.getByIndex(i).Name == name]


def _assert_all_copies_size(doc, name, expected_w, expected_h, *, tol=25, expected_count=3, label=""):
    matches = _named_draw_shapes(doc, name)
    assert len(matches) == expected_count, f"{label}: expected {expected_count} copies of {name!r}, got {len(matches)}"
    for idx, shp in matches:
        sz = shp.getSize()
        assert abs(int(sz.Width) - expected_w) <= tol and abs(int(sz.Height) - expected_h) <= tol, (
            f"{label}: {name!r}[{idx}] size={sz.Width}x{sz.Height}, expected ~{expected_w}x{expected_h}"
        )


def _assert_roundtrip_state(ctx, doc, check_fn, *, label=""):
    for ext, filt in ((".odt", "writer8"), (".docx", "MS Word 2007 XML")):
        reloaded, path = _roundtrip_writer(ctx, doc, ext, filt)
        try:
            check_fn(reloaded, f"{label} {ext}")
        finally:
            TestingFactory.close_doc(reloaded)
            if os.path.exists(path):
                os.unlink(path)


def _make_header_line_and_textbox(doc, *, with_word_box: bool = False):
    style = _make_three_page_header_doc(doc, footer=with_word_box)
    ht = style.getPropertyValue("HeaderText")

    line = doc.createInstance("com.sun.star.drawing.LineShape")
    line.setSize(Size(8000, 10))
    line.Name = "HL"
    ht.insertTextContent(ht.getStart(), line, False)

    tbox = doc.createInstance("com.sun.star.drawing.TextShape")
    tbox.setSize(Size(4000, 1000))
    tbox.Name = "HT"
    tbox.setPropertyValue("AnchorType", AT_PARAGRAPH)
    ht.insertTextContent(ht.getStart(), tbox, False)
    tbox.setString("Header Text")

    if with_word_box:
        ft = style.getPropertyValue("FooterText")
        ftbox = doc.createInstance("com.sun.star.drawing.CustomShape")
        ftbox.setSize(Size(4000, 1000))
        ftbox.Name = "FT"
        ftbox.setPropertyValue("AnchorType", AT_PARAGRAPH)
        ft.insertTextContent(ft.getStart(), ftbox, False)
        ftbox.setPropertyValue("TextBox", True)
        ftbox.getPropertyValue("TextBoxContent").setString("Footer Box")

    _flush_pages(doc)
    return style


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_writer_header_line_and_textbox_edit_and_delete_uno(ctx, doc):
    """3-page header line & text box: edit size/points/text & delete via first index, last index, and name."""
    _make_header_line_and_textbox(doc, with_word_box=True)
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    delete = DeleteShape()
    um = doc.getUndoManager()

    def _ref_kwargs(name, mode):
        slots = [i for i, _s in _named_draw_shapes(doc, name)]
        assert len(slots) == 3, f"{name}: expected 3 page copies, got {slots}"
        if mode == "first":
            return {"index": slots[0]}, slots[-1]
        if mode == "last":
            return {"index": slots[-1]}, slots[-1]
        return {"name": name}, slots[-1]

    # 1. Line edit size (width) by first index, last index, and name (exact crash repro on index=0).
    for mode, target_w in (("last", 5000), ("first", 4000), ("name", 3500)):
        ref, master_idx = _ref_kwargs("HL", mode)
        res = upsert.execute(tctx, action="edit", **ref, width=target_w)
        assert res["status"] == "ok", f"HL width {mode}: {res}"
        assert res["index"] == master_idx, f"HL width {mode}: {res}"
        _assert_all_copies_size(doc, "HL", target_w, 10, label=f"HL width live {mode}")
        if mode == "first":
            _assert_roundtrip_state(
                ctx, doc, lambda d, lbl, w=target_w: _assert_all_copies_size(d, "HL", w, 10, label=lbl), label="HL width"
            )

    # 2. Line edit points by last index, first index, and name.
    for mode, pts, exp_w, exp_h in (
        ("last", [[0, 0], [3200, 400]], 3200, 400),
        ("first", [[0, 0], [2800, 600]], 2800, 600),
        ("name", [[0, 0], [2400, 500]], 2400, 500),
    ):
        ref, master_idx = _ref_kwargs("HL", mode)
        res = upsert.execute(tctx, action="edit", **ref, points=pts)
        assert res["status"] == "ok", f"HL points {mode}: {res}"
        assert res["index"] == master_idx, f"HL points {mode}: {res}"
        _assert_all_copies_size(doc, "HL", exp_w, exp_h, label=f"HL points live {mode}")
        if mode == "first":
            _assert_roundtrip_state(
                ctx, doc, lambda d, lbl, w=exp_w, h=exp_h: _assert_all_copies_size(d, "HL", w, h, label=lbl), label="HL points"
            )

    # 3. Header TextShape: edit size and text by last index, first index, and name.
    for mode, new_w, new_h, new_text in (
        ("last", 5200, 1200, "Last Header"),
        ("first", 4800, 1100, "First Header"),
        ("name", 4400, 900, "Named Header"),
    ):
        ref, master_idx = _ref_kwargs("HT", mode)
        res = upsert.execute(tctx, action="edit", **ref, width=new_w, height=new_h, text=new_text)
        assert res["status"] == "ok", f"HT edit {mode}: {res}"
        assert res["index"] == master_idx, f"HT edit {mode}: {res}"
        _assert_all_copies_size(doc, "HT", new_w, new_h, label=f"HT edit live {mode}")
        assert _named_draw_shapes(doc, "HT")[-1][1].getString() == new_text
        if mode == "first":
            def _check_ht(d, lbl, w=new_w, h=new_h, txt=new_text):
                _assert_all_copies_size(d, "HT", w, h, label=lbl)
                assert _named_draw_shapes(d, "HT")[-1][1].getString() == txt, lbl

            _assert_roundtrip_state(ctx, doc, _check_ht, label="HT edit")

    # 4. Footer Word text box (CustomShape with TextBox=True): edit text by last, first, and name + Undo parity.
    for mode, new_text in (("last", "Footer Last"), ("first", "Footer First"), ("name", "Footer Named")):
        before_text = _named_draw_shapes(doc, "FT")[-1][1].getString()
        ref, master_idx = _ref_kwargs("FT", mode)
        res = upsert.execute(tctx, action="edit", **ref, text=new_text)
        assert res["status"] == "ok", f"FT text {mode}: {res}"
        assert res["index"] == master_idx, f"FT text {mode}: {res}"
        assert _named_draw_shapes(doc, "FT")[-1][1].getString() == new_text
        if mode == "first":
            _assert_roundtrip_state(
                ctx,
                doc,
                lambda d, lbl, txt=new_text: _assert_named_master_text(d, "FT", txt, lbl),
                label="FT text",
            )
        # One Undo reverts the Word text box text edit to its prior state for every lookup mode.
        um.undo()
        _flush_pages(doc)
        assert _named_draw_shapes(doc, "FT")[-1][1].getString() == before_text, f"FT undo {mode}"

    # 5. Delete header line, header TextShape, and footer Word text box by first, last, and name + Undo + roundtrip.
    for shape_name in ("HL", "HT", "FT"):
        for mode in ("last", "first", "name"):
            ref, _master_idx = _ref_kwargs(shape_name, mode)
            res = delete.execute(tctx, **ref)
            assert res["status"] == "ok", f"delete {shape_name} {mode}: {res}"
            assert _named_draw_shapes(doc, shape_name) == [], f"delete {shape_name} {mode} left copies"
            if mode == "first":
                _assert_roundtrip_state(
                    ctx,
                    doc,
                    lambda d, lbl, n=shape_name: _assert_named_absent(d, n, lbl),
                    label=f"delete {shape_name}",
                )
            um.undo()
            _flush_pages(doc)
            assert len(_named_draw_shapes(doc, shape_name)) == 3, f"undo delete {shape_name} {mode}"


def _assert_named_master_text(doc, name, expected, label):
    matches = _named_draw_shapes(doc, name)
    assert len(matches) == 3, f"{label}: expected 3 copies of {name!r}, got {len(matches)}"
    assert matches[-1][1].getString() == expected, f"{label}: {name!r} text={matches[-1][1].getString()!r}"


def _assert_named_absent(doc, name, label):
    assert _named_draw_shapes(doc, name) == [], f"{label}: {name!r} returned after reopen"


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_writer_header_footer_lists_counts_ambiguity_and_tools_uno(ctx, doc):
    """Verify summary/count/page_get_objects, same-name ambiguity, align/group/connect, and watermark delete."""
    from plugin.writer.structural import GetPageObjects
    from plugin.writer.watermark import PageSetWatermark

    style = _make_header_line_and_textbox(doc, with_word_box=True)
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    hl_master = _named_draw_shapes(doc, "HL")[-1][0]
    ht_master = _named_draw_shapes(doc, "HT")[-1][0]
    ft_master = _named_draw_shapes(doc, "FT")[-1][0]

    # shape_count reports 3 real shapes (not 9 page copies).
    cnt = ShapeCount().execute(tctx)
    assert cnt["status"] == "ok" and cnt["count"] == 3, cnt
    cnt_h = ShapeCount().execute(tctx, match="H*")
    assert cnt_h["status"] == "ok" and cnt_h["count"] == 2, cnt_h

    def _rows(result):
        return sorted((s["name"], s["index"], s.get("location")) for s in result["shapes"])

    expected_rows = [("FT", ft_master, "footer"), ("HL", hl_master, "header"), ("HT", ht_master, "header")]

    # shape_get_summary reports each shape once with its working index and header/footer location.
    summary = GetDrawSummary().execute(tctx)
    assert summary["status"] == "ok", summary
    assert _rows(summary) == expected_rows, summary

    # page_get_objects reports each shape once per page with its working index and location.
    pgo = GetPageObjects()
    for pg in (0, 1, 2):
        res = pgo.execute(tctx, page=pg)
        assert res["status"] == "ok", res
        assert _rows(res) == expected_rows, f"page {pg}: {res}"

    # Different first-page header separates page 0 from pages 1 and 2 while keeping working indices.
    style.setPropertyValue("FirstIsShared", False)
    ht_first = style.getPropertyValue("HeaderTextFirst")
    first_line = doc.createInstance("com.sun.star.drawing.LineShape")
    first_line.setSize(Size(6000, 10))
    first_line.Name = "HL_FIRST"
    ht_first.insertTextContent(ht_first.getStart(), first_line, False)
    _flush_pages(doc)

    hl_master = _named_draw_shapes(doc, "HL")[-1][0]
    ht_master = _named_draw_shapes(doc, "HT")[-1][0]
    ft_master = _named_draw_shapes(doc, "FT")[-1][0]
    first_master = _named_draw_shapes(doc, "HL_FIRST")[-1][0]

    p0_names = {s["name"]: (s["index"], s.get("location")) for s in pgo.execute(tctx, page=0)["shapes"]}
    p1_names = {s["name"]: (s["index"], s.get("location")) for s in pgo.execute(tctx, page=1)["shapes"]}
    assert "HL_FIRST" in p0_names and p0_names["HL_FIRST"] == (first_master, "header"), p0_names
    assert "HL" not in p0_names and "HT" not in p0_names, p0_names
    assert p1_names["HL"] == (hl_master, "header") and p1_names["HT"] == (ht_master, "header"), p1_names
    assert "HL_FIRST" not in p1_names, p1_names

    # Restore shared header so all 3 pages share HeaderText again.
    style.setPropertyValue("FirstIsShared", True)
    _flush_pages(doc)

    # Two different shapes with the same name in the header are still ambiguous by name, listing only masters.
    ht = style.getPropertyValue("HeaderText")
    dup_line = doc.createInstance("com.sun.star.drawing.LineShape")
    dup_line.setSize(Size(3000, 10))
    dup_line.Name = "HL"
    ht.insertTextContent(ht.getStart(), dup_line, False)
    _flush_pages(doc)
    ambig = UpsertShape().execute(tctx, action="edit", name="HL", width=2500)
    assert ambig["status"] == "error" and "Several shapes named 'HL'" in ambig["message"], ambig
    hl_slots = [i for i, _s in _named_draw_shapes(doc, "HL")]
    assert len(hl_slots) == 6, hl_slots
    # Editing the second HL via its first copy index modifies only the second HL, not the first.
    second_copy_idx = hl_slots[3]
    res_dup = UpsertShape().execute(tctx, action="edit", index=second_copy_idx, width=2500)
    assert res_dup["status"] == "ok", res_dup
    assert DeleteShape().execute(tctx, index=second_copy_idx)["status"] == "ok"
    _flush_pages(doc)
    _assert_all_copies_size(doc, "HL", 8000, 10, label="original HL survives")

    # Align, distribute, connect, and group go through the same real-shape lookup (rejecting copy+master duplicate).
    ht2 = doc.createInstance("com.sun.star.drawing.TextShape")
    ht2.setSize(Size(2000, 500))
    ht2.Name = "HT2"
    ht2.setPropertyValue("AnchorType", AT_PARAGRAPH)
    ht.insertTextContent(ht.getStart(), ht2, False)
    ht3 = doc.createInstance("com.sun.star.drawing.TextShape")
    ht3.setSize(Size(2000, 500))
    ht3.Name = "HT3"
    ht3.setPropertyValue("AnchorType", AT_PARAGRAPH)
    ht.insertTextContent(ht.getStart(), ht3, False)
    _flush_pages(doc)

    ht_first_copy = _named_draw_shapes(doc, "HT")[0][0]
    ht_last_master = _named_draw_shapes(doc, "HT")[-1][0]
    ht2_first_copy = _named_draw_shapes(doc, "HT2")[0][0]
    ht3_first_copy = _named_draw_shapes(doc, "HT3")[0][0]

    dup_align = AlignShapes().execute(tctx, indices=[ht_first_copy, ht_last_master], alignment="top")
    assert dup_align["status"] == "error" and "Duplicate" in dup_align["message"], dup_align

    aligned = AlignShapes().execute(tctx, indices=[ht_first_copy, ht2_first_copy], alignment="top")
    assert aligned["status"] == "ok", aligned
    assert aligned["indices"] == [ht_last_master, _named_draw_shapes(doc, "HT2")[-1][0]], aligned

    dist = DistributeShapes().execute(tctx, indices=[ht_first_copy, ht2_first_copy, ht3_first_copy], axis="horizontal")
    assert dist["status"] == "ok", dist

    conn = ConnectShapes().execute(tctx, start=ht_first_copy, end=ht2_first_copy)
    assert conn["status"] == "ok", conn

    grp = GroupShapes().execute(tctx, indices=[ht2_first_copy, ht3_first_copy], name="HGroup")
    assert grp["status"] == "ok", grp

    # Watermark: page_set_watermark(text="") removes all page-style watermarks and warns that Undo
    # will not bring it back; shape_delete via a first copy index removes the active page style's
    # watermark (all 3 copies, holds after .docx reopen, and Undo restores it). The Undo comes last
    # because it leaves the restored shape selected, and removing a selected watermark can leave the
    # .uno:Watermark status disabled.
    from plugin.writer.watermark import read_watermark

    dp = doc.getDrawPage()

    def _watermark_slots():
        _flush_pages(doc)
        return [i for i in range(dp.getCount()) if dp.getByIndex(i).Name.startswith("PowerPlusWaterMarkObject")]

    wm_set = PageSetWatermark().execute(tctx, text="DRAFT")
    assert wm_set["status"] == "ok", wm_set
    assert len(_watermark_slots()) >= 3

    wm_clear = PageSetWatermark().execute(tctx, text="")
    assert wm_clear["status"] == "ok", wm_clear
    assert "warning" in wm_clear, wm_clear
    assert _watermark_slots() == []

    wm_set = PageSetWatermark().execute(tctx, text="DRAFT")
    assert wm_set["status"] == "ok", wm_set
    wm_slots = _watermark_slots()
    wm_before = len(wm_slots)
    assert wm_before >= 3, wm_slots

    del_wm = DeleteShape().execute(tctx, index=wm_slots[0])
    assert del_wm["status"] == "ok", del_wm
    wm_after = _watermark_slots()
    assert len(wm_after) == wm_before - 3, (wm_before, len(wm_after))
    assert (read_watermark(ctx, doc) or {}).get("text") == ""
    reloaded, path = _roundtrip_writer(ctx, doc, ".docx", "MS Word 2007 XML")
    try:
        assert (read_watermark(ctx, reloaded) or {}).get("text") == ""
    finally:
        TestingFactory.close_doc(reloaded)
        if os.path.exists(path):
            os.unlink(path)
    doc.getUndoManager().undo()
    assert len(_watermark_slots()) == wm_before
    assert (read_watermark(ctx, doc) or {}).get("text") == "DRAFT"


def _insert_in_container(doc, xtext, names, service="com.sun.star.text.ContentControl"):
    """Anchor as-character CustomShapes in *xtext*'s last paragraph and wrap its text in one *service* object."""
    cur = xtext.createTextCursor()
    cur.gotoEnd(False)
    xtext.insertString(cur, "ab", False)
    cur.goLeft(1, False)
    for name in names:
        shape = doc.createInstance("com.sun.star.drawing.CustomShape")
        shape.setSize(Size(1000, 500))
        shape.Name = name
        shape.setPropertyValue("AnchorType", AS_CHARACTER)
        xtext.insertTextContent(cur, shape, False)
    sel = xtext.createTextCursor()
    sel.gotoEnd(False)
    sel.gotoStartOfParagraph(True)
    xtext.insertTextContent(sel, doc.createInstance(service), True)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shapes_inside_content_controls_stay_listed_uno(ctx, doc):
    """Shapes in content controls and metadata are listed once, in a table cell and in a 3-page header."""
    style = _make_three_page_header_doc(doc)
    body = doc.getText()
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 2)
    body.insertTextContent(body.getEnd(), table, False)
    _insert_in_container(doc, table.getCellByName("A1"), ["CellStamp"])
    _insert_in_container(doc, table.getCellByName("B1"), ["Twin", "Twin"])

    header = style.getPropertyValue("HeaderText")
    _insert_in_container(doc, header, ["HeadStamp"])
    header.insertControlCharacter(header.getEnd(), PARAGRAPH_BREAK, False)
    _insert_in_container(doc, header, ["HeadField"], service="com.sun.star.text.textfield.MetadataField")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setSize(Size(3000, 800))
    frame.setName("HeadFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getEnd(), frame, False)
    _flush_pages(doc)

    header_names = ("HeadStamp", "HeadField", "HeadFrame")
    slots = {name: [i for i, _s in _named_draw_shapes(doc, name)] for name in (*header_names, "CellStamp", "Twin")}
    for name in header_names:
        assert len(slots[name]) == 3, slots
    assert len(slots["CellStamp"]) == 1 and len(slots["Twin"]) == 2, slots

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    summary = GetDrawSummary().execute(tctx)
    assert summary["status"] == "ok", summary
    listed = sorted((r["name"], r["index"]) for r in summary["shapes"])
    expected = [(name, slots[name][-1]) for name in (*header_names, "CellStamp")]
    expected += [("Twin", i) for i in slots["Twin"]]
    assert listed == sorted(expected), (summary, slots)
    assert ShapeCount().execute(tctx)["count"] == len(expected)

    page = doc.getDrawPage()
    for name in (*header_names, "CellStamp"):
        for ref in ({"name": name}, {"index": slots[name][0]}):
            addr, _shape, _parent, err = find_shape_on_page(page, **ref)
            assert (addr, err) == (slots[name][-1], None), (name, ref, addr, err)
    for i in slots["Twin"]:
        assert find_shape_on_page(page, index=i)[0] == i, slots


def _writer_caption_box(doc, *paragraphs):
    """A Writer text box named CaptionBox that holds *paragraphs*; returns (shape, box XText)."""
    shape = doc.createInstance("com.sun.star.drawing.CustomShape")
    shape.setSize(Size(6000, 4000))
    shape.Name = "CaptionBox"
    doc.getDrawPage().add(shape)
    shape.setPropertyValue("TextBox", True)
    text = shape.getPropertyValue("TextBoxContent").getText()
    cursor = text.createTextCursor()
    for i, paragraph in enumerate(paragraphs):
        if i:
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        text.insertString(cursor, paragraph, False)
    return shape, text


def _anchor_picture(doc, text, name, anchor):
    """Anchor a small picture at the start of *text*."""
    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "dot.png")
        with open(img_path, "wb") as f:
            f.write(png_bytes(4, 4, (20, 80, 200)))
        cursor = text.createTextCursor()
        cursor.gotoStart(False)
        pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        pic.setName(name)
        pic.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        pic.setPropertyValue("AnchorType", anchor)
        pic.setPropertyValue("Width", 500)
        pic.setPropertyValue("Height", 500)
        text.insertTextContent(cursor, pic, False)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_drawing_picture_uno(ctx, doc):
    """A picture that is a drawing shape in the box's text survives new text."""
    shape, text = _writer_caption_box(doc, "Old caption")
    pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    pic.Name = "DrawingPic"
    pic.setSize(Size(500, 500))
    pic.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getStart(), pic, False)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert [s.Name for _i, s in _named_draw_shapes(doc, "DrawingPic")] == ["DrawingPic"]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_table_without_picture_uno(ctx, doc):
    """Editing text on a Writer text box holding only a table keeps the table and warns about cell text."""
    shape, text = _writer_caption_box(doc, "Old caption")
    cell = _append_table(doc, text).getCellByName("A1")
    cell.setString("cell text")

    _edit_caption_box(ctx, doc, "New words", warnings=[_TABLE_TEXT_WARNING])

    assert "New words" in shape.getString()
    assert doc.getTextTables().getCount() == 1
    assert cell.getString() == "cell text"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_chart_object_frame_and_shape_uno(ctx, doc):
    """Editing text on a Writer text box keeps inline charts, embedded objects, nested frames, and shapes."""
    shape, text = _writer_caption_box(doc, "Old caption")
    for name, clsid in (
        ("BoxChart", "12dcae26-281f-416f-a234-c3086127382e"),
        ("BoxMath", "078B7ABA-54FC-457F-8551-6147E776A997"),
    ):
        obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        obj.setName(name)
        obj.setPropertyValue("CLSID", clsid)
        obj.setPropertyValue("AnchorType", AS_CHARACTER)
        text.insertTextContent(text.getStart(), obj, False)
    nested = doc.createInstance("com.sun.star.text.TextFrame")
    nested.setName("BoxFrame")
    nested.setSize(Size(1000, 500))
    nested.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getStart(), nested, False)
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.Name = "BoxRect"
    rect.setSize(Size(800, 400))
    rect.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getStart(), rect, False)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert doc.getEmbeddedObjects().hasByName("BoxChart")
    assert doc.getEmbeddedObjects().hasByName("BoxMath")
    assert doc.getTextFrames().hasByName("BoxFrame")
    assert [s.Name for _i, s in _named_draw_shapes(doc, "BoxRect")] == ["BoxRect"]


def _assert_text_box_refused(doc, res, boxes, undo_before, count):
    """The call named every box, added no undo step and left the page's shapes as they were."""
    assert res["status"] == "error", res
    assert res["code"] == "INVALID_PARAM", res
    for box in boxes:
        assert box in res["message"], res
    assert "one by one" in res["message"], res
    assert undo_titles(doc) == undo_before
    assert doc.getDrawPage().getCount() == count


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_text_box_uno(ctx, doc):
    _writer_caption_box(doc, "Caption")
    _anchored_rectangle(doc, doc.getText(), "Plain", 8000)
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    undo_before = undo_titles(doc)

    res = GroupShapes().execute(tctx, indices=["Plain", "CaptionBox"])

    _assert_text_box_refused(doc, res, ["CaptionBox ("], undo_before, 2)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_and_ungroup_refuse_grouped_text_boxes_uno(ctx, doc):
    """Text boxes inside a group from a Word file are found, for both tools."""
    from tests.writer.docx_objects_fixture import build_grouped_text_boxes

    reloaded, docx_path = build_grouped_text_boxes(ctx, doc, anchor_type=AT_PARAGRAPH)
    try:
        _anchored_rectangle(reloaded, reloaded.getText(), "Plain", 12000)
        tctx = ToolContext(doc=reloaded, ctx=ctx, doc_type="writer", services=None, caller="test")
        undo_before = undo_titles(reloaded)

        res = GroupShapes().execute(tctx, indices=["Grp", "Plain"])
        _assert_text_box_refused(reloaded, res, ["S0 (0.0)", "S1 (0.1)"], undo_before, 2)

        res = UngroupShape().execute(tctx, name="Grp")
        _assert_text_box_refused(reloaded, res, ["S0 (0.0)", "S1 (0.1)"], undo_before, 2)
    finally:
        close_scratch_document(reloaded)
        if os.path.exists(docx_path):
            os.unlink(docx_path)


def _shapes_in_places(doc, places):
    """Add one rectangle per ``(name, place)``; *place* is "body", "header" or "footer"."""
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    style.setPropertyValue("FooterIsOn", True)
    texts = {"body": doc.getText(), "header": style.getPropertyValue("HeaderText"), "footer": style.getPropertyValue("FooterText")}
    for i, (name, place) in enumerate(places):
        _anchored_rectangle(doc, texts[place], name, 3000 * i)


def _anchored_rectangle(doc, text, name, x):
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.setSize(Size(2000, 1000))
    rect.setPosition(Point(x, 0))
    rect.Name = name
    rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
    text.insertTextContent(text.getStart(), rect, False)


def _cell_in_new_table(doc, text):
    """Add a one-cell table at the end of *text* and return the cell."""
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(text.getEnd(), table, False)
    return table.getCellByName("A1")


def _header_with_nested_cell(doc):
    """A header shape "One", a body shape "Body", and a cell of a table nested in a header table."""
    _shapes_in_places(doc, [("One", "header"), ("Body", "body")])
    header = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard").getPropertyValue("HeaderText")
    return _cell_in_new_table(doc, _cell_in_new_table(doc, header))


def _group_one_and_two(ctx, doc):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    return GroupShapes().execute(tctx, indices=["One", "Two"])


def _assert_group_refused(ctx, doc, first, second):
    """Grouping shapes from two places is refused and leaves the document alone."""
    _shapes_in_places(doc, [("One", first), ("Two", second)])
    lookup = WriterHeaderFooterLookup(doc)
    undo_before = undo_titles(doc)

    res = _group_one_and_two(ctx, doc)

    assert res["status"] == "error", res
    assert re.search(rf"One \(\d+\) is in the {first}, Two \(\d+\) is in the {second}", res["message"]), res
    assert undo_titles(doc) == undo_before
    page = doc.getDrawPage()
    shapes = [page.getByIndex(i) for i in range(page.getCount())]
    assert sorted((s.Name, lookup.location(s) or "body") for s in shapes) == [("One", first), ("Two", second)]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_header_then_body_uno(ctx, doc):
    _assert_group_refused(ctx, doc, "header", "body")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_body_then_header_uno(ctx, doc):
    _assert_group_refused(ctx, doc, "body", "header")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_header_and_footer_uno(ctx, doc):
    _assert_group_refused(ctx, doc, "header", "footer")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_in_one_header_uno(ctx, doc):
    _shapes_in_places(doc, [("One", "header"), ("Two", "header")])
    res = _group_one_and_two(ctx, doc)
    assert res["status"] == "ok", res
    assert WriterHeaderFooterLookup(doc).location(doc.getDrawPage().getByIndex(0)) == "header"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_in_nested_header_table_uno(ctx, doc):
    cell = _header_with_nested_cell(doc)
    _anchored_rectangle(doc, cell, "Two", 6000)
    res = _group_one_and_two(ctx, doc)
    assert res["status"] == "ok", res


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_body_and_nested_header_table_uno(ctx, doc):
    cell = _header_with_nested_cell(doc)
    _anchored_rectangle(doc, cell, "Two", 6000)
    res = GroupShapes().execute(ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test"), indices=["Body", "Two"])
    assert res["status"] == "error", res
    assert re.search(r"Body \(\d+\) is in the body, Two \(\d+\) is in the header", res["message"]), res


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_in_header_frame_table_uno(ctx, doc):
    _shapes_in_places(doc, [("One", "header")])
    header = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard").getPropertyValue("HeaderText")
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setSize(Size(6000, 3000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getStart(), frame, False)
    _anchored_rectangle(doc, _cell_in_new_table(doc, frame.getText()), "Two", 6000)

    res = _group_one_and_two(ctx, doc)

    assert res["status"] == "ok", res


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_in_header_text_box_table_uno(ctx, doc):
    _shapes_in_places(doc, [("One", "header")])
    header = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard").getPropertyValue("HeaderText")
    box = doc.createInstance("com.sun.star.drawing.CustomShape")
    box.setSize(Size(6000, 3000))
    box.setPropertyValue("AnchorType", AT_PARAGRAPH)
    header.insertTextContent(header.getStart(), box, False)
    box.setPropertyValue("TextBox", True)
    _anchored_rectangle(doc, _cell_in_new_table(doc, box.getPropertyValue("TextBoxContent").getText()), "Two", 6000)

    res = _group_one_and_two(ctx, doc)

    assert res["status"] == "ok", res


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_refuses_two_headers_uno(ctx, doc):
    """A first-page header and the other pages' header are two places of the same kind."""
    _shapes_in_places(doc, [("One", "header")])
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("FirstIsShared", False)
    _anchored_rectangle(doc, style.getPropertyValue("HeaderTextFirst"), "Two", 3000)

    res = _group_one_and_two(ctx, doc)

    assert res["status"] == "error", res
    assert re.search(r"One \(\d+\), Two \(\d+\) are in different headers", res["message"]), res


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_and_ungroup_refuse_unrendered_header_footer_uno(ctx, doc):
    """Unused page-style headers/footers and unshown left headers crash SwDoc::ChgAnchor on group and ungroup."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    styles = doc.getStyleFamilies().getByName("PageStyles")

    # 1. Unused page style header and footer.
    unused = doc.createInstance("com.sun.star.style.PageStyle")
    styles.insertByName("UnusedHF", unused)
    unused.setPropertyValue("HeaderIsOn", True)
    unused.setPropertyValue("FooterIsOn", True)
    for region, names in [("HeaderText", ("UH1", "UH2")), ("FooterText", ("UF1", "UF2"))]:
        text = unused.getPropertyValue(region)
        _anchored_rectangle(doc, text, names[0], 1000)
        _anchored_rectangle(doc, text, names[1], 5000)
        undo_before = undo_titles(doc)
        res = GroupShapes().execute(tctx, indices=list(names))
        assert res["status"] == "error", (region, res)
        assert res["code"] == "INVALID_PARAM", (region, res)
        assert "not shown on any page" in res["message"], (region, res)
        assert undo_titles(doc) == undo_before

    # 2. Unshown left header on an in-use page style (one-page document shows only the right page).
    std = styles.getByName("Standard")
    std.setPropertyValue("HeaderIsOn", True)
    std.setPropertyValue("HeaderIsShared", False)
    left_header = std.getPropertyValue("HeaderTextLeft")
    _anchored_rectangle(doc, left_header, "LH1", 1000)
    _anchored_rectangle(doc, left_header, "LH2", 5000)
    undo_before = undo_titles(doc)
    res = GroupShapes().execute(tctx, indices=["LH1", "LH2"])
    assert res["status"] == "error", res
    assert res["code"] == "INVALID_PARAM", res
    assert "not shown on any page" in res["message"], res
    assert undo_titles(doc) == undo_before

    # 3. Ungroup a group created while a page style was in use, after switching the page away.
    temp = doc.createInstance("com.sun.star.style.PageStyle")
    styles.insertByName("TempHF", temp)
    temp.setPropertyValue("HeaderIsOn", True)
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("PageDescName", "TempHF")
    temp_header = temp.getPropertyValue("HeaderText")
    _anchored_rectangle(doc, temp_header, "TH1", 1000)
    _anchored_rectangle(doc, temp_header, "TH2", 5000)
    grouped = GroupShapes().execute(tctx, indices=["TH1", "TH2"], name="TempGrp")
    assert grouped["status"] == "ok", grouped
    cur.gotoStart(False)
    cur.setPropertyValue("PageDescName", "Standard")
    undo_before = undo_titles(doc)
    res = UngroupShape().execute(tctx, name="TempGrp")
    assert res["status"] == "error", res
    assert res["code"] == "INVALID_PARAM", res
    assert "TempGrp" in res["message"] and "not shown on any page" in res["message"], res
    assert undo_titles(doc) == undo_before


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_hidden_tracked_changes_uno(ctx, doc):
    """Hidden tracked deletions disconnect anchors via IsAnchoredObjShown; only the lowest member triggers ChgAnchor."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    body = doc.getText()
    cur = body.createTextCursor()
    for i, text in enumerate(("one", "two deleted here", "three")):
        if i:
            body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        body.insertString(cur, text, False)
    paragraphs = list(iter_elements(body.createEnumeration()))
    second = paragraphs[1]

    def _add_at_char(name, x, para, offset):
        cur = body.createTextCursorByRange(para.getStart())
        cur.goRight(offset, False)
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        rect.setSize(Size(2000, 1000))
        rect.setPosition(Point(x, 0))
        rect.Name = name
        rect.setPropertyValue("AnchorType", AT_CHARACTER)
        body.insertTextContent(cur, rect, False)

    # Order on draw page (lowest to upper): HiddenLow (0), Visible (1), Struck1 (2), Struck2 (3), Struck3 (4).
    _add_at_char("HiddenLow", 500, paragraphs[0], 1)
    doc.getDrawPage().getByIndex(0).Visible = False
    _add_at_char("Visible", 1000, paragraphs[0], 1)
    _add_at_char("Struck1", 3000, second, 5)
    _add_at_char("Struck2", 6000, second, 5)
    _add_at_char("Struck3", 9000, second, 5)

    doc.setPropertyValue("RecordChanges", True)
    del_cur = body.createTextCursorByRange(second.getStart())
    del_cur.goRight(4, False)
    del_cur.goRight(8, True)
    del_cur.setString("")

    helper = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    frame = doc.getCurrentController().getFrame()

    def _set_show_tracked_changes(visible):
        pv = PropertyValue()
        pv.Name = "ShowTrackedChanges"
        pv.Value = visible
        helper.executeDispatch(frame, ".uno:ShowTrackedChanges", "", 0, (pv,))

    _set_show_tracked_changes(False)

    # Lowest member inside hidden struck words -> refused.
    res_refused = GroupShapes().execute(tctx, indices=["Struck1", "Struck2"], name="StruckGrp")
    assert res_refused["status"] == "error", res_refused
    assert res_refused["code"] == "INVALID_PARAM", res_refused
    assert "not shown on any page" in res_refused["message"], res_refused

    # Hidden lowest member in shown text is skipped by IsObjMarkable, so Struck1 decides -> refused.
    res_hidden_low = GroupShapes().execute(tctx, indices=["HiddenLow", "Struck1", "Struck2"], name="HiddenLowGrp")
    assert res_hidden_low["status"] == "error", res_hidden_low
    assert res_hidden_low["code"] == "INVALID_PARAM", res_hidden_low
    assert "Struck1" in res_hidden_low["message"] and "not shown on any page" in res_hidden_low["message"], res_hidden_low

    # Only the upper member inside hidden struck words -> allowed.
    res_mixed = GroupShapes().execute(tctx, indices=["Visible", "Struck3"], name="MixedGrp")
    assert res_mixed["status"] == "ok", res_mixed

    # Once tracked changes are shown again, the refused pair groups cleanly.
    _set_show_tracked_changes(True)
    res_shown = GroupShapes().execute(tctx, indices=["Struck1", "Struck2"], name="ShownGrp")
    assert res_shown["status"] == "ok", res_shown


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_group_and_ungroup_media_shape_uno(ctx, doc):
    """MediaShape has no Visible property, so _is_markable defaults it to True instead of failing."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    body = doc.getText()
    media = doc.createInstance("com.sun.star.drawing.MediaShape")
    media.setSize(Size(2000, 1000))
    media.setPosition(Point(1000, 0))
    media.Name = "Media1"
    media.setPropertyValue("AnchorType", AT_PARAGRAPH)
    body.insertTextContent(body.getStart(), media, False)
    _anchored_rectangle(doc, body, "Rect1", 5000)

    grouped = GroupShapes().execute(tctx, indices=[0, 1], name="MediaGrp")
    assert grouped["status"] == "ok", grouped
    ungrouped = UngroupShape().execute(tctx, name="MediaGrp")
    assert ungrouped["status"] == "ok", ungrouped


_TABLE_TEXT_WARNING = "Text in the table inside the box was not changed."


def _edit_caption_box(ctx, doc, new_text, *, warnings=()):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="CaptionBox", text=new_text)
    assert res["status"] == "ok", res
    assert res.get("warnings", []) == list(warnings), res


def _text_weights(text):
    """``(string, CharWeight)`` for every non-empty text run in *text*."""
    return [
        (portion.getString(), portion.CharWeight)
        for para in iter_elements(text.createEnumeration())
        for portion, kind in iter_portions(para.createEnumeration())
        if kind == "Text" and portion.getString()
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_pictures_uno(ctx, doc):
    """Editing text on a Writer text box keeps pictures anchored inside the box."""
    shape, text = _writer_caption_box(doc, "Old caption")
    _anchor_picture(doc, text, "PicInline", AS_CHARACTER)
    _anchor_picture(doc, text, "PicPara", AT_PARAGRAPH)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert doc.getGraphicObjects().hasByName("PicInline")
    assert doc.getGraphicObjects().hasByName("PicPara")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_blank_formatted_run_uno(ctx, doc):
    """A differently formatted blank run before the caption does not take the new text with it."""
    shape, text = _writer_caption_box(doc, "  Old caption")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(2, True)
    cursor.CharWeight = 150.0
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert _text_weights(text) == [("New words", 100.0)]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_replaces_sequence_caption_uno(ctx, doc):
    """A SEQ field and the text around it are all replaced by the new caption."""
    shape, text = _writer_caption_box(doc, "", "Figure ")
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)
    masters = doc.getTextFieldMasters()
    field = doc.createInstance("com.sun.star.text.textfield.SetExpression")
    field.attachTextFieldMaster(masters.getByName("com.sun.star.text.fieldmaster.SetExpression.Figure"))
    field.setPropertyValue("Content", "Figure+1")
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertTextContent(cursor, field, False)
    text.insertString(cursor, ": Old caption", False)
    doc.getTextFields().refresh()

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "\nNew words"
    assert doc.getGraphicObjects().hasByName("Pic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_paragraph_anchored_picture_uno(ctx, doc):
    """The only picture of a one-paragraph caption, anchored to that paragraph, survives."""
    shape, text = _writer_caption_box(doc, "Old caption")
    _anchor_picture(doc, text, "Pic", AT_PARAGRAPH)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert doc.getGraphicObjects().hasByName("Pic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_caption_formatting_after_picture_uno(ctx, doc):
    """A bold caption after an inline picture stays bold."""
    _shape, text = _writer_caption_box(doc, "Old caption")
    cursor = text.createTextCursor()
    cursor.gotoEnd(True)
    cursor.CharWeight = 150.0
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)
    cursor.gotoStart(False)
    cursor.goRight(1, True)
    cursor.CharWeight = 100.0

    _edit_caption_box(ctx, doc, "New words")

    assert _text_weights(text) == [("New words", 150.0)]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_drops_emptied_paragraphs_uno(ctx, doc):
    """Old paragraphs do not stay as blank lines, and blank lines in the new text do."""
    shape, text = _writer_caption_box(doc, "One", "Two", "Three")
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)

    _edit_caption_box(ctx, doc, "A\n\nB")

    assert shape.getString() == "A\n\nB"
    assert doc.getGraphicObjects().hasByName("Pic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_drops_whitespace_paragraphs_uno(ctx, doc):
    """A box with no text run does not keep the blank paragraphs the edit emptied."""
    shape, text = _writer_caption_box(doc, "  ", "  ", "  ")
    _anchor_picture(doc, text, "Pic", AT_PARAGRAPH)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "\nNew words"
    assert doc.getGraphicObjects().hasByName("Pic")


def _edit_blank_box_with_anchored_picture(ctx, doc, paragraph):
    """Edit a one-paragraph box holding *paragraph* and a picture anchored to it."""
    shape, text = _writer_caption_box(doc, paragraph)
    _anchor_picture(doc, text, "Pic", AT_PARAGRAPH)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"
    assert doc.getGraphicObjects().hasByName("Pic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_picture_on_empty_paragraph_uno(ctx, doc):
    """A box that holds only a logo keeps it when a caption is added."""
    _edit_blank_box_with_anchored_picture(ctx, doc, "")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_picture_on_blank_paragraph_uno(ctx, doc):
    """The same, when the logo's paragraph holds only spaces."""
    _edit_blank_box_with_anchored_picture(ctx, doc, "  ")


def _append_table(doc, text):
    """Add a paragraph break and a one-cell table at the end of *text*; an empty paragraph follows the table."""
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cursor, table, False)
    return table


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_table_followed_by_text_uno(ctx, doc):
    """A table with text under it is still there after the edit, a save to ODT, and a reopen."""
    _shape, text = _writer_caption_box(doc, "", "Old caption")
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)
    _append_table(doc, text).getCellByName("A1").setString("cell")
    text.insertString(text.getEnd(), "Tail", False)

    _edit_caption_box(ctx, doc, "New words", warnings=[_TABLE_TEXT_WARNING])

    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    with tempfile.TemporaryDirectory() as tmp:
        url = uno.systemPathToFileUrl(os.path.join(tmp, "box.odt"))
        doc.storeToURL(url, ())
        reopened = desktop.loadComponentFromURL(url, "_blank", 0, (PropertyValue(Name="Hidden", Value=True),))
        try:
            assert reopened.getTextTables().getCount() == 1
        finally:
            TestingFactory.close_doc(reopened)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_picture_in_table_cell_uno(ctx, doc):
    """A picture laid out in a table cell of the box survives an edit of the caption."""
    shape, text = _writer_caption_box(doc, "Old caption")
    cell = _append_table(doc, text).getCellByName("A1")
    _anchor_picture(doc, cell, "CellPic", AS_CHARACTER)

    _edit_caption_box(ctx, doc, "New words")

    assert "New words" in shape.getString()
    assert doc.getGraphicObjects().hasByName("CellPic")
    assert doc.getTextTables().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_warns_about_caption_in_table_cell_uno(ctx, doc):
    """A caption inside a table cell is not rewritten, and the result says so."""
    _shape, text = _writer_caption_box(doc, "")
    cell = _append_table(doc, text).getCellByName("A1")
    cell.setString("Old caption")
    _anchor_picture(doc, cell, "CellPic", AS_CHARACTER)

    _edit_caption_box(ctx, doc, "New words", warnings=[_TABLE_TEXT_WARNING])

    assert cell.getString() == "Old caption"
    assert doc.getGraphicObjects().hasByName("CellPic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_warns_when_empty_text_removes_object_uno(ctx, doc):
    """Clearing the caption deletes an object anchored to that paragraph, and the result warns."""
    shape, text = _writer_caption_box(doc, "Old caption")
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.Name = "BoxRect"
    rect.setSize(Size(800, 400))
    rect.setPropertyValue("AnchorType", AT_PARAGRAPH)
    text.insertTextContent(text.getStart(), rect, False)

    _edit_caption_box(ctx, doc, "", warnings=["Updating the text box removed objects inside it: BoxRect."])

    assert shape.getString() == ""
    assert _named_draw_shapes(doc, "BoxRect") == []


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_keeps_pending_deleted_picture_uno(ctx, doc):
    """A picture whose deletion is still pending stays, so rejecting the deletion can bring it back."""
    _shape, text = _writer_caption_box(doc, "Old caption")
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)
    doc.RecordChanges = True
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.goRight(1, True)
    cursor.setString("")
    doc.RecordChanges = False

    _edit_caption_box(ctx, doc, "New words")

    assert doc.getGraphicObjects().hasByName("Pic")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_box_edit_replaces_very_long_run_uno(ctx, doc):
    """An old run longer than a UNO short (32767) is removed whole."""
    shape, text = _writer_caption_box(doc, "x" * 40000)
    _anchor_picture(doc, text, "Pic", AS_CHARACTER)

    _edit_caption_box(ctx, doc, "New words")

    assert shape.getString() == "New words"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_upsert_on_text_frame_points_to_frame_set_properties_uno(ctx, doc):
    """shape_upsert on a Writer TextFrame returns an error pointing to frame_set_properties."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("Frame1")
    frame.setSize(uno.createUnoStruct("com.sun.star.awt.Size", 3000, 2000))
    doc.getText().insertTextContent(doc.getText().getStart(), frame, False)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="Frame1", width=5000)
    assert res["status"] == "error", res
    assert res["code"] == "TEXT_FRAME_OBJECT"
    assert "frame_set_properties" in res["message"]

    assert (
        UpsertShape().execute(
            tctx, action="create", shape_type="rectangle", name="Rect1", x=1000, y=1000, width=2000, height=2000
        )["status"]
        == "ok"
    )
    res_align = AlignShapes().execute(tctx, indices=["Frame1", "Rect1"], alignment="left")
    assert res_align["status"] == "error", res_align
    assert res_align["code"] == "TEXT_FRAME_OBJECT", res_align
    assert "frame_set_properties" in res_align["message"], res_align


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_frame_edit_keeps_table_and_objects_uno(ctx, doc):
    """Editing text on a plain Writer TextFrame keeps its table, cell text, and anchored objects."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("PlainFrame")
    frame.setSize(Size(6000, 4000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    text = frame.getText()
    text.insertString(text.getStart(), "Old text", False)
    _anchor_picture(doc, text, "FramePic", AS_CHARACTER)
    for name, clsid in (
        ("FrameChart", "12dcae26-281f-416f-a234-c3086127382e"),
        ("FrameMath", "078B7ABA-54FC-457F-8551-6147E776A997"),
    ):
        obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        obj.setName(name)
        obj.setPropertyValue("CLSID", clsid)
        obj.setPropertyValue("AnchorType", AS_CHARACTER)
        text.insertTextContent(text.getStart(), obj, False)
    nested = doc.createInstance("com.sun.star.text.TextFrame")
    nested.setName("NestedFrame")
    nested.setSize(Size(1000, 500))
    nested.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getStart(), nested, False)
    rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
    rect.Name = "NestedRect"
    rect.setSize(Size(800, 400))
    rect.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(text.getStart(), rect, False)
    cell = _append_table(doc, text).getCellByName("A1")
    cell.setString("cell text")
    before = frame.getString()

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="PlainFrame", text="New text")

    assert res["status"] == "ok", res
    assert res.get("warnings") == [_TABLE_TEXT_WARNING], res
    assert "New text" in frame.getString()
    assert doc.getTextTables().getCount() == 1
    assert cell.getString() == "cell text"
    assert doc.getGraphicObjects().hasByName("FramePic")
    assert doc.getEmbeddedObjects().hasByName("FrameChart")
    assert doc.getEmbeddedObjects().hasByName("FrameMath")
    assert doc.getTextFrames().hasByName("NestedFrame")
    assert [s.Name for _i, s in _named_draw_shapes(doc, "NestedRect")] == ["NestedRect"]

    doc.getUndoManager().undo()
    assert frame.getString() == before
    assert doc.getTextTables().getCount() == 1
    assert doc.getEmbeddedObjects().hasByName("FrameChart")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_frame_edit_undo_plain_uno(ctx, doc):
    """Undo of a text edit on a two-paragraph Writer TextFrame restores the exact text."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("PlainFrame")
    frame.setSize(Size(6000, 4000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    text = frame.getText()
    text.insertString(text.getStart(), "Old text\nsecond", False)
    before = frame.getString()

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="PlainFrame", text="New text")

    assert res["status"] == "ok", res
    assert frame.getString() == "New text"
    doc.getUndoManager().undo()
    assert frame.getString() == before


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_frame_bold_caption_keeps_table_cell_weight_uno(ctx, doc):
    """Formatting a Writer TextFrame caption bold leaves its table cell weight unchanged."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("PlainFrame")
    frame.setSize(Size(6000, 4000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    text = frame.getText()
    text.insertString(text.getStart(), "Old text", False)
    cell = _append_table(doc, text).getCellByName("A1")
    cell.setString("cell")

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    res = UpsertShape().execute(tctx, action="edit", name="PlainFrame", text="New", bold=True)

    assert res["status"] == "ok", res
    assert res.get("warnings") == [_TABLE_TEXT_WARNING], res
    caption_weights = [
        (portion.getString(), portion.CharWeight)
        for el in iter_elements(text.createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph")
        for portion, kind in iter_portions(el.createEnumeration())
        if kind == "Text" and portion.getString()
    ]
    assert caption_weights == [("New", 150.0)], caption_weights
    assert _text_weights(cell) == [("cell", 100.0)]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_frame_edit_reports_tracked_redlines_uno(ctx, doc):
    """A recorded text-frame text or bold edit reports tracked; fill-only stays untracked; mixed text and fill warns."""
    from plugin.framework.config import get_config, save

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("PlainFrame")
    frame.setSize(Size(6000, 4000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    text = frame.getText()
    text.insertString(text.getStart(), "Old text", False)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    prev_mode = get_config("doc.agent_edit_review_mode")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res_text = UpsertShape().execute(tctx, action="edit", name="PlainFrame", text="New text")
        assert res_text["status"] == "ok", res_text
        assert res_text.get("tracked") is True, res_text
        assert res_text.get("pending_review") is True, res_text
        assert "is not tracked" not in str(res_text.get("warning") or ""), res_text
        assert doc.getRedlines().getCount() >= 1

        # A later bold can fold into the existing redlines without raising the count.
        res_bold = UpsertShape().execute(tctx, action="edit", name="PlainFrame", bold=True)
        assert res_bold["status"] == "ok", res_bold
        assert res_bold.get("warnings") in (None, []), res_bold
        assert res_bold.get("tracked") is True, res_bold
        assert "is not tracked" not in str(res_bold.get("warning") or ""), res_bold

        before_fill = doc.getRedlines().getCount()
        res_fill = UpsertShape().execute(tctx, action="edit", name="PlainFrame", fill_color="#FF0000")
        assert res_fill["status"] == "ok", res_fill
        assert res_fill.get("tracked") is False, res_fill
        assert "is not tracked" in str(res_fill.get("warning") or ""), res_fill
        assert doc.getRedlines().getCount() == before_fill

        res_mixed = UpsertShape().execute(
            tctx, action="edit", name="PlainFrame", text="Mixed text", fill_color="#00FF00"
        )
        assert res_mixed["status"] == "ok", res_mixed
        assert res_mixed.get("tracked") is True, res_mixed
        assert "are not tracked" in str(res_mixed.get("warning") or ""), res_mixed

        text.insertString(text.getEnd(), " pending", False)
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": "record"})
        res_record = UpsertShape().execute(tctx, action="edit", name="PlainFrame", bold=True)
        assert res_record["status"] == "ok", res_record
        assert res_record.get("tracked") is False, res_record
        assert "is not tracked" in str(res_record.get("warning") or ""), res_record
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_text_frame_batch_edit_reports_tracked_redlines_uno(ctx, doc):
    """A recorded batch text-frame edit reports tracked; a mixed batch also warns."""
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("PlainFrame")
    frame.setSize(Size(6000, 4000))
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    doc.getText().insertTextContent(doc.getText().getEnd(), frame, False)
    text = frame.getText()
    text.insertString(text.getStart(), "Old text", False)

    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    created = UpsertShape().execute(
        tctx, action="create", shape_type="rectangle", name="Box", x=1000, y=1000, width=2000, height=2000
    )
    assert created["status"] == "ok", created
    doc.setPropertyValue("RecordChanges", True)
    try:
        batch_text = UpsertShapesMany().execute(
            tctx, shapes=[{"action": "edit", "name": "PlainFrame", "text": "New text"}]
        )
        assert batch_text["status"] == "ok", batch_text
        assert batch_text.get("tracked") is True, batch_text
        assert "is not tracked" not in str(batch_text.get("warning") or ""), batch_text
        assert not any("is not tracked" in str(w) for w in (batch_text.get("warnings") or [])), batch_text

        batch_mixed = UpsertShapesMany().execute(
            tctx,
            shapes=[
                {"action": "edit", "name": "PlainFrame", "text": "Again"},
                {"action": "edit", "name": "Box", "fill_color": "#FF0000"},
            ],
        )
        assert batch_mixed["status"] == "ok", batch_mixed
        assert batch_mixed.get("tracked") is True, batch_mixed
        mixed_blob = str(batch_mixed.get("warning") or "") + " ".join(
            str(w) for w in (batch_mixed.get("warnings") or [])
        )
        assert "is not tracked" in mixed_blob, batch_mixed
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_geometry_and_align_on_picture_point_to_image_set_properties_uno(ctx, doc):
    """shape_upsert geometry edits, shape_align, and shape_distribute on a Writer picture point to image_set_properties."""
    text = doc.getText()
    _anchor_picture(doc, text, "PicPara", AT_PARAGRAPH)
    _anchor_picture(doc, text, "PicInline", AS_CHARACTER)
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    assert UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="Rect1", x=1000, y=1000, width=2000, height=2000)["status"] == "ok"
    assert UpsertShape().execute(tctx, action="create", shape_type="rectangle", name="Rect2", x=4000, y=1000, width=2000, height=2000)["status"] == "ok"

    for geom_kwargs in ({"x": 2000}, {"width": 5000}):
        res = UpsertShape().execute(tctx, action="edit", name="PicPara", **geom_kwargs)
        assert res["status"] == "error", res
        assert res["code"] == "TEXT_GRAPHIC_OBJECT", res
        assert "move or resize" in res["message"], res
        assert "image_set_properties" in res["message"], res
        assert "rotated" not in res["message"], res

    for pic_name, alignment in (("PicPara", "left"), ("PicPara", "top"), ("PicInline", "left"), ("PicInline", "top")):
        res = AlignShapes().execute(tctx, indices=[pic_name, "Rect1"], alignment=alignment)
        assert res["status"] == "error", res
        assert res["code"] == "TEXT_GRAPHIC_OBJECT", res
        assert pic_name in res["message"], res
        assert "image_set_properties" in res["message"], res
        assert res["details"]["parameter"] == "indices", res

    res_both = AlignShapes().execute(tctx, indices=["PicPara", "PicInline", "Rect1"], alignment="top")
    assert res_both["status"] == "error", res_both
    assert res_both["code"] == "TEXT_GRAPHIC_OBJECT", res_both
    assert "PicPara" in res_both["message"] and "PicInline" in res_both["message"], res_both
    assert "image_set_properties" in res_both["message"], res_both
    assert res_both["details"]["parameter"] == "indices", res_both

    res_dist = DistributeShapes().execute(tctx, indices=["PicPara", "Rect1", "Rect2"], axis="horizontal")
    assert res_dist["status"] == "error", res_dist
    assert res_dist["code"] == "TEXT_GRAPHIC_OBJECT", res_dist
    assert "PicPara" in res_dist["message"], res_dist
    assert "image_set_properties" in res_dist["message"], res_dist
    assert res_dist["details"]["parameter"] == "indices", res_dist

    pic_idx = next(
        i for i in range(doc.getDrawPage().getCount()) if doc.getDrawPage().getByIndex(i).getName() == "PicPara"
    )
    rename_res = UpsertShape().execute(tctx, action="edit", index=pic_idx, name="PicRenamed", rotation_angle=0)
    assert rename_res["status"] == "ok", rename_res
    assert doc.getGraphicObjects().hasByName("PicRenamed")


def _assert_unsupported_edit_warnings(tctx, shape_idx: int, *, kind: str, hint: str) -> None:
    upsert = UpsertShape()
    empty_res = upsert.execute(tctx, action="edit", index=shape_idx, text="")
    assert empty_res["status"] == "ok", f"{kind} empty text: {empty_res!r}"
    assert not empty_res.get("warnings"), f"{kind} empty text warned: {empty_res!r}"

    for prop, value in (
        ("text", "hello"),
        ("gradient", ["#ff0000", "#0000ff"]),
        ("transparency", 50),
        ("line_width", 100),
        ("line_style", "solid"),
    ):
        res = upsert.execute(tctx, action="edit", index=shape_idx, **{prop: value})
        assert res["status"] == "ok", f"{kind} {prop}: {res!r}"
        warnings = " ".join(res.get("warnings", []))
        assert prop in warnings, f"{kind} {prop} missing from warnings: {res!r}"
        if prop == "text":
            assert hint in warnings, f"{kind} {prop} missing hint {hint!r}: {res!r}"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_edit_warns_unsupported_props_uno(ctx, doc):
    """Editing a Writer group with unsupported properties reports each one."""
    _page, start, _grouped = _group_two_rectangles(ctx, doc, "writer")
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    _assert_unsupported_edit_warnings(
        tctx,
        start,
        kind="writer group",
        hint="index (such as 2.0) or name",
    )


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_group_edit_warns_unsupported_props_uno(ctx, doc):
    """Editing an Impress group with unsupported properties reports each one."""
    _page, start, _grouped = _group_two_rectangles(ctx, doc, "impress")
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    _assert_unsupported_edit_warnings(
        tctx,
        start,
        kind="impress group",
        hint="index (such as 2.0) or name",
    )


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_table_edit_warns_unsupported_props_uno(ctx, doc):
    """Editing an Impress table shape with unsupported properties reports each one."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    table = insert_draw_table(tctx, rows=2, columns=2, data=[["A", "B"], ["C", "D"]])
    assert table["status"] == "ok", table
    _assert_unsupported_edit_warnings(
        tctx,
        table["index"],
        kind="impress table",
        hint="table_set_cell",
    )
    rot_res = UpsertShape().execute(tctx, action="edit", index=table["index"], rotation_angle=30)
    assert rot_res["status"] == "ok", f"impress table rotation_angle: {rot_res!r}"
    assert "rotation_angle" in " ".join(rot_res.get("warnings", [])), f"impress table rotation_angle missing from warnings: {rot_res!r}"


def _assert_text_box_create_sizes(ctx, doc, doc_type):
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    upsert = UpsertShape()

    # Measure LibreOffice's natural one-line height for a freshly added empty TextShape,
    # and run the short box before tall: in Calc, laying out a TextShape with text changes
    # subsequent empty TextShapes from 939 to 469 (below 600), which would skip the one-line minimum.
    ref = doc.createInstance("com.sun.star.drawing.TextShape")
    ref.setSize(Size(9000, 600))
    page.add(ref)
    one_line_h = ref.getSize().Height
    assert one_line_h > 600, f"{doc_type} expected one-line height > 600, got {one_line_h}"

    short = upsert.execute(
        tctx,
        action="create",
        shape_type="text",
        page=0,
        x=1000,
        y=5000,
        width=9000,
        height=600,
        text="Line 1",
    )
    assert short["status"] == "ok", f"{doc_type} short text box: {short!r}"
    short_shape = settled_shape(page, short["index"])
    short_size = short_shape.getSize()
    assert short_size.Width == 9000, f"{doc_type} short width={short_size.Width}"
    assert short_size.Height == one_line_h, f"{doc_type} short height={short_size.Height} expected one-line {one_line_h}"

    tall = upsert.execute(
        tctx,
        action="create",
        shape_type="text",
        page=0,
        x=1000,
        y=1000,
        width=9000,
        height=3000,
        text="Line 1\nLine 2\nLine 3",
    )
    assert tall["status"] == "ok", f"{doc_type} tall text box: {tall!r}"
    tall_shape = settled_shape(page, tall["index"])
    tall_size = tall_shape.getSize()
    assert (tall_size.Width, tall_size.Height) == (9000, 3000), f"{doc_type} tall size=({tall_size.Width}, {tall_size.Height})"
    assert abs(tall["bbox"]["height"] - 3000) <= 5, f"{doc_type} tall bbox={tall['bbox']!r}"
    assert tall_shape.getPropertyValue("TextAutoGrowHeight") is False
    assert tall_shape.getPropertyValue("TextAutoGrowWidth") is False
    assert tall_shape.getPropertyValue("TextFitToSize") == uno.Enum("com.sun.star.drawing.TextFitToSizeType", "AUTOFIT")

    sized = upsert.execute(
        tctx,
        action="create",
        shape_type="text",
        page=0,
        x=1000,
        y=8000,
        width=9000,
        height=3000,
        text="Line 1\nLine 2",
        font_size=24,
    )
    assert sized["status"] == "ok", f"{doc_type} sized text box: {sized!r}"
    sized_shape = settled_shape(page, sized["index"])
    assert (sized_shape.getSize().Width, sized_shape.getSize().Height) == (9000, 3000)
    assert sized_shape.getPropertyValue("TextFitToSize") == uno.Enum("com.sun.star.drawing.TextFitToSizeType", "NONE")
    assert sized_shape.getPropertyValue("CharHeight") == 24.0


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_text_box_create_size_uno(ctx, doc):
    _assert_text_box_create_sizes(ctx, doc, "impress")


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_text_box_create_size_uno(ctx, doc):
    _assert_text_box_create_sizes(ctx, doc, "draw")


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_text_box_create_size_uno(ctx, doc):
    _assert_text_box_create_sizes(ctx, doc, "calc")


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_text_box_edit_keeps_autogrow_and_undo_uno(ctx, doc):
    """Text-only edit on a growing TextShape keeps AutoGrow on, grows height, and undoes in one step."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = doc.createInstance("com.sun.star.drawing.TextShape")
    page.add(shape)
    shape.Name = "GrowingBox"
    shape.setSize(Size(9000, 1000))
    shape.setPropertyValue("TextAutoGrowHeight", True)
    shape.setString("One line")
    before_h = shape.getSize().Height
    assert shape.getPropertyValue("TextAutoGrowHeight") is True
    doc.getUndoManager().clear()

    four_lines = "Line 1\nLine 2\nLine 3\nLine 4"
    res = UpsertShape().execute(tctx, action="edit", page=0, name="GrowingBox", text=four_lines)
    assert res["status"] == "ok", res
    assert shape.getString() == four_lines
    assert shape.getPropertyValue("TextAutoGrowHeight") is True
    assert shape.getSize().Height > before_h, f"expected height > {before_h}, got {shape.getSize().Height}"

    undone = Undo().execute(tctx, steps=1, include_user_edits=True)
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    assert shape.getString() == "One line"
    assert shape.getSize().Height == before_h, f"expected Undo height {before_h}, got {shape.getSize().Height}"
    assert shape.getPropertyValue("TextAutoGrowHeight") is True


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_empty_text_box_grows_uno(ctx, doc):
    """A text box created without text keeps the requested height and still grows when filled."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="text",
        page=0,
        x=1000,
        y=1000,
        width=9000,
        height=2000,
        name="EmptyGrowBox",
    )
    assert res["status"] == "ok", res
    shape = settled_shape(page, res["index"])
    assert shape.getSize().Height == 2000, f"expected height 2000, got {shape.getSize().Height}"
    assert shape.getPropertyValue("TextAutoGrowHeight") is True

    shape.setString("\n".join(f"Line {i}" for i in range(1, 9)))
    assert shape.getSize().Height > 2000, f"expected height > 2000 after 8 lines, got {shape.getSize().Height}"


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_text_box_edit_undo_keeps_min_height_uno(ctx, doc):
    """Undo of a text-only edit on a growing box does not raise TextMinimumFrameHeight."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="impress", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = doc.createInstance("com.sun.star.drawing.TextShape")
    page.add(shape)
    shape.Name = "MinHeightBox"
    shape.setPosition(Point(1000, 9000))
    shape.setSize(Size(9000, 1000))
    shape.setPropertyValue("TextAutoGrowHeight", True)
    shape.setPropertyValue("TextMinimumFrameHeight", 100)
    shape.setString("\n".join(f"Line {i}" for i in range(1, 5)))
    before_h = shape.getSize().Height
    before_min = shape.getPropertyValue("TextMinimumFrameHeight")
    assert before_min == 100, f"expected min height 100, got {before_min}"
    doc.getUndoManager().clear()

    res = UpsertShape().execute(
        tctx,
        action="edit",
        page=0,
        name="MinHeightBox",
        text="\n".join(f"Line {i}" for i in range(1, 9)),
    )
    assert res["status"] == "ok", res
    assert shape.getSize().Height > before_h

    undone = Undo().execute(tctx, steps=1, include_user_edits=True)
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    assert shape.getPropertyValue("TextMinimumFrameHeight") == 100
    shape.setString("x")
    assert shape.getSize().Height < before_h, f"expected height < {before_h} for one line, got {shape.getSize().Height}"


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_centered_text_box_edit_undo_position_uno(ctx, doc):
    """Undo of a text-only edit on a vertically centred Writer TextShape keeps its position."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    shape = doc.createInstance("com.sun.star.drawing.TextShape")
    shape.setPropertyValue("AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AT_PAGE"))
    page.add(shape)
    shape.Name = "CenteredGrowBox"
    shape.setPropertyValue("AnchorPageNo", 1)
    shape.setPropertyValue("HoriOrient", 0)
    shape.setPropertyValue("VertOrient", 0)
    shape.setPosition(Point(1000, 9000))
    shape.setSize(Size(9000, 1000))
    shape.setPropertyValue("TextVerticalAdjust", uno.Enum("com.sun.star.drawing.TextVerticalAdjust", "CENTER"))
    shape.setPropertyValue("TextAutoGrowHeight", True)
    shape.setPropertyValue("TextMinimumFrameHeight", 100)
    shape.setString("\n".join(f"Line {i}" for i in range(1, 5)))
    before_pos = shape.getPosition()
    before_h = shape.getSize().Height
    doc.getUndoManager().clear()

    res = UpsertShape().execute(
        tctx,
        action="edit",
        page=0,
        name="CenteredGrowBox",
        text="\n".join(f"Line {i}" for i in range(1, 9)),
    )
    assert res["status"] == "ok", res
    assert shape.getSize().Height > before_h

    undone = Undo().execute(tctx, steps=1, include_user_edits=True)
    assert undone.get("status") == "ok" and undone.get("undone") == 1, undone
    after_pos = shape.getPosition()
    assert (after_pos.X, after_pos.Y) == (before_pos.X, before_pos.Y), (
        f"expected position ({before_pos.X}, {before_pos.Y}), got ({after_pos.X}, {after_pos.Y})"
    )
    assert shape.getSize().Height == before_h


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_batch_failure_drops_edit_of_created_shape_uno(ctx, doc):
    """A failed Draw batch that edited a shape it created removes that shape, leaves applied_edits empty, and keeps undo unchanged."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    page = DrawBridge(doc).get_pages().getByIndex(0)
    old_res = UpsertShape().execute(
        tctx,
        action="create",
        shape_type="rectangle",
        name="OLD",
        x=1000,
        y=1000,
        width=2000,
        height=1500,
    )
    assert old_res["status"] == "ok", old_res
    undo_before = undo_titles(doc)

    res = UpsertShapesMany().execute_safe(
        tctx,
        shapes=[
            {"action": "create", "shape_type": "rectangle", "name": "MA", "x": 4000, "y": 4000, "width": 2000, "height": 1500},
            {"action": "edit", "name": "MA", "fill_color": "#336699"},
            {"action": "edit", "name": "NoSuchShape", "x": 1, "y": 1},
        ],
    )
    assert res["status"] == "error", res
    assert res["details"]["applied_edits"] == [], res
    assert "earlier edits remain" not in res["message"], res
    assert page.getCount() == 1
    assert page.getByIndex(0).Name == "OLD"
    assert undo_titles(doc) == undo_before


def _shape_by_name(page, name: str):
    for i in range(page.getCount()):
        candidate = page.getByIndex(i)
        if candidate.Name == name:
            return candidate
    raise AssertionError(f"shape {name!r} not found")


@native_test
@with_native_doc("draw", reuse=False)
def test_shape_align_flipped_custom_shape_undo_redo_uno(ctx, doc):
    """Aligning a flipped Draw custom shape keeps its visible top-left across Undo and Redo."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    upsert = UpsertShape()
    assert upsert.execute(tctx, action="create", shape_type="rectangle", name="AREF", x=2000, y=9000, width=4000, height=2000)["status"] == "ok"
    assert upsert.execute(tctx, action="create", shape_type="isosceles-triangle", name="AFY", x=8000, y=9000, width=4000, height=2000, flip_v=True)["status"] == "ok"

    um = doc.getUndoManager()
    assert AlignShapes().execute(tctx, indices=["AREF", "AFY"], alignment="left")["status"] == "ok"
    page = doc.getDrawPages().getByIndex(0)
    g = shape_geometry(_shape_by_name(page, "AFY"))
    assert g is not None and (g["x"], g["y"]) == (2000, 9000), g

    um.undo()
    g = shape_geometry(_shape_by_name(page, "AFY"))
    assert g is not None and (g["x"], g["y"]) == (8000, 9000), g

    um.redo()
    g = shape_geometry(_shape_by_name(page, "AFY"))
    assert g is not None and (g["x"], g["y"]) == (2000, 9000), g


@native_test
@with_native_doc("draw", reuse=False)
def test_shape_edit_size_keeps_reversed_line_direction_uno(ctx, doc):
    """Editing width or height on a reversed Draw line keeps its box and start corner."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    upsert = UpsertShape()
    page = doc.getDrawPages().getByIndex(0)

    assert upsert.execute(tctx, action="create", shape_type="line", name="UL", x=8000, y=14000, width=-3000, height=-2000)["status"] == "ok"
    assert upsert.execute(tctx, action="edit", name="UL", height=3000)["status"] == "ok"
    ul = _shape_by_name(page, "UL")
    pts = ul.getPropertyValue("PolyPolygon")[0]
    assert pts[0].X > pts[1].X and pts[0].Y > pts[1].Y, pts
    g = shape_geometry(ul)
    assert g is not None and abs(g["x"] - 5000) <= 2 and abs(g["y"] - 12000) <= 2 and abs(g["height"] - 3000) <= 2, g

    assert upsert.execute(tctx, action="create", shape_type="line", name="UR", x=1000, y=8000, width=4000, height=-3000)["status"] == "ok"
    assert upsert.execute(tctx, action="edit", name="UR", width=6000)["status"] == "ok"
    ur = _shape_by_name(page, "UR")
    pts = ur.getPropertyValue("PolyPolygon")[0]
    assert pts[0].X < pts[1].X and pts[0].Y > pts[1].Y, pts
    g = shape_geometry(ur)
    assert g is not None and abs(g["x"] - 1000) <= 2 and abs(g["y"] - 5000) <= 2 and abs(g["width"] - 6000) <= 2, g


@native_test
@with_native_doc("writer", reuse=False)
def test_shape_edit_size_keeps_reversed_line_direction_writer_uno(ctx, doc):
    """Editing width or height on a reversed Writer line keeps its box and start corner."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="writer", services=None, caller="test")
    upsert = UpsertShape()
    page = doc.getDrawPage()

    assert upsert.execute(tctx, action="create", shape_type="line", name="WUL", x=8000, y=14000, width=-3000, height=-2000)["status"] == "ok"
    assert upsert.execute(tctx, action="edit", name="WUL", height=3000)["status"] == "ok"
    ul = _shape_by_name(page, "WUL")
    pts = ul.getPropertyValue("PolyPolygon")[0]
    assert pts[0].X > pts[1].X and pts[0].Y > pts[1].Y, pts
    g = shape_geometry(ul)
    assert g is not None and abs(g["x"] - 5000) <= 2 and abs(g["y"] - 12000) <= 2 and abs(g["height"] - 3000) <= 2, g

    assert upsert.execute(tctx, action="create", shape_type="line", name="WUR", x=1000, y=8000, width=4000, height=-3000)["status"] == "ok"
    assert upsert.execute(tctx, action="edit", name="WUR", width=6000)["status"] == "ok"
    ur = _shape_by_name(page, "WUR")
    pts = ur.getPropertyValue("PolyPolygon")[0]
    assert pts[0].X < pts[1].X and pts[0].Y > pts[1].Y, pts
    g = shape_geometry(ur)
    assert g is not None and abs(g["x"] - 1000) <= 2 and abs(g["y"] - 5000) <= 2 and abs(g["width"] - 6000) <= 2, g


@native_test
@with_native_doc("draw", reuse=False)
def test_corner_radius_keeps_flip_uno(ctx, doc):
    """Editing corner_radius on a flipped round-rectangle preserves MirroredX."""
    tctx = ToolContext(doc=doc, ctx=ctx, doc_type="draw", services=None, caller="test")
    upsert = UpsertShape()
    page = doc.getDrawPages().getByIndex(0)

    assert upsert.execute(tctx, action="create", shape_type="round-rectangle", name="FRH", x=2000, y=2000, width=4000, height=2000, flip_h=True)["status"] == "ok"
    before_adj = custom_shape_geometry(_shape_by_name(page, "FRH")).get("AdjustmentValues")
    assert upsert.execute(tctx, action="edit", name="FRH", corner_radius=500)["status"] == "ok"
    geom = custom_shape_geometry(_shape_by_name(page, "FRH"))
    assert geom.get("MirroredX") is True, geom
    after_adj = geom.get("AdjustmentValues")
    assert after_adj and after_adj[0].Value == 5400 and (not before_adj or after_adj[0].Value != before_adj[0].Value), geom
