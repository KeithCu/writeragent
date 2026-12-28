# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""One undo step for every object tool call, in all four apps.

Each row edits the document, then checks that exactly one undo step was added,
that Undo brings the objects back as they were, and that Redo edits them again.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any

import uno
from com.sun.star.awt import Size
from com.sun.star.beans import PropertyValue
from com.sun.star.chart.ChartDataRowSource import COLUMNS
from com.sun.star.drawing import Hatch
from com.sun.star.text import GraphicCrop
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH

from plugin.doc.compound_undo import UndoLock, undo_titles
from plugin.draw.bridge import DrawBridge
from plugin.framework.tool import SelectionPin, ToolContext
from plugin.testing_runner import native_test
from tests.testing_utils import png_bytes, with_native_doc

_SHAPE_PROPS = (
    "FillColor", "FillStyle", "LineColor", "LineWidth", "LineStyle", "LineStart", "LineEnd",
    "CharColor", "CharHeight", "CharWeight", "TextHorizontalAdjust", "TextVerticalAdjust", "ZOrder", "CornerRadius",
    "RotateAngle", "GraphicCrop", "Title", "Description",
)


def _value(obj: Any, name: str) -> Any:
    try:
        value = obj.getPropertyValue(name)
    except Exception:
        return None
    if hasattr(value, "value") and hasattr(value, "typeName"):  # uno.Enum
        return value.value
    if name == "GraphicCrop":
        return (value.Top, value.Bottom, value.Left, value.Right)
    return value


def _geometry(shape: Any) -> Any:
    try:
        props = shape.getPropertyValue("CustomShapeGeometry")
    except Exception:
        return None
    wanted = {"MirroredX", "MirroredY", "AdjustmentValues"}
    out = {}
    for prop in props:
        if prop.Name in wanted:
            value = prop.Value
            if prop.Name == "AdjustmentValues":
                value = tuple(a.Value for a in value)
            elif not value:
                continue
            out[prop.Name] = value
    return out


def _chart_state(model: Any) -> Any:
    diagram = model.getDiagram()
    data = model.getData()
    coords = model.getFirstDiagram().getCoordinateSystems()
    series = [s for coord in coords for ctype in coord.getChartTypes() for s in ctype.getDataSeries()]
    return (
        diagram.getDiagramType(),
        diagram.getPropertyValue("Dim3D"),
        diagram.getPropertyValue("Stacked"),
        diagram.getPropertyValue("Percent"),
        model.HasMainTitle and model.getTitle().String,
        model.HasSubTitle and model.getSubTitle().String,
        model.HasLegend and model.getLegend().Alignment.value,
        model.getPageBackground().getPropertyValue("FillColor"),
        model.getPageBackground().getPropertyValue("FillStyle").value,
        tuple(s.getPropertyValue("Color") for s in series),
        data.getData(),
        data.getRowDescriptions(),
        data.getColumnDescriptions(),
    )


class _Place(tuple):
    """A shape's x, y, width and height, the only values compared with a tolerance."""


def _shape_state(shape: Any) -> tuple[Any, ...]:
    # A connector is routed when its bounds are read, as a repaint does.
    _value(shape, "BoundRect")
    size = shape.getSize()
    try:
        pos = shape.getPosition()
        x, y = pos.X, pos.Y
    except Exception:
        # A Writer picture or chart in the text has no position of its own.
        x, y = None, None
    state: list[Any] = [shape.getShapeType(), getattr(shape, "Name", ""), _Place((x, y, size.Width, size.Height))]
    state.extend(_value(shape, p) for p in _SHAPE_PROPS)
    state.append(_geometry(shape))
    try:
        state.append(shape.getString())
    except Exception:
        state.append(None)
    try:
        control = shape.getControl()
        state.append(tuple(_value(control, p) for p in ("Label", "Text", "State", "StringItemList", "SelectedItems")))
    except Exception:
        state.append(None)
    try:
        graphic = shape.getPropertyValue("Graphic")
        state.append((graphic.getPropertyValue("SizePixel").Width, graphic.getPropertyValue("SizePixel").Height))
    except Exception:
        state.append(None)
    try:
        if shape.supportsService("com.sun.star.drawing.GroupShape"):
            state.append(tuple(_shape_state(shape.getByIndex(i)) for i in range(shape.getCount())))
    except Exception:
        pass
    return tuple(state)


def _charts(doc: Any, doc_type: str) -> list[Any]:
    out: list[Any] = []
    if doc_type == "calc":
        for i in range(doc.getSheets().getCount()):
            charts = doc.getSheets().getByIndex(i).getCharts()
            for name in charts.getElementNames():
                chart = charts.getByName(name)
                ranges = tuple((r.StartColumn, r.StartRow, r.EndColumn, r.EndRow) for r in chart.getRanges())
                # No name: LibreOffice's own Redo of a Calc chart insert brings it back as "Object N".
                out.append((ranges, _chart_state(chart.getEmbeddedObject())))
    elif doc_type == "writer":
        objects = doc.getEmbeddedObjects()
        for name in objects.getElementNames():
            obj = objects.getByName(name)
            out.append((name, obj.Width, obj.Height, _chart_state(obj.getEmbeddedObject())))
    else:
        pages = doc.getDrawPages()
        for i in range(pages.getCount()):
            page = pages.getByIndex(i)
            for j in range(page.getCount()):
                shape = page.getByIndex(j)
                if shape.supportsService("com.sun.star.drawing.OLE2Shape") and shape.Model is not None:
                    out.append((shape.Name, _chart_state(shape.Model)))
    return out


def _snapshot(doc: Any, doc_type: str) -> dict[str, Any]:
    pages = DrawBridge(doc).get_pages()
    shapes = []
    for i in range(pages.getCount()):
        page = pages.getByIndex(i)
        shapes.append(tuple(_shape_state(page.getByIndex(j)) for j in range(page.getCount())))
    result: dict[str, Any] = {"shapes": shapes, "charts": _charts(doc, doc_type)}
    if doc_type == "writer":
        graphics = doc.getGraphicObjects()
        frames = doc.getTextFrames()
        result["frames"] = [(name, frames.getByName(name).getString()) for name in frames.getElementNames()]
        result["graphics"] = [
            (name, _shape_state(graphics.getByName(name))[2], _value(graphics.getByName(name), "GraphicCrop"),
             _value(graphics.getByName(name), "Graphic").getPropertyValue("SizePixel").Width)
            for name in graphics.getElementNames()
        ]
    return result


def _differences(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, dict):
        return [d for k in {**a, **b} for d in _differences(a.get(k), b.get(k), "%s.%s" % (path, k))]
    if isinstance(a, _Place) and isinstance(b, _Place):
        # Writer keeps twips, so a routed connector can come back up to a tenth of a millimetre off.
        close = all(x == y or (x is not None and y is not None and abs(x - y) <= 10) for x, y in zip(a, b))
        return [] if close else ["%s: %r != %r" % (path, a, b)]
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        if len(a) != len(b):
            return ["%s: %d items != %d items" % (path, len(a), len(b))]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _differences(x, y, "%s[%d]" % (path, i))]
    return [] if a == b else ["%s: %r != %r" % (path, a, b)]


def _execute(ctx: Any, doc: Any, doc_type: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    from plugin.app import get_tools

    tctx = ToolContext(doc, ctx, doc_type, get_tools().services, "test", active_page_index=0)
    if doc_type == "writer":
        # A shape or picture left selected by an earlier row refuses the view cursor, so pin a place.
        tctx.selection_pin = SelectionPin(doc.getText().createTextCursor(), doc)
    return get_tools().execute(tool, tctx, **args)


def _call(ctx: Any, doc: Any, doc_type: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = _execute(ctx, doc, doc_type, tool, args)
    assert result.get("status") == "ok", "%s %r: %r" % (tool, args, result)
    return result


def _refused(ctx: Any, doc: Any, doc_type: str, tool: str, args: dict[str, Any]) -> None:
    result = _execute(ctx, doc, doc_type, tool, args)
    assert result.get("status") == "error", "%s %r: %r" % (tool, args, result)


def _run_rows(ctx: Any, doc: Any, doc_type: str, rows: list[tuple[str, str, dict[str, Any]]]) -> None:
    um = doc.getUndoManager()
    failures: list[str] = []
    for label, tool, args in rows:
        um.clear()
        before = _snapshot(doc, doc_type)
        _call(ctx, doc, doc_type, tool, args)
        after = _snapshot(doc, doc_type)
        if before == after:
            failures.append("%s: the call changed nothing the test can see" % label)
            continue
        titles = undo_titles(doc) or ()
        if len(titles) != 1:
            failures.append("%s: %d undo steps %r" % (label, len(titles), titles))
        while um.isUndoPossible():
            um.undo()
        undone = _differences(before, _snapshot(doc, doc_type))
        if undone:
            failures.append("%s: Undo left %s" % (label, "; ".join(undone[:4])))
        while um.isRedoPossible():
            um.redo()
        redone = _differences(after, _snapshot(doc, doc_type))
        if redone:
            failures.append("%s: Redo left %s" % (label, "; ".join(redone[:4])))
        while um.isUndoPossible():
            um.undo()
    assert not failures, "%s:\n%s" % (doc_type, "\n".join(failures))


def _picture(directory: str, name: str, width: int, height: int) -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(png_bytes(width, height))
    return path


def _setup(ctx: Any, doc: Any, doc_type: str, directory: str) -> list[tuple[str, str, dict[str, Any]]]:
    """Build the objects the rows edit and return the rows for *doc_type*."""
    shapes: dict[str, dict[str, Any]] = {
        "R1": {"shape_type": "rectangle", "x": 1000, "y": 1000, "width": 3000, "height": 2000, "text": "one"},
        "R2": {"shape_type": "rectangle", "x": 9000, "y": 2000, "width": 2000, "height": 1500, "text": "two"},
        "R3": {"shape_type": "rectangle", "x": 5000, "y": 8000, "width": 2500, "height": 1500, "text": "three"},
        "L1": {"shape_type": "line", "x": 1000, "y": 12000, "width": 5000, "height": 1000},
    }
    for name, spec in shapes.items():
        _call(ctx, doc, doc_type, "shape_upsert", {"action": "create", "name": name, "fill_color": "#FF0000", **spec})
    _call(ctx, doc, doc_type, "shape_connect", {"start": "R1", "end": "R2"})

    png = _picture(directory, "a.png", 40, 20)
    other = _picture(directory, "b.png", 30, 30)
    pic = _call(ctx, doc, doc_type, "image_insert", {"path": png, "width_mm": 30, "height_mm": 15})["image_name"]

    if doc_type == "calc":
        sheet = doc.getSheets().getByIndex(0)
        sheet.getCellRangeByName("A1:C3").setDataArray((("k", "a", "b"), ("x", 1.0, 2.0), ("y", 3.0, 4.0)))
        chart_data: dict[str, Any] = {"data_range": "A1:C3"}
    else:
        chart_data = {"headers": ["k", "a", "b"], "rows": [["x", 1, 2], ["y", 3, 4]]}
    chart = _call(ctx, doc, doc_type, "chart_upsert", {"chart_type": "column", "name": "Ch1", **chart_data})["name"]
    _call(ctx, doc, doc_type, "form_create_control", {"control": "button", "name": "F1", "label": "go"})

    if doc_type == "writer":
        # A shape with a text box keeps its text in a hidden frame beside it.
        _call(ctx, doc, doc_type, "shape_upsert", {"action": "create", "name": "TB", "shape_type": "rectangle", "x": 1000, "y": 16000, "width": 3000, "height": 2000})
        page = doc.getDrawPage()
        next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if getattr(s, "Name", "") == "TB").setPropertyValue("TextBox", True)
        _call(ctx, doc, doc_type, "shape_upsert", {"action": "edit", "name": "TB", "text": "boxed"})
    elif doc_type in ("draw", "impress"):
        for control, name, extra in (("listbox", "List1", {"items": ["x", "y", "z"]}), ("text", "Text1", {}), ("checkbox", "Check1", {})):
            _call(ctx, doc, doc_type, "form_create_control", {"control": control, "name": name, **extra})
        _call(ctx, doc, doc_type, "form_edit_control", {"name": "List1", "text": "x"})

    rows: list[tuple[str, str, dict[str, Any]]] = []

    def row(label: str, tool: str, /, **args: Any) -> None:
        rows.append((label, tool, args))

    def edit(label: str, /, name: str = "R1", **args: Any) -> None:
        row("shape %s" % label, "shape_upsert", action="edit", name=name, **args)

    row("shape create", "shape_upsert", action="create", shape_type="ellipse", x=12000, y=12000, width=2000, height=2000)
    row("shapes create", "shape_upsert_many", shapes=[
        {"action": "create", "shape_type": "ellipse", "x": 12000, "y": 12000, "width": 2000, "height": 2000},
        {"action": "create", "shape_type": "rectangle", "x": 15000, "y": 12000, "width": 2000, "height": 2000},
    ])
    row("diagram", "shape_create_diagram", nodes=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}], connections=[{"from": "a", "to": "b"}])
    row("connect", "shape_connect", start="R2", end="R3")
    row("group", "shape_group", indices=["R1", "R2"], name="G1")
    row("delete", "shape_delete", name="R1")
    # Writer anchors at a paragraph, because a picture left selected by an earlier insert refuses the view cursor.
    row("image insert", "image_insert", path=other, width_mm=20, height_mm=20, **({"paragraph": 0} if doc_type == "writer" else {}))
    row("chart create", "chart_upsert", chart_type="column", name="Ch2", **chart_data)
    row("form create", "form_create_control", control="button", name="F2", label="no")

    edit("place", x=2000, y=3000)
    edit("size", width=4000, height=2500)
    edit("fill", fill_color="#00FF00")
    edit("line", line_color="#0000FF", line_width=100)
    edit("text", text="changed")
    edit("text look", text_color="#0000FF", font_size=30, bold=True, h_align="left")
    edit("rotation", rotation_angle=30)
    edit("line ends", name="L1", line_start="arrow", line_end="arrow")
    edit("corner radius", corner_radius=300)
    edit("flip", flip_h=True)
    edit("stacking order", z="back", name="R3")
    row("shape edit many", "shape_upsert_many", shapes=[
        {"action": "edit", "name": "R1", "x": 2000, "fill_color": "#00FF00"},
        {"action": "edit", "name": "R2", "text": "new"},
    ])
    row("align", "shape_align", indices=["R1", "R2"], alignment="left")
    row("distribute", "shape_distribute", indices=["R1", "R2", "R3"], axis="horizontal")

    for label, args in (
        ("type", {"chart_type": "line"}),
        ("titles", {"title": "T", "subtitle": "S", "x_axis_title": "X", "y_axis_title": "Y"}),
        ("legend", {"legend_position": "bottom"}),
        ("colors", {"colors": ["#00FF00", "#0000FF"]}),
        ("background", {"bg_color": "#EEEEEE"}),
        ("3d", {"is_3d": True}),
        ("stacked", {"stacked": True}),
        ("percent", {"percent": True}),
    ):
        row("chart %s" % label, "chart_upsert", name=chart, **args)
    if doc_type == "calc":
        row("chart data range", "chart_upsert", name=chart, data_range="A1:B3")
    else:
        row("chart data", "chart_upsert", name=chart, headers=["k", "a", "b"], rows=[["x", 9, 8], ["y", 7, 6]])

    row("image size", "image_set_properties", name=pic, width_mm=50, height_mm=25)
    row("image crop", "image_set_properties", name=pic, crop_left_mm=3)
    row("image replace", "image_replace", name=pic, path=other)
    row("image crop and highlight", "image_crop_and_highlight", name=pic, crop_box=[0, 0, 20, 10])

    row("form place", "form_edit_control", name="F1", x=12000, y=15000, width=4000, height=900)
    row("form label", "form_edit_control", name="F1", label="stop")
    if doc_type == "writer":
        row("delete text box", "shape_delete", name="TB")
    elif doc_type in ("draw", "impress"):
        row("form pick", "form_edit_control", name="List1", text="y")
        # The new pick has the same index as the old one, x.
        row("form items same pick", "form_edit_control", name="List1", items=["p", "q"], text="p")
        row("form items", "form_edit_control", name="List1", items=["p", "q"], text="q")
        row("form text", "form_edit_control", name="Text1", text="typed")
        row("form check", "form_edit_control", name="Check1", state=1)
    if doc_type != "writer":
        row("form create batch", "form_create", fields=[{"control": "button", "name": "B1"}, {"control": "checkbox", "name": "B2"}])
    return rows


def _run_app(ctx: Any, doc: Any, doc_type: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        rows = _setup(ctx, doc, doc_type, directory)
        _run_rows(ctx, doc, doc_type, rows)


@native_test(timeout=300, nightly=True)
@with_native_doc("writer", reuse=False)
def test_writer_object_edits_undo_uno(ctx, doc):
    _run_app(ctx, doc, "writer")


@native_test(timeout=300, nightly=True)
@with_native_doc("calc", reuse=False)
def test_calc_object_edits_undo_uno(ctx, doc):
    _run_app(ctx, doc, "calc")


@native_test(timeout=300, nightly=True)
@with_native_doc("impress", reuse=False)
def test_impress_object_edits_undo_uno(ctx, doc):
    _run_app(ctx, doc, "impress")


@native_test(timeout=300, nightly=True)
@with_native_doc("draw", reuse=False)
def test_draw_object_edits_undo_uno(ctx, doc):
    _run_app(ctx, doc, "draw")


@native_test
@with_native_doc("writer", reuse=False)
def test_chart_edit_undo_keeps_writer_table_link_uno(ctx, doc):
    """Undo of a chart edit that passed no data leaves the chart reading its Writer table."""
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(3, 3)
    doc.getText().insertTextContent(doc.getText().getEnd(), table, False)
    table.setDataArray((("k", "a", "b"), ("x", 1.0, 2.0), ("y", 3.0, 4.0)))
    _call(ctx, doc, "writer", "chart_upsert", {"chart_type": "column", "name": "Ch1", "headers": ["k", "a", "b"], "rows": [["x", 1, 2], ["y", 3, 4]]})
    model = doc.getEmbeddedObjects().getByName("Ch1").getEmbeddedObject()
    model.attachDataProvider(doc.createInstance("com.sun.star.chart2.data.DataProvider"))
    model.setArguments((
        PropertyValue("CellRangeRepresentation", 0, "%s.A1:C3" % table.getName(), 0),
        PropertyValue("DataRowSource", 0, COLUMNS, 0),
        PropertyValue("FirstCellAsLabel", 0, True, 0),
        PropertyValue("HasCategories", 0, True, 0),
    ))
    assert not model.hasInternalDataProvider()

    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "writer", "chart_upsert", {"name": "Ch1", "chart_type": "line"})
    um.undo()

    assert not model.hasInternalDataProvider()
    table.getCellByName("B2").setValue(77.0)
    assert model.getData().getData()[0][0] == 77.0


@native_test
@with_native_doc("draw", reuse=False)
def test_undo_leaves_other_objects_alone_after_hand_removal_uno(ctx, doc):
    """Objects removed by hand, with nothing recorded, are skipped by Undo."""
    with tempfile.TemporaryDirectory() as directory:
        _setup(ctx, doc, "draw", directory)
        um = doc.getUndoManager()
        um.clear()
        page = doc.getDrawPages().getByIndex(0)
        picture = next(page.getByIndex(i) for i in range(page.getCount()) if "Graphic" in page.getByIndex(i).getShapeType())
        _call(ctx, doc, "draw", "image_set_properties", {"name": picture.getName(), "crop_left_mm": 3})
        _call(ctx, doc, "draw", "form_edit_control", {"name": "F1", "x": 12000, "y": 15000})
        _call(ctx, doc, "draw", "chart_upsert", {"name": "Ch1", "chart_type": "line"})
        _call(ctx, doc, "draw", "shape_upsert", {"action": "edit", "name": "R1", "fill_color": "#00FF00"})
        edited = {"R1", "F1", "Ch1", picture.getName()}
        with UndoLock(doc):
            for i in reversed(range(page.getCount())):
                shape = page.getByIndex(i)
                name = shape.getName() if shape.getShapeType() != "com.sun.star.drawing.ControlShape" else "F1"
                if name in edited:
                    page.remove(shape)
        left = _snapshot(doc, "draw")
        while um.isUndoPossible():
            um.undo()
        assert not _differences(left, _snapshot(doc, "draw"))


@native_test
@with_native_doc("draw", reuse=False)
def test_picture_edit_that_changes_nothing_adds_no_step_uno(ctx, doc):
    with tempfile.TemporaryDirectory() as directory:
        path = _picture(directory, "a.png", 40, 20)
        name = _call(ctx, doc, "draw", "image_insert", {"path": path, "width_mm": 30, "height_mm": 15})["image_name"]
    doc.getUndoManager().clear()
    _call(ctx, doc, "draw", "image_set_properties", {"name": name, "crop_left_mm": 0})
    assert undo_titles(doc) == ()


@native_test
@with_native_doc("draw", reuse=False)
def test_series_insert_after_chart_undo_uno(ctx, doc):
    """The chart's data provider still follows the series after Undo put the diagram back."""
    _call(ctx, doc, "draw", "chart_upsert", {"name": "Ch1", "chart_type": "column", "headers": ["k", "a", "b", "c"], "rows": [["x", 1, 2, 5], ["y", 3, 4, 6]]})
    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "draw", "chart_upsert", {"name": "Ch1", "title": "T"})
    um.undo()

    page = doc.getDrawPages().getByIndex(0)
    model = page.getByIndex(0).Model
    # What "Insert Series" in the chart's Data Table does (DataBrowserModel::insertDataSeries).
    model.getDataProvider().insertSequence(0)
    coords = model.getFirstDiagram().getCoordinateSystems()
    series = [s for coord in coords for ctype in coord.getChartTypes() for s in ctype.getDataSeries()]
    assert [s.getDataSequences()[0].getValues().getSourceRangeRepresentation() for s in series] == ["0", "2", "3"]


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_group_undo_keeps_connectors_uno(ctx, doc):
    """Connectors between level boxes stay on them through Undo, Redo and a second Undo of a group."""
    for name, x in (("R1", 1000), ("R2", 7000), ("R3", 13000)):
        _call(ctx, doc, "writer", "shape_upsert", {"action": "create", "name": name, "shape_type": "rectangle", "x": x, "y": 2000, "width": 2000, "height": 1500})
    _call(ctx, doc, "writer", "shape_connect", {"start": "R1", "end": "R2"})
    _call(ctx, doc, "writer", "shape_connect", {"start": "R2", "end": "R3"})
    um = doc.getUndoManager()
    um.clear()
    before = _snapshot(doc, "writer")
    _call(ctx, doc, "writer", "shape_group", {"indices": ["R1", "R2"], "name": "G1"})
    after = _snapshot(doc, "writer")
    um.undo()
    assert not _differences(before, _snapshot(doc, "writer"))
    um.redo()
    assert not _differences(after, _snapshot(doc, "writer"))
    um.undo()
    assert not _differences(before, _snapshot(doc, "writer"))


def _series_state(chart: Any) -> list[Any]:
    """The chart's ranges, and each chart type's series with their roles and ranges."""
    out: list[Any] = [tuple((r.StartColumn, r.StartRow, r.EndColumn, r.EndRow) for r in chart.getRanges())]
    for coord in chart.getEmbeddedObject().getFirstDiagram().getCoordinateSystems():
        for ctype in coord.getChartTypes():
            out.append((ctype.getChartType(), tuple(
                tuple((seq.getValues().getPropertyValue("Role"), seq.getValues().getSourceRangeRepresentation()) for seq in series.getDataSequences())
                for series in ctype.getDataSeries()
            )))
    return out


def _make_stock(ctx: Any, model: Any) -> None:
    """High, low, close in that column order, as an Excel stock chart has them."""
    model.setDiagram(model.createInstance("com.sun.star.chart.StockDiagram"))
    sequences = model.getFirstDiagram().getCoordinateSystems()[0].getChartTypes()[0].getDataSeries()[0].getDataSequences()
    sequences[0].getValues().setPropertyValue("Role", "values-max")
    sequences[1].getValues().setPropertyValue("Role", "values-min")


def _make_column_and_area(ctx: Any, model: Any) -> None:
    coord = model.getFirstDiagram().getCoordinateSystems()[0]
    column = coord.getChartTypes()[0]
    area = ctx.ServiceManager.createInstanceWithContext("com.sun.star.chart2.AreaChartType", ctx)
    series = column.getDataSeries()
    column.setDataSeries(series[:1])
    area.setDataSeries(series[1:])
    coord.addChartType(area)


@native_test
@with_native_doc("calc", reuse=False)
def test_data_range_undo_keeps_series_uno(ctx, doc):
    """Undo and Redo of a new data_range keep each series in its chart type and role."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1:D4").setDataArray((("k", "a", "b", "c"), ("x", 9.0, 2.0, 5.0), ("y", 8.0, 3.0, 6.0), ("z", 7.0, 1.0, 4.0)))
    um = doc.getUndoManager()
    for name, data_range, build in (("Stock", "A1:D4", _make_stock), ("Mixed", "A1:C4", _make_column_and_area)):
        _call(ctx, doc, "calc", "chart_upsert", {"chart_type": "column", "name": name, "data_range": data_range})
        chart = sheet.getCharts().getByName(name)
        build(ctx, chart.getEmbeddedObject())
        um.clear()
        before = _series_state(chart)

        # The title and color make our redo write the diagram, after Calc rebuilt it from the range.
        _call(ctx, doc, "calc", "chart_upsert", {"name": name, "data_range": data_range[:-1] + "3", "title": "T", "colors": ["#00FF00"]})
        after = _series_state(chart)
        assert after != before
        um.undo()
        assert _series_state(chart) == before, name
        um.redo()
        assert _series_state(chart) == after, name
        um.undo()
        assert _series_state(chart) == before, name


@native_test
@with_native_doc("calc", reuse=False)
def test_refused_data_range_adds_no_undo_step_uno(ctx, doc):
    doc.getSheets().getByIndex(0).getCellRangeByName("A1:B3").setDataArray((("k", "a"), ("x", 1.0), ("y", 2.0)))
    _call(ctx, doc, "calc", "chart_upsert", {"chart_type": "column", "name": "Ch1", "data_range": "A1:B3"})
    doc.getUndoManager().clear()
    _refused(ctx, doc, "calc", "chart_upsert", {"name": "Ch1", "data_range": "Nope.A1:B3"})
    assert undo_titles(doc) == ()


def _two_unnamed_boxes(ctx: Any, doc: Any) -> list[Any]:
    """Return the two shapes, which the caller keeps so an address lookup cannot return a detached one."""
    for text, x in (("A", 1000), ("B", 7000)):
        _call(ctx, doc, "draw", "shape_upsert", {"action": "create", "shape_type": "rectangle", "x": x, "y": 2000, "width": 3000, "height": 2000, "text": text})
    page = doc.getDrawPages().getByIndex(0)
    shapes = [page.getByIndex(page.getCount() - 2), page.getByIndex(page.getCount() - 1)]
    for shape in shapes:
        shape.Name = ""
    doc.getUndoManager().clear()
    return shapes


_BATCH_CREATE_AT_BACK = {"action": "create", "shape_type": "ellipse", "x": 12000, "y": 12000, "width": 2000, "height": 2000, "z": "back"}


@native_test
@with_native_doc("draw", reuse=False)
def test_shape_batch_undo_runs_in_reverse_order_uno(ctx, doc):
    shapes = _two_unnamed_boxes(ctx, doc)
    um = doc.getUndoManager()
    before = _snapshot(doc, "draw")
    _call(ctx, doc, "draw", "shape_upsert_many", {"shapes": [_BATCH_CREATE_AT_BACK, {"action": "edit", "index": 1, "text": "A2"}]})
    after = _snapshot(doc, "draw")
    um.undo()
    assert not _differences(before, _snapshot(doc, "draw"))
    um.redo()
    assert not _differences(after, _snapshot(doc, "draw"))
    assert len(shapes) == 2


@native_test
@with_native_doc("draw", reuse=False)
def test_failed_shape_batch_with_an_edit_undoes_to_the_start_uno(ctx, doc):
    shapes = _two_unnamed_boxes(ctx, doc)
    before = _snapshot(doc, "draw")
    _refused(ctx, doc, "draw", "shape_upsert_many", {"shapes": [
        _BATCH_CREATE_AT_BACK,
        {"action": "edit", "index": 1, "text": "A2"},
        {"action": "edit", "name": "Missing", "text": "x"},
    ]})
    assert [s.getString() for s in shapes] == ["A2", "B"]
    doc.getUndoManager().undo()
    assert not _differences(before, _snapshot(doc, "draw"))


@native_test
@with_native_doc("draw", reuse=False)
def test_failed_shape_batch_without_an_edit_adds_no_step_uno(ctx, doc):
    _refused(ctx, doc, "draw", "shape_upsert_many", {"shapes": [_BATCH_CREATE_AT_BACK, {"action": "edit", "name": "Missing", "text": "x"}]})
    assert undo_titles(doc) == ()


@native_test
@with_native_doc("writer", reuse=False)
def test_chart_undo_keeps_multi_level_categories_uno(ctx, doc):
    _call(ctx, doc, "writer", "chart_upsert", {"chart_type": "column", "name": "Ch1", "headers": ["k", "a"], "rows": [["x", 1], ["y", 2]]})
    data = doc.getEmbeddedObjects().getByName("Ch1").getEmbeddedObject().getData()
    data.setComplexRowDescriptions((("2025", "Q1"), ("2025", "Q2")))
    original = data.getComplexRowDescriptions()
    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "writer", "chart_upsert", {"name": "Ch1", "headers": ["k", "b"], "rows": [["p", 3], ["q", 4]]})
    um.undo()
    assert doc.getEmbeddedObjects().getByName("Ch1").getEmbeddedObject().getData().getComplexRowDescriptions() == original


def _writer_boxes(ctx: Any, doc: Any, places: tuple[tuple[str, int, int], ...]) -> None:
    for name, x, y in places:
        _call(ctx, doc, "writer", "shape_upsert", {"action": "create", "name": name, "shape_type": "rectangle", "x": x, "y": y, "width": 2000, "height": 1500})


def _writer_shape(doc: Any, name: str) -> Any:
    page = doc.getDrawPage()
    return next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if getattr(s, "Name", "") == name)


@native_test
@with_native_doc("writer", reuse=False)
def test_refused_group_of_hidden_shapes_adds_no_step_uno(ctx, doc):
    _writer_boxes(ctx, doc, (("R1", 1000, 2000), ("R2", 7000, 2000)))
    for name in ("R1", "R2"):
        _writer_shape(doc, name).setPropertyValue("Visible", False)
    doc.getUndoManager().clear()
    _refused(ctx, doc, "writer", "shape_group", {"indices": ["R1", "R2"]})
    assert undo_titles(doc) == ()


@native_test
@with_native_doc("writer", reuse=False)
def test_refused_group_of_inline_shapes_adds_no_step_uno(ctx, doc):
    _writer_boxes(ctx, doc, (("R1", 1000, 2000), ("R2", 7000, 2000)))
    for name in ("R1", "R2"):
        _writer_shape(doc, name).setPropertyValue("AnchorType", AS_CHARACTER)
    doc.getUndoManager().clear()
    _refused(ctx, doc, "writer", "shape_group", {"indices": ["R1", "R2"]})
    assert undo_titles(doc) == ()


@native_test
@with_native_doc("writer", reuse=False)
def test_undo_restores_connector_spacing_uno(ctx, doc):
    _writer_boxes(ctx, doc, (("R1", 1000, 2000), ("R2", 9000, 3700)))
    _call(ctx, doc, "writer", "shape_connect", {"start": "R1", "end": "R2"})
    page = doc.getDrawPage()
    conn = next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.getShapeType() == "com.sun.star.drawing.ConnectorShape")
    props = ("EdgeNode1HorzDist", "EdgeNode2HorzDist", "EdgeNode1VertDist", "EdgeNode2VertDist")
    um = doc.getUndoManager()
    for tool, args in (
        ("shape_align", {"indices": ["R1", "R2"], "alignment": "left"}),
        ("shape_upsert", {"action": "edit", "name": "R2", "x": 3400}),
        ("shape_group", {"indices": ["R1", "R2"]}),
    ):
        for prop in props:
            conn.setPropertyValue(prop, 283)
        um.clear()
        _call(ctx, doc, "writer", tool, args)
        after = [conn.getPropertyValue(prop) for prop in props]
        um.undo()
        assert [conn.getPropertyValue(prop) for prop in props] == [283] * 4, tool
        um.redo()
        assert [conn.getPropertyValue(prop) for prop in props] == after, tool


def _points_state(shape: Any) -> tuple[int, ...]:
    pos, size = shape.getPosition(), shape.getSize()
    points = [n for poly in shape.getPropertyValue("PolyPolygon") for p in poly for n in (p.X, p.Y)]
    return (pos.X, pos.Y, size.Width, size.Height, *points)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_line_and_polygon_resize_undo_redo_uno(ctx, doc):
    """A new size or new points undo and redo in place, not from the page corner."""
    _call(ctx, doc, "writer", "shape_upsert", {"action": "create", "name": "L1", "shape_type": "line", "x": 1000, "y": 9000, "width": 4000, "height": 2000})
    _call(ctx, doc, "writer", "shape_upsert", {"action": "create", "name": "P1", "shape_type": "polygon", "points": [[2000, 2000], [6000, 2000], [4000, 5000]]})
    um = doc.getUndoManager()
    for name, change in (
        ("L1", {"width": 8000}),
        ("L1", {"x": 3000, "width": 6000}),
        ("L1", {"x": 3000, "width": 6000, "rotation_angle": 30}),
        ("P1", {"points": [[3000, 3000], [9000, 3000], [5000, 8000]]}),
        ("P1", {"points": [[3000, 3000], [9000, 3000], [5000, 8000]], "rotation_angle": 30}),
    ):
        um.clear()
        before = _points_state(_writer_shape(doc, name))
        _call(ctx, doc, "writer", "shape_upsert", {"action": "edit", "name": name, **change})
        after = _points_state(_writer_shape(doc, name))
        assert after != before, change
        assert len(undo_titles(doc) or ()) == 1, change
        for step, wanted in ((um.undo, before), (um.redo, after), (um.undo, before)):
            step()
            got = _points_state(_writer_shape(doc, name))
            assert len(got) == len(wanted) and all(abs(a - b) <= 2 for a, b in zip(got, wanted)), (change, got, wanted)


def _box_state(shape: Any) -> tuple[int, ...]:
    pos, size = shape.getPosition(), shape.getSize()
    return (pos.X, pos.Y, size.Width, size.Height, shape.getPropertyValue("RotateAngle"))


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_turned_and_connected_rectangle_undo_redo_uno(ctx, doc):
    """Moving or sizing a turned or connected rectangle undoes and redoes in place."""
    rect = {"action": "create", "shape_type": "rectangle", "width": 4000, "height": 2000}
    _call(ctx, doc, "writer", "shape_upsert", {**rect, "name": "T1", "x": 1000, "y": 9000, "rotation_angle": 30})
    _call(ctx, doc, "writer", "shape_upsert", {**rect, "name": "R1", "x": 1000, "y": 2000})
    _writer_boxes(ctx, doc, (("R2", 10000, 14000),))
    _call(ctx, doc, "writer", "shape_connect", {"start": "R1", "end": "R2"})
    um = doc.getUndoManager()
    for name, change in (("T1", {"x": 3000, "width": 6000}), ("R1", {"x": 3000, "rotation_angle": 30})):
        um.clear()
        before = _box_state(_writer_shape(doc, name))
        _call(ctx, doc, "writer", "shape_upsert", {"action": "edit", "name": name, **change})
        after = _box_state(_writer_shape(doc, name))
        assert after != before, change
        assert len(undo_titles(doc) or ()) == 1, change
        for step, wanted in ((um.undo, before), (um.redo, after), (um.undo, before)):
            step()
            got = _box_state(_writer_shape(doc, name))
            assert all(abs(a - b) <= 2 for a, b in zip(got, wanted)), (change, got, wanted)


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_rotated_polygon_undo_redo_uno(ctx, doc):
    """Undo and Redo of a turn bring back the polygon's own outline, not a skewed one."""
    _call(ctx, doc, "draw", "shape_upsert", {"action": "create", "name": "P1", "shape_type": "polygon", "points": [[2000, 2000], [6000, 2000], [2000, 5000]]})
    page = DrawBridge(doc).get_pages().getByIndex(0)
    um = doc.getUndoManager()
    um.clear()
    before = _points_state(page.getByIndex(0))
    _call(ctx, doc, "draw", "shape_upsert", {"action": "edit", "name": "P1", "rotation_angle": 30})
    after = _points_state(page.getByIndex(0))
    assert after != before
    for step, wanted in ((um.undo, before), (um.redo, after), (um.undo, before)):
        step()
        got = _points_state(page.getByIndex(0))
        assert len(got) == len(wanted) and all(abs(a - b) <= 2 for a, b in zip(got, wanted)), (got, wanted)


def _check_gradient_undo(ctx: Any, doc: Any, doc_type: str) -> None:
    _call(ctx, doc, doc_type, "shape_upsert", {"action": "create", "name": "R1", "shape_type": "rectangle", "x": 1000, "y": 1000, "width": 4000, "height": 3000})
    _call(ctx, doc, doc_type, "shape_upsert", {"action": "edit", "name": "R1", "gradient": ["#FF0000", "#0000FF"], "gradient_angle": 90})
    page = DrawBridge(doc).get_pages().getByIndex(0)
    um = doc.getUndoManager()

    def state() -> tuple[Any, ...]:
        # By name: a new Impress slide already holds placeholders.
        shape = next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.Name == "R1")
        grad = shape.getPropertyValue("FillGradient")
        stops = tuple((s.StopColor.Red, s.StopColor.Green, s.StopColor.Blue) for s in grad.ColorStops)
        return (shape.getPropertyValue("FillStyle").value, grad.StartColor, grad.EndColor, grad.Angle, stops)

    before = state()
    assert before[:4] == ("GRADIENT", 0xFF0000, 0x0000FF, 900)
    for change in ({"fill_color": "#00FF00"}, {"fill_style": "none"}):
        um.clear()
        _call(ctx, doc, doc_type, "shape_upsert", {"action": "edit", "name": "R1", **change})
        after = state()
        assert len(undo_titles(doc) or ()) == 1, change
        um.undo()
        assert state() == before, change
        um.redo()
        assert state() == after, change
        um.undo()


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_replaced_gradient_undo_uno(ctx, doc):
    _check_gradient_undo(ctx, doc, "writer")


@native_test
@with_native_doc("impress", reuse=False)
def test_impress_replaced_gradient_undo_uno(ctx, doc):
    _check_gradient_undo(ctx, doc, "impress")


def _check_pattern_fill_undo(ctx: Any, doc: Any, doc_type: str) -> None:
    """Undo brings back the hatch or picture of a fill that an edit replaced."""
    um = doc.getUndoManager()
    with tempfile.TemporaryDirectory() as directory:
        picture = uno.systemPathToFileUrl(_picture(directory, "fill.png", 40, 20))
        for style, prop, value in (
            ("HATCH", "FillHatch", Hatch(uno.Enum("com.sun.star.drawing.HatchStyle", "SINGLE"), 0xFF0000, 200, 450)),
            ("BITMAP", "FillBitmapURL", picture),
        ):
            _call(ctx, doc, doc_type, "shape_upsert", {"action": "create", "name": style, "shape_type": "rectangle", "x": 1000, "y": 1000, "width": 4000, "height": 3000})
            page = DrawBridge(doc).get_pages().getByIndex(0)
            shape = next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.Name == style)
            shape.setPropertyValue(prop, value)
            shape.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", style))

            def state() -> tuple[Any, ...]:
                found = next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.Name == style)
                hatch = found.getPropertyValue("FillHatch")
                bitmap = found.getPropertyValue("FillBitmap")
                size = None if bitmap is None else (bitmap.getSize().Width, bitmap.getSize().Height)
                return (found.getPropertyValue("FillStyle").value, hatch.Color, hatch.Distance, hatch.Angle, size)

            before = state()
            assert before[0] == style
            for change in ({"fill_color": "#00FF00"}, {"fill_style": "none"}, {"gradient": ["#FF0000", "#0000FF"]}):
                um.clear()
                _call(ctx, doc, doc_type, "shape_upsert", {"action": "edit", "name": style, **change})
                after = state()
                assert len(undo_titles(doc) or ()) == 1, (style, change)
                um.undo()
                assert state() == before, (style, change, state(), before)
                um.redo()
                assert state() == after, (style, change, state(), after)
                um.undo()
            # An unknown colour leaves the fill alone, so it records no undo step.
            um.clear()
            _call(ctx, doc, doc_type, "shape_upsert", {"action": "edit", "name": style, "fill_color": "notacolor"})
            assert undo_titles(doc) == (), style
            assert state() == before, style


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_replaced_pattern_fill_undo_uno(ctx, doc):
    _check_pattern_fill_undo(ctx, doc, "writer")


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_replaced_pattern_fill_undo_uno(ctx, doc):
    _check_pattern_fill_undo(ctx, doc, "draw")


def _writer_crop_left(doc: Any, name: str) -> int:
    graphics = doc.getGraphicObjects()
    if graphics.hasByName(name):
        return graphics.getByName(name).getPropertyValue("GraphicCrop").Left
    return _writer_shape(doc, name).getPropertyValue("GraphicCrop").Left


def _writer_has_object(doc: Any, name: str) -> bool:
    if doc.getGraphicObjects().hasByName(name):
        return True
    page = doc.getDrawPage()
    return any(getattr(page.getByIndex(i), "Name", "") == name for i in range(page.getCount()))


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_image_crop_undo_after_delete_uno(ctx, doc):
    """Crop Undo/Redo still update a Writer fly or draw-page picture recreated by Undo of delete."""
    um = doc.getUndoManager()
    with tempfile.TemporaryDirectory() as directory:
        path = _picture(directory, "a.png", 40, 20)
        fly = _call(ctx, doc, "writer", "image_insert", {"path": path, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
    graphic = doc.getGraphicObjects().getByName(fly).getPropertyValue("Graphic")
    draw_pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    draw_pic.Name = "DrawPic"
    draw_pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
    draw_pic.setPropertyValue("Graphic", graphic)
    doc.getDrawPage().add(draw_pic)
    assert not doc.getGraphicObjects().hasByName("DrawPic")

    for name in (fly, "DrawPic"):
        um.clear()
        _call(ctx, doc, "writer", "image_set_properties", {"name": name, "crop_left_mm": 5})
        cropped = _writer_crop_left(doc, name)
        assert cropped > 0, name
        _call(ctx, doc, "writer", "image_delete", {"name": name})
        assert not _writer_has_object(doc, name), name

        um.undo()
        assert _writer_has_object(doc, name) and _writer_crop_left(doc, name) == cropped, name
        um.undo()
        assert _writer_crop_left(doc, name) == 0, name

        um.redo()
        assert _writer_crop_left(doc, name) == cropped, name
        um.redo()
        assert not _writer_has_object(doc, name), name

        um.undo()
        assert _writer_has_object(doc, name) and _writer_crop_left(doc, name) == cropped, name
        um.undo()
        assert _writer_crop_left(doc, name) == 0, name

    um.redo()  # the crop
    um.redo()  # the delete
    um.undo()  # DrawPic is back
    pic = _writer_shape(doc, "DrawPic")
    before = pic.getSize()
    um.clear()
    _call(ctx, doc, "writer", "image_set_properties", {"name": "DrawPic", "width_mm": 50, "height_mm": 40})
    assert (pic.getSize().Width, pic.getSize().Height) != (before.Width, before.Height)
    assert len(undo_titles(doc)) == 1
    um.undo()
    assert (pic.getSize().Width, pic.getSize().Height) == (before.Width, before.Height)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_grouped_picture_replace_undo_uno(ctx, doc):
    """Undo of a replaced grouped picture restores it, not a top-level picture with the same name."""
    from plugin.writer.images.image_tools import replace_graphic_source

    with tempfile.TemporaryDirectory() as directory:
        path_a = _picture(directory, "a.png", 40, 20)
        path_b = _picture(directory, "b.png", 30, 30)
        fly = _call(ctx, doc, "writer", "image_insert", {"path": path_a, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
        graphic = doc.getGraphicObjects().getByName(fly).getPropertyValue("Graphic")
        page = doc.getDrawPage()
        pics = []
        for name in ("Picture 1", "Mate", "Picture 1"):
            pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
            pic.Name = name
            pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
            pic.setPropertyValue("Graphic", graphic)
            pic.setSize(Size(3000, 1500))
            page.add(pic)
            pics.append(pic)
        member, mate, other = pics
        collection = ctx.ServiceManager.createInstanceWithContext("com.sun.star.drawing.ShapeCollection", ctx)
        collection.add(member)
        collection.add(mate)
        page.group(collection)

        def state(pic: Any) -> tuple[Any, ...]:
            size = pic.getSize()
            return (pic.getPropertyValue("Graphic").getPropertyValue("SizePixel").Width, size.Width, size.Height)

        um = doc.getUndoManager()
        um.clear()
        before = state(member)
        other_before = state(other)
        assert replace_graphic_source(ctx, doc, member, path_b, width_units=5000, height_units=6000) is True
        assert state(member) != before
        um.undo()
        assert state(member) == before
        assert state(other) == other_before


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_shape_align_undo_after_delete_uno(ctx, doc):
    """shape_align Undo/Redo still move a Writer shape recreated by Undo of shape_delete."""
    _writer_boxes(ctx, doc, (("R1", 1000, 1000), ("R2", 9000, 2000)))
    r2_before = _writer_shape(doc, "R2").getPosition().X
    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "writer", "shape_align", {"indices": ["R1", "R2"], "alignment": "left"})
    r2_after = _writer_shape(doc, "R2").getPosition().X
    assert r2_after != r2_before
    _call(ctx, doc, "writer", "shape_delete", {"name": "R2"})

    um.undo()
    assert _writer_shape(doc, "R2").getPosition().X == r2_after
    um.undo()
    assert _writer_shape(doc, "R2").getPosition().X == r2_before

    um.redo()
    assert _writer_shape(doc, "R2").getPosition().X == r2_after
    um.redo()
    assert not _writer_has_object(doc, "R2")

    um.undo()
    assert _writer_shape(doc, "R2").getPosition().X == r2_after
    um.undo()
    assert _writer_shape(doc, "R2").getPosition().X == r2_before


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_undo_skips_deleted_picture_and_shape_uno(ctx, doc):
    """A picture and shape removed without Undo do not stop Undo for the other objects."""
    with tempfile.TemporaryDirectory() as directory:
        path = _picture(directory, "a.png", 40, 20)
        pic = _call(ctx, doc, "writer", "image_insert", {"path": path, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
    _writer_boxes(ctx, doc, (("R1", 1000, 1000), ("R2", 5000, 2000), ("R3", 9000, 3000)))
    r3_before = _writer_shape(doc, "R3").getPosition().X
    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "writer", "image_set_properties", {"name": pic, "crop_left_mm": 5})
    _call(ctx, doc, "writer", "shape_align", {"indices": ["R1", "R2", "R3"], "alignment": "left"})
    assert _writer_shape(doc, "R3").getPosition().X != r3_before

    with UndoLock(doc):
        doc.getGraphicObjects().getByName(pic).dispose()
        doc.getDrawPage().remove(_writer_shape(doc, "R2"))

    um.undo()
    assert _writer_shape(doc, "R3").getPosition().X == r3_before
    um.undo()
    assert not _writer_has_object(doc, pic)
    assert not _writer_has_object(doc, "R2")


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_connector_spacing_undo_after_delete_uno(ctx, doc):
    """Clamped Writer connector spacing still undoes and redoes after deleting and restoring the connector."""
    _writer_boxes(ctx, doc, (("R1", 1000, 2000), ("R2", 9000, 3700)))
    _call(ctx, doc, "writer", "shape_connect", {"start": "R1", "end": "R2"})
    page = doc.getDrawPage()
    conn = next(s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.getShapeType() == "com.sun.star.drawing.ConnectorShape")
    conn_name = conn.Name
    um = doc.getUndoManager()
    um.clear()
    conn.setPropertyValue("EdgeNode1HorzDist", 283)
    _call(ctx, doc, "writer", "shape_upsert", {"action": "edit", "name": "R2", "x": 3400})
    clamped = _writer_shape(doc, conn_name).getPropertyValue("EdgeNode1HorzDist")
    assert clamped != 283
    page.remove(_writer_shape(doc, conn_name))

    um.undo()
    assert _writer_shape(doc, conn_name).getPropertyValue("EdgeNode1HorzDist") == clamped
    um.undo()
    assert _writer_shape(doc, conn_name).getPropertyValue("EdgeNode1HorzDist") == 283
    um.redo()
    assert _writer_shape(doc, conn_name).getPropertyValue("EdgeNode1HorzDist") == clamped


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_unnamed_connector_spacing_undo_uno(ctx, doc):
    """An unnamed Writer connector restores its own spacing without writing to the connector at slot 0."""
    _writer_boxes(ctx, doc, (("A1", 1000, 8000), ("A2", 9000, 8000), ("R1", 1000, 2000), ("R2", 9000, 3700)))
    _call(ctx, doc, "writer", "shape_connect", {"start": "A1", "end": "A2"})
    _call(ctx, doc, "writer", "shape_connect", {"start": "R1", "end": "R2"})
    page = doc.getDrawPage()
    conns = [s for s in (page.getByIndex(i) for i in range(page.getCount())) if s.getShapeType() == "com.sun.star.drawing.ConnectorShape"]
    other_conn, edited_conn = conns
    other_conn.setPropertyValue("ZOrder", 0)
    assert page.getByIndex(0).getShapeType() == "com.sun.star.drawing.ConnectorShape"
    for conn in (other_conn, edited_conn):
        conn.setPropertyValue("EdgeNode1HorzDist", 283)
        conn.Name = ""

    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "writer", "shape_upsert", {"action": "edit", "name": "R2", "x": 3400})
    other_conn.setPropertyValue("EdgeNode1HorzDist", 200)
    assert edited_conn.getPropertyValue("EdgeNode1HorzDist") != 283

    while undo_titles(doc):
        um.undo()
    assert edited_conn.getPropertyValue("EdgeNode1HorzDist") == 283
    assert other_conn.getPropertyValue("EdgeNode1HorzDist") == 200


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_image_crop_undo_after_rename_uno(ctx, doc):
    """Renaming a cropped Writer picture (even giving its old name to another) still undoes on the edited picture."""
    um = doc.getUndoManager()
    with tempfile.TemporaryDirectory() as directory:
        path = _picture(directory, "a.png", 40, 20)
        name_a = _call(ctx, doc, "writer", "image_insert", {"path": path, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
        name_b = _call(ctx, doc, "writer", "image_insert", {"path": path, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
    pic_a = doc.getGraphicObjects().getByName(name_a)
    pic_b = doc.getGraphicObjects().getByName(name_b)
    _call(ctx, doc, "writer", "image_set_properties", {"name": name_b, "crop_left_mm": 8})
    crop_b = pic_b.getPropertyValue("GraphicCrop").Left
    assert crop_b > 0

    um.clear()
    _call(ctx, doc, "writer", "image_set_properties", {"name": name_a, "crop_left_mm": 5})
    assert pic_a.getPropertyValue("GraphicCrop").Left > 0
    pic_a.setName("Logo")
    pic_b.setName(name_a)

    um.undo()
    assert doc.getGraphicObjects().getByName("Logo").getPropertyValue("GraphicCrop").Left == 0
    assert doc.getGraphicObjects().getByName(name_a).getPropertyValue("GraphicCrop").Left == crop_b


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_duplicate_draw_picture_replace_undo_uno(ctx, doc):
    """One undo step restores the picture, size, crop and title of a replaced Writer draw-page picture.

    Two pictures share a name, so a name lookup is ambiguous and Undo must use the held object.
    """
    from plugin.writer.images.image_tools import replace_graphic_source

    with tempfile.TemporaryDirectory() as directory:
        path_a = _picture(directory, "a.png", 40, 20)
        path_b = _picture(directory, "b.png", 30, 30)
        fly = _call(ctx, doc, "writer", "image_insert", {"path": path_a, "width_mm": 30, "height_mm": 15, "paragraph": 0})["image_name"]
        graphic = doc.getGraphicObjects().getByName(fly).getPropertyValue("Graphic")
        page = doc.getDrawPage()
        pics = []
        for _idx in range(2):
            pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
            pic.Name = "Picture 1"
            pic.setPropertyValue("AnchorType", AT_PARAGRAPH)
            pic.setPropertyValue("Graphic", graphic)
            crop = GraphicCrop()
            crop.Left = 500
            pic.setSize(Size(3000, 1500))
            pic.setPropertyValue("GraphicCrop", crop)
            page.add(pic)
            pics.append(pic)

        def state(pic: Any) -> tuple[Any, ...]:
            size = pic.getSize()
            pixels = pic.getPropertyValue("Graphic").getPropertyValue("SizePixel").Width
            return (pixels, size.Width, size.Height, pic.getPropertyValue("GraphicCrop").Left, pic.getPropertyValue("Title"))

        um = doc.getUndoManager()
        um.clear()
        before = state(pics[0])
        assert replace_graphic_source(ctx, doc, pics[0], path_b, width_units=5000, height_units=6000, title="New") is True
        after = state(pics[0])
        assert all(old != new for old, new in zip(before, after))
        assert len(undo_titles(doc)) == 1
        um.undo()
        assert state(pics[0]) == before
        assert state(pics[1]) == before
        um.redo()
        assert state(pics[0]) == after


@native_test
@with_native_doc("calc", reuse=False)
def test_calc_shape_align_undo_after_sheet_delete_uno(ctx, doc):
    """Calc keeps held objects so Undo restores shape positions even after sheet delete renames a shape."""
    _call(ctx, doc, "calc", "shape_upsert", {"action": "create", "name": "Shape1", "shape_type": "rectangle", "x": 1000, "y": 1000, "width": 2000, "height": 1500})
    _call(ctx, doc, "calc", "shape_upsert", {"action": "create", "name": "Shape2", "shape_type": "rectangle", "x": 9000, "y": 2000, "width": 2000, "height": 1500})
    sheets = doc.getSheets()
    sheets.insertNewByName("Other", 1)
    first_sheet = sheets.getByIndex(0)
    first_name = first_sheet.Name
    page = first_sheet.getDrawPage()
    before_x = [page.getByIndex(i).getPosition().X for i in range(page.getCount())]
    assert before_x[0] != before_x[1]

    um = doc.getUndoManager()
    um.clear()
    _call(ctx, doc, "calc", "shape_align", {"indices": ["Shape1", "Shape2"], "alignment": "left"})
    assert len({page.getByIndex(i).getPosition().X for i in range(page.getCount())}) == 1
    sheets.removeByName(first_name)

    um.undo()
    while undo_titles(doc):
        um.undo()
    restored_page = sheets.getByIndex(0).getDrawPage()
    after_x = [restored_page.getByIndex(i).getPosition().X for i in range(restored_page.getCount())]
    assert sorted(after_x) == sorted(before_x)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_form_control_resize_rename_undo_after_delete_uno(ctx, doc):
    """Resizing and renaming a Writer form control still undoes after deleting and restoring it."""
    _call(ctx, doc, "writer", "form_create_control", {"control": "button", "name": "c1", "label": "go"})
    page = doc.getDrawPage()
    orig_w = page.getByIndex(0).getSize().Width
    um = doc.getUndoManager()
    um.clear()

    _call(ctx, doc, "writer", "form_edit_control", {"index": 0, "name": "c2", "width": 6000, "height": 1500})
    edited_w = page.getByIndex(0).getSize().Width
    assert page.getByIndex(0).Name == "c2"
    assert edited_w != orig_w

    _call(ctx, doc, "writer", "form_delete_control", {"index": 0})
    um.undo()
    assert page.getByIndex(0).Name == "c2"
    assert page.getByIndex(0).getSize().Width == edited_w

    while undo_titles(doc):
        um.undo()
    assert page.getByIndex(0).Name == "c1"
    assert page.getByIndex(0).getSize().Width == orig_w


def _check_group_member_delete_before_undo(
    ctx: Any,
    doc: Any,
    doc_type: str,
    names: tuple[str, str, str, str],
    tool: str,
    args: dict[str, Any],
) -> None:
    """Undo after deleting group member 0.1 without an undo step leaves the surviving members where they were."""
    for i in range(4):
        _call(
            ctx,
            doc,
            doc_type,
            "shape_upsert",
            {
                "action": "create",
                "shape_type": "rectangle",
                "x": 1000 + 3000 * i,
                "y": 1000 + 2500 * i,
                "width": 2000,
                "height": 1500,
            },
        )
    _call(ctx, doc, doc_type, "shape_group", {"indices": [0, 1, 2, 3]})
    group = DrawBridge(doc).get_pages().getByIndex(0).getByIndex(0)
    for i, name in enumerate(names):
        group.getByIndex(i).Name = name
    um = doc.getUndoManager()
    um.clear()

    survivors = [(group.getByIndex(i), group.getByIndex(i).getPosition().X) for i in (0, 2, 3)]
    _call(ctx, doc, doc_type, tool, args)
    _call(ctx, doc, doc_type, "shape_delete", {"index": "0.1"})
    while undo_titles(doc):
        um.undo()

    # Writer rounds positions to twips.
    for shape, before_x in survivors:
        assert abs(shape.getPosition().X - before_x) <= 3, (names, tool, shape.getPosition().X, before_x)


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_unnamed_group_align_undo_after_member_delete_uno(ctx, doc):
    _check_group_member_delete_before_undo(
        ctx,
        doc,
        "writer",
        ("", "", "", ""),
        "shape_align",
        {"indices": ["0.1", "0.2", "0.3"], "alignment": "left"},
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_writer_same_named_group_align_undo_after_member_delete_uno(ctx, doc):
    _check_group_member_delete_before_undo(
        ctx,
        doc,
        "writer",
        ("a", "Box", "Box", "Box"),
        "shape_align",
        {"indices": ["0.1", "0.2", "0.3"], "alignment": "left"},
    )


@native_test
@with_native_doc("draw", reuse=False)
def test_draw_unnamed_group_edit_undo_after_member_delete_uno(ctx, doc):
    _check_group_member_delete_before_undo(
        ctx,
        doc,
        "draw",
        ("", "", "", ""),
        "shape_upsert",
        {"action": "edit", "index": "0.1", "x": 5000},
    )
