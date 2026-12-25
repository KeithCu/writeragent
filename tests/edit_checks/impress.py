# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Impress and Draw snapshot, edit-check adapter, basic documents, and starter actions."""

from __future__ import annotations

import copy
import gc
import hashlib
import math
import os
import random
import struct
import tempfile
import time
import zlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import UnknownPropertyException

from plugin.calc.charts import is_chart_clsid
from plugin.draw.bridge import notes_text, set_notes_text
from plugin.draw.layouts import apply_slide_layout, layout_id
from plugin.framework.uno_context import create_property_value, enum_has_more, uno_same
from plugin.tests.testing_utils import (
    close_draw_family_doc,
    settle_after_draw_family_close,
)
from tests.edit_checks.core import Action, App, Call
from tests.writer.roundtrip import differences as roundtrip_differences

ImpressSnap = dict[str, Any]
ShapePath = tuple[int, ...]

_SAVE_POS_TOLERANCE = 3

# Batch-read in one XMultiPropertySet::getPropertyValues call per slide/shape/paragraph/portion
# (sd/source/ui/unoidl/unopage.cxx:SdGenericDrawPage::getPropertyValues,
# svx/source/unodraw/unoshape.cxx:SvxShape::getPropertyValues,
# editeng/source/uno/unotext.cxx:SvxUnoTextRangeBase::_getPropertyValues).
_SLIDE_PROPS = (
    "Width",
    "Height",
    "Layout",
    "Visible",
    "Effect",
    "Speed",
    "Duration",
    "Change",
    "TransitionDuration",
    "FooterText",
    "IsFooterVisible",
    "DateTimeText",
    "IsDateTimeVisible",
    "IsDateTimeFixed",
    "DateTimeFormat",
    "IsPageNumberVisible",
    "IsHeaderVisible",
    "Background",
)
_BG_FILL_PROPS = (
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "FillGradientName",
    "FillHatchName",
    "FillBitmapName",
)
_SHAPE_PROPS = (
    "Name",
    "RotateAngle",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "FillGradientName",
    "FillHatchName",
    "FillBitmapName",
    "LineStyle",
    "LineColor",
    "LineWidth",
    "LineTransparence",
    "Title",
    "Description",
    "IsEmptyPresentationObject",
    "StartShape",
    "EndShape",
    "CLSID",
)
_PARA_PROPS = ("ParaAdjust", "ParaLeftMargin", "NumberingLevel")
_RUN_PROPS = (
    "CharFontName",
    "CharHeight",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "CharUnderline",
    "CharStrikeout",
)
_NON_TEXT_TYPES = frozenset({"GroupShape", "TableShape", "GraphicObjectShape", "OLE2Shape"})
# Master header/footer/date/slide-number placeholders reflect the currently active slide's text
# whenever the active slide changes, so their dynamic text is omitted from master snapshots.
_MASTER_DYNAMIC_PLACEHOLDERS = frozenset({"FooterShape", "SlideNumberShape", "DateTimeShape", "HeaderShape"})
_CHART_CLSID = "12DCAE26-281F-416F-a234-c3086127382e"
_TRANSITION_KEYS = ("Effect", "Speed", "Duration", "Change", "TransitionDuration")
_HF_KEYS = (
    "FooterText",
    "IsFooterVisible",
    "DateTimeText",
    "IsDateTimeVisible",
    "IsDateTimeFixed",
    "DateTimeFormat",
    "IsPageNumberVisible",
    "IsHeaderVisible",
)

# Shapes fetched from a live Draw/Impress document stay referenced here until the document is
# reset or closed. Releasing a shape proxy sends an async URP release on TID releasehack
# (binaryurp/source/bridge.cxx:Bridge::makeReleaseCall) that can race a fresh page.getByIndex
# wrapper in SdrObject::getUnoShape (svx/source/svdraw/svdobj.cxx).
_HELD_PROXIES: dict[int, list[Any]] = {}


def release_held_shapes(doc: Any) -> None:
    """Drop retained UNO shape proxies for *doc* and let async URP releases drain before teardown."""
    if _HELD_PROXIES.pop(id(doc), None):
        gc.collect()
        time.sleep(0.05)


def _plain(value: Any) -> Any:
    if isinstance(value, (uno.Enum, uno.Char)):
        return value.value
    if isinstance(value, float) and math.isnan(value):
        return "<nan>"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return tuple(_plain(v) for v in value)
    return str(value)


def _get_prop(obj: Any, name: str) -> Any:
    try:
        return _plain(obj.getPropertyValue(name))
    except UnknownPropertyException:
        return None


def _norm_fill(
    style: Any,
    color: Any,
    transparence: Any,
    gradient: Any,
    hatch: Any,
    bitmap: Any,
) -> dict[str, Any] | None:
    if style is None:
        return None
    if style == "NONE":
        return {"style": "NONE"}
    out: dict[str, Any] = {"style": style, "transparency": transparence}
    if style == "SOLID":
        out["color"] = color
    elif style == "GRADIENT":
        out["gradient"] = gradient
    elif style == "HATCH":
        out["hatch"] = hatch
    elif style == "BITMAP":
        out["bitmap"] = bitmap
    return out


def _norm_outline(style: Any, color: Any, width: Any, transparence: Any) -> dict[str, Any] | None:
    if style is None:
        return None
    if style == "NONE":
        return {"style": "NONE"}
    return {
        "style": style,
        "color": color,
        "width": width,
        "transparency": transparence,
    }


def _read_background(bg: Any) -> dict[str, Any] | None:
    if bg is None:
        return None
    vals = [_get_prop(bg, name) for name in _BG_FILL_PROPS]
    return _norm_fill(*vals)


def _read_shape_text(shape: Any) -> list[dict[str, Any]]:
    if not shape.getString():
        return []
    paras: list[dict[str, Any]] = []
    penum = shape.createEnumeration()
    while enum_has_more(penum):
        para = penum.nextElement()
        align, left_margin, num_level = (_plain(v) for v in para.getPropertyValues(_PARA_PROPS))
        runs: list[tuple[str, tuple[tuple[str, Any], ...]]] = []
        renum = para.createEnumeration()
        while enum_has_more(renum):
            portion = renum.nextElement()
            text = portion.getString()
            if not text:
                continue
            rvals = tuple(zip(_RUN_PROPS, (_plain(v) for v in portion.getPropertyValues(_RUN_PROPS))))
            if runs and runs[-1][1] == rvals:
                runs[-1] = (runs[-1][0] + text, rvals)
            else:
                runs.append((text, rvals))
        paras.append({
            "text": para.getString(),
            "align": align,
            "left_margin": left_margin,
            "numbering_level": num_level,
            "runs": runs,
        })
    return paras


def _read_table(shape: Any) -> dict[str, Any]:
    model = shape.Model
    nrows = int(model.RowCount)
    ncols = int(model.ColumnCount)
    cells: list[list[str]] = []
    merged: list[tuple[int, int, int, int]] = []
    for row_idx in range(nrows):
        row_cells: list[str] = []
        for col_idx in range(ncols):
            cell = model.getCellByPosition(col_idx, row_idx)
            row_cells.append(str(cell.getString() or ""))
            rspan = int(cell.getRowSpan())
            cspan = int(cell.getColumnSpan())
            if not cell.isMerged() and (rspan > 1 or cspan > 1):
                merged.append((row_idx, col_idx, rspan, cspan))
        cells.append(row_cells)
    return {"rows": nrows, "cols": ncols, "cells": cells, "merged": merged}


def _read_chart(shape: Any) -> dict[str, Any] | None:
    chart_doc = shape.Model
    if chart_doc is None:
        return None
    diagram = chart_doc.getDiagram()
    diagram_type = str(diagram.getDiagramType()) if diagram is not None else ""
    main_title = str(chart_doc.getTitle().String) if _get_prop(chart_doc, "HasMainTitle") else ""
    sub_title = str(chart_doc.getSubTitle().String) if _get_prop(chart_doc, "HasSubTitle") else ""
    x_title = ""
    y_title = ""
    if diagram is not None:
        if _get_prop(diagram, "HasXAxisTitle"):
            x_title = str(diagram.getXAxisTitle().String)
        if _get_prop(diagram, "HasYAxisTitle"):
            y_title = str(diagram.getYAxisTitle().String)
    cdata = chart_doc.getData()
    rows = tuple(tuple(_plain(v) for v in row) for row in cdata.getData()) if cdata is not None else ()
    row_desc = tuple(str(s) for s in cdata.getRowDescriptions()) if cdata is not None else ()
    col_desc = tuple(str(s) for s in cdata.getColumnDescriptions()) if cdata is not None else ()
    return {
        "diagram_type": diagram_type,
        "titles": {"main": main_title, "sub": sub_title, "x": x_title, "y": y_title},
        "row_descriptions": row_desc,
        "col_descriptions": col_desc,
        "data": rows,
    }


def _read_picture(shape: Any) -> dict[str, Any] | None:
    graphic = shape.getPropertyValue("Graphic")
    if graphic is None:
        return None
    px = graphic.SizePixel
    dib = bytes(graphic.getDIB())
    return {
        "pixel_size": (int(px.Width), int(px.Height)),
        "hash": hashlib.sha256(dib).hexdigest(),
    }


def _fetch_shape_tree(
    container: Any,
    held: list[Any],
    *,
    prefix: ShapePath = (),
    include_page_index: bool = False,
) -> tuple[list[tuple[ShapePath, Any, str, int | None, list[Any]]], list[tuple[ShapePath, Any]]]:
    """Fetch every shape in *container* once, skipping LibreOffice's internal AnnotationShape pins."""
    nodes: list[tuple[ShapePath, Any, str, int | None, list[Any]]] = []
    flat: list[tuple[ShapePath, Any]] = []
    raw_shapes = [container.getByIndex(i) for i in range(int(container.getCount()))]
    held.extend(raw_shapes)
    snap_idx = 0
    for raw_idx, shape in enumerate(raw_shapes):
        full_type = str(shape.getShapeType() or "")
        if full_type == "com.sun.star.drawing.AnnotationShape":
            continue
        path = (*prefix, snap_idx)
        snap_idx += 1
        flat.append((path, shape))
        children: list[Any] = []
        if "GroupShape" in full_type:
            child_nodes, child_flat = _fetch_shape_tree(shape, held, prefix=path, include_page_index=False)
            children = child_nodes
            flat.extend(child_flat)
        nodes.append((path, shape, full_type, raw_idx if include_page_index else None, children))
    return nodes, flat


def _find_shape_path(target: Any, flat_shapes: Sequence[tuple[ShapePath, Any]]) -> ShapePath | None:
    if target is None:
        return None
    for path, candidate in flat_shapes:
        if uno_same(target, candidate):
            return path
    return None


def _build_shape_dict(
    node: tuple[ShapePath, Any, str, int | None, list[Any]],
    flat_shapes: Sequence[tuple[ShapePath, Any]],
    *,
    is_master: bool = False,
) -> dict[str, Any]:
    _path, shape, full_type, raw_idx, child_nodes = node
    short_type = full_type.rsplit(".", 1)[-1] if full_type else ""
    raw_vals = shape.getPropertyValues(_SHAPE_PROPS)
    prop_map = dict(zip(_SHAPE_PROPS, raw_vals))

    pos = shape.getPosition()
    size = shape.getSize()
    rotate = _plain(prop_map["RotateAngle"])
    fill = _norm_fill(
        _plain(prop_map["FillStyle"]),
        _plain(prop_map["FillColor"]),
        _plain(prop_map["FillTransparence"]),
        _plain(prop_map["FillGradientName"]),
        _plain(prop_map["FillHatchName"]),
        _plain(prop_map["FillBitmapName"]),
    )
    outline = _norm_outline(
        _plain(prop_map["LineStyle"]),
        _plain(prop_map["LineColor"]),
        _plain(prop_map["LineWidth"]),
        _plain(prop_map["LineTransparence"]),
    )
    placeholder: tuple[str, bool] | None = None
    if full_type.startswith("com.sun.star.presentation."):
        placeholder = (short_type, bool(_plain(prop_map["IsEmptyPresentationObject"])))

    entry: dict[str, Any] = {
        "type": short_type,
        "name": str(_plain(prop_map["Name"]) or ""),
        "pos": (int(pos.X), int(pos.Y)),
        "size": (int(size.Width), int(size.Height)),
        "rotation": int(rotate) if isinstance(rotate, (int, float)) else None,
        "fill": fill,
        "outline": outline,
        "alt_text": (str(_plain(prop_map["Title"]) or ""), str(_plain(prop_map["Description"]) or "")),
        "placeholder": placeholder,
    }
    if raw_idx is not None:
        entry["page_index"] = raw_idx

    if short_type == "GroupShape":
        entry["children"] = [_build_shape_dict(child, flat_shapes, is_master=is_master) for child in child_nodes]
    elif short_type == "TableShape":
        entry["table"] = _read_table(shape)
    elif short_type == "GraphicObjectShape":
        entry["picture"] = _read_picture(shape)
    elif short_type == "OLE2Shape" and is_chart_clsid(prop_map["CLSID"]):
        entry["chart"] = _read_chart(shape)
    else:
        if short_type == "ConnectorShape":
            entry["connector"] = {
                "start": _find_shape_path(prop_map["StartShape"], flat_shapes),
                "end": _find_shape_path(prop_map["EndShape"], flat_shapes),
            }
        skip_dynamic_master_text = is_master and short_type in _MASTER_DYNAMIC_PLACEHOLDERS
        if (
            not skip_dynamic_master_text
            and short_type not in _NON_TEXT_TYPES
            and shape.supportsService("com.sun.star.drawing.Text")
        ):
            # Master outliner templates hold 9 boilerplate outline-level paragraphs; reading their
            # plain text in one call keeps snapshot time well under half a second while still
            # catching master text edits.
            entry["text"] = str(shape.getString() or "") if is_master else _read_shape_text(shape)
    return entry


def _read_page_shapes(
    container: Any,
    held: list[Any],
    *,
    include_page_index: bool,
    is_master: bool = False,
) -> list[dict[str, Any]]:
    nodes, flat = _fetch_shape_tree(container, held, include_page_index=include_page_index)
    return [_build_shape_dict(node, flat, is_master=is_master) for node in nodes]


def _read_comments(page: Any) -> list[tuple[str, str]]:
    comments: list[tuple[str, str]] = []
    enum = page.createAnnotationEnumeration()
    while enum_has_more(enum):
        ann = enum.nextElement()
        author = str(ann.Author or "")
        tr = ann.TextRange
        text = str(tr.getString() or "") if tr is not None else ""
        comments.append((author, text))
    return comments


def slide_name_norm(raw_name: Any, slide_idx: int) -> str | None:
    """Drop positional defaults ``page<index + 1>`` (sd/source/ui/unoidl/unopage.cxx:getPageApiName)."""
    text = str(raw_name or "").strip()
    if not text or text == f"page{slide_idx + 1}":
        return None
    return text


def impress_snapshot(doc: Any, *, hold_proxies: bool = True) -> ImpressSnap:
    """Take a plain-data structural snapshot of an Impress or Draw document.

    Every shape on each page and master is fetched once via ``getByIndex``. When *hold_proxies*
    is ``True``, a single brief settle lets any just-finished tool's async ``~SvxShape`` release
    complete before fetching, and all fetched proxies stay referenced in ``_HELD_PROXIES`` until
    :func:`release_held_shapes` is called.
    """
    if hold_proxies:
        time.sleep(0.05)
        held = _HELD_PROXIES.setdefault(id(doc), [])
    else:
        held = []

    master_pages = doc.getMasterPages()
    master_objs = [master_pages.getByIndex(i) for i in range(int(master_pages.getCount()))]
    held.extend(master_objs)

    draw_pages = doc.getDrawPages()
    page_objs = [draw_pages.getByIndex(i) for i in range(int(draw_pages.getCount()))]
    held.extend(page_objs)

    current_slide: int | None = None
    controller = doc.getCurrentController()
    if controller is not None:
        cur_page = controller.getCurrentPage()
        if cur_page is not None:
            for idx, page in enumerate(page_objs):
                if uno_same(cur_page, page):
                    current_slide = idx
                    break

    master_used_by: list[list[int]] = [[] for _idx in range(len(master_objs))]
    slides: list[dict[str, Any]] = []
    for idx, page in enumerate(page_objs):
        raw_vals = page.getPropertyValues(_SLIDE_PROPS)
        pmap = dict(zip(_SLIDE_PROPS, raw_vals))
        master_idx: int | None = None
        page_master = page.MasterPage
        if page_master is not None:
            for m_idx, m_obj in enumerate(master_objs):
                if uno_same(page_master, m_obj):
                    master_idx = m_idx
                    master_used_by[m_idx].append(idx)
                    break

        slides.append({
            "name": slide_name_norm(page.Name, idx),
            "size": (int(_plain(pmap["Width"]) or 0), int(_plain(pmap["Height"]) or 0)),
            "layout": _plain(pmap["Layout"]),
            "master": master_idx,
            "visible": _plain(pmap["Visible"]),
            "background": _read_background(pmap["Background"]),
            "transition": {k: _plain(pmap[k]) for k in _TRANSITION_KEYS},
            "header_footer": {k: _plain(pmap[k]) for k in _HF_KEYS},
            "comments": _read_comments(page),
            "notes": notes_text(page),
            "shapes": _read_page_shapes(page, held, include_page_index=True),
        })

    masters: list[dict[str, Any]] = []
    for m_idx, m_obj in enumerate(master_objs):
        masters.append({
            "name": str(m_obj.Name or ""),
            "used_by": master_used_by[m_idx],
            "shapes": _read_page_shapes(m_obj, held, include_page_index=False, is_master=True),
        })

    return {
        "slide_count": len(slides),
        "current_slide": current_slide,
        "masters": masters,
        "slides": slides,
    }


# --- Comparison and allowances ----------------------------------------------


@dataclass(frozen=True)
class ImpressAllowed:
    """Changes permitted between two :type:`ImpressSnap` snapshots for a single edit."""

    deck_op: Literal["add", "remove", "move"] | None = None
    slide_index: int | None = None
    move_to: int | None = None
    current_slide: bool = False
    slide_fields: frozenset[str] = frozenset()
    shape_op: Literal["add_top", "remove", "edit", "placeholders"] | None = None
    shape_index: int | None = None
    shape_fields: frozenset[str] = frozenset()
    glued_connectors_follow: bool = False
    table_cell: tuple[int, int] | None = None


NO_CHANGE = ImpressAllowed()
UNDO_VIEW_ONLY = ImpressAllowed(current_slide=True)


def _strip_shape_index(shape: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in shape.items() if k != "page_index"}
    if "children" in out:
        out["children"] = [_strip_shape_index(c) for c in out["children"]]
    return out


def _comparable_slide(slide: dict[str, Any], *, drop_master: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in slide.items() if not (drop_master and k == "master")}
    out["shapes"] = [_strip_shape_index(s) for s in slide["shapes"]]
    return out


def _comparable_masters(masters: Sequence[dict[str, Any]], *, include_used_by: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for master in masters:
        entry: dict[str, Any] = {
            "name": master["name"],
            "shapes": [_strip_shape_index(s) for s in master["shapes"]],
        }
        if include_used_by:
            entry["used_by"] = list(master["used_by"])
        out.append(entry)
    return out


def _reindex_connector_after_remove(path: ShapePath | None, removed_idx: int) -> ShapePath | None:
    if path is None:
        return None
    head = path[0]
    if head == removed_idx:
        return None
    if head > removed_idx:
        return (head - 1, *path[1:])
    return path


def _shape_diff_with_fields(
    before_s: dict[str, Any],
    after_s: dict[str, Any],
    allowed_fields: frozenset[str],
    table_cell: tuple[int, int] | None,
    label: str,
) -> list[str]:
    b_cmp = {k: v for k, v in before_s.items() if k not in allowed_fields}
    a_cmp = {k: v for k, v in after_s.items() if k not in allowed_fields}
    if table_cell is not None and "table" in before_s and "table" in after_s:
        b_cmp.pop("table", None)
        a_cmp.pop("table", None)
        diffs = roundtrip_differences({label: b_cmp}, {label: a_cmp})
        b_tbl = copy.deepcopy(before_s["table"])
        a_tbl = copy.deepcopy(after_s["table"])
        row_i, col_i = table_cell
        if 0 <= row_i < len(b_tbl["cells"]) and 0 <= col_i < len(b_tbl["cells"][row_i]):
            b_tbl["cells"][row_i][col_i] = "<allowed>"
        if 0 <= row_i < len(a_tbl["cells"]) and 0 <= col_i < len(a_tbl["cells"][row_i]):
            a_tbl["cells"][row_i][col_i] = "<allowed>"
        diffs.extend(roundtrip_differences({f"{label}.table": b_tbl}, {f"{label}.table": a_tbl}))
        return diffs
    return roundtrip_differences({label: b_cmp}, {label: a_cmp})


def _diff_slide_shapes(
    b_shapes: list[dict[str, Any]],
    a_shapes: list[dict[str, Any]],
    rule: ImpressAllowed,
    slide_label: str,
) -> list[str]:
    if rule.shape_op is None:
        return roundtrip_differences({f"{slide_label}.shapes": b_shapes}, {f"{slide_label}.shapes": a_shapes})

    if rule.shape_op == "add_top":
        if len(a_shapes) != len(b_shapes) + 1:
            return [f"{slide_label}.shapes: expected +1 shape on top ({len(b_shapes)} -> {len(a_shapes)})"]
        return roundtrip_differences({f"{slide_label}.shapes": b_shapes}, {f"{slide_label}.shapes": a_shapes[:-1]})

    if rule.shape_op == "remove":
        if rule.shape_index is None or not (0 <= rule.shape_index < len(b_shapes)):
            return [f"{slide_label}.shapes: invalid remove index {rule.shape_index!r}"]
        if len(a_shapes) != len(b_shapes) - 1:
            return [f"{slide_label}.shapes: expected -1 shape ({len(b_shapes)} -> {len(a_shapes)})"]
        expected: list[dict[str, Any]] = []
        for idx, shp in enumerate(b_shapes):
            if idx == rule.shape_index:
                continue
            cloned = copy.deepcopy(shp)
            if "connector" in cloned:
                cloned["connector"] = {
                    "start": _reindex_connector_after_remove(cloned["connector"]["start"], rule.shape_index),
                    "end": _reindex_connector_after_remove(cloned["connector"]["end"], rule.shape_index),
                }
            expected.append(cloned)
        return roundtrip_differences({f"{slide_label}.shapes": expected}, {f"{slide_label}.shapes": a_shapes})

    if rule.shape_op == "placeholders":
        b_non_ph = [s for s in b_shapes if s.get("placeholder") is None]
        a_non_ph = [s for s in a_shapes if s.get("placeholder") is None]
        return roundtrip_differences({f"{slide_label}.non_placeholders": b_non_ph}, {f"{slide_label}.non_placeholders": a_non_ph})

    # shape_op == "edit"
    if len(b_shapes) != len(a_shapes):
        return roundtrip_differences({f"{slide_label}.shapes": b_shapes}, {f"{slide_label}.shapes": a_shapes})
    diffs: list[str] = []
    target_path = (rule.shape_index,) if rule.shape_index is not None else None
    for idx, (bs, as_) in enumerate(zip(b_shapes, a_shapes)):
        label = f"{slide_label}.shapes[{idx}]"
        if idx == rule.shape_index:
            diffs.extend(_shape_diff_with_fields(bs, as_, rule.shape_fields, rule.table_cell, label))
        elif (
            rule.glued_connectors_follow
            and target_path is not None
            and "connector" in bs
            and (bs["connector"]["start"] == target_path or bs["connector"]["end"] == target_path)
        ):
            # Glued connectors may shift pos/size to follow the moved endpoint, while keeping glue targets intact.
            diffs.extend(_shape_diff_with_fields(bs, as_, frozenset({"pos", "size"}), None, label))
        elif bs != as_:
            diffs.extend(roundtrip_differences({label: bs}, {label: as_}))
    return diffs


def impress_differences(
    before: ImpressSnap,
    after: ImpressSnap,
    allowed: ImpressAllowed | None = None,
) -> list[str]:
    """Return structural differences between *before* and *after* outside *allowed*."""
    rule = NO_CHANGE if allowed is None else allowed
    diffs: list[str] = []

    if not rule.current_slide and before["current_slide"] != after["current_slide"]:
        diffs.append(f"current_slide: {before['current_slide']!r} -> {after['current_slide']!r}")

    include_used_by = rule.deck_op is None
    b_masters = _comparable_masters(before["masters"], include_used_by=include_used_by)
    a_masters = _comparable_masters(after["masters"], include_used_by=include_used_by)
    if b_masters != a_masters:
        diffs.extend(roundtrip_differences({"masters": b_masters}, {"masters": a_masters}))

    b_slides = [_comparable_slide(s) for s in before["slides"]]
    a_slides = [_comparable_slide(s) for s in after["slides"]]

    if rule.deck_op == "add":
        if len(a_slides) != len(b_slides) + 1:
            diffs.append(f"slides: expected +1 slide ({len(b_slides)} -> {len(a_slides)})")
            return diffs
        ins = len(b_slides) if rule.slide_index is None else rule.slide_index
        remaining_after = a_slides[:ins] + a_slides[ins + 1 :]
        if b_slides != remaining_after:
            diffs.extend(roundtrip_differences({"slides": b_slides}, {"slides": remaining_after}))
        return diffs

    if rule.deck_op == "remove":
        if rule.slide_index is None or not (0 <= rule.slide_index < len(b_slides)):
            diffs.append(f"slides: invalid remove index {rule.slide_index!r}")
            return diffs
        if len(a_slides) != len(b_slides) - 1:
            diffs.append(f"slides: expected -1 slide ({len(b_slides)} -> {len(a_slides)})")
            return diffs
        expected = b_slides[: rule.slide_index] + b_slides[rule.slide_index + 1 :]
        if expected != a_slides:
            diffs.extend(roundtrip_differences({"slides": expected}, {"slides": a_slides}))
        return diffs

    if rule.deck_op == "move":
        if (
            rule.slide_index is None
            or rule.move_to is None
            or len(b_slides) != len(a_slides)
            or not (0 <= rule.slide_index < len(b_slides))
            or not (0 <= rule.move_to < len(b_slides))
        ):
            diffs.append(f"slides: invalid move {rule.slide_index!r} -> {rule.move_to!r}")
            return diffs
        expected = list(b_slides)
        moved = expected.pop(rule.slide_index)
        expected.insert(rule.move_to, moved)
        if expected != a_slides:
            diffs.extend(roundtrip_differences({"slides": expected}, {"slides": a_slides}))
        return diffs

    if len(b_slides) != len(a_slides):
        diffs.extend(roundtrip_differences({"slides": b_slides}, {"slides": a_slides}))
        return diffs

    for idx, (bs, as_) in enumerate(zip(b_slides, a_slides)):
        label = f"slides[{idx}]"
        if idx != rule.slide_index:
            if bs != as_:
                diffs.extend(roundtrip_differences({label: bs}, {label: as_}))
            continue
        b_rest = {k: v for k, v in bs.items() if k != "shapes" and k not in rule.slide_fields}
        a_rest = {k: v for k, v in as_.items() if k != "shapes" and k not in rule.slide_fields}
        if b_rest != a_rest:
            diffs.extend(roundtrip_differences({label: b_rest}, {label: a_rest}))
        diffs.extend(_diff_slide_shapes(bs["shapes"], as_["shapes"], rule, label))

    return diffs


# --- Save / reopen and tolerance helpers ------------------------------------


def _save_and_snapshot_formats(
    ctx: Any,
    doc: Any,
    formats: Sequence[tuple[str, str]],
) -> dict[str, ImpressSnap]:
    """Store *doc* in each ``(suffix, filter_name)``, reload hidden, snapshot, and close via draw-family teardown."""
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    out: dict[str, ImpressSnap] = {}
    for suffix, filter_name in formats:
        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        reloaded = None
        try:
            url = uno.systemPathToFileUrl(path)
            doc.storeToURL(url, (create_property_value("FilterName", filter_name),))
            reloaded = desktop.loadComponentFromURL(url, "_blank", 0, (create_property_value("Hidden", True),))
            out[suffix] = impress_snapshot(reloaded, hold_proxies=False)
        finally:
            if reloaded is not None:
                close_draw_family_doc(reloaded)
                reloaded = None
                settle_after_draw_family_close()
            if os.path.exists(path):
                os.unlink(path)
    return out


def impress_save_snapshots(ctx: Any, doc: Any) -> dict[str, ImpressSnap]:
    """Save *doc* as ``.odp`` and ``.pptx``, reopen each hidden, and snapshot it."""
    return _save_and_snapshot_formats(
        ctx, doc, ((".odp", "impress8"), (".pptx", "Impress MS PowerPoint 2007 XML"))
    )


def draw_save_snapshots(ctx: Any, doc: Any) -> dict[str, ImpressSnap]:
    """Save a Draw document as ``.odg``, reopen hidden, and snapshot it."""
    return _save_and_snapshot_formats(ctx, doc, ((".odg", "draw8"),))


def _coords_close(a: Any, b: Any, tol: int = _SAVE_POS_TOLERANCE) -> bool:
    return (
        isinstance(a, tuple)
        and isinstance(b, tuple)
        and len(a) == 2
        and len(b) == 2
        and all(isinstance(x, int) and isinstance(y, int) and abs(x - y) <= tol for x, y in zip(a, b))
    )


def _approx_equal(a: Any, b: Any, *, tol: int = _SAVE_POS_TOLERANCE) -> bool:
    """Compare snapshot structures, tolerating ``pos`` / ``size`` drift up to *tol* 1/100 mm."""
    if a == b:
        return True
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a) != set(b):
            return False
        for key in a:
            if key in ("pos", "size"):
                if not _coords_close(a[key], b[key], tol):
                    return False
            elif not _approx_equal(a[key], b[key], tol=tol):
                return False
        return True
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_approx_equal(x, y, tol=tol) for x, y in zip(a, b))
    if isinstance(a, tuple) and isinstance(b, tuple):
        return len(a) == len(b) and all(_approx_equal(x, y, tol=tol) for x, y in zip(a, b))
    return False


def _approx_diff(a: Any, b: Any, label: str) -> list[str]:
    if _approx_equal(a, b):
        return []
    return roundtrip_differences({label: a}, {label: b})


def _shape_texts(slide: dict[str, Any]) -> list[str]:
    out: list[str] = []

    def walk(shapes: Sequence[dict[str, Any]]) -> None:
        for shp in shapes:
            if "text" in shp:
                joined = "\n".join(p["text"] for p in shp["text"]).strip()
                if joined:
                    out.append(joined)
            if "table" in shp:
                for row in shp["table"]["cells"]:
                    for cell in row:
                        if cell.strip():
                            out.append(cell.strip())
            if "children" in shp:
                walk(shp["children"])

    walk(slide["shapes"])
    return out


def _slide_changed_save_diffs(
    open_before: dict[str, Any],
    open_after: dict[str, Any],
    saved_before: dict[str, Any],
    saved_after: dict[str, Any],
    label: str,
) -> list[str]:
    """Compare one edited slide's saved delta against its open delta."""
    diffs: list[str] = []

    if open_before["visible"] == open_after["visible"]:
        if saved_before["visible"] != saved_after["visible"]:
            diffs.append(f"{label}.visible: {saved_before['visible']!r} -> {saved_after['visible']!r}")
    elif saved_after["visible"] != open_after["visible"]:
        diffs.append(f"{label}.visible: open={open_after['visible']!r} saved={saved_after['visible']!r}")

    if open_before["notes"] == open_after["notes"]:
        if saved_before["notes"] != saved_after["notes"]:
            diffs.append(f"{label}.notes: {saved_before['notes']!r} -> {saved_after['notes']!r}")
    elif (saved_after["notes"] or "").strip() != (open_after["notes"] or "").strip():
        diffs.append(f"{label}.notes: open={open_after['notes']!r} saved={saved_after['notes']!r}")

    if open_before["comments"] == open_after["comments"]:
        if saved_before["comments"] != saved_after["comments"]:
            diffs.append(f"{label}.comments: {saved_before['comments']!r} -> {saved_after['comments']!r}")
    else:
        o_add = Counter(open_after["comments"]) - Counter(open_before["comments"])
        o_rem = Counter(open_before["comments"]) - Counter(open_after["comments"])
        s_add = Counter(saved_after["comments"]) - Counter(saved_before["comments"])
        s_rem = Counter(saved_before["comments"]) - Counter(saved_after["comments"])
        # PPTX drops comment author or rewrites empty author to defaults; compare text multiset when authors differ.
        if (o_add, o_rem) != (s_add, s_rem):
            o_txt_add = Counter(t for _a, t in o_add.elements())
            o_txt_rem = Counter(t for _a, t in o_rem.elements())
            s_txt_add = Counter(t for _a, t in s_add.elements())
            s_txt_rem = Counter(t for _a, t in s_rem.elements())
            if (o_txt_add, o_txt_rem) != (s_txt_add, s_txt_rem):
                diffs.append(f"{label}.comments: open delta ({o_rem}, {o_add}) != saved delta ({s_rem}, {s_add})")

    if open_before["transition"] == open_after["transition"]:
        if saved_before["transition"] != saved_after["transition"]:
            diffs.extend(
                roundtrip_differences(
                    {f"{label}.transition": saved_before["transition"]},
                    {f"{label}.transition": saved_after["transition"]},
                )
            )
    elif saved_after["transition"] == saved_before["transition"]:
        diffs.append(f"{label}.transition: open changed but saved file matched unedited baseline")

    if open_before["header_footer"] == open_after["header_footer"]:
        if saved_before["header_footer"] != saved_after["header_footer"]:
            diffs.extend(
                roundtrip_differences(
                    {f"{label}.header_footer": saved_before["header_footer"]},
                    {f"{label}.header_footer": saved_after["header_footer"]},
                )
            )
    else:
        for key in _HF_KEYS:
            if open_before["header_footer"][key] != open_after["header_footer"][key]:
                if saved_after["header_footer"][key] != open_after["header_footer"][key]:
                    diffs.append(
                        f"{label}.header_footer.{key}: open={open_after['header_footer'][key]!r} "
                        f"saved={saved_after['header_footer'][key]!r}"
                    )

    if open_before["shapes"] == open_after["shapes"]:
        diffs.extend(_approx_diff(saved_before["shapes"], saved_after["shapes"], f"{label}.shapes"))
    else:
        open_delta = len(open_after["shapes"]) - len(open_before["shapes"])
        saved_delta = len(saved_after["shapes"]) - len(saved_before["shapes"])
        # Layout changes can add/drop empty placeholders differently in PPTX; non-layout shape count delta must match.
        if open_before["layout"] == open_after["layout"] and open_delta != saved_delta:
            diffs.append(f"{label}.shapes: count delta open={open_delta} saved={saved_delta}")
        elif _approx_equal(saved_before["shapes"], saved_after["shapes"]):
            diffs.append(f"{label}.shapes: open shapes changed but saved file matched unedited baseline")
        else:
            # Verify every newly added/updated shape text or table cell survived save.
            o_new_texts = Counter(_shape_texts(open_after)) - Counter(_shape_texts(open_before))
            s_new_texts = Counter(_shape_texts(saved_after)) - Counter(_shape_texts(saved_before))
            missing = o_new_texts - s_new_texts
            if missing:
                diffs.append(f"{label}.shapes: new text missing in saved file: {dict(missing)!r}")

    return diffs


def impress_save_differences(
    history: list[ImpressSnap],
    initial_saved: ImpressSnap,
    final_saved: ImpressSnap,
) -> list[str]:
    """Compare the saved-file delta against the open-document delta, tolerating 1-3 unit save jitter."""
    open_0 = history[0]
    open_final = history[-1]
    diffs: list[str] = []

    b_slides = [_comparable_slide(s) for s in open_0["slides"]]
    a_slides = [_comparable_slide(s) for s in open_final["slides"]]
    # LibreOffice's PPTX loader creates synthetic per-layout masters (Default, Default 1, ...) whose
    # numeric index shifts when slides are added, removed, or reordered.
    sb_slides = [_comparable_slide(s, drop_master=True) for s in initial_saved["slides"]]
    sa_slides = [_comparable_slide(s, drop_master=True) for s in final_saved["slides"]]

    open_slide_delta = len(a_slides) - len(b_slides)
    saved_slide_delta = len(sa_slides) - len(sb_slides)
    if open_slide_delta != saved_slide_delta:
        diffs.append(f"slide_count delta: open={open_slide_delta} saved={saved_slide_delta}")
        return diffs

    # Slide order permutation (e.g. slide_move).
    if len(b_slides) == len(a_slides) and b_slides != a_slides:
        perm: list[int] = []
        used: set[int] = set()
        for slide in a_slides:
            match = next((i for i, orig in enumerate(b_slides) if i not in used and orig == slide), None)
            if match is None:
                perm = []
                break
            perm.append(match)
            used.add(match)
        if perm:
            expected_saved = [sb_slides[i] for i in perm]
            for idx, (exp, got) in enumerate(zip(expected_saved, sa_slides)):
                diffs.extend(_approx_diff(exp, got, f"slides[{idx}]"))
            return diffs

    # Same slide count, no pure permutation: compare slide-by-slide.
    if len(b_slides) == len(a_slides):
        for idx, (ob, oa, sb, sa) in enumerate(zip(b_slides, a_slides, sb_slides, sa_slides)):
            if ob == oa:
                diffs.extend(_approx_diff(sb, sa, f"slides[{idx}]"))
            else:
                diffs.extend(_slide_changed_save_diffs(ob, oa, sb, sa, f"slides[{idx}]"))
        return diffs

    # Slide added or removed: match kept slides in order and verify they survived intact.
    if len(a_slides) == len(b_slides) + 1:
        ins = next((i for i in range(len(b_slides)) if b_slides[i] != a_slides[i]), len(b_slides))
        kept_saved = sa_slides[:ins] + sa_slides[ins + 1 :]
        for idx, (sb, sa) in enumerate(zip(sb_slides, kept_saved)):
            diffs.extend(_approx_diff(sb, sa, f"slides[kept:{idx}]"))
        o_new = a_slides[ins]
        s_new = sa_slides[ins]
        if Counter(_shape_texts(o_new)) != Counter(_shape_texts(s_new)):
            diffs.append(f"slides[{ins}]: added slide texts open={_shape_texts(o_new)!r} saved={_shape_texts(s_new)!r}")
        return diffs

    if len(a_slides) == len(b_slides) - 1:
        rem = next((i for i in range(len(a_slides)) if b_slides[i] != a_slides[i]), len(b_slides) - 1)
        expected_saved = sb_slides[:rem] + sb_slides[rem + 1 :]
        for idx, (sb, sa) in enumerate(zip(expected_saved, sa_slides)):
            diffs.extend(_approx_diff(sb, sa, f"slides[{idx}]"))
        return diffs

    return diffs


IMPRESS_APP: App[ImpressSnap, ImpressAllowed] = App(
    doc_type="impress",
    snapshot=impress_snapshot,
    differences=impress_differences,
    save_snapshots=impress_save_snapshots,
    save_differences=impress_save_differences,
    undo_allowed=UNDO_VIEW_ONLY,
)

DRAW_APP: App[ImpressSnap, ImpressAllowed] = App(
    doc_type="draw",
    snapshot=impress_snapshot,
    differences=impress_differences,
    save_snapshots=draw_save_snapshots,
    save_differences=impress_save_differences,
    undo_allowed=UNDO_VIEW_ONLY,
)


# --- Basic documents --------------------------------------------------------


def _tiny_png_bytes(width: int = 12, height: int = 8) -> bytes:
    """Deterministic RGB PNG for the basic Impress document's picture shape."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    rows = []
    for r in range(height):
        row = bytearray([0])
        for c in range(width):
            row.extend(((r * 31) % 256, (c * 37) % 256, 180))
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


def _wipe_draw_doc(doc: Any) -> Any:
    """Reset *doc* to a single empty page and clear retained shape proxies."""
    release_held_shapes(doc)
    pages = doc.getDrawPages()
    while int(pages.getCount()) > 1:
        pages.remove(pages.getByIndex(int(pages.getCount()) - 1))
    page0 = pages.getByIndex(0)
    while int(page0.getCount()) > 0:
        page0.remove(page0.getByIndex(int(page0.getCount()) - 1))
    aenum = page0.createAnnotationEnumeration()
    anns: list[Any] = []
    while enum_has_more(aenum):
        anns.append(aenum.nextElement())
    for ann in anns:
        page0.removeAnnotation(ann)
    return page0


def build_basic_impress(ctx: Any, doc: Any) -> None:
    """Populate *doc* with four slides on one master covering all basic Impress features.

    Slides: (0) title + bullets + footer/slide-number + transition + comment + notes,
    (1) title + 3x3 table with a merged cell + notes, (2) picture beside a column chart,
    (3) hidden slide with two rectangles, a glued connector, and a 2-shape group.
    """
    pages = doc.getDrawPages()
    s0 = _wipe_draw_doc(doc)
    master = s0.MasterPage

    # Slide 0: title and bullets, footer with slide number, transition, comment, notes.
    apply_slide_layout(s0, layout_id("text"))
    s0.Name = "Overview"
    for idx in range(int(s0.getCount())):
        shp = s0.getByIndex(idx)
        st = shp.getShapeType()
        if "TitleTextShape" in st:
            shp.setString("Quarterly Review")
        elif "OutlinerShape" in st:
            shp.setString("Revenue climbed steadily\rOperations stayed lean")
    s0.setPropertyValue("FooterText", "Confidential Deck")
    s0.setPropertyValue("IsFooterVisible", True)
    s0.setPropertyValue("IsPageNumberVisible", True)
    s0.setPropertyValue("Effect", uno.Enum("com.sun.star.presentation.FadeEffect", "DISSOLVE"))
    s0.setPropertyValue("Visible", True)
    set_notes_text(s0, "Welcome notes for the opening slide.")
    ann = s0.createAndInsertAnnotation()
    ann.Author = "Alice"
    ann.TextRange.setString("Verify Q3 numbers")

    # Slide 1: table with a merged cell + notes.
    s1 = pages.insertNewByIndex(1)
    s1.MasterPage = master
    apply_slide_layout(s1, layout_id("title_only"))
    s1.Name = "Metrics"
    s1.getByIndex(0).setString("Revenue Table")
    tbl = doc.createInstance("com.sun.star.drawing.TableShape")
    s1.add(tbl)
    tbl.Name = "MetricsTable"
    model = tbl.Model
    model.getRows().insertByIndex(1, 2)
    model.getColumns().insertByIndex(1, 2)
    tbl.setPosition(Point(3000, 5000))
    tbl.setSize(Size(21000, 9000))
    for r_idx, row in enumerate((("Region", "Q1", "Q2"), ("North", "10", "12"), ("South", "8", "9"))):
        for c_idx, val in enumerate(row):
            model.getCellByPosition(c_idx, r_idx).setString(val)
    model.createCursorByRange(model.getCellRangeByPosition(1, 2, 2, 2)).merge()
    set_notes_text(s1, "Discuss regional split.")

    # Slide 2: picture beside a chart.
    s2 = pages.insertNewByIndex(2)
    s2.MasterPage = master
    apply_slide_layout(s2, layout_id("blank"))
    s2.Name = "Visuals"
    fd, png_path = tempfile.mkstemp(suffix=".png")
    try:
        os.write(fd, _tiny_png_bytes(12, 8))
        os.close(fd)
        gp = ctx.getServiceManager().createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        graphic = gp.queryGraphic((create_property_value("URL", uno.systemPathToFileUrl(png_path)),))
    finally:
        os.unlink(png_path)
    pic = doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
    s2.add(pic)
    pic.setPosition(Point(2000, 4000))
    pic.setSize(Size(9000, 6000))
    pic.setPropertyValue("Graphic", graphic)
    pic.Name = "SampleImage"
    pic.setPropertyValue("Title", "Sample Alt Title")
    pic.setPropertyValue("Description", "Sample Alt Desc")

    chart = doc.createInstance("com.sun.star.drawing.OLE2Shape")
    s2.add(chart)
    chart.setPosition(Point(13000, 4000))
    chart.setSize(Size(12000, 8000))
    chart.CLSID = _CHART_CLSID
    chart.Name = "SalesChart"
    chart_doc = chart.Model
    chart_doc.setDiagram(chart_doc.createInstance("com.sun.star.chart.BarDiagram"))
    chart_doc.HasMainTitle = True
    chart_doc.getTitle().String = "Quarterly Sales"
    cdata = chart_doc.getData()
    cdata.setRowDescriptions(("Q1", "Q2"))
    cdata.setColumnDescriptions(("Alpha", "Beta"))
    cdata.setData(((10.0, 20.0), (15.0, 25.0)))

    # Slide 3: hidden slide with connected shapes and a group.
    s3 = pages.insertNewByIndex(3)
    s3.MasterPage = master
    apply_slide_layout(s3, layout_id("blank"))
    s3.Name = "Diagram"
    s3.setPropertyValue("Visible", False)

    box_a = doc.createInstance("com.sun.star.drawing.RectangleShape")
    s3.add(box_a)
    box_a.setPosition(Point(2000, 3000))
    box_a.setSize(Size(5000, 3000))
    box_a.Name = "BoxA"
    box_a.setString("Start")
    box_a.setPropertyValue("FillColor", 0x336699)

    box_b = doc.createInstance("com.sun.star.drawing.RectangleShape")
    s3.add(box_b)
    box_b.setPosition(Point(12000, 3000))
    box_b.setSize(Size(5000, 3000))
    box_b.Name = "BoxB"
    box_b.setString("Finish")
    box_b.setPropertyValue("FillColor", 0x669933)

    conn = doc.createInstance("com.sun.star.drawing.ConnectorShape")
    s3.add(conn)
    conn.Name = "LinkAB"
    conn.setPropertyValue("StartShape", box_a)
    conn.setPropertyValue("EndShape", box_b)

    grp = doc.createInstance("com.sun.star.drawing.GroupShape")
    s3.add(grp)
    grp.Name = "BadgeGroup"
    g1 = doc.createInstance("com.sun.star.drawing.EllipseShape")
    grp.add(g1)
    g1.setPosition(Point(3000, 9000))
    g1.setSize(Size(3000, 2000))
    g1.Name = "BadgeCircle"
    g1.setString("G1")
    g2 = doc.createInstance("com.sun.star.drawing.RectangleShape")
    grp.add(g2)
    g2.setPosition(Point(7000, 9000))
    g2.setSize(Size(3000, 2000))
    g2.Name = "BadgeRect"
    g2.setString("G2")

    doc.getCurrentController().setCurrentPage(s0)
    doc.getUndoManager().clear()


def build_basic_draw(doc: Any) -> None:
    """Populate a small two-page Draw document covering shapes, connectors, groups, comments, and tables."""
    pages = doc.getDrawPages()
    p0 = _wipe_draw_doc(doc)
    master = p0.MasterPage
    p0.Name = "Canvas"

    box_a = doc.createInstance("com.sun.star.drawing.RectangleShape")
    p0.add(box_a)
    box_a.setPosition(Point(2000, 3000))
    box_a.setSize(Size(5000, 3000))
    box_a.Name = "DrawBoxA"
    box_a.setString("Alpha")
    box_a.setPropertyValue("FillColor", 0x336699)

    box_b = doc.createInstance("com.sun.star.drawing.RectangleShape")
    p0.add(box_b)
    box_b.setPosition(Point(11000, 3000))
    box_b.setSize(Size(5000, 3000))
    box_b.Name = "DrawBoxB"
    box_b.setString("Beta")
    box_b.setPropertyValue("FillColor", 0x669933)

    conn = doc.createInstance("com.sun.star.drawing.ConnectorShape")
    p0.add(conn)
    conn.Name = "DrawLink"
    conn.setPropertyValue("StartShape", box_a)
    conn.setPropertyValue("EndShape", box_b)

    grp = doc.createInstance("com.sun.star.drawing.GroupShape")
    p0.add(grp)
    grp.Name = "DrawGroup"
    g1 = doc.createInstance("com.sun.star.drawing.EllipseShape")
    grp.add(g1)
    g1.setPosition(Point(2500, 9000))
    g1.setSize(Size(3000, 2000))
    g1.Name = "DrawDot"
    g1.setString("D1")
    g2 = doc.createInstance("com.sun.star.drawing.RectangleShape")
    grp.add(g2)
    g2.setPosition(Point(6500, 9000))
    g2.setSize(Size(3000, 2000))
    g2.Name = "DrawTag"
    g2.setString("D2")

    ann = p0.createAndInsertAnnotation()
    ann.Author = "Alice"
    ann.TextRange.setString("Check diagram alignment")

    p1 = pages.insertNewByIndex(1)
    p1.MasterPage = master
    p1.Name = "Grid"
    tbl = doc.createInstance("com.sun.star.drawing.TableShape")
    p1.add(tbl)
    tbl.Name = "DrawTable"
    model = tbl.Model
    model.getRows().insertByIndex(1, 2)
    model.getColumns().insertByIndex(1, 2)
    tbl.setPosition(Point(2000, 3000))
    tbl.setSize(Size(15000, 9000))
    for r_idx, row in enumerate((("Item", "A", "B"), ("Row1", "1", "2"), ("Row2", "3", "4"))):
        for c_idx, val in enumerate(row):
            model.getCellByPosition(c_idx, r_idx).setString(val)

    doc.getCurrentController().setCurrentPage(p0)
    doc.getUndoManager().clear()


# --- Starter Impress and Draw actions ---------------------------------------


def _is_impress_snap(view: ImpressSnap) -> bool:
    return bool(view["slides"]) and view["slides"][0]["layout"] is not None


def _shape_plain_text(shape: dict[str, Any]) -> str:
    return "\n".join(p["text"] for p in shape.get("text", ()))


def _glued_shape_candidates(view: ImpressSnap) -> list[tuple[int, int, dict[str, Any]]]:
    """Return ``(slide_idx, snap_shape_idx, shape)`` for shapes that have a connector glued to them."""
    out: list[tuple[int, int, dict[str, Any]]] = []
    for s_idx, slide in enumerate(view["slides"]):
        glued: set[int] = set()
        for shp in slide["shapes"]:
            conn = shp.get("connector")
            if conn is None:
                continue
            for end in (conn["start"], conn["end"]):
                if end is not None and len(end) == 1:
                    glued.add(end[0])
        for sh_idx in sorted(glued):
            if 0 <= sh_idx < len(slide["shapes"]):
                out.append((s_idx, sh_idx, slide["shapes"][sh_idx]))
    return out


def _editable_shape_candidates(view: ImpressSnap) -> list[tuple[int, int, dict[str, Any]]]:
    out: list[tuple[int, int, dict[str, Any]]] = []
    for s_idx, slide in enumerate(view["slides"]):
        for sh_idx, shp in enumerate(slide["shapes"]):
            if (
                shp["placeholder"] is None
                and shp["type"] not in ("GroupShape", "TableShape", "GraphicObjectShape", "OLE2Shape", "ConnectorShape")
                and "text" in shp
            ):
                out.append((s_idx, sh_idx, shp))
    return out


def _table_candidates(view: ImpressSnap, *, min_cols: int = 1) -> list[tuple[int, int, dict[str, Any]]]:
    out: list[tuple[int, int, dict[str, Any]]] = []
    for s_idx, slide in enumerate(view["slides"]):
        for sh_idx, shp in enumerate(slide["shapes"]):
            tbl = shp.get("table")
            if tbl is not None and shp["name"] and tbl["cols"] >= min_cols and tbl["rows"] >= 1:
                out.append((s_idx, sh_idx, shp))
    return out


def _make_slide_add_end(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    args: dict[str, Any] = {"layout": "text"} if _is_impress_snap(view) else {}
    target_idx = len(view["slides"])
    expected_layout = layout_id("text") if _is_impress_snap(view) else None

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        return (
            len(after["slides"]) == len(before["slides"]) + 1
            and after["slides"][target_idx]["layout"] == expected_layout
        )

    return Call(
        args=args,
        allowed=ImpressAllowed(deck_op="add", slide_index=target_idx, current_slide=True),
        landed=landed,
    )


def _make_slide_add_middle(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if len(view["slides"]) < 2:
        return None
    target_idx = 1
    args: dict[str, Any] = {"page": target_idx}
    if _is_impress_snap(view):
        args["layout"] = "title_only"
    expected_layout = layout_id("title_only") if _is_impress_snap(view) else None

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        return (
            len(after["slides"]) == len(before["slides"]) + 1
            and after["slides"][target_idx]["layout"] == expected_layout
        )

    return Call(
        args=args,
        allowed=ImpressAllowed(deck_op="add", slide_index=target_idx, current_slide=True),
        landed=landed,
    )


def _make_slide_duplicate(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    src_idx = 0
    copy_idx = src_idx + 1

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        return (
            len(after["slides"]) == len(before["slides"]) + 1
            and _shape_texts(after["slides"][copy_idx]) == _shape_texts(before["slides"][src_idx])
        )

    return Call(
        args={"page": src_idx},
        allowed=ImpressAllowed(deck_op="add", slide_index=copy_idx, current_slide=True),
        landed=landed,
    )


def _make_slide_rename(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    new_name = f"RenamedSlide{rng.randrange(100, 999)}"
    return Call(
        args={"page": target_idx, "name": new_name},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"name"})),
        landed=lambda _b, after: after["slides"][target_idx]["name"] == new_name,
    )


def _make_slide_delete(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if len(view["slides"]) < 2:
        return None
    target_idx = len(view["slides"]) - 1
    return Call(
        args={"page": target_idx},
        allowed=ImpressAllowed(deck_op="remove", slide_index=target_idx, current_slide=True),
        landed=lambda before, after: len(after["slides"]) == len(before["slides"]) - 1,
    )


def _make_slide_move_later(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if len(view["slides"]) < 2:
        return None
    from_idx = 0
    to_idx = min(2, len(view["slides"]) - 1)

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        return _comparable_slide(after["slides"][to_idx]) == _comparable_slide(before["slides"][from_idx])

    return Call(
        args={"from_page": from_idx, "to_page": to_idx},
        allowed=ImpressAllowed(deck_op="move", slide_index=from_idx, move_to=to_idx, current_slide=True),
        landed=landed,
    )


def _make_slide_move_earlier(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if len(view["slides"]) < 2:
        return None
    from_idx = len(view["slides"]) - 1
    to_idx = 0 if len(view["slides"]) == 2 else 1

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        return _comparable_slide(after["slides"][to_idx]) == _comparable_slide(before["slides"][from_idx])

    return Call(
        args={"from_page": from_idx, "to_page": to_idx},
        allowed=ImpressAllowed(deck_op="move", slide_index=from_idx, move_to=to_idx, current_slide=True),
        landed=landed,
    )


def _make_slide_set_layout(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not _is_impress_snap(view):
        return None
    # Prefer a slide that already holds filled placeholder text so we verify filled text stays.
    candidates = [
        idx
        for idx, slide in enumerate(view["slides"])
        if any(s["placeholder"] is not None and _shape_plain_text(s).strip() for s in slide["shapes"])
    ]
    if not candidates:
        return None
    target_idx = candidates[0]
    wanted_name = "two_column_text" if view["slides"][target_idx]["layout"] != layout_id("two_column_text") else "text"
    wanted_id = layout_id(wanted_name)
    filled_before = [
        _shape_plain_text(s).strip()
        for s in view["slides"][target_idx]["shapes"]
        if s["placeholder"] is not None and _shape_plain_text(s).strip()
    ]

    def landed(_before: ImpressSnap, after: ImpressSnap) -> bool:
        slide = after["slides"][target_idx]
        if slide["layout"] != wanted_id:
            return False
        texts_after = [_shape_plain_text(s).strip() for s in slide["shapes"] if s["placeholder"] is not None]
        return all(txt in texts_after for txt in filled_before)

    return Call(
        args={"page": target_idx, "layout": wanted_name},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"layout"}), shape_op="placeholders"),
        landed=landed,
    )


def _make_placeholder_action(role: str, kind_marker: str, prefix: str) -> Action[ImpressSnap, ImpressAllowed]:
    def make(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
        if not _is_impress_snap(view):
            return None
        for s_idx, slide in enumerate(view["slides"]):
            for sh_idx, shp in enumerate(slide["shapes"]):
                if shp["placeholder"] is not None and kind_marker in shp["placeholder"][0]:
                    new_text = f"{prefix} {rng.randrange(100, 999)}"

                    def landed(_before: ImpressSnap, after: ImpressSnap) -> bool:
                        got = after["slides"][s_idx]["shapes"][sh_idx]
                        return _shape_plain_text(got) == new_text and got["placeholder"] == (shp["placeholder"][0], False)

                    return Call(
                        args={"page": s_idx, "role": role, "text": new_text},
                        allowed=ImpressAllowed(
                            slide_index=s_idx,
                            shape_op="edit",
                            shape_index=sh_idx,
                            shape_fields=frozenset({"text", "placeholder"}),
                        ),
                        landed=landed,
                    )
        return None

    return Action(name=f"placeholder_set_{role}", tool="placeholder_set_text", area="placeholders", make=make)


def _make_slide_set_notes(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not _is_impress_snap(view):
        return None
    target_idx = 0
    new_notes = f"Speaker notes update {rng.randrange(100, 999)}."
    return Call(
        args={"page": target_idx, "text": new_notes},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"notes"})),
        landed=lambda _b, after: after["slides"][target_idx]["notes"] == new_notes,
    )


def _make_slide_set_transition(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not _is_impress_snap(view):
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    effect = "fade_from_left" if view["slides"][target_idx]["transition"]["Effect"] != "FADE_FROM_LEFT" else "dissolve"
    return Call(
        args={"page": target_idx, "effect": effect},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"transition"})),
        landed=lambda _b, after: after["slides"][target_idx]["transition"]["Effect"] == effect.upper(),
    )


def _make_slide_set_footer(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not _is_impress_snap(view):
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    new_footer = f"Footer {rng.randrange(100, 999)}"
    return Call(
        args={"page": target_idx, "footer": new_footer, "footer_visible": True},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"header_footer"})),
        landed=lambda _b, after: (
            after["slides"][target_idx]["header_footer"]["FooterText"] == new_footer
            and after["slides"][target_idx]["header_footer"]["IsFooterVisible"] is True
        ),
    )


def _make_page_comment_add(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    text = f"Review comment {rng.randrange(100, 999)}"

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_comms = before["slides"][target_idx]["comments"]
        a_comms = after["slides"][target_idx]["comments"]
        return len(a_comms) == len(b_comms) + 1 and any(c[1] == text for c in a_comms)

    return Call(
        args={"page": target_idx, "text": text},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"comments"})),
        landed=landed,
    )


def _make_page_comment_delete(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    for s_idx, slide in enumerate(view["slides"]):
        if slide["comments"]:
            return Call(
                args={"page": s_idx, "index": 0},
                allowed=ImpressAllowed(slide_index=s_idx, slide_fields=frozenset({"comments"})),
                landed=lambda before, after: (
                    after["slides"][s_idx]["comments"] == before["slides"][s_idx]["comments"][1:]
                ),
            )
    return None


def _make_shape_create(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    target_idx = min(2, len(view["slides"]) - 1)
    x, y, width, height = 1500, 1500, 4000, 2500

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        a_shapes = after["slides"][target_idx]["shapes"]
        if len(a_shapes) != len(before["slides"][target_idx]["shapes"]) + 1:
            return False
        top = a_shapes[-1]
        return top["pos"] == (x, y) and top["size"] == (width, height)

    return Call(
        args={
            "action": "create",
            "page": target_idx,
            "shape_type": "rectangle",
            "x": x,
            "y": y,
            "width": width,
            "height": height,
        },
        allowed=ImpressAllowed(slide_index=target_idx, shape_op="add_top"),
        landed=landed,
    )


def _make_shape_move(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _glued_shape_candidates(view) or _editable_shape_candidates(view)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    new_x = shp["pos"][0] + 1000
    new_y = shp["pos"][1] + 500

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        if after["slides"][s_idx]["shapes"][sh_idx]["pos"] != (new_x, new_y):
            return False
        # Every connector glued to this shape must stay glued and adjust its geometry to follow.
        for c_idx, b_shp in enumerate(before["slides"][s_idx]["shapes"]):
            if "connector" not in b_shp:
                continue
            if (sh_idx,) in (b_shp["connector"]["start"], b_shp["connector"]["end"]):
                a_conn = after["slides"][s_idx]["shapes"][c_idx]
                if a_conn.get("connector") != b_shp["connector"]:
                    return False
                if a_conn["pos"] == b_shp["pos"] and a_conn["size"] == b_shp["size"]:
                    return False
        return True

    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "x": new_x, "y": new_y},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"pos"}),
            glued_connectors_follow=True,
        ),
        landed=landed,
    )


def _make_shape_fill(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _editable_shape_candidates(view)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "fill_color": "#CC3300"},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"fill"}),
        ),
        landed=lambda _b, after: (
            after["slides"][s_idx]["shapes"][sh_idx]["fill"] is not None
            and after["slides"][s_idx]["shapes"][sh_idx]["fill"].get("color") == 0xCC3300
        ),
    )


def _make_shape_rename(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _editable_shape_candidates(view)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    new_name = f"RenamedShape{rng.randrange(100, 999)}"
    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "name": new_name},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"name"}),
        ),
        landed=lambda _b, after: after["slides"][s_idx]["shapes"][sh_idx]["name"] == new_name,
    )


def _make_shape_text(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _editable_shape_candidates(view)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    new_text = f"Updated label {rng.randrange(100, 999)}"
    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "text": new_text},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"text"}),
        ),
        landed=lambda _b, after: _shape_plain_text(after["slides"][s_idx]["shapes"][sh_idx]) == new_text,
    )


def _make_shape_delete(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _editable_shape_candidates(view)
    if not candidates:
        return None
    # Pick the second editable shape when present so shapes stay both before and after the deleted slot.
    s_idx, sh_idx, shp = candidates[1] if len(candidates) > 1 else candidates[0]
    return Call(
        args={"page": s_idx, "index": shp["page_index"]},
        allowed=ImpressAllowed(slide_index=s_idx, shape_op="remove", shape_index=sh_idx),
        landed=lambda before, after: (
            len(after["slides"][s_idx]["shapes"]) == len(before["slides"][s_idx]["shapes"]) - 1
        ),
    )


def _make_table_insert(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    target_idx = min(2, len(view["slides"]) - 1)
    data = [["ColA", "ColB"], ["11", "22"]]

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        a_shapes = after["slides"][target_idx]["shapes"]
        if len(a_shapes) != len(before["slides"][target_idx]["shapes"]) + 1:
            return False
        tbl = a_shapes[-1].get("table")
        return tbl is not None and tbl["rows"] == 2 and tbl["cols"] == 2 and tbl["cells"] == data

    return Call(
        args={"page": target_idx, "rows": 2, "columns": 2, "data": data},
        allowed=ImpressAllowed(slide_index=target_idx, shape_op="add_top"),
        landed=landed,
    )


def _make_table_set_cell(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _table_candidates(view, min_cols=2)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    new_val = f"V{rng.randrange(10, 99)}"
    # Target cell B2 -> row 1, col 1.
    row_i, col_i = 1, 1
    if shp["table"]["rows"] <= row_i:
        row_i = 0
    cell_ref = f"B{row_i + 1}"
    return Call(
        args={"page": s_idx, "name": shp["name"], "cell": cell_ref, "text": new_val},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"size"}),
            table_cell=(row_i, col_i),
        ),
        landed=lambda _b, after: after["slides"][s_idx]["shapes"][sh_idx]["table"]["cells"][row_i][col_i] == new_val,
    )


def _make_table_insert_row(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _table_candidates(view)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    insert_at = 1

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_tbl = before["slides"][s_idx]["shapes"][sh_idx]["table"]
        a_tbl = after["slides"][s_idx]["shapes"][sh_idx]["table"]
        return (
            a_tbl["rows"] == b_tbl["rows"] + 1
            and a_tbl["cols"] == b_tbl["cols"]
            and a_tbl["cells"][:insert_at] == b_tbl["cells"][:insert_at]
            and a_tbl["cells"][insert_at + 1 :] == b_tbl["cells"][insert_at:]
        )

    return Call(
        args={"page": s_idx, "name": shp["name"], "action": "insert", "axis": "row", "index": insert_at},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"table", "size"}),
        ),
        landed=landed,
    )


def _make_table_delete_col(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = _table_candidates(view, min_cols=2)
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]
    del_col = shp["table"]["cols"] - 1

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_tbl = before["slides"][s_idx]["shapes"][sh_idx]["table"]
        a_tbl = after["slides"][s_idx]["shapes"][sh_idx]["table"]
        return a_tbl["rows"] == b_tbl["rows"] and a_tbl["cols"] == b_tbl["cols"] - 1

    return Call(
        args={"page": s_idx, "name": shp["name"], "action": "delete", "axis": "column", "index": del_col},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"table", "size"}),
        ),
        landed=landed,
    )


SLIDE_ADD_END = Action("slide_add_end", "slide_add", "slides", _make_slide_add_end)
SLIDE_ADD_MIDDLE = Action("slide_add_middle", "slide_add", "slides", _make_slide_add_middle)
SLIDE_DUPLICATE = Action("slide_duplicate", "slide_duplicate", "slides", _make_slide_duplicate)
SLIDE_RENAME = Action("slide_rename", "slide_rename", "slides", _make_slide_rename)
SLIDE_DELETE = Action("slide_delete", "slide_delete", "slides", _make_slide_delete)
SLIDE_MOVE_LATER = Action("slide_move_later", "slide_move", "slides", _make_slide_move_later)
SLIDE_MOVE_EARLIER = Action("slide_move_earlier", "slide_move", "slides", _make_slide_move_earlier)
SLIDE_SET_LAYOUT = Action("slide_set_layout", "slide_set_layout", "layout", _make_slide_set_layout)
PLACEHOLDER_SET_TITLE = _make_placeholder_action("title", "TitleTextShape", "Title")
PLACEHOLDER_SET_BODY = _make_placeholder_action("body", "OutlinerShape", "Body")
SLIDE_SET_NOTES = Action("slide_set_notes", "slide_set_notes", "notes", _make_slide_set_notes)
SLIDE_SET_TRANSITION = Action("slide_set_transition", "slide_set_transition", "transitions", _make_slide_set_transition)
SLIDE_SET_FOOTER = Action("slide_set_footer", "slide_set_header_footer", "headers_footers", _make_slide_set_footer)
PAGE_COMMENT_ADD = Action("page_comment_add", "page_comment_add", "comments", _make_page_comment_add)
PAGE_COMMENT_DELETE = Action("page_comment_delete", "page_comment_delete", "comments", _make_page_comment_delete)
SHAPE_CREATE = Action("shape_create", "shape_upsert", "shapes", _make_shape_create)
SHAPE_MOVE = Action("shape_move", "shape_upsert", "shapes", _make_shape_move)
SHAPE_FILL = Action("shape_fill", "shape_upsert", "shapes", _make_shape_fill)
SHAPE_RENAME = Action("shape_rename", "shape_upsert", "shapes", _make_shape_rename)
SHAPE_TEXT = Action("shape_text", "shape_upsert", "shapes", _make_shape_text)
SHAPE_DELETE = Action("shape_delete", "shape_delete", "shapes", _make_shape_delete)
TABLE_INSERT = Action("table_insert", "table_insert", "tables", _make_table_insert)
TABLE_SET_CELL = Action("table_set_cell", "table_set_cell", "tables", _make_table_set_cell)
TABLE_INSERT_ROW = Action("table_insert_row", "table_manage_structure", "tables", _make_table_insert_row)
TABLE_DELETE_COL = Action("table_delete_col", "table_manage_structure", "tables", _make_table_delete_col)

DRAW_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = (
    SLIDE_ADD_END,
    SLIDE_ADD_MIDDLE,
    SLIDE_DUPLICATE,
    SLIDE_RENAME,
    SLIDE_DELETE,
    SLIDE_MOVE_LATER,
    SLIDE_MOVE_EARLIER,
    PAGE_COMMENT_ADD,
    PAGE_COMMENT_DELETE,
    SHAPE_CREATE,
    SHAPE_MOVE,
    SHAPE_FILL,
    SHAPE_RENAME,
    SHAPE_TEXT,
    SHAPE_DELETE,
    TABLE_INSERT,
    TABLE_SET_CELL,
    TABLE_INSERT_ROW,
    TABLE_DELETE_COL,
)

IMPRESS_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = (
    SLIDE_ADD_END,
    SLIDE_ADD_MIDDLE,
    SLIDE_DUPLICATE,
    SLIDE_RENAME,
    SLIDE_DELETE,
    SLIDE_MOVE_LATER,
    SLIDE_MOVE_EARLIER,
    SLIDE_SET_LAYOUT,
    PLACEHOLDER_SET_TITLE,
    PLACEHOLDER_SET_BODY,
    SLIDE_SET_NOTES,
    SLIDE_SET_TRANSITION,
    SLIDE_SET_FOOTER,
    PAGE_COMMENT_ADD,
    PAGE_COMMENT_DELETE,
    SHAPE_CREATE,
    SHAPE_MOVE,
    SHAPE_FILL,
    SHAPE_RENAME,
    SHAPE_TEXT,
    SHAPE_DELETE,
    TABLE_INSERT,
    TABLE_SET_CELL,
    TABLE_INSERT_ROW,
    TABLE_DELETE_COL,
)
