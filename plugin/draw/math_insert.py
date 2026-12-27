# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Insert LibreOffice Math (OLE) on Draw/Impress pages."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
import uno
from com.sun.star.awt import Point, Size

from plugin.doc.compound_undo import UndoLock, add_shape_insert_undo
from plugin.draw.base import DRAW_REQUIRED_PAGE_PROPERTY, ToolDrawMathBase
from plugin.draw.bridge import DrawBridge
from plugin.draw.tree import ensure_shape_name
from plugin.framework.errors import best_effort, is_disposal
from plugin.framework.i18n import _
from plugin.writer.math.math_mml_convert import MATH_CLSID, convert_latex_to_starmath, convert_mathml_to_starmath

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

_MIN_W_HMM, _MIN_H_HMM = 500, 400
_MAX_W_HMM, _MAX_H_HMM = 120_000, 80_000

_DISPLAY_BLOCK_RE = re.compile(
    r"\\(?:displaystyle|int|iint|iiint|oint)(?![A-Za-z])"
)


# com.sun.star.embed.EmbedMapUnits (offapi/.../embed/EmbedMapUnits.idl).
# StarMath stores its vis-area in twips (SmMapUnit). Shape units are 1/100 mm.
_MAP_ONE_100TH_MM = 0
_MAP_ONE_10TH_MM = 1
_MAP_ONE_MM = 2
_MAP_ONE_CM = 3
_MAP_ONE_100TH_INCH = 5
_MAP_POINT = 8
_MAP_TWIP = 9
# com.sun.star.embed.Aspects.MSOLE_CONTENT
_ASPECT_CONTENT = 1

_HMM_SCALE = {
    _MAP_ONE_100TH_MM: (1, 1),
    _MAP_ONE_10TH_MM: (10, 1),
    _MAP_ONE_MM: (100, 1),
    _MAP_ONE_CM: (1000, 1),
    _MAP_ONE_100TH_INCH: (254, 10),
    _MAP_POINT: (2540, 72),
    _MAP_TWIP: (2540, 1440),
}


def _content_size_hmm(sz: Any, map_unit: int = _MAP_ONE_100TH_MM) -> tuple[int, int] | None:
    if sz is None:
        return None
    w, h = int(sz.Width), int(sz.Height)
    if w <= 0 or h <= 0:
        return None
    spec = _HMM_SCALE.get(int(map_unit))
    if spec is None:
        return None
    num, den = spec
    return round(w * num / den), round(h * num / den)


def _read_shape_property(shape: Any, name: str) -> Any:
    # Property reads on a closed document raise disposal; re-raise instead of returning None.
    try:
        return getattr(shape, name)
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.debug("read shape property %s via getattr failed", name, exc_info=True)
    getter = getattr(shape, "getPropertyValue", None)
    if callable(getter):
        try:
            return getter(name)
        except Exception as exc:
            if is_disposal(exc):
                raise
            return None
    return None


def _try_ole_shape_content_size_hmm(shape: Any) -> tuple[int, int] | None:
    """Formula box in 1/100 mm, or None when UNO has no positive size.

    Reads ``VisibleArea`` (already 1/100 mm, ``svx/source/unodraw/unoshap4.cxx``,
    ``OWN_ATTR_OLE_VISAREA`` / ``Map100thMM``) or the ``EmbeddedObject`` property
    (``svx/source/unodraw/unoprov.cxx``, ``OWN_ATTR_OLE_EMBEDDED_OBJECT``); Draw
    ``OLE2Shape`` has no ``getEmbeddedObject()`` method (unlike Writer
    ``TextEmbeddedObject``). Setting ``Formula`` stores ``SmDocShell::GetSize()``
    as that vis-area (``SmModel::_setPropertyValues``).
    """
    wh = _content_size_hmm(_read_shape_property(shape, "VisibleArea"))
    if wh is not None:
        return wh
    try:
        emb = _read_shape_property(shape, "EmbeddedObject")
        if emb is None:
            return None
        if not hasattr(emb, "getVisualAreaSize"):
            emb = emb.queryInterface(uno.getTypeByName("com.sun.star.embed.XVisualObject"))
            if emb is None or not hasattr(emb, "getVisualAreaSize"):
                return None
        sz = emb.getVisualAreaSize(_ASPECT_CONTENT)
        map_unit = emb.getMapUnit(_ASPECT_CONTENT)
        return _content_size_hmm(sz, map_unit)
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.debug("math_insert: getVisualAreaSize path failed", exc_info=True)
    return None


def _heuristic_size_hmm(formula: str) -> tuple[int, int]:
    """Rough box from formula length when UNO sizing is unavailable."""
    n = max(8, len(formula.strip()))
    # ~550 hmm per 10 chars width, height grows slowly with line breaks
    lines = max(1, formula.count("newline") + formula.count("\n") + 1)
    return n * 55, 800 + lines * 450


class InsertMathDraw(ToolDrawMathBase):
    name: str | None = "math_insert"
    description: str = "Inserts an editable LibreOffice Math formula on a Draw or Impress page. Use formula_type 'latex' or 'mathml' with the corresponding formula string; position with page, x and y. Size is derived from the formula when possible."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "formula_type": {"type": "string", "enum": ["latex", "mathml"], "description": "Whether formula is LaTeX (converted via LO) or MathML."},
            "formula": {"type": "string", "description": "LaTeX or MathML formula text, per formula_type."},
            "page": DRAW_REQUIRED_PAGE_PROPERTY,
            "x": {"type": "integer", "description": "X position, 1/100 mm."},
            "y": {"type": "integer", "description": "Y position, 1/100 mm."},
        },
        "required": ["formula_type", "formula", "page", "x", "y"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        formula_type = kwargs["formula_type"]
        formula: str = kwargs["formula"].strip()
        if not formula:
            return self._tool_error("formula must be a non-empty string.")

        uno_ctx = ctx.ctx

        if formula_type == "latex":
            res = convert_latex_to_starmath(uno_ctx, formula, display_block=bool(_DISPLAY_BLOCK_RE.search(formula)))
        elif formula_type == "mathml":
            res = convert_mathml_to_starmath(uno_ctx, formula)
        else:
            return self._tool_error("formula_type must be 'latex' or 'mathml'.")

        if not res.ok:
            detail = (res.error_message or "").strip() or "unknown_error"
            return self._tool_error(f"Failed to convert math expression: {detail}", conversion_detail=detail)

        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs["page"], active_page_index=ctx.active_page_index)

        shape = None
        added = False
        with UndoLock(ctx.doc) as um:
            try:
                shape = ctx.doc.createInstance("com.sun.star.drawing.OLE2Shape")
                # Draw/Impress OLE: add to page first, then CLSID (see charts OLE path).
                page.add(shape)
                added = True
                shape.setPosition(Point(kwargs["x"], kwargs["y"]))
                shape.setSize(Size(_MIN_W_HMM, _MIN_H_HMM))
                shape.CLSID = MATH_CLSID

                model = shape.Model
                if model is None or not hasattr(model, "Formula"):
                    raise RuntimeError("Math OLE model is not available on this build.")
                model.Formula = res.starmath

                # A real formula can be narrower than the minimum box (a stacked fraction is about 499 x 2069 hmm), so keep the measured pair and clamp each side below.
                w, h = _try_ole_shape_content_size_hmm(shape) or _heuristic_size_hmm(res.starmath or formula)
                w = max(_MIN_W_HMM, min(_MAX_W_HMM, w))
                h = max(_MIN_H_HMM, min(_MAX_H_HMM, h))
                shape.setSize(Size(w, h))
                shape_name = ensure_shape_name(page, shape)
            except Exception as exc:
                # Remove the half-built shape before re-raising disposal: the page can outlive a disposed embedded object, and on a closed document page.remove fails inside best_effort.
                if added:
                    best_effort(lambda: page.remove(shape), "remove partial math shape")
                if is_disposal(exc):
                    raise
                return self._tool_error(f"Failed to insert math shape: {exc}")

        if um is not None:
            add_shape_insert_undo(um, _("WriterAgent: Insert formula"), shape)

        return {"status": "ok", "message": "Math formula inserted successfully", "index": page.getCount() - 1, "page": actual_idx, "name": shape_name}
