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
"""Cell inspector — reads detailed information from LibreOffice Calc cells."""

import logging
from typing import TYPE_CHECKING, Any, TypeAlias

from plugin.calc.address_utils import format_address, index_to_column
from plugin.calc.datetime_wire import (
    iso8601_from_serial,
    iso_duration_from_serial,
    is_elapsed_format_string,
    match_iso_duration,
    match_iso_temporal,
)
from plugin.calc.calc_utils import (
    CELL_FLAG_DATETIME,
    CELL_FLAG_FORMULA,
    FORMULA,
    NumberFormatCategories,
    classify_array_cell,
)
from plugin.framework.errors import CalcError, is_disposal
from plugin.scripting.config_limits import configured_python_max_data_cells

if TYPE_CHECKING:
    from plugin.calc.bridge import CalcBridge

log = logging.getLogger(__name__)

TemporalRows: TypeAlias = dict[int, dict[int, tuple[str, str | None]]]


def _formula_cells(cell_range: Any, formula_array: Any) -> set[tuple[int, int]]:
    """Sheet coordinates of formula cells in *cell_range*.

    Only the cell type distinguishes a formula from text typed as ``=abc`` or an
    array formula ``{=...}`` (``cellsuno.cxx`` ``ScCellRangesBase::queryContentCells``
    ``CELLTYPE_FORMULA``). Plain value ranges with no ``=`` or ``{=`` entry skip
    the UNO query and stay at two array reads.
    """
    if not any(
        isinstance(entry, str) and entry.startswith(("=", "{="))
        for row in formula_array
        for entry in row
    ):
        return set()
    coords: set[tuple[int, int]] = set()
    for addr in cell_range.queryContentCells(CELL_FLAG_FORMULA).getRangeAddresses():
        for r in range(addr.StartRow, addr.EndRow + 1):
            for c in range(addr.StartColumn, addr.EndColumn + 1):
                coords.add((c, r))
    return coords


class CellInspector:
    """Examines cell contents and properties."""

    bridge: "CalcBridge"

    def __init__(self, bridge: "CalcBridge") -> None:
        self.bridge = bridge

    # ── Internal helpers ───────────────────────────────────────────────

    @staticmethod
    def _format_meta(format_key: Any, categories: NumberFormatCategories) -> tuple[str | None, str | None]:
        """Resolve one number-format key to (category, FormatString) through the caller's
        NumberFormatCategories; one instance per read shares the lookups across groups.

        Elapsed formats report Type TIME but use bracketed units (``[HH]``, …).
        Those enrich as ``duration`` (``PT30H``) so values >= 1.0 are not truncated.
        ``format_code`` is observability only (see docs/calc/date-time-handling.md) — not a re-apply path.
        """
        try:
            key = int(format_key)
        except (TypeError, ValueError):
            return None, None
        category, format_code = categories.lookup(key)
        # DURATION bit never appears on elapsed formats; FormatString is the signal.
        if category == "time" and is_elapsed_format_string(format_code):
            category = "duration"
        return category, format_code

    @staticmethod
    def _temporal_fields(
        value: Any, category: str, format_code: str | None, null_date: Any
    ) -> dict[str, Any] | None:
        """ISO wire fields for one serial, or None when the value is out of contract."""
        # Negative duration serials are out of the wire contract, so one such cell must not fail the read.
        try:
            iso = (
                iso_duration_from_serial(float(value))
                if category == "duration"
                else iso8601_from_serial(float(value), category, null_date)
            )
        except (TypeError, ValueError, AttributeError):
            log.debug("Temporal enrichment skipped for serial %r", value)
            return None
        fields: dict[str, Any] = {"value": iso, "type": category, "format_category": category}
        if format_code:
            fields["format_code"] = format_code
        return fields

    def _enrich_cell_format(self, info: dict[str, Any], cell: Any) -> None:
        """Rewrite LLM-facing date/time/duration cells to ISO in ``value``.

        Only used when ``include_format_info=True`` (tool path). Internal
        callers that need raw Calc serials must keep ``include_format_info=False``.
        """
        value = info.get("value")
        if not isinstance(value, (int, float)):
            return
        doc = self.bridge.doc
        formats = doc.getNumberFormats()
        category, format_code = self._format_meta(cell.getPropertyValue("NumberFormat"), NumberFormatCategories(formats))
        if category is None:
            return
        null_date = doc.getNumberFormatSettings().getPropertyValue("NullDate")
        fields = self._temporal_fields(value, category, format_code, null_date)
        if fields:
            info.update(fields)

    def _range_format_rows(self, cell_range: Any, formula_array: Any) -> tuple[TemporalRows, object | None]:
        """Return date/time format info by row and column, or an empty map for the common fast path.

        Maps ``row -> {col: (category, format_code)}``.
        """
        # Cheap native preflight: constant date/time values. Skip the Python formula walk
        # when these exist — getUniqueCellFormatRanges still covers date-formatted formulas.
        # queryContentCells usually returns an empty XSheetCellRanges, not None; treat any
        # UNO failure like "no date constants" and continue to the formula / format-group path.
        date_addresses: tuple[Any, ...] = ()
        try:
            date_cells = cell_range.queryContentCells(CELL_FLAG_DATETIME)
            if date_cells is not None:
                date_addresses = tuple(date_cells.getRangeAddresses())
        except Exception as e:
            if is_disposal(e):
                raise
            log.debug("queryContentCells(DATETIME) preflight failed", exc_info=True)
        if not date_addresses:
            has_formula = any(
                isinstance(formula, str) and formula.startswith(("=", "{="))
                for row in formula_array
                for formula in row
            )
            if not has_formula:
                return {}, None

        doc = self.bridge.doc
        formats = doc.getNumberFormats()
        categories = NumberFormatCategories(formats)
        rows: TemporalRows = {}

        # Calc dates are numeric VALUE cells, so the normal content type loses their
        # meaning. Grouping equal formats keeps this classification out of the per-cell
        # UNO loop while also covering formulas whose evaluated result is date-formatted.
        format_groups = cell_range.getUniqueCellFormatRanges()
        for group_idx in range(format_groups.getCount()):
            try:
                group = format_groups.getByIndex(group_idx)
                if group.getCount() == 0:
                    continue
                representative = group.getByIndex(0)
                category, format_code = self._format_meta(representative.getPropertyValue("NumberFormat"), categories)
                if category is None:
                    continue
                addresses = tuple(group.getRangeAddresses())
            except Exception as e:
                if is_disposal(e):
                    raise
                log.debug("Skipping unreadable cell format group %d", group_idx, exc_info=True)
                continue
            for address in addresses:
                col_formats = dict.fromkeys(range(address.StartColumn, address.EndColumn + 1), (category, format_code))
                for row in range(address.StartRow, address.EndRow + 1):
                    rows.setdefault(row, {}).update(col_formats)

        if not rows:
            return {}, None
        null_date = doc.getNumberFormatSettings().getPropertyValue("NullDate")
        return rows, null_date

    @staticmethod
    def _single_cell(cell: Any, address: str) -> tuple[Any, str]:
        addr = cell.getRangeAddress()
        if addr.StartColumn != addr.EndColumn or addr.StartRow != addr.EndRow:
            raise ValueError(f"Address '{address}' resolved to a cell range, not a single cell.")
        # "A1:A1", a one-cell named range and a database range resolve to an
        # ScCellRangeObj, which has no getType(); its (0, 0) cell does. A cell
        # answers getCellByPosition(0, 0) with the same cell (ScCellObj derives
        # from ScCellRangeObj, sc/inc/cellsuno.hxx).
        return cell.getCellByPosition(0, 0), format_address(addr.StartColumn, addr.StartRow)

    def _resolve_single_cell(self, address: str) -> tuple[Any, str]:
        return self._single_cell(self.bridge.resolve_range_or_address(address), address)

    def _read_resolved_cell(self, cell: Any, bare_address: str, address_label: str, *, include_format_info: bool) -> dict[str, Any]:
        value, type_name, formula = classify_array_cell(
            cell.getDataArray()[0][0], cell.getFormulaArray()[0][0], cell.getType() == FORMULA
        )

        info = {"address": bare_address.upper(), "value": value, "formula": formula, "type": type_name}
        if include_format_info:
            try:
                self._enrich_cell_format(info, cell)
            except Exception as e:
                if is_disposal(e):
                    raise
                # Format enrichment failure must not replace an otherwise valid cell payload with an error.
                log.exception("Date/time format enrichment failed for cell %s; returning the raw value", address_label)
        return info

    # ── Public API ─────────────────────────────────────────────────────

    def read_cell(self, address: str, *, include_format_info: bool = False) -> dict[str, Any]:
        """Read basic cell information.

        An error formula reads as ``value: None``, ``type: "formula"``, and its formula text.

        Args:
            address: Cell address (e.g. "A1").

        Returns:
            dict with keys: address, value, formula, type.
        """
        cell, bare_address = self._resolve_single_cell(address)
        return self._read_resolved_cell(cell, bare_address, address, include_format_info=include_format_info)

    def read_range(self, range_name: str, *, include_format_info: bool = False) -> list[list[dict[str, Any]]]:
        """Read values and formulas in a cell range.

        An error formula reads as ``value: None``, ``type: "formula"``, and its formula text.

        Args:
            range_name: Cell range (e.g. "A1:D10", "B2").

        Returns:
            2D list of dicts, each with keys: address, value, formula, type.
            When ``include_format_info`` is True, date/time-formatted numeric
            cells use an ISO string as ``value``, ``type`` of date/time/datetime,
            and ``format_category``; elapsed formats use ``PTnHnMnS`` with
            ``type`` / ``format_category`` ``duration``. Otherwise ``value``
            stays the raw serial.
        """
        cell_range = self.bridge.resolve_range_or_address(range_name)
        addr = cell_range.getRangeAddress()
        # Refuse an over-cap range before fetching data/formula arrays.
        n = (addr.EndRow - addr.StartRow + 1) * (addr.EndColumn - addr.StartColumn + 1)
        limit = configured_python_max_data_cells()
        if n > limit:
            raise CalcError(f"Data range has {n} cells; maximum is {limit}.")
        return self.read_cell_range(cell_range, include_format_info=include_format_info, label=range_name)

    def read_cell_range(
        self,
        cell_range: Any,
        *,
        include_format_info: bool = False,
        label: str = "",
    ) -> list[list[dict[str, Any]]]:
        """Read an already-resolved Calc cell range object with the same semantics as ``read_range``.

        Callers are responsible for bounding the range size (``read_range`` enforces
        ``configured_python_max_data_cells``; ``plan_write`` enforces ``MAX_WRITE_CELLS``
        before ``commit_write`` reads).
        """
        addr = cell_range.getRangeAddress()
        if addr.StartColumn == addr.EndColumn and addr.StartRow == addr.EndRow:
            cell, bare_address = self._single_cell(cell_range, label)
            return [[self._read_resolved_cell(cell, bare_address, label, include_format_info=include_format_info)]]

        data_array = cell_range.getDataArray()
        formula_array = cell_range.getFormulaArray()
        formula_cells = _formula_cells(cell_range, formula_array)
        format_rows: TemporalRows = {}
        null_date = None
        if include_format_info:
            try:
                format_rows, null_date = self._range_format_rows(cell_range, formula_array)
            except Exception as e:
                if is_disposal(e):
                    raise
                # Some Calc builds do not expose format-range queries; read_range then returns the raw values without date/time enrichment.
                log.exception("Date/time format enrichment failed for range %s; returning raw values", label)

        col_letters = [index_to_column(c) for c in range(addr.StartColumn, addr.EndColumn + 1)]
        result = []
        for row_idx, row in enumerate(range(addr.StartRow, addr.EndRow + 1)):
            row_data = []
            row_formats = format_rows.get(row)
            for col_idx, col in enumerate(range(addr.StartColumn, addr.EndColumn + 1)):
                value, cell_type, formula = classify_array_cell(
                    data_array[row_idx][col_idx],
                    formula_array[row_idx][col_idx],
                    (col, row) in formula_cells,
                )

                cell_address = f"{col_letters[col_idx]}{row + 1}"

                cell_info = {"address": cell_address, "value": value, "formula": formula, "type": cell_type}
                if null_date is not None and row_formats is not None and isinstance(value, (int, float)):
                    meta = row_formats.get(col)
                    if meta is not None:
                        category, format_code = meta
                        fields = self._temporal_fields(value, category, format_code, null_date)
                        if fields:
                            cell_info.update(fields)
                row_data.append(cell_info)
            result.append(row_data)

        return result


WIRE_TEMPORAL_TYPES = frozenset({"date", "time", "datetime", "duration"})


def is_array_formula_text(text: str) -> bool:
    """True when *text* (ignoring outer whitespace) has Calc's ``{=...}`` array-formula display syntax."""
    stripped = text.strip()
    return stripped.startswith("{=") and stripped.endswith("}")


def text_needs_write_apostrophe(text: str) -> bool:
    """True when ``write_range`` would parse or refuse *text* as a formula, date/time, duration, or force-text marker."""
    return (
        text.startswith(("=", "'"))
        or is_array_formula_text(text)
        or match_iso_temporal(text) is not None
        or match_iso_duration(text)
    )


def _wire_cell_value(cell: dict[str, Any]) -> Any:
    """Cell value for tool output, prefixing ``'`` on text cells ``write_range`` would otherwise reparse."""
    value = cell["value"]
    if cell.get("type") == "text" and isinstance(value, str) and text_needs_write_apostrophe(value):
        return "'" + value
    return value


def grid_to_cells(grid: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Return *grid* for ``format=cells`` with apostrophe-escaped text values where ``write_range`` needs one."""
    if not any(_wire_cell_value(cell) is not cell["value"] for row in grid for cell in row):
        return grid
    return [[{**cell, "value": _wire_cell_value(cell)} for cell in row] for row in grid]


def grid_to_rows(
    grid: list[list[dict[str, Any]]],
    *,
    range_name: str | None = None,
) -> dict[str, Any]:
    """Project an enriched ``read_range`` grid into the compact chat/MCP wire shape.

    Per-cell address/formula/type objects are about 10× the values alone; keep
    one enrichment path and serialize here for tools. ``format_category``,
    ``format_code``, and non-temporal ``type`` values (``formula``/``value``/
    ``text``/``empty``) are omitted — use ``read_range`` with
    ``format=cells`` for the full per-cell grid.
    """
    origin = grid[0][0]["address"]
    rows: list[list[Any]] = []
    formulas: dict[str, str] = {}
    types: dict[str, str] = {}
    for row in grid:
        row_values: list[Any] = []
        for cell in row:
            row_values.append(_wire_cell_value(cell))
            formula = cell.get("formula")
            if isinstance(formula, str) and formula.startswith(("=", "{=")):
                formulas[cell["address"]] = formula
            cell_type = cell.get("type")
            if cell_type in WIRE_TEMPORAL_TYPES:
                types[cell["address"]] = cell_type
        rows.append(row_values)
    payload: dict[str, Any] = {"origin": origin, "rows": rows}
    if range_name is not None:
        payload["range"] = range_name
    if formulas:
        payload["formulas"] = formulas
    if types:
        payload["types"] = types
    return payload
