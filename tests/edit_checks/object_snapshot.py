# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""One object-level snapshot and allowance for Writer, Calc and Impress, used by :mod:`tests.edit_checks.object_actions`.

The snapshot is the app's own snapshot plus ``_objects`` (every draw-page object, per page, keyed
``page/name``), ``_meta`` (document properties) and ``_state`` (undo depth, saved file). The app's
own ``differences`` still check everything that is not an object; objects are compared here, field
by field, so one :class:`Allow` means the same thing in every app. Each object also carries the
app snapshot's own record of it as ``app``, which must stay the same unless the edit names the object.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import uno
from com.sun.star.beans import UnknownPropertyException

from plugin.calc.charts import is_chart_clsid
from tests.edit_checks.core import App
from tests.edit_checks.impress import read_chart, read_picture
from tests.writer.roundtrip import differences as roundtrip_differences
from tests.writer.roundtrip import shape_entry

ObjSnap = dict[str, Any]

_SHAPE_PROPS = (
    "RotateAngle",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "FillGradient",
    "LineStyle",
    "LineColor",
    "LineWidth",
    "LineTransparence",
    "LineStartName",
    "LineEndName",
    "CharFontName",
    "CharHeight",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "TextHorizontalAdjust",
    "TextVerticalAdjust",
    "ParaAdjust",
    "CornerRadius",
    "Title",
    "Description",
    "AnchorType",
    "HoriOrient",
    "VertOrient",
    "GraphicCrop",
)
_GEOMETRY_ITEMS = ("Type", "MirroredX", "MirroredY", "AdjustmentValues")
_CONTROL_PROPS = ("Label", "Text", "State", "StringItemList", "SelectedItems")


def _value(value: Any) -> Any:
    """Plain, comparable form of one UNO value."""
    if isinstance(value, (uno.Enum, uno.Char)):
        return value.value
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return tuple(_value(v) for v in value)
    # A struct's text lists its field values, so equal structs give equal strings.
    return str(value)


def _prop(obj: Any, name: str) -> Any:
    try:
        return _value(obj.getPropertyValue(name))
    except UnknownPropertyException:
        return None


def _gradient(gradient: Any) -> tuple[int, tuple[int, ...]]:
    """Angle in 1/10 degrees and stop colours of a ``com.sun.star.awt.Gradient2``."""
    colors = tuple(
        (round(s.StopColor.Red * 255) << 16) | (round(s.StopColor.Green * 255) << 8) | round(s.StopColor.Blue * 255)
        for s in gradient.ColorStops
    )
    return int(gradient.Angle), colors


def _crop(crop: Any) -> tuple[int, int, int, int]:
    """Left, top, right and bottom of a ``com.sun.star.text.GraphicCrop``."""
    return int(crop.Left), int(crop.Top), int(crop.Right), int(crop.Bottom)


def _geometry(shape: Any) -> dict[str, Any]:
    """The preset type, mirroring and handle positions of a custom shape."""
    try:
        items = shape.getPropertyValue("CustomShapeGeometry")
    except UnknownPropertyException:
        return {}
    # An unmirrored shape may leave the two flags out, which means the same as False.
    out: dict[str, Any] = {"MirroredX": False, "MirroredY": False}
    for item in items:
        if item.Name == "AdjustmentValues":
            out["adjust"] = tuple(str(v.Value) for v in item.Value)
        elif item.Name in _GEOMETRY_ITEMS:
            out[item.Name] = _value(item.Value)
    return out


def _chart_dict(chart_doc: Any) -> dict[str, Any]:
    """:func:`~tests.edit_checks.impress.read_chart` plus 3D, stacking, legend, background and series colors."""
    chart = read_chart(chart_doc) or {}
    diagram = chart_doc.getDiagram()
    chart["3d"] = _prop(diagram, "Dim3D")
    chart["stacked"] = _prop(diagram, "Stacked")
    chart["percent"] = _prop(diagram, "Percent")
    chart["has_legend"] = _prop(chart_doc, "HasLegend")
    chart["legend"] = _prop(chart_doc.getLegend(), "Alignment") if chart["has_legend"] else None
    chart["background"] = _prop(chart_doc.getArea(), "FillColor")
    # One entry per data series (the data columns), capped by what the diagram offers.
    colors: list[Any] = []
    for idx in range(len(chart.get("col_descriptions", ()))):
        colors.append(_prop(diagram.getDataRowProperties(idx), "FillColor"))
    chart["colors"] = tuple(colors)
    return chart


def _ole_cells(model: Any) -> tuple[tuple[str, ...], ...]:
    """Used cells of an embedded spreadsheet's first sheet, as text."""
    sheet = model.getSheets().getByIndex(0)
    cursor = sheet.createCursor()
    cursor.gotoEndOfUsedArea(False)
    addr = cursor.getRangeAddress()
    used = sheet.getCellRangeByPosition(0, 0, addr.EndColumn, addr.EndRow)
    return tuple(tuple(str(v) for v in row) for row in used.getFormulaArray())


def _control_dict(model: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"model": model.getServiceName().rsplit(".", 1)[-1], "group": model.Name}
    for name in _CONTROL_PROPS:
        if model.getPropertySetInfo().hasPropertyByName(name):
            out[name.lower()] = _value(model.getPropertyValue(name))
    return out


def read_object(shape: Any, *, writer: bool) -> dict[str, Any]:
    """Plain data of one draw-page object. ``_index`` is filled in by the caller and never compared."""
    full_type = str(shape.getShapeType() or "")
    short = full_type.rsplit(".", 1)[-1]
    out: dict[str, Any] = {"type": short, "name": str(shape.getName())}
    size = shape.getSize()
    out["size"] = (int(size.Width), int(size.Height))
    fly = writer and short == "FrameShape"
    if not fly:
        # Writer fly frames have no page position (sw/source/core/unocore/unoframe.cxx:SwXFrame::getPosition);
        # their place is the anchor and orientation properties below.
        pos = shape.getPosition()
        out["pos"] = (int(pos.X), int(pos.Y))
    for name in _SHAPE_PROPS:
        out[name] = _prop(shape, name)
    if out["FillGradient"] is not None:
        out["FillGradient"] = _gradient(shape.getPropertyValue("FillGradient"))
    if out["GraphicCrop"] is not None:
        out["GraphicCrop"] = _crop(shape.getPropertyValue("GraphicCrop"))
    out.update(_geometry(shape))

    if short == "ControlShape":
        out["kind"] = "control"
        out["control"] = _control_dict(shape.Control)
    elif short == "GroupShape":
        out["kind"] = "group"
        out["children"] = [read_object(shape.getByIndex(i), writer=writer) for i in range(shape.getCount())]
    elif short == "ConnectorShape":
        out["kind"] = "connector"
        for end, prop in (("start", "StartShape"), ("end", "EndShape")):
            target = shape.getPropertyValue(prop)
            out[end] = None if target is None else str(target.Name)
    elif short in ("LineShape", "PolyPolygonShape", "PolyLineShape"):
        out["kind"] = "line" if short == "LineShape" else "polygon"
    elif fly and shape.supportsService("com.sun.star.text.TextGraphicObject"):
        out["kind"] = "picture"
        out["picture"] = read_picture(shape)
    elif short == "GraphicObjectShape":
        out["kind"] = "picture"
        out["picture"] = read_picture(shape)
    elif fly and shape.supportsService("com.sun.star.text.TextEmbeddedObject"):
        model = shape.getEmbeddedObject()
        if model.supportsService("com.sun.star.chart2.ChartDocument"):
            out["kind"] = "chart"
            out["chart"] = _chart_dict(model)
        elif model.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
            out["kind"] = "ole"
            out["cells"] = _ole_cells(model)
        else:
            out["kind"] = "ole"
    elif short == "OLE2Shape":
        clsid = str(shape.getPropertyValue("CLSID") or "")
        if is_chart_clsid(clsid):
            out["kind"] = "chart"
            out["chart"] = _chart_dict(shape.Model)
            out["persist"] = _prop(shape, "PersistName")
        else:
            out["kind"] = "ole"
            out["formula"] = str(shape.Model.Formula)
    else:
        out["kind"] = "frame" if fly else ("textbox" if short == "TextShape" else "preset" if short == "CustomShape" else "other")
    if short != "GroupShape" and hasattr(shape, "getString"):
        out["text"] = str(shape.getString() or "")
    return out


def _page_objects(page: Any, *, writer: bool) -> dict[str, dict[str, Any]]:
    """Objects of one draw page in stacking order, keyed by name (``type#n`` for unnamed ones)."""
    out: dict[str, dict[str, Any]] = {}
    for idx in range(page.getCount()):
        shape = page.getByIndex(idx)
        short = str(shape.getShapeType()).rsplit(".", 1)[-1]
        # Comment pins and captions belong to the comment snapshot, not to the objects.
        if short in ("AnnotationShape", "CaptionShape"):
            continue
        entry = read_object(shape, writer=writer)
        if writer and short != "FrameShape":
            # ZOrder is the stacking order, which object_differences compares itself.
            entry["app"] = {k: v for k, v in shape_entry(shape).items() if k != "ZOrder"}
        entry["_index"] = idx
        key = entry["name"]
        # A frame or picture in a header or footer is drawn on every page that shows it.
        if writer and short == "FrameShape" and key in out:
            continue
        if not key or key in out:
            key = f"{key or entry['type']}#{sum(1 for k in out if k.startswith(key or entry['type']))}"
        out[key] = entry
    return out


def _read_pages(doc: Any, doc_type: str) -> list[dict[str, dict[str, Any]]]:
    """Every object of the document, one mapping per page (Writer has one page, Calc one per sheet)."""
    if doc_type == "writer":
        return [_page_objects(doc.getDrawPage(), writer=True)]
    if doc_type == "calc":
        sheets = doc.getSheets()
        pages = []
        for idx in range(sheets.getCount()):
            sheet = sheets.getByIndex(idx)
            objects = _page_objects(sheet.getDrawPage(), writer=False)
            charts = sheet.getCharts()
            for entry in objects.values():
                if entry.get("kind") == "chart":
                    name = entry["persist"]
                    entry["name"] = str(name)
                    entry["ranges"] = tuple(str(r) for r in charts.getByName(name).getRanges())
            # Charts are addressed by their PersistName, so key them by it.
            pages.append({(v["name"] if v.get("kind") == "chart" else k): v for k, v in objects.items()})
        return pages
    draw_pages = doc.getDrawPages()
    return [_page_objects(draw_pages.getByIndex(i), writer=False) for i in range(draw_pages.getCount())]


def read_objects(doc: Any, base: Mapping[str, Any], doc_type: str) -> list[dict[str, dict[str, Any]]]:
    """Every object of the document, one mapping per page (Writer has one page, Calc one per sheet).

    The keys carry the page, so that an :class:`Allow` names an object of one page only.
    """
    pages = _read_pages(doc, doc_type)
    if doc_type == "writer":
        for entry in pages[0].values():
            if entry["type"] == "FrameShape":
                entry["app"] = base["object_records"].get(entry["name"])
    elif doc_type == "calc":
        for objects, sheet in zip(pages, base["by_sheet"].values()):
            for entry, record in zip(objects.values(), sheet["shapes"], strict=True):
                entry["app"] = record
    else:
        for objects, slide in zip(pages, base["slides"]):
            records = {record["page_index"]: record for record in slide["shapes"]}
            for entry in objects.values():
                # Connector ends are shape indices there; ``start`` and ``end`` compare them by name.
                record = records[entry["_index"]]
                entry["app"] = {k: v for k, v in record.items() if k not in ("page_index", "connector")}
    return [{f"{number}/{key}": entry for key, entry in page.items()} for number, page in enumerate(pages)]


def read_properties(doc: Any) -> dict[str, Any]:
    """Built-in and custom document properties, without the extension's own ``WriterAgent...`` ones."""
    props = doc.getDocumentProperties()
    custom = props.getUserDefinedProperties()
    return {
        "title": str(props.Title),
        "subject": str(props.Subject),
        "author": str(props.Author),
        "description": str(props.Description),
        "keywords": tuple(props.Keywords),
        # The tools write these on their own (session and spill bookkeeping), so no edit asks for them.
        "custom": {p.Name: str(p.Value) for p in custom.getPropertyValues() if not p.Name.startswith("WriterAgent")},
    }


def _state(doc: Any) -> dict[str, Any]:
    um = doc.getUndoManager()
    url = str(doc.getURL() or "")
    stat = None
    if url.startswith("file:"):
        path = uno.fileUrlToSystemPath(url)
        if os.path.exists(path):
            info = os.stat(path)
            stat = (info.st_mtime_ns, info.st_size)
    return {
        "undo": len(um.getAllUndoActionTitles()),
        "redo": len(um.getAllRedoActionTitles()),
        "url": url,
        "file": stat,
    }


def object_snapshot(doc: Any, base: Mapping[str, Any], doc_type: str) -> ObjSnap:
    """*base* (the app's snapshot) plus the objects, document properties and undo/save state."""
    if doc_type == "writer":
        # A shape's position comes from layout. Inside LibreOffice (run.py without --urp) no idle
        # time passes between an edit and this read, so a turned shape keeps its old position.
        doc.getCurrentController().getFrame().getContainerWindow().getToolkit().processEventsToIdle()
    return {**base, "_objects": read_objects(doc, base, doc_type), "_meta": read_properties(doc), "_state": _state(doc)}


# --- Allowance --------------------------------------------------------------


@dataclass(frozen=True)
class Allow:
    """What one object edit may change. Everything else in the document must stay the same."""

    new: int = 0
    gone: frozenset[str] = frozenset()
    # (object key, field) pairs. Naming any field of an object also lets its ``app`` record change.
    fields: frozenset[tuple[str, str]] = frozenset()
    reorder: bool = False
    meta: bool = False
    # The app's own allowance for what is not an object (body blocks, cells, ...).
    base: Any = None


def object_differences(before: ObjSnap, after: ObjSnap, rule: Allow) -> list[str]:
    """Differences between the objects of *before* and *after* that *rule* does not allow."""
    diffs: list[str] = []
    pages_b, pages_a = before["_objects"], after["_objects"]
    if len(pages_b) != len(pages_a):
        return [f"pages: {len(pages_b)} -> {len(pages_a)}"]
    added = 0
    for page_no, (old, new) in enumerate(zip(pages_b, pages_a)):
        added += sum(1 for key in new if key not in old)
        for key, entry in old.items():
            label = f"page{key}"
            if key in rule.gone:
                if key in new:
                    diffs.append(f"{label}: still there")
                continue
            if key not in new:
                diffs.append(f"{label}: object removed")
                continue
            skip = {f for k, f in rule.fields if k == key}
            if skip:
                skip.add("app")
            left = {k: v for k, v in entry.items() if not k.startswith("_") and k not in skip}
            right = {k: v for k, v in new[key].items() if not k.startswith("_") and k not in skip}
            if left != right:
                diffs.extend(roundtrip_differences({label: left}, {label: right}))
        if not rule.reorder:
            left_order = [k for k in old if k in new]
            right_order = [k for k in new if k in old]
            if left_order != right_order:
                diffs.append(f"page{page_no}: stacking order {left_order} -> {right_order}")
    if added != rule.new:
        diffs.append(f"objects: expected {rule.new} new, got {added}")
    if not rule.meta and before["_meta"] != after["_meta"]:
        diffs.extend(roundtrip_differences({"properties": before["_meta"]}, {"properties": after["_meta"]}))
    return diffs


def _without_objects(snap: ObjSnap, doc_type: str) -> dict[str, Any]:
    """*snap* as the app snapshot, minus the object data that :func:`object_differences` checks."""
    base = {k: v for k, v in snap.items() if not k.startswith("_")}
    if doc_type == "calc":
        base["by_sheet"] = {n: {**s, "shapes": [], "charts": []} for n, s in base["by_sheet"].items()}
    elif doc_type in ("impress", "draw"):
        base["slides"] = [{**s, "shapes": []} for s in base["slides"]]
    else:
        parts = copy.copy(base["parts"])
        for name in ("shapes", "frames", "graphics", "embedded"):
            parts[name] = []
        base["parts"] = parts
    return base


def _without_controls(snap: dict[str, Any]) -> dict[str, Any]:
    """An Impress snapshot without the form control shapes."""
    return {**snap, "slides": [{**slide, "shapes": [s for s in slide["shapes"] if s["type"] != "ControlShape"]} for slide in snap["slides"]]}


def object_app(base: App[Any, Any]) -> App[ObjSnap, Allow]:
    """The object-level adapter over one app's *base* adapter."""
    doc_type = base.doc_type

    def snapshot(doc: Any) -> ObjSnap:
        return object_snapshot(doc, base.snapshot(doc), doc_type)

    def differences(before: ObjSnap, after: ObjSnap, allowed: Allow | None) -> list[str]:
        rule = Allow() if allowed is None else allowed
        inner = base.differences(_without_objects(before, doc_type), _without_objects(after, doc_type), rule.base)
        return [*inner, *object_differences(before, after, rule)]

    def save_differences(history: list[ObjSnap], initial: Any, final: Any, fmt: str = "") -> list[str]:
        # The app's own save check compares its whole snapshot, objects included.
        states = [{k: v for k, v in s.items() if not k.startswith("_")} for s in history]
        if fmt == ".pptx":
            # .pptx drops form controls, which would leave every later shape compared with its neighbour.
            states = [_without_controls(s) for s in states]
            initial, final = _without_controls(initial), _without_controls(final)
        return base.save_differences(states, initial, final, fmt)

    return replace(
        base,
        snapshot=snapshot,
        differences=differences,
        save_differences=save_differences,
        # Undo restores document content, not document properties (document_set_properties records none).
        undo_allowed=Allow(meta=True, base=base.undo_allowed),
        # The app's prepare_view feeds its text and selection actions; no object edit uses them.
        prepare_view=None,
    )
