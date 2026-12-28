# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Calc standard filter (AutoFilter-style) via UNO ``XSheetFilterable`` /
# ``TableFilterField2`` / ``FilterOperator2``. Not conditional formatting.
#
# Scope (intentionally minimal — map UNO, do not invent semantics):
# - Build ``TableFilterField2`` rows from JSON: ``field``, ``operator``, ``value``,
#   optional ``is_numeric``, and ``connection`` (``FilterConnection`` AND/OR vs the
#   *previous* row). This matches Calc's Standard Filter: a single left-associative chain.
# - Set ``ContainsHeader`` on the filter descriptor; call ``setFilterFields2`` / ``filter``.
#
# We do *not* implement helper columns, boolean expression trees, or multi-pass workflows
# here — those would be separate features (see docs/calc/sheet-filter.md §5).
#
# UNO filter descriptor exposes other properties (e.g. ``UseRegularExpressions``,
# ``IsCaseSensitive``, copy-to-output options). They are not wired through yet; add
# explicit kwargs + tests when needed rather than half-setting ``XPropertySet`` values.

from __future__ import annotations

import io
import logging
import re
import zipfile
from typing import TYPE_CHECKING, Any

import uno

from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcSheetBase
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import query_interface, range_args
from plugin.calc.manipulator import check_editable
from plugin.calc.sheet_filter_criteria import (
    FILTER_OPERATOR2_LABELS,
    parse_sheet_filter_criterion,
)
from plugin.framework.errors import ToolExecutionError, make_tool_ok, uno_read
from plugin.framework.uno_context import create_property_value

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

_RANGE_PARAM_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": f"Range to filter (A1:D20 or a named range). {CALC_SHEET_PREFIX_NOTE}",
}
_HAS_HEADER_PARAM_SCHEMA: dict[str, Any] = {
    "type": "boolean",
    "default": True,
    "description": "First row is headers only.",
}


def _field_to_dict(ff: Any, idx: int) -> dict[str, Any]:
    out: dict[str, Any] = {"index": idx}
    op = uno_read(lambda: int(ff.Operator), None)
    if op is not None:
        out["operator"] = FILTER_OPERATOR2_LABELS[op] if 0 <= op < len(FILTER_OPERATOR2_LABELS) else str(op)
        out["operator_code"] = op

    field = uno_read(lambda: int(ff.Field), None)
    if field is not None:
        out["field"] = field

    # LibreOffice fills Connection with a FilterConnection enum (convertQueryEntryToUno,
    # sc/source/ui/unoobj/datauno.cxx); PyUNO hands back a uno.Enum whose value is
    # "AND" or "OR". The first criterion's connection carries no meaning.
    out["connection"] = uno_read(lambda: ff.Connection.value, "AND")

    is_num = uno_read(lambda: bool(ff.IsNumeric), None)
    if is_num is not None:
        out["is_numeric"] = is_num
        raw_val = uno_read(lambda: ff.NumericValue if is_num else ff.StringValue, None)
        if raw_val is not None:
            out["value"] = raw_val
    return out


def _build_filter_fields2(criteria: list[dict[str, Any]], range_width: int) -> tuple[Any, ...]:
    fields: list[Any] = []
    for i, c_raw in enumerate(criteria):
        c = parse_sheet_filter_criterion(c_raw, i == 0)
        if c.field >= range_width:
            raise ToolExecutionError(
                f"Filter criterion field index {c.field} is out of bounds (range has {range_width} columns).",
                code="INVALID_PARAM",
            )
        st: Any = uno.createUnoStruct("com.sun.star.sheet.TableFilterField2")
        st.Field = c.field
        st.Operator = c.operator
        st.Connection = c.connection
        st.IsNumeric = c.is_numeric
        st.NumericValue = c.numeric_value
        st.StringValue = c.string_value
        fields.append(st)
    return tuple(fields)


def _filter_descriptor(
    cell_range: Any,
    *,
    empty: bool,
    has_header: bool | None,
) -> tuple[Any, Any, Any]:
    # A cell range (ScCellRangeObj) is always XSheetFilterable, and its filter
    # descriptor (ScFilterDescriptorBase, sc/inc/datauno.hxx) is always an
    # XPropertySet and an XSheetFilterDescriptor2.
    xf = query_interface(cell_range, "com.sun.star.sheet.XSheetFilterable")
    fd = xf.createFilterDescriptor(empty)
    if has_header is not None:
        query_interface(fd, "com.sun.star.beans.XPropertySet").setPropertyValue("ContainsHeader", has_header)
    fd2 = query_interface(fd, "com.sun.star.sheet.XSheetFilterDescriptor2")
    return xf, fd, fd2


def _sheet_protection_allows_autofilter(ctx: ToolContext, cell_range: Any) -> bool:
    """True when the live sheet's Protect Sheet settings allow AutoFilter.

    UNO exposes ``isProtected`` and not the per-option flags. An ODS copy
    (``calc8``) asks to re-type SHA-512 sheet passwords
    (``ScDocShell::SaveAs``, ``sc/source/ui/docshell/docsh.cxx:1899``) and
    omits ``loext:table-protection`` when LibreOffice saves plain ODF 1.3,
    so the option is read from an in-memory xlsx copy. LibreOffice writes
    ``autoFilter="false"`` when Use AutoFilter is on
    (``XclExpSheetProtection::SaveXml``, ``sc/source/filter/excel/excrecds.cxx:464``).
    The worksheet part number is the sheet index plus one
    (``sc/source/filter/excel/excdoc.cxx:696``).
    """
    # xlsx export temporarily renames sheet names longer than 31 UTF-16 units
    # (``XclExpXmlStream::validateTabNames`` uses ``OUString::getLength()``,
    # ``sc/source/filter/excel/xestream.cxx:1218``). LibreOffice counts UTF-16
    # units, so an emoji is two. A formula waiting to recalculate that names
    # the sheet in text, such as INDIRECT, can keep #REF! after the names
    # are restored.
    if any(len(name.encode("utf-16-le")) // 2 > 31 for name in ctx.doc.getSheets().getElementNames()):
        return False
    manager = ctx.ctx.getServiceManager()
    written = manager.createInstance("com.sun.star.io.SequenceOutputStream")
    ctx.doc.storeToURL(
        "private:stream",
        (
            create_property_value("FilterName", "Calc MS Excel 2007 XML"),
            create_property_value("OutputStream", written),
        ),
    )
    part = f"xl/worksheets/sheet{cell_range.getRangeAddress().Sheet + 1}.xml"
    with zipfile.ZipFile(io.BytesIO(bytes(written.getWrittenBytes()))) as archive:
        tag = re.search(rb"<sheetProtection\b[^>]*>", archive.read(part))
    return tag is not None and b'autoFilter="false"' in tag.group(0)


def _refuse_protected_filter(ctx: ToolContext, cell_range: Any) -> None:
    """Refuse filter edits on a protected sheet unless Use AutoFilter is on.

    Calc's Data menu disables AutoFilter in that case
    (``ScCellShell::GetDBState``, ``sc/source/ui/view/cellsh2.cxx:1186``).
    ``ScCellRangeObj::filter`` (``sc/source/ui/unoobj/cellsuno.cxx:5323``) does not
    check protection, so the UNO call would hide rows anyway.
    """
    sheet = cell_range.getSpreadsheet()
    if not sheet.isProtected():
        return
    if _sheet_protection_allows_autofilter(ctx, cell_range):
        return
    check_editable(ctx.doc, cell_range=cell_range, allow_unlocked=False)


def _run_filter(
    ctx: ToolContext,
    kwargs: dict[str, Any],
    criteria: list[dict[str, Any]],
) -> str:
    range_name = range_args(kwargs.get("range"), exactly_one=True)[0]
    has_header: bool = kwargs["has_header"]
    cell_range = CalcBridge(ctx.doc).resolve_range_or_address(range_name)
    ra = cell_range.getRangeAddress()
    range_width = ra.EndColumn - ra.StartColumn + 1
    xf, fd, fd2 = _filter_descriptor(
        cell_range,
        empty=True,
        has_header=has_header,
    )
    fields = _build_filter_fields2(criteria, range_width=range_width)
    _refuse_protected_filter(ctx, cell_range)
    fd2.setFilterFields2(fields)
    xf.filter(fd)
    return range_name


_CRITERIA_ARRAY_DESCRIPTION = (
    "Non-empty ordered conditions; combined left-to-right ((c1) conn2 c2) conn3… like Calc Standard "
    "Filter—not arbitrary parentheses. First item: omit connection (ignored). From item 2: omit "
    "or AND (default) vs previous, or OR. "
    'Examples: [{"field":0,"operator":"EQUAL","value":"X"},{"field":1,"operator":"GREATER","value":"10","is_numeric":true}]; '
    '[{"field":1,"operator":"CONTAINS","value":"a"},{"field":3,"operator":"CONTAINS","value":"b","connection":"OR"}].'
)

_CRITERION_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "field": {"type": "integer", "description": "0-based column index within range (leftmost column = 0)."},
        "operator": {"type": "string", "enum": list(FILTER_OPERATOR2_LABELS), "description": "LibreOffice FilterOperator2 (see enum)."},
        # A JSON number without is_numeric is a numeric comparison in parse_sheet_filter_criterion.
        "value": {"type": ["string", "number"], "description": ("Omit for EMPTY/NOT_EMPTY. Numeric string for TOP_*/BOTTOM_* operators. Otherwise set is_numeric when comparing numbers.")},
        "is_numeric": {"type": "boolean", "description": "If true, value is NumericValue; else StringValue."},
        "connection": {"type": "string", "enum": ["AND", "OR"], "description": ("Combines with previous criterion only. Omit on first item. Case-insensitive AND/OR.")},
    },
    "required": ["field", "operator"],
}


class ApplySheetFilter(ToolCalcSheetBase):
    """Apply a standard sheet filter (AutoFilter-style) on a cell range."""

    name: str | None = "sheet_apply_filter"
    description: str = "Hide rows that do not match a standard Calc filter (not conditional formatting). One column per criterion; chain with connection (AND default) after the first."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "description": "See criteria for AND/OR chaining.",
        "properties": {
            "range": _RANGE_PARAM_SCHEMA,
            "has_header": _HAS_HEADER_PARAM_SCHEMA,
            "criteria": {"type": "array", "items": _CRITERION_ITEM_SCHEMA, "description": _CRITERIA_ARRAY_DESCRIPTION, "minItems": 1},
        },
        "required": ["range", "criteria"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        criteria = kwargs.get("criteria")
        if not isinstance(criteria, list) or not criteria:
            raise ToolExecutionError("criteria must be a non-empty list of filter conditions.", code="INVALID_PARAM")

        range_name = _run_filter(ctx, kwargs, criteria=criteria)
        count = len(criteria)
        log.info("Sheet filter applied on %s (%d conditions).", range_name.upper(), count)
        return make_tool_ok(range=range_name, criteria_count=count)


class ClearSheetFilter(ToolCalcSheetBase):
    """Remove the standard filter from a range (show all rows again)."""

    name: str | None = "sheet_clear_filter"
    description: str = "Remove the active standard sheet filter on a range so all rows show again. Use the same range (and has_header) as sheet_apply_filter."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": _RANGE_PARAM_SCHEMA,
            "has_header": _HAS_HEADER_PARAM_SCHEMA,
        },
        "required": ["range"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        range_name = _run_filter(ctx, kwargs, [])
        log.info("Sheet filter cleared on %s.", range_name.upper())
        return make_tool_ok(range=range_name, cleared=True)


class GetSheetFilter(ToolCalcSheetBase):
    """Read back current filter criteria for a range (round-trip debugging)."""

    name: str | None = "sheet_get_filter"
    description: str = "Return active filter criteria and has_header for a range, or empty if none."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"range": _RANGE_PARAM_SCHEMA}, "required": ["range"]}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        range_name = range_args(kwargs.get("range"), exactly_one=True)[0]
        cell_range = CalcBridge(ctx.doc).resolve_range_or_address(range_name)
        _xf, fd, fd2 = _filter_descriptor(
            cell_range,
            empty=False,
            has_header=None,
        )

        crit = [_field_to_dict(ff, i) for i, ff in enumerate(fd2.getFilterFields2())]

        ps = query_interface(fd, "com.sun.star.beans.XPropertySet")
        ch = uno_read(lambda: bool(ps.getPropertyValue("ContainsHeader")), None)

        return make_tool_ok(range=range_name, has_header=ch, criteria=crit, count=len(crit))
