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
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, TypeVar
from unittest.mock import patch

import uno
import unohelper
from com.sun.star.awt import Point, Size, XCallback
from com.sun.star.beans import UnknownPropertyException

from plugin.calc.charts import is_chart_clsid
from plugin.draw import comments as _draw_comments
from plugin.draw.bridge import DrawBridge, notes_text, set_notes_text
from plugin.draw.layouts import apply_slide_layout, layout_id
from plugin.framework.blocking_wait import automatic_gc_suspended
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import create_property_value, enum_has_more, uno_same
from plugin.tests.testing_utils import (
    _DRAW_FAMILY_PRE_CLOSE_SETTLE_S,
    TestingFactory,
    _exception_leaving_native_doc,
    _log_close_doc_failure,
    _release_undo_actions_before_close,
    close_draw_family_doc,
    settle_after_draw_family_close,
)
from tests.edit_checks.core import Action, App, Call
from tests.edit_checks.saved_files import check_saved_file, new_file_problems
from tests.writer.roundtrip import (
    ACCENT1_RGB,
    ACCENT2_RGB,
    THEME_ACCENT1,
    THEME_ACCENT2,
    complex_color_theme,
    differences as roundtrip_differences,
)

ImpressSnap = dict[str, Any]
ShapePath = tuple[int, ...]
_T = TypeVar("_T")

# True when these checks run inside soffice (inproc_worker), already on the VCL main thread.
_on_vcl_main = False


def set_on_vcl_main() -> None:
    """Make :func:`_run_on_vcl_main` call directly; posting to the current thread and waiting never returns."""
    global _on_vcl_main
    _on_vcl_main = True


class _VclCallback(unohelper.Base, XCallback):
    def __init__(self, fn: Callable[[], _T]) -> None:
        self._fn = fn
        self.done = threading.Event()
        self.result: Any = None
        self.exc: BaseException | None = None

    def notify(self, _data: Any) -> None:
        try:
            self.result = self._fn()
        except BaseException as exc:
            self.exc = exc
        finally:
            self.done.set()


def _run_on_vcl_main(ctx: Any, fn: Callable[[], _T]) -> _T:
    """Run *fn* on LibreOffice's VCL main thread (holding SolarMutex) via AsyncCallback.

    SdGenericDrawPage::createAndInsertAnnotation (sd/source/ui/unoidl/unopage.cxx:2530),
    SdGenericDrawPage::removeAnnotation (unopage.cxx:2540), and sd::Annotation setters
    (sd/source/core/annotations/Annotation.cxx:169-236) omit SolarMutexGuard while firing
    OnAnnotationInserted/Changed/Removed -> AnnotationManagerImpl::UpdateTags
    (sd/source/ui/annotations/annotationmanager.cxx:950-1036). Calling them directly from
    a URP worker thread races the VCL main thread's posted UpdateTagsHdl and corrupts the
    heap under repeated rebuilds.
    """
    if _on_vcl_main:
        return fn()
    cb = _VclCallback(fn)
    raw_ctx = unwrap_uno(ctx)
    poster = raw_ctx.getServiceManager().createInstanceWithContext("com.sun.star.awt.AsyncCallback", raw_ctx)
    poster.addCallback(cb, None)
    assert cb.done.wait(timeout=30.0), "AsyncCallback did not fire within 30s"
    if cb.exc is not None:
        raise cb.exc
    return cb.result


@contextmanager
def guard_page_comment_mutations(ctx: Any) -> Iterator[None]:
    """Run ``plugin.draw.comments._run_page_comment_mutation`` on LibreOffice's VCL main thread.

    When ``page_comment_add`` or ``page_comment_delete`` runs over URP from a native test,
    ``SdGenericDrawPage::createAndInsertAnnotation`` / ``removeAnnotation``
    (``sd/source/ui/unoidl/unopage.cxx:2530, 2540``) execute without ``SolarMutexGuard`` and race
    VCL's ``UpdateTagsHdl``, causing random hangs or aborts. Marshaling only the mutation helper
    keeps those comment UNO calls under SolarMutex without wrapping ``execute_tool`` (which
    deadlocks).
    """
    orig = _draw_comments._run_page_comment_mutation

    def _on_vcl(doc: Any, mutate: Callable[[], dict[str, Any] | None]) -> dict[str, Any] | None:
        return _run_on_vcl_main(ctx, lambda: orig(doc, mutate))

    with patch.object(_draw_comments, "_run_page_comment_mutation", _on_vcl):
        yield


@contextmanager
def guard_draw_page_exchange(ctx: Any) -> Iterator[None]:
    """Run ``DrawBridge.move_slide`` and ``DrawBridge.create_slide`` on LibreOffice's VCL main thread.

    Fallback page exchanges remove and recreate comments under ``UndoLock``
    (``_replace_annotations``, ``plugin/draw/bridge.py``), where
    ``SdGenericDrawPage::removeAnnotation`` and ``createAndInsertAnnotation``
    (``sd/source/ui/unoidl/unopage.cxx:2530, 2540``) omit ``SolarMutexGuard`` and race VCL's
    ``UpdateTagsHdl`` over URP. Use only on Draw documents or Impress tests that force the
    fallback; keep it off Impress native moves (``.uno:DiaMode``).
    """
    orig_move = DrawBridge.move_slide
    orig_create = DrawBridge.create_slide
    orig_insert = DrawBridge.insert_slide_with_undo

    def _move_on_vcl(self: DrawBridge, from_index: int, to_index: int) -> bool:
        return _run_on_vcl_main(ctx, lambda: orig_move(self, from_index, to_index))

    def _create_on_vcl(self: DrawBridge, index: int | None = None, switch: bool = True) -> tuple[Any, int]:
        return _run_on_vcl_main(ctx, lambda: orig_create(self, index, switch))

    def _insert_on_vcl(self: DrawBridge, index: int | None, layout: int | None) -> tuple[Any, int] | None:
        return _run_on_vcl_main(ctx, lambda: orig_insert(self, index, layout))

    with (
        patch.object(DrawBridge, "move_slide", _move_on_vcl),
        patch.object(DrawBridge, "create_slide", _create_on_vcl),
        patch.object(DrawBridge, "insert_slide_with_undo", _insert_on_vcl),
    ):
        yield


@contextmanager
def open_draw_doc(ctx: Any, doc_type: str) -> Iterator[Any]:
    """Open a Draw or Impress native doc, closing it on the VCL main thread on POSIX.

    Closing a Draw/Impress document from the URP bridge thread intermittently aborts LibreOffice
    (``SalAbort``, ``soffice_exit=134``); closing on the VCL main thread substantially reduces
    the abort rate (though an abort can still occur under very high host load). The exact cause
    is not known (``docs/archive/salabort-svxshape-close.md`` records a stack for the same
    symptom from an earlier case). The POSIX branch mirrors ``close_draw_family_doc`` except
    for the thread that calls ``close(True)``. On Windows, delegates to
    ``TestingFactory.native_doc`` to keep its leftover-Writer skip logic intact.
    """
    if sys.platform == "win32":
        with TestingFactory.native_doc(ctx, doc_type=doc_type) as doc:
            try:
                yield doc
            finally:
                release_held_shapes(doc)
        return

    doc = TestingFactory.create_native_doc(ctx, doc_type=doc_type, hidden=True)
    body_exc: BaseException | None = None
    try:
        yield doc
    except BaseException as exc:
        body_exc = _exception_leaving_native_doc(exc)
    finally:
        teardown_exc: BaseException | None = None
        release_held_shapes(doc)
        try:
            _release_undo_actions_before_close(doc)
            doc.setModified(False)
            gc.collect()
            with automatic_gc_suspended():
                time.sleep(_DRAW_FAMILY_PRE_CLOSE_SETTLE_S)
                _run_on_vcl_main(ctx, lambda closing=doc: closing.close(True))
        except Exception as exc:
            _log_close_doc_failure(exc)
            teardown_exc = _exception_leaving_native_doc(exc)
        finally:
            doc = None
            settle_after_draw_family_close()
    if body_exc is not None:
        raise body_exc
    if teardown_exc is not None:
        raise teardown_exc


def _add_comment(ctx: Any, page: Any, author: str, text: str) -> None:
    """Insert an annotation on *page* under SolarMutex."""

    def _insert() -> None:
        ann = page.createAndInsertAnnotation()
        ann.Author = author
        ann.TextRange.setString(text)

    _run_on_vcl_main(ctx, _insert)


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
    "FillComplexColor",
    "FillTransparence",
    "FillGradientName",
    "FillHatchName",
    "FillBitmapName",
    "LineStyle",
    "LineColor",
    "LineComplexColor",
    "LineWidth",
    "LineTransparence",
    "Title",
    "Description",
    "IsEmptyPresentationObject",
    "StartShape",
    "EndShape",
    "CLSID",
    "Visible",
)
_PARA_PROPS = ("ParaAdjust", "ParaLeftMargin", "NumberingLevel")
_RUN_PROPS = (
    "CharFontName",
    "CharHeight",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "CharColorTheme",
    "CharUnderline",
    "CharStrikeout",
)
_NON_TEXT_TYPES = frozenset({"GroupShape", "TableShape", "GraphicObjectShape", "OLE2Shape", "ChartShape"})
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
        # Drain batched ~SvxShape releases on URP TID releasehack (binaryurp/source/bridge.cxx)
        # before clearing undo, removing slides, or close(True) frees the underlying SdrObjects.
        time.sleep(0.15)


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
    *,
    color_theme: int = -1,
) -> dict[str, Any] | None:
    if style is None:
        return None
    if style == "NONE":
        return {"style": "NONE"}
    out: dict[str, Any] = {"style": style, "transparency": transparence}
    if style == "SOLID":
        out["color"] = color
        out["theme"] = color_theme
    elif style == "GRADIENT":
        out["gradient"] = gradient
    elif style == "HATCH":
        out["hatch"] = hatch
    elif style == "BITMAP":
        out["bitmap"] = bitmap
    return out


def _norm_outline(
    style: Any,
    color: Any,
    width: Any,
    transparence: Any,
    *,
    color_theme: int = -1,
) -> dict[str, Any] | None:
    if style is None:
        return None
    if style == "NONE":
        return {"style": "NONE"}
    return {
        "style": style,
        "color": color,
        "theme": color_theme,
        "width": width,
        "transparency": transparence,
    }


def _read_background(bg: Any) -> dict[str, Any] | None:
    if bg is None:
        return None
    vals = [_get_prop(bg, name) for name in _BG_FILL_PROPS]
    # FillComplexColor is part of FILL_PROPERTIES (include/svx/unoshprp.hxx:306) on both slide
    # backgrounds (sd/source/ui/unoidl/unopback.cxx:41) and masters (sd/source/core/stlsheet.cxx:102).
    bg_theme = complex_color_theme(bg.getPropertyValue("FillComplexColor"))
    return _norm_fill(*vals, color_theme=bg_theme)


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


def read_chart(chart_doc: Any) -> dict[str, Any] | None:
    """Plain data of a chart document: diagram type, titles and data."""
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


def read_picture(shape: Any) -> dict[str, Any] | None:
    """Pixel size and pixel hash of the picture in *shape*, or None without one."""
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
    snap_idx = 0
    for raw_idx, shape in enumerate(raw_shapes):
        full_type = str(shape.getShapeType() or "")
        if full_type == "com.sun.star.drawing.AnnotationShape":
            # SdPage::removeAnnotationNoNotify (sd/source/core/sdpage2.cxx:601-609) frees the
            # AnnotationShape's SdrObject directly, so never pin AnnotationShape proxies across edits.
            continue
        held.append(shape)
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
        color_theme=complex_color_theme(prop_map["FillComplexColor"]),
    )
    outline = _norm_outline(
        _plain(prop_map["LineStyle"]),
        _plain(prop_map["LineColor"]),
        _plain(prop_map["LineWidth"]),
        _plain(prop_map["LineTransparence"]),
        color_theme=complex_color_theme(prop_map["LineComplexColor"]),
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
    # The .pptx exporter picks automatic text's color from FillColor under every fill style but NONE.
    if fill is not None and fill["style"] != "NONE":
        entry["dark_fill"] = _is_dark_color(_plain(prop_map["FillColor"]))

    if short_type == "GroupShape":
        entry["children"] = [_build_shape_dict(child, flat_shapes, is_master=is_master) for child in child_nodes]
    elif short_type == "TableShape":
        entry["table"] = _read_table(shape)
    elif short_type == "GraphicObjectShape":
        entry["picture"] = read_picture(shape)
    elif is_chart_clsid(prop_map["CLSID"]):
        entry["chart"] = read_chart(shape.Model)
    else:
        if short_type == "ConnectorShape":
            entry["connector"] = {
                "start": _find_shape_path(prop_map["StartShape"], flat_shapes),
                "end": _find_shape_path(prop_map["EndShape"], flat_shapes),
            }
        skip_dynamic_master_text = is_master and short_type in _MASTER_DYNAMIC_PLACEHOLDERS
        if skip_dynamic_master_text:
            entry["visible"] = bool(_plain(prop_map["Visible"]))
            if short_type in ("FooterShape", "HeaderShape"):
                entry["text"] = str(shape.getString() or "").strip()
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
            # The property the .pptx exporter reads to pick a color for automatic text.
            "dark_background": bool(page.getPropertyValue("IsBackgroundDark")),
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

    if hold_proxies and any(slide["comments"] for slide in slides):
        # Drain async ~SvxShape / ~SdAnnotation releases on URP TID releasehack before a caller
        # runs um.undo() (SdPage::removeAnnotationNoNotify frees AnnotationShape's SdrObject directly).
        time.sleep(0.05)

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
    master_op: Literal["assign", "design", "edit_hf"] | None = None
    master_index: int | None = None
    master_name: str | None = None
    table_size_tol: int = 0


NO_CHANGE = ImpressAllowed()
# LibreOffice switches the active slide view to the undone slide during undo(),
# and table row-insert / column-delete undo rounds TableShape size by 1 unit (0.01 mm).
UNDO_VIEW_ONLY = ImpressAllowed(current_slide=True, table_size_tol=2)


def _strip_shape_index(shape: dict[str, Any]) -> dict[str, Any]:
    # ``dark_fill`` follows the fill; only ``_as_written_to_pptx`` reads it.
    out = {k: v for k, v in shape.items() if k not in ("page_index", "dark_fill")}
    if "children" in out:
        out["children"] = [_strip_shape_index(c) for c in out["children"]]
    return out


def _comparable_slide(slide: dict[str, Any]) -> dict[str, Any]:
    out = dict(slide)
    # Only the .pptx save comparison reads this; an edit that changes it also changes the background or master.
    out.pop("dark_background", None)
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


def _rewrite_connectors(
    shapes: Sequence[dict[str, Any]],
    index_map: dict[int, int],
) -> list[dict[str, Any]]:
    """Deep-copy *shapes* and rewrite connector top-level endpoints through *index_map* (recursing into groups)."""

    def _map_path(path: ShapePath | None) -> ShapePath | None:
        if path is None:
            return None
        new_head = index_map.get(path[0])
        return None if new_head is None else (new_head, *path[1:])

    def _walk(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for shp in items:
            cloned = copy.deepcopy(shp)
            if "connector" in cloned:
                cloned["connector"] = {
                    "start": _map_path(cloned["connector"]["start"]),
                    "end": _map_path(cloned["connector"]["end"]),
                }
            if "children" in cloned:
                cloned["children"] = _walk(cloned["children"])
            out.append(cloned)
        return out

    return _walk(shapes)


def _shape_diff_with_fields(
    before_s: dict[str, Any],
    after_s: dict[str, Any],
    allowed_fields: frozenset[str],
    table_cell: tuple[int, int] | None,
    label: str,
) -> list[str]:
    if "fill" in allowed_fields:
        allowed_fields = allowed_fields | {"dark_fill"}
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


def _align_table_sizes(
    b_shapes: list[dict[str, Any]],
    a_shapes: list[dict[str, Any]],
    tol: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Treat ``TableShape`` size pairs within *tol* (1/100 mm) as equal while keeping all other fields strict."""
    out_a: list[dict[str, Any]] = []
    for bs, as_ in zip(b_shapes, a_shapes):
        if (
            bs.get("type") == "TableShape"
            and as_.get("type") == "TableShape"
            and _coords_close(bs.get("size"), as_.get("size"), tol=tol)
        ):
            out_a.append({**as_, "size": bs["size"]})
        else:
            out_a.append(as_)
    return b_shapes, out_a


def _diff_slide_shapes(
    b_shapes: list[dict[str, Any]],
    a_shapes: list[dict[str, Any]],
    rule: ImpressAllowed,
    slide_label: str,
) -> list[str]:
    if rule.shape_op is None:
        if rule.table_size_tol > 0 and len(b_shapes) == len(a_shapes):
            b_shapes, a_shapes = _align_table_sizes(b_shapes, a_shapes, rule.table_size_tol)
        if rule.master_op in ("design", "assign") and len(b_shapes) == len(a_shapes):
            diffs: list[str] = []
            for idx, (bs, as_) in enumerate(zip(b_shapes, a_shapes)):
                label = f"{slide_label}.shapes[{idx}]"
                if bs.get("placeholder") is not None:
                    # Changing a slide's master repositions master-dependent placeholders to the new master's layout.
                    diffs.extend(_shape_diff_with_fields(bs, as_, frozenset({"pos", "size"}), None, label))
                elif bs != as_:
                    diffs.extend(roundtrip_differences({label: bs}, {label: as_}))
            return diffs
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
        kept_indices = [idx for idx in range(len(b_shapes)) if idx != rule.shape_index]
        index_map = {old: new for new, old in enumerate(kept_indices)}
        expected = _rewrite_connectors([b_shapes[idx] for idx in kept_indices], index_map)
        return roundtrip_differences({f"{slide_label}.shapes": expected}, {f"{slide_label}.shapes": a_shapes})

    if rule.shape_op == "placeholders":
        b_indexed = [(idx, s) for idx, s in enumerate(b_shapes) if s.get("placeholder") is None]
        a_indexed = [(idx, s) for idx, s in enumerate(a_shapes) if s.get("placeholder") is None]
        b_non_ph = [s for _idx, s in b_indexed]
        a_non_ph = [s for _idx, s in a_indexed]
        if len(b_indexed) == len(a_indexed):
            index_map = {b_idx: a_idx for (b_idx, _bs), (a_idx, _as) in zip(b_indexed, a_indexed)}
            b_non_ph = _rewrite_connectors(b_non_ph, index_map)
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

    if rule.master_op == "design":
        skip = (rule.master_name or "").lower()
        # Only the applied design's own master may appear, change, or be replaced.
        b_masters, a_masters = (
            [m for m in _comparable_masters(snap["masters"], include_used_by=False) if m["name"].lower() != skip]
            for snap in (before, after)
        )
        if b_masters != a_masters:
            diffs.extend(roundtrip_differences({"masters": b_masters}, {"masters": a_masters}))
    elif rule.master_op == "edit_hf":
        b_masters = _comparable_masters(before["masters"], include_used_by=True)
        a_masters = _comparable_masters(after["masters"], include_used_by=True)
        if rule.master_index is not None and 0 <= rule.master_index < len(b_masters) and len(b_masters) == len(a_masters):
            for m_pair in (b_masters[rule.master_index], a_masters[rule.master_index]):
                m_pair["shapes"] = [
                    {k: v for k, v in shp.items() if k not in ("visible", "text")}
                    if shp["type"] == "FooterShape"
                    else shp
                    for shp in m_pair["shapes"]
                ]
        if b_masters != a_masters:
            diffs.extend(roundtrip_differences({"masters": b_masters}, {"masters": a_masters}))
    else:
        include_used_by = rule.deck_op is None and rule.master_op != "assign"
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
        if rule.master_op == "design":
            slide_fields = rule.slide_fields | frozenset({"master"})
            b_rest = {k: v for k, v in bs.items() if k != "shapes" and k not in slide_fields}
            a_rest = {k: v for k, v in as_.items() if k != "shapes" and k not in slide_fields}
            if b_rest != a_rest:
                diffs.extend(roundtrip_differences({label: b_rest}, {label: a_rest}))
            diffs.extend(_diff_slide_shapes(bs["shapes"], as_["shapes"], rule, label))
            continue
        if idx != rule.slide_index:
            if bs != as_:
                if rule.table_size_tol > 0:
                    b_rest = {k: v for k, v in bs.items() if k != "shapes"}
                    a_rest = {k: v for k, v in as_.items() if k != "shapes"}
                    if b_rest != a_rest:
                        diffs.extend(roundtrip_differences({label: b_rest}, {label: a_rest}))
                    diffs.extend(_diff_slide_shapes(bs["shapes"], as_["shapes"], rule, label))
                else:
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
            snap = impress_snapshot(reloaded, hold_proxies=False)
            if suffix == ".pptx":
                # LibreOffice reloads a titled .pptx slide with its title as name and synthesizes per-layout masters.
                snap["masters"] = []
                snap["slides"] = [
                    {k: v for k, v in slide.items() if k not in ("name", "master")}
                    for slide in snap["slides"]
                ]
                snap["file_problems"] = check_saved_file(path)
            out[suffix] = snap
        finally:
            if reloaded is not None:
                # Close and settle after each reload to prevent ~SvxShape / SfxItemPool teardown aborts (soffice_exit=134).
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


def impress_odp_save_snapshots(ctx: Any, doc: Any) -> dict[str, ImpressSnap]:
    """Save *doc* as ``.odp`` only, reopen hidden, and snapshot it."""
    return _save_and_snapshot_formats(ctx, doc, ((".odp", "impress8"),))


def draw_save_snapshots(ctx: Any, doc: Any) -> dict[str, ImpressSnap]:
    """Save a Draw document as ``.odg``, reopen hidden, and snapshot it."""
    return _save_and_snapshot_formats(ctx, doc, ((".odg", "draw8"),))


_MISSING = object()
_SPEED_TO_DURATION: dict[str, float] = {"SLOW": 3.0, "MEDIUM": 2.0, "FAST": 1.0}
_PPTX_STANDARD_TRANSITION_DURATIONS: frozenset[float] = frozenset({0.5, 0.75, 1.0})
# ODP skips AUTOLAYOUT_ORG (5) (xmloff/source/draw/sdxmlexp.cxx:220); PPTX maps both
# AUTOLAYOUT_ORG (5) and AUTOLAYOUT_TITLE_6CONTENT (34) to blank (20)
# (sd/source/filter/eppt/pptx-epptooxml.cxx:252,281).
_ODP_BLANK_LAYOUTS: frozenset[int] = frozenset({5})
_PPTX_BLANK_LAYOUTS: frozenset[int] = frozenset({5, 34})


def _normalize_saved_slide(
    oa: dict[str, Any],
    sb: Any,
    sa: dict[str, Any],
    *,
    is_pptx: bool,
) -> dict[str, Any]:
    """Return a copy of *sa* with narrow format-limit normalizations applied against *oa*/*sb*."""
    out = dict(sa)
    blank_layouts = _PPTX_BLANK_LAYOUTS if is_pptx else _ODP_BLANK_LAYOUTS
    if out.get("layout") == 20 and oa.get("layout") in blank_layouts:
        out["layout"] = oa["layout"]

    oa_tr = oa.get("transition")
    sa_tr_raw = out.get("transition")
    if isinstance(oa_tr, dict) and isinstance(sa_tr_raw, dict):
        sa_tr = dict(sa_tr_raw)
        sb_tr = sb.get("transition") if isinstance(sb, dict) else None
        # Both ODP (xmloff/source/draw/sdpropls.cxx:1964) and PPTX (pptx-epptooxml.cxx:1235)
        # export auto-advance Duration only when Change == 1 (automatic advance).
        # An added slide has no saved copy from before the edit; an omitted Duration reloads as 1.
        omitted_duration = sb_tr.get("Duration") if isinstance(sb_tr, dict) else 1
        if oa_tr.get("Change") != 1 and sa_tr.get("Duration") == omitted_duration:
            sa_tr["Duration"] = oa_tr["Duration"]
        if oa_tr.get("Effect") == "NONE":
            if not is_pptx:
                # ODP omits smil:dur when TransitionType == 0 (xmloff/source/draw/animationexport.cxx:579)
                # and reloads TransitionDuration from the coarse Speed bucket.
                if (
                    sa_tr.get("Speed") == oa_tr.get("Speed")
                    and sa_tr.get("TransitionDuration") == _SPEED_TO_DURATION.get(str(sa_tr.get("Speed")))
                ):
                    sa_tr["TransitionDuration"] = oa_tr["TransitionDuration"]
            elif (
                isinstance(sb_tr, dict)
                and oa_tr.get("TransitionDuration") in _PPTX_STANDARD_TRANSITION_DURATIONS
                and sa_tr.get("Speed") == sb_tr.get("Speed")
                and sa_tr.get("TransitionDuration") == sb_tr.get("TransitionDuration")
            ):
                # PPTX omits <p:transition> when Effect == NONE and duration is a standard MS value
                # (sd/source/filter/eppt/pptx-epptooxml.cxx:1201-1206,1228).
                sa_tr["Speed"] = oa_tr["Speed"]
                sa_tr["TransitionDuration"] = oa_tr["TransitionDuration"]
        out["transition"] = sa_tr

    oa_hf = oa.get("header_footer")
    sa_hf_raw = out.get("header_footer")
    if is_pptx and isinstance(oa_hf, dict) and isinstance(sa_hf_raw, dict):
        sa_hf = dict(sa_hf_raw)
        # PPTX exports a fixed date as a plain text run in <p:ph type="dt"/> (pptx-epptooxml.cxx:2646-2658),
        # which LibreOffice reloads as a slide DateTimeShape rather than slide DateTimeText
        # (oox/source/ppt/pptshape.cxx:292-322). Lift that shape's text back so the date is still verified.
        if (
            oa_hf.get("IsDateTimeVisible") is True
            and oa_hf.get("IsDateTimeFixed") is True
            and oa_hf.get("DateTimeText")
            and sa_hf.get("DateTimeText") == ""
        ):
            oa_dt_count = sum(1 for shp in oa.get("shapes", ()) if shp.get("type") == "DateTimeShape")
            sa_shapes = list(out.get("shapes", ()))
            sa_dt_indices = [i for i, shp in enumerate(sa_shapes) if shp.get("type") == "DateTimeShape"]
            if len(sa_dt_indices) == oa_dt_count + 1:
                dt_idx = sa_dt_indices[-1]
                dt_text = shape_plain_text(sa_shapes[dt_idx]).strip()
                if dt_text:
                    sa_hf["DateTimeText"] = dt_text
                    sa_hf["IsDateTimeVisible"] = True
                    out["shapes"] = [s for i, s in enumerate(sa_shapes) if i != dt_idx]
        # PPTX export omits the footer placeholder when hidden (sd/source/filter/eppt/pptx-epptooxml.cxx,
        # PowerPointExport::WritePlaceholderReferenceShapes), so reloaded FooterText is empty while hidden.
        if (
            oa_hf.get("IsFooterVisible") is False
            and sa_hf.get("IsFooterVisible") is False
            and sa_hf.get("FooterText") == ""
        ):
            sa_hf["FooterText"] = oa_hf["FooterText"]
        out["header_footer"] = sa_hf

    return out


def _coords_close(a: Any, b: Any, tol: int = _SAVE_POS_TOLERANCE) -> bool:
    return (
        isinstance(a, tuple)
        and isinstance(b, tuple)
        and len(a) == 2
        and len(b) == 2
        and all(isinstance(x, int) and isinstance(y, int) and abs(x - y) <= tol for x, y in zip(a, b))
    )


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


def _comments_text_delta_matches(ob: Any, oa: Any, sb: Any, sa: Any) -> bool:
    if not all(isinstance(v, list) for v in (ob, oa, sb, sa)):
        return False
    o_add = Counter(t for _a, t in (Counter(oa) - Counter(ob)).elements())
    o_rem = Counter(t for _a, t in (Counter(ob) - Counter(oa)).elements())
    s_add = Counter(t for _a, t in (Counter(sa) - Counter(sb)).elements())
    s_rem = Counter(t for _a, t in (Counter(sb) - Counter(sa)).elements())
    return (o_add, o_rem) == (s_add, s_rem)


def _fmt_save_val(val: Any) -> str:
    return "-" if val is _MISSING else str(val)[:60]


def _save_rule(
    ob: Any,
    oa: Any,
    sb: Any,
    sa: Any,
    label: str,
    out: list[str],
    *,
    is_odf: bool = False,
) -> None:
    """Verify *sa* equals *oa*, or *oa* is unchanged from *ob* and *sa* equals *sb* (recursing into dicts/lists)."""
    leaf = label.rsplit(".", 1)[-1]
    is_coord = leaf in ("pos", "size")

    def eq(x: Any, y: Any) -> bool:
        return _coords_close(x, y) if is_coord else x == y

    if eq(sa, oa) or (eq(ob, oa) and eq(sa, sb)):
        return
    # PPTX drops or rewrites empty comment authors; accept matching comment text deltas.
    if leaf == "comments" and _comments_text_delta_matches(ob, oa, sb, sa):
        return
    if isinstance(oa, dict) and isinstance(sa, dict):
        keys = sorted(set(oa) | set(sa))
        for key in keys:
            if key == "page_index":
                continue
            # XMLComplexColorExport::doExport (xmloff/source/text/XMLComplexColorExport.cxx:38-40)
            # skips ThemeColorType::Unknown, so .odp/.odg reload re-inherits the parent style's
            # fill/line theme even when an explicit RGB color saved faithfully (including on newly
            # added masters/shapes where sb is _MISSING, such as design_apply).
            if (
                is_odf
                and key == "theme"
                and oa.get("theme") == -1
                and (sb is _MISSING or (isinstance(sb, dict) and sa.get("theme") == sb.get("theme")))
                and "color" in oa
                and sa.get("color") == oa.get("color")
            ):
                continue
            # Keys deliberately stripped from saved snapshots (e.g. .pptx slide name/master) are absent from both sb and sa.
            if key not in sa and isinstance(sb, dict) and key not in sb:
                continue
            _save_rule(
                ob.get(key, _MISSING) if isinstance(ob, dict) else _MISSING,
                oa.get(key, _MISSING),
                sb.get(key, _MISSING) if isinstance(sb, dict) else _MISSING,
                sa.get(key, _MISSING),
                f"{label}.{key}",
                out,
                is_odf=is_odf,
            )
        return
    if (
        isinstance(oa, (list, tuple))
        and type(oa) is type(sa)
        and len(oa) == len(sa)
        and not is_coord
    ):
        for idx in range(len(oa)):
            _save_rule(
                ob[idx] if isinstance(ob, (list, tuple)) and len(ob) > idx else _MISSING,
                oa[idx],
                sb[idx] if isinstance(sb, (list, tuple)) and len(sb) > idx else _MISSING,
                sa[idx],
                f"{label}[{idx}]",
                out,
                is_odf=is_odf,
            )
        return
    out.append(
        f"{label}: open {_fmt_save_val(ob)}->{_fmt_save_val(oa)} "
        f"saved {_fmt_save_val(sb)}->{_fmt_save_val(sa)}"
    )


def _find_removed_shape_index(ob_shapes: list[dict[str, Any]], oa_shapes: list[dict[str, Any]]) -> int:
    for cand in range(len(ob_shapes)):
        kept = [i for i in range(len(ob_shapes)) if i != cand]
        imap = {old: new for new, old in enumerate(kept)}
        if _rewrite_connectors([ob_shapes[i] for i in kept], imap) == oa_shapes:
            return cand
    return next((i for i in range(len(oa_shapes)) if ob_shapes[i] != oa_shapes[i]), len(ob_shapes) - 1)


def _save_diff_slide(
    ob: Any,
    oa: dict[str, Any],
    sb: Any,
    sa: dict[str, Any],
    label: str,
    *,
    is_pptx: bool,
    out: list[str],
) -> None:
    sa = _normalize_saved_slide(oa, sb, sa, is_pptx=is_pptx)
    if ob is _MISSING:
        if is_pptx:
            # New placeholders in .pptx get synthetic names and defaults, so compare slide text instead of shapes.
            # header_footer is not compared: reloading turns off the visible flag of an empty footer or date.
            if Counter(_shape_texts(oa)) != Counter(_shape_texts(sa)):
                out.append(f"{label}: added slide texts open={_shape_texts(oa)!r} saved={_shape_texts(sa)!r}")
            for key in ("size", "layout", "visible", "background", "transition", "notes", "comments"):
                _save_rule(_MISSING, oa.get(key), _MISSING, sa.get(key), f"{label}.{key}", out)
            return
        _save_rule(_MISSING, oa, _MISSING, sa, label, out)
        return

    # Compare non-shape slide fields first.
    _save_rule(
        {k: v for k, v in ob.items() if k != "shapes"},
        {k: v for k, v in oa.items() if k != "shapes"},
        {k: v for k, v in sb.items() if k != "shapes"},
        {k: v for k, v in sa.items() if k != "shapes"},
        label,
        out,
    )

    ob_s, oa_s, sb_s, sa_s = ob["shapes"], oa["shapes"], sb["shapes"], sa["shapes"]
    if ob["layout"] != oa["layout"]:
        ob_np = [(i, s) for i, s in enumerate(ob_s) if s.get("placeholder") is None]
        oa_np = [(i, s) for i, s in enumerate(oa_s) if s.get("placeholder") is None]
        sb_np = [(i, s) for i, s in enumerate(sb_s) if s.get("placeholder") is None]
        sa_np = [(i, s) for i, s in enumerate(sa_s) if s.get("placeholder") is None]
        ob_list = [s for _i, s in ob_np]
        oa_list = [s for _i, s in oa_np]
        sb_list = [s for _i, s in sb_np]
        sa_list = [s for _i, s in sa_np]
        if len(ob_np) == len(oa_np):
            ob_list = _rewrite_connectors(ob_list, {bi: ai for (bi, _bs), (ai, _as) in zip(ob_np, oa_np)})
        if len(sb_np) == len(sa_np):
            sb_list = _rewrite_connectors(sb_list, {bi: ai for (bi, _bs), (ai, _as) in zip(sb_np, sa_np)})
        _save_rule(ob_list, oa_list, sb_list, sa_list, f"{label}.non_placeholders", out)
        # Keep placeholder text survival check after layout changes.
        oa_ph_texts = Counter(
            shape_plain_text(s).strip() for s in oa_s if s.get("placeholder") is not None and shape_plain_text(s).strip()
        )
        sa_ph_texts = Counter(
            shape_plain_text(s).strip() for s in sa_s if s.get("placeholder") is not None and shape_plain_text(s).strip()
        )
        missing = oa_ph_texts - sa_ph_texts
        if missing:
            out.append(f"{label}.placeholders: text missing in saved file: {dict(missing)!r}")
        return

    if len(oa_s) == len(ob_s) - 1:
        if len(sa_s) != len(sb_s) - 1:
            out.append(f"{label}.shapes: count delta open=-1 saved={len(sa_s) - len(sb_s)}")
            return
        rem = _find_removed_shape_index(ob_s, oa_s)
        kept = [i for i in range(len(ob_s)) if i != rem]
        imap = {old: new for new, old in enumerate(kept)}
        ob_aligned = _rewrite_connectors([ob_s[i] for i in kept], imap)
        sb_aligned = _rewrite_connectors([sb_s[i] for i in kept], imap) if rem < len(sb_s) else sb_s
        _save_rule(ob_aligned, oa_s, sb_aligned, sa_s, f"{label}.shapes", out, is_odf=not is_pptx)
        return

    if len(oa_s) == len(ob_s) + 1:
        if len(sa_s) != len(sb_s) + 1:
            out.append(f"{label}.shapes: count delta open=+1 saved={len(sa_s) - len(sb_s)}")
            return
        _save_rule(ob_s, oa_s[:-1], sb_s, sa_s[:-1], f"{label}.shapes", out, is_odf=not is_pptx)
        _save_rule(_MISSING, oa_s[-1], _MISSING, sa_s[-1], f"{label}.shapes[{len(oa_s) - 1}]", out, is_odf=not is_pptx)
        return

    _save_rule(ob_s, oa_s, sb_s, sa_s, f"{label}.shapes", out, is_odf=not is_pptx)


def _slide_content_tokens(slide: dict[str, Any]) -> Counter[Any]:
    """Identifying non-empty content items on *slide* for matching slides across adds, removes, and moves."""
    tokens: Counter[Any] = Counter()
    for text in _shape_texts(slide):
        tokens[("text", text)] += 1

    def _walk_shapes(shapes: Sequence[dict[str, Any]]) -> None:
        for shp in shapes:
            if shp.get("name"):
                tokens[("shape_name", shp["name"])] += 1
            pic = shp.get("picture")
            if isinstance(pic, dict) and pic.get("hash"):
                tokens[("picture", pic["hash"])] += 1
            chart = shp.get("chart")
            if isinstance(chart, dict):
                title = chart.get("titles", {}).get("main")
                if title:
                    tokens[("chart_title", title)] += 1
                if chart.get("data"):
                    tokens[("chart_data", chart["data"])] += 1
            if "children" in shp:
                _walk_shapes(shp["children"])

    _walk_shapes(slide["shapes"])
    if (slide.get("notes") or "").strip():
        tokens[("notes", slide["notes"].strip())] += 1
    for author, comment in slide.get("comments", ()):
        tokens[("comment", author, comment)] += 1
    footer = (slide.get("header_footer") or {}).get("FooterText") or ""
    if footer.strip():
        tokens[("footer", footer.strip())] += 1
    return tokens


def _slide_match_score(before_slide: dict[str, Any], after_slide: dict[str, Any]) -> int:
    """Positive score when *before_slide* and *after_slide* share identifying content or differ in one field."""
    overlap = sum((_slide_content_tokens(before_slide) & _slide_content_tokens(after_slide)).values())
    if overlap > 0:
        return overlap * 10
    if (
        before_slide.get("layout") == after_slide.get("layout")
        and before_slide.get("visible") == after_slide.get("visible")
        and before_slide.get("master") == after_slide.get("master")
        and sum(1 for key in set(before_slide) | set(after_slide) if before_slide.get(key) != after_slide.get(key)) <= 1
    ):
        return 1
    return 0


def _match_slides(
    before_slides: Sequence[dict[str, Any]],
    after_slides: Sequence[dict[str, Any]],
) -> list[int | None]:
    """Match each slide in *after_slides* to its index in *before_slides* (or ``None`` when added)."""
    matched: list[int | None] = [None] * len(after_slides)
    used_before: set[int] = set()

    # Pass 1: exact slide equality (preferring same index first).
    for j, a_slide in enumerate(after_slides):
        if j < len(before_slides) and j not in used_before and before_slides[j] == a_slide:
            matched[j] = j
            used_before.add(j)
    for j, a_slide in enumerate(after_slides):
        if matched[j] is not None:
            continue
        hit = next((i for i, b_slide in enumerate(before_slides) if i not in used_before and b_slide == a_slide), None)
        if hit is not None:
            matched[j] = hit
            used_before.add(hit)

    # Pass 2: non-empty slide name match (preferring same index first).
    for j, a_slide in enumerate(after_slides):
        if matched[j] is not None or not a_slide.get("name"):
            continue
        if j < len(before_slides) and j not in used_before and before_slides[j].get("name") == a_slide["name"]:
            matched[j] = j
            used_before.add(j)
    for j, a_slide in enumerate(after_slides):
        if matched[j] is not None or not a_slide.get("name"):
            continue
        hit = next(
            (i for i, b_slide in enumerate(before_slides) if i not in used_before and b_slide.get("name") == a_slide["name"]),
            None,
        )
        if hit is not None:
            matched[j] = hit
            used_before.add(hit)

    # Pass 3: content similarity for remaining slides (renamed or unnamed slides that were edited and shifted).
    rem_b = [i for i in range(len(before_slides)) if i not in used_before]
    rem_a = [j for j in range(len(after_slides)) if matched[j] is None]
    if rem_b and rem_a:
        scored: list[tuple[int, int, int, int, int]] = []
        for i in rem_b:
            for j in rem_a:
                score = _slide_match_score(before_slides[i], after_slides[j])
                if score > 0:
                    scored.append((score, int(i == j), -abs(i - j), -i, -j))
        scored.sort(reverse=True)
        for _score, _same, _dist, neg_i, neg_j in scored:
            i, j = -neg_i, -neg_j
            if i not in used_before and matched[j] is None:
                matched[j] = i
                used_before.add(i)

    return matched


def _is_dark_color(color: int) -> bool:
    """LibreOffice's ``Color::IsDark`` (tools/source/generic/color.cxx)."""
    if color == 0x729FCF:  # COL_DEFAULT_SHAPE_FILLING is judged by its plain luminance.
        return ((color & 0xFF) * 29 + ((color >> 8) & 0xFF) * 151 + ((color >> 16) & 0xFF) * 76) >> 8 <= 62

    def linear(channel: int) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear((color >> shift) & 0xFF) for shift in (16, 8, 0))
    # ``GetWCAGLuminance`` returns a byte, so the fraction is cut off.
    return int(255 * (0.2126 * red + 0.7152 * green + 0.0722 * blue)) <= 87


def _resolve_auto_text(value: Any, color: int) -> Any:
    """Copy *value* with every automatic (``-1``) ``CharColor`` run property replaced by *color*."""
    if isinstance(value, dict):
        return {key: _resolve_auto_text(item, color) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_auto_text(item, color) for item in value]
    if isinstance(value, tuple):
        if value == ("CharColor", -1):
            return ("CharColor", color)
        return tuple(_resolve_auto_text(item, color) for item in value)
    return value


def _as_written_to_pptx(slide: dict[str, Any]) -> dict[str, Any]:
    """*slide* with automatic text colors as the .pptx exporter writes them.

    PowerPoint has no automatic color, so the exporter writes white on a dark fill or page and
    black otherwise (``DrawingML::WriteRunProperties``, oox/source/export/drawingml.cxx).
    """

    def written(shape: dict[str, Any]) -> dict[str, Any]:
        color = 0xFFFFFF if shape.get("dark_fill", slide["dark_background"]) else 0
        # A group's children each have their own fill.
        return {
            key: [written(child) for child in value] if key == "children" else _resolve_auto_text(value, color)
            for key, value in shape.items()
        }

    return {**slide, "shapes": [written(shape) for shape in slide["shapes"]]}


def impress_save_differences(
    history: list[ImpressSnap],
    initial_saved: ImpressSnap,
    final_saved: ImpressSnap,
    _fmt: str = "",
) -> list[str]:
    """Compare the saved-file delta value-by-value against the open-document delta."""
    open_0 = history[0]
    open_final = history[-1]
    diffs: list[str] = []

    b_slides = [_comparable_slide(s) for s in open_0["slides"]]
    a_slides = [_comparable_slide(s) for s in open_final["slides"]]
    sb_slides = [_comparable_slide(s) for s in initial_saved["slides"]]
    sa_slides = [_comparable_slide(s) for s in final_saved["slides"]]

    b_masters = _comparable_masters(open_0["masters"], include_used_by=False)
    a_masters = _comparable_masters(open_final["masters"], include_used_by=False)
    sb_masters = _comparable_masters(initial_saved["masters"], include_used_by=False)
    sa_masters = _comparable_masters(final_saved["masters"], include_used_by=False)

    is_pptx = not sb_masters and not sa_masters and bool(sa_slides) and "name" not in sa_slides[0]
    if not is_pptx:
        _save_rule(b_masters, a_masters, sb_masters, sa_masters, "masters", diffs, is_odf=True)

    if len(sb_slides) != len(b_slides) or len(sa_slides) != len(a_slides):
        diffs.append(f"slide_count: open {len(b_slides)}->{len(a_slides)} saved {len(sb_slides)}->{len(sa_slides)}")
        return diffs

    # Track each final slide back to its original index across every step in history so adds,
    # removes, moves, and multi-slide chains align each slide against its own saved baseline.
    mapping: list[int | None] = list(range(len(b_slides)))
    prev_slides = b_slides
    for snap in history[1:]:
        curr_slides = [_comparable_slide(s) for s in snap["slides"]]
        step = _match_slides(prev_slides, curr_slides)
        mapping = [None if prev_idx is None else mapping[prev_idx] for prev_idx in step]
        prev_slides = curr_slides

    if is_pptx:
        b_slides = [_comparable_slide(_as_written_to_pptx(s)) for s in open_0["slides"]]
        a_slides = [_comparable_slide(_as_written_to_pptx(s)) for s in open_final["slides"]]
    aligned_ob: list[Any] = [_MISSING if orig_idx is None else b_slides[orig_idx] for orig_idx in mapping]
    aligned_sb: list[Any] = [_MISSING if orig_idx is None else sb_slides[orig_idx] for orig_idx in mapping]

    for idx, (ob, oa, sb, sa) in enumerate(zip(aligned_ob, a_slides, aligned_sb, sa_slides)):
        _save_diff_slide(ob, oa, sb, sa, f"slides[{idx}]", is_pptx=is_pptx, out=diffs)

    for prob in new_file_problems(initial_saved.get("file_problems", ()), final_saved.get("file_problems", ())):
        diffs.append(f"saved_file: {prob}")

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


def tiny_png_bytes(width: int = 12, height: int = 8) -> bytes:
    """Deterministic RGB PNG of the given pixel size."""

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


def _wipe_draw_doc(ctx: Any, doc: Any) -> Any:
    """Reset *doc* to a single empty page, clean stray non-placeholder shapes from masters, and release proxies."""
    release_held_shapes(doc)

    # Drop the view's selection before anything is removed. A selected comment marker stays on
    # the mark list until the event loop runs, which it does not between an in-soffice wipe and
    # rebuild; renaming a page then reads the freed shape (SdDrawPage::setName,
    # sd/source/ui/unoidl/unopage.cxx:2263 -> DrawViewShell::GetSidebarContextName,
    # sd/source/ui/view/drviewsa.cxx:805 -> SelectionAnalyzer::GetContextForSelection_SD,
    # svx/source/sidebar/SelectionAnalyzer.cxx:98) and LibreOffice segfaults.
    doc.getCurrentController().select(None)

    # Remove all annotations under SolarMutex before removing slides or shapes: removing an
    # AnnotationShape via page.remove leaves its SdAnnotation pointing at freed memory, and
    # removeAnnotation omits SolarMutexGuard (sd/source/ui/unoidl/unopage.cxx:2540).
    def _clear_annotations() -> None:
        all_pages = doc.getDrawPages()
        for p_idx in range(int(all_pages.getCount())):
            pg = all_pages.getByIndex(p_idx)
            aenum = pg.createAnnotationEnumeration()
            anns: list[Any] = []
            while enum_has_more(aenum):
                anns.append(aenum.nextElement())
            for ann in anns:
                pg.removeAnnotation(ann)

    _run_on_vcl_main(ctx, _clear_annotations)
    doc.getUndoManager().clear()
    pages = doc.getDrawPages()
    page0 = pages.getByIndex(0)
    # Show page0 before removing the other slides, so the view never points at a removed slide.
    # This alone does not prevent the close-time abort; see open_draw_doc.
    doc.getCurrentController().setCurrentPage(page0)
    while int(pages.getCount()) > 1:
        pages.remove(pages.getByIndex(int(pages.getCount()) - 1))
    while int(page0.getCount()) > 0:
        page0.remove(page0.getByIndex(int(page0.getCount()) - 1))
    masters = doc.getMasterPages()
    if int(masters.getCount()) > 0:
        page0.MasterPage = masters.getByIndex(0)
    while int(masters.getCount()) > 1:
        masters.remove(masters.getByIndex(int(masters.getCount()) - 1))
    for m_idx in range(int(masters.getCount())):
        master = masters.getByIndex(m_idx)
        for s_idx in range(int(master.getCount()) - 1, -1, -1):
            shp = master.getByIndex(s_idx)
            stype = str(shp.getShapeType() or "")
            if not stype.startswith("com.sun.star.presentation."):
                master.remove(shp)
            elif stype.rsplit(".", 1)[-1] in _MASTER_DYNAMIC_PLACEHOLDERS:
                shp.setPropertyValue("Visible", True)
                if stype.rsplit(".", 1)[-1] in ("FooterShape", "HeaderShape") and str(shp.getString() or "").strip():
                    shp.setString("")
    return page0


def _add_connected_boxes_and_group(
    doc: Any,
    page: Any,
    *,
    box_names: tuple[str, str],
    box_texts: tuple[str, str],
    conn_name: str,
    group_name: str,
    member_names: tuple[str, str],
    member_texts: tuple[str, str],
    box_b_x: int,
    group_x: tuple[int, int],
) -> None:
    """Populate *page* with two filled rectangles joined by a connector and a two-shape group."""
    box_a = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(box_a)
    box_a.setPosition(Point(2000, 3000))
    box_a.setSize(Size(5000, 3000))
    box_a.Name = box_names[0]
    box_a.setString(box_texts[0])
    # Give BoxA/DrawBoxA Accent 1 theme fill/line explicitly (LO < 26.8 default drawing style has
    # no theme fill/line; commit 6b3ba34d3ae7 added it in 26.8) and Accent 2 text.
    box_a.setPropertyValue("FillColor", ACCENT1_RGB)
    box_a.setPropertyValue("FillColorTheme", THEME_ACCENT1)
    box_a.setPropertyValue("LineColor", ACCENT1_RGB)
    box_a.setPropertyValue("LineComplexColor", box_a.getPropertyValue("FillComplexColor"))
    box_a.setPropertyValue("CharColor", ACCENT2_RGB)
    box_a.setPropertyValue("CharColorTheme", THEME_ACCENT2)

    box_b = doc.createInstance("com.sun.star.drawing.RectangleShape")
    page.add(box_b)
    box_b.setPosition(Point(box_b_x, 3000))
    box_b.setSize(Size(5000, 3000))
    box_b.Name = box_names[1]
    box_b.setString(box_texts[1])
    box_b.setPropertyValue("FillColor", 0x669933)

    conn = doc.createInstance("com.sun.star.drawing.ConnectorShape")
    page.add(conn)
    conn.Name = conn_name
    conn.setPropertyValue("StartShape", box_a)
    conn.setPropertyValue("EndShape", box_b)

    grp = doc.createInstance("com.sun.star.drawing.GroupShape")
    page.add(grp)
    grp.Name = group_name
    for svc, x_pos, name, text in (
        ("com.sun.star.drawing.EllipseShape", group_x[0], member_names[0], member_texts[0]),
        ("com.sun.star.drawing.RectangleShape", group_x[1], member_names[1], member_texts[1]),
    ):
        child = doc.createInstance(svc)
        grp.add(child)
        child.setPosition(Point(x_pos, 9000))
        child.setSize(Size(3000, 2000))
        child.Name = name
        child.setString(text)


def build_basic_impress(ctx: Any, doc: Any) -> None:
    """Populate *doc* with four slides on one master covering all basic Impress features.

    Slides: (0) title + bullets + footer/slide-number + transition + comment + notes,
    (1) title + 3x3 table with a merged cell + notes, (2) picture beside a column chart,
    (3) hidden slide with two rectangles, a glued connector, and a 2-shape group.
    """
    pages = doc.getDrawPages()
    s0 = _wipe_draw_doc(ctx, doc)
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
    _add_comment(ctx, s0, "Alice", "Verify Q3 numbers")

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
        os.write(fd, tiny_png_bytes(12, 8))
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
    _add_connected_boxes_and_group(
        doc,
        s3,
        box_names=("BoxA", "BoxB"),
        box_texts=("Start", "Finish"),
        conn_name="LinkAB",
        group_name="BadgeGroup",
        member_names=("BadgeCircle", "BadgeRect"),
        member_texts=("G1", "G2"),
        box_b_x=12000,
        group_x=(3000, 7000),
    )

    doc.getCurrentController().setCurrentPage(s0)
    doc.getUndoManager().clear()


def build_basic_draw(ctx: Any, doc: Any) -> None:
    """Populate a small two-page Draw document covering shapes, connectors, groups, comments, and tables."""
    pages = doc.getDrawPages()
    p0 = _wipe_draw_doc(ctx, doc)
    master = p0.MasterPage
    p0.Name = "Canvas"
    _add_connected_boxes_and_group(
        doc,
        p0,
        box_names=("DrawBoxA", "DrawBoxB"),
        box_texts=("Alpha", "Beta"),
        conn_name="DrawLink",
        group_name="DrawGroup",
        member_names=("DrawDot", "DrawTag"),
        member_texts=("D1", "D2"),
        box_b_x=11000,
        group_x=(2500, 6500),
    )

    _add_comment(ctx, p0, "Alice", "Check diagram alignment")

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


def is_impress_snap(view: ImpressSnap) -> bool:
    return bool(view["slides"]) and view["slides"][0]["layout"] is not None


def shape_plain_text(shape: dict[str, Any]) -> str:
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


def added_slide_landed(
    before: ImpressSnap,
    after: ImpressSnap,
    target_idx: int,
    expected_layout: int | None,
    expected_roles: tuple[str, ...] | None,
) -> bool:
    if len(after["slides"]) != len(before["slides"]) + 1:
        return False
    added = after["slides"][target_idx]
    expected_master = before["slides"][0]["master"] if target_idx == 0 else before["slides"][target_idx - 1]["master"]
    if (
        added["layout"] != expected_layout
        or added["visible"] not in (True, None)
        or added["master"] != expected_master
        or added["comments"]
        or (added["notes"] or "").strip()
    ):
        return False
    if expected_roles is not None:
        return [s["placeholder"] for s in added["shapes"]] == [(role, True) for role in expected_roles]
    if expected_layout == layout_id("blank"):
        return added["shapes"] == []
    return bool(added["shapes"]) and all(
        s["placeholder"] is not None and s["placeholder"][1] is True for s in added["shapes"]
    )


def _strip_shape_names(shapes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for shp in shapes:
        item = {k: v for k, v in shp.items() if k != "name"}
        if "children" in item:
            item["children"] = _strip_shape_names(item["children"])
        out.append(item)
    return out


def _make_slide_add_end(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    is_imp = is_impress_snap(view)
    args: dict[str, Any] = {"layout": "text"} if is_imp else {}
    target_idx = len(view["slides"])
    expected_layout = layout_id("text") if is_imp else None
    expected_roles = ("TitleTextShape", "OutlinerShape") if is_imp else ()

    return Call(
        args=args,
        allowed=ImpressAllowed(deck_op="add", slide_index=target_idx, current_slide=True),
        landed=lambda before, after: added_slide_landed(before, after, target_idx, expected_layout, expected_roles),
    )


def _make_slide_add_middle(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if len(view["slides"]) < 2:
        return None
    is_imp = is_impress_snap(view)
    target_idx = 1
    args: dict[str, Any] = {"page": target_idx}
    if is_imp:
        args["layout"] = "title_only"
    expected_layout = layout_id("title_only") if is_imp else None
    expected_roles = ("TitleTextShape",) if is_imp else ()

    return Call(
        args=args,
        allowed=ImpressAllowed(deck_op="add", slide_index=target_idx, current_slide=True),
        landed=lambda before, after: added_slide_landed(before, after, target_idx, expected_layout, expected_roles),
    )


def _make_slide_duplicate(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    src_idx = 0
    copy_idx = src_idx + 1

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        if len(after["slides"]) != len(before["slides"]) + 1:
            return False
        src = _comparable_slide(before["slides"][src_idx])
        dup = _comparable_slide(after["slides"][copy_idx])
        src.pop("name", None)
        dup.pop("name", None)
        if src["layout"] is None:
            # Draw appends positional suffixes to duplicated shape names (e.g. DrawBoxA -> DrawBoxA 1).
            src["shapes"] = _strip_shape_names(src["shapes"])
            dup["shapes"] = _strip_shape_names(dup["shapes"])
        return dup == src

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
    if not is_impress_snap(view):
        return None
    # Prefer a slide that already holds filled placeholder text so we verify filled text stays.
    candidates = [
        idx
        for idx, slide in enumerate(view["slides"])
        if any(s["placeholder"] is not None and shape_plain_text(s).strip() for s in slide["shapes"])
    ]
    if not candidates:
        return None
    target_idx = candidates[0]
    wanted_name = "two_column_text" if view["slides"][target_idx]["layout"] != layout_id("two_column_text") else "text"
    wanted_id = layout_id(wanted_name)
    filled_before = [
        shape_plain_text(s).strip()
        for s in view["slides"][target_idx]["shapes"]
        if s["placeholder"] is not None and shape_plain_text(s).strip()
    ]

    def landed(_before: ImpressSnap, after: ImpressSnap) -> bool:
        slide = after["slides"][target_idx]
        if slide["layout"] != wanted_id:
            return False
        texts_after = [shape_plain_text(s).strip() for s in slide["shapes"] if s["placeholder"] is not None]
        return all(txt in texts_after for txt in filled_before)

    return Call(
        args={"page": target_idx, "layout": wanted_name},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"layout"}), shape_op="placeholders"),
        landed=landed,
    )


def _make_placeholder_action(role: str, kind_marker: str, prefix: str) -> Action[ImpressSnap, ImpressAllowed]:
    def make(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
        if not is_impress_snap(view):
            return None
        for s_idx, slide in enumerate(view["slides"]):
            for sh_idx, shp in enumerate(slide["shapes"]):
                if shp["placeholder"] is not None and kind_marker in shp["placeholder"][0]:
                    new_text = f"{prefix} {rng.randrange(100, 999)}"

                    def landed(_before: ImpressSnap, after: ImpressSnap) -> bool:
                        got = after["slides"][s_idx]["shapes"][sh_idx]
                        return shape_plain_text(got) == new_text and got["placeholder"] == (shp["placeholder"][0], False)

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
    if not is_impress_snap(view):
        return None
    target_idx = 0
    new_notes = f"Speaker notes update {rng.randrange(100, 999)}."
    return Call(
        args={"page": target_idx, "text": new_notes},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"notes"})),
        landed=lambda _b, after: after["slides"][target_idx]["notes"] == new_notes,
    )


def _make_slide_set_transition(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    effect = "fade_from_left" if view["slides"][target_idx]["transition"]["Effect"] != "FADE_FROM_LEFT" else "dissolve"
    return Call(
        args={"page": target_idx, "effect": effect},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"transition"})),
        landed=lambda before, after: (
            after["slides"][target_idx]["transition"]
            == {**before["slides"][target_idx]["transition"], "Effect": effect.upper()}
        ),
    )


def _make_slide_set_footer(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    new_footer = f"Footer {rng.randrange(100, 999)}"
    return Call(
        args={"page": target_idx, "footer": new_footer, "footer_visible": True},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"header_footer"})),
        landed=lambda before, after: (
            after["slides"][target_idx]["header_footer"]
            == {
                **before["slides"][target_idx]["header_footer"],
                "FooterText": new_footer,
                "IsFooterVisible": True,
            }
        ),
    )


def _make_page_comment_add(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    # Prefer a slide that already holds a comment so landed verifies existing comments stay intact.
    target_idx = next(
        (idx for idx, slide in enumerate(view["slides"]) if slide["comments"]),
        min(1, len(view["slides"]) - 1),
    )
    text = f"Review comment {rng.randrange(100, 999)}"

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_comms = before["slides"][target_idx]["comments"]
        a_comms = after["slides"][target_idx]["comments"]
        if len(a_comms) != len(b_comms) + 1:
            return False
        b_count = Counter(b_comms)
        a_count = Counter(a_comms)
        if not (b_count <= a_count):
            return False
        added = list((a_count - b_count).elements())
        return len(added) == 1 and added[0][1] == text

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
        return top["type"] == "CustomShape" and top["pos"] == (x, y) and top["size"] == (width, height)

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

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_fill = before["slides"][s_idx]["shapes"][sh_idx]["fill"]
        a_fill = after["slides"][s_idx]["shapes"][sh_idx]["fill"]
        if b_fill is None or a_fill is None:
            return False
        expected = {**b_fill, "color": 0xCC3300}
        if "theme" in expected:
            expected["theme"] = -1
        return a_fill == expected

    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "fill_color": "#CC3300"},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"fill"}),
        ),
        landed=landed,
    )


def _make_shape_line(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = [
        cand
        for cand in _editable_shape_candidates(view)
        if isinstance(cand[2].get("outline"), dict) and cand[2]["outline"].get("style") != "NONE"
    ]
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_out = before["slides"][s_idx]["shapes"][sh_idx]["outline"]
        a_out = after["slides"][s_idx]["shapes"][sh_idx]["outline"]
        if b_out is None or a_out is None:
            return False
        expected = {**b_out, "color": 0xCC3300}
        if "theme" in expected:
            expected["theme"] = -1
        return a_out == expected

    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "line_color": "#CC3300"},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"outline"}),
        ),
        landed=landed,
    )


def _make_shape_text_color(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    candidates = [
        cand
        for cand in _editable_shape_candidates(view)
        if any(
            dict(run[1]).get("CharColorTheme", -1) >= 0
            for para in (cand[2].get("text") or ())
            for run in para["runs"]
        )
    ]
    if not candidates:
        return None
    s_idx, sh_idx, shp = candidates[0]

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_paras = before["slides"][s_idx]["shapes"][sh_idx].get("text") or []
        a_paras = after["slides"][s_idx]["shapes"][sh_idx].get("text") or []
        if len(a_paras) != len(b_paras) or not a_paras:
            return False
        for b_para, a_para in zip(b_paras, a_paras):
            if (a_para["text"], a_para["align"], a_para["left_margin"], a_para["numbering_level"]) != (
                b_para["text"],
                b_para["align"],
                b_para["left_margin"],
                b_para["numbering_level"],
            ):
                return False
            # Compare per character: neighbouring runs that differed only in color become one run.
            recolored = {"CharColor": 0xCC3300, "CharColorTheme": -1}
            expected = [
                (ch, tuple((k, recolored.get(k, v)) for k, v in look)) for txt, look in b_para["runs"] for ch in txt
            ]
            if [(ch, look) for txt, look in a_para["runs"] for ch in txt] != expected:
                return False
        return True

    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "text_color": "#CC3300"},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"text"}),
        ),
        landed=landed,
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

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        b_paras = before["slides"][s_idx]["shapes"][sh_idx].get("text") or []
        a_shp = after["slides"][s_idx]["shapes"][sh_idx]
        a_paras = a_shp.get("text") or []
        if shape_plain_text(a_shp) != new_text or len(a_paras) != 1:
            return False
        if b_paras:
            b0, a0 = b_paras[0], a_paras[0]
            if (a0["align"], a0["left_margin"], a0["numbering_level"]) != (
                b0["align"],
                b0["left_margin"],
                b0["numbering_level"],
            ):
                return False
            if b0["runs"] and (not a0["runs"] or a0["runs"][0][1] != b0["runs"][0][1]):
                return False
        return True

    return Call(
        args={"action": "edit", "page": s_idx, "index": shp["page_index"], "text": new_text},
        allowed=ImpressAllowed(
            slide_index=s_idx,
            shape_op="edit",
            shape_index=sh_idx,
            shape_fields=frozenset({"text"}),
        ),
        landed=landed,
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
            table_cell=(row_i, col_i),
        ),
        landed=lambda _b, after: after["slides"][s_idx]["shapes"][sh_idx]["table"]["cells"][row_i][col_i] == new_val,
    )


def _expected_merged_after_row_insert(
    merged: Sequence[tuple[int, int, int, int]],
    insert_at: int,
) -> list[tuple[int, int, int, int]]:
    out: list[tuple[int, int, int, int]] = []
    for r, c, rs, cs in merged:
        if r >= insert_at:
            out.append((r + 1, c, rs, cs))
        elif r < insert_at < r + rs:
            out.append((r, c, rs + 1, cs))
        else:
            out.append((r, c, rs, cs))
    return out


def _expected_merged_after_col_delete(
    merged: Sequence[tuple[int, int, int, int]],
    del_col: int,
) -> list[tuple[int, int, int, int]]:
    out: list[tuple[int, int, int, int]] = []
    for r, c, rs, cs in merged:
        if c + cs <= del_col:
            out.append((r, c, rs, cs))
        elif c > del_col:
            out.append((r, c - 1, rs, cs))
        else:
            new_cs = cs - 1
            if rs > 1 or new_cs > 1:
                out.append((r, c, rs, new_cs))
    return out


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
            and a_tbl["merged"] == _expected_merged_after_row_insert(b_tbl["merged"], insert_at)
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
        expected_cells = [row[:del_col] + row[del_col + 1 :] for row in b_tbl["cells"]]
        return (
            a_tbl["rows"] == b_tbl["rows"]
            and a_tbl["cols"] == b_tbl["cols"] - 1
            and a_tbl["cells"] == expected_cells
            and a_tbl["merged"] == _expected_merged_after_col_delete(b_tbl["merged"], del_col)
        )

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
SHAPE_LINE = Action("shape_line", "shape_upsert", "shapes", _make_shape_line)
SHAPE_TEXT_COLOR = Action("shape_text_color", "shape_upsert", "shapes", _make_shape_text_color)
SHAPE_RENAME = Action("shape_rename", "shape_upsert", "shapes", _make_shape_rename)
SHAPE_TEXT = Action("shape_text", "shape_upsert", "shapes", _make_shape_text)
SHAPE_DELETE = Action("shape_delete", "shape_delete", "shapes", _make_shape_delete)
TABLE_INSERT = Action("table_insert", "table_insert", "tables", _make_table_insert)
TABLE_SET_CELL = Action("table_set_cell", "table_set_cell", "tables", _make_table_set_cell)
TABLE_INSERT_ROW = Action("table_insert_row", "table_manage_structure", "tables", _make_table_insert_row)
TABLE_DELETE_COL = Action("table_delete_col", "table_manage_structure", "tables", _make_table_delete_col)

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
    SHAPE_LINE,
    SHAPE_TEXT_COLOR,
    SHAPE_RENAME,
    SHAPE_TEXT,
    SHAPE_DELETE,
    TABLE_INSERT,
    TABLE_SET_CELL,
    TABLE_INSERT_ROW,
    TABLE_DELETE_COL,
)

_IMPRESS_ONLY_ACTION_NAMES = frozenset({
    "slide_set_layout",
    "placeholder_set_title",
    "placeholder_set_body",
    "slide_set_notes",
    "slide_set_transition",
    "slide_set_footer",
})

DRAW_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = tuple(
    action for action in IMPRESS_ACTIONS if action.name not in _IMPRESS_ONLY_ACTION_NAMES
)


@contextmanager
def open_basic_impress(ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
    """Open an Impress deck under ``guard_page_comment_mutations``, build the basic deck, and yield ``(doc, reset)``."""
    with guard_page_comment_mutations(ctx), open_draw_doc(ctx, "impress") as doc:
        def _reset() -> None:
            build_basic_impress(ctx, doc)

        _reset()
        yield doc, _reset


@contextmanager
def open_basic_draw(ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
    """Open a Draw document under comment and page-exchange main-thread guards, build the basic doc, and yield ``(doc, reset)``."""
    with guard_page_comment_mutations(ctx), guard_draw_page_exchange(ctx), open_draw_doc(ctx, "draw") as doc:
        def _reset() -> None:
            build_basic_draw(ctx, doc)

        _reset()
        yield doc, _reset
