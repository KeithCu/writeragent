# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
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
"""Chart tools (chart_list, chart_get_info, chart_upsert, chart_delete) for Calc, Writer, Draw, and Impress.

This module is the single owner of those four tool names for every app. Writer
charts operate on the active Writer context but use the same UNO paths as Calc
chart tools (embedded chart / sheet-style APIs), not a dedicated chart2
Writer-only module.

Recognized chart CLSIDs include classic OLE, SO3_SCH_CLASSID_60, LibreOffice OLE
embed IDs, and the runtime Writer draw-page shape id (12d37028-0b55-463d-863a-211463e2c59f,
from native test assertions rather than the factory CLSID).
"""
from __future__ import annotations

import copy
from functools import partial
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Iterator, Literal, NamedTuple, NoReturn, cast

from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback, WriterCompoundUndo, add_shape_insert_undo, add_undo_action, unlocked_undo_manager
from plugin.framework.color import parse_color_to_uno_int
from plugin.doc.visual_helpers import color_param, flush_writer_layout

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.calc.address_utils import format_range_address, parse_address, qualify_a1
from plugin.calc.base import ToolCalcChartBase
from plugin.calc.bridge import CalcBridge
from plugin.framework.doc_type import DOCUMENT_SERVICES, DocumentType, get_document_type
from plugin.framework.errors import (
    CalcError,
    ToolExecutionError,
    WriterAgentException,
    document_is_disposed,
    is_disposal,
    make_tool_ok,
    name_miss_details,
    resolve_exception_message,
)
from plugin.framework.i18n import _
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import enum_has_more, get_desktop, uno_same
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.writer.recorded_edit import flag_tracked, flag_untracked, flag_untracked_delete, record_write
from plugin.writer.record_changes import insert_recorded_content
from plugin.writer.specialized_base import ToolWriterChartBase
from plugin.writer.target_resolver import request_selection_range
import uno
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH

_MAX_CHART_DATA_CELLS = 10_000


class ChartRef(NamedTuple):
    host: Any
    parent: Any
    kind: Literal["calc_sheet", "writer_embed", "draw_page"]
    page_index: int | None = None


log = logging.getLogger(__name__)

# CLSID that existing sheet charts and older embeds report; only recognized here, never written.
CHART_CLSID = "12DCAE36-07DA-43C1-9C17-56A938C64445"
# Draw/Impress OLE2Shape: add shape to page first, then set CLSID (OOo wiki sample)
CHART_CLSID_DRAW_OLE = "12DCAE26-281F-416F-A234-C3086127382E"
_OLE2_SHAPE = "com.sun.star.drawing.OLE2Shape"

# Recognized chart CLSIDs across Calc, Writer, and Draw.
# 12d37028-... is the runtime Writer shape CLSID asserted in native tests.
# d415cd93-... and 0dd0a57f-... are OLE embed IDs mapped to the chart class in LibreOffice.
RECOGNIZED_CHART_CLSIDS: frozenset[str] = frozenset({
    CHART_CLSID.lower(),
    CHART_CLSID_DRAW_OLE.lower(),
    "12d37028-0b55-463d-863a-211463e2c59f",
    "d415cd93-35c4-4c6f-819d-a664a1c813ae",
    "0dd0a57f-cf3b-4fd2-bda4-9442719b2a73",
})


def _normalize_clsid_value(clsid: Any) -> str:
    """Coerce UNO CLSID (string, ByteSequence, etc.) to a comparable string.

    ``uno.ByteSequence`` is not ``bytes``. Unwrap ``.value`` (some bridges
    use ``.Value``) before the bytes/string checks, or ``str(seq)`` is
    ``<ByteSequence instance ...>`` and chart embeds disappear from
    list/get/delete/resolve.
    """
    if clsid is None:
        return ""
    for attr in ("Value", "value"):
        payload = getattr(clsid, attr, None)
        if isinstance(payload, (bytes, bytearray)):
            clsid = payload
            break
    if isinstance(clsid, str):
        return clsid
    if isinstance(clsid, (bytes, bytearray)):
        return clsid.decode("ascii", errors="replace")
    return str(clsid)


def _clsid_key(clsid: Any) -> str:
    return _normalize_clsid_value(clsid).strip().lower().strip("{}")


def is_chart_clsid(clsid: Any) -> bool:
    key = _clsid_key(clsid)
    return bool(key) and key in RECOGNIZED_CHART_CLSIDS


def _is_chart_host(host: Any, *, is_embed: bool = False) -> bool:
    """True when *host* is a valid chart object."""
    if host is None:
        return False
    try:
        raw = getattr(host, "CLSID", None)
    except Exception as exc:
        if is_disposal(exc):
            raise
        raw = None

    key = _clsid_key(raw)
    if key:
        return key in RECOGNIZED_CHART_CLSIDS

    # Missing CLSID: Writer embeds fall back to getDiagram() check
    if is_embed:
        try:
            chart_doc = _chart_document_from_host(host)
            if chart_doc is not None and hasattr(chart_doc, "getDiagram"):
                return chart_doc.getDiagram() is not None
        except Exception as exc:
            if is_disposal(exc):
                raise
    return False


def _is_chart_shape(shape: Any, shape_type: str | None) -> bool:
    return shape_type == _OLE2_SHAPE and _is_chart_host(shape, is_embed=False)


def _chart_document_from_host(host: Any) -> Any | None:
    """Chart model from a sheet chart, Writer embed, or Draw/Impress OLE2 shape.
    Handles the extra layer of com.sun.star.embed.XEmbeddedObject for Writer.
    """
    if host is None:
        return None

    # 1. Try getEmbeddedObject (Standard for Writer TextEmbeddedObject)
    try:
        if hasattr(host, "getEmbeddedObject"):
            ed = host.getEmbeddedObject()
            log.debug("Host.getEmbeddedObject() -> %s", ed)
            if ed:
                if hasattr(ed, "Component"):
                    comp = ed.Component
                    if comp is not None:
                        return comp
                return ed
    except Exception as e:
        # Re-raise document disposal; other errors look like a missing chart host.
        if is_disposal(e):
            raise
        log.debug("_chart_document_from_host getEmbeddedObject failed: %s", e)

    # 2. Try Model/Component properties (Standard for Shapes)
    try:
        m = getattr(host, "Model", None)
        if m is not None:
            return m
        c = getattr(host, "Component", None)
        if c is not None:
            return c
    except Exception as exc:
        if is_disposal(exc):
            raise

    return None


# Tolerance in 1/100 mm, above the gap of 1 seen between chart and frame size in Word files; a larger
# difference is left alone.
_CHART_SIZE_ROUNDING = 10


def _start_writer_chart(doc: Any, chart_obj: Any) -> None:
    """Start a Writer chart's model so that reading it does not break Undo.

    A chart from a Word file can be 0.01 mm off the size of its frame. Once the chart is
    running, every save and Undo then sets the frame size again, which adds a "Change style"
    step that Undo cannot get past. Giving the frame the chart's size stops that. Starting and
    sizing the chart can add the same step through a later layout of its frame, so both happen
    off the undo stack, followed by that layout, and a read leaves the modified flag as it was.
    """
    modified = doc.isModified()
    with UndoLock(doc):
        if _chart_document_from_host(chart_obj) is not None:
            area = chart_obj.ExtendedControlOverEmbeddedObject.getVisualAreaSize(1)  # 1 = embed.Aspects.MSOLE_CONTENT
            size = chart_obj.Size
            if 0 < max(abs(area.Width - size.Width), abs(area.Height - size.Height)) <= _CHART_SIZE_ROUNDING:
                chart_obj.Size = area
            # Lay the whole document out now, while undo is locked. Left to idle time, the layout
            # resizes the started chart with undo recording on (SwOleClient::ViewChanged,
            # sw/source/uibase/uiview/swcli.cxx).
            flush_writer_layout(doc)
    if not modified:
        doc.setModified(False)


def _strip_chart_schema_for_doc_type(properties: dict[str, Any], doc_type: str | None) -> None:
    """Drop fields that are invalid for *doc_type* (in-place)."""
    if doc_type == "calc":
        properties.pop("headers", None)
        properties.pop("rows", None)
        properties.pop("page", None)
        if "position" in properties:
            properties["position"] = {
                "type": "string",
                "description": "Cell address for chart placement (Calc only, e.g. 'A1').",
            }
    elif doc_type in ("writer", "draw", "impress"):
        properties.pop("data_range", None)
        properties.pop("sheet", None)
        properties.pop("has_header", None)
        if doc_type == "writer":
            properties.pop("page", None)
            if "position" in properties:
                properties["position"] = {
                    "type": "string",
                    "description": "Insertion position: 'cursor' to insert at view cursor, or 'end' (default) to insert at end of document.",
                }
        else:
            properties.pop("position", None)


def _listed_chart_name(shape_or_name: Any) -> str:
    # Tip: a made-up Chart_{page}_{index} is not the shape's name, so get/edit/delete cannot find it.
    name = getattr(shape_or_name, "Name", shape_or_name)
    return name if isinstance(name, str) and name else ""


def _headers_rows_error(headers: Any, rows: Any, *, missing: str) -> str | None:
    """Return a validation error for *headers* and *rows*, or None when valid.

    ToolBase.validate already refused a non-array headers or rows, but it does
    not read items or lengths, so those checks live here.
    """
    if not headers or not rows:
        return missing
    if len(headers) < 2:
        return "Parameter 'headers' must contain at least 2 elements"
    for idx, h in enumerate(headers):
        if isinstance(h, bool) or not isinstance(h, (str, int, float)):
            return f"Header at index {idx} must be a string or number, not {type(h).__name__}"

    if len(rows) * len(headers) > _MAX_CHART_DATA_CELLS:
        return f"Chart data size ({len(rows)} rows x {len(headers)} columns = {len(rows) * len(headers)} cells) exceeds limit of {_MAX_CHART_DATA_CELLS} cells"

    expected_len = len(headers)
    for r_idx, r in enumerate(rows):
        if not isinstance(r, (list, tuple)):
            return f"Row {r_idx} must be an array"
        if len(r) != expected_len:
            return f"Row {r_idx} length ({len(r)}) does not match headers length ({expected_len})"
        cat = r[0]
        if cat is None or isinstance(cat, bool) or not isinstance(cat, (str, int, float)):
            return f"Category label at row {r_idx} must be a string or number"
        for c_idx, val in enumerate(r[1:], start=1):
            if val is None:
                return f"Value at row {r_idx}, column {c_idx} cannot be None"
            if isinstance(val, bool):
                return f"Value at row {r_idx}, column {c_idx} cannot be boolean"
            if isinstance(val, str) and not val.strip():
                return f"Value at row {r_idx}, column {c_idx} cannot be blank"
            try:
                num = float(val)
                if not math.isfinite(num):
                    return f"Value at row {r_idx}, column {c_idx} ({val!r}) must be a finite number"
            except (ValueError, TypeError):
                return f"Value at row {r_idx}, column {c_idx} ({val!r}) must be a number"

    return None


def _chart_name_from_kwargs(kwargs: dict[str, Any]) -> str | None:
    """Return a non-blank chart name from kwargs, or None when omitted."""
    raw = kwargs.get("name")
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def _pick_chart_name(existing: set[str], kwargs: dict[str, Any]) -> str:
    """Return the requested chart name or the lowest unused ``Chart_N``.

    A requested name already present in *existing* is the caller's mistake and
    is refused as ``INVALID_PARAM`` rather than silently renamed.
    """
    requested = _chart_name_from_kwargs(kwargs)
    if requested:
        if requested in existing:
            raise ToolExecutionError(f"Chart name '{requested}' is already used.", code="INVALID_PARAM")
        return requested
    idx = 0
    while f"Chart_{idx}" in existing:
        idx += 1
    return f"Chart_{idx}"


def _validate_chart_upsert(kwargs: dict[str, Any], doc_type: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
    """Validate parameters for chart_upsert (create or edit by name lookup)."""
    if doc_type == "writer" and "position" in kwargs:
        pos = kwargs["position"]
        if pos not in ("cursor", "end"):
            return False, f"Invalid position '{pos}' for Writer chart: must be 'cursor' or 'end'"

    name = _chart_name_from_kwargs(kwargs)
    if name:
        headers = kwargs.get("headers")
        rows = kwargs.get("rows")
        if headers is not None or rows is not None:
            err = _headers_rows_error(
                headers,
                rows,
                missing="Both 'headers' and 'rows' are required when updating chart data",
            )
            if err:
                return False, err
        return True, None

    # By design validate has only the caller's doc_type: anything but "calc"
    # takes the headers/rows path. upsert_chart holds the document and makes
    # the authoritative check (docs/calc/charts.md "Validation and doc_type").
    req_err = _create_requirements_error(kwargs, is_calc=(doc_type == "calc"))
    if req_err:
        return False, req_err
    return True, None


CHART_SERVICE_MAP = {
    "bar": "com.sun.star.chart.BarDiagram",
    "column": "com.sun.star.chart.BarDiagram",
    "line": "com.sun.star.chart.LineDiagram",
    "pie": "com.sun.star.chart.PieDiagram",
    "scatter": "com.sun.star.chart.XYDiagram",
    "area": "com.sun.star.chart.AreaDiagram",
    "donut": "com.sun.star.chart.DonutDiagram",
    "net": "com.sun.star.chart.NetDiagram",
    "stock": "com.sun.star.chart.StockDiagram",
    "bubble": "com.sun.star.chart.BubbleDiagram",
}

# LibreOffice accepts Dim3D, Stacked and Percent on every diagram, but draws stock and bubble
# empty in 3D and sums y values on a stacked scatter
# (CandleStickChart::createShapes, chart2/source/view/charttypes/CandleStickChart.cxx:76;
# Diagram::setStackMode, chart2/source/model/main/Diagram.cxx).
_KEPT_DIAGRAM_FLAGS: dict[str, tuple[str, frozenset[str]]] = {
    "is_3d": ("Dim3D", frozenset({"bar", "column", "line", "area", "pie", "donut", "scatter"})),
    "stacked": ("Stacked", frozenset({"bar", "column", "line", "area", "net"})),
    "percent": ("Percent", frozenset({"bar", "column", "line", "area", "net"})),
}


def _kept_diagram_flags(old_diagram: Any, chart_type: str, kwargs: dict[str, Any]) -> dict[str, bool]:
    """Return enabled flags from *old_diagram* that *chart_type* supports and *kwargs* leaves unset."""
    kept = {
        key: True
        for key, (prop, supported) in _KEPT_DIAGRAM_FLAGS.items()
        if chart_type in supported and kwargs.get(key) is None and getattr(old_diagram, prop) is True
    }
    # Stacked and Percent share one StackMode in LibreOffice (WrappedStackingProperty,
    # chart2/source/controller/chartapiwrapper/DiagramWrapper.cxx), and _apply_chart_styling
    # writes Percent after Stacked, so any explicit stacked value must drop kept percent.
    if kwargs.get("stacked") is not None:
        kept.pop("percent", None)
    return kept


def _axis_title_shape_string(shape: Any, value: str | None) -> str | None:
    """Read or write axis title text on a diagram title shape (ChartAxis*Supplier).

    Returns None when the shape has no ``String`` property, so the caller does not log a write that did not happen.
    """
    if shape is None or not hasattr(shape, "String"):
        return None
    if value is not None:
        shape.String = value
        return value
    return shape.String


def _process_events(ctx: Any, *, deadline: float | None = None) -> bool:
    """Pump UI events once so chart object names and models can settle.

    Returns True only when an idle pump finished. False means idle did not
    arrive (testing, headless, past *deadline*, or the pump did
    not run). The test-harness case returns False because
    ``process_events_to_idle`` refuses to pump under ``Policy.test_inline``
    (``vcl_pumping.py``) and headless runs have no active frame. Callers must
    stop instead of spinning on the UI thread.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return False
    try:
        # Bypass if running in headless mode (no active frame) to avoid event pump hangs during chart rendering
        desktop = get_desktop(ctx)
        if desktop and desktop.getActiveFrame() is None:
            return False

        return bool(process_events_to_idle(ctx))
    except Exception:
        # Avoid letting UI event processing crash the tool
        log.debug("chart event pump failed", exc_info=True)
        return False


# Total budget for re-pumping while the embedded chart model appears. A pump that
# never reaches idle must not repeat; processEventsToIdle itself has no timeout,
# so this caps further pumps.
_WRITER_CHART_MODEL_WAIT_SEC = 0.5


def _await_writer_chart_document(chart_obj: Any, ctx: Any) -> Any | None:
    """Poll for an embedded Writer chart model without spinning the UI thread.

    Stop at a hard timeout, and stop immediately when a pump does not
    report that idle was reached. A fixed retry count with no deadline
    keeps calling ``_process_events``, and ``processEventsToIdle`` does
    not return when idle never arrives, which freezes the UI thread.
    """
    deadline = time.monotonic() + _WRITER_CHART_MODEL_WAIT_SEC
    chart_doc = _chart_document_from_host(chart_obj)
    if chart_doc is not None:
        log.info("Obtained chart model")
        return chart_doc
    while time.monotonic() < deadline:
        log.debug("Model missing, pumping events...")
        idle_reached = _process_events(ctx, deadline=deadline)
        chart_doc = _chart_document_from_host(chart_obj)
        if chart_doc is not None:
            log.info("Obtained chart model")
            return chart_doc
        if not idle_reached:
            log.debug("Writer chart model wait stopped: idle did not arrive")
            return None
        # No sleep between pumps. time.sleep here holds SolarMutex, so
        # worker threads waiting on the mutex stall. The next pump's VCL
        # yield is where they get it, and the deadline above bounds the loop.
    log.debug("Writer chart model wait hit total timeout (%.2fs)", _WRITER_CHART_MODEL_WAIT_SEC)
    return None


# ChartLegend.Alignment takes a ChartLegendPosition (offapi/com/sun/star/chart/ChartLegendPosition.idl); there is no ChartLegendAlignment type.
_CHART_LEGEND_POSITION_ENUM = "com.sun.star.chart.ChartLegendPosition"
_LEGEND_POSITION_MEMBER = {
    "top": "TOP",
    "bottom": "BOTTOM",
    "left": "LEFT",
    "right": "RIGHT",
}


# Shared parameters for Create and Edit
CHART_PROPERTIES: dict[str, Any] = {
    "sheet": {"type": "string", "description": "Sheet name where the chart should be placed (Calc only, defaults to active sheet)."},
    "page": page_index_param("Draw/Impress only; omitted page means the current page, otherwise page 0."),
    "data_range": {"type": "string", "description": "Cell range or named range for chart data (Calc only, required for create, e.g. 'A1:B10' or 'SalesData')."},
    "has_header": {"type": "boolean", "description": "Whether the first row/column of data_range contains header and category labels (Calc only, defaults to true)."},
    "headers": {"type": "array", "items": {"type": ["string", "number"]}, "description": "Category/series column headers (Writer/Draw only, required for create, e.g. ['Month', 'Sales', 'Expenses'])."},
    "rows": {
        "type": "array",
        "items": {"type": "array", "description": "Row containing category label as first element, followed by numeric values."},
        "description": "2D array of category labels and values (Writer/Draw only, required for create, e.g. [['Jan', 100, 80], ['Feb', 150, 110]]).",
    },
    "chart_type": {"type": "string", "enum": list(CHART_SERVICE_MAP.keys()), "description": "Type of chart to create or update to (required for create)."},
    "title": {"type": "string", "description": "Chart title."},
    "subtitle": {"type": "string", "description": "Chart subtitle."},
    "is_3d": {"type": "boolean", "description": "Enable 3D mode."},
    "stacked": {"type": "boolean", "description": "Stacked data series."},
    "percent": {"type": "boolean", "description": "Percentage stacked."},
    "x_axis_title": {"type": "string", "description": "Title for X axis."},
    "y_axis_title": {"type": "string", "description": "Title for Y axis."},
    "legend_position": {"type": "string", "enum": ["none", "top", "bottom", "left", "right"], "description": "Legend position."},
    "has_legend": {"type": "boolean", "description": "Whether the chart has a legend."},
    "position": {"type": "string", "description": "Cell address (Calc) or anchoring position (Writer/Draw)."},
    "bg_color": color_param("Chart area background color (hex: #FF0000 or name: green)."),
    "colors": {"type": "array", "items": color_param("Series color (hex: #FF0000 or name: green)."), "description": "List of hex/named colors to apply to each data series."},
}

# List/get/delete: sheet/page narrow the search, not placement (wording differs from upsert create).
_CHART_LOOKUP_SHEET: dict[str, Any] = {
    "type": "string",
    "description": "Sheet to search for the chart (Calc only; omit to search all sheets).",
}
_CHART_LOOKUP_PAGE: dict[str, Any] = page_index_param("The page to search. Draw/Impress only.")


def _create_requirements_error(kwargs: dict[str, Any], *, is_calc: bool) -> str | None:
    """Return a validation message when create fields are incomplete, or None when satisfied."""
    if not kwargs.get("chart_type"):
        return "Parameter 'chart_type' is required to create a chart"
    if is_calc:
        if not kwargs.get("data_range"):
            return "Parameter 'data_range' is required to create a chart in Calc"
        return None
    return _headers_rows_error(
        kwargs.get("headers"),
        kwargs.get("rows"),
        missing="Both 'headers' and 'rows' are required to create a chart in Writer or Draw/Impress",
    )


def _named_chart_miss_message(chart_name: str, req_err: str | None, kwargs: dict[str, Any], *, is_calc: bool) -> str:
    if req_err and kwargs.get("chart_type"):
        if is_calc and not kwargs.get("data_range"):
            return f"Chart '{chart_name}' not found; to create it also pass data_range"
        if not is_calc and (not kwargs.get("headers") or not kwargs.get("rows")):
            return f"Chart '{chart_name}' not found; to create it also pass headers and rows"
    return f"Chart '{chart_name}' not found."


def _chart_step(warnings: list[str], label: str, fn: Callable[[], None]) -> None:
    """Run a styling step, recording non-fatal failures as warnings while re-raising disposal."""
    try:
        fn()
    except Exception as exc:
        if is_disposal(exc):
            raise
        msg = _format_chart_exception_msg(exc)
        warnings.append(f"Failed to set {label}: {msg}")
        log.warning("Setting chart %s failed: %s", label, exc)


def _set_diagram_flag(diagram: Any, prop: str, value: Any, warnings: list[str]) -> None:
    if value is None:
        return
    if hasattr(diagram, prop):
        def _apply() -> None:
            setattr(diagram, prop, value)
            log.debug("Set diagram %s: %s", prop, value)
        _chart_step(warnings, prop, _apply)
    else:
        warnings.append(f"Diagram does not support {prop}")


def _set_axis_title(diagram: Any, axis: str, value: Any, warnings: list[str]) -> None:
    if value is None or not hasattr(diagram, f"Has{axis}AxisTitle"):
        return

    def _set_axis() -> None:
        # An empty string needs no flag off: an axis title with empty text already reads as off
        # (WrappedAxisTitleExistenceProperty::getPropertyValue,
        # chart2/source/controller/chartapiwrapper/WrappedAxisAndGridExistenceProperties.cxx).
        setattr(diagram, f"Has{axis}AxisTitle", True)
        getter = getattr(diagram, f"get{axis}AxisTitle")
        written = _axis_title_shape_string(getter(), value)
        if written is not None:
            log.debug("Set %s axis title: '%s'", axis, written)

    _chart_step(warnings, f"{axis} axis title", _set_axis)


def _apply_chart_styling(chart_doc: Any, **kwargs: Any) -> list[str]:
    """Apply enhanced styling properties to a chart document."""
    warnings: list[str] = []
    diagram = chart_doc.getDiagram()
    if not diagram:
        warnings.append("No diagram found on chart document.")
        log.warning("No diagram found on chart document.")
        return warnings

    # 1. 3D Mode, Stacking, Percent
    stacked = kwargs.get("stacked")
    percent = kwargs.get("percent")
    _set_diagram_flag(diagram, "Dim3D", kwargs.get("is_3d"), warnings)
    _set_diagram_flag(diagram, "Stacked", stacked, warnings)
    # In LibreOffice Stacked and Percent share one StackMode (DiagramWrapper.cxx),
    # and setting Stacked=False does not clear Percent.
    if stacked is False and percent is None and diagram.Percent:
        percent = False
    _set_diagram_flag(diagram, "Percent", percent, warnings)

    # 2. Bar/Column Orientation
    chart_type = kwargs.get("chart_type")
    if chart_type in ["bar", "column"]:
        _set_diagram_flag(diagram, "Vertical", chart_type == "bar", warnings)

    # 3. Titles
    def _apply_chart_title(prop: str, getter: str, text: str, label: str) -> None:
        def _set() -> None:
            # An empty title or subtitle is switched off, because its flag only asks whether a title
            # object exists. Loading a file switches the main title on, which creates it with the text
            # "main-title" (WrappedHasMainTitleProperty::setPropertyValue,
            # chart2/source/controller/chartapiwrapper/ChartDocumentWrapper.cxx).
            setattr(chart_doc, prop, bool(text))
            if text:
                getattr(chart_doc, getter)().String = text
            log.debug("Set chart %s: '%s'", label, text)
        _chart_step(warnings, label, _set)

    title = kwargs.get("title")
    if title is not None:
        _apply_chart_title("HasMainTitle", "getTitle", title, "main title")

    subtitle = kwargs.get("subtitle")
    if subtitle is not None:
        _apply_chart_title("HasSubTitle", "getSubTitle", subtitle, "subtitle")

    _set_axis_title(diagram, "X", kwargs.get("x_axis_title"), warnings)
    _set_axis_title(diagram, "Y", kwargs.get("y_axis_title"), warnings)

    # 4. Legend
    has_legend = kwargs.get("has_legend")
    if has_legend is not None:
        _chart_step(warnings, "legend visibility", lambda: setattr(chart_doc, "HasLegend", has_legend))

    legend_pos = kwargs.get("legend_position")
    if legend_pos:
        if legend_pos == "none":
            _chart_step(warnings, "legend position", lambda: setattr(chart_doc, "HasLegend", False))
        elif legend_pos in _LEGEND_POSITION_MEMBER:
            if has_legend is False:
                msg = f"legend_position '{legend_pos}' ignored because has_legend is false"
                warnings.append(msg)
                log.warning("%s", msg)
            else:
                def _set_legend_pos() -> None:
                    # legend_position implies HasLegend=True (False HasLegend must not skip placement).
                    chart_doc.HasLegend = True
                    member = _LEGEND_POSITION_MEMBER[legend_pos]
                    chart_doc.getLegend().Alignment = uno.Enum(_CHART_LEGEND_POSITION_ENUM, member)
                    log.debug("Set legend position: %s", legend_pos)
                _chart_step(warnings, "legend position", _set_legend_pos)
        else:
            msg = f"Invalid legend_position: '{legend_pos}'"
            warnings.append(msg)
            log.warning("%s", msg)

    # 5. Background Color
    bg_color = kwargs.get("bg_color")
    if bg_color not in (None, ""):
        parsed_bg = parse_color_to_uno_int(bg_color)
        if parsed_bg is not None:
            def _set_bg() -> None:
                bg = chart_doc.getPageBackground()
                bg.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))
                bg.setPropertyValue("FillColor", parsed_bg)
                log.info("Set chart background color: %s (RGB %d)", bg_color, parsed_bg)
            _chart_step(warnings, "background color", _set_bg)
        else:
            warnings.append(f"Invalid bg_color: '{bg_color}'")
            log.warning("Invalid bg_color ignored: '%s'", bg_color)

    # 6. Series Colors (one color per series/bar in the chart)
    colors = kwargs.get("colors")
    if colors:
        parsed_colors = []
        for c in colors:
            parsed = parse_color_to_uno_int(c)
            if parsed is not None:
                parsed_colors.append(parsed)
            else:
                warnings.append(f"Invalid series color: '{c}'")
                log.warning("Invalid series color ignored: '%s'", c)

        if parsed_colors:
            def _apply_series_colors() -> None:
                diag = chart_doc.getFirstDiagram()
                if diag:
                    coords = diag.getCoordinateSystems()
                    # One color index runs across every chart type, so series in a second chart type continue the color list.
                    all_series = (
                        s
                        for coord in coords
                        for ctype in coord.getChartTypes()
                        for s in ctype.getDataSeries()
                    )
                    for idx, s in enumerate(all_series):
                        color_val = parsed_colors[idx % len(parsed_colors)]
                        try:
                            prop_info = s.getPropertySetInfo()
                            for prop in ["Color", "FillColor", "LineColor"]:
                                if prop_info.hasPropertyByName(prop):
                                    s.setPropertyValue(prop, color_val)
                        except Exception as exc:
                            # Skip a disposed series and keep coloring the rest.
                            if is_disposal(exc):
                                log.debug("Skipping disposed chart series %d", idx)
                                continue
                            raise
                        log.debug("Set data series %d color to RGB %d", idx, color_val)
                else:
                    warnings.append("Could not retrieve first diagram to apply series colors")
                    log.warning("Could not retrieve first diagram using getFirstDiagram")

            _chart_step(warnings, "series colors", _apply_series_colors)

    return warnings


def _apply_chart_data_arrays(chart_doc: Any, headers: Any, rows: Any) -> None:
    """Set chart data programmatically via XChartDataArray for Writer/Draw.

    Validate (both edit and create arms) and ``upsert_chart``'s create check
    have already checked *headers* and *rows* before any chart exists, so this
    only writes them.
    """
    if not headers or not rows:
        return

    chart_data = chart_doc.getData()
    if not chart_data:
        raise ValueError("No chart data object found on chart document.")

    row_desc = tuple(str(r[0]) for r in rows)
    # headers[0] is the category column title; series names (column descriptions) start at index 1
    col_desc = tuple(str(h) for h in headers[1:])
    final_values = tuple(tuple(float(v) for v in r[1:]) for r in rows)

    chart_data.setRowDescriptions(row_desc)
    chart_data.setColumnDescriptions(col_desc)
    chart_data.setData(final_values)
    log.info("Applied chart data arrays: rows=%d, cols=%d", len(row_desc), len(col_desc))
    log.debug("Chart data row 0: desc=%r, values=%r", row_desc[0] if row_desc else None, final_values[0] if final_values else None)


def _drop_failed_chart_insert(remove: Callable[[], None], name: str) -> None:
    """Remove a chart whose later create step failed, so the document keeps no half-built chart. A failed removal is logged and the original error still propagates."""
    try:
        remove()
    except Exception:
        log.exception("Failed to remove chart %r after a create error", name)


def _writer_body_has_no_text(text: Any) -> bool:
    """Return True if the text body has no content (empty or single empty paragraph)."""
    enum = text.createEnumeration()
    if not enum_has_more(enum):
        return True
    first = enum.nextElement()
    if enum_has_more(enum):
        return False
    if hasattr(first, "getString"):
        return first.getString() == ""
    return False


def _format_chart_exception_msg(e: Exception) -> str:
    """Format an exception with its type-name prefix.

    The framework owner ``resolve_exception_message`` picks the text (UNO
    ``Message``, then ``str``, then the cause), and this adds the type-name
    prefix that chart errors carry.
    """
    name = type(e).__name__
    detail = resolve_exception_message(e)
    return name if detail == name else f"{name}: {detail}"


def _raise_chart_op_error(exc: Exception, *, prefix: str, code: str = "TOOL_EXECUTION_ERROR") -> NoReturn:
    # Closed-document disposal must stay DOCUMENT_DISPOSED in execute_safe; a refusal or
    # bridge error such as a missing sheet (UnoObjectError) keeps its own code and details;
    # other errors get the chart code.
    if is_disposal(exc) or isinstance(exc, WriterAgentException):
        raise exc
    raise ToolExecutionError(f"{prefix}: {_format_chart_exception_msg(exc)}", code=code) from exc


def _list_result(charts: list[dict[str, Any]], errors: list[dict[str, Any]]) -> dict[str, Any]:
    out = make_tool_ok(charts=charts, count=len(charts))
    if errors:
        out["errors"] = errors
    return out


def _chart_list_failure(exc: Exception, errors: list[dict[str, Any]], **where: Any) -> None:
    """Re-raise any disposal so a closed document never lists as ``status: ok``; otherwise record the failure in *errors*."""
    if is_disposal(exc):
        raise exc
    errors.append({**where, "message": _format_chart_exception_msg(exc)})


def _get_all_calc_chart_names(doc: Any) -> set[str]:
    """Return a set of all chart names existing across all sheets in a Calc document."""
    names: set[str] = set()
    sheets = doc.getSheets()
    for name in sheets.getElementNames():
        names.update(sheets.getByName(name).getCharts().getElementNames())
    return names


def _find_calc_chart_and_sheet(doc: Any, chart_name: str, sheet_name: str | None = None) -> tuple[Any | None, Any | None]:
    """Find a chart object and its parent sheet across all sheets in a Calc document.

    Chart names are unique across the document, so a missing or wrong sheet_name falls back to every sheet.
    """
    sheets = doc.getSheets()
    if sheet_name and sheets.hasByName(sheet_name):
        sheet = sheets.getByName(sheet_name)
        charts = sheet.getCharts()
        if charts.hasByName(chart_name):
            return charts.getByName(chart_name), sheet

    for name in sheets.getElementNames():
        sheet = sheets.getByName(name)
        charts = sheet.getCharts()
        if charts.hasByName(chart_name):
            return charts.getByName(chart_name), sheet
    return None, None


def _iter_page_shapes(
    container: Any,
    doc: Any,
    on_probe_error: Callable[[int, Exception], None] | None = None,
) -> Iterator[tuple[Any, Any, str | None]]:
    """Yield (shape, parent, shape_type) for shapes in a draw page or group shape, descending into nested groups."""
    # Tip: a disposed shape on a live page is skipped so later shapes still list; on a closed
    # document re-raise, or list_charts would return status ok with a partial list.
    # Only the two listings (collect) pass on_probe_error: a listing can report
    # a shape whose type cannot be read in its errors list, while find and
    # names want such a shape skipped.
    try:
        count = container.getCount()
    except Exception as exc:
        if is_disposal(exc):
            if document_is_disposed(doc):
                raise
            return
        raise

    for i in range(count):
        try:
            shape = container.getByIndex(i)
        except Exception as exc:
            if is_disposal(exc):
                if document_is_disposed(doc):
                    raise
                continue
            raise

        try:
            shape_type = shape.getShapeType()
        except Exception as exc:
            if is_disposal(exc):
                if document_is_disposed(doc):
                    raise
                continue
            log.debug("_iter_page_shapes getShapeType failed: %s", exc)
            # on_probe_error records per-shape failures instead of silently omitting broken charts.
            if on_probe_error is not None:
                on_probe_error(i, exc)
            shape_type = None

        yield shape, container, shape_type

        if shape_type and "GroupShape" in shape_type:
            yield from _iter_page_shapes(shape, doc, on_probe_error=on_probe_error)


def _collect_page_shape_names(page: Any, doc: Any, existing: set[str], skip: Any = None) -> None:
    # skip is the OLE shape just added on Draw/Impress. Counting its Name
    # consumes a Chart_N (LibreOffice may already have named it). Identity
    # is `is`; uno_same would skip a different wrapper than this loop did.
    # A disposed shape is skipped. Any other Name error propagates.
    for shape, _parent, _shape_type in _iter_page_shapes(page, doc):
        if skip is not None and shape is skip:
            continue
        try:
            nm = getattr(shape, "Name", None)
            if nm:
                existing.add(nm)
        except Exception as exc:
            if is_disposal(exc):
                continue
            raise


def _named_ole_chart_ref(
    shape: Any,
    parent: Any,
    shape_type: str | None,
    name: str,
    page_index: int | None = None,
) -> ChartRef | None:
    try:
        if shape_type != _OLE2_SHAPE:
            return None
        listed_name = _listed_chart_name(shape)
        if listed_name and listed_name == name and _is_chart_host(shape, is_embed=False):
            return ChartRef(shape, parent, "draw_page", page_index)
    except Exception as exc:
        if is_disposal(exc):
            return None
        raise
    return None


def _chart_summary(chart_obj: Any, name: str, sheet_name: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name}
    if sheet_name:
        entry["sheet_name"] = sheet_name
    try:
        chart_doc = _chart_document_from_host(chart_obj)
        if chart_doc:
            entry["title"] = chart_doc.getTitle().String if chart_doc.HasMainTitle else ""
            entry["diagram_type"] = chart_doc.getDiagram().getDiagramType()
    except Exception as exc:
        # Title and diagram type are optional; other errors leave them out.
        # Disposal propagates, and the caller re-raises only when the document
        # itself is disposed, so a closed document never lists as status ok.
        if is_disposal(exc):
            raise
        log.debug("list_charts summary failed for %s: %s", name, exc)
    return entry


def chart_host(doc: Any) -> SheetCharts | WriterEmbeds | DrawPage:
    """Return the chart host adapter for *doc*.

    The registry only offers chart tools on these four services
    (``_ChartTool.uno_services``), so the final raise is for direct calls.
    """
    doc_type = get_document_type(doc)
    if doc_type == DocumentType.CALC:
        return SheetCharts(doc)
    if doc_type == DocumentType.WRITER:
        return WriterEmbeds(doc)
    if doc_type in (DocumentType.DRAW, DocumentType.IMPRESS):
        return DrawPage(doc)
    raise ToolExecutionError("Unsupported document type for charts.", code="UNSUPPORTED_DOCUMENT")


def _resolve_chart_data_range(bridge: CalcBridge, data_range: str, sheet_name: str | None) -> Any:
    """Resolve *data_range* on *sheet_name* to a UNO CellRangeAddress, tagging bad input as INVALID_PARAM."""
    try:
        cell_range = bridge.resolve_range_or_address(data_range, sheet_name)
    except Exception as exc:
        if is_disposal(exc) or (isinstance(exc, WriterAgentException) and not isinstance(exc, CalcError)):
            raise
        detail = str(exc) if isinstance(exc, CalcError) else _format_chart_exception_msg(exc)
        raise ToolExecutionError(
            f"Invalid data_range '{data_range}': {detail}",
            code="INVALID_PARAM",
        ) from exc
    return cell_range.getRangeAddress()


class SheetCharts:
    """Chart host adapter for Calc spreadsheet documents."""

    def __init__(self, doc: Any) -> None:
        self.doc: Any = doc

    def find(self, name: str, *, sheet: str | None = None, page: int | None = None) -> ChartRef | None:
        chart_obj, found_sheet = _find_calc_chart_and_sheet(self.doc, name, sheet)
        if chart_obj is not None:
            return ChartRef(chart_obj, found_sheet, "calc_sheet", None)
        return None

    def names(self, *, skip: Any = None) -> set[str]:
        return _get_all_calc_chart_names(self.doc)

    def collect(self) -> dict[str, Any]:
        result = []
        errors: list[dict[str, Any]] = []
        try:
            sheets = self.doc.getSheets()
            sheets_count = sheets.getCount()
        except Exception as exc:
            _raise_chart_op_error(exc, prefix="Could not list charts")
        for i in range(sheets_count):
            sheet_name = None
            try:
                sheet = sheets.getByIndex(i)
                sheet_name = sheet.getName()
                charts = sheet.getCharts()
                names = charts.getElementNames()
            except Exception as exc:
                _chart_list_failure(exc, errors, sheet=sheet_name or i)
                continue
            for name in names:
                try:
                    chart_obj = charts.getByName(name)
                    result.append(_chart_summary(chart_obj, name, sheet_name=sheet_name))
                except Exception as exc:
                    _chart_list_failure(exc, errors, sheet=sheet_name, name=name)

        return _list_result(result, errors)

    def create(self, ctx: ToolContext, rect: Any, service: str, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        data_range = cast("str", kwargs.get("data_range"))
        # Missing data_range is rejected by ChartUpsert.validate for calc create.

        target_sheet_name = kwargs.get("sheet")
        sheet = bridge.sheet_or_active(target_sheet_name)

        addr = _resolve_chart_data_range(bridge, data_range, target_sheet_name)

        pos_str = kwargs.get("position")
        if pos_str:
            target_name = target_sheet_name or sheet.getName()
            pos_prefix, bare_pos = bridge.split_prefix(pos_str)
            if pos_prefix is not None and pos_prefix.casefold() != str(target_name).casefold():
                raise ToolExecutionError(
                    f"Position names sheet '{pos_prefix}' but placement sheet is '{target_name}'.",
                    code="INVALID_PARAM",
                )
            try:
                parse_address(bare_pos)
                cell_obj = sheet.getCellRangeByName(bare_pos)
                # Calc cells expose Position/Size properties, not getPosition()/getSize().
                # Keep the default rect size: one cell's Size would make a tiny chart.
                cell_pos = cell_obj.Position
                rect.X = cell_pos.X
                rect.Y = cell_pos.Y
            except Exception as exc:
                if is_disposal(exc):
                    raise
                raise ToolExecutionError(
                    f"Invalid position '{pos_str}': {_format_chart_exception_msg(exc)}",
                    code="INVALID_PARAM",
                ) from exc

        name = _pick_chart_name(self.names(), kwargs)

        has_header = bool(kwargs.get("has_header", True))
        charts = sheet.getCharts()
        # Wrap addNewByName and setup in a rollback step so a failed create leaves
        # neither the chart nor an insert/delete undo pair, while a successful create
        # leaves one named undo entry instead of an unnamed SdrUndoInsertObj.
        with UndoStepOrRollback(ctx.doc, _("WriterAgent: Insert chart")) as step:
            charts.addNewByName(name, rect, (addr,), has_header, has_header)
            try:
                chart_obj = charts.getByName(name)
                chart_doc = _chart_document_from_host(chart_obj)
                if not chart_doc:
                    raise ToolExecutionError("Cannot access chart content.")
                chart_doc.setDiagram(chart_doc.createInstance(service))
                warnings = _apply_chart_styling(chart_doc, **kwargs)
            except Exception:
                # When undo is locked or unavailable, UndoStepOrRollback cannot roll back.
                if not step.entered:
                    _drop_failed_chart_insert(lambda: charts.removeByName(name), name)
                raise
        return make_tool_ok(
            message=f"Chart '{name}' created on sheet '{sheet.getName()}'.",
            name=name,
            sheet=sheet.getName(),
            warnings=warnings,
        )

    def remove(self, ref: ChartRef, name: str) -> None:
        ref.parent.getCharts().removeByName(name)


class WriterEmbeds:
    """Chart host adapter for Writer text documents (embedded objects and draw page)."""

    def __init__(self, doc: Any) -> None:
        self.doc: Any = doc

    def find(self, name: str, *, sheet: str | None = None, page: int | None = None) -> ChartRef | None:
        objects = self.doc.getEmbeddedObjects()
        if objects.hasByName(name):
            obj = objects.getByName(name)
            if _is_chart_host(obj, is_embed=True):
                _start_writer_chart(self.doc, obj)
                return ChartRef(obj, objects, "writer_embed", None)
        page_obj = self.doc.getDrawPage()
        for shape, parent, shape_type in _iter_page_shapes(page_obj, self.doc):
            ref = _named_ole_chart_ref(shape, parent, shape_type, name)
            if ref is not None:
                return ref
        return None

    def names(self, *, skip: Any = None) -> set[str]:
        existing_names: set[str] = set()
        embeds = self.doc.getEmbeddedObjects()
        existing_names.update(embeds.getElementNames())
        page = self.doc.getDrawPage()
        _collect_page_shape_names(page, self.doc, existing_names, skip=skip)
        return existing_names

    def collect(self) -> dict[str, Any]:
        result = []
        errors: list[dict[str, Any]] = []
        embed_names = ()
        seen_names: set[str] = set()
        try:
            objects = self.doc.getEmbeddedObjects()
            embed_names = objects.getElementNames()
        except Exception as exc:
            _chart_list_failure(exc, errors, source="embedded")
        else:
            for name in embed_names:
                try:
                    obj = objects.getByName(name)
                    if _is_chart_host(obj, is_embed=True):
                        _start_writer_chart(self.doc, obj)
                        result.append(_chart_summary(obj, name))
                        seen_names.add(name)
                except Exception as exc:
                    _chart_list_failure(exc, errors, source="embedded", name=name)
        try:
            page = self.doc.getDrawPage()

            def _on_writer_probe_error(idx: int, exc: Exception) -> None:
                _chart_list_failure(exc, errors, source="draw_page", index=idx)

            for j, (shape, _parent, shape_type) in enumerate(
                _iter_page_shapes(page, self.doc, on_probe_error=_on_writer_probe_error)
            ):
                try:
                    if not _is_chart_shape(shape, shape_type):
                        continue
                    nm = _listed_chart_name(shape)
                    if nm and nm in seen_names:
                        continue
                    if nm:
                        seen_names.add(nm)
                    result.append(_chart_summary(shape, nm))
                except Exception as exc:
                    _chart_list_failure(exc, errors, source="draw_page", index=j)
        except Exception as exc:
            _chart_list_failure(exc, errors, source="draw_page")

        return _list_result(result, errors)

    def create(self, ctx: ToolContext, rect: Any, service: str, **kwargs: Any) -> dict[str, Any]:
        """Insert a chart as inline ``TextEmbeddedObject`` (Writer body text) as one undo step.

        The group also spans the bounded wait for the chart model and a full document layout.
        In both, Writer can add a "Change style" step for the object on its own. Outside the
        group, that step would sit on top of the insert, and Ctrl+Z would undo only it, or never
        get past it. A keystroke during that wait joins the step as well (the same limitation as
        streamed edits, see ``WriterCompoundUndo``).
        """
        with WriterCompoundUndo(ctx.doc, _("WriterAgent: Insert chart")):
            return self._create(ctx, rect, service, **kwargs)

    def _create(self, ctx: ToolContext, rect: Any, service: str, **kwargs: Any) -> dict[str, Any]:
        """Insert the chart object, size it, and fill its model; ``create`` owns the undo group."""
        doc = ctx.doc
        text = doc.getText()

        # 1. Resolve cursor position
        try:
            pos = kwargs.get("position", "end")
            cursor = None
            if pos == "cursor":
                rng = request_selection_range(ctx)
                if rng is not None:
                    cursor = text.createTextCursorByRange(rng.getStart())
            if cursor is None:
                cursor = text.createTextCursorByRange(text.getEnd())
        except Exception as exc:
            # Re-raise document disposal; any other failure falls back to a cursor at the end of the body text.
            if is_disposal(exc):
                raise
            cursor = text.createTextCursor()
            try:
                cursor.gotoEnd(False)
            except Exception as exc:
                if is_disposal(exc):
                    raise

        # 2. Collect existing names across embeds and draw page
        name = _pick_chart_name(self.names(), kwargs)

        chart_obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
        if not chart_obj:
            raise ToolExecutionError("Failed to create TextEmbeddedObject instance.")

        # Same CLSID that DrawPage.create sets on an OLE2Shape.
        chart_obj.CLSID = CHART_CLSID_DRAW_OLE
        chart_obj.AnchorType = AS_CHARACTER

        # Try to set name before insertion
        try:
            chart_obj.Name = name
        except Exception:
            log.debug("set chart Name before insert failed", exc_info=True)

        log.info("Created and configured TextEmbeddedObject with CLSID: %s", chart_obj.CLSID)

        # 3. Insert into document
        tracked = False
        try:
            def _insert_chart() -> bool:
                # Ensure we are at a valid insertion point if the doc is empty
                if _writer_body_has_no_text(text):
                    try:
                        PARAGRAPH_BREAK = uno.getConstantByName("com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK")
                        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
                    except Exception:
                        log.debug("insert PARAGRAPH_BREAK before chart failed", exc_info=True)
                return insert_recorded_content(doc, text, cursor, chart_obj)

            # Only the insert is inside the review session, not the idle pump in
            # _await_writer_chart_document; otherwise user typing during the pump
            # would be recorded as WriterAgent.
            tracked = bool(record_write(doc, ctx.ctx, _insert_chart)[0])
            log.info("Successfully inserted chart object into text.")
        except ToolExecutionError as e:
            if e.code == "UNDO_UNAVAILABLE":
                # A refused edit must not land ungrouped through the fallback.
                raise
            # Fallback: Try AT_PARAGRAPH
            log.debug("First insertion attempt failed (%s). Trying AT_PARAGRAPH anchor...", e)
            chart_obj.AnchorType = AT_PARAGRAPH
            text.insertTextContent(cursor, chart_obj, False)
            log.info("Successfully inserted chart object with AT_PARAGRAPH.")
        except Exception as e:
            if is_disposal(e):
                raise
            # Fallback: Try AT_PARAGRAPH
            log.debug("First insertion attempt failed (%s). Trying AT_PARAGRAPH anchor...", e)
            chart_obj.AnchorType = AT_PARAGRAPH
            text.insertTextContent(cursor, chart_obj, False)
            log.info("Successfully inserted chart object with AT_PARAGRAPH.")

        # 4. Configure properties after insertion
        # Try to set name again if it failed before
        try:
            chart_obj.Name = name
        except Exception:
            log.debug("set chart Name after insert failed", exc_info=True)

        # The host may reject or override Name; report the name the object really has.
        actual_name = _listed_chart_name(chart_obj) or name

        try:
            # If we didn't already set AT_PARAGRAPH in the catch block, try setting AS_CHARACTER now
            if chart_obj.AnchorType != AT_PARAGRAPH:
                chart_obj.AnchorType = AS_CHARACTER
                log.debug("Set AnchorType to AS_CHARACTER (post-insertion)")
        except Exception as e:
            log.debug("Failed to set AnchorType post-insertion: %s", e)

        try:
            chart_obj.setPropertyValue("Width", rect.Width)
            chart_obj.setPropertyValue("Height", rect.Height)
            log.debug("Set size post-insertion: %dx%d", rect.Width, rect.Height)
        except Exception:
            try:
                chart_obj.Width = rect.Width
                chart_obj.Height = rect.Height
            except Exception:
                log.debug("chart Width/Height attribute fallback failed", exc_info=True)

        # 5. Wait for model initialization. One idle pump that never returns
        # freezes the UI; the helper stops at a hard timeout or when idle does not arrive.
        chart_doc = _await_writer_chart_document(chart_obj, ctx.ctx)

        if not chart_doc:
            # Last ditch effort: find it in the collection
            try:
                objects = doc.getEmbeddedObjects()
                log.debug("Final attempt: checking EmbeddedObjects collection (count=%d)", objects.getCount())
                if objects.hasByName(actual_name):
                    obj = objects.getByName(actual_name)
                    log.debug("Found object in collection by name. Type: %s", type(obj))
                    chart_doc = _chart_document_from_host(obj)
            except Exception as e:
                log.debug("Last ditch effort failed: %s", e)

        # 6. Configure Diagram
        if not chart_doc:
            _drop_failed_chart_insert(chart_obj.dispose, actual_name)
            raise ToolExecutionError("Cannot access chart content.")

        warnings: list[str] = []
        try:
            diagram = chart_doc.createInstance(service)
            if not diagram:
                raise RuntimeError(f"Failed to create diagram instance for service: {service}")
            chart_doc.setDiagram(diagram)
            log.info("Set chart diagram: %s", service)
            _apply_chart_data_arrays(chart_doc, kwargs.get("headers"), kwargs.get("rows"))
            warnings = _apply_chart_styling(chart_doc, **kwargs)
        except Exception:
            # Diagram installation and styling must succeed or the embed is rolled back.
            _drop_failed_chart_insert(chart_obj.dispose, actual_name)
            raise

        # Force a refresh of the chart model using direct UNO calls on the chart document itself.
        try:
            # 1. Notify views of model changes (com.sun.star.util.XModifiable)
            if hasattr(chart_doc, "setModified"):
                chart_doc.setModified(True)
                log.debug("Called chart_doc.setModified(True) to notify view listeners.")

            # 2. Trigger layout/calculations update (com.sun.star.util.XRefreshable)
            if hasattr(chart_doc, "refresh"):
                chart_doc.refresh()
                log.debug("Called chart_doc.refresh() to update chart document.")
        except Exception as e:
            log.debug("Failed direct chart_doc model update: %s", e)

        _process_events(ctx.ctx, deadline=time.monotonic() + _WRITER_CHART_MODEL_WAIT_SEC)
        # Lay the whole document out before the undo group closes. Left to idle time, laying out an
        # off-screen or hidden chart resizes its frame with undo recording on
        # (SwOleClient::ViewChanged, sw/source/uibase/uiview/swcli.cxx:97), adding a "Change style"
        # step that Undo cannot get past.
        flush_writer_layout(doc)
        result = make_tool_ok(
            message=f"Chart '{actual_name}' inserted in Writer.",
            name=actual_name,
            warnings=warnings,
        )
        if tracked:
            flag_tracked(result)
        else:
            flag_untracked(
                result,
                doc,
                _("This chart was inserted directly and is not tracked (Ctrl+Z undoes it). Tell the user."),
            )
        return result

    def remove(self, ref: ChartRef, name: str) -> None:
        if ref.kind == "writer_embed":
            # A page-anchored chart has no anchor range (sw/source/core/unocore/unoframe.cxx:SwXFrame::getSwAnchor),
            # and SwXText::removeTextContent (sw/source/core/unocore/unotext.cxx) only calls dispose().
            ref.host.dispose()
        else:
            ref.parent.remove(ref.host)


class DrawPage:
    """Chart host adapter for Draw and Impress documents (draw pages)."""

    def __init__(self, doc: Any) -> None:
        self.doc: Any = doc

    def find(self, name: str, *, sheet: str | None = None, page: int | None = None) -> ChartRef | None:
        draw_pages = self.doc.getDrawPages()
        count = draw_pages.getCount()
        if page is not None and (page < 0 or page >= count):
            raise ToolExecutionError(f"Page index {page} is out of range (document has {count} pages).", code="INVALID_PARAM")
        # A requested page returns the first hit. An omitted page collects every page.
        matches: list[ChartRef] = []
        indices = (page,) if page is not None else range(count)
        for i in indices:
            pg = draw_pages.getByIndex(i)
            for shape, parent, shape_type in _iter_page_shapes(pg, self.doc):
                ref = _named_ole_chart_ref(shape, parent, shape_type, name, i)
                if ref is not None:
                    if page is not None:
                        return ref
                    matches.append(ref)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            indexes_str = ", ".join(str(m.page_index) for m in matches)
            raise ToolExecutionError(f"Chart '{name}' found on multiple pages ({indexes_str}). Please specify 'page'.", code="CHART_AMBIGUOUS")
        return None

    def names(self, *, skip: Any = None) -> set[str]:
        existing_names: set[str] = set()
        draw_pages = self.doc.getDrawPages()
        for i in range(draw_pages.getCount()):
            pg = draw_pages.getByIndex(i)
            _collect_page_shape_names(pg, self.doc, existing_names, skip=skip)
        return existing_names

    def collect(self) -> dict[str, Any]:
        result = []
        errors: list[dict[str, Any]] = []
        try:
            pages = self.doc.getDrawPages()
            pages_count = pages.getCount()
        except Exception as exc:
            _raise_chart_op_error(exc, prefix="Could not list charts")
        for i in range(pages_count):
            try:
                page = pages.getByIndex(i)
            except Exception as exc:
                _chart_list_failure(exc, errors, page=i)
                continue
            try:
                def _on_draw_probe_error(idx: int, exc: Exception) -> None:
                    # called only within this iteration
                    _chart_list_failure(exc, errors, page=i, index=idx)

                for j, (shape, _parent, shape_type) in enumerate(
                    _iter_page_shapes(page, self.doc, on_probe_error=_on_draw_probe_error)
                ):
                    try:
                        if not _is_chart_shape(shape, shape_type):
                            continue
                        summary = _chart_summary(shape, _listed_chart_name(shape))
                        summary["page"] = i
                        result.append(summary)
                    except Exception as exc:
                        _chart_list_failure(exc, errors, page=i, index=j)
            except Exception as exc:
                _chart_list_failure(exc, errors, page=i)

        return _list_result(result, errors)

    def create(self, ctx: ToolContext, rect: Any, service: str, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        draw_pages = doc.getDrawPages()
        count = draw_pages.getCount()
        page_arg = kwargs.get("page")
        page = None
        page_index: int = 0
        if page_arg is not None:
            if page_arg < 0 or page_arg >= count:
                raise ToolExecutionError(
                    f"Page index {page_arg} is out of range (document has {count} pages).",
                    code="INVALID_PARAM",
                )
            page = draw_pages.getByIndex(page_arg)
            page_index = page_arg
        else:
            controller = doc.getCurrentController()
            if controller is not None and hasattr(controller, "getCurrentPage"):
                try:
                    page = controller.getCurrentPage()
                except Exception:
                    page = None
            if page is None and count > 0:
                page = draw_pages.getByIndex(0)
            if page is None:
                raise ToolExecutionError("No draw page or slide to insert chart.")
            for i in range(count):
                candidate = draw_pages.getByIndex(i)
                if uno_same(page, candidate):
                    page_index = i
                    break

        # The page records nothing for the insert except the Name, so the build stays off the
        # stack and one insert entry is added after it.
        with UndoLock(doc):
            # Draw/Impress: add OLE2 shape first, then CLSID (chart2 OLE GUID); chart lives on .Model
            shape = doc.createInstance(_OLE2_SHAPE)
            page.add(shape)
            name = ""
            try:
                try:
                    shape.setSize(uno.createUnoStruct("com.sun.star.awt.Size", Width=rect.Width, Height=rect.Height))
                    shape.setPosition(uno.createUnoStruct("com.sun.star.awt.Point", X=rect.X, Y=rect.Y))
                except Exception as e:
                    log.debug("Failed to set Draw shape size/pos: %s", e)
                shape.CLSID = CHART_CLSID_DRAW_OLE

                # Names are unique across all pages: a per-page Chart_0 would make the next edit or delete CHART_AMBIGUOUS.
                name = _pick_chart_name(self.names(skip=shape), kwargs)
                shape.Name = name

                chart_doc = _chart_document_from_host(shape)
                if not chart_doc:
                    raise ToolExecutionError("Cannot access chart content.")
                chart_doc.setDiagram(chart_doc.createInstance(service))
                _apply_chart_data_arrays(chart_doc, kwargs.get("headers"), kwargs.get("rows"))
                warnings = _apply_chart_styling(chart_doc, **kwargs)
            except Exception:
                _drop_failed_chart_insert(lambda: page.remove(shape), name or "draw-chart")
                raise
        add_shape_insert_undo(doc.getUndoManager(), _("WriterAgent: Insert chart"), shape)

        _process_events(ctx.ctx, deadline=time.monotonic() + _WRITER_CHART_MODEL_WAIT_SEC)
        return make_tool_ok(
            message=f"Chart '{name}' inserted on slide.",
            name=name,
            page=page_index,
            warnings=warnings,
        )

    def remove(self, ref: ChartRef, name: str) -> None:
        ref.parent.remove(ref.host)


def _chart_list_names(host: SheetCharts | WriterEmbeds | DrawPage) -> list[str]:
    """Chart names for ``chart_list``-style hints; re-raises disposal."""
    try:
        return sorted(host.names())
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.debug("chart_list_names: host.names() failed", exc_info=True)
        return []


def _require_chart(
    doc: Any,
    kwargs: dict[str, Any],
) -> tuple[str, ChartRef, SheetCharts | WriterEmbeds | DrawPage]:
    chart_name = kwargs["name"]
    host = chart_host(doc)
    ref = host.find(chart_name, sheet=kwargs.get("sheet"), page=kwargs.get("page"))
    if ref is None:
        raise ToolExecutionError(
            f"Chart '{chart_name}' not found.",
            details=name_miss_details(chart_name, _chart_list_names(host), "chart_list"),
        )
    return chart_name, ref, host


def list_charts(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    """List charts across the active document."""
    return chart_host(ctx.doc).collect()


def get_chart_info(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    """Retrieve detailed chart metadata."""
    doc = ctx.doc
    chart_name, ref, _host = _require_chart(doc, kwargs)

    chart_obj = ref.host

    info = make_tool_ok(name=chart_name)

    # Data ranges (Calc only)
    if ref.kind == "calc_sheet":
        try:
            sheets = doc.getSheets()
            info["data_ranges"] = [
                qualify_a1(sheets.getByIndex(r.Sheet).getName(), format_range_address(r))
                for r in chart_obj.getRanges()
            ]
        except Exception as exc:
            # Re-raise document disposal; other errors yield partial chart info.
            if is_disposal(exc):
                raise
            info["data_ranges"] = []

    try:
        chart_doc = _chart_document_from_host(chart_obj)
        if chart_doc:
            info["title"] = chart_doc.getTitle().String if chart_doc.HasMainTitle else ""
            info["subtitle"] = chart_doc.getSubTitle().String if chart_doc.HasSubTitle else ""
            info["has_legend"] = chart_doc.HasLegend

            diagram = chart_doc.getDiagram()
            if diagram:
                info["diagram_type"] = diagram.getDiagramType()
                info["is_3d"] = getattr(diagram, "Dim3D", None)
                info["stacked"] = getattr(diagram, "Stacked", None)
                info["percent"] = getattr(diagram, "Percent", None)

                for axis, key in (("X", "x_axis_title"), ("Y", "y_axis_title")):
                    if getattr(diagram, f"Has{axis}AxisTitle", False):
                        try:
                            text = _axis_title_shape_string(getattr(diagram, f"get{axis}AxisTitle")(), None)
                            if text is not None:
                                info[key] = text
                        except Exception as exc:
                            if is_disposal(exc):
                                raise

    except Exception as e:
        if is_disposal(e):
            raise
        log.debug("get_chart_info error: %s", e)

    return info


def _read_chart_state(ref: ChartRef, chart_doc: Any, *, save_data: bool) -> dict[str, Any]:
    """Copy what a chart edit can change, for undo.

    A chart's own model records nothing on the document's undo stack. The chart2
    diagram holds the type, series colors, axis titles, subtitle and legend, so a
    clone of it restores them together. *save_data* is for an edit that writes the data.
    """
    title = chart_doc.getTitleObject()
    background = chart_doc.getPageBackground()
    state: dict[str, Any] = {
        "diagram": chart_doc.getFirstDiagram().createClone(),
        "title": title.createClone() if title is not None else None,
        "background": [(name, background.getPropertyValue(name)) for name in ("FillStyle", "FillColor")],
    }
    if ref.kind == "calc_sheet":
        state["headers"] = (ref.host.getHasColumnHeaders(), ref.host.getHasRowHeaders())
    if save_data:
        data = chart_doc.getData()
        state["data"] = (data.getData(), data.getAnyRowDescriptions(), data.getAnyColumnDescriptions())
    return state


def _write_chart_state(doc: Any, name: str, sheet: str | None, page: int | None, state: dict[str, Any]) -> None:
    """Put a chart back as :func:`_read_chart_state` saw it; a chart deleted since is left alone."""
    # Looked up again, because Writer and Calc can unload and reload the embedded chart.
    ref = chart_host(doc).find(name, sheet=sheet, page=page)
    chart_doc = _chart_document_from_host(ref.host) if ref is not None else None
    if ref is None or chart_doc is None:
        return
    if "headers" in state:
        ref.host.setHasColumnHeaders(state["headers"][0])
        ref.host.setHasRowHeaders(state["headers"][1])
    # Writing data, even unchanged, moves a chart to its own data and cuts it off from a
    # Writer table (ChartDataWrapper::applyData,
    # chart2/source/controller/chartapiwrapper/ChartDataWrapper.cxx).
    if "data" in state:
        values, rows, columns = state["data"]
        data = chart_doc.getData()
        data.setData(values)
        data.setAnyRowDescriptions(rows)
        data.setAnyColumnDescriptions(columns)
    # A clone each time, so a later edit does not change the saved copy.
    chart_doc.setFirstDiagram(state["diagram"].createClone())
    if chart_doc.hasInternalDataProvider():
        # The chart's own data provider does not know a clone's data sequences, so inserting a
        # series afterwards would show the wrong columns. LibreOffice's chart undo registers
        # them the same way (ChartModelClone::applyModelContentToModel,
        # chart2/source/controller/main/ChartModelClone.cxx).
        provider = chart_doc.getDataProvider()
        for sequence in chart_doc.getDataSequences():
            provider.registerDataSequenceForChanges(sequence.getValues())
            provider.registerDataSequenceForChanges(sequence.getLabel())
    title = state["title"]
    chart_doc.setTitleObject(title.createClone() if title is not None else None)
    background = chart_doc.getPageBackground()
    for prop, value in state["background"]:
        background.setPropertyValue(prop, value)
    chart_doc.setModified(True)


def _edit_chart_with_undo(doc: Any, is_calc: bool, ref: ChartRef, chart_name: str, **kwargs: Any) -> dict[str, Any]:
    """Run :func:`_edit_chart` as one undo step."""
    um = unlocked_undo_manager(doc)
    chart_doc = _chart_document_from_host(ref.host) if um is not None else None
    # A chart without a model has nothing to copy; _edit_chart reports it.
    if um is None or chart_doc is None:
        return _edit_chart(doc, is_calc, ref, chart_name, **kwargs)
    title = _("WriterAgent: Edit chart")
    # The same test as _apply_chart_data_arrays; Calc refuses headers and rows.
    save_data = bool(kwargs.get("headers") and kwargs.get("rows"))
    read = partial(_read_chart_state, ref, chart_doc, save_data=save_data)
    write = partial(_write_chart_state, doc, chart_name, kwargs.get("sheet"), kwargs.get("page"))

    def record_before() -> None:
        add_undo_action(um, title, on_undo=partial(write, read()))

    # Calc records a new data_range itself and re-derives the series when that step is undone or
    # redone. A group undoes its entries last to first and redoes them first to last, so one entry
    # before the edit and one after it make our write run last in both directions
    # (ScUndoChartData::Undo and ScUndoChartData::Redo, sc/source/ui/undo/undodat.cxx).
    with UndoStepOrRollback(doc, title):
        result = _edit_chart(doc, is_calc, ref, chart_name, before_change=record_before, **kwargs)
        add_undo_action(um, title, on_redo=partial(write, read()))
    return result


def _edit_chart(
    doc: Any,
    is_calc: bool,
    ref: ChartRef,
    chart_name: str,
    before_change: Callable[[], None] = lambda: None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Edit the chart; *before_change* runs once the request is accepted, before the first write."""
    chart_obj = ref.host

    chart_doc = _chart_document_from_host(chart_obj)
    if not chart_doc:
        raise ToolExecutionError("Cannot access chart content.")

    warnings: list[str] = []
    if kwargs.get("position"):
        warnings.append("Chart placement is unchanged on edit.")

    # Resolved first, so a refused data_range leaves no undo step behind. Calc only;
    # upsert_chart refuses data_range elsewhere.
    data_range = kwargs.get("data_range")
    addr = None if data_range is None else _resolve_chart_data_range(CalcBridge(doc), data_range, ref.parent.getName())
    before_change()

    if is_calc:
        # A Calc sheet chart is always ScChartObj (XTableChart: setRanges,
        # setHasColumnHeaders, setHasRowHeaders; sc/inc/chartuno.hxx).
        if addr is not None:
            try:
                chart_obj.setRanges((addr,))
            except Exception as e:
                _raise_chart_op_error(e, prefix="Failed to set data_range", code="CHART_EDIT_ERROR")

        if "has_header" in kwargs:
            try:
                has_hdr = bool(kwargs["has_header"])
                chart_obj.setHasColumnHeaders(has_hdr)
                chart_obj.setHasRowHeaders(has_hdr)
            except Exception as e:
                _raise_chart_op_error(e, prefix="Failed to set has_header", code="CHART_EDIT_ERROR")

    try:
        _apply_chart_data_arrays(chart_doc, kwargs.get("headers"), kwargs.get("rows"))

        chart_type = kwargs.get("chart_type")
        if chart_type:
            kwargs = {**kwargs, **_kept_diagram_flags(chart_doc.getDiagram(), chart_type, kwargs)}
            chart_doc.setDiagram(chart_doc.createInstance(CHART_SERVICE_MAP[chart_type]))

        warnings.extend(_apply_chart_styling(chart_doc, **kwargs))
    except Exception as e:
        _raise_chart_op_error(e, prefix="Failed to edit chart", code="CHART_EDIT_ERROR")

    return make_tool_ok(name=chart_name, message="Chart updated.", warnings=warnings)


def _create_chart(
    ctx: ToolContext,
    host: SheetCharts | WriterEmbeds | DrawPage,
    **kwargs: Any,
) -> dict[str, Any]:
    chart_type = kwargs["chart_type"]
    chart_service = CHART_SERVICE_MAP[chart_type]
    rect = uno.createUnoStruct("com.sun.star.awt.Rectangle", X=1000, Y=1000, Width=12000, Height=8000)

    try:
        out = host.create(ctx, rect, chart_service, **kwargs)
    except Exception as e:
        # Disposal and refusals raised inside create pass through unchanged; other failures become CHART_CREATE_ERROR.
        _raise_chart_op_error(e, prefix="Failed to create chart", code="CHART_CREATE_ERROR")
    out["created"] = True
    return out


def upsert_chart(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    """Create or edit a chart."""
    doc = ctx.doc
    host = chart_host(doc)
    is_calc = isinstance(host, SheetCharts)

    # The host decides here, not doc_type: validate may have run with no
    # doc_type and taken the headers/rows path (see _validate_chart_upsert).
    if is_calc:
        if "headers" in kwargs or "rows" in kwargs:
            raise ToolExecutionError(
                "Data arrays ('headers', 'rows') are not supported in Calc. Please use 'data_range' instead.",
                code="INVALID_PARAM",
            )
    else:
        if "data_range" in kwargs:
            raise ToolExecutionError(
                "Parameter 'data_range' is only supported in Calc. For Writer/Draw, please use 'headers' and 'rows' to pass chart data.",
                code="INVALID_PARAM",
            )

    chart_name = _chart_name_from_kwargs(kwargs)
    if chart_name:
        ref = host.find(chart_name, sheet=kwargs.get("sheet"), page=kwargs.get("page"))
        if ref is not None:
            return _edit_chart_with_undo(doc, is_calc, ref, chart_name, **kwargs)
    req_err = _create_requirements_error(kwargs, is_calc=is_calc)
    if req_err:
        if chart_name:
            raise ToolExecutionError(
                _named_chart_miss_message(chart_name, req_err, kwargs, is_calc=is_calc),
                details=name_miss_details(chart_name, _chart_list_names(host), "chart_list"),
            )
        raise ToolExecutionError(req_err, code="INVALID_PARAM")
    return _create_chart(ctx, host, **kwargs)


def delete_chart(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    """Delete a chart."""
    doc = ctx.doc
    chart_name, ref, host = _require_chart(doc, kwargs)

    try:
        host.remove(ref, chart_name)

        if ref.kind == "calc_sheet":
            return make_tool_ok(deleted=chart_name, sheet=ref.parent.getName())
        result = make_tool_ok(deleted=chart_name)
        flag_untracked_delete(result, doc, "chart")
        return result
    except Exception as exc:
        _raise_chart_op_error(exc, prefix="Failed to delete chart")


class _ChartTool(ToolCalcChartBase):
    """Shared chart-tool helpers (schema strip, union ``uno_services`` and union reader tools)."""

    uno_services: list[str] | None = list(DOCUMENT_SERVICES)
    # One class serves every app, so it carries each app's reader tools. get_tools drops the
    # readers that do not support the open document (Calc readers never reach a Writer agent).
    required_core_tools: ClassVar[frozenset[str] | None] = (
        (ToolCalcChartBase.required_core_tools or frozenset())
        | (ToolWriterChartBase.required_core_tools or frozenset())
    )

    def get_parameters(self, doc_type: str | None = None) -> dict[str, Any] | None:
        params = copy.deepcopy(cast("dict[str, Any]", self.parameters))
        properties = cast("dict[str, Any]", params["properties"])
        _strip_chart_schema_for_doc_type(properties, doc_type)
        return params


class _NamedChartTool(_ChartTool):
    """Tools that require a chart name (get_info, delete)."""

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "invalid parameters"
        if not _chart_name_from_kwargs(arguments):
            return False, "Parameter 'name' is required"
        return True, None


class ChartList(_ChartTool):
    name: str | None = "chart_list"
    description: str = "List every chart in the current document (all sheets, the Writer body and frames, or all slides/pages). sheet and page do not narrow the list."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "sheet": _CHART_LOOKUP_SHEET,
            "page": _CHART_LOOKUP_PAGE,
        },
    }
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return list_charts(ctx, **kwargs)


class ChartGetInfo(_NamedChartTool):
    name: str | None = "chart_get_info"
    description: str = "Get detailed metadata for a chart by name."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the chart."},
            "sheet": _CHART_LOOKUP_SHEET,
            "page": _CHART_LOOKUP_PAGE,
        },
        "required": ["name"],
    }
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return get_chart_info(ctx, **kwargs)


class ChartDelete(_NamedChartTool):
    name: str | None = "chart_delete"
    description: str = "Delete a chart by name."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the chart to delete."},
            "sheet": _CHART_LOOKUP_SHEET,
            "page": _CHART_LOOKUP_PAGE,
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return delete_chart(ctx, **kwargs)


_CHART_UPSERT_DESCRIPTION = (
    "Create or update a chart. Omit name to create a new chart (requires chart_type and a data source: "
    "data_range on Calc, or headers and rows on Writer/Draw/Impress). "
    "When name is set, update that chart if it exists. When it does not exist, create a chart with that name "
    "if chart_type and a valid data source are provided; otherwise the chart is not found. "
    "If the name is wrong but create fields are present, a new chart is created under that name rather than updating "
    "an existing chart — verify the name when editing."
)


class ChartUpsert(_ChartTool):
    name: str | None = "chart_upsert"
    description: str = _CHART_UPSERT_DESCRIPTION
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Chart name for edit, or for create when the chart does not yet exist."},
            **CHART_PROPERTIES,
        },
    }
    is_mutation: bool | None = True

    def validate(self, arguments: dict[str, Any], *, doc_type: str | None = None, caller: str | None = None) -> tuple[Literal[False], str] | tuple[Literal[True], None]:
        ok, err = super().validate(arguments, doc_type=doc_type, caller=caller)
        if not ok:
            return False, err or "invalid parameters"
        return _validate_chart_upsert(arguments, doc_type)

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return upsert_chart(ctx, **kwargs)
