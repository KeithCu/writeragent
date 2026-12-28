# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
"""Calc DataPilot (pivot table) tools — specialized tier.

Field names are the source header row, unlisted fields stay hidden, pivot
names are unique in the document, and refresh materializes the output.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, NoReturn

try:
    from com.sun.star.sheet.GeneralFunction import (
        AVERAGE,
        COUNT,
        COUNTNUMS,
        MAX,
        MIN,
        PRODUCT,
        STDEV,
        STDEVP,
        SUM,
        VAR,
        VARP,
    )
except ImportError:
    AVERAGE = "AVERAGE"  # type: ignore
    COUNT = "COUNT"  # type: ignore
    COUNTNUMS = "COUNTNUMS"  # type: ignore
    MAX = "MAX"  # type: ignore
    MIN = "MIN"  # type: ignore
    PRODUCT = "PRODUCT"  # type: ignore
    STDEV = "STDEV"  # type: ignore
    STDEVP = "STDEVP"  # type: ignore
    SUM = "SUM"  # type: ignore
    VAR = "VAR"  # type: ignore
    VARP = "VARP"  # type: ignore

try:
    from com.sun.star.sheet.DataPilotFieldOrientation import COLUMN, DATA, HIDDEN, PAGE, ROW
except ImportError:
    COLUMN = "COLUMN"  # type: ignore
    DATA = "DATA"  # type: ignore
    HIDDEN = "HIDDEN"  # type: ignore
    PAGE = "PAGE"  # type: ignore
    ROW = "ROW"  # type: ignore

try:
    from com.sun.star.sheet.FilterOperator import EQUAL
except ImportError:
    EQUAL = "EQUAL"  # type: ignore
import uno

from plugin.calc.address_utils import MAX_COL, MAX_ROW, format_address, format_range, format_range_address, qualify_a1, split_sheet_prefix
from plugin.calc.base import ToolCalcPivotBase
from plugin.calc.bridge import CalcBridge, filter_agent_sheet_names
from plugin.calc.calc_utils import FORMULA_RESULT_ERROR, query_interface
from plugin.calc.formula_dialect import make_cell_address
from plugin.calc.manipulator import refuse_occupied_cells
from plugin.doc.compound_undo import RollbackFailedError, UndoContextLeakError, UndoStepOrRollback
from plugin.framework.errors import CalcError, ToolExecutionError, WriterAgentException, best_effort, is_disposal, make_tool_ok, name_miss_details, reraise_if_disposed
from plugin.framework.i18n import _

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

_DATA_FUNCTIONS: dict[str, Any] = {
    "SUM": SUM,
    "COUNT": COUNT,
    "AVERAGE": AVERAGE,
    "MAX": MAX,
    "MIN": MIN,
    "PRODUCT": PRODUCT,
    "COUNTNUMS": COUNTNUMS,
    "COUNT_NUMS": COUNTNUMS,
    "STDEV": STDEV,
    "STDEVP": STDEVP,
    "VAR": VAR,
    "VARP": VARP,
}


def _get_dp_tables(sheet: Any) -> Any:
    sup = query_interface(sheet, "com.sun.star.sheet.XDataPilotTablesSupplier")
    if sup is None:
        raise ToolExecutionError("Sheet does not support DataPilot tables.")
    return sup.getDataPilotTables()


def _set_field_orientations(
    desc: Any,
    row_fields: list[str],
    column_fields: list[str],
    data_fields: list[str],
    page_fields: list[str],
    *,
    data_functions: dict[str, str] | None = None,
    page_filters: dict[str, Any] | None = None,
) -> None:
    names = row_fields + column_fields + data_fields + page_fields
    if len(names) != len(set(names)):
        raise ToolExecutionError("Duplicate field name in row/column/data/page lists.", code="INVALID_PARAM")

    layout: dict[str, Any] = {}
    for n in row_fields:
        layout[n] = ROW
    for n in column_fields:
        layout[n] = COLUMN
    for n in data_fields:
        layout[n] = DATA
    for n in page_fields:
        layout[n] = PAGE

    fields = desc.getDataPilotFields()
    by_name: dict[str, tuple[int, Any]] = {}
    for i in range(fields.getCount()):
        field = fields.getByIndex(i)
        by_name[field.getName()] = (i, field)
    missing = [n for n in layout if n not in by_name]
    if missing:
        avail = sorted(by_name.keys())
        raise ToolExecutionError(
            "Unknown pivot field name(s): " + ", ".join(missing) + ". Available column headers: " + ", ".join(avail),
            code="INVALID_PARAM",
        )

    fn_by_field: dict[str, Any] = {}
    for fld_name, func_name in (data_functions or {}).items():
        if fld_name not in data_fields:
            raise ToolExecutionError(f"Field '{fld_name}' in data_functions must be in data_fields.", code="INVALID_PARAM")
        key = str(func_name).strip().upper()
        if key not in _DATA_FUNCTIONS:
            allowed = ", ".join(sorted(_DATA_FUNCTIONS.keys()))
            raise ToolExecutionError(
                f"Unknown data function '{func_name}'. Allowed functions: {allowed}", code="INVALID_PARAM"
            )
        fn_by_field[fld_name] = _DATA_FUNCTIONS[key]

    for nm, (_idx, fld) in by_name.items():
        orient = layout.get(nm, HIDDEN)
        fld.setPropertyValue("Orientation", orient)
        if orient == DATA:
            fld.setPropertyValue("Function", fn_by_field.get(nm, SUM))

    if page_filters:
        filter_fields = []
        for pf_name, pf_val in page_filters.items():
            if pf_name not in page_fields:
                raise ToolExecutionError(f"Field '{pf_name}' in page_filters must be in page_fields.", code="INVALID_PARAM")
            f_idx, _fld = by_name[pf_name]
            is_num = isinstance(pf_val, (int, float)) and not isinstance(pf_val, bool)
            tff = uno.createUnoStruct(
                "com.sun.star.sheet.TableFilterField",
                Field=f_idx,
                Operator=EQUAL,
                IsNumeric=is_num,
                NumericValue=float(pf_val) if is_num else 0.0,
                StringValue=str(pf_val),
            )
            filter_fields.append(tff)

        filter_desc = desc.getFilterDescriptor()
        if filter_desc is not None:
            filter_desc.setFilterFields(tuple(filter_fields))


def _pivot_sheets(doc: Any, sheet_name: str | None = None) -> list[Any]:
    """Sheets a pivot lookup or list scans: the named sheet, else every agent-visible sheet.

    A named sheet comes from CalcBridge.get_sheet, so a missing name raises its
    UnoObjectError (UNO_OBJECT_ERROR, with the available sheet names), which the
    tools let reach execute_safe. With no name, internal sheets whose name starts
    with "_" are skipped, the same rule sheet_list follows, so a lookup never
    finds or suggests a pivot the agent cannot see in pivot_table_list.
    """
    if sheet_name:
        return [CalcBridge(doc).get_sheet(sheet_name)]
    sheets = doc.getSheets()
    return [sheets.getByName(n) for n in filter_agent_sheet_names(sheets.getElementNames())]


def _find_pivot(doc: Any, name: str, sheet_name: str | None = None) -> tuple[Any, Any, Any]:
    """Return ``(table, sheet, dp_tables)`` for the pivot called *name*.

    Raises:
        ToolExecutionError: code PIVOT_TABLE_NOT_FOUND, with ``hint`` and ``similar``
            drawn from the pivots on agent-visible sheets.
        UnoObjectError: *sheet_name* is not a sheet (CalcBridge.get_sheet).
    """
    for sheet in _pivot_sheets(doc, sheet_name):
        dp_tables = _get_dp_tables(sheet)
        if dp_tables.hasByName(name):
            return dp_tables.getByName(name), sheet, dp_tables
    where = f" on sheet '{sheet_name}'" if sheet_name else ""
    known = [str(n) for visible in _pivot_sheets(doc) for n in _get_dp_tables(visible).getElementNames()]
    raise ToolExecutionError(
        f"Pivot table '{name}' not found{where}.",
        code="PIVOT_TABLE_NOT_FOUND",
        details=name_miss_details(name, known, "pivot_table_list"),
    )


def _resolve_qualified_ref(
    bridge: CalcBridge, ref: str, sheet_arg: Any, ref_label: str, sheet_label: str,
) -> Any:
    """Resolve *ref*, qualified by *sheet_arg* when *ref* has no sheet prefix.

    The bridge's missing-sheet ``UnoObjectError`` and a disposed document reach
    execute_safe unchanged. A ``CalcError`` from an unreadable range, and any
    other failure, is reported with the argument it came from.
    """
    ref = bridge.ref_with_known_sheet(ref)
    prefix = split_sheet_prefix(ref)[0]
    if prefix is not None and sheet_arg and prefix.casefold() != str(sheet_arg).casefold():
        raise ToolExecutionError(
            f"{ref_label} names sheet '{prefix}' but {sheet_label} says '{sheet_arg}' — pass one or the other.",
            code="INVALID_PARAM",
        )
    resolved = ref if prefix is not None or not sheet_arg else qualify_a1(str(sheet_arg), ref)
    try:
        return bridge.resolve_range_or_address(resolved)
    except Exception as exc:
        if is_disposal(exc):
            raise
        if isinstance(exc, WriterAgentException) and not isinstance(exc, CalcError):
            raise
        raise ToolExecutionError(f"Cannot resolve {ref_label} '{ref}': {exc}", code="INVALID_PARAM") from exc


class _PivotRollback(Exception):
    """Internal sentinel that rolls back a blocked or probe pivot creation."""


def _drop_stray_pivot(dp_tables: Any, pivot_name: str, context: str) -> None:
    """Remove a stray pivot after an undo group has exited.

    LibreOffice records ``removeByName`` even when the undo manager is locked
    (``UndoLock`` does not survive DataPilot calls), so one Ctrl+Z after a
    failed overflowing insert can bring the empty pivot back.
    """
    if dp_tables.hasByName(pivot_name):
        best_effort(lambda: dp_tables.removeByName(pivot_name), context)


_MAX_PIVOT_REFRESH_RETRIES = 3


def _is_single_cell_range(ra: Any) -> bool:
    """True when *ra* spans only one cell (Calc leaves a 1x1 output when a pivot cannot materialize)."""
    return int(ra.StartColumn) == int(ra.EndColumn) and int(ra.StartRow) == int(ra.EndRow)


def _pivot_output_has_error(sheet: Any, ora: Any) -> bool:
    """True when any cell in pivot output range *ora* on *sheet* holds a formula error."""
    out_rng = sheet.getCellRangeByPosition(
        int(ora.StartColumn), int(ora.StartRow), int(ora.EndColumn), int(ora.EndRow)
    )
    return len(out_rng.queryFormulaCells(FORMULA_RESULT_ERROR).getRangeAddresses()) > 0


def _pivot_first_cell_has_error(sheet: Any, ora: Any) -> bool:
    """True when the top-left cell of pivot output range *ora* on *sheet* holds an error."""
    return int(sheet.getCellByPosition(int(ora.StartColumn), int(ora.StartRow)).getError()) != 0


def _refresh_pivot(dpt: Any, sheet: Any) -> Any:
    """Refresh *dpt* and retry a few times if LibreOffice leaves an error (e.g. ``#SPILL!``) in its first cell.

    Returns the post-refresh output range address.
    """
    dpt.refresh()
    ora = dpt.getOutputRange()
    for _retry in range(_MAX_PIVOT_REFRESH_RETRIES):
        if not _pivot_first_cell_has_error(sheet, ora):
            break
        dpt.refresh()
        ora = dpt.getOutputRange()
    return ora


def _sheet_has_content_in_quadrant(sheet: Any, start_col: int, start_row: int) -> tuple[bool, int, int]:
    """Return ``(may_collide, used_end_col, used_end_row)`` for a pivot anchored at *(start_col, start_row)*."""
    cursor = sheet.createCursor()
    cursor.gotoEndOfUsedArea(False)
    end_addr = cursor.getRangeAddress()
    end_col, end_row = int(end_addr.EndColumn), int(end_addr.EndRow)
    if start_col > end_col or start_row > end_row:
        return False, end_col, end_row
    if end_col == 0 and end_row == 0 and not sheet.getCellByPosition(0, 0).getFormula():
        return False, end_col, end_row
    return True, end_col, end_row


def _measure_pivot_size(
    doc: Any,
    dest_sheet: Any,
    dp_tables: Any,
    pivot_name: str,
    dest_sheet_idx: int,
    build_desc: Callable[[], Any],
    *,
    used_end: tuple[int, int] | None = None,
) -> tuple[int, int] | None:
    """Return ``(width, height)`` for *pivot_name* by inserting on empty space and rolling back.

    Probing past the sheet's used area inside ``UndoStepOrRollback`` recovers the real
    output dimensions without leaving a pivot table, cell edits, or a Redo entry behind.
    """
    if used_end is None:
        cursor = dest_sheet.createCursor()
        cursor.gotoEndOfUsedArea(False)
        end_addr = cursor.getRangeAddress()
        end_col, end_row = int(end_addr.EndColumn), int(end_addr.EndRow)
    else:
        end_col, end_row = used_end
    probe_row = end_row + 2
    probe_col = 0
    if probe_row > MAX_ROW - 1000:
        probe_row = 0
        probe_col = end_col + 2
        if probe_col > MAX_COL - 100:
            return None
    probe_addr = make_cell_address(dest_sheet_idx, probe_col, probe_row)
    probe_title = _("WriterAgent: Create pivot table")
    size: tuple[int, int] | None = None
    group = UndoStepOrRollback(doc, probe_title)
    try:
        with group:
            dp_tables.insertNewByName(pivot_name, probe_addr, build_desc())
            if dp_tables.hasByName(pivot_name):
                dpt = query_interface(dp_tables.getByName(pivot_name), "com.sun.star.sheet.XDataPilotTable")
                if dpt is not None:
                    ora = dpt.getOutputRange()
                    if not _is_single_cell_range(ora):
                        size = (
                            int(ora.EndColumn) - int(ora.StartColumn) + 1,
                            int(ora.EndRow) - int(ora.StartRow) + 1,
                        )
            raise _PivotRollback()
    except _PivotRollback:
        pass
    except (RollbackFailedError, UndoContextLeakError):
        raise
    except Exception as exc:
        reraise_if_disposed(exc)
    if not group.rolled_back:
        _drop_stray_pivot(dp_tables, pivot_name, "remove probe pivot")
    return size


def _raise_pivot_blocked(pivot_name: str, dest_sheet_actual: str, dest_a1: str, needed: str) -> NoReturn:
    """Raise ``SPILL_BLOCKED`` for a pivot whose destination is blocked or overlaps its source."""
    raise CalcError(
        f"Pivot table '{pivot_name}' needs {needed} at {qualify_a1(dest_sheet_actual, dest_a1)}, "
        "which is blocked or overlaps the source range. Nothing was written; choose an empty area.",
        code="SPILL_BLOCKED",
        details={"needed_range": needed},
    )


def _refuse_blocked_pivot(
    doc: Any,
    dest_sheet: Any,
    dp_tables: Any,
    pivot_name: str,
    ra: Any,
    dest_sheet_actual: str,
    dest_a1: str,
    build_desc: Callable[[], Any],
    *,
    size: tuple[int, int] | None = None,
    used_end: tuple[int, int] | None = None,
) -> NoReturn:
    """Refuse a pivot whose destination area is occupied or overlaps source data."""
    sc, sr = int(ra.StartColumn), int(ra.StartRow)
    if size is None:
        size = _measure_pivot_size(
            doc, dest_sheet, dp_tables, pivot_name, int(ra.Sheet), build_desc, used_end=used_end
        )
    if size is not None:
        ec = min(sc + size[0] - 1, MAX_COL)
        er = min(sr + size[1] - 1, MAX_ROW)
        refuse_occupied_cells(dest_sheet, sc, sr, ec, er)
        needed = format_range(sc, sr, ec, er, collapse_single=True)
    else:
        needed = dest_a1
    _raise_pivot_blocked(pivot_name, dest_sheet_actual, dest_a1, needed)


class CreatePivotTable(ToolCalcPivotBase):
    """Create a DataPilot (pivot) table from a rectangular source range."""

    name: str | None = "pivot_table_create"
    description: str = "Create a pivot table (DataPilot) from a source data range. Field names must match the header row column titles in the source range. Place the result on an existing sheet at destination_cell, or say so in your answer if a new sheet is needed first."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Unique name for this pivot table in the document."},
            "source_range": {"type": "string", "description": "Data range including headers, e.g. A1:D20."},
            "source_sheet": {"type": "string", "description": "Sheet containing source_range. Omit to use the active sheet."},
            "destination_cell": {"type": "string", "description": "Top-left cell for the pivot output, e.g. A1 or F3."},
            "destination_sheet": {"type": "string", "description": "Sheet where the pivot is drawn. Omit to use the active sheet."},
            "row_fields": {"type": "array", "items": {"type": "string"}, "description": "Source column headers to use as row fields."},
            "column_fields": {"type": "array", "items": {"type": "string"}, "description": "Source column headers to use as column fields."},
            "data_fields": {"type": "array", "items": {"type": "string"}, "description": "Source column headers to aggregate in the data area (required)."},
            "page_fields": {"type": "array", "items": {"type": "string"}, "description": "Optional page/filter fields (headers)."},
            "data_functions": {"type": "object", "description": "Optional map of data field name to aggregate function: SUM, COUNT, AVERAGE, MAX, MIN, PRODUCT, COUNTNUMS, STDEV, STDEVP, VAR, VARP."},
            "page_filters": {"type": "object", "description": "Optional map of page field name to filter value."},
        },
        "required": ["name", "source_range", "destination_cell", "data_fields"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        bridge = CalcBridge(doc)

        pivot_name = kwargs["name"].strip()
        if not pivot_name:
            return self._tool_error("name is required.", code="INVALID_PARAM")

        data_fields = kwargs["data_fields"]
        if not data_fields:
            return self._tool_error("data_fields must be a non-empty array of header names.", code="INVALID_PARAM")

        range_str = kwargs.get("source_range", "").strip()
        dest_cell = kwargs.get("destination_cell", "").strip()
        if not range_str or not dest_cell:
            return self._tool_error("source_range and destination_cell are required.", code="INVALID_PARAM")

        src_sheet_name = kwargs.get("source_sheet")
        dest_sheet_name = kwargs.get("destination_sheet")

        src_obj = _resolve_qualified_ref(bridge, range_str, src_sheet_name, "source_range", "source_sheet")

        src_addr = src_obj.getRangeAddress()
        num_rows = src_addr.EndRow - src_addr.StartRow + 1
        num_cols = src_addr.EndColumn - src_addr.StartColumn + 1
        if num_rows < 2:
            return self._tool_error("Source range must have at least 2 rows (header row and data rows).", code="INVALID_PARAM")

        # Header validation: every header cell non-empty
        for c in range(num_cols):
            if not src_obj.getCellByPosition(c, 0).getString().strip():
                return self._tool_error(f"Header cell in column {c + 1} of source range is empty.", code="INVALID_PARAM")

        dest_obj = _resolve_qualified_ref(bridge, dest_cell, dest_sheet_name, "destination_cell", "destination_sheet")

        # A cell and a range both expose getRangeAddress (ScCellObj derives from
        # ScCellRangeObj, sc/inc/cellsuno.hxx); a range destination anchors the pivot
        # at its top-left cell.
        ra = dest_obj.getRangeAddress()
        dest_addr = make_cell_address(ra.Sheet, ra.StartColumn, ra.StartRow)

        dest_sheet = doc.getSheets().getByIndex(dest_addr.Sheet)

        row_fields = list(kwargs.get("row_fields") or [])
        column_fields = list(kwargs.get("column_fields") or [])
        page_fields = list(kwargs.get("page_fields") or [])
        data_functions = kwargs.get("data_functions")
        page_filters = kwargs.get("page_filters")

        # Pivot names are unique across the workbook: LibreOffice renames a duplicate
        # made on another sheet instead of refusing it (ScDBDocFunc::CreatePivotTable,
        # sc/source/ui/docshell/dbdocfun.cxx, the #i94570 check). Scan every sheet,
        # internal ones included, before insert so no stray table is left behind
        # under a generated name.
        sheets = doc.getSheets()
        for sname in sheets.getElementNames():
            if _get_dp_tables(sheets.getByName(sname)).hasByName(pivot_name):
                return self._tool_error(f"Pivot table '{pivot_name}' already exists on sheet '{sname}'.", code="INVALID_PARAM")

        dp_tables = _get_dp_tables(dest_sheet)

        def _build_desc() -> Any:
            d = dp_tables.createDataPilotDescriptor()
            d.setSourceRange(src_addr)
            _set_field_orientations(
                d,
                row_fields,
                column_fields,
                data_fields,
                page_fields,
                data_functions=data_functions,
                page_filters=page_filters,
            )
            return d

        desc = _build_desc()
        sc, sr = int(ra.StartColumn), int(ra.StartRow)
        dest_a1 = format_address(sc, sr)
        dest_sheet_actual = dest_sheet.getName()

        # ScDBDocFunc::CreatePivotTable (sc/source/ui/docshell/dbdocfun.cxx:1833) skips
        # IsBlockEmpty when bApi=true on older LibreOffice (silently overwriting occupied
        # cells) and collapses getOutputRange() to 1x1 on newer builds. A pivot placed
        # inside its own source range would also count its own output on refresh. When
        # the destination quadrant overlaps the sheet's used area or can reach the source
        # range, measure on empty space first and refuse any occupied cell or source
        # overlap before inserting at dest_addr.
        may_collide, used_end_col, used_end_row = _sheet_has_content_in_quadrant(dest_sheet, sc, sr)
        may_reach_source = (
            int(src_addr.Sheet) == int(ra.Sheet)
            and sc <= int(src_addr.EndColumn)
            and sr <= int(src_addr.EndRow)
        )
        measured_size: tuple[int, int] | None = None
        if may_collide or may_reach_source:
            measured_size = _measure_pivot_size(
                doc,
                dest_sheet,
                dp_tables,
                pivot_name,
                int(ra.Sheet),
                _build_desc,
                used_end=(used_end_col, used_end_row),
            )
            w, h = measured_size or (1, 1)
            ec = min(sc + w - 1, MAX_COL)
            er = min(sr + h - 1, MAX_ROW)
            refuse_occupied_cells(dest_sheet, sc, sr, ec, er)
            if may_reach_source and ec >= int(src_addr.StartColumn) and er >= int(src_addr.StartRow):
                needed = format_range(sc, sr, ec, er, collapse_single=True)
                _raise_pivot_blocked(pivot_name, dest_sheet_actual, dest_a1, needed)

        # Raising inside the bracket undoes the insert so a failed rename check,
        # blocked output, or refresh leaves no stray pivot table or extra undo entries.
        undo_title = _("WriterAgent: Create pivot table")
        group = UndoStepOrRollback(doc, undo_title)
        blocked = False
        try:
            with group:
                dp_tables.insertNewByName(pivot_name, dest_addr, desc)
                # Release the DataPilot descriptor before any refresh: refreshing while
                # the descriptor (or its fields object) is still alive can leave #SPILL!
                # (Err:541) in the top-left Filter cell, and retries do not clear it until
                # the descriptor is dropped.
                del desc
                if not dp_tables.hasByName(pivot_name):
                    raise ToolExecutionError(f"Pivot table '{pivot_name}' was not created; that name may already exist in the document.")

                tbl_any = dp_tables.getByName(pivot_name)
                dpt = query_interface(tbl_any, "com.sun.star.sheet.XDataPilotTable")
                if dpt is not None:
                    ora = dpt.getOutputRange()
                    if _is_single_cell_range(ora):
                        raise _PivotRollback()
                    # insertNewByName already materializes the output; refresh only when an
                    # output cell shows an error (e.g. #VALUE! in some layouts), retrying if
                    # refresh leaves an error in the top-left Filter cell.
                    if _pivot_output_has_error(dest_sheet, ora):
                        try:
                            ora = _refresh_pivot(dpt, dest_sheet)
                        except Exception as exc:
                            reraise_if_disposed(exc)
                            raise ToolExecutionError(f"Failed to refresh new pivot table '{pivot_name}': {exc}") from exc
                        if _is_single_cell_range(ora):
                            raise _PivotRollback()
        except _PivotRollback:
            blocked = True
        except UndoContextLeakError:
            # The pivot is already in the document; leave it in place.
            raise
        except Exception as exc:
            reraise_if_disposed(exc)
            # ScDBDocFunc::CreatePivotTable (sc/source/ui/docshell/dbdocfun.cxx:1798-1817)
            # inserts the table before checking sheet overflow and returns false without
            # recording undo, so drop any stray table after the undo group has exited.
            if not group.rolled_back:
                _drop_stray_pivot(dp_tables, pivot_name, "remove stray pivot after failed insert")
            raise

        if blocked:
            if not group.rolled_back:
                _drop_stray_pivot(dp_tables, pivot_name, "remove blocked pivot")
            _refuse_blocked_pivot(
                doc,
                dest_sheet,
                dp_tables,
                pivot_name,
                ra,
                dest_sheet_actual,
                dest_a1,
                _build_desc,
                size=measured_size,
                used_end=(used_end_col, used_end_row),
            )

        return make_tool_ok(
            message=f"Created pivot table '{pivot_name}' at {qualify_a1(dest_sheet_actual, dest_a1)}.",
            name=pivot_name,
            destination_sheet=dest_sheet_actual,
            destination_cell=dest_a1,
        )


class RefreshPivotTable(ToolCalcPivotBase):
    """Refresh a DataPilot table from its current source range."""

    name: str | None = "pivot_table_refresh"
    description: str = "Reload pivot table data from the source range. If sheet is omitted, searches all sheets for name."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"name": {"type": "string", "description": "Name of the pivot table."}, "sheet": {"type": "string", "description": "Sheet containing the pivot. Omit to search the workbook."}}, "required": ["name"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        name = kwargs["name"].strip()
        if not name:
            return self._tool_error("name is required.", code="INVALID_PARAM")

        tbl_any, sheet, _dp = _find_pivot(doc, name, sheet_name=kwargs.get("sheet"))

        dpt = query_interface(tbl_any, "com.sun.star.sheet.XDataPilotTable")
        if dpt is None:
            return self._tool_error(f"Cannot access DataPilot interface for '{name}'.")

        _refresh_pivot(dpt, sheet)
        return make_tool_ok(message=f"Refreshed pivot table '{name}'.")


class DeletePivotTable(ToolCalcPivotBase):
    """Delete a DataPilot (pivot) table."""

    name: str | None = "pivot_table_delete"
    description: str = "Delete a pivot table by name. If sheet is omitted, searches all sheets for name."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the pivot table to delete."},
            "sheet": {"type": "string", "description": "Sheet containing the pivot table. Omit to search all sheets."},
        },
        "required": ["name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        name = kwargs["name"].strip()
        if not name:
            return self._tool_error("name is required.", code="INVALID_PARAM")

        _tbl, sheet, dp_tables = _find_pivot(doc, name, sheet_name=kwargs.get("sheet"))
        dp_tables.removeByName(name)
        return make_tool_ok(message=f"Deleted pivot table '{name}' from sheet '{sheet.getName()}'.")


class ListPivotTables(ToolCalcPivotBase):
    """List DataPilot tables and their output locations."""

    name: str | None = "pivot_table_list"
    description: str = "List pivot tables in the spreadsheet, optionally limited to one sheet."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"sheet": {"type": "string", "description": "If set, only list pivot tables on this sheet."}}, "required": []}
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        out: list[dict[str, Any]] = []

        for sheet in _pivot_sheets(doc, kwargs.get("sheet")):
            dp_tables = _get_dp_tables(sheet)
            for pname in dp_tables.getElementNames():
                entry: dict[str, Any] = {"name": pname, "sheet": sheet.getName()}
                tbl_any = dp_tables.getByName(pname)
                dpt = query_interface(tbl_any, "com.sun.star.sheet.XDataPilotTable")
                if dpt is not None:
                    ora = dpt.getOutputRange()
                    entry["output_sheet_index"] = ora.Sheet
                    entry["output_range"] = format_range_address(ora)
                out.append(entry)

        return make_tool_ok(pivot_tables=out, count=len(out))
