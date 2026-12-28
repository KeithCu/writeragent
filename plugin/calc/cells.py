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
"""Calc cell operation tools.

Each tool is a ToolBase subclass that instantiates CalcBridge,
CellInspector, and CellManipulator per call using ``ctx.doc``.
"""

# crosshair: off
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, ClassVar
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import CalcError, Diagnostic, ToolExecutionError, WriterAgentException, format_error_payload, is_disposal, make_tool_error, make_tool_ok
from plugin.framework.i18n import _
from plugin.framework.tool import ToolBase

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.calc.address_utils import format_range, index_to_column, quote_sheet_name, split_sheet_prefix
from plugin.calc.bridge import CalcBridge, is_agent_visible_sheet
from plugin.calc.base import CALC_RANGE_LIST_NOTE, ToolCalcRangeBase
from plugin.calc.calc_utils import range_args, refuse_while_user_types
from plugin.calc.inspector import CellInspector, grid_to_cells, grid_to_rows
from plugin.calc.manipulator import (
    WRITE_REPORT_KEYS,
    CellManipulator,
    SortKey,
    SortOutcome,
    check_editable,
    count_filtered_rows,
    filtered_copy_note,
    parse_then_by,
)
from plugin.doc.compound_undo import RollbackFailedError, UndoContextLeakError, UndoStepOrRollback
from plugin.framework.color import parse_color_to_uno_int
from plugin.doc.visual_helpers import color_param

# Verbose per-cell dicts for a large range (A1:H500) exceed the chat context and the provider rejects the request (HTTP 400).
# Inspector.read_range stays uncapped for UNO tests and internal callers.
_READ_CELL_RANGE_MAX_CELLS = 80
_READ_CELL_RANGE_PREVIEW_ROWS = 10
# message states size and that the sample is a peek; hint (set in _read_one) names the next step: fill-down for row-wise formulas, =PY for a small reduction.
_READ_CELL_RANGE_TRUNCATED_MSG = (
    "Range is too large to load into chat (would overload the model context): "
    "{rows} rows × {columns} columns ({cells} cells). "
    "The sample below is a peek only — do not re-read the full range."
)
# Truncated-path distinct peek only (not a public tool). High-unique columns
# are summarized, not listed — no phone book in chat.
_DISTINCT_PEEK_MAX_COLUMNS = 8
_DISTINCT_PEEK_MAX_ROWS = 2000
_DISTINCT_PEEK_LIST_CAP = 12
_DISTINCT_PEEK_HIGH_CARDINALITY = 40

log = logging.getLogger(__name__)


def _parse_structure_start(
    structure_type: str, start_raw: Any
) -> tuple[int | str | None, str | None]:
    """Validate a structure start (row number or column letter).

    Strict: non-ASCII digits, floats, bools, cell addresses and sheet-prefixed values are rejected.

    Returns (start, error_message).
    """
    local_raw = start_raw.strip() if isinstance(start_raw, str) else start_raw

    if structure_type == "rows":
        if type(local_raw) is int:
            row_val = local_raw
        elif isinstance(local_raw, str) and local_raw.isascii() and local_raw.isdigit():
            row_val = int(local_raw)
        else:
            return None, 'start for rows must be a 1-based row number (for example 5 or "5")'
        if row_val < 1:
            return None, 'start for rows must be a 1-based row number (for example 5 or "5")'
        return row_val, None

    if isinstance(local_raw, str) and local_raw.isascii() and local_raw.isalpha():
        return local_raw.upper(), None
    return None, 'start for columns must be a column letter (for example "C")'


def opt_color(kwargs: dict[str, Any], key: str) -> tuple[int | None, str | None]:
    """Parse an optional color parameter from *kwargs* into a UNO RGB int or error message."""
    raw = kwargs.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None
    parsed = parse_color_to_uno_int(raw)
    if parsed is None:
        return None, f"Invalid {key}: '{raw}'"
    return parsed, None


def _sheet_prefix_for_clip(range_name: str, resolved: Any) -> str:
    """A prefix already on range_name wins; an unqualified name (an A1 range or a named range) takes the sheet of the resolved range.

    quote_sheet_name quotes it like every other tool address, in Calc's dot form,
    so split_sheet_prefix reads it back (apostrophes doubled).
    """
    sheet = split_sheet_prefix(range_name)[0]
    if not sheet:
        sheet = resolved.getSpreadsheet().getName()
    return quote_sheet_name(sheet) + "."


def _manipulator_context(ctx: ToolContext, range_arg: Any) -> tuple[CalcBridge, CellManipulator, list[Any]]:
    bridge = CalcBridge(ctx.doc)
    return bridge, CellManipulator(bridge), range_args(range_arg)


def _mutate_ranges(
    doc: Any,
    ranges: list[Any],
    undo_title: str,
    apply_one: Callable[[Any], str | dict[str, Any] | SortOutcome],
    done_message: str = "",
    format_result: Callable[[list[Any]], dict[str, Any]] | None = None,
    plan_one: Callable[[Any], Any] | None = None,
    *,
    bridge: CalcBridge,
    resolve_range: Callable[[CalcBridge, Any], Any] | None = None,
    check_locked: bool = True,
) -> dict[str, Any]:
    """Run apply_one on each range inside one compound undo."""
    if len(ranges) == 0:
        return make_tool_error("range is required", code="INVALID_PARAM")

    target = ranges[0]
    results: list[Any] = []
    group: UndoStepOrRollback | None = None
    try:
        # Check read-only status and sheet protection before planning or probing,
        # so no probe or earlier range touches the document when any target is locked.
        check_editable(doc)
        if check_locked:
            for r in ranges:
                target = r
                try:
                    cell_range = (
                        resolve_range(bridge, r)
                        if resolve_range is not None
                        else bridge.resolve_range_or_address(r)
                    )
                except Exception as exc:
                    if is_disposal(exc) or isinstance(exc, WriterAgentException):
                        raise
                    msg = str(exc) or getattr(exc, "Message", None) or type(exc).__name__
                    raise CalcError(msg) from exc
                check_editable(doc, cell_range=cell_range)

        # Plan every range before the undo group exists (UndoStepOrRollback enters its context in
        # __init__): a bad value shape, unknown range or occupied array target on any range is
        # refused before the first range changes, so there is nothing to undo and no Redo entry.
        steps: list[Any] = list(ranges)
        if plan_one is not None:
            steps = []
            for r in ranges:
                target = r
                steps.append(plan_one(r))
        group = UndoStepOrRollback(doc, undo_title)
        with group:
            for r, step in zip(ranges, steps):
                target = r
                res = apply_one(step)
                results.append(res)
        if format_result is not None:
            return format_result(results)
        if len(ranges) == 1:
            single = results[0]
            if isinstance(single, dict):
                return make_tool_ok(**single)
            return make_tool_ok(message=single)
        return make_tool_ok(message=done_message)
    except (RollbackFailedError, UndoContextLeakError):
        # Both guard errors already describe the document state;
        # the suffixes below would contradict them with "one Ctrl+Z undoes them".
        raise
    except Exception as exc:
        if is_disposal(exc):
            raise
        entered = group is not None and group.entered
        if group is not None and group.rolled_back:
            msg = f"Failed on range {target!r}: {exc}. Nothing was kept."
        elif results and not entered:
            msg = f"Failed on range {target!r}: {exc}. {len(results)} range(s) were already changed individually."
        elif results and group is not None and group.deferred_to_outer:
            # The earlier ranges' edits sit in an enclosing undo group that is still open.
            msg = f"Failed on range {target!r}: {exc}. {len(results)} range(s) were already changed; one Ctrl+Z undoes them."
        elif results:
            # The earlier ranges already held what was asked, so the group left no undo entry.
            # Name the failed range only: Ctrl+Z here would undo the user's own last edit.
            msg = f"Failed on range {target!r}: {exc}."
        else:
            # No range was completed, so there is nothing to say about earlier ones.
            msg = str(exc)
        # Preserve WriterAgentException code and details (such as a missing sheet's
        # available list) so execute_safe does not flatten them to a generic error.
        if isinstance(exc, WriterAgentException):
            raise ToolExecutionError(msg, code=exc.code, details=exc.details) from exc
        return make_tool_error(msg)


def _preview_if_large(bridge: CalcBridge, range_name: str) -> dict[str, Any] | None:
    """Return clip metadata when the range is too big for a full chat dump, else None."""
    try:
        cell_range = bridge.resolve_range_or_address(range_name)
        addr = cell_range.getRangeAddress()
        sc, sr = addr.StartColumn, addr.StartRow
        ec, er = addr.EndColumn, addr.EndRow
        rows, cols = er - sr + 1, ec - sc + 1
        cells = rows * cols
        if cells <= _READ_CELL_RANGE_MAX_CELLS:
            return None
        preview_rows = min(rows, _READ_CELL_RANGE_PREVIEW_ROWS)
        preview_cols = min(cols, _DISTINCT_PEEK_MAX_COLUMNS)
        local = format_range(sc, sr, sc + preview_cols - 1, sr + preview_rows - 1)

        prefix = _sheet_prefix_for_clip(range_name, cell_range)
        preview_range = f"{prefix}{local}"

        return {
            "rows": rows,
            "columns": cols,
            "cells": cells,
            "preview_range": preview_range,
            "sheet_prefix": prefix,
            "start_column": sc,
            "start_row": sr,
        }
    except Exception as e:
        if is_disposal(e) or isinstance(e, WriterAgentException):
            raise
        raise ToolExecutionError(f"Could not size range {range_name}: {e}")


def _distinct_display(val: Any) -> str | None:
    """Stable chat label for one getDataArray cell; skip blanks."""
    if val is None or val == "":
        return None
    if isinstance(val, float) and abs(val) < 1e15 and val.is_integer():
        return str(int(val))
    return str(val)


def _column_distinct_peek(data_array: Any, *, start_column: int = 0) -> list[dict[str, Any]]:
    """Cardinality-capped distincts per column from a getDataArray grid.

    Columns whose first cell is text treat that cell as a header label and scan
    subsequent rows; numeric or blank first cells are counted as data including row 0.
    """
    header_row = data_array[0]
    n_cols = min(len(header_row), _DISTINCT_PEEK_MAX_COLUMNS)
    out: list[dict[str, Any]] = []
    for col_i in range(n_cols):
        raw_header = header_row[col_i]
        if isinstance(raw_header, str) and raw_header.strip():
            label = raw_header.strip()
            scan_rows = data_array[1:]
        else:
            label = index_to_column(start_column + col_i)
            scan_rows = data_array
        # Track every distinct for the count; only the first LIST_CAP go in the payload.
        seen: dict[str, None] = {}
        for row in scan_rows:
            key = _distinct_display(row[col_i])
            if key is None or key in seen:
                continue
            seen[key] = None
            if len(seen) > _DISTINCT_PEEK_HIGH_CARDINALITY:
                break
        entry: dict[str, Any] = {"column": label}
        if len(seen) > _DISTINCT_PEEK_HIGH_CARDINALITY:
            entry["unique_count"] = f"{_DISTINCT_PEEK_HIGH_CARDINALITY}+"
        else:
            entry["unique_count"] = len(seen)
        if len(seen) > _DISTINCT_PEEK_LIST_CAP:
            entry["skipped"] = "high cardinality"
        else:
            entry["values"] = list(seen)
        out.append(entry)
    return out


def _try_column_distinct_peek(bridge: CalcBridge, range_name: str, preview: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Scan a clipped window of the oversized range via getDataArray. Fail-soft."""
    try:
        start_col = preview["start_column"]
        start_row = preview["start_row"]
        cols = preview["columns"]
        rows = preview["rows"]
        end_col = start_col + min(cols, _DISTINCT_PEEK_MAX_COLUMNS) - 1
        end_row = start_row + min(rows, _DISTINCT_PEEK_MAX_ROWS) - 1
        local = format_range(start_col, start_row, end_col, end_row)
        clipped = f"{preview['sheet_prefix']}{local}"
        cell_range = bridge.resolve_range_or_address(clipped)
        peek = _column_distinct_peek(cell_range.getDataArray(), start_column=start_col)
        if not peek:
            return None
        if rows > _DISTINCT_PEEK_MAX_ROWS:
            for entry in peek:
                entry["scanned_rows"] = _DISTINCT_PEEK_MAX_ROWS
        return peek
    except Exception as e:
        if is_disposal(e):
            raise
        log.exception("Could not compute column distinct peek for %s", range_name)
        return None


class ReadCellRange(ToolBase):
    """Read values from one or more cell ranges."""

    name: str | None = "read_range"
    description: str = (
        "Reads values from the specified cell range(s). Inspection only — keep ranges small "
        "(headers or a few dozen cells). A large dump overloads chat context; oversized reads "
        "return a peek plus size only. Row-wise transforms use write_range (fill-down); "
        "reductions that spill a small result use =PY into one empty cell outside its data range. "
        "Default `format=rows` returns a 2D `rows` array of cell values (ISO 8601 dates/times, "
        "`PTnHnMnS` durations, formula errors as display strings) plus sparse `formulas` "
        "(including `{=...}` array formulas) and `types` maps only where needed. Use `format=cells` for one object per cell "
        "(address, value, formula, type, format_category, format_code). "
        "Text cells that write_range would parse as a formula, ISO date/time/duration, "
        "or leading apostrophe are returned with a leading apostrophe. "
        "`result` has one entry per requested range, in order, even for one range: `{status, range, result: [payload]}`, where payload is the `rows` object or the `cells` grid; an oversized range's entry adds `truncated`, `message`, `hint`, `preview_range`, `row_count`, `column_count`, `cell_count` and optional `column_distincts`."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {
                "type": "array",
                "items": {"type": "string"},
                "description": f"Cell range(s) to read. {CALC_RANGE_LIST_NOTE}",
            },
            "format": {
                "type": "string",
                "enum": ["rows", "cells"],
                "default": "rows",
                "description": (
                    "rows: 2D values, formulas and date/time types only where present. "
                    "cells: one object per cell with address, value, formula, type, "
                    "format_category, and format_code."
                ),
            },
        },
        "required": ["range"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    tier: str = "core"
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        wire_format: str = kwargs.get("format", "rows")

        bridge = CalcBridge(ctx.doc)
        inspector = CellInspector(bridge)
        rn = range_args(kwargs["range"])

        if len(rn) == 0:
            return self._tool_error("range is required", code="INVALID_PARAM")
        results = [self._read_one(bridge, inspector, r, wire_format) for r in rn]
        failed = [item["range"] for item in results if item.get("status") != "ok"]
        if failed:
            # One range answers with that range's own code, message and details, so a missing sheet
            # still reaches the agent as UNO_OBJECT_ERROR with the sheet names.
            if len(rn) == 1:
                return results[0]
            return {
                "status": "error",
                "message": f"Failed to read {len(failed)} of {len(rn)} ranges: {failed!r}",
                "result": results,
            }
        return make_tool_ok(result=results)

    def _wire_result(
        self,
        grid: list[list[dict[str, Any]]],
        wire_format: str,
        range_name: str,
    ) -> list[Any]:
        if wire_format == "cells":
            return [grid_to_cells(grid)]
        return [grid_to_rows(grid, range_name=range_name)]

    def _read_one(self, bridge: CalcBridge, inspector: Any, range_name: str, wire_format: str) -> dict[str, Any]:
        """Read one range; preview-only when the full grid would swamp chat context."""
        try:
            preview = _preview_if_large(bridge, range_name)
            if preview is None:
                grid = inspector.read_range(range_name, include_format_info=True)
                return make_tool_ok(result=self._wire_result(grid, wire_format, range_name), range=range_name)
            grid = inspector.read_range(preview["preview_range"], include_format_info=True)
            # Size metadata uses row_count/column_count/cell_count so it cannot collide with result[0]["rows"] (2D values).
            payload = make_tool_ok(
                truncated=True,
                message=_READ_CELL_RANGE_TRUNCATED_MSG.format(rows=preview["rows"], columns=preview["columns"], cells=preview["cells"]),
                range=range_name,
                preview_range=preview["preview_range"],
                row_count=preview["rows"],
                column_count=preview["columns"],
                cell_count=preview["cells"],
                result=self._wire_result(grid, wire_format, range_name),
            )
            distincts = _try_column_distinct_peek(bridge, range_name, preview)
            if distincts:
                payload["column_distincts"] = distincts
            payload["hint"] = (
                "Peek only (%s). Row-wise formulas: write_range on a 1-column or 1-row range. "
                "A small reduction: =PY in one empty cell outside its data range."
                % preview["preview_range"]
            )
            return payload
        except Exception as exc:
            if is_disposal(exc):
                raise
            if isinstance(exc, WriterAgentException):
                # Keep the per-range key alongside the bridge's error code and details.
                return {**format_error_payload(exc), "range": range_name}
            log.exception("Failed to read range %s", range_name)
            return {"status": "error", "range": range_name, "message": str(exc) or type(exc).__name__}


class WriteCellRange(ToolBase):
    """Write formulas or values to a cell range."""

    name: str | None = "write_range"
    description: str = (
        "Writes formulas or values to a cell range(s) efficiently. "
        "Prefer plain values/ISO "
        "dates for static cells; use an '=' formula only when the cell must stay live (e.g. TODAY(), "
        "computed duration). Dates and times: use ISO 8601 only — YYYY-MM-DD, HH:MM[:SS], or "
        "YYYY-MM-DDTHH:MM[:SS]. These become real Calc date/time values. Elapsed/stopwatch values: "
        "use PTnHnMnS (e.g. PT30H, PT1H30M); these become duration serials with elapsed formatting. "
        "Do not include a timezone offset or Z, and do not use locale forms like 08/05/2026; those "
        "are stored as text. Prefix with an apostrophe ('2026-08-08) to force text. "
        "Cells that already hold what you send, written as read_range shows it (including apostrophe-prefixed text), "
        "are left untouched, keeping comments, links, and rich formatting. "
        "For a formula cell send its formula from `formulas`; sending its shown value replaces the formula. "
        'Reductions that spill a small result: write =PY("result = …"; data range) into one empty cell '
        "outside the data range, even where its cells are blank (e.g. F1 for A1:D200, or a new sheet). "
        "That cell spills the 2D result "
        "(values are in the neighbors). A small peek of the origin or headers is enough — do not "
        "dump the input or full spill into chat. If the user wants the result in place or in a cell "
        "inside the data range, still put it beside the range or on a new sheet and say where. "
        'Tables (headers, mixed types): =PY("result = data.to_pandas().drop_duplicates()"; A1:D200). '
        "Use data.to_pandas() rather than pd.DataFrame(data) so row 0 becomes the column names. "
        "To copy a block onto another sheet or place, pass source. "
        "Relative formula refs adjust for the dest offset; $ stay."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {
                "type": "array",
                "items": {"type": "string"},
                "description": f"Target range(s). {CALC_RANGE_LIST_NOTE} With source, this is the paste top-left (source extent is copied).",
            },
            # The fill-down mechanics (shifted refs, $ absolute, an array of copied formulas keeping the
            # first row's refs) live only here; read_range's description and hint just point here.
            # string|array|null on chat + MCP: normalize_schema_for_strict_providers
            # keeps real unions (same pattern as apply_content content).
            "values": {
                "type": ["string", "array", "null"],
                "items": {
                    "type": ["array", "string", "number", "boolean", "null"],
                    "items": {"type": ["string", "number", "boolean", "null"]},
                },
                "description": (
                    "Required unless source is set (do not pass both). "
                    "Single string: fills the entire range with that value or formula "
                    "(use '=' prefix for formulas). One ordinary formula into a "
                    "multi-cell column or row is fill-down/across — relative A1 refs "
                    "adjust per cell ($ stays absolute). Prefer that for a related "
                    "rate or tax column. Example on C2:C4: values \"=B2*0.1\" writes "
                    "=B2*0.1, =B3*0.1, =B4*0.1; an array repeating \"=B2*0.1\" on every row "
                    "writes =B2*0.1 in all three cells. Formulas use Calc syntax only "
                    "(=SUM(A1;B1), Sheet1.A1, {1;2|3;4}). 2-D array: one inner array per row; "
                    "must match the range, or pass only the top-left cell. Cells are string, number, boolean, or null "
                    '(e.g. [["a", 1], ["b", null]] for A1:B2). A JSON string of a flat or 2-D array is still '
                    "accepted. Empty string or empty array clears. "
                    "A top-level FILTER/SORT/UNIQUE (or SEQUENCE and other "
                    "array functions) is entered as an array formula over its "
                    "result; occupied cells besides the origin are refused. "
                    "=PY() is still the spill path for Python reductions."
                ),
            },
            "array": {"type": "boolean", "description": ("Optional. true forces an array formula even for LET/XLOOKUP; false forces a scalar formula (setFormula / fill-down).")},
            "source": {"type": "string", "description": ("Optional source block to copy (A1 or Sheet.A1). When set, dest range is the paste top-left (or a matching range whose start is used); copied size is the source extent minus rows hidden by a filter; to copy them, clear the filter first via delegate_to_subagent domain='sheets' (sheet_clear_filter). Do not pass values.")},
        },
        "required": ["range"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    tier: str = "core"
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge, manipulator, rn = _manipulator_context(ctx, kwargs["range"])
        source = (kwargs.get("source") or "").strip() or None

        # source XOR values: a paste-copy must not also write/clear a values payload.
        # Explicit values, including "", conflict; a missing key and None do not.
        if source:
            if kwargs.get("values") is not None:
                return self._tool_error(
                    "Do not pass values when source is set. To copy a block, pass source and dest range only.",
                    code="INVALID_PARAM",
                )

            source_shape: list[tuple[int, int]] = []

            def _paste_target(br: CalcBridge, dest: Any) -> Any:
                # LibreOffice pastes only the rows a filter leaves visible
                # (ScDocFunc::MoveBlock, sc/source/ui/docshell/docfunc.cxx).
                if not source_shape:
                    source_obj = br.resolve_range_or_address(source)
                    source_ra = source_obj.getRangeAddress()
                    rows = int(source_ra.EndRow) - int(source_ra.StartRow) + 1
                    cols = int(source_ra.EndColumn) - int(source_ra.StartColumn) + 1
                    filtered = count_filtered_rows(source_obj, source_ra)
                    # ScDocument::GetClipArea (sc/source/core/data/document.cxx)
                    # counts at least one row when every source row is filtered.
                    source_shape.append((max(1, rows - filtered), cols))
                rows, cols = source_shape[0]
                dest_obj = br.resolve_range_or_address(dest)
                dest_ra = dest_obj.getRangeAddress()
                dest_sheet = dest_obj.getSpreadsheet()
                return dest_sheet.getCellRangeByPosition(
                    int(dest_ra.StartColumn),
                    int(dest_ra.StartRow),
                    int(dest_ra.StartColumn) + cols - 1,
                    int(dest_ra.StartRow) + rows - 1,
                )

            def _plan_copy(dest: Any) -> Any:
                # LibreOffice replaces an array the destination completely covers.
                paste = _paste_target(bridge, dest)
                addr = paste.getRangeAddress()
                manipulator.raise_if_intersects_array(
                    paste.getSpreadsheet(),
                    int(addr.StartColumn),
                    int(addr.StartRow),
                    int(addr.EndColumn),
                    int(addr.EndRow),
                    allow_contained=True,
                )
                return dest

            def _format_copy(results: list[Any]) -> dict[str, Any]:
                last = results[-1]
                filtered = last.get("rows_filtered_out", 0)
                rows_copied = last["rows_copied"]
                msg = last["message"]
                if len(rn) > 1:
                    msg = f"Copied {rows_copied}×{last['cols_copied']} from {source} onto {len(rn)} ranges."
                    if filtered:
                        msg += filtered_copy_note(filtered, cleared_first_row=rows_copied == 0)
                extra: dict[str, Any] = {"rows_filtered_out": filtered} if filtered else {}
                warnings: list[Any] = []
                for res in results:
                    for warn in res.get("warnings", []):
                        if warn not in warnings:
                            warnings.append(warn)
                if warnings:
                    extra["warnings"] = warnings
                return make_tool_ok(
                    message=msg,
                    rows_copied=rows_copied,
                    cols_copied=last["cols_copied"],
                    **extra,
                )

            return _mutate_ranges(
                ctx.doc,
                rn,
                _("WriterAgent: Copy range"),
                lambda dest: manipulator.copy_formula_range(source, dest),
                format_result=_format_copy,
                plan_one=_plan_copy,
                bridge=bridge,
                resolve_range=_paste_target,
            )

        fov = kwargs.get("values")
        # values is required when source is omitted (schema keeps it optional so
        # source-only calls pass validate). Missing must not fall through as clear.
        if fov is None:
            return self._tool_error("values is required when source is omitted", code="INVALID_PARAM")

        array_flag: bool | None = kwargs.get("array")

        # The first array formula's measured size is reused for the other ranges: the same
        # formula gives the same result size, and each measure is a UNO probe.
        measured: list[tuple[int, int]] = []

        def _plan(r: Any) -> Any:
            plan = manipulator.plan_write(
                r,
                fov,
                array=array_flag,
                check_cell_types=True,
                premeasured_array_size=measured[0] if measured else None,
            )
            if plan.array_size is not None and not measured:
                measured.append(plan.array_size)
            # A 2D grid or array formula starting at one unlocked cell can extend into locked neighbors.
            expanded_end: tuple[int, int] | None = None
            if plan.expanded:
                expanded_end = plan.end
            elif plan.kind == "array" and plan.array_size is not None and plan.start == plan.end:
                rows, cols = plan.array_size
                expanded_end = (plan.start[0] + cols - 1, plan.start[1] + rows - 1)
            if expanded_end is not None:
                sc, sr = plan.start
                ec, er = expanded_end
                check_editable(ctx.doc, cell_range=plan.sheet.getCellRangeByPosition(sc, sr, ec, er))
            return plan

        def _format_write(results: list[Any]) -> dict[str, Any]:
            # Merge per-range write reports so multi-range writes do not
            # drop error_cells, numeric-text, apostrophe, or warning details.
            # Deduplicate exact-matching warnings so identical advice across
            # ranges collapses while different advice or counts survive.
            merged: dict[str, list[Any]] = {}
            for res in results:
                for key in WRITE_REPORT_KEYS:
                    if key not in res:
                        continue
                    items = res.pop(key)
                    dest = merged.setdefault(key, [])
                    if key == "warnings":
                        for warn in items:
                            if warn not in dest:
                                dest.append(warn)
                    else:
                        dest.extend(items)
            message = f"Wrote to {len(rn)} ranges"
            if any("array_range" in res for res in results):
                ranges_payload = [{"range": r, **res} for r, res in zip(rn, results)]
                return make_tool_ok(message=message, ranges=ranges_payload, **merged)
            return make_tool_ok(message=message, **merged)

        return _mutate_ranges(
            ctx.doc,
            rn,
            _("WriterAgent: Write formulas"),
            manipulator.commit_write,
            format_result=_format_write if len(rn) > 1 else None,
            plan_one=_plan,
            bridge=bridge,
        )


class InsertCellHtml(ToolBase):
    """Insert HTML as rich text into a single cell (active sheet)."""

    name: str | None = "insert_html"
    description: str = (
        "Parses HTML with the same filter as Writer and pastes rich text into one cell "
        "(e.g. <b>, <i>, <a href>, line breaks). A sheet prefix (Sheet2.A1, 'Data Sheet'.B2) "
        "selects that sheet; otherwise the active sheet. Does not support images or embedded objects. "
        "Replaces the cell's existing content (text, number or formula); replaced_text in the result shows what was there. "
        "Use set_style (border_color, border_mode) for borders."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "cell": {
                "type": "string",
                "description": 'Single cell (e.g. "A1" or "Sheet2.A1").',
            },
            "html": {"type": "string", "description": "HTML fragment or small document (UTF-8)."},
        },
        "required": ["cell", "html"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        # Lazy: rich_html imports plugin.writer.html_import, which loads the Writer import and chat stack (about 180 modules); only this tool needs it.
        from plugin.calc.rich_html import insert_cell_html_rich

        addr = kwargs["cell"].strip()
        html = kwargs["html"]
        if not addr:
            return self._tool_error("cell is required", code="INVALID_PARAM")
        # Check the address here so a bad one answers INVALID_PARAM; insert_cell_html_rich resolves it through the bridge.
        try:
            CalcBridge(ctx.doc).get_cell_by_address(addr)
        except ValueError as e:
            return self._tool_error(f"Invalid cell address: {e}", code="INVALID_PARAM")

        # insert_cell_html_rich selects the target cell, which ends a cell entry
        # the user is typing. Scripts and image reading also call that helper, so
        # the refusal lives on this tool only.
        refuse_while_user_types(ctx.ctx, ctx.doc)
        replaced = insert_cell_html_rich(ctx.doc, ctx.ctx, addr, html)
        fields: dict[str, Any] = {"message": f"Inserted rich HTML into cell {addr.upper()}."}
        if replaced:
            fields["replaced_text"] = replaced[:200] + "…" if len(replaced) > 200 else replaced
        return make_tool_ok(**fields)


class SetCellStyle(ToolBase):
    """Apply style and formatting to cells or ranges."""

    name: str | None = "set_style"
    description: str = "Applies style and formatting to whole cell(s) or range(s). For mixed formatting inside one cell (e.g. one bold word), use insert_html."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {"type": "array", "items": {"type": "string"}, "description": f"Target cell(s) or range(s). {CALC_RANGE_LIST_NOTE}"},
            "bold": {"type": "boolean", "description": "Bold font"},
            "italic": {"type": "boolean", "description": "Italic font"},
            "font_size": {"type": "number", "description": "Font size (points)"},
            "bg_color": color_param("Background color (hex: #FF0000 or name: yellow)"),
            "font_color": color_param("Font color (hex: #000000 or name: red)"),
            "h_align": {"type": "string", "enum": ["left", "center", "right", "justify"], "description": "Horizontal alignment"},
            "v_align": {"type": "string", "enum": ["top", "center", "bottom"], "description": "Vertical alignment"},
            "wrap_text": {"type": "boolean", "description": "Wrap text"},
            "border_color": color_param("Border line color (hex or name)."),
            "border_mode": {
                "type": "string",
                "enum": ["all", "outline", "inner", "none"],
                "description": "all = every cell boxed; outline = frame around each range only; inner = only lines between cells; none = remove all borders. Replaces the range's existing borders. With only border_color, the mode is all; with only border_mode, lines are black.",
            },
            "number_format": {
                "type": "string",
                "description": 'Preset "currency" (the document currency), "percent", or "general" (clear), or an Excel-style en-US format code such as "#,##0.00", "0.0%" or "YYYY-MM-DD" (converted to the document locale). Date/time writes already get a format; set one only when the user asks for a different look.',
            },
            "column_width_mm": {"type": "number", "description": "Width of every column the range touches, in millimetres (> 0)."},
            "row_height_mm": {"type": "number", "description": "Height of every row the range touches, in millimetres (> 0)."},
            "autofit": {
                "type": "string",
                "enum": ["columns", "rows", "both"],
                "description": "Fit whole-column widths and/or row heights to content. Cannot be combined with column_width_mm (columns) or row_height_mm (rows).",
            },
        },
        "required": ["range"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge, manipulator, rn = _manipulator_context(ctx, kwargs["range"])

        style_kwargs: dict[str, Any] = {}
        for key in ("bg_color", "font_color", "border_color"):
            color_val, err = opt_color(kwargs, key)
            if err:
                return self._tool_error(err, code="INVALID_PARAM")
            style_kwargs[key] = color_val

        border_mode = kwargs.get("border_mode")
        if border_mode == "none" and style_kwargs["border_color"] is not None:
            return self._tool_error("border_color has no effect with border_mode='none'.", code="INVALID_PARAM")
        if border_mode is None and style_kwargs["border_color"] is not None:
            border_mode = "all"
        style_kwargs["border_mode"] = border_mode

        for param_name, target_key in (("column_width_mm", "column_width"), ("row_height_mm", "row_height")):
            raw_mm = kwargs.get(param_name)
            if raw_mm is not None:
                mm = float(raw_mm)
                if mm <= 0:
                    return self._tool_error(f"{param_name} must be greater than 0.", code="INVALID_PARAM")
                style_kwargs[target_key] = round(mm * 100)
            else:
                style_kwargs[target_key] = None

        autofit = kwargs.get("autofit")
        if autofit in ("columns", "both") and style_kwargs["column_width"] is not None:
            return self._tool_error("autofit cannot be combined with column_width_mm.", code="INVALID_PARAM")
        if autofit in ("rows", "both") and style_kwargs["row_height"] is not None:
            return self._tool_error("autofit cannot be combined with row_height_mm.", code="INVALID_PARAM")
        style_kwargs["autofit"] = autofit

        for key in ("bold", "italic", "wrap_text", "h_align", "v_align"):
            style_kwargs[key] = kwargs.get(key)

        font_size = kwargs.get("font_size")
        style_kwargs["font_size"] = None if font_size is None else float(font_size)

        raw_fmt = kwargs.get("number_format")
        style_kwargs["number_format_key"] = manipulator.number_format_key(raw_fmt) if raw_fmt and raw_fmt.strip() else None

        # Reject style calls where every property is None—empty mutations create useless undo steps.
        if all(v is None for v in style_kwargs.values()):
            return self._tool_error("No style properties were provided.", code="INVALID_PARAM")

        # ScDocFunc::SetWidthOrHeight (sc/source/ui/docshell/docfunc.cxx:3731) checks only
        # read-only, so width/height/autofit-only calls stay allowed on locked cells.
        size_only = all(
            v is None
            for k, v in style_kwargs.items()
            if k not in ("column_width", "row_height", "autofit")
        )

        def _apply_style(r: Any) -> str:
            manipulator.set_cell_style(r, **style_kwargs)
            return f"Style applied to {r}"

        return _mutate_ranges(
            ctx.doc,
            rn,
            _("WriterAgent: Set style"),
            _apply_style,
            f"Style applied to {len(rn)} ranges",
            bridge=bridge,
            check_locked=not size_only,
        )


class MergeCells(ToolBase):
    """Merge a cell range."""

    name: str | None = "merge_cells"
    description: str = (
        "Merges the specified cell range(s). Typically used for main headers. "
        "The merged area shows the top-left cell's content; other cells keep their content "
        "(hidden, still counted by formulas) and are listed in hidden_cells. "
        "Write text with write_range (before or after merging) into the top-left cell, "
        "and style with set_style. Refuses ranges overlapping an existing merge."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {"type": "array", "items": {"type": "string"}, "description": f"Range(s) to merge. {CALC_RANGE_LIST_NOTE}"},
            "center": {"type": "boolean", "default": True, "description": "Center content"},
            "unmerge": {"type": "boolean", "default": False, "description": "Split merged cells instead of merging"},
        },
        "required": ["range"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge, manipulator, rn = _manipulator_context(ctx, kwargs["range"])
        center: bool = kwargs.get("center", True)
        unmerge: bool = kwargs.get("unmerge", False)

        def _apply_merge(r: Any) -> dict[str, Any]:
            outcome = manipulator.merge_cells(r, center=center, unmerge=unmerge)
            if unmerge:
                res_unmerge: dict[str, Any] = {"message": f"Unmerged cells {r}"}
                if outcome.warnings:
                    res_unmerge["warnings"] = list(outcome.warnings)
                return res_unmerge
            if not outcome.merged:
                raise CalcError(
                    f"Calc did not merge {r}: it overlaps an existing merged area. "
                    "Unmerge the existing area first (merge_cells unmerge=true) or choose a range that does not overlap it.",
                    code="INVALID_PARAM",
                )
            res: dict[str, Any] = {"message": f"Merged cells {r}"}
            if outcome.hidden_count:
                res["hidden_count"] = outcome.hidden_count
                res["hidden_cells"] = outcome.hidden_cells
            if outcome.warnings:
                res["warnings"] = list(outcome.warnings)
            return res

        def _format_merge(results: list[dict[str, Any]]) -> dict[str, Any]:
            msg = (
                results[0]["message"]
                if len(results) == 1
                else f"{'Unmerged' if unmerge else 'Merged'} cells in {len(results)} ranges"
            )
            hidden_count = sum(r.get("hidden_count", 0) for r in results)
            hidden_cells: list[str] = []
            fields: dict[str, Any] = {"message": msg}
            warnings: list[Diagnostic] = []
            for r in results:
                hidden_cells.extend(r.get("hidden_cells", ()))
                for warn in r.get("warnings", ()):
                    if warn not in warnings:
                        warnings.append(warn)
            if hidden_count:
                fields["hidden_count"] = hidden_count
                fields["hidden_cells"] = hidden_cells
                warnings.append(
                    Diagnostic(
                        code="MERGE_HIDES_CONTENT",
                        message=(
                            f"{hidden_count} cell(s) besides the top-left still hold content "
                            "(see hidden_cells). The merge hides it but keeps it, and "
                            'formulas still read it. Clear those cells with write_range (values "") '
                            "if it should be gone, or write it into the top-left cell."
                        ),
                    )
                )
            return make_tool_ok(warnings=warnings, **fields)

        return _mutate_ranges(
            ctx.doc,
            rn,
            _("WriterAgent: Merge cells"),
            _apply_merge,
            format_result=_format_merge,
            bridge=bridge,
        )


class SortRange(ToolCalcRangeBase):
    """Sort a range by a key column, with optional tie-break columns."""

    name: str | None = "sort_range"
    # Action-time key/direction and "use this tool, don't rewrite the
    # block" live here. Do not restack another SORT Don't/Do into
    # CALC_CORE (flash merges adjacent identical shapes).
    description: str = (
        "Stable sort of the specified range(s) by one key column, with optional tie-break columns in then_by. "
        "Do call sort_range to reorder rows (not rewrite the block with "
        "write_range) because hand-written order often leaves labels mid-table. "
        "Pick sort_column for the metric to order by (0-based within the range); "
        "set ascending=false when largest values should come first. "
        "For ties use then_by in the same call instead of a second sort, e.g. Revenue descending then Product A–Z: "
        'sort_column=1, ascending=false, then_by=[{"column": 0, "ascending": true}]. '
        "Do pass has_header=true when row 1 is labels because otherwise labels "
        "sort as values. "
        "The result says 'no rows moved' when the key columns were already in that order."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {"type": "array", "items": {"type": "string"}, "description": f"Range(s) to sort. Leave total rows out. {CALC_RANGE_LIST_NOTE}"},
            "sort_column": {"type": "integer", "default": 0, "description": ("0-based index of the key column inside the range (0 = leftmost). Use the numeric/metric column, not the label column, when sorting by amount.")},
            "ascending": {"type": "boolean", "default": True, "description": ("true = smallest first; false = largest/highest first.")},
            "then_by": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"column": {"type": "integer"}, "ascending": {"type": "boolean"}},
                    "required": ["column", "ascending"],
                },
                "description": (
                    "Optional tie-break keys, applied in order when the keys before them are equal "
                    "(sort_column/ascending is always the first key). Each item: "
                    '{"column": 0-based index inside the range, "ascending": true|false}. '
                    "Omit for a one-key sort."
                ),
            },
            "has_header": {"type": "boolean", "description": ("true when row 1 is labels; false only for a headerless block.")},
        },
        "required": ["range", "has_header"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge, manipulator, rn = _manipulator_context(ctx, kwargs["range"])

        sort_column: int = kwargs["sort_column"]
        ascending: bool = kwargs["ascending"]

        then_by = parse_then_by(kwargs.get("then_by", []))
        if then_by is None:
            return self._tool_error('then_by must be a list of {"column": <integer >= 0>, "ascending": true|false} objects', code="INVALID_PARAM")
        keys: list[SortKey] = [(sort_column, ascending), *then_by]

        has_header: bool = kwargs["has_header"]

        def _sort_target(br: CalcBridge, r: Any) -> Any:
            cell_range = br.resolve_range_or_address(r)
            if not has_header:
                return cell_range
            # ScDBDocFunc::Sort (sc/source/ui/docshell/dbdocfun.cxx, tdf#119804)
            # excludes the header row from its editability check.
            addr = cell_range.getRangeAddress()
            sr, er = int(addr.StartRow), int(addr.EndRow)
            if er > sr:
                return cell_range.getSpreadsheet().getCellRangeByPosition(
                    int(addr.StartColumn), sr + 1, int(addr.EndColumn), er
                )
            return cell_range

        def _format_sort(results: list[Any]) -> dict[str, Any]:
            messages: list[str] = []
            warnings: list[Diagnostic] = []
            for item in results:
                messages.append(item.message)
                warnings.extend(item.warnings)
            return make_tool_ok(message=" ".join(messages), warnings=warnings)

        return _mutate_ranges(
            ctx.doc,
            rn,
            _("WriterAgent: Sort range"),
            lambda plan: manipulator.range_sort(plan, has_header=has_header),
            format_result=_format_sort,
            plan_one=lambda r: manipulator.plan_sort(r, keys),
            bridge=bridge,
            resolve_range=_sort_target,
        )


_STRUCTURE_START_DESCRIPTION = 'For rows: 1-based row number (e.g. 5); for columns: column letter (e.g. "C").'
_STRUCTURE_COUNT_DEFAULT = 1


class _StructureTool(ToolBase):
    """Base for row/column insert and delete tools.

    Both tools share argument parsing and the error rule; ``insert`` picks the manipulator verb.
    """

    insert: ClassVar[bool]
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        structure_type: str = kwargs["structure_type"]
        # The schema makes count an integer; it does not read a minimum, so 0 and negatives stop here.
        count: int = kwargs.get("count", _STRUCTURE_COUNT_DEFAULT)
        if count < 1:
            return self._tool_error(f"count must be an integer >= 1, got {count}", code="INVALID_PARAM")

        start, start_err = _parse_structure_start(structure_type, kwargs["start"])
        if start_err:
            return self._tool_error(start_err, code="INVALID_PARAM")

        sheet_name: str | None = kwargs.get("sheet")
        if sheet_name and not is_agent_visible_sheet(sheet_name):
            return self._tool_error(f"Cannot modify internal sheet '{sheet_name}'.", code="INVALID_PARAM")

        bridge = CalcBridge(ctx.doc)
        manipulator = CellManipulator(bridge)
        sheet = bridge.get_sheet(sheet_name) if sheet_name else None
        # Sheet-level row/column permissions (ScTable::IsEditActionAllowed) are checked
        # by Calc during the mutation; refuse only read-only workbooks up front.
        check_editable(ctx.doc)
        assert start is not None
        if self.insert:
            result = manipulator.insert_structure(structure_type, start, count=count, sheet=sheet)
        else:
            confirm = kwargs.get("confirm", False) is True
            result = manipulator.delete_structure(structure_type, start, count=count, sheet=sheet, confirm=confirm)
        return make_tool_ok(**result)


class DeleteStructure(_StructureTool):
    """Delete rows or columns."""

    insert: ClassVar[bool] = False
    name: str | None = "delete_structure"
    description: str = (
        "Deletes rows or columns. Use for structural changes; prefer ranges for data operations. "
        "Refused (nothing deleted) when formulas or named ranges would turn into #REF! unless confirm=true."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "structure_type": {"type": "string", "enum": ["rows", "columns"], "description": "Type of structure to delete."},
            "start": {"type": ["integer", "string"], "description": _STRUCTURE_START_DESCRIPTION},
            "count": {"type": "integer", "default": _STRUCTURE_COUNT_DEFAULT, "description": "Number to delete."},
            "confirm": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Set true to delete even when formulas or named ranges would turn into #REF!. "
                    "When false, such a delete is refused and nothing changes."
                ),
            },
            "sheet": {"type": "string", "description": "Sheet name (active sheet if omitted)."},
        },
        "required": ["structure_type", "start"],
    }


class InsertStructure(_StructureTool):
    """Insert rows or columns."""

    insert: ClassVar[bool] = True
    name: str | None = "insert_structure"
    description: str = "Inserts empty rows or columns. Use for structural changes; prefer ranges for data operations."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "structure_type": {"type": "string", "enum": ["rows", "columns"], "description": "Type of structure to insert."},
            "start": {"type": ["integer", "string"], "description": _STRUCTURE_START_DESCRIPTION},
            "count": {"type": "integer", "default": _STRUCTURE_COUNT_DEFAULT, "description": "Number to insert."},
            "sheet": {"type": "string", "description": "Sheet name (active sheet if omitted)."},
        },
        "required": ["structure_type", "start"],
    }
