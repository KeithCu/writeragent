# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
"""Shape tools for Draw/Impress documents."""

from __future__ import annotations

from functools import partial
import contextlib
import fnmatch
import logging
import math
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

import uno
from com.sun.star.awt import Point, Size
from com.sun.star.beans import PropertyValue
from com.sun.star.drawing import EnhancedCustomShapeAdjustmentValue
from com.sun.star.text.TextContentAnchorType import AT_CHARACTER, AT_PAGE, AT_PARAGRAPH

from plugin.calc.base import ToolCalcShapeBase
from plugin.doc.compound_undo import (
    ControllerLock,
    MISSING_PROP,
    UndoLock,
    UndoStepOrRollback,
    WriterCompoundUndo,
    add_shape_insert_undo,
    add_undo_action,
    edit_with_property_undo,
    read_object_value,
    unlocked_undo_manager,
)
from plugin.doc.text_helpers import TrackedDeletions, anchors_paragraph_objects, go_right, iter_elements, iter_portions
from plugin.doc.visual_helpers import SHAPE_TOOL_UNO_SERVICES, TRACKED_IMAGE_DELETE_MESSAGE, apply_character_properties, clear_complex_color, color_param, delete_graphic, flush_writer_layout, remove_shapes
from plugin.framework.color import parse_color_to_uno_int
from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE, is_writer
from plugin.framework.errors import ToolExecutionError, WriterAgentException, available_miss_details, best_effort, format_error_payload, is_disposal, make_tool_error, uno_read, uno_write
from plugin.framework.i18n import N_, _
from plugin.framework.uno_context import get_service_manager, supports_service, uno_any, uno_same
from plugin.writer.match_location import WriterHeaderFooterLookup
from plugin.writer.range_copy import is_graphic, iter_nested_texts, region_shapes, shape_name
from plugin.writer.record_changes import has_redline_overlapping, is_recording_changes, redline_kinds_covering, redline_spans
from plugin.writer.recorded_edit import flag_tracked, flag_untracked, record_write
from plugin.writer.shape_text_search import shape_is_text_box, shape_text_boxes, text_box_frame
from plugin.writer.specialized_base import ToolWriterShapeBase, grouped_text_box_error
from plugin.writer.style_values import para_adjust_to_uno
from . import layout
from .bridge import DrawBridge, page_box, page_size, printable_size, shape_has_text, shape_text
from .base import DRAW_PAGE_PROPERTY, ToolDrawShapeBase
from .tables import is_table_shape
from .tree import (
    custom_geometry_is_empty,
    custom_shape_geometry,
    ensure_shape_name,
    find_shape_on_page,
    GLUE_SIDES,
    is_group,
    is_index_ref,
    iter_children,
    iter_shape_addresses,
    normalize_negative_span,
    page_shape_names,
    resolve_shape_ref,
    ROTATED_GEOMETRY_NOTE,
    shape_bbox,
    shape_geometry,
    shape_is_as_character,
)

from .shape_clone import fill_style_kind
from .undo_helpers import (
    capture_page_ref,
    capture_shape_ref,
    resolve_live_page,
    resolve_live_shape,
    restore_edit_text,
    snapshot_edit_text,
    write_custom_shape_geometry,
    write_poly_polygon,
    write_shape_property,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)


class _AnyDocumentShapeTool(ToolDrawShapeBase):
    """Shared shape-tool base for Writer, Calc, Draw, and Impress (the only class for these names)."""

    uno_services: list[str] | None = SHAPE_TOOL_UNO_SERVICES
    doc_types: list[str] | None = ["writer", "calc", "draw", "impress"]
    # One class serves every app, so it carries each app's reader tools. get_tools drops the
    # readers that do not support the open document (Calc readers never reach a Writer agent).
    required_core_tools: ClassVar[frozenset[str] | None] = (
        (ToolCalcShapeBase.required_core_tools or frozenset())
        | (ToolWriterShapeBase.required_core_tools or frozenset())
    )


def _name_taken_error(name: str) -> dict[str, Any]:
    return make_tool_error(
        "A shape named %r already exists on this page; choose another name or edit that shape." % name,
        code="INVALID_PARAM",
    )


def _wanted_name(kwargs: dict[str, Any]) -> str:
    return str(kwargs.get("name") or "").strip()


def _lookup_ref(
    page: Any,
    ref: Any,
    *,
    by_name: bool = False,
) -> tuple[int | str | None, Any | None, Any | None, dict[str, Any] | None]:
    wanted = str(ref).strip()
    if by_name:
        addr, shape, parent, err = find_shape_on_page(page, name=wanted)
    else:
        addr, shape, parent, err = resolve_shape_ref(page, ref)
    if err:
        if err.startswith("No shape named"):
            names = page_shape_names(page)
            capped = names[:40]
            return None, None, None, make_tool_error(
                err,
                available=capped,
                **available_miss_details(wanted, capped),
            )
        return None, None, None, make_tool_error(err)
    return addr, shape, parent, None


def _lookup_refs(
    page: Any,
    refs: list[Any],
) -> tuple[list[tuple[int | str, Any, Any]], dict[str, Any] | None]:
    """Resolve *refs* via ``_lookup_ref`` and reject duplicate canonical addresses.

    An integer index, a digit string, and a shape Name resolve to the same canonical
    address, whereas PyUNO hands out a new proxy object on each lookup.
    """
    resolved: list[tuple[int | str, Any, Any]] = []
    addresses: list[int | str] = []
    for ref in _resolve_top_level_name_refs(page, refs):
        addr, shape, parent, err_res = _lookup_ref(page, ref)
        if err_res is not None:
            return [], err_res
        assert addr is not None and shape is not None and parent is not None
        resolved.append((addr, shape, parent))
        addresses.append(addr)
    if len(set(addresses)) < len(addresses):
        return [], make_tool_error("Duplicate shape in indices; pass each shape once.")
    return resolved, None


_DIGIT_REF_SCHEMA_NOTE = (
    " Digit-only strings are page indices, not Names (shape_delete alone accepts name= for them)."
)


# LibreOffice interprets CustomShapeGeometry as EnhancedCustomShapeGeometry when this engine is set.
_ENHANCED_CUSTOM_SHAPE_ENGINE = "com.sun.star.drawing.EnhancedCustomShapeEngine"


class DrawError(WriterAgentException):
    """Draw-specific errors."""

    code: str = "DRAW_ERROR"



def _try_writer_anchor_shape_before_add(shape: Any) -> None:
    """Writer: set ``AnchorType`` before ``XDrawPage.add`` or shapes often do not display.

    Uses ``TextContentAnchorType.AT_PAGE`` when the property exists (``text.Shape``).
    """
    if not uno_write(lambda: shape.setPropertyValue("AnchorType", AT_PAGE)):
        log.warning("shape_upsert writer_anchor: set AnchorType failed")


# offapi/com/sun/star/text/RelOrientation.idl: PAGE_FRAME=7, PAGE_PRINT_AREA=8.
_ORIGIN_RELATION: dict[str, int] = {"page": 7, "margin": 8}


def _try_writer_at_page_shape_finalize(shape: Any, page_idx: int = 0, relation: int = 8) -> None:
    """Writer: ``AT_PAGE`` shapes must set ``AnchorPageNo`` (1-based) and absolute orient or they may not paint.

    See ``com.sun.star.text.Shape`` — ``AnchorPageNo`` is only valid for ``AT_PAGE``.
    """
    try:
        anchor_no = page_idx + 1
        # IDL: com.sun.star.text.HoriOrientation/VertOrientation NONE = 0 (absolute position)
        shape.setPropertyValue("AnchorPageNo", anchor_no)
        shape.setPropertyValue("HoriOrient", 0)
        shape.setPropertyValue("VertOrient", 0)
        shape.setPropertyValue("HoriOrientRelation", relation)
        shape.setPropertyValue("VertOrientRelation", relation)
        log.debug("shape_upsert writer_at_page_finalize: AnchorPageNo=%s draw_page_index=%s HoriOrient=0 VertOrient=0", anchor_no, page_idx)
    except Exception as ex:
        if is_disposal(ex):
            raise
        log.warning("shape_upsert writer_at_page_finalize: failed %s: %s", type(ex).__name__, ex)


def _try_writer_reapply_position_after_anchor(shape: Any, position: Any, size: Any) -> None:
    """Writer: setting ``AnchorPageNo`` / orient can reset placement; re-apply ``Size``, then ``Position``.

    The position goes last because ``setSize`` can move an upright connector whose layout is still
    pending: ``SvxShape::setSize`` (``svx/source/unodraw/unoshape.cxx``) resizes the logic rect, which
    can lie a page margin away from the drawn track, and ``SwDrawContact::Changed_``
    (``sw/source/core/draw/dcontact.cxx``) adds that shift to the stored position.
    """
    def _apply() -> None:
        shape.setSize(size)
        shape.setPosition(position)
    if uno_write(_apply):
        log.debug("shape_upsert writer_reapply_pos: pos=(%s,%s) size=(%sx%s)", position.X, position.Y, size.Width, size.Height)
    else:
        log.warning("shape_upsert writer_reapply_pos failed")


def _try_writer_invalidate_and_pump(doc: Any) -> None:
    """Invalidate the container window to force a repaint after shape changes (no event-loop pumping)."""
    try:
        ctrl = doc.getCurrentController()
        if ctrl is None:
            log.debug("shape_upsert writer_invalidate: no controller")
            return
        frame = ctrl.getFrame()
        if frame is None:
            return
        win = frame.getContainerWindow()
        if win is None:
            return
        win.invalidate(0)
        log.debug("shape_upsert writer_invalidate: invalidate(0)")
    except Exception as ex:
        if is_disposal(ex):
            raise
        log.debug("shape_upsert writer_invalidate: %s", ex)


_CONNECTOR_SHAPE_TYPE = "com.sun.star.drawing.ConnectorShape"
_TEXT_SHAPE_TYPE = "com.sun.star.drawing.TextShape"
# How far, in 1/100 mm, a route may stray sideways and still count as straight up and down:
# shape centres that round to different twips leave a jog of a few units.
_UPRIGHT_SLACK = 10


def _writer_connector_finder(doc: Any, conn: Any) -> Callable[[], Any | None]:
    """Return a finder for a Writer connector so Undo/Redo survive delete-and-undo."""
    page = DrawBridge(doc).get_pages().getByIndex(0)
    addr: int | str = 0
    if not str(uno_read(lambda: conn.Name, "") or "").strip():
        # A connector whose name was cleared can only be found by its address.
        for candidate_addr, candidate, _parent in iter_shape_addresses(page):
            if uno_same(candidate, conn):
                addr = candidate_addr
                break
    return partial(resolve_live_shape, doc, capture_shape_ref(page, 0, conn, addr))


def _resync_live_connector(doc: Any, find_conn: Callable[[], Any | None]) -> None:
    conn = uno_read(find_conn, None)
    if conn is not None:
        _sync_writer_connector(doc, conn, restyle=False)


def _rect_gaps(start_rect: Any, end_rect: Any) -> tuple[int, int]:
    """Horizontal and vertical gaps between two rectangles (negative when they overlap)."""
    h_gap = max(int(end_rect.X) - (int(start_rect.X) + int(start_rect.Width)), int(start_rect.X) - (int(end_rect.X) + int(end_rect.Width)))
    v_gap = max(int(end_rect.Y) - (int(start_rect.Y) + int(start_rect.Height)), int(start_rect.Y) - (int(end_rect.Y) + int(end_rect.Height)))
    return h_gap, v_gap


def _clamp_writer_connector_node_dist(doc: Any, conn: Any, start_shape: Any, end_shape: Any) -> None:
    """Shrink Writer's 5 mm connector node margin when the gap between shapes is narrower.

    Writer defaults ``SDRATTR_EDGENODE{1,2}{HORZ,VERT}DIST`` to 500 1/100 mm
    (283 twips, ``sw/source/core/attr/swatrset.cxx:61-67``), and the UNO
    properties carry raw pool twips (``include/svx/unoshprp.hxx:393``). When
    ``2 * dist`` exceeds the gap (such as ``diagram_node_boxes`` ``gap=800``),
    ``SdrEdgeObj::ImpCalcEdgeTrack`` routes over the top of both shapes, which
    also produces a degenerate zero-height arch in ``.docx`` export. The clamp
    runs on the re-sync of an edit, not of Undo or Redo, for any attached
    connector including ones the user drew. It only lowers the value, because a
    later move can narrow the gap below twice the distance, and it records each
    value it lowers so that Undo restores it.
    """
    h_gap, v_gap = _rect_gaps(start_shape.getPropertyValue("FrameRect"), end_shape.getPropertyValue("FrameRect"))
    find_conn: Callable[[], Any | None] | None = None
    for gap, props in (
        (h_gap, ("EdgeNode1HorzDist", "EdgeNode2HorzDist")),
        (v_gap, ("EdgeNode1VertDist", "EdgeNode2VertDist")),
    ):
        if gap <= 0:
            continue
        # Convert 1/100 mm gap to twips and keep one third of the gap clear between beware-rects.
        limit_twips = int(gap * 1440 / 2540) // 3
        for prop in props:
            if int(conn.getPropertyValue(prop)) > limit_twips:
                if find_conn is None:
                    find_conn = _writer_connector_finder(doc, conn)
                edit_with_property_undo(
                    doc,
                    _("Edit shape"),
                    [(conn, (prop,), find_conn)],
                    partial(conn.setPropertyValue, prop, limit_twips),
                    after_write=partial(_resync_live_connector, doc, find_conn),
                )


def _shape_bound_or_frame_rect(shape: Any) -> Any:
    """Painted box for gap checks on Calc, Draw and Impress shapes.

    Reads ``BoundRect`` because it is the painted box (handling rotated shapes), and form controls,
    media shapes and tables outside Writer have no ``FrameRect``. While ``ControllerLock`` holds
    the model lock, ``SdrObject::RecalcBoundRect`` (``svx/source/svdraw/svdobj.cxx:1040-1044``)
    returns early and leaves newly created shapes with an empty ``BoundRect``, so fall back to
    ``FrameRect`` (``GetSnapRect()``, ``svx/source/unodraw/unoshape.cxx:2620``).
    """
    rect = shape.getPropertyValue("BoundRect")
    if int(rect.Width) <= 0 and int(rect.Height) <= 0:
        return shape.getPropertyValue("FrameRect")
    return rect


def _shrink_node_distance(conn: Any, start_shape: Any, end_shape: Any) -> None:
    """Calc, Draw and Impress: keep an automatic route from looping around two shapes that stand close together.

    Same cause as in :func:`_clamp_writer_connector_node_dist`; here the distances are in 1/100 mm.
    """
    h_gap, v_gap = _rect_gaps(_shape_bound_or_frame_rect(start_shape), _shape_bound_or_frame_rect(end_shape))
    for gap, props in ((h_gap, ("EdgeNode1HorzDist", "EdgeNode2HorzDist")), (v_gap, ("EdgeNode1VertDist", "EdgeNode2VertDist"))):
        for prop in props:
            if 0 < gap // 3 < int(conn.getPropertyValue(prop)):
                conn.setPropertyValue(prop, gap // 3)


def _runs_upright(conn: Any) -> bool:
    """True when the connector's routed track is one straight line up or down."""
    poly = conn.getPropertyValue("PolyPolygonBezier")
    if poly is None or not poly.Coordinates:
        return False
    xs = [p.X for p in poly.Coordinates[0]]
    ys = [p.Y for p in poly.Coordinates[0]]
    return max(xs) - min(xs) <= _UPRIGHT_SLACK < max(ys) - min(ys)


def _sync_writer_connector(doc: Any, conn: Any, *, flush: bool = True, restyle: bool = True) -> None:
    """Sync a Writer ``ConnectorShape``'s logic rect and frame-format position to its routed track.

    ``SdrEdgeObj::ImpRecalcEdgeTrack`` (``svx/source/svdraw/svdoedge.cxx:574``)
    updates ``maSnapRect`` but never updates ``SdrTextObj::maRectangle``
    (``GetLogicRect()``), which ``DocxSdrExport::writeDMLDrawing``
    (``sw/source/filter/ww8/docxsdrexport.cxx:1418``) writes as ``<wp:extent>``.
    Writing ``PolyPolygonBezier`` back calls ``SdrEdgeObj::SetEdgeTrackPath``
    (``svdoedge.cxx:1759-1777``), which sets ``maRectangle`` to the track bounds.
    Re-binding one endpoint then clears ``m_bEdgeTrackUserDefined``
    (``svdoedge.cxx:488``) so later shape edits and ``EdgeKind`` changes still
    auto-route. For ``AT_PAGE`` connectors, ``HoriOrientRelation`` and
    ``VertOrientRelation`` are set to ``PAGE_FRAME`` (7) with positions
    ``FrameRect - AnchorPosition`` (from the paper corner) so live display,
    ``.odt`` and ``.docx`` agree. With *restyle* False (Undo and Redo) the
    connector's node spacing and ``EdgeKind`` are left alone.
    """
    if flush:
        flush_writer_layout(doc)

    start_shape = conn.getPropertyValue("StartShape")
    end_shape = conn.getPropertyValue("EndShape")

    is_at_page = conn.getPropertyValue("AnchorType") == AT_PAGE
    if is_at_page:
        page_no = (
            int(start_shape.getPropertyValue("AnchorPageNo"))
            if start_shape is not None and start_shape.getPropertyValue("AnchorType") == AT_PAGE
            else int(conn.getPropertyValue("AnchorPageNo"))
        )
        _try_writer_at_page_shape_finalize(conn, max(1, page_no) - 1, _ORIGIN_RELATION["page"])

    if restyle and start_shape is not None and end_shape is not None:
        _clamp_writer_connector_node_dist(doc, conn, start_shape, end_shape)

    # Force ImpRecalcEdgeTrack before reading the routed track and FrameRect.
    conn.getPropertyValue("BoundRect")
    # ShapeExport::WriteConnectorShape (oox/source/export/shapes.cxx) turns an upright standard
    # connector by 90 or 270 degrees, and DocxSdrExport::writeDMLDrawing does not turn the extent
    # or position to match, so it reopens from .docx lying level. An upright standard route has no
    # bends, so LINE looks the same; CURVE and LINES routes can differ and keep their kind.
    if restyle and conn.getPropertyValue("EdgeKind") == _drawing_enum("ConnectorType", "STANDARD") and _runs_upright(conn):
        line = _drawing_enum("ConnectorType", "LINE")
        find_conn = _writer_connector_finder(doc, conn)
        edit_with_property_undo(
            doc,
            _("Edit shape"),
            [(conn, ("EdgeKind",), find_conn)],
            partial(conn.setPropertyValue, "EdgeKind", line),
            after_write=partial(_resync_live_connector, doc, find_conn),
        )
        conn.getPropertyValue("BoundRect")
    poly = conn.getPropertyValue("PolyPolygonBezier")
    if poly is not None and poly.Coordinates:
        conn.setPropertyValue("PolyPolygonBezier", poly)

    if is_at_page:
        ap = conn.getPropertyValue("AnchorPosition")
        fr = conn.getPropertyValue("FrameRect")
        conn.setPropertyValue("HoriOrientPosition", int(fr.X) - int(ap.X))
        conn.setPropertyValue("VertOrientPosition", int(fr.Y) - int(ap.Y))

    # Clear m_bEdgeTrackUserDefined without dropping an explicit glue point.
    for shape_prop, glue_prop, target in (
        ("StartShape", "StartGluePointIndex", start_shape),
        ("EndShape", "EndGluePointIndex", end_shape),
    ):
        if target is not None:
            glue = int(conn.getPropertyValue(glue_prop))
            conn.setPropertyValue(shape_prop, target)
            if glue != -1:
                conn.setPropertyValue(glue_prop, glue)
            break

    conn.getPropertyValue("BoundRect")


def _edit_moves_shape(kwargs: dict[str, Any]) -> bool:
    """True when an edit's arguments change the shape's position, size, points or rotation."""
    return any(kwargs.get(key) is not None for key in ("x", "y", "width", "height", "points", "rotation_angle"))


def _resync_writer_connectors_for(doc: Any, page: Any, moved_shapes: Sequence[Any], *, restyle: bool = True) -> None:
    """Re-sync any Writer connectors on *page* attached to one of *moved_shapes* or a shape inside a moved group."""
    if not moved_shapes or not is_writer(doc) or doc.hasControllersLocked() is True:
        return
    moved = list(moved_shapes)
    for shape in moved_shapes:
        if is_group(shape):
            moved.extend(child for _addr, child, _parent in iter_shape_addresses(shape))
    connectors: list[Any] = []
    for _idx, candidate in iter_children(page):
        if candidate.getShapeType() != _CONNECTOR_SHAPE_TYPE:
            continue
        start = candidate.getPropertyValue("StartShape")
        end = candidate.getPropertyValue("EndShape")
        if any(
            (start is not None and uno_same(start, m)) or (end is not None and uno_same(end, m))
            for m in moved
        ):
            connectors.append(candidate)
    if not connectors:
        return
    flush_writer_layout(doc)
    for conn in connectors:
        try:
            _sync_writer_connector(doc, conn, flush=False, restyle=restyle)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.exception("Writer connector re-sync")


def _apply_enhanced_custom_shape_type(
    shape: Any,
    custom_shape_type: str,
    adjustment: int | None = None,
    *,
    existing_geom: dict[str, Any] | None = None,
) -> str | None:
    """Set EnhancedCustomShape engine and geometry ``Type`` so names like ``octagon`` render.

    When *adjustment* is ``None``, the preset's default adjustment values are kept.
    When *existing_geom* is passed, any ``MirroredX`` / ``MirroredY`` flags in it are
    preserved so replacing ``CustomShapeGeometry`` does not un-flip the shape
    (``SvxCustomShape::setPropertyValue``, ``svx/source/unodraw/unoshap2.cxx:1733-1788``).
    Returns ``None`` on success, or a non-empty error string on failure.
    """
    props: list[Any] = [PropertyValue(Name="Type", Value=custom_shape_type)]
    if adjustment is not None:
        adj = EnhancedCustomShapeAdjustmentValue()
        adj.Value = adjustment
        adj.State = uno.Enum("com.sun.star.beans.PropertyState", "DIRECT_VALUE")
        props.append(
            PropertyValue(
                Name="AdjustmentValues",
                Value=uno_any("[]com.sun.star.drawing.EnhancedCustomShapeAdjustmentValue", (adj,)),
            )
        )
    if existing_geom:
        for flag in ("MirroredX", "MirroredY"):
            if flag in existing_geom:
                props.append(PropertyValue(Name=flag, Value=bool(existing_geom[flag])))
    try:
        shape.setPropertyValue("CustomShapeEngine", _ENHANCED_CUSTOM_SHAPE_ENGINE)
        write_custom_shape_geometry(shape, props)
        log.debug("shape_upsert enhanced_geometry: ok type=%r engine=%r", custom_shape_type, _ENHANCED_CUSTOM_SHAPE_ENGINE)
        return None
    except Exception as ex:
        if is_disposal(ex):
            raise
        log.debug("shape_upsert enhanced_geometry: failed type=%r err=%s: %s", custom_shape_type, type(ex).__name__, ex)
        return f"{type(ex).__name__}: {ex}"


class GetDrawSummary(_AnyDocumentShapeTool):
    name: str | None = "shape_get_summary"
    description: str = (
        "Returns a summary of shapes on the active or specified page. "
        'Child shapes in groups use a dotted index (e.g. "2.0.1") which edit and delete accept. '
        "Each row's bbox is the painted outline after rotation, in the same coordinates as x and y. "
        "LibreOffice's BoundRect rounds in its internal units (twips in Writer, 1/100 mm in Draw) with inclusive bounds, so bbox can slightly exceed the set size even with line_style='none', and Writer x/y/width/height round to twips (±1). "
        + ROTATED_GEOMETRY_NOTE
        + " "
        "match keeps rows whose Name fits a pattern such as 'sky_*'; fields keeps only those keys (index always stays); top_level_only=true skips group children; lines and polygons omit text when empty. "
        "Writer pictures, frames and embedded objects are listed without x, y, width or height; "
        "image_get_info and frame_get_info give their size."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "match": {"type": "string", "description": "Case-sensitive fnmatch glob on shape Name, applied at every depth."},
            "fields": {"type": "array", "items": {"type": "string"}, "description": "Keep only these keys in each row (index always stays)."},
            "top_level_only": {
                "type": "boolean",
                "description": "When true, return only top-level shapes and omit group children (default false).",
            },
        },
        "required": [],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        pattern = kwargs.get("match")
        fields = kwargs.get("fields")
        top_level_only = bool(kwargs.get("top_level_only", False))
        keep = {"index", *fields} if fields is not None else None
        writer = is_writer(ctx.doc)

        hf_lookup = WriterHeaderFooterLookup(ctx.doc) if writer else None
        top_location: str | None = None
        shapes = []
        for addr, s, _parent in iter_shape_addresses(page):
            is_child = "." in addr
            if not is_child:
                top_location = hf_lookup.location(s) if hf_lookup is not None else None
            if top_level_only and is_child:
                continue
            shape_name = _child_name(s)
            if pattern is not None and not fnmatch.fnmatchcase(shape_name, pattern):
                continue
            row_index: int | str = int(addr) if not is_child else addr
            shape_type = s.getShapeType()
            info: dict[str, Any] = {
                "index": row_index,
                "name": shape_name,
                "type": shape_type,
            }
            if top_location is not None:
                info["location"] = top_location
            # Writer pictures, frames and embedded objects have no draw-page position (SwXFrame::getPosition in
            # sw/source/core/unocore/unoframe.cxx always throws), so their rows carry no geometry, as in shape_get_tree.
            info.update(shape_geometry(s) or {})
            bbox = shape_bbox(s, writer=writer)
            if bbox is not None:
                info["bbox"] = bbox
            geom = custom_shape_geometry(s)
            preset = geom.get("Type")
            if preset:
                info["custom_shape_type"] = preset
            if geom.get("MirroredX") is True:
                info["flip_h"] = True
            if geom.get("MirroredY") is True:
                info["flip_v"] = True
            text = shape_text(s)
            # Keep empty text on box/text shapes as fill targets, but omit it on point shapes to avoid noise.
            if text is not None and (text or not _is_point_shape(shape_type)):
                info["text"] = text
            if keep is not None:
                info = {k: v for k, v in info.items() if k in keep}
            shapes.append(info)

        return {"status": "ok", "page": actual_idx, "shapes": shapes}


_POINT_SHAPES = ("LineShape", "PolyPolygonShape", "PolyLineShape")
_PRESET_ALIASES: dict[str, str] = {"triangle": "isosceles-triangle"}


def _is_point_shape(shape_type: str | None) -> bool:
    """True for UNO point-based shapes (LineShape, PolyPolygonShape, PolyLineShape) or their tool aliases."""
    if not shape_type:
        return False
    name = str(shape_type).rsplit(".", 1)[-1]
    return name in _POINT_SHAPES or name in ("line", "polygon")


def _is_line_shape_type(shape_type: str | None) -> bool:
    """True for UNO ``LineShape`` (tool alias ``line``), not connectors or polylines."""
    if not shape_type:
        return False
    name = str(shape_type).rsplit(".", 1)[-1]
    return name == "LineShape" or name == "line"


def _write_points(shape: Any, points: Any, *, doc: Any) -> None:
    """Write ``PolyPolygon`` points in the caller's coordinate frame.

    In Draw/Impress/Calc, ``PolyPolygon`` is already in page coordinates. In
    Writer, ``PolyPolygon`` is in layout coordinates (offset by page position,
    ``DOCUMENTBORDER``, and margins when ``origin='margin'``) while
    ``getPosition()`` returns anchor-relative integer twips
    (``SwXShape::GetAttrPosition``, ``sw/source/core/unocore/unodraw.cxx:2425-2463``),
    and ``PolyPolygon`` vertices are stored as double-precision twips
    (``svx/source/unodraw/unoshap2.cxx:938-952``). Reading
    ``FrameRect - getPosition()`` at ``Point(0, 0)`` yields one constant layout
    origin for every shape on the page, avoiding per-shape ±1 twip-rounding
    drift between adjacent polygons sharing vertices. Calling
    ``setPosition(Point(0, 0))`` only updates the orient attributes inside a
    ``UnoActionContext`` (``SwXShape::AdjustPositionProperties``,
    ``sw/source/core/unocore/unodraw.cxx:2575-2645``;
    ``SwXShape::setPropertyValue``, ``unodraw.cxx:1228-1246``), which marks the
    object position invalid (``SwDrawContact::InvalidateObjs_``,
    ``sw/source/core/draw/dcontact.cxx:1538, 1676-1703``) and finishes with a
    non-complete, interruptible ``SwLayAction``
    (``SwViewShell::ImplEndAction``, ``sw/source/core/view/viewsh.cxx:342-350``;
    ``sw/source/core/layout/layact.cxx:90-93, 577, 1061-1105``). Without
    ``flush_writer_layout(doc)`` afterwards, ``getPosition()`` can already be
    ``(0, 0)`` while ``FrameRect`` is still at the previous position, shifting
    the written points by the shape's own position (doubling coordinates).

    Under ``lockControllers()`` (``SwXTextDocument::lockControllers``,
    ``sw/source/uibase/uno/unotxdoc.cxx:473-488``, which holds a
    ``UnoActionContext`` calling ``StartAllAction``/``EndAllAction`` in
    ``sw/source/core/unocore/unoobj2.cxx:195-216``), newly added shapes still
    have ``AnchorPosition == (0, 0)`` until unlock lays them out and translates
    the shape to its anchored position (confirmed by
    ``test_polygon_batch_placement_writer_uno``). A locked edit of an
    already-placed shape reads ``FrameRect - getPosition()`` at its current
    position without calling ``setPosition`` (which does not move ``FrameRect``
    while locked), so that locked-edit case keeps the per-shape ±1 twip drift.
    Any failure after the unlocked pre-move restores the shape's saved position
    before re-raising.
    """
    pairs = [(int(pt[0]), int(pt[1])) for pt in points]
    ox = oy = 0
    moved_from = None
    try:
        if is_writer(doc):
            # Every SwXShape exposes AnchorPosition (sw/source/core/unocore/unodraw.cxx:1530-1542).
            ap = shape.getPropertyValue("AnchorPosition")
            if int(ap.X) != 0 or int(ap.Y) != 0:
                if doc.hasControllersLocked() is not True:
                    moved_from = shape.getPosition()
                    shape.setPosition(Point(0, 0))
                    # Ensure FrameRect reflects Point(0, 0) before reading the layout origin.
                    flush_writer_layout(doc)
                fr = shape.getPropertyValue("FrameRect")
                pos = shape.getPosition()
                ox = int(fr.X) - int(pos.X)
                oy = int(fr.Y) - int(pos.Y)
        pts = (tuple(Point(px + ox, py + oy) for px, py in pairs),)
        # Bare tuples raise IllegalArgumentException through pyuno's Any-typed setPropertyValue,
        # and PyUNO rejects uno.Any outside uno.invoke.
        write_poly_polygon(shape, pts)
    except Exception:
        if moved_from is not None:
            shape.setPosition(moved_from)
        raise


def _read_line_endpoints(shape: Any, *, writer: bool) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return a ``LineShape``'s ``(start, end)`` endpoints in the caller's coordinate frame.

    Inverse of :func:`_write_points`: in Writer, ``PolyPolygon`` is in layout
    coordinates offset by ``FrameRect - getPosition()``.
    """
    ox = oy = 0
    if writer:
        ap = shape.getPropertyValue("AnchorPosition")
        if int(ap.X) != 0 or int(ap.Y) != 0:
            fr = shape.getPropertyValue("FrameRect")
            pos = shape.getPosition()
            ox = int(fr.X) - int(pos.X)
            oy = int(fr.Y) - int(pos.Y)
    poly = shape.getPropertyValue("PolyPolygon")
    p0, p1 = poly[0][0], poly[0][1]
    return (int(p0.X) - ox, int(p0.Y) - oy), (int(p1.X) - ox, int(p1.Y) - oy)


def _apply_z(shape: Any, z: str | int) -> int:
    """Set ``ZOrder`` on *shape* and return the resulting slot.

    ``front`` writes ``0x7FFFFFFF`` so the svx setter clamps to the real end
    (``svx/source/svdraw/svdpage.cxx:555``) rather than the container's ``getCount() - 1``,
    which in Writer skips text-box frames (``SwTextBoxHelper::getOrdNum``,
    ``sw/source/core/unocore/unodraw.cxx:1779-1797``) and would insert before
    a trailing shape's text box.
    """
    if z == "back":
        target = 0
    elif z == "front":
        target = 0x7FFFFFFF
    else:
        target = int(z)
    shape.setPropertyValue("ZOrder", target)
    return int(shape.getPropertyValue("ZOrder"))


def _turn(dx: float, dy: float, degrees: float) -> tuple[float, float]:
    """Turn (dx, dy) counter-clockwise on screen with y pointing down."""
    rad = math.radians(degrees)
    c, s = math.cos(rad), math.sin(rad)
    return c * dx + s * dy, -s * dx + c * dy


def _is_flipped_custom_shape(shape: Any) -> bool:
    geom = custom_shape_geometry(shape)
    return geom.get("MirroredX") is True or geom.get("MirroredY") is True


def _shift(shape: Any, dx: float, dy: float) -> None:
    rx, ry = round(dx), round(dy)
    if rx == 0 and ry == 0:
        return
    pos = shape.getPosition()
    target_x, target_y = pos.X + rx, pos.Y + ry
    shape.setPosition(Point(target_x, target_y))
    # Flipped custom shapes in Draw/Impress/Calc (SvxCustomShape::getPosition,
    # svx/source/unodraw/unoshap2.cxx:1626-1705, vs inherited SvxShape::setPosition,
    # svx/source/unodraw/unoshape.cxx:1033-1055) and Writer group members
    # (SwXShape::getPosition reads the member snap rect while setPosition forwards to
    # mxShape->setPosition, sw/source/core/unocore/unodraw.cxx:2248-2284, 2286-2366)
    # get/set with a constant offset under Move. Subtracting a miss past one twip
    # (1.76 in 1/100 mm) lands on the exact delta without chasing Writer rounding.
    after = shape.getPosition()
    err_x, err_y = after.X - target_x, after.Y - target_y
    if abs(err_x) > 2 or abs(err_y) > 2:
        shape.setPosition(Point(target_x - err_x, target_y - err_y))


def _rotate(shape: Any, angle: float, origin: str | list[float] | tuple[float, ...]) -> None:
    """Set ``RotateAngle`` on *shape*, shifting position to keep *origin* fixed.

    ``SvxShape::setPropertyValueImpl`` (``SDRATTR_ROTATEANGLE`` in
    ``svx/source/unodraw/unoshape.cxx``) turns about the snap-rectangle centre by
    ``nAngle - GetRotateAngle()``. Writer's ``Transformation`` setter is not used
    because its getter and setter use different coordinate frames.
    """
    # LibreOffice RotateAngle is in 1/100ths of a degree.
    new = int(angle * 100)
    if origin == "center":
        shape.setPropertyValue("RotateAngle", new)
        return
    g = shape_geometry(shape)
    if g is None:
        raise ValueError("rotation_origin needs a readable position")
    cx = g["x"] + g["width"] / 2
    cy = g["y"] + g["height"] / 2
    if origin == "top_left":
        o = _turn(-g["width"] / 2, -g["height"] / 2, g.get("rotation_angle", 0))
    else:
        o = (float(origin[0]) - cx, float(origin[1]) - cy)
    delta = (new - int(shape.getPropertyValue("RotateAngle"))) / 100
    t = _turn(o[0], o[1], delta)
    shape.setPropertyValue("RotateAngle", new)
    _shift(shape, o[0] - t[0], o[1] - t[1])


def _apply_rotation(
    shape: Any,
    kwargs: dict[str, Any],
    failed_props: list[str],
    *,
    is_create: bool = False,
) -> None:
    angle = kwargs.get("rotation_angle")
    # Fresh shapes start at RotateAngle 0, so a zero angle on create is a no-op;
    # edits still write 0 so callers can clear an existing rotation.
    if angle is None or (is_create and angle == 0):
        return
    origin = kwargs.get("rotation_origin") or "center"
    _try(failed_props, "rotation_angle", lambda: _rotate(shape, angle, origin))


def _rotation_origin_error(shape: Any, kwargs: dict[str, Any], addr: int | str | None) -> dict[str, Any] | None:
    if (kwargs.get("rotation_origin") or "center") == "center":
        return None
    if _x_follows_text(addr, shape):
        return make_tool_error(
            f"Shape {addr} is anchored as a character, so its x follows the text; use rotation_origin='center'.",
            code="INVALID_PARAM",
            parameter="rotation_origin",
        )
    if kwargs.get("flip_h") or kwargs.get("flip_v") or _is_flipped_custom_shape(shape):
        return make_tool_error(
            "Flipped custom shapes mirror their stored angle in LibreOffice; use rotation_origin='center'.",
            code="INVALID_PARAM",
            parameter="rotation_origin",
        )
    return None


def _matching_addresses(page: Any, pattern: str) -> list[int | str]:
    """Return preorder addresses (int at page level, dotted str in groups) matching *pattern*."""
    out: list[int | str] = []
    for addr, shape, _parent in iter_shape_addresses(page):
        name = _child_name(shape)
        if fnmatch.fnmatchcase(name, pattern):
            out.append(int(addr) if "." not in addr else addr)
    return out


def _drawing_enum(enum_name: str, member: str) -> Any:
    """Return a ``com.sun.star.drawing`` UNO enum value via ``uno.Enum``."""
    return uno.Enum(f"com.sun.star.drawing.{enum_name}", member)


def _is_valid_size(size: Any, shape_type: str | None = None) -> bool:
    """Reject a size LibreOffice will not use as a shape box.

    A ``LineShape`` may have one zero side (horizontal or vertical) and
    may have negative width or height (applied via ``PolyPolygon`` after
    insertion so direction is preserved in all apps). A ``ConnectorShape``
    may also have one zero side (horizontal or vertical). Other shapes need
    both sides positive. Both sides zero is always invalid.
    """
    width = size.Width
    height = size.Height
    if width == 0 and height == 0:
        return False
    if _is_point_shape(shape_type):
        return True
    if shape_type and shape_type.endswith("ConnectorShape"):
        return width >= 0 and height >= 0
    return width > 0 and height > 0


def create_shape(doc: Any, page: Any, shape_type: str, position: Any, size: Any, custom_shape_type: str | None = None, *, writer: bool) -> Any:
    """Safely create shape with error handling.

    Shapes are created via the document's factory (``doc.createInstance``);
    ``XDrawPage`` is not a reliable ``createInstance`` source in UNO.

    For CustomShape, ``EnhancedCustomShapeGeometry`` is applied **before**
    ``page.add`` so ``SvxShape::setPropertyValue`` buffers ``Type``
    (``svx/source/unodraw/unoshape.cxx:566``) instead of swapping it on a
    live default ``SdrRectObj`` (which can abort in
    ``SfxItemPool::unregisterNameOrIndex``), and re-applied after add in
    ``UpsertShape`` so ``SvxCustomShape::setPropertyValue`` runs
    ``MergeDefaultAttributes()`` (``svx/source/unodraw/unoshap2.cxx:1733-1749``)
    to expand ``ViewBox`` and ``Path``.
    """
    try:
        if not _is_valid_size(size, shape_type):
            raise DrawError(
                f"Invalid size: {size}",
                code="DRAW_INVALID_SIZE",
                details={"size": (int(size.Width), int(size.Height))},
            )

        if shape_type.startswith("com.sun.star."):
            full_type = shape_type
        else:
            full_type = f"com.sun.star.drawing.{shape_type}"

        shape = doc.createInstance(full_type)
        if shape is None:
            raise DrawError(f"Failed to create shape of type: {shape_type}", code="DRAW_SHAPE_CREATION_FAILED", details={"shape_type": shape_type})

        shape.setPosition(position)
        shape.setSize(size)

        if custom_shape_type:
            geometry_error = _apply_enhanced_custom_shape_type(shape, custom_shape_type)
            if geometry_error is not None:
                log.warning("shape_upsert create_shape: enhanced geometry failed before add type=%s err=%s", custom_shape_type, geometry_error)

        if writer:
            _try_writer_anchor_shape_before_add(shape)

        page.add(shape)
        log.debug("shape_upsert create_shape: added uno=%s", full_type)

        return shape

    except DrawError:
        raise
    except Exception as e:
        # A disposed document must reach execute_safe as DisposedException, not as DRAW_SHAPE_CREATION_ERROR.
        if is_disposal(e):
            raise
        raise DrawError(
            f"Failed to create shape: {str(e)}",
            code="DRAW_SHAPE_CREATION_ERROR",
            details={
                "shape_type": shape_type,
                "position": (int(position.X), int(position.Y)),
                "size": (int(size.Width), int(size.Height)),
                "original_error": str(e),
                "error_type": type(e).__name__,
            },
        ) from e


def set_shape_string(shape: Any, text: str) -> None:
    """Write *text* onto *shape* and re-apply any direct ParaAdjust on previously empty shapes."""
    was_empty = shape.getString() == ""
    shape.setString(text)
    if was_empty and text:
        # A fresh paragraph does not inherit the object's ParaAdjust
        # (svx/source/unodraw/unoshtxt.cxx: SvxTextEditSourceImpl::GetBackgroundTextForwarder),
        # and a cursor on an empty shape stores nothing and clears IsEmptyPresObj
        # (svx/source/unodraw/unoshtxt.cxx:759-792, UpdateData). Re-applying the direct
        # object item pushes it into the new paragraph via TextProperties::ItemSetChanged
        # (svx/source/sdr/properties/textproperties.cxx:86).
        state = uno_read(lambda: shape.getPropertyState("ParaAdjust"), None)
        if getattr(state, "value", None) == "DIRECT_VALUE":
            shape.setPropertyValue("ParaAdjust", shape.getPropertyValue("ParaAdjust"))


def _keeps_text_autogrow(shape: Any, kwargs: dict[str, Any]) -> bool:
    """True when a text-only edit should leave a growing ``TextShape`` able to grow.

    A text box that grows with its text should keep doing so when only its text changes;
    passing ``width`` or ``height`` fixes the box size instead.
    """
    return (
        kwargs.get("action") == "edit"
        and "width" not in kwargs
        and "height" not in kwargs
        and shape.getShapeType() == _TEXT_SHAPE_TYPE
        and uno_read(lambda: shape.getPropertyValue("TextAutoGrowHeight"), False) is True
    )


def _clamp_shape_text_autogrow(shape: Any, *, apply_autofit: bool = True) -> None:
    """Keep explicit Size after setString; default TextFitToSize=AUTOFIT.

    AutoGrow stays off so Writer AT_PAGE custom shapes do not shrink to text.
    AUTOFIT scales font down to the shape box. Callers that pass font_size (or
    another explicit fit/font override) skip AUTOFIT so CharHeight wins.
    """
    for prop, value in (("TextAutoGrowHeight", False), ("TextAutoGrowWidth", False)):
        if not uno_write(partial(shape.setPropertyValue, prop, value)):
            log.debug("setPropertyValue %s failed", prop)
    if not apply_autofit:
        return
    if not uno_write(lambda: shape.setPropertyValue("TextFitToSize", _drawing_enum("TextFitToSizeType", "AUTOFIT"))):
        log.debug("set TextFitToSize AUTOFIT failed")


_DEFAULT_ARROWHEAD_WIDTH = 300


def _arrow_coords() -> Any:
    """PolyPolygonBezierCoords for LibreOffice's built-in 'Arrow' triangle (XLineEndList::Create, svx/source/xoutdev/xtablend.cxx:62-67)."""
    normal = _drawing_enum("PolygonFlags", "NORMAL")
    return uno.createUnoStruct(
        "com.sun.star.drawing.PolyPolygonBezierCoords",
        Coordinates=((Point(10, 0), Point(0, 30), Point(20, 30), Point(10, 0)),),
        Flags=((normal, normal, normal, normal),),
    )


def _set_arrowhead(shape: Any, prefix: str, marker: str) -> None:
    """Apply or clear a line-end marker ('arrow' or 'none') on a shape."""
    name_prop = f"{prefix}Name"
    if marker.strip().lower() == "arrow":
        shape.setPropertyValue(name_prop, "Arrow")
        # Write the polygon explicitly too: when "Arrow" is missing from the model's XLineEndList,
        # SetFillAttribute (svx/source/unodraw/unoshape.cxx:1345-1369) falls back to storing only the name.
        shape.setPropertyValue(prefix, _arrow_coords())
        # Scale width from the shape's current LineWidth so create and edit match (at least 300 = 3 mm).
        line_w = uno_read(lambda: shape.getPropertyValue("LineWidth"), 0)
        width = max(_DEFAULT_ARROWHEAD_WIDTH, line_w * 3) if isinstance(line_w, int) and not isinstance(line_w, bool) else _DEFAULT_ARROWHEAD_WIDTH
        shape.setPropertyValue(f"{prefix}Width", width)
    else:
        # Empty name puts an empty polygon in SvxShape::SetFillAttribute (svx/source/unodraw/unoshape.cxx:1404-1413).
        shape.setPropertyValue(name_prop, "")


def _apply_corner_radius(shape: Any, radius: int) -> None:
    """Set CornerRadius on primitive shapes, or map rectangle/round-rectangle presets."""
    # CustomShape has no CornerRadius (svx/source/unodraw/unoprov.cxx: ImplGetSvxCustomShapePropertyMap).
    # Its radius is the round-rectangle preset's adjustment: 1/21600 of the shorter side, at most half of it
    # (svx/source/customshapes/EnhancedCustomShapeGeometry.cxx: mso_sptRoundRectangleHandle).
    geom = custom_shape_geometry(shape)
    if geom.get("Type") not in ("rectangle", "round-rectangle"):
        shape.setPropertyValue("CornerRadius", radius)
        return
    size = shape.getSize()
    if radius > 0:
        preset, adjustment = "round-rectangle", min(10800, round(21600 * radius / min(size.Width, size.Height)))
    else:
        preset, adjustment = "rectangle", None
    error = _apply_enhanced_custom_shape_type(shape, preset, adjustment, existing_geom=geom)
    if error is not None:
        raise WriterAgentException(error)


def _try(failed: list[str], name: str, fn: Any) -> None:
    if not uno_write(fn):
        failed.append(name)


def _failed_props_warning(shape: Any, failed_props: list[str]) -> str:
    """Format the warning for properties that could not be applied to *shape*."""
    msg = f"Failed to apply properties: {', '.join(failed_props)}"
    if "text" in failed_props and is_table_shape(shape):
        msg += "; use table_set_cell to edit table cells"
    elif is_group(shape):
        msg += "; edit the shapes inside the group by their own index (such as 2.0) or name"
    return msg


def _fill_color_paints_line(shape: Any) -> bool:
    """True when ``fill_color`` sets the line colour: lines and open polylines have no area to fill."""
    return "LineShape" in shape.getShapeType()


def _text_box_objects(doc: Any, tb_frame: Any) -> tuple[list[str], bool]:
    """``(names, has_struck)`` for a Writer text box or text frame: every object anchored in its text or its table cells, then its top-level tables.

    ``region_shapes`` lists anchored objects only, so the tables come from the frame's own enumeration.
    *has_struck* is True when an anchored object is left out of the names because its deletion is pending.
    """
    tb_text = tb_frame.getText()
    shapes, has_struck = region_shapes(doc, tb_text)
    names = [shape_name(shape) for shape, _anchor in shapes]
    for el in iter_elements(tb_text.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            names.append(shape_name(el))
    return names, has_struck


def _box_table_holds_text(doc: Any, tb_frame: Any) -> bool:
    """True when a table cell inside a Writer text box or text frame holds text."""
    tb_text = tb_frame.getText()
    texts = iter_nested_texts(doc, tb_text, TrackedDeletions(doc).state_at(tb_text))
    next(texts)  # the box's own XText comes first; the rest are cells
    return any(cell.getString().strip() for cell in texts)


def _replace_text_box_text_keeping_objects(tb_frame: Any, text: str) -> None:
    """Replace the text of a Writer text box or text frame without deleting tables or anchored objects in it.

    ``setString`` on the whole box removes its tables (``SwXText::setString``,
    sw/source/core/unocore/unotext.cxx, adds a paragraph at each end so the selection covers them)
    and the objects anchored in its text (pictures, charts, embedded objects, nested frames and
    drawing shapes; ``DelFlyInRange``, sw/source/core/doc/docedt.cxx), so the new text goes into
    the first non-blank run, or the last run of blanks when no run has visible text, keeping that
    run's formatting, and every other run is cleared.
    """
    tb_text = tb_frame.getText()
    # A text box can also hold a table, which has no portions of its own.
    elements = list(iter_elements(tb_text.createEnumeration()))
    paras = [p for p in elements if p.supportsService("com.sun.star.text.Paragraph")]
    portions = [
        (portion, kind)
        for para in paras
        for portion, kind in iter_portions(para.createEnumeration())
        if portion is not None and kind != "Frame"
    ]
    texts = [p for p, kind in portions if kind == "Text" and p.getString()]
    target = next((p for p in texts if p.getString().strip()), texts[-1] if texts else None)
    # A box with a table keeps its last paragraph: LibreOffice loses a table that ends a text box
    # when it saves to ODT. A box with no characters in any run keeps it too, to take the new text.
    droppable = paras if target is not None and len(paras) == len(elements) else paras[:-1]
    text_paras = [para for para in droppable if para.getString()]
    # Clear the other runs first, last to first, while the target still holds only old text.
    # An empty text run is left alone: in a box with one empty paragraph, setString("") on it
    # selects the whole paragraph, which deletes the objects anchored to it
    # (IsSelectFrameAnchoredAtPara, sw/source/core/undo/undobj.cxx).
    for portion, kind in reversed(portions):
        if portion is not target and (kind != "Text" or portion.getString()):
            portion.setString("")
    # Drop the paragraphs this edit emptied, unless an object sits in or on them. This runs
    # before the insert so blank lines inside the new text stay.
    for para in text_paras:
        if (
            not para.getString()
            and not anchors_paragraph_objects(para)
            and not any(kind == "Frame" for _portion, kind in iter_portions(para.createEnumeration()))
        ):
            para.dispose()
    if target is None:
        if text:
            tb_text.insertString(tb_text.getEnd(), text, False)
        return
    # Insert at the target's end, then delete the old characters in front of it. Text inserted at
    # the target's start takes the formatting of the run on its left, and clearing that run
    # afterwards deletes the new text (SwContentIndexReg::Update, sw/source/core/bastyp/index.cxx,
    # moves that run's end past the insert).
    owner = target.getText()
    old = owner.createTextCursorByRange(target.getStart())
    length = len(target.getString())
    owner.insertString(target.getEnd(), text, False)
    go_right(old, length, True)
    old.setString("")


# shape_upsert character-format parameters and the UNO names they write.
_CHAR_KWARG_UNO = (
    ("text_color", "CharColor"),
    ("font_size", "CharHeight"),
    ("font_name", "CharFontName"),
    ("bold", "CharWeight"),
    ("italic", "CharPosture"),
)


def _requested_character_uno_names(kwargs: dict[str, Any]) -> list[str]:
    """UNO ``Char*`` names for the character formats requested in *kwargs*."""
    names: list[str] = []
    for key, uno_name in _CHAR_KWARG_UNO:
        if key == "text_color":
            requested = kwargs.get("text_color") not in (None, "")
        elif key in ("font_size", "font_name"):
            requested = bool(kwargs.get(key))
        else:
            requested = kwargs.get(key) is not None
        if requested:
            names.append(uno_name)
    return names


def _char_props(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        "font_name": kwargs.get("font_name"),
        "font_size_pt": kwargs.get("font_size"),
        "bold": kwargs.get("bold"),
        "italic": kwargs.get("italic"),
        "color": kwargs.get("text_color"),
    }


def _apply_run_character_properties(shape: Any, kwargs: dict[str, Any]) -> list[str]:
    """Apply the character formats requested in *kwargs* to existing runs in *shape*.

    Setting a character property on an ``SvxShape`` updates only paragraph attributes
    (``svx/source/sdr/properties/textproperties.cxx:TextProperties::ItemSetChanged``),
    so runs with their own formatting (``<a:rPr>`` from ``.pptx``) keep it unless the
    write is repeated over them. Colour writes also clear the theme link.
    Empty drawing shapes are skipped so creating a cursor does not clear ``IsEmptyPresObj``.
    A Writer text frame reports each ``Char*`` name that failed on any paragraph, and an
    empty frame reports the requested names as not applied.
    """
    # A Writer shape with TextBox=True keeps its text in an attached Writer TextFrame,
    # where a cursor write acts as a normal Writer edit that changes runs and records
    # a Format redline under the user's author while shape_upsert reports tracked=False.
    # Skip those shapes so Writer text-box runs stay unchanged.
    if shape_is_text_box(shape) or not shape_has_text(shape):
        return []
    is_text_frame = _is_writer_text_frame(shape)
    if not shape.getString():
        # An empty drawing shape has no runs to restyle. The tool formats existing
        # text only, so an empty frame reports the requested format as not applied.
        return _requested_character_uno_names(kwargs) if is_text_frame else []
    char_props = _char_props(kwargs)
    if shape.getShapeType() == "FrameShape":
        # A start-to-end cursor on a Writer frame spans any table inside it and restyles
        # its cells too, so walk only the frame's top-level paragraphs.
        failed: list[str] = []
        seen: set[str] = set()
        for el in iter_elements(shape.createEnumeration()):
            if supports_service(el, "com.sun.star.text.Paragraph"):
                for prop_name, ok in apply_character_properties(el, **char_props).items():
                    if not ok and prop_name not in seen:
                        seen.add(prop_name)
                        failed.append(prop_name)
        return failed if is_text_frame else []
    cursor = shape.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    apply_character_properties(cursor, **char_props)
    return []


def _apply_shape_properties(
    shape: Any,
    kwargs: dict[str, Any],
    *,
    preserve_tb_frame: Any = None,
) -> list[str]:
    """Helper to apply rich formatting properties to a shape. Returns list of failed property names."""
    failed_props: list[str] = []

    # "text" in kwargs (not truthy) so paper-form fills can write "" or keep a Name-only edit.
    if "text" in kwargs and shape_has_text(shape):

        def _apply_text() -> None:
            text_str = "" if kwargs["text"] is None else str(kwargs["text"])
            # Schema already exposes font_size/font_name; explicit font_size opts out of AUTOFIT.
            if not _keeps_text_autogrow(shape, kwargs):
                if kwargs.get("action") == "edit":
                    apply_autofit = ("font_size" not in kwargs) and ("width" in kwargs or "height" in kwargs)
                else:
                    apply_autofit = "font_size" not in kwargs
                _clamp_shape_text_autogrow(shape, apply_autofit=apply_autofit)
            if preserve_tb_frame is not None:
                _replace_text_box_text_keeping_objects(preserve_tb_frame, text_str)
            else:
                set_shape_string(shape, text_str)

        _try(failed_props, "text", _apply_text)
    elif kwargs.get("text") not in (None, ""):
        failed_props.append("text")

    stripped_name = _wanted_name(kwargs)
    if stripped_name and hasattr(shape, "Name"):
        _try(failed_props, "name", lambda: setattr(shape, "Name", stripped_name))

    # Background/Fill Color
    fill_color_set = False
    if kwargs.get("fill_color") not in (None, ""):
        fill_color = kwargs["fill_color"]
        if isinstance(fill_color, str) and fill_color.strip().lower() in ("none", "transparent") and hasattr(shape, "FillStyle"):

            def _clear_fill_color() -> None:
                shape.setPropertyValue("FillStyle", _drawing_enum("FillStyle", "NONE"))

            _try(failed_props, "fill_color", _clear_fill_color)
        else:
            color = parse_color_to_uno_int(fill_color)
            if color is None:
                failed_props.append("fill_color")
            else:
                is_line = _fill_color_paints_line(shape)
                if not is_line:
                    fill_color_set = True

                def _apply_fill_color() -> None:
                    shape.setPropertyValue("LineColor" if is_line else "FillColor", color)
                    clear_complex_color(shape, "LineComplexColor" if is_line else "FillComplexColor")

                _try(failed_props, "fill_color", _apply_fill_color)

    # Fill Style (solid, transparent, etc; ensure fill is visible when fill_color is set)
    if (kwargs.get("fill_style") or fill_color_set) and hasattr(shape, "FillStyle"):

        def _apply_fill_style() -> None:
            style_str = (kwargs.get("fill_style") or "solid").lower()
            if style_str in ("none", "transparent"):
                shape.setPropertyValue("FillStyle", _drawing_enum("FillStyle", "NONE"))
            elif style_str == "solid":
                shape.setPropertyValue("FillStyle", _drawing_enum("FillStyle", "SOLID"))

        _try(failed_props, "fill_style", _apply_fill_style)
    elif kwargs.get("fill_style"):
        failed_props.append("fill_style")

    # Gradient fill
    if kwargs.get("gradient") is not None:
        raw_stops = kwargs["gradient"]
        parsed_stops = [parse_color_to_uno_int(c) for c in raw_stops]
        if len(parsed_stops) < 2 or any(c is None for c in parsed_stops):
            failed_props.append("gradient")
        else:
            rgb_stops = [c for c in parsed_stops if c is not None]
            angle_deg = float(kwargs.get("gradient_angle") or 0)

            def _apply_gradient() -> None:
                stops = tuple(
                    uno.createUnoStruct(
                        "com.sun.star.awt.ColorStop",
                        StopOffset=i / (len(rgb_stops) - 1),
                        StopColor=uno.createUnoStruct(
                            "com.sun.star.rendering.RGBColor",
                            Red=((c >> 16) & 0xFF) / 255.0,
                            Green=((c >> 8) & 0xFF) / 255.0,
                            Blue=(c & 0xFF) / 255.0,
                        ),
                    )
                    for i, c in enumerate(rgb_stops)
                )
                grad = uno.createUnoStruct(
                    "com.sun.star.awt.Gradient2",
                    Style=uno.Enum("com.sun.star.awt.GradientStyle", "LINEAR"),
                    StartColor=rgb_stops[0],
                    EndColor=rgb_stops[-1],
                    Angle=int(angle_deg * 10) % 3600,
                    Border=0,
                    XOffset=0,
                    YOffset=0,
                    StartIntensity=100,
                    EndIntensity=100,
                    StepCount=0,
                    ColorStops=stops,
                )
                shape.setPropertyValue("FillGradient", grad)
                shape.setPropertyValue("FillStyle", _drawing_enum("FillStyle", "GRADIENT"))

            _try(failed_props, "gradient", _apply_gradient)

    if kwargs.get("transparency") is not None:
        _try(failed_props, "transparency", lambda: shape.setPropertyValue("FillTransparence", int(kwargs["transparency"])))

    # Line Color
    if kwargs.get("line_color") not in (None, ""):
        color = parse_color_to_uno_int(kwargs["line_color"])
        if color is None:
            failed_props.append("line_color")
        else:

            def _apply_line_color() -> None:
                shape.setPropertyValue("LineColor", color)
                clear_complex_color(shape, "LineComplexColor")

            _try(failed_props, "line_color", _apply_line_color)

    # Line Width
    if kwargs.get("line_width") is not None:
        _try(failed_props, "line_width", lambda: shape.setPropertyValue("LineWidth", int(kwargs["line_width"])))

    # Line Style (explicit line_style always applies; line_color / line_width only
    # turn an outline on when LineStyle is NONE so DASH outlines stay dashed).
    explicit_line_style = kwargs.get("line_style")
    if (explicit_line_style is not None or kwargs.get("line_color") not in (None, "") or kwargs.get("line_width") is not None) and hasattr(shape, "LineStyle"):
        target_line_style = "NONE" if str(explicit_line_style or "solid").lower() == "none" else "SOLID"

        def _apply_line_style() -> None:
            if explicit_line_style is None and shape.getPropertyValue("LineStyle") != _drawing_enum("LineStyle", "NONE"):
                return
            shape.setPropertyValue("LineStyle", _drawing_enum("LineStyle", target_line_style))

        _try(failed_props, "line_style", _apply_line_style)
    elif explicit_line_style is not None:
        failed_props.append("line_style")

    if kwargs.get("line_transparency") is not None:
        _try(failed_props, "line_transparency", lambda: shape.setPropertyValue("LineTransparence", int(kwargs["line_transparency"])))

    # Line Start / End arrowheads
    for param, prefix in (("line_start", "LineStart"), ("line_end", "LineEnd")):
        marker = kwargs.get(param)
        if marker is not None:
            if not hasattr(shape, f"{prefix}Name"):
                failed_props.append(param)
            else:
                _try(failed_props, param, lambda p=prefix, m=str(marker): _set_arrowhead(shape, p, m))

    # Character properties (font, size, color, bold, italic)
    if _requested_character_uno_names(kwargs):

        def _apply_text_properties() -> None:
            char_props = _char_props(kwargs)
            # A Writer TextFrame has no Char* properties (GetFramePropertyMap,
            # sw/source/core/unocore/unomap1.cxx:786-819); the write belongs on its paragraphs.
            if not _is_writer_text_frame(shape):
                for prop_name, ok in apply_character_properties(shape, **char_props).items():
                    if not ok:
                        failed_props.append(prop_name)
            failed_props.extend(_apply_run_character_properties(shape, kwargs))

        _try(failed_props, "text_properties", _apply_text_properties)

    if kwargs.get("h_align"):

        def _apply_h_align() -> None:
            # BLOCK makes the text area span the shape width so ParaAdjust aligns
            # against the shape edges; RectangleShape and EllipseShape default to
            # CENTER, which centres the text block and ignores left/right
            # (svx/source/svdraw/svdotextdecomposition.cxx: SdrTextObj::impDecomposeBlockTextPrimitive).
            shape.setPropertyValue("TextHorizontalAdjust", _drawing_enum("TextHorizontalAdjust", "BLOCK"))
            shape.setPropertyValue("ParaAdjust", para_adjust_to_uno(kwargs["h_align"]))

        _try(failed_props, "h_align", _apply_h_align)

    if kwargs.get("v_align"):
        _try(
            failed_props,
            "v_align",
            lambda: shape.setPropertyValue("TextVerticalAdjust", _drawing_enum("TextVerticalAdjust", kwargs["v_align"].upper())),
        )

    if kwargs.get("wrap_text") is not None:
        # Only custom shapes read this flag (svx/source/sdr/contact/viewcontactofsdrobjcustomshape.cxx);
        # RectangleShape and EllipseShape primitives pass bWordWrap=false.
        _try(failed_props, "wrap_text", lambda: shape.setPropertyValue("TextWordWrap", bool(kwargs["wrap_text"])))

    if kwargs.get("corner_radius") is not None:
        _try(failed_props, "corner_radius", lambda: _apply_corner_radius(shape, int(kwargs["corner_radius"])))

    # Flips (CustomShapeGeometry MirroredX / MirroredY)
    def _apply_flip(key: str, val: bool) -> None:
        geom_props = [p for p in (shape.getPropertyValue("CustomShapeGeometry") or ()) if p.Name != key]
        geom_props.append(PropertyValue(Name=key, Value=val))
        write_custom_shape_geometry(shape, geom_props)

    if "flip_h" in kwargs or "flip_v" in kwargs:
        if "CustomShape" not in str(shape.getShapeType()):
            for arg in ("flip_h", "flip_v"):
                if arg in kwargs:
                    failed_props.append(arg)
        else:
            for key, arg in (("MirroredX", "flip_h"), ("MirroredY", "flip_v")):
                if arg in kwargs:
                    _try(failed_props, arg, lambda k=key, v=bool(kwargs[arg]): _apply_flip(k, v))

    return failed_props


# A label is centred and wrapped unless the caller says otherwise. LibreOffice leaves a
# CustomShape created through UNO top/start aligned, and unwrapped in Writer and Calc
# (SdrModel::SdrModel sets SdrTextWordWrapItem(false), svx/source/svdraw/svdmodel.cxx:185).
_CUSTOM_SHAPE_TEXT_DEFAULTS: dict[str, Any] = {"h_align": "center", "v_align": "center", "wrap_text": True}

# CustomShape flowchart-* type strings (valid at runtime; omitted from the shape_upsert shape_type description for brevity):
# flowchart-alternate-process, flowchart-card, flowchart-collate, flowchart-connector, flowchart-data,
# flowchart-decision, flowchart-delay, flowchart-direct-access-storage, flowchart-display, flowchart-document,
# flowchart-extract, flowchart-internal-storage, flowchart-magnetic-disk, flowchart-manual-input,
# flowchart-manual-operation, flowchart-merge, flowchart-multidocument, flowchart-off-page-connector,
# flowchart-or, flowchart-predefined-process, flowchart-preparation, flowchart-process, flowchart-punched-tape,
# flowchart-sequential-access, flowchart-sort, flowchart-stored-data, flowchart-summing-junction,
# flowchart-terminator

_CREATE_SHAPE_SHAPE_TYPE_DESC = (
    "Type of shape. "
    "Basic types: rectangle, round-rectangle, ellipse, text, line, connector. "
    "triangle is the isosceles-triangle preset; for your own outline pass shape_type='polygon' with points. "
    "Polygons and symbols: octagon, hexagon, diamond, trapezoid, smiley, heart, sun, moon; "
    "stars (star4, star5, star8, star24); "
    "arrows and callouts (names with -arrow, -arrow-callout, line-callout-1, etc.); "
    "braces and brackets (brace-pair, bracket-pair, left-brace, left-bracket, etc.); "
    "other shapes (cube, ring, cloud-callout, lightning, etc.). "
)

_OUTSIDE_PAGE_WARNING = "Shape is outside the page bounds."
_UNTRACKED_SHAPE_INSERT_WARNING = N_(
    "This shape was inserted directly and is not tracked (Ctrl+Z undoes it). Tell the user."
)
_SHAPE_EDIT_UNTRACKED_WARNING = N_(
    "This shape was changed directly and is not tracked (Ctrl+Z undoes it). Tell the user."
)
_TEXT_FRAME_MIXED_UNTRACKED_WARNING = N_(
    "This text frame's other properties were changed directly and are not tracked (Ctrl+Z undoes them). Tell the user."
)
_SHAPE_DELETE_UNTRACKED_WARNING = N_(
    "This shape was deleted directly and is not tracked (Ctrl+Z undoes it). Tell the user."
)
_GROUP_MEMBER_DELETE_WARNING = N_(
    "LibreOffice records no undo step for deleting a shape inside a group, so this deletion cannot be undone and Ctrl+Z reverts the edit before it. Tell the user."
)
_GROUP_MEMBER_DELETE_UNTRACKED = N_("It is also not a tracked change.")


def _x_follows_text(addr: int | str | None, shape: Any) -> bool:
    """True for a page-level shape anchored as a character: Writer places its x with the text.

    SwXShape::AdjustPositionProperties (sw/source/core/unocore/unodraw.cxx) skips x for these.
    A child of such a group reads the same AnchorType but moves inside the group, so only
    page-level (int) addresses count.
    """
    return isinstance(addr, int) and shape_is_as_character(shape)


def _outside_page(page: Any, shape: Any) -> bool:
    """True when the shape's box spills past the page edges."""
    size = page_size(page)
    if size is None:
        return False  # Tip: Calc sheet draw pages have no size or report 0; skip.
    w, h = size
    pos, size = shape.getPosition(), shape.getSize()
    x, y = getattr(pos, "X", None), getattr(pos, "Y", None)
    sw, sh = getattr(size, "Width", None), getattr(size, "Height", None)
    if not isinstance(x, int) or not isinstance(y, int) or not isinstance(sw, int) or not isinstance(sh, int):
        return False
    return x < 0 or y < 0 or x + sw > w or y + sh > h


_ARROWHEAD_PROPERTIES: dict[str, Any] = {
    "line_start": {
        "type": "string",
        "enum": ["none", "arrow"],
        "description": "Arrowhead at the start of a line or connector ('none' clears).",
    },
    "line_end": {
        "type": "string",
        "enum": ["none", "arrow"],
        "description": "Arrowhead at the end of a line or connector ('none' clears).",
    },
}

_GLUE_SIDE_PROPERTIES: dict[str, Any] = {
    "start_side": {"type": "string", "enum": list(GLUE_SIDES), "description": "StartGluePointIndex side. Omit to auto-route."},
    "end_side": {"type": "string", "enum": list(GLUE_SIDES), "description": "EndGluePointIndex side. Omit to auto-route."},
}


class UpsertShape(_AnyDocumentShapeTool):
    name: str | None = "shape_upsert"
    description: str = (
        "Create or edit a shape on a page. Returns a dict with `name` (the assigned or existing shape Name; "
        "empty when editing an unnamed shape), `index`, `page`, and `bbox` when readable. "
        "When filling a paper-form blank on Draw/Impress, edit by shape Name from the shape tree — draw-page index shifts when "
        "other shapes sit between fields. On Writer/Draw/Impress, check page info for paper size, margins, and printable area. "
        "Polygon example: action='create', shape_type='polygon', "
        "points=[[0, 0], [5000, 0], [2500, 4000]], origin='page', fill_color='#FF6600', line_style='none'."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "edit"], "description": "Action to perform: 'create' a new shape, or 'edit' an existing one."},
            "index": {
                "type": ["integer", "string"],
                "description": '0-based index of the shape on the page, or a dotted group path such as "2.0.1" (edit: pass index or name)',
            },
            "name": {
                "type": "string",
                "description": "Shape Name. Edit: look up by Name when index is omitted; with index, renames (must be unused on the page). Create: optional unique Name; when omitted a unique Name is assigned and returned as `name`.",
            },
            "page": DRAW_PAGE_PROPERTY,
            "shape_type": {"type": "string", "description": _CREATE_SHAPE_SHAPE_TYPE_DESC + " (required only for action='create')"},
            "x": {"type": "integer", "description": "X position, 1/100 mm (required for action='create' unless points is passed)"},
            "y": {"type": "integer", "description": "Y position, 1/100 mm (required for action='create' unless points is passed)"},
            "width": {"type": "integer", "description": "Width, 1/100 mm (required for action='create' unless points is passed; negative values are allowed, and for lines and connectors x,y is the start point)"},
            "height": {"type": "integer", "description": "Height, 1/100 mm (required for action='create' unless points is passed; negative values are allowed, and for lines and connectors x,y is the start point)"},
            "points": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "description": (
                    "Corner [x, y] pairs in 1/100 mm for polygon (and line) shapes; replaces x, y, width and height, "
                    "and uses the same origin as x/y (Writer default 'margin' is inside the margins; pass origin='page' for paper-edge coordinates)."
                ),
            },
            "closed": {"type": "boolean", "description": "polygon only: true (default) closes the outline, false draws an open line. Create only."},
            "origin": {
                "type": "string",
                "enum": ["margin", "page"],
                "description": (
                    "Writer: 'margin' (default) puts (0,0) at the top-left of the printable area inside the margins, "
                    "'page' puts (0,0) at the paper corner. Draw and Impress always measure from the paper corner. "
                    "Applies to both x/y and points. Create only."
                ),
            },
            "z": {
                "type": ["string", "integer"],
                "description": "Stacking slot among the shape's siblings: 'front', 'back', or a 0-based position; the other shapes shift. In Writer, integer slots count hidden text-box frames (the returned index does not); 'front' and 'back' always work.",
            },
            "flip_h": {"type": "boolean", "description": "Mirror a preset shape horizontally in place (custom shapes only)."},
            "flip_v": {"type": "boolean", "description": "Mirror a preset shape vertically in place (custom shapes only)."},
            "text": {"type": "string", "description": "Text content"},
            "fill_color": color_param("Fill color. Hex (#FF0000) or name (red)"),
            "fill_style": {"type": "string", "enum": ["solid", "transparent", "none"], "description": "Fill style"},
            "gradient": {
                "type": "array",
                "items": color_param("Gradient stop color"),
                "description": "Two or more colours for a linear gradient fill, evenly spaced",
            },
            "gradient_angle": {"type": "number", "description": "Gradient direction in degrees."},
            "transparency": {"type": "integer", "description": "Fill transparency in percent (0 opaque, 100 invisible)."},
            "line_color": color_param("Line border color"),
            "line_width": {"type": "integer", "description": "Line width, 1/100 mm"},
            "line_style": {
                "type": "string",
                "enum": ["solid", "none"],
                "description": (
                    "Outline style: sets UNO LineStyle ('solid' or 'none'). 'none' sets LineStyle=NONE to remove the "
                    "stroke/outline even when line_color or line_width is passed (those properties may still be stored "
                    "on the shape, but no outline is drawn). Without line_style, line_color and line_width turn on a "
                    "solid outline only when the shape has none, leaving existing dashed outlines dashed. "
                    "Touching fill-only polygons can still show thin anti-aliasing seams in LibreOffice; "
                    "to close seams between adjacent faces, match line_color to fill_color with a thin line_width (e.g. 15-20)."
                ),
            },
            "line_transparency": {"type": "integer", "description": "Line transparency in percent (0 opaque, 100 invisible)."},
            **_ARROWHEAD_PROPERTIES,
            "text_color": color_param("Text character color"),
            "font_size": {"type": "number", "description": "Optional. Omit for TextFitToSize AUTOFIT (auto-size to the shape box); that is usually correct. Only set a point size when you need a specific fixed size."},
            "font_name": {"type": "string", "description": "Font family name"},
            "bold": {"type": "boolean", "description": "Bold text (false removes bold)."},
            "italic": {"type": "boolean", "description": "Italic text (false removes italic)."},
            "h_align": {
                "type": "string",
                "enum": ["left", "center", "right", "justify"],
                "description": "Horizontal text alignment inside the shape. Custom shapes, rectangle and ellipse default to center.",
            },
            "v_align": {
                "type": "string",
                "enum": ["top", "center", "bottom"],
                "description": "Vertical text alignment inside the shape. Custom shapes, rectangle and ellipse default to center.",
            },
            "wrap_text": {
                "type": "boolean",
                "description": "Wrap text at the shape width (on by default). Text boxes (text) always wrap.",
            },
            "corner_radius": {"type": "integer", "description": "Corner radius, 1/100 mm. Only for rectangle and round-rectangle."},
            "rotation_angle": {"type": "number", "description": "Rotation in degrees, counter-clockwise on screen, about rotation_origin."},
            "rotation_origin": {
                "type": ["string", "array"],
                "items": {"type": "number"},
                "description": (
                    "Point the shape turns about: 'center' (default), 'top_left' (the shape's own top-left corner), "
                    "or an [x, y] point in the same coordinates as x and y. "
                    "Must be 'center' on a flipped preset or on a shape anchored as a character."
                ),
            },
        },
        "required": ["action"],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        # Run ToolBase.validate first for the schema type and enum checks; this override adds cross-parameter rules.
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"

        action = arguments.get("action")
        has_points = "points" in arguments
        if has_points:
            if any(k in arguments for k in ("x", "y", "width", "height")):
                return False, "Parameter 'points' replaces x, y, width and height; do not pass both."
            pts = arguments["points"]
            if not isinstance(pts, (list, tuple)) or len(pts) < 2:
                return False, "Parameter 'points' requires at least 2 [x, y] pairs."
            for pt in pts:
                if not isinstance(pt, (list, tuple)) or len(pt) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pt):
                    return False, "Each entry in 'points' must be a 2-number [x, y] pair."

        if action == "create":
            if "shape_type" not in arguments:
                return False, "Parameter 'shape_type' is required when action is 'create'"
            shape_type = str(arguments["shape_type"])
            short_type = shape_type.rsplit(".", 1)[-1]
            if "closed" in arguments and shape_type != "polygon":
                return False, "Parameter 'closed' is only supported for shape_type='polygon'"
            if shape_type == "polygon" or short_type in ("PolyPolygonShape", "PolyLineShape"):
                if not has_points:
                    return False, f"Parameter 'points' is required for shape_type '{shape_type}'"
                is_closed = bool(arguments.get("closed", True)) if shape_type == "polygon" else (short_type == "PolyPolygonShape")
                if is_closed and len(arguments["points"]) < 3:
                    return False, "A closed polygon requires at least 3 [x, y] points."
            elif has_points:
                if not _is_point_shape(shape_type):
                    return False, f"Parameter 'points' is only supported for polygon and line shapes, not '{shape_type}'"
            else:
                for r in ("x", "y", "width", "height"):
                    if r not in arguments:
                        return False, f"Parameter '{r}' is required when action is 'create'"
        elif action == "edit":
            if "index" not in arguments and not _wanted_name(arguments):
                return False, "Parameter 'index' or 'name' is required when action is 'edit'"
            for create_only in ("origin", "closed"):
                if create_only in arguments:
                    return False, f"Parameter '{create_only}' is only supported when action is 'create'"

        if "z" in arguments:
            z = arguments["z"]
            if isinstance(z, bool) or (isinstance(z, int) and z < 0) or (isinstance(z, str) and z not in ("front", "back")) or not isinstance(z, (int, str)):
                return False, "Parameter 'z' must be 'front', 'back', or a non-negative integer"

        for t_param in ("transparency", "line_transparency"):
            if t_param in arguments:
                tv = arguments[t_param]
                if isinstance(tv, bool) or not isinstance(tv, int) or not (0 <= tv <= 100):
                    return False, f"Parameter '{t_param}' must be an integer between 0 and 100"

        if "gradient" in arguments:
            grad = arguments["gradient"]
            if not isinstance(grad, (list, tuple)) or len(grad) < 2:
                return False, "Parameter 'gradient' requires at least 2 colors"
            if str(arguments.get("fill_style") or "").lower() in ("none", "transparent"):
                return False, "Cannot combine 'gradient' with fill_style='none' or 'transparent'"
        elif "gradient_angle" in arguments:
            return False, "Parameter 'gradient_angle' requires 'gradient'"

        ro = arguments.get("rotation_origin")
        if ro is not None:
            if arguments.get("rotation_angle") is None:
                return False, "Parameter 'rotation_origin' requires 'rotation_angle'."
            if isinstance(ro, str):
                if ro not in ("center", "top_left"):
                    return False, "Parameter 'rotation_origin' must be 'center', 'top_left' or an [x, y] pair"
            elif not isinstance(ro, (list, tuple)) or len(ro) != 2 or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in ro):
                return False, "Parameter 'rotation_origin' must be 'center', 'top_left' or an [x, y] pair"
            if action == "create" and ro != "center" and (arguments.get("flip_h") or arguments.get("flip_v")):
                return False, "Non-'center' rotation_origin cannot be combined with flip_h or flip_v."

        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        with WriterCompoundUndo(ctx.doc, _("WriterAgent: Shape")):
            return _execute_upsert_shape(ctx, **kwargs)


# The property holding each fill style's own data. LibreOffice clears it when FillStyle changes
# (CleanupFillProperties, svx/source/sdr/properties/properties.cxx), so Undo writes it back
# after FillStyle. Not FILL_STYLE_PROPS: that table also decides what shape cloning copies,
# and it leaves pictures out.
_FILL_DATA_PROPS = {"gradient": "FillGradient", "hatch": "FillHatch", "bitmap": "FillBitmap"}
_EDIT_KWARG_PROPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("fill_style", ("FillStyle",)),
    ("gradient", ("FillGradient", "FillStyle")),
    ("transparency", ("FillTransparence",)),
    ("line_color", ("LineColor", "LineComplexColor", "LineStyle")),
    ("line_width", ("LineWidth", "LineStyle")),
    ("line_style", ("LineStyle",)),
    ("line_transparency", ("LineTransparence",)),
    # The arrowhead is its polygon. Its name is not written back: LibreOffice makes up a name
    # per polygon, and by Redo that name can belong to another arrowhead.
    ("line_start", ("LineStart", "LineStartWidth")),
    ("line_end", ("LineEnd", "LineEndWidth")),
    ("text", ("TextAutoGrowHeight", "TextAutoGrowWidth", "TextFitToSize")),
    # A colour write also clears the theme link, which restoring CharColor alone would not bring back.
    ("text_color", ("CharColor", "CharColorTheme")),
    ("font_size", ("CharHeight",)),
    ("font_name", ("CharFontName",)),
    ("bold", ("CharWeight",)),
    ("italic", ("CharPosture",)),
    ("h_align", ("TextHorizontalAdjust", "ParaAdjust")),
    ("v_align", ("TextVerticalAdjust",)),
    ("wrap_text", ("TextWordWrap",)),
    ("z", ("ZOrder",)),
)
_GEOM_EDIT_KEYS = ("x", "y", "width", "height", "rotation_angle", "points")


def _edit_undo_props(kwargs: dict[str, Any], shape: Any) -> tuple[str, ...]:
    """Return the UNO property names that an ``action='edit'`` call may mutate on *shape*."""
    props: list[str] = []

    def add(*names: str) -> None:
        for n in names:
            if n not in props:
                props.append(n)

    if "index" in kwargs and _wanted_name(kwargs):
        add("Name")
    if kwargs.get("fill_color") not in (None, ""):
        # fill_color="none" writes FillStyle on line shapes too.
        add(*(("LineColor", "LineComplexColor") if _fill_color_paints_line(shape) else ("FillColor", "FillComplexColor")), "FillStyle")
    for key, names in _EDIT_KWARG_PROPS:
        if key in kwargs and (key == "text" or kwargs[key] not in (None, "")):
            add(*names)
    if "FillStyle" in props:
        fill_data = _FILL_DATA_PROPS.get(fill_style_kind(_read_undo_prop(shape, "FillStyle")))
        if fill_data is not None:
            add(fill_data)
    if kwargs.get("corner_radius") is not None:
        add("CustomShapeGeometry" if custom_shape_geometry(shape).get("Type") in ("rectangle", "round-rectangle") else "CornerRadius")
    if "flip_h" in kwargs or "flip_v" in kwargs:
        add("CustomShapeGeometry")
    if any(k in kwargs for k in (*_GEOM_EDIT_KEYS, "text")):
        if _is_point_shape(shape.getShapeType()) and any(k in kwargs for k in _GEOM_EDIT_KEYS):
            # The angle goes before the points, because writing it turns them.
            add("RotateAngle", "PolyPolygon")
        # Writing Transformation back re-routes no connector, and in Writer it leaves the anchor
        # offsets where they were, so the box goes through XShape. A turn moves the box, so the
        # angle is written first.
        if "text" in kwargs and _keeps_text_autogrow(shape, kwargs):
            # Restoring the text brings a growing box's height back; writing Size back while
            # AutoGrow is on raises TextMinimumFrameHeight (SdrTextObj::AdaptTextMinSize).
            add("RotateAngle", "Position")
        else:
            add("RotateAngle", "Size", "Position")
    return tuple(props)


def _read_undo_prop(shape: Any, name: str) -> Any:
    if name == "Name":
        return uno_read(lambda: str(shape.Name or ""), MISSING_PROP)
    return read_object_value(shape, name)


def _complex_color_changed(old: Any, new: Any, base_changed: bool) -> bool:
    if (old is None) != (new is None):
        return True
    if old is None and new is None:
        return False
    # Two non-null XComplexColor values are UNO interface proxies that compare unequal on
    # every read, so let the companion RGB colour (FillColor / LineColor) decide.
    return base_changed


def _record_shape_edit_undo(
    doc: Any,
    um: Any,
    shape_ref: Any,
    shape: Any,
    undo_props: tuple[str, ...],
    before_props: dict[str, Any],
    before_text: tuple[Any, ...] | None,
    after_ref: Any,
    box_before: tuple[int, int] | None,
) -> None:
    """Compare *shape* before/after an edit and record one undo step when anything changed.

    Separate from ``edit_with_property_undo`` because a shape edit also restores rich text,
    compares complex colours that never compare equal, and writes geometry (points, angle,
    size, position) after the text. It uses the edited shape while it is on the page, and
    looks it up by name or address after a delete and undo, so a shape deleted since the
    edit is not written to.
    """
    after_props = {p: _read_undo_prop(shape, p) for p in undo_props}
    after_geom = shape_geometry(shape) if box_before is not None else None
    box_after = (after_geom["x"], after_geom["y"]) if after_geom is not None else None
    changed_names: set[str] = set()
    undo_pairs: list[tuple[str, Any]] = []
    redo_pairs: list[tuple[str, Any]] = []

    for prop in undo_props:
        old = before_props[prop]
        new = after_props[prop]
        if old is MISSING_PROP or new is MISSING_PROP:
            continue
        if prop == "FillComplexColor":
            if not _complex_color_changed(old, new, "FillColor" in changed_names):
                continue
        elif prop == "LineComplexColor":
            if not _complex_color_changed(old, new, "LineColor" in changed_names):
                continue
        elif prop == "FillBitmap":
            # Each read is a new object that compares unequal. The picture is lost only when
            # FillStyle changes, so FillStyle decides.
            if "FillStyle" not in changed_names:
                continue
        elif new == old:
            continue
        changed_names.add(prop)
        undo_pairs.append((prop, old))
        redo_pairs.append((prop, new))

    after_text = snapshot_edit_text(shape) if before_text is not None else None
    text_changed = before_text is not None and after_text != before_text
    if not undo_pairs and not text_changed:
        return

    # Write geometry after text restore so text layout does not shift bounds.
    geo_props = frozenset({"PolyPolygon", "RotateAngle", "Size", "Position"})
    undo_pre = tuple((k, v) for k, v in undo_pairs if k not in geo_props)
    undo_geo = tuple((k, v) for k, v in undo_pairs if k in geo_props)
    redo_pre = tuple((k, v) for k, v in redo_pairs if k not in geo_props)
    redo_geo = tuple((k, v) for k, v in redo_pairs if k in geo_props)

    renamed = "Name" in changed_names
    # Undo and Redo look the shape up as it stands when they run: after_ref holds its edited
    # name, address and ordinals, shape_ref the original ones. SvxShape::setName records its
    # own native Rename step inside WriterCompoundUndo, so Name may already have flipped when
    # this action runs; a rename therefore tries both references.
    undo_refs = (after_ref, shape_ref) if renamed else (after_ref,)
    redo_refs = (shape_ref, after_ref) if renamed else (shape_ref,)

    def _apply(
        refs: tuple[Any, ...],
        pre_pairs: tuple[tuple[str, Any], ...],
        text_snap: tuple[Any, ...] | None,
        geo_pairs: tuple[tuple[str, Any], ...],
        box: tuple[int, int] | None,
    ) -> None:
        live = None
        for ref in refs:
            live = resolve_live_shape(doc, ref)
            if live is not None:
                break
        if live is None:
            return
        for pname, pval in pre_pairs:
            write_shape_property(live, pname, pval)
        if text_snap is not None:
            restore_edit_text(doc, live, text_snap)
        for pname, pval in geo_pairs:
            write_shape_property(live, pname, pval)
            # A flipped custom shape stores a mirrored angle (SdrObjCustomShape::NbcRotate,
            # svx/source/svdraw/svdoashp.cxx:1565-1607), and the mirroring is its own inverse,
            # so writing the value read back gives the recorded angle.
            if pname == "RotateAngle":
                back = live.getPropertyValue("RotateAngle")
                if back != pval:
                    write_shape_property(live, pname, back)
        if box is not None:
            _apply_box(live, box[0], box[1])
        if geo_pairs:
            _resync_writer_connectors_for(doc, resolve_live_page(doc, after_ref.page), [live], restyle=False)

    add_undo_action(
        um,
        _("Edit shape"),
        partial(_apply, undo_refs, undo_pre, before_text if text_changed else None, undo_geo, box_before),
        partial(_apply, redo_refs, redo_pre, after_text if text_changed else None, redo_geo, box_after),
    )


def _record_shape_inserts(ctx: ToolContext, title: str, shapes: Sequence[Any]) -> None:
    """Add the undo entries for new shapes in Draw, Impress and Calc; Writer records its own."""
    if is_writer(ctx.doc):
        return
    um = ctx.doc.getUndoManager()
    for shape in shapes:
        add_shape_insert_undo(um, title, shape)


def _unrecorded_insert(doc: Any) -> contextlib.AbstractContextManager[Any]:
    """Lock recording while a new shape is built outside Writer.

    Draw, Impress and Calc record nothing for the insert itself, only the Name,
    and an entry that takes the Name off would leave the shape on the page.
    """
    return contextlib.nullcontext() if is_writer(doc) else UndoLock(doc)


def _execute_upsert_shape(
    ctx: ToolContext,
    *,
    inserted: list[Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one create or edit.

    A new shape is appended to *inserted* for the caller to record; without the
    list its undo entry is added here.
    """
    if kwargs["action"] != "create":
        return _run_upsert_shape(ctx, inserted=[], **kwargs)
    shapes: list[Any] = [] if inserted is None else inserted
    with _unrecorded_insert(ctx.doc):
        result = _run_upsert_shape(ctx, inserted=shapes, **kwargs)
    if inserted is None and result["status"] == "ok":
        _record_shape_inserts(ctx, _("WriterAgent: Shape"), shapes)
    return result


def _run_upsert_shape(
    ctx: ToolContext,
    *,
    inserted: list[Any],
    taken_names: set[str] | None = None,
    invalidate: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one create or edit.

    *taken_names* is a caller-owned page-name cache that this function keeps
    current; ``invalidate=False`` means the caller repaints Writer once after
    the batch.
    """
    action = kwargs["action"]
    bridge = DrawBridge(ctx.doc)
    page, actual_idx = bridge.resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

    if action == "create":
        writer = is_writer(ctx.doc)
        origin = kwargs.get("origin")
        if origin == "margin" and not writer:
            return make_tool_error(
                "origin='margin' is only supported in Writer; Draw, Impress and Calc always use 'page'.",
                code="INVALID_PARAM",
                parameter="origin",
            )
        relation = _ORIGIN_RELATION[origin or ("margin" if writer else "page")]

        # Without this check, an explicit duplicate name would undo the
        # page-unique Name guarantee that auto-naming relies on.
        wanted_name = _wanted_name(kwargs)
        if wanted_name and wanted_name in (taken_names if taken_names is not None else page_shape_names(page)):
            return _name_taken_error(wanted_name)

        type_map = {"text": "TextShape", "line": "LineShape", "connector": "ConnectorShape"}
        raw_input_type = str(kwargs["shape_type"])
        shape_type_raw = _PRESET_ALIASES.get(raw_input_type, raw_input_type)

        custom_shape_type: str | None = None
        if shape_type_raw == "polygon":
            uno_type = "PolyPolygonShape" if kwargs.get("closed", True) else "PolyLineShape"
        elif shape_type_raw in type_map:
            uno_type = type_map[shape_type_raw]
        elif "." in shape_type_raw or shape_type_raw.endswith("Shape"):
            uno_type = shape_type_raw
        else:
            # Fallback to CustomShape for presets like 'rectangle', 'ellipse', 'octagon', 'smiley', 'heart'
            uno_type = "CustomShape"
            custom_shape_type = shape_type_raw

        points = kwargs.get("points")
        if points is not None:
            xs = [int(pt[0]) for pt in points]
            ys = [int(pt[1]) for pt in points]
            x, y = min(xs), min(ys)
            width, height = max(xs) - x, max(ys) - y
        else:
            x, y, width, height = kwargs["x"], kwargs["y"], kwargs["width"], kwargs["height"]
            # Non-point shapes normalize negative spans to top-left + positive size.
            # LineShape keeps the signed size so LibreOffice preserves start->end direction.
            if not _is_point_shape(uno_type):
                x, y, width, height = normalize_negative_span(x, y, width, height)

        position = Point(x, y)
        size = Size(width, height)

        log.debug("shape_upsert (create) branch: raw=%r resolved_uno=%r is_custom_catalog=%s catalog_name=%r", shape_type_raw, uno_type, custom_shape_type is not None, custom_shape_type)

        try:
            shape = create_shape(ctx.doc, page, uno_type, position, size, custom_shape_type=custom_shape_type, writer=writer)
        except DrawError as e:
            return format_error_payload(e)

        try:
            if writer:
                _try_writer_at_page_shape_finalize(shape, actual_idx, relation)
                _try_writer_reapply_position_after_anchor(shape, position, size)

            if custom_shape_type:
                geometry_error = _apply_enhanced_custom_shape_type(shape, custom_shape_type)
                if geometry_error or custom_geometry_is_empty(custom_shape_geometry(shape)):
                    remove_shapes(page, [shape], doc=ctx.doc)
                    if geometry_error:
                        return make_tool_error(
                            f"Failed to apply shape_type {raw_input_type!r}: {geometry_error}",
                            code="INVALID_PARAM",
                            parameter="shape_type",
                        )
                    return make_tool_error(
                        f"Unknown shape_type {raw_input_type!r}; triangle is isosceles-triangle; "
                        "for your own outline pass shape_type='polygon' with points.",
                        code="INVALID_PARAM",
                        parameter="shape_type",
                    )

                # LibreOffice's own drawing tool turns this off (sd/source/ui/func/fuconcs.cxx: SetAttributes).
                # Left on, the first text written later resizes the box to the text.
                _clamp_shape_text_autogrow(shape, apply_autofit=False)
            elif not writer and shape.getShapeType() == _TEXT_SHAPE_TYPE:
                # LibreOffice shrinks a newly added empty TextShape to one line while AutoGrow is on.
                # Re-applying setSize after page.add (at least one line) also stores the requested
                # height as the box's minimum (SdrTextObj::AdaptTextMinSize,
                # svx/source/svdraw/svdotext.cxx:460) while leaving AutoGrow on when no text is
                # given; when text is passed, _apply_text turns AutoGrow off.
                shape.setSize(Size(width, max(height, shape.getSize().Height)))

            if points is not None:
                _write_points(shape, points, doc=ctx.doc)
            elif uno_type.endswith("ConnectorShape"):
                # setPosition and setSize leave a new connector at zero size
                # (SdrEdgeObj::NbcSetSnapRect, svx/source/svdraw/svdoedge.cxx), and LibreOffice drops
                # empty connectors when opening saved .odt, .ods, .odp or .odg files
                # (SdXMLConnectorShapeContext::startFastElement, xmloff/source/draw/ximpshap.cxx).
                shape.setPropertyValue("StartPosition", Point(kwargs["x"], kwargs["y"]))
                shape.setPropertyValue("EndPosition", Point(kwargs["x"] + kwargs["width"], kwargs["y"] + kwargs["height"]))
                if writer:
                    # Switch upright connectors to LINE and write their track back before
                    # _apply_shape_properties so .docx export keeps them vertical while the final
                    # position re-apply preserves origin='margin' (see _sync_writer_connector).
                    shape.getPropertyValue("BoundRect")
                    if _runs_upright(shape):
                        shape.setPropertyValue("EdgeKind", _drawing_enum("ConnectorType", "LINE"))
                        shape.getPropertyValue("BoundRect")
                        poly = shape.getPropertyValue("PolyPolygonBezier")
                        if poly is not None and poly.Coordinates:
                            shape.setPropertyValue("PolyPolygonBezier", poly)
            props = {**_CUSTOM_SHAPE_TEXT_DEFAULTS, **kwargs} if custom_shape_type else kwargs
            failed_props = _apply_shape_properties(shape, props)
            shape_name = ensure_shape_name(page, shape, names=taken_names)
            if taken_names is not None:
                taken_names.add(shape_name)
            # setString can still resize Writer AT_PAGE custom shapes; points already place a
            # polygon exactly (_write_points), so the box is not re-applied.
            if writer and points is None:
                _try_writer_reapply_position_after_anchor(shape, position, size)
            if points is None and _is_line_shape_type(uno_type) and (width < 0 or height < 0):
                # Once a LineShape is on the page, setSize with a negative span rescales/flips
                # relative to its existing box (and Writer ignores negative direction), so
                # endpoints must go through PolyPolygon instead.
                _write_points(shape, ((x, y), (x + width, y + height)), doc=ctx.doc)
            _apply_rotation(shape, kwargs, failed_props, is_create=True)
            if writer and invalidate:
                _try_writer_invalidate_and_pump(ctx.doc)
            shape_count_after = page.getCount()
            shape_index = _apply_z(shape, kwargs["z"]) if "z" in kwargs else shape_count_after - 1
        except Exception:
            # Remove the half-built shape; execute_safe reports the error (or disposal).
            try:
                remove_shapes(page, [shape], doc=ctx.doc)
            except Exception:
                log.debug("remove half-built shape failed", exc_info=True)
            raise

        log.debug("shape_upsert (create): page=%s shape=%s shape_type=%s is_custom=%s", actual_idx, shape_index, shape_type_raw, custom_shape_type is not None)

        result: dict[str, Any] = {
            "status": "ok",
            "action": "create",
            "message": f"Created {shape_type_raw}",
            "index": shape_index,
            "page": actual_idx,
            "name": shape_name,
            "shape_count_after": shape_count_after,
        }
        bbox = shape_bbox(shape, writer=writer)
        if bbox is not None:
            result["bbox"] = bbox
        if custom_shape_type:
            result["custom_shape_engine"] = _ENHANCED_CUSTOM_SHAPE_ENGINE
            result["geometry_applied"] = True
        if failed_props:
            result["warnings"] = [_failed_props_warning(shape, failed_props)]
        if _outside_page(page, shape):
            result["warnings"] = result.get("warnings", []) + [_OUTSIDE_PAGE_WARNING]

        flag_untracked(result, ctx.doc, _(_UNTRACKED_SHAPE_INSERT_WARNING))
        # The object itself, because a proxy fetched by index can come back detached (_live_shape).
        inserted.append(shape)
        return result

    if action == "edit":
        # Index is fragile for peer "fill field X"; Name from shape_get_tree stays stable
        # when non-fields sit between boxes. Index wins when both are passed, and then
        # name is the new Name (a rename), not a lookup key.
        if "index" in kwargs:
            shape_idx, shape, parent, find_err = find_shape_on_page(page, index=kwargs["index"])
            if find_err:
                return make_tool_error(find_err)
            assert shape is not None and parent is not None
        else:
            # _lookup_ref is the shared not-found path (also used by shape_delete): an unknown
            # Name returns details.available (the page's shape Names, capped) plus similar, so
            # the model can retry with a real Name instead of guessing.
            shape_idx, shape, parent, err_res = _lookup_ref(page, kwargs.get("name") or "", by_name=True)
            if err_res is not None:
                return err_res
            assert shape is not None and parent is not None
        assert shape_idx is not None

        # Without this check, renaming by index to an existing name would
        # create a duplicate on the page.
        old_name = str(shape.Name or "").strip()
        new_name = _wanted_name(kwargs)
        if "index" in kwargs and new_name and new_name != old_name and new_name in (taken_names if taken_names is not None else page_shape_names(page)):
            return _name_taken_error(new_name)

        has_pos = "x" in kwargs or "y" in kwargs
        has_size = "width" in kwargs or "height" in kwargs
        shape_type = shape.getShapeType()
        is_line = _is_line_shape_type(shape_type)
        writer = is_writer(ctx.doc)
        is_text_frame = _is_writer_text_frame(shape)

        if (has_pos or has_size or kwargs.get("rotation_angle") is not None) and shape_type == "FrameShape":
            # SwXFrame::getPosition throws "position cannot be determined with this method"
            # (sw/source/core/unocore/unoframe.cxx:3123-3126); SwXTextFrame, SwXTextGraphicObject,
            # and SwXTextEmbeddedObject inherit SwXFrame and are not draw-shape geometry targets.
            if is_text_frame:
                frame_label = old_name or str(shape_idx)
                return make_tool_error(
                    f"'{frame_label}' is a Writer text frame, not a drawing shape, so shape_upsert cannot move, resize, or rotate it. "
                    "Resize it with frame_set_properties width_mm/height_mm (textframes toolset; millimetres, not 1/100 mm). "
                    "Its position is set only through its anchor and orientation, and it cannot be rotated.",
                    code="TEXT_FRAME_OBJECT",
                    frame_name=old_name or None,
                )
            if (has_pos or has_size) and is_graphic(shape):
                pic_label = old_name or str(shape_idx)
                return make_tool_error(
                    f"'{pic_label}' is a Writer picture, not a drawing shape, so shape_upsert cannot move or resize it. "
                    "Edit it with image_set_properties (images toolset; width_mm/height_mm in millimetres, "
                    "anchor_type, hori_orient, vert_orient).",
                    code="TEXT_GRAPHIC_OBJECT",
                    image_name=old_name or None,
                )
            if (has_pos or has_size) and _is_writer_embedded(shape):
                emb_label = old_name or str(shape_idx)
                return make_tool_error(
                    f"'{emb_label}' is a Writer embedded object, not a drawing shape, so shape_upsert cannot move or resize it. "
                    "Its position is set only through its anchor and orientation.",
                    code="TEXT_EMBEDDED_OBJECT",
                    object_name=old_name or None,
                )

        cur_pos = shape.getPosition() if (has_pos or has_size) else None
        # Rotated shapes, flipped custom shapes, and custom shapes this edit flips can shift
        # their unrotated top-left across geometry writes (MirroredY turns maGeo by 180 deg in
        # SdrObjCustomShape::NbcMirror, svx/source/svdraw/svdoashp.cxx:1624-1628, while
        # RotateAngle reads GetObjectRotation() at svx/source/unodraw/unoshap2.cxx:1795-1801).
        # Keep the unrotated box for the realign step and for Undo/Redo.
        realign = shape_geometry(shape) if cur_pos is not None or kwargs.get("rotation_angle") is not None else None
        if realign is not None and "rotation_angle" not in realign and (
            not (_is_flipped_custom_shape(shape) or (custom_shape_geometry(shape) and (kwargs.get("flip_h") or kwargs.get("flip_v"))))
            or shape_is_as_character(shape)
        ):
            realign = None
        cur_x = realign["x"] if realign is not None else (cur_pos.X if cur_pos is not None else 0)
        cur_y = realign["y"] if realign is not None else (cur_pos.Y if cur_pos is not None else 0)
        new_x = "x" in kwargs and cur_pos is not None and kwargs["x"] != cur_x
        # A negative width shifts a box's x left (normalize_negative_span); a line only changes direction.
        negative_width = not is_line and kwargs.get("width", 0) < 0
        if (new_x or negative_width) and _x_follows_text(shape_idx, shape):
            return make_tool_error(
                "Shape %s is anchored as a character, so its x follows the text and cannot be set. "
                "%s; y is the offset of its top from the text baseline."
                % (shape_idx, "Omit x" if new_x else "Pass a positive width"),
                code="INVALID_PARAM",
                parameter="x" if new_x else "width",
            )
        err = _rotation_origin_error(shape, kwargs, shape_idx)
        if err is not None:
            return err

        if "points" in kwargs and not _is_point_shape(shape.getShapeType()):
            return make_tool_error(
                f"Parameter 'points' is only supported on polygon and line shapes, not {shape.getShapeType()!r}.",
                code="INVALID_PARAM",
                parameter="points",
            )

        um = unlocked_undo_manager(ctx.doc)
        undo_props: tuple[str, ...] = ()
        before_props: dict[str, Any] = {}
        before_text: tuple[Any, ...] | None = None
        shape_ref: Any = None
        if um is not None:
            shape_ref = capture_shape_ref(page, actual_idx, shape, shape_idx)
            undo_props = _edit_undo_props(kwargs, shape)
            before_props = {p: _read_undo_prop(shape, p) for p in undo_props}
            # Writer records text-box and text-frame text itself, as ordinary frame text.
            # If snapshot_edit_text runs on a TextFrame, Writer's own undo and restore_edit_text
            # both run and restore an extra copy of the last paragraph (and snapshot_edit_text
            # fails with AttributeError on a TextTable, while restore_edit_text drops tables and
            # anchored objects on Undo).
            if shape_has_text(shape) and not shape_is_text_box(shape) and not is_text_frame and any(
                k in kwargs for k in ("text", "text_color", "font_size", "font_name", "bold", "italic", "h_align")
            ):
                before_text = snapshot_edit_text(shape)

        # Writer records some position, size, angle and point writes as undo steps of its own.
        # Run beside the step recorded below, they move the shape again or drop Redo, so the
        # geometry writes of an edit are locked out. Text-box text is not locked: only Writer
        # records it.
        with UndoLock(ctx.doc):
            if "points" in kwargs:
                _write_points(shape, kwargs["points"], doc=ctx.doc)
            if is_line and has_size:
                # Treat x, y, width, height as the unsigned box that shape_get_tree reports and keep
                # the corner the line starts from; a negative width or height flips that axis left/up.
                (p0x, p0y), (p1x, p1y) = _read_line_endpoints(shape, writer=writer)
                dx, dy = p1x - p0x, p1y - p0y
                box_x, box_y, box_w, box_h = normalize_negative_span(
                    kwargs.get("x", min(p0x, p1x)), kwargs.get("y", min(p0y, p1y)), kwargs.get("width", abs(dx)), kwargs.get("height", abs(dy))
                )
                target_x, target_w = (box_x + box_w, -box_w) if dx < 0 or kwargs.get("width", 0) < 0 else (box_x, box_w)
                target_y, target_h = (box_y + box_h, -box_h) if dy < 0 or kwargs.get("height", 0) < 0 else (box_y, box_h)
            else:
                cur_size = shape.getSize() if has_size else None
                target_x = kwargs.get("x", cur_x) if cur_pos is not None else 0
                target_y = kwargs.get("y", cur_y) if cur_pos is not None else 0
                target_w = kwargs.get("width", cur_size.Width) if cur_size is not None else 0
                target_h = kwargs.get("height", cur_size.Height) if cur_size is not None else 0
                if has_size:
                    box_x, box_y, target_w, target_h = normalize_negative_span(target_x, target_y, target_w, target_h)
                else:
                    box_x, box_y = target_x, target_y

            if has_size:
                if is_line:
                    _write_points(shape, ((target_x, target_y), (target_x + target_w, target_y + target_h)), doc=ctx.doc)
                else:
                    if has_pos or box_x != target_x or box_y != target_y:
                        shape.setPosition(Point(box_x, box_y))
                    shape.setSize(Size(target_w, target_h))
            elif has_pos:
                shape.setPosition(Point(box_x, box_y))

        tb_frame = None
        if writer and "text" in kwargs:
            if uno_read(lambda: shape.getPropertyValue("TextBox"), False) is True:
                tb_frame = text_box_frame(shape)
            elif is_text_frame:
                tb_frame = shape
        tb_objects, tb_struck = _text_box_objects(ctx.doc, tb_frame) if tb_frame is not None else ([], False)
        keeping_frame = tb_frame if (tb_objects or tb_struck) else None
        failed_props = _apply_shape_properties(shape, kwargs, preserve_tb_frame=keeping_frame)
        removed_tb_objects: list[str] = []
        if tb_objects:
            kept = set(_text_box_objects(ctx.doc, tb_frame)[0])
            removed_tb_objects = [n for n in tb_objects if n not in kept]
        # Keep old_name in taken_names: another shape on a Word-origin page may
        # still hold it, so discarding could allow a later create to duplicate it.
        if taken_names is not None and "index" in kwargs and new_name and new_name != old_name and "name" not in failed_props:
            taken_names.add(new_name)
        with UndoLock(ctx.doc):
            if "text" in kwargs and has_size:
                if is_line:
                    _write_points(shape, ((target_x, target_y), (target_x + target_w, target_y + target_h)), doc=ctx.doc)
                else:
                    shape.setSize(Size(target_w, target_h))
            if realign is not None and cur_pos is not None:
                _apply_box(shape, box_x, box_y)
            _apply_rotation(shape, kwargs, failed_props)

        if "z" in kwargs:
            new_slot = _apply_z(shape, kwargs["z"])
            shape_idx = new_slot if isinstance(shape_idx, int) else f"{shape_idx.rsplit('.', 1)[0]}.{new_slot}"

        if um is not None:
            _record_shape_edit_undo(
                ctx.doc,
                um,
                shape_ref,
                shape,
                undo_props,
                before_props,
                before_text,
                capture_shape_ref(page, actual_idx, shape, shape_idx),
                (realign["x"], realign["y"]) if realign is not None else None,
            )
        if writer and _edit_moves_shape(kwargs):
            _resync_writer_connectors_for(ctx.doc, page, [shape])

        result = {"status": "ok", "action": "edit", "message": "Shape updated", "page": actual_idx, "index": shape_idx, "name": shape.Name or ""}
        bbox = shape_bbox(shape, writer=writer)
        if bbox is not None:
            result["bbox"] = bbox
        if failed_props:
            result["warnings"] = [_failed_props_warning(shape, failed_props)]
        if removed_tb_objects:
            result["warnings"] = result.get("warnings", []) + [
                _("Updating the text box removed objects inside it: %s.") % ", ".join(removed_tb_objects)
            ]
        # The keeping path replaces the box's paragraphs only, so a caption in a cell stays.
        if keeping_frame is not None and _box_table_holds_text(ctx.doc, keeping_frame):
            result["warnings"] = result.get("warnings", []) + [_("Text in the table inside the box was not changed.")]
        if _outside_page(page, shape):
            result["warnings"] = result.get("warnings", []) + [_OUTSIDE_PAGE_WARNING]

        if _text_frame_edit_was_recorded(ctx.doc, shape, kwargs, is_text_frame, failed_props):
            flag_tracked(result)
            # Fill, line, name and z on a text frame are applied directly even while the
            # text write is recorded, so a mixed call keeps tracked: True and still warns.
            if _text_frame_applied_non_text_property(
                kwargs, failed_props, name_changed=bool(new_name and new_name != old_name)
            ):
                flag_untracked(result, ctx.doc, _(_TEXT_FRAME_MIXED_UNTRACKED_WARNING))
        else:
            flag_untracked(result, ctx.doc, _(_SHAPE_EDIT_UNTRACKED_WARNING))
        return result

    # validate() rejects other actions; keep execute returning dict[str, Any] for ToolBase.execute.
    return make_tool_error("Unknown action: '%s'. Must be 'create' or 'edit'" % action)


class ConnectShapes(_AnyDocumentShapeTool):
    """Connect two shapes with a connector."""

    name: str | None = "shape_connect"
    description: str = (
        "Connect two shapes on the same page with a connector."
        + _DIGIT_REF_SCHEMA_NOTE
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "start": {"type": ["integer", "string"], "description": "Index or Name of the starting shape."},
            "end": {"type": ["integer", "string"], "description": "Index or Name of the ending shape."},
            "page": DRAW_PAGE_PROPERTY,
            "line_color": color_param("Color of the connector line"),
            "line_width": {"type": "integer", "description": "Line width, 1/100 mm"},
            **_ARROWHEAD_PROPERTIES,
            **_GLUE_SIDE_PROPERTIES,
            "LineStyle": {"type": "string", "enum": ["SOLID", "DASH"], "description": "Connector LineStyle."},
        },
        "required": ["start", "end"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        if is_writer(ctx.doc):
            with WriterCompoundUndo(ctx.doc, _("WriterAgent: Shape")):
                return _execute_connect_shapes(ctx, **kwargs)
        return _execute_connect_shapes(ctx, **kwargs)


def _execute_connect_shapes(ctx: ToolContext, *, inserted: list[Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """Connect two shapes; *inserted* works as in :func:`_execute_upsert_shape`."""
    shapes: list[Any] = [] if inserted is None else inserted
    with _unrecorded_insert(ctx.doc):
        result = _run_connect_shapes(ctx, inserted=shapes, **kwargs)
    if inserted is None and result["status"] == "ok":
        _record_shape_inserts(ctx, _("WriterAgent: Shape"), shapes)
    return result


def _run_connect_shapes(ctx: ToolContext, *, inserted: list[Any], **kwargs: Any) -> dict[str, Any]:
    page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

    start_addr, start_shape, _sp, start_err = _lookup_ref(page, kwargs["start"])
    if start_err is not None:
        return start_err
    end_addr, end_shape, _ep, end_err = _lookup_ref(page, kwargs["end"])
    if end_err is not None:
        return end_err
    assert start_shape is not None and end_shape is not None

    writer = is_writer(ctx.doc)
    try:
        # position and size are technically ignored since it's a connector, but create_shape expects them
        shape = create_shape(ctx.doc, page, _CONNECTOR_SHAPE_TYPE, Point(0, 0), Size(100, 100), writer=writer)
    except DrawError as e:
        return format_error_payload(e)

    try:
        shape.setPropertyValue("StartShape", start_shape)
        shape.setPropertyValue("EndShape", end_shape)
        # Binding a shape resets its glue point to automatic, so the sides are set afterwards.
        for side_param, glue_prop in (("start_side", "StartGluePointIndex"), ("end_side", "EndGluePointIndex")):
            side = kwargs.get(side_param)
            if side is not None:
                shape.setPropertyValue(glue_prop, GLUE_SIDES[side])
        start_side, end_side = kwargs.get("start_side"), kwargs.get("end_side")
        if start_side is not None and end_side is not None and abs(GLUE_SIDES[start_side] - GLUE_SIDES[end_side]) == 2:
            # SdrEdgeObj::ImpCalcEdgeTrack (svx/source/svdraw/svdoedge.cxx) grows each box by its
            # node distance (5 mm in Draw). Across a narrow gap the grown boxes overlap and the
            # connector loops around a box. Same-side routes keep the distance to clear the boxes.
            for prop in ("EdgeNode1HorzDist", "EdgeNode1VertDist", "EdgeNode2HorzDist", "EdgeNode2VertDist"):
                shape.setPropertyValue(prop, 0)
        elif not writer and (start_side is None or end_side is None):
            _shrink_node_distance(shape, start_shape, end_shape)

        failed_props = _apply_shape_properties(shape, kwargs)
        line_style = kwargs.get("LineStyle")
        if line_style is not None:
            shape.setPropertyValue("LineStyle", _drawing_enum("LineStyle", line_style))
        if line_style == "DASH":
            # The default LineDash has 0.2 mm segments, which read as a solid line.
            dash = uno.createUnoStruct(
                "com.sun.star.drawing.LineDash",
                Style=_drawing_enum("DashStyle", "RECT"),
                Dots=0,
                DotLen=0,
                Dashes=1,
                DashLen=200,
                Distance=150,
            )
            shape.setPropertyValue("LineDash", dash)
        conn_name = ensure_shape_name(page, shape)
        if writer and ctx.doc.hasControllersLocked() is not True:
            _sync_writer_connector(ctx.doc, shape)
            _try_writer_invalidate_and_pump(ctx.doc)

    except Exception as exc:
        # The connector is already on the page. Remove it without recording an
        # undo step in Draw/Impress so a failed connect leaves no unbound shape.
        if not is_disposal(exc):
            remove_shapes(page, [shape], doc=ctx.doc)
        raise

    res: dict[str, Any] = {
        "status": "ok",
        "message": f"Connected shape {start_addr} to {end_addr}",
        "index": page.getCount() - 1,
        "name": conn_name,
        "page": actual_idx,
    }
    if failed_props:
        res["warnings"] = [_failed_props_warning(shape, failed_props)]
    flag_untracked(res, ctx.doc, _(_UNTRACKED_SHAPE_INSERT_WARNING))
    inserted.append(shape)
    return res


def _create_shape_collection(uno_ctx: Any) -> Any:
    """Temporary ``XShapes`` bag for ``XDrawPage.group``.

    ``doc.createInstance("com.sun.star.drawing.ShapeCollection")``
    fails. LibreOffice 26 Writer and Draw raise
    ``ServiceNotRegisteredException: unknown service:
    com.sun.star.drawing.ShapeCollection``. Calc's document factory
    returns None. ``ShapeCollection`` is not a document-factory
    service. It is the global implementation
    ``com.sun.star.drawing.SvxShapeCollection`` (LibreOffice
    ``services.rdb``). ``XMultiServiceFactory`` on the document
    only creates services that factory registers. The
    component-context service manager creates that global service,
    and ``XDrawPage.group`` accepts it (Writer ``AT_PAGE`` shapes,
    Draw, Calc).
    """
    smgr = get_service_manager(uno_ctx)
    if smgr is None:
        raise RuntimeError("ServiceManager unavailable for ShapeCollection")
    collection = smgr.createInstanceWithContext("com.sun.star.drawing.ShapeCollection", uno_ctx)
    if collection is None:
        raise RuntimeError("ShapeCollection service returned None")
    return collection


def _is_markable(shape: Any) -> bool:
    """True when SdrPageView::IsObjMarkable (svx/source/svdraw/svdpagv.cxx:687) accepts *shape*.

    Hidden shapes are skipped; a group is markable when empty or when any child is markable.
    """
    # Media shapes have no Visible property (ImplGetSvxMediaShapePropertyMap, svx/source/unodraw/unoprov.cxx:703).
    if not uno_read(lambda: shape.getPropertyValue("Visible"), True):
        return False
    children = [child for _idx, child in iter_children(shape)] if is_group(shape) else []
    return not children or any(_is_markable(child) for child in children)


def _anchor_without_layout(doc: Any, shape: Any) -> bool:
    """True when a Writer shape is not connected to an anchor frame.

    SwFmDrawPage::group and SwFmDrawPage::ungroup (sw/source/core/unocore/unodraw.cxx:843,868)
    both call SwDoc::ChgAnchor (sw/source/core/doc/docfly.cxx:805), which dereferences
    pOldAnchorFrame without a null check for AT_PARAGRAPH and AT_CHARACTER anchors.
    Two signals catch the disconnected states: GetCurPageStyle
    (sw/source/core/unocore/unocrsrhelper.cxx:966-983) returns an empty PageStyleName when
    the anchor's content node has no layout frame (for example, in an unused page style's
    header or footer or an unshown left/right/first region), and a shape placed on an
    Invisible* layer whose anchor is covered by a Delete redline is not connected to the
    merged frame when tracked changes are hidden (IsAnchoredObjShown,
    sw/source/core/layout/frmtool.cxx:1347).
    """
    if shape.getPropertyValue("AnchorType") not in (AT_PARAGRAPH, AT_CHARACTER):
        return False
    anchor = shape.getAnchor()
    if anchor.getPropertyValue("PageStyleName") == "":
        return True
    # Read redlines only for shapes already moved onto an invisible layer.
    layer = shape.getPropertyValue("LayerName")
    return layer.startswith("Invisible") and "Delete" in redline_kinds_covering(redline_spans(doc), anchor)


def _group_crash_refusal(doc: Any, action: str, addressed: list[tuple[int | str, Any]], **details: Any) -> dict[str, Any] | None:
    """Refuse to group or ungroup Writer shapes that crash LibreOffice.

    Word text boxes: SwUndoDrawGroup / SwUndoDrawUnGroup (sw/source/core/undo/undraw.cxx) keep
    the old shape formats, which still list the boxes' hidden TextFrames. Dropping the step
    deletes those frames while the document uses them, crashing LibreOffice when the undo list
    is next emptied or the document closed (seen on 26.8.3). Locking undo does not avoid it.

    Disconnected anchors: SwDoc::GroupSelection (sw/source/core/doc/docdraw.cxx:202-207) gives
    the group the anchor of GetMark(0), and SdrPageView::IsObjMarkable
    (svx/source/svdraw/svdpagv.cxx:687) skips hidden shapes, so only the anchor of the lowest
    member LibreOffice can mark is checked here (see _anchor_without_layout).
    """
    boxes = [
        f"{shape_name(box)} ({address})"
        for addr, shape in addressed
        for address, box, _frame in shape_text_boxes(int(addr), shape)
    ]
    if boxes:
        return make_tool_error(
            f"Cannot {action} text boxes ({', '.join(boxes)}) because LibreOffice would crash later, "
            "so move, align or edit the shapes one by one instead.",
            code="INVALID_PARAM",
            **details,
        )
    markable = [item for item in addressed if _is_markable(item[1])]
    lowest_addr, lowest_shape = min(markable, key=lambda item: int(item[0]), default=(None, None))
    if lowest_shape is not None and _anchor_without_layout(doc, lowest_shape):
        return make_tool_error(
            f"Cannot {action}: the anchor text of shape {shape_name(lowest_shape)} ({lowest_addr}) is not shown on any page, "
            "which would crash LibreOffice. Show it first (show tracked changes, unfold the heading, or use the header or footer's page style).",
            code="INVALID_PARAM",
            **details,
        )
    return None


class GroupShapes(_AnyDocumentShapeTool):
    """Group multiple shapes together."""

    name: str | None = "shape_group"
    description: str = (
        "Group related shapes into one composite object so the user can select and move them together. "
        "Group shapes that form one object (a flag, logo, diagram, icon), and leave unrelated shapes separate. "
        "Pass every related shape index. "
        "The result is one group shape you can move with shape_upsert (action edit)."
        + _DIGIT_REF_SCHEMA_NOTE
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "indices": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "List of shape indices or Names to group.",
            },
            "match": {
                "type": "string",
                "description": "match groups every top-level shape whose Name fits the pattern; name sets the group's Name.",
            },
            "name": {
                "type": "string",
                "description": "Optional unique Name for the resulting group.",
            },
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        if "indices" not in arguments and "match" not in arguments:
            return False, "Pass indices or match to select shapes to group."
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

        wanted = _wanted_name(kwargs)
        if wanted and wanted in page_shape_names(page):
            return _name_taken_error(wanted)

        refs: list[Any] = list(kwargs.get("indices") or ())
        if kwargs.get("match") is not None:
            refs.extend(addr for addr in _matching_addresses(page, kwargs["match"]) if isinstance(addr, int))
        if len(refs) < 2:
            return self._tool_error("At least two shape indices are required to group.")

        shape_collection = _create_shape_collection(ctx.ctx)
        resolved, err_res = _lookup_refs(page, refs)
        if err_res is not None:
            return err_res
        for addr, _shape, parent in resolved:
            if not uno_same(parent, page):
                return self._tool_error(
                    "Cannot group shape %s: it is not a top-level shape on the page." % addr,
                )
        addresses = [addr for addr, _s, _p in resolved]
        resolved_shapes = [shape for _a, shape, _p in resolved]
        # SwXFrame::getShapeType (sw/source/core/unocore/unoframe.cxx) reports Writer text frames,
        # pictures and OLE objects as plain "FrameShape"; page.group silently drops them, and an
        # exact match leaves out Draw's qualified com.sun.star.drawing.FrameShape.
        frames = [addr for addr, shape in zip(addresses, resolved_shapes) if shape.getShapeType() == "FrameShape"]
        if frames:
            return self._tool_error(
                "Cannot group %s: Writer text frames, pictures and embedded objects placed in the text cannot be grouped."
                % ", ".join(map(str, frames)),
                code="INVALID_PARAM",
                parameter="indices",
            )
        if is_writer(ctx.doc):
            # A group takes one anchor, so members from other places would move there: a body shape
            # would repeat on every page, or a header shape would leave all pages but one.
            # Check this before _group_crash_refusal so mixed-region errors keep their clearer message
            # (for example, a first-page header and an unshown default header on a one-page document).
            lookup = WriterHeaderFooterLookup(ctx.doc)
            places = [lookup.region(shape) for shape in resolved_shapes]
            # A place is None for the body. Two page styles each have their own header text.
            texts = [place[1] if place else None for place in places]
            if not all(uno_same(texts[0], other) for other in texts[1:]):
                names = [f"{shape_name(shape)} ({addr})" for shape, addr in zip(resolved_shapes, addresses)]
                kinds = [place[0] if place else "body" for place in places]
                if len(set(kinds)) == 1:
                    # Such as a first-page header and the header of the other pages.
                    plural = {"header": "headers", "footer": "footers"}.get(kinds[0], "headers or footers")
                    where = f"{', '.join(names)} are in different {plural}"
                else:
                    where = ", ".join(f"{name} is in the {kind}" for name, kind in zip(names, kinds))
                return self._tool_error(
                    f"Cannot group these shapes: {where}. They must all be in the body, or all in the same header or footer.",
                    code="INVALID_PARAM",
                    parameter="indices",
                )
            refusal = _group_crash_refusal(ctx.doc, "group", list(zip(addresses, resolved_shapes)), parameter="indices")
            if refusal is not None:
                return refusal
        for shape in resolved_shapes:
            shape_collection.add(shape)
        # Grouping, the group's Name and Writer's connector style changes are one undo step.
        with UndoStepOrRollback(ctx.doc, _("WriterAgent: Group shapes")):
            return self._group(ctx, page, actual_idx, shape_collection, resolved_shapes, wanted)

    def _group(self, ctx: ToolContext, page: Any, actual_idx: int, shape_collection: Any, resolved_shapes: list[Any], wanted: str) -> dict[str, Any]:
        um = unlocked_undo_manager(ctx.doc) if is_writer(ctx.doc) else None
        if um is not None:
            # Writer's own Undo of a group can leave a connector on a member mis-routed. Undo runs
            # a step's entries last first, so this one is added before the group to run after it.
            resync_members = partial(_resync_writer_connectors_for, ctx.doc, page, resolved_shapes, restyle=False)
            add_undo_action(um, _("WriterAgent: Group shapes"), resync_members, lambda: None)

        # page.group is the first page mutation; failure propagates to execute_safe.
        group = page.group(shape_collection)
        # SwFmDrawPage::group (sw/source/core/unocore/unodraw.cxx) returns null when none of the
        # shapes can be marked (SdrPageView::IsObjMarkable skips hidden shapes and locked layers).
        if group is None:
            raise ToolExecutionError("None of these shapes can be grouped (hidden shapes and shapes on locked layers cannot).")
        if is_writer(ctx.doc) and group.getPropertyValue("AnchorType") == AT_PAGE:
            # SwDoc::GroupSelection (sw/source/core/doc/docdraw.cxx:260-262) creates the group
            # format from defaults, leaving HoriOrientRelation/VertOrientRelation at FRAME (0)
            # although its position is from the paper corner; without PAGE_FRAME (7),
            # DocxSdrExport::startDMLAnchorInline (sw/source/filter/ww8/docxsdrexport.cxx:930,986)
            # places the group relative to the margins.
            _try_writer_at_page_shape_finalize(group, int(group.getPropertyValue("AnchorPageNo")) - 1, _ORIGIN_RELATION["page"])
        group_name = ""
        warnings: list[str] = []
        try:
            if wanted:
                group.Name = wanted
            group_name = ensure_shape_name(page, group)
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("group name assignment failed", exc_info=True)
            warnings.append("Failed to assign group name")

        if um is not None:
            # Writer's own Redo of a group leaves a connector on a member mis-routed too.
            add_undo_action(um, _("WriterAgent: Group shapes"), lambda: None, partial(_resync_writer_connectors_for, ctx.doc, page, [group], restyle=False))

        grouped = group.getCount()
        if grouped < len(resolved_shapes):
            # SdrPageView::IsObjMarkable (svx/source/svdraw/svdpagv.cxx) skips hidden shapes and locked layers.
            warnings.append(
                f"Only {grouped} of {len(resolved_shapes)} shapes were grouped; "
                "hidden shapes and shapes on locked layers were left out."
            )

        res: dict[str, Any] = {
            "status": "ok",
            "message": f"Grouped {grouped} shapes.",
            # The group sits in its topmost member's slot, not last (SdrEditView::GroupMarked,
            # svx/source/svdraw/svdedtv2.cxx). ZOrder is that page index; in Writer both skip
            # shape text boxes (SwTextBoxHelper::getOrdNum and getByIndex).
            "index": group.getPropertyValue("ZOrder"),
            "name": group_name,
            "page": actual_idx,
        }
        if warnings:
            res["warnings"] = warnings
        return res


def _shape_box(shape: Any) -> tuple[int, int, int, int]:
    # Align and distribute use the unrotated box reported by shape_get_tree so centre/middle are exact and edges are unrotated edges.
    g = shape_geometry(shape)
    if g is None:
        raise WriterAgentException("Shape position or size could not be read.")
    return (g["x"], g["y"], g["width"], g["height"])


def _apply_box(shape: Any, x: int, y: int) -> None:
    g = shape_geometry(shape)
    if g is not None:
        _shift(shape, x - g["x"], y - g["y"])


def _layout_on_page(ctx: ToolContext, indices: list[Any], layout_arg: str, *, min_count: int, too_few: str, moves_x: bool, layout_fn: Any, ok_message: str, page_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Shared align/distribute tail. Do not catch: disposal and a bad index must reach execute_safe."""
    if len(indices) < min_count:
        return make_tool_error(too_few)
    page, actual_idx = DrawBridge(ctx.doc).resolve_page(page_kwargs.get("page"), active_page_index=ctx.active_page_index)
    resolved, err_res = _lookup_refs(page, indices)
    if err_res is not None:
        return err_res
    resolved_indices = [addr for addr, _s, _p in resolved]
    shapes = [shape for _a, shape, _p in resolved]
    # SwXFrame::getPosition throws on every Writer frame subclass (sw/source/core/unocore/unoframe.cxx:3123-3126).
    # Check before _x_follows_text so inline pictures, frames, and embedded objects also return their own pointer.
    for pred, code, msg_fmt in (
        (
            is_graphic,
            "TEXT_GRAPHIC_OBJECT",
            "Writer pictures are not drawing shapes and cannot be aligned or distributed: %s. "
            "Leave them out of indices; place them with image_set_properties "
            "(images toolset; anchor_type, hori_orient, vert_orient).",
        ),
        (
            _is_writer_text_frame,
            "TEXT_FRAME_OBJECT",
            "Writer text frames are not drawing shapes and cannot be aligned or distributed: %s. "
            "Leave them out of indices; place them with frame_set_properties "
            "(textframes toolset; anchor_type, hori_orient, vert_orient).",
        ),
        (
            _is_writer_embedded,
            "TEXT_EMBEDDED_OBJECT",
            "Writer embedded objects are not drawing shapes and cannot be aligned or distributed: %s. "
            "Leave them out of indices; their position is set only through anchor and orientation.",
        ),
    ):
        found = [
            _child_name(shape) or str(addr)
            for addr, shape in zip(resolved_indices, shapes)
            if shape.getShapeType() == "FrameShape" and pred(shape)
        ]
        if found:
            return make_tool_error(msg_fmt % ", ".join(found), code=code, parameter="indices")
    # An inline shape's X reads 0, not its place on the page, so it would also give the other shapes a wrong edge: refuse before moving any.
    inline = [addr for addr, shape in zip(resolved_indices, shapes) if _x_follows_text(addr, shape)] if moves_x else []
    if inline:
        return make_tool_error(
            "Shapes anchored as a character follow the text in x and cannot be aligned or distributed "
            "horizontally: %s. Leave them out." % ", ".join(map(str, inline)),
            code="INVALID_PARAM",
            parameter="indices",
        )
    before_boxes = [_shape_box(s) for s in shapes]
    new_boxes = layout_fn(before_boxes, layout_arg)

    def move() -> None:
        for shape, box in zip(shapes, new_boxes):
            _apply_box(shape, box[0], box[1])

    title = _("WriterAgent: Arrange shapes")
    with WriterCompoundUndo(ctx.doc, title):
        writer = is_writer(ctx.doc)
        finders: list[Callable[[], Any | None] | None] = [None] * len(shapes)
        after_write: Callable[[], None] | None = None
        if writer:
            page_ref = capture_page_ref(page, actual_idx)
            finders = [
                partial(resolve_live_shape, ctx.doc, capture_shape_ref(page, actual_idx, shape, addr))
                for shape, addr in zip(shapes, resolved_indices)
            ]

            def _after_arrange() -> None:
                live = [found for finder in finders if finder is not None and (found := uno_read(finder, None)) is not None]
                live_page = resolve_live_page(ctx.doc, page_ref)
                if live and live_page is not None:
                    _resync_writer_connectors_for(ctx.doc, live_page, live, restyle=False)

            after_write = _after_arrange

        um = unlocked_undo_manager(ctx.doc)
        move()
        if writer:
            _resync_writer_connectors_for(ctx.doc, page, shapes)
        if um is not None:
            after_boxes = [_shape_box(s) for s in shapes]
            moved = [
                (shape, finder, old, after)
                for shape, finder, old, after in zip(shapes, finders, before_boxes, after_boxes)
                if old[:2] != after[:2]
            ]
            if moved:
                # Restore via _apply_box rather than raw setPosition so flipped custom shapes
                # in Draw/Impress/Calc keep their unmirrored top-left on Undo and Redo.
                def _restore(items: tuple[tuple[Any, Callable[[], Any | None] | None, tuple[int, int, int, int]], ...]) -> None:
                    for held, find, box in items:
                        target = held if find is None else uno_read(find, None)
                        if target is None:
                            continue
                        # An object the user has deleted by hand must not stop the others from being restored.
                        best_effort(partial(_apply_box, target, box[0], box[1]), "undo: could not restore shape position")
                    if after_write is not None:
                        after_write()

                add_undo_action(
                    um,
                    title,
                    partial(_restore, tuple((s, f, old) for s, f, old, _after in moved)),
                    partial(_restore, tuple((s, f, after) for s, f, _old, after in moved)),
                )
    res: dict[str, Any] = {"status": "ok", "message": ok_message, "page": actual_idx, "indices": resolved_indices}
    if any(_outside_page(page, s) for s in shapes):
        res["warnings"] = [_OUTSIDE_PAGE_WARNING]
    return res


class AlignShapes(_AnyDocumentShapeTool):
    name: str | None = "shape_align"
    description: str = (
        "Align multiple shapes on a page to a shared edge or center axis. "
        "Needs at least two indices or Names."
        + _DIGIT_REF_SCHEMA_NOTE
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "indices": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Shape indices or Names to align"},
            "alignment": {"type": "string", "enum": list(layout.ALIGNMENTS), "description": "Alignment axis"},
        },
        "required": ["indices", "alignment"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        indices = kwargs["indices"]
        # Schema requires alignment and rejects values outside the enum, including "".
        alignment = kwargs["alignment"]
        return _layout_on_page(ctx, indices, alignment, min_count=2, too_few="At least two shape indices are required to align.", moves_x=alignment in layout.HORIZONTAL_ALIGNMENTS, layout_fn=layout.align_boxes, ok_message="Shapes aligned", page_kwargs=kwargs)


class DistributeShapes(_AnyDocumentShapeTool):
    name: str | None = "shape_distribute"
    description: str = "Evenly distribute three or more shapes between the first and last along an axis." + _DIGIT_REF_SCHEMA_NOTE
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "indices": {"type": "array", "items": {"type": ["integer", "string"]}, "description": "Shape indices or Names to distribute"},
            "axis": {"type": "string", "enum": list(layout.DISTRIBUTE_AXES), "description": "Distribution axis"},
        },
        "required": ["indices", "axis"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        indices = kwargs["indices"]
        # Schema requires axis and rejects values outside the enum, including "".
        axis = kwargs["axis"]
        return _layout_on_page(ctx, indices, axis, min_count=3, too_few="At least three shape indices are required to distribute.", moves_x=axis == "horizontal", layout_fn=layout.distribute_boxes, ok_message="Shapes distributed", page_kwargs=kwargs)


class CreateDiagram(_AnyDocumentShapeTool):
    name: str | None = "shape_create_diagram"
    description: str = "Create a flowchart/diagram of multiple nodes and connectors in one turn. Node x/y/width/height: 1/100 mm. Auto layouts: horizontal_flow, vertical_flow, grid; custom requires x/y on each node."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "layout": {"type": "string", "enum": list(layout.DIAGRAM_LAYOUTS), "default": "horizontal_flow", "description": "How to place nodes"},
            "nodes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Node id used in connections"},
                        "text": {"type": "string"},
                        "shape_type": {"type": "string"},
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "width": {"type": "integer"},
                        "height": {"type": "integer"},
                        "fill_color": color_param("Fill color. Hex (#FF0000) or name (red)"),
                    },
                    "required": ["id", "text"],
                },
            },
            "connections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "from": {"type": "string"},
                        "to": {"type": "string"},
                        "line_color": color_param("Color of the connector line"),
                        **_ARROWHEAD_PROPERTIES,
                        **_GLUE_SIDE_PROPERTIES,
                    },
                    "required": ["from", "to"],
                },
            },
        },
        "required": ["nodes"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        nodes = kwargs["nodes"]
        if not nodes:
            return self._tool_error("nodes is required and must be non-empty.")
        raw_ids = [n.get("id") for n in nodes]
        if any(nid is None or nid == "" for nid in raw_ids):
            return self._tool_error("Each node needs an id.")
        ids = [str(nid) for nid in raw_ids]
        if len(ids) != len(set(ids)):
            return self._tool_error("Node ids must be unique.")

        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        connections = kwargs.get("connections") or []
        known_ids = set(ids)
        for conn in connections:
            if str(conn.get("from")) not in known_ids or str(conn.get("to")) not in known_ids:
                return self._tool_error("Unknown connection endpoint: %s -> %s" % (conn.get("from"), conn.get("to")))
            # validate() does not check nested enums; _set_arrowhead reads any other text as "none",
            # and _run_connect_shapes indexes GLUE_SIDES directly.
            for key, spec in (*_ARROWHEAD_PROPERTIES.items(), *_GLUE_SIDE_PROPERTIES.items()):
                value = conn.get(key)
                if value is not None and value not in spec["enum"]:
                    return self._tool_error(
                        f"Invalid value for connections {key}: {value!r}. Valid options: {', '.join(spec['enum'])}",
                        code="INVALID_PARAM",
                    )

        layout_name = kwargs["layout"]
        page_w, page_h = page_size(page) or (layout.DEFAULT_PAGE_WIDTH, layout.DEFAULT_PAGE_HEIGHT)
        try:
            boxes = layout.diagram_node_boxes(nodes, layout_name, page_width=page_w, page_height=page_h)
        except ValueError as exc:
            return self._tool_error(str(exc))

        id_to_index: dict[str, int] = {}
        created: list[dict[str, Any]] = []
        connected: list[dict[str, Any]] = []
        warnings: list[str] = []
        # Every created (object, name) pair in create order (nodes, then connectors).
        # Cleanup removes by object because create-time indices shift as shapes are removed,
        # and keeps each Name so rollback can re-fetch a detached URP proxy (_live_shape).
        tracked: list[tuple[Any, str]] = []
        inserted: list[Any] = []
        # One page walk for the diagram; a per-node walk makes creation quadratic.
        taken_names = set(page_shape_names(page))

        failed_result: dict[str, Any] | None = None
        with WriterCompoundUndo(ctx.doc, _("WriterAgent: Diagram")):
            try:
                with ControllerLock(ctx.doc):
                    for node, box in zip(nodes, boxes):
                        x, y, w, h = box
                        create_kwargs: dict[str, Any] = {"action": "create", "page": actual_idx, "shape_type": node.get("shape_type") or "rectangle", "x": x, "y": y, "width": w, "height": h, "text": node.get("text") or ""}
                        if node.get("fill_color") not in (None, ""):
                            create_kwargs["fill_color"] = node["fill_color"]
                        result = _execute_upsert_shape(ctx, **create_kwargs, taken_names=taken_names, invalidate=False, inserted=inserted)
                        if result.get("status") != "ok":
                            failed_result = result
                            break
                        warnings.extend(result.get("warnings", []))
                        idx: int = result["index"]
                        tracked.append((page.getByIndex(idx), str(result.get("name") or "")))
                        id_to_index[str(node["id"])] = idx
                        created.append({"id": node["id"], "index": idx, "name": result.get("name"), "x": x, "y": y, "width": w, "height": h})

                    if failed_result is None:
                        for conn in connections:
                            src = id_to_index[str(conn.get("from"))]
                            dst = id_to_index[str(conn.get("to"))]
                            conn_kwargs = {"start": src, "end": dst, "page": actual_idx}
                            for key in ("line_color", *_ARROWHEAD_PROPERTIES, *_GLUE_SIDE_PROPERTIES):
                                if conn.get(key) is not None:
                                    conn_kwargs[key] = conn[key]
                            result = _execute_connect_shapes(ctx, **conn_kwargs, inserted=inserted)
                            if result.get("status") != "ok":
                                failed_result = result
                                break
                            warnings.extend(result.get("warnings", []))
                            conn_index: int = result["index"]
                            tracked.append((page.getByIndex(conn_index), str(result.get("name") or "")))
                            connected.append({"from": conn.get("from"), "to": conn.get("to"), "index": conn_index})

                    if failed_result is not None:
                        _remove_live_shapes(page, tracked, doc=ctx.doc)
                        return failed_result

                # Only needed because connectors were created under ControllerLock:
                # SdrEdgeObj::ImpRecalcEdgeTrack returns early while SdrModel::isLocked()
                # (svx/source/svdraw/svdoedge.cxx:583), and SdrModel::setLock(false) ->
                # Reformat() -> Notify() only marks edge tracks dirty (svdoedge.cxx:1694).
                # In Writer the layout is flushed and each connector's logic rect and
                # frame-format position are synced inside the same compound undo; in the
                # other apps a BoundRect read (GetCurrentBoundRect, svdoedge.cxx:406-411)
                # refreshes StartPosition/EndPosition.
                writer = is_writer(ctx.doc)
                conn_entries = tracked[len(created):]
                if writer:
                    if conn_entries:
                        flush_writer_layout(ctx.doc)
                        for conn_shape, conn_name in conn_entries:
                            live_conn = _live_shape(page, conn_shape, conn_name)
                            _sync_writer_connector(ctx.doc, live_conn, flush=False)
                    # Invalidate once after unlock so Writer paints the whole diagram in one pass.
                    _try_writer_invalidate_and_pump(ctx.doc)
                else:
                    for conn_shape, conn_name in conn_entries:
                        live_conn = _live_shape(page, conn_shape, conn_name)
                        uno_read(lambda: live_conn.getPropertyValue("BoundRect"), None)
                _record_shape_inserts(ctx, _("WriterAgent: Diagram"), inserted)
            except Exception as exc:
                if not is_disposal(exc):
                    _remove_live_shapes(page, tracked, doc=ctx.doc)
                raise

        out: dict[str, Any] = {"status": "ok", "message": "Diagram created", "page": actual_idx, "layout": layout_name, "nodes": created, "id_to_index": id_to_index, "connections": connected}
        if warnings:
            out["warnings"] = list(dict.fromkeys(warnings))
        flag_untracked(out, ctx.doc, _(_UNTRACKED_SHAPE_INSERT_WARNING))
        return out


def _grouped_text_box_refusal(ctx: ToolContext, addr: int | str, shape: Any) -> dict[str, Any] | None:
    """Return a refusal error when *addr* is a Writer group member holding a text box."""
    if isinstance(addr, str) and is_writer(ctx.doc):
        page_index = int(addr.split(".")[0])
        if next(shape_text_boxes(page_index, shape), None) is not None:
            return grouped_text_box_error(addr)
    return None


def _remove_with_text_boxes(ctx: ToolContext, addr: int | str, shape: Any, parent: Any) -> None:
    """Remove a non-picture shape, and its text-box frames, in one undo step."""
    boxes: list[Any] = []
    # SwFmDrawPage::remove (sw/source/core/unocore/unodraw.cxx) already disposes a single top-level box's frame.
    if is_writer(ctx.doc) and is_group(shape):
        page_index = int(str(addr).split(".")[0])
        boxes = [frame for _a, _s, frame in shape_text_boxes(page_index, shape)]
    # SwFmDrawPage::remove records a single text box as two steps (frame, then shape).
    with UndoStepOrRollback(ctx.doc, _("WriterAgent: Delete shape")):
        # SwUndoFlyBase::DelFly clears the group's shared text-box node, so every hidden
        # frame is disposed before the group is removed.
        for frame in boxes:
            frame.dispose()
        parent.remove(shape)


class DeleteShape(_AnyDocumentShapeTool):
    name: str | None = "shape_delete"
    description: str = "Deletes a shape by page index, dotted path, or Name."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "index": {
                "type": ["integer", "string"],
                "description": '0-based index or dotted group path such as "2.0.1". When both index and name are passed, index wins.',
            },
            "name": {"type": "string", "description": "Shape Name (use for all-digit names that would be parsed as an index)."},
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        if "index" not in arguments and not _wanted_name(arguments):
            return False, "Pass index or name to address the shape."
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        if "index" in kwargs:
            addr, shape, parent, err_res = _lookup_ref(page, kwargs["index"])
        else:
            addr, shape, parent, err_res = _lookup_ref(page, kwargs["name"], by_name=True)
        if err_res is not None:
            return err_res
        assert addr is not None and parent is not None and shape is not None
        picture = is_writer(ctx.doc) and is_graphic(shape)
        try:
            tracked = False
            if picture:
                tracked = bool(
                    record_write(
                        ctx.doc, ctx.ctx, lambda: delete_graphic(ctx.ctx, ctx.doc, shape)
                    )[0]
                )
            else:
                err = _grouped_text_box_refusal(ctx, addr, shape)
                if err is not None:
                    return err
                _remove_with_text_boxes(ctx, addr, shape, parent)
        except ToolExecutionError as exc:
            return format_error_payload(exc)
        except Exception as exc:
            if is_disposal(exc):
                raise
            label = kwargs.get("index", kwargs.get("name"))
            return self._tool_error("Failed to delete shape at index %s: %s" % (label, exc))
        if tracked:
            result: dict[str, Any] = {
                "status": "ok",
                "message": TRACKED_IMAGE_DELETE_MESSAGE,
                "page": actual_idx,
            }
            flag_tracked(result)
            return result
        result = {"status": "ok", "message": "Shape deleted", "page": actual_idx}
        if isinstance(addr, str):
            # SvxShapeGroup::remove (svx/source/unodraw/unoshap2.cxx) adds no undo step in any app,
            # unlike removal from the page, so the next Ctrl+Z reverts the edit before this one.
            result["warning"] = _(_GROUP_MEMBER_DELETE_WARNING)
            flag_untracked(result, ctx.doc, _(_GROUP_MEMBER_DELETE_UNTRACKED))
        else:
            flag_untracked(result, ctx.doc, _(_SHAPE_DELETE_UNTRACKED_WARNING))
        return result


class ShapeCount(_AnyDocumentShapeTool):
    name: str | None = "shape_count"
    description: str = "Without match, top-level shapes (a group counts once); with match, every shape at any depth whose Name fits the pattern."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "match": {"type": "string", "description": "Case-sensitive fnmatch glob on shape Name."},
        },
        "required": [],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        pattern = kwargs.get("match")
        if pattern is not None:
            count = len(_matching_addresses(page, pattern))
        elif is_writer(ctx.doc):
            count = sum(1 for _unused in iter_children(page))
        else:
            count = int(page.getCount())
        return {"status": "ok", "page": actual_idx, "count": count}


def _live_shape(page: Any, shape: Any, name: str) -> Any:
    """Return *shape* if still attached, or re-fetch by *name* on *page*.

    Over URP, releasing ``_execute_upsert_shape``'s local proxy sends an async
    one-way release on ``releasehack`` (``binaryurp/source/bridge.cxx``:
    ``Bridge::makeReleaseCall``); if ``SvxShape::~SvxShape`` runs after
    ``SdrObject::getUnoShape`` returns a wrapper for ``page.getByIndex``, it
    detaches that wrapper, leaving ``ZOrder`` void (``None``). Only an exact
    ``Name`` match is used, because ``find_shape_on_page`` also matches a form
    control's ``Control.Name``, and that control is not the recorded shape.
    """
    if name and uno_read(lambda: shape.getPropertyValue("ZOrder"), None) is None:
        _idx, fresh, _parent, _err = find_shape_on_page(page, name=name)
        if fresh is not None and _child_name(fresh) == name:
            return fresh
    return shape


def _created_slot(created_shapes: list[tuple[Any, str]], name: str, shape: Any) -> int | None:
    """Position in *created_shapes* of the shape an edit hit, or None for a shape the batch did not create."""
    for pos, (s_obj, c_name) in enumerate(created_shapes):
        if c_name == name or uno_same(s_obj, shape):
            return pos
    return None


def _remove_live_shapes(page: Any, shapes: list[tuple[Any, str]], *, doc: Any, record: bool = False) -> None:
    """Re-fetch any detached proxies in *shapes* and remove them from *page*."""
    if not shapes:
        return
    remove_shapes(page, [_live_shape(page, s_obj, name) for s_obj, name in shapes], doc=doc, record=record)


# Strict providers (Groq) reject keys an object schema does not declare, so items must list
# shape_upsert's properties (do not shrink back to {"type": "object"}). Derived from
# UpsertShape so the two cannot drift; page is top-level only (validate rejects it in items).
# Per-property descriptions are omitted because shape_upsert already carries them.
_UPSERT_SHAPE_PARAMS = cast("dict[str, Any]", UpsertShape.parameters)
_UPSERT_MANY_ITEM_SCHEMA: dict[str, Any] = {
    **_UPSERT_SHAPE_PARAMS,
    "properties": {
        k: {pk: pv for pk, pv in v.items() if pk != "description"}
        for k, v in _UPSERT_SHAPE_PARAMS["properties"].items()
        if k != "page"
    },
}


class UpsertShapesMany(_AnyDocumentShapeTool):
    name: str | None = "shape_upsert_many"
    description: str = (
        "Create or edit several shapes in one call; each item takes shape_upsert's arguments except page. "
        "One Ctrl+Z undoes the whole batch. If an item fails, the shapes this call created are removed; "
        "edits before it stay."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "shapes": {
                "type": "array",
                "items": _UPSERT_MANY_ITEM_SCHEMA,
                "description": "List of shape_upsert argument objects (without page).",
            },
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": ["shapes"],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        items = arguments.get("shapes")
        if not isinstance(items, list) or not items:
            return False, "Parameter 'shapes' must be a non-empty list."
        upsert_tool = UpsertShape()
        for idx_item, item in enumerate(items):
            if not isinstance(item, dict):
                return False, f"Item {idx_item}: must be an object."
            if "page" in item:
                return False, f"Item {idx_item}: 'page' is not allowed inside items; pass 'page' at the top level."
            ok_item, err_item = upsert_tool.validate(item, doc_type=doc_type, caller=caller)
            if not ok_item:
                return False, f"Item {idx_item}: {err_item}"
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        created_shapes: list[tuple[Any, str]] = []
        edited_shapes: list[tuple[Any, str]] = []
        applied_edits: list[Any] = []
        items_out: list[dict[str, Any]] = []
        tracked_entries: list[tuple[dict[str, Any], Any]] = []
        warnings: list[str] = []
        any_tracked = False
        any_untracked = False
        # One page walk for the batch; a per-item walk makes the batch quadratic.
        taken_names = set(page_shape_names(page))

        failed_result: dict[str, Any] | None = None
        undo = WriterCompoundUndo(ctx.doc, _("WriterAgent: Shapes"))

        def drop_created() -> None:
            # Recorded, so that Undo finds the page as it was when the edits that stay were made.
            _remove_live_shapes(page, created_shapes, doc=ctx.doc, record=True)
            if not applied_edits:
                undo.close()
                undo.rollback_if_top()

        with undo:
            with ControllerLock(ctx.doc):
                for idx_item, item in enumerate(kwargs["shapes"]):
                    try:
                        res = _execute_upsert_shape(ctx, **item, page=actual_idx, taken_names=taken_names, invalidate=False)
                    except Exception as exc:
                        if not is_disposal(exc):
                            drop_created()
                        raise
                    if res.get("status") != "ok":
                        drop_created()
                        details = dict(res.get("details") or {})
                        details["item"] = idx_item
                        details["applied_edits"] = applied_edits
                        msg = f"Item {idx_item} failed: {res['message']}"
                        notes: list[str] = []
                        if created_shapes:
                            notes.append("shapes created in this batch were removed")
                        if applied_edits:
                            notes.append("earlier edits remain")
                        if notes:
                            msg += f" ({'; '.join(notes)})"
                        failed_result = make_tool_error(msg, code=res["code"], **details)
                        break

                    idx_val = res["index"]
                    if res.get("action") == "create":
                        shape_obj = page.getByIndex(idx_val)
                        created_shapes.append((shape_obj, res["name"]))
                    else:
                        _addr, edited, _parent, _err = find_shape_on_page(page, index=idx_val)
                        if _edit_moves_shape(item):
                            edited_shapes.append((edited, res["name"]))
                        # Keep dotted group-child addresses out of tracked_entries, which
                        # overwrites entry["index"] with a page-level ZOrder after the batch.
                        shape_obj = edited if isinstance(idx_val, int) else None
                        # Edits to shapes created in this batch are removed with them by drop_created,
                        # so exclude them from applied_edits (which drives the error message and undo rollback).
                        created_pos = _created_slot(created_shapes, res["name"], edited)
                        if created_pos is None:
                            applied_edits.append(res["name"] or idx_val)
                        else:
                            # Keep the entry's name current if the edit renamed the new shape.
                            created_shapes[created_pos] = (edited, res["name"])
                    entry: dict[str, Any] = {"action": res["action"], "index": idx_val, "name": res["name"]}
                    if shape_obj is not None:
                        tracked_entries.append((entry, shape_obj))
                    if "bbox" in res:
                        entry["bbox"] = res["bbox"]
                    items_out.append(entry)
                    for w in res.get("warnings") or ():
                        if w not in warnings:
                            warnings.append(w)
                    if res.get("warning") and res["warning"] not in warnings:
                        warnings.append(res["warning"])
                    if res.get("tracked") is True:
                        any_tracked = True
                    elif res.get("tracked") is False:
                        any_untracked = True

            writer = is_writer(ctx.doc)
            if writer:
                if created_shapes and failed_result is None:
                    flush_writer_layout(ctx.doc)
                    # Invalidate once after unlock so Writer paints the whole batch in one pass.
                    _try_writer_invalidate_and_pump(ctx.doc)
                if edited_shapes:
                    live_edited = [_live_shape(page, s_obj, name) for s_obj, name in edited_shapes]
                    _resync_writer_connectors_for(ctx.doc, page, live_edited)

            if failed_result is not None:
                return failed_result

        # Read each object's own ZOrder; a Name->slot map (_top_level_slots) can point at the wrong shape after renames.
        for entry, shape_obj in tracked_entries:
            live_obj = _live_shape(page, shape_obj, entry["name"])
            entry["index"] = int(live_obj.getPropertyValue("ZOrder"))
            if writer:
                # Items were read under lockControllers before Writer ran layout on unlock
                # and the CalcLayout flush above, so FrameRect and the derived bbox can be
                # stale until now.
                bbox = shape_bbox(live_obj, writer=True)
                if bbox is not None:
                    entry["bbox"] = bbox

        out: dict[str, Any] = {"status": "ok", "page": actual_idx, "shapes": items_out}
        if warnings:
            out["warnings"] = warnings
        # Each item already decided tracked from what LibreOffice recorded; the batch
        # only combines those results. A mixed item's warning is already in warnings.
        if any_tracked:
            flag_tracked(out)
        if any_untracked:
            flag_untracked(
                out,
                ctx.doc,
                _(_UNTRACKED_SHAPE_INSERT_WARNING if created_shapes else _SHAPE_EDIT_UNTRACKED_WARNING),
            )
        return out


def _is_writer_text_frame(shape: Any) -> bool:
    # Writer frames, pictures and embedded objects all report FrameShape, and the
    # service tells a text frame apart.
    return shape.getShapeType() == "FrameShape" and supports_service(shape, "com.sun.star.text.TextFrame")


_TEXT_FRAME_TEXT_EDIT_KEYS = frozenset({"text", "text_color", "font_size", "font_name", "bold", "italic"})
# Keys that identify the shape or only modify another parameter, so they are not
# themselves an untracked text-frame change. ``gradient_angle`` does nothing without
# a ``gradient`` that applied, and ``rotation_origin`` does nothing without
# ``rotation_angle``, which a text frame refuses.
_TEXT_FRAME_NON_EDIT_KEYS = frozenset(
    {"action", "page", "index", "shape_type", "origin", "closed", "gradient_angle", "rotation_origin"}
)


def _text_frame_text_edit_applied(kwargs: dict[str, Any], failed_props: list[str]) -> bool:
    """True when this call applied at least one requested text or character property."""
    failed = set(failed_props)
    if "text" in kwargs and "text" not in failed:
        return True
    requested = _requested_character_uno_names(kwargs)
    if not requested or "text_properties" in failed:
        return False
    return any(name not in failed for name in requested)


def _text_frame_applied_non_text_property(
    kwargs: dict[str, Any], failed_props: list[str], *, name_changed: bool
) -> bool:
    """True when this text-frame edit applied a property Writer does not record.

    Identification keys and parameters that only modify another one are not edits.
    ``name`` counts only when it really changed. A parameter in *failed_props* did
    not change the frame.
    """
    failed = set(failed_props)
    for key, value in kwargs.items():
        if key in _TEXT_FRAME_NON_EDIT_KEYS or key in _TEXT_FRAME_TEXT_EDIT_KEYS:
            continue
        if key == "name" and not name_changed:
            continue
        if key in failed or value in (None, ""):
            continue
        return True
    return False


def _text_frame_edit_was_recorded(
    doc: Any,
    shape: Any,
    kwargs: dict[str, Any],
    is_text_frame: bool,
    failed_props: list[str],
) -> bool:
    """True when this text-frame edit left a tracked change on the frame's text.

    Writer records Insert/Delete for a text replace and a Format redline for character
    formatting, but only while the document is recording. Review mode Record/Wait with
    ``RecordChanges`` off records nothing here, because ``shape_upsert`` opens no review
    session. A later format can fold into an existing redline without raising the
    redline count, so the report follows overlap on the frame text. Fill and name writes
    record nothing, even when the frame already holds redlines from an earlier edit.
    """
    if not (
        is_text_frame
        and is_recording_changes(doc)
        and _text_frame_text_edit_applied(kwargs, failed_props)
    ):
        return False
    text = shape.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    return has_redline_overlapping(doc, cursor)


def _is_writer_embedded(shape: Any) -> bool:
    return supports_service(shape, "com.sun.star.text.TextEmbeddedObject")


def _child_name(shape: Any) -> str:
    return str(uno_read(lambda: shape.Name, "") or "")


def _top_level_slots(page: Any) -> dict[str, int | None]:
    """Page slot for each page-unique top-level shape Name in one walk.

    Walks every depth via ``iter_shape_addresses`` so a top-level Name that is
    also used inside a group maps to ``None`` instead of hiding the duplicate
    from ``_lookup_ref``.
    """
    slots: dict[str, int | None] = {}
    for addr, shape, _parent in iter_shape_addresses(page):
        name = _child_name(shape)
        if not name:
            continue
        if "." in addr or name in slots:
            slots[name] = None
        else:
            slots[name] = int(addr)
    return slots


def _is_name_ref(ref: Any) -> bool:
    """True when *ref* is a non-empty string that is not an index or dotted index path."""
    if not isinstance(ref, str):
        return False
    stripped = ref.strip()
    return bool(stripped) and not is_index_ref(stripped)


def _resolve_top_level_name_refs(page: Any, refs: list[Any]) -> list[Any]:
    """Rewrite unique top-level Name refs to page slots in one walk.

    Indices, dotted paths, all-digit strings, missing names, nested names, and
    duplicate top-level names are left untouched so ``_lookup_ref`` handles
    their resolution and error messages unchanged.
    """
    if not any(_is_name_ref(ref) for ref in refs):
        return refs
    slots = _top_level_slots(page)
    out: list[Any] = []
    for ref in refs:
        if _is_name_ref(ref):
            slot = slots.get(ref.strip())
            if slot is not None:
                out.append(slot)
                continue
        out.append(ref)
    return out


def _has_ancestor_address(addr: int | str, addr_set: set[int | str]) -> bool:
    """Return True when a dotted *addr* has a containing group address in *addr_set*."""
    if isinstance(addr, int):
        return False
    parts = addr.split(".")
    if int(parts[0]) in addr_set:
        return True
    return any(".".join(parts[:k]) in addr_set for k in range(2, len(parts)))


class DeleteShapesMany(_AnyDocumentShapeTool):
    name: str | None = "shape_delete_many"
    description: str = "Delete several shapes by index, Name or match pattern as one undo step. Writer pictures are refused; use shape_delete."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "indices": {
                "type": "array",
                "items": {"type": ["integer", "string"]},
                "description": "List of shape indices, dotted paths, or Names.",
            },
            "match": {"type": "string", "description": "Case-sensitive fnmatch glob on shape Name."},
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        if "indices" not in arguments and "match" not in arguments:
            return False, "Pass indices or match to select shapes to delete."
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        refs: list[Any] = list(kwargs.get("indices") or ())
        if kwargs.get("match") is not None:
            refs.extend(_matching_addresses(page, kwargs["match"]))

        resolved, err_res = _lookup_refs(page, refs)
        if err_res is not None:
            return err_res
        if not resolved:
            return self._tool_error("No shapes matched to delete.", code="INVALID_PARAM")

        addresses = [addr for addr, _s, _p in resolved]
        addr_set = set(addresses)
        resolved = [(addr, shape, parent) for addr, shape, parent in resolved if not _has_ancestor_address(addr, addr_set)]

        if is_writer(ctx.doc):
            for addr, shape, _parent in resolved:
                if is_graphic(shape):
                    return self._tool_error(
                        "Writer pictures cannot be deleted with shape_delete_many; use shape_delete.",
                        code="INVALID_PARAM",
                    )
                err = _grouped_text_box_refusal(ctx, addr, shape)
                if err is not None:
                    return err

        # Ancestors were already dropped above; sort reverse by path so sibling
        # indices stay valid as each target is removed.
        resolved.sort(key=lambda item: tuple(int(p) for p in str(item[0]).split(".")), reverse=True)
        has_group_member = any(isinstance(addr, str) for addr, _s, _p in resolved)

        with UndoStepOrRollback(ctx.doc, _("WriterAgent: Delete shapes"), what="these shape deletions"):
            for addr, shape, parent in resolved:
                _remove_with_text_boxes(ctx, addr, shape, parent)

        out: dict[str, Any] = {"status": "ok", "page": actual_idx, "deleted": len(resolved)}
        if has_group_member:
            out["warnings"] = [_(_GROUP_MEMBER_DELETE_WARNING)]
        flag_untracked(out, ctx.doc, _(_SHAPE_DELETE_UNTRACKED_WARNING))
        return out


class UngroupShape(_AnyDocumentShapeTool):
    name: str | None = "shape_ungroup"
    description: str = "Split a top-level group back into its shapes; returns their Names."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "index": {
                "type": ["integer", "string"],
                "description": "0-based index or Name of the group.",
            },
            "name": {"type": "string", "description": "Group Name."},
            "page": DRAW_PAGE_PROPERTY,
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        if "index" not in arguments and not _wanted_name(arguments):
            return False, "Pass index or name to address the group."
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        if "index" in kwargs:
            addr, shape, parent, err_res = _lookup_ref(page, kwargs["index"])
        else:
            addr, shape, parent, err_res = _lookup_ref(page, kwargs["name"], by_name=True)
        if err_res is not None:
            return err_res
        assert addr is not None and shape is not None and parent is not None
        if not uno_same(parent, page):
            return self._tool_error(
                f"Cannot ungroup {addr}: only top-level groups can be ungrouped.",
                code="INVALID_PARAM",
            )
        if not is_group(shape):
            return self._tool_error("Target shape is not a group.", code="INVALID_PARAM")

        if is_writer(ctx.doc):
            refusal = _group_crash_refusal(ctx.doc, "ungroup", [(addr, shape)])
            if refusal is not None:
                return refusal
        names = [_child_name(child) for _idx, child in iter_children(shape)]
        page.ungroup(shape)
        return {"status": "ok", "page": actual_idx, "names": names}


class PageGetInfo(_AnyDocumentShapeTool):
    name: str | None = "page_get_info"
    description: str = (
        "Paper size, margins and printable area in 1/100 mm, in the coordinates shape_upsert uses for origin "
        "(Writer reads the page style at the cursor). fit_width and fit_height add fit: the largest box of that shape "
        "inside the printable area."
    )
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE]
    doc_types: list[str] | None = ["writer", "draw", "impress"]
    is_mutation: bool | None = False
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "page": DRAW_PAGE_PROPERTY,
            "origin": {
                "type": "string",
                "enum": ["margin", "page"],
                "description": "Coordinate origin: 'margin' (Writer default) or 'page' (Draw/Impress).",
            },
            "fit_width": {"type": "number", "description": "Target aspect width for fit box calculation."},
            "fit_height": {"type": "number", "description": "Target aspect height for fit box calculation."},
            "align": {
                "type": "string",
                "enum": ["center", "top_left"],
                "description": "Alignment of fit box inside printable area (default 'center').",
            },
        },
        "required": [],
    }

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "Invalid arguments"
        has_fw = "fit_width" in arguments
        has_fh = "fit_height" in arguments
        if has_fw != has_fh:
            return False, "Pass both fit_width and fit_height together."
        if has_fw and (arguments["fit_width"] <= 0 or arguments["fit_height"] <= 0):
            return False, "fit_width and fit_height must be positive."
        return True, None

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        writer = is_writer(ctx.doc)
        origin = kwargs.get("origin") or ("margin" if writer else "page")
        if origin == "margin" and not writer:
            return make_tool_error(
                "origin='margin' is only supported in Writer; Draw and Impress always use 'page'.",
                code="INVALID_PARAM",
                parameter="origin",
            )
        page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)
        info = page_box(ctx.doc, page)
        if info is None:
            return make_tool_error("No page size available.")

        paper = info["paper"]
        margins = info["margins"]
        pw, ph = printable_size(info)
        px, py = (0, 0) if origin == "margin" else (margins["left"], margins["top"])
        printable = {"x": px, "y": py, "width": pw, "height": ph}

        out: dict[str, Any] = {
            "status": "ok",
            "page": actual_idx,
            "origin": origin,
            "landscape": info["landscape"],
            "paper": paper,
            "margins": margins,
            "printable": printable,
        }
        if "style" in info:
            out["style"] = info["style"]
        if "fit_width" in kwargs and "fit_height" in kwargs:
            if pw <= 0 or ph <= 0:
                return make_tool_error(
                    "Printable area is empty (margins are at least as large as the paper).",
                    code="INVALID_PARAM",
                )
            (fx, fy, fw, fh), scale = layout.fit_box(
                (px, py, pw, ph),
                kwargs["fit_width"],
                kwargs["fit_height"],
                kwargs.get("align", "center"),
            )
            out["fit"] = {"x": fx, "y": fy, "width": fw, "height": fh, "scale": scale}
        return out
