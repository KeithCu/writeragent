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
"""In-process UNO bridge for Calc.

Wraps a Calc document and provides convenience methods for accessing
sheets, cells, and ranges.
"""

from typing import Any, NamedTuple

from plugin.framework.errors import CalcError, UnoObjectError, is_disposal, name_miss_details, uno_read
from plugin.calc.address_utils import (
    MAX_COL,
    format_range_address,
    is_cell_token,
    parse_address,
    parse_range_string,
    qualify_a1,
    split_sheet_and_name,
    split_sheet_prefix,
    split_sheet_prefix_with_names,
    unreadable_range_message,
)
from plugin.framework.doc_type import is_calc


def is_agent_visible_sheet(name: str) -> bool:
    """True unless *name* is a LibreOffice internal sheet.

    Leading ``_`` covers ``__Anonymous_Sheet_DB__0`` (xlsx→ods database-range
    tab) and similar internals. The sheets stay in the document; agent-facing
    lists omit them. Delete-at-trial-open is parked (see ``docs/eval/eval-2/first-principles-analysis-v4.md`` §2.7).
    """
    return bool(name) and not name.startswith("_")


def filter_agent_sheet_names(names: Any) -> list[str]:
    """Drop leading-``_`` names from an agent-facing sheet enumeration."""
    return [n for n in names if is_agent_visible_sheet(n)]


def used_range_address(sheet: Any) -> Any:
    """Return the sheet used-area RangeAddress (start, then expand to the end)."""
    cursor = sheet.createCursor()
    cursor.gotoStartOfUsedArea(False)
    cursor.gotoEndOfUsedArea(True)
    return cursor.getRangeAddress()


class NamedRangeHit(NamedTuple):
    container: Any
    scope: str  # sheet name, or "global"
    sheet: Any | None
    named_range: Any


def _named_range_hit(container: Any, name: str, scope: str, sheet: Any | None) -> NamedRangeHit | None:
    """Return the hit when *container* has a NamedRanges entry called *name*."""
    nrs = container.NamedRanges
    if not nrs.hasByName(name):
        return None
    return NamedRangeHit(nrs, scope, sheet, nrs.getByName(name))


class CalcBridge:
    """Bridge between the plugin layer and the UNO Calc document."""

    doc: Any

    def __init__(self, doc: Any) -> None:
        self.doc = doc

    def get_active_sheet(self) -> Any:
        """Return the currently active sheet.

        Falls back to the first sheet when the controller does not expose
        *getActiveSheet* (e.g. headless mode).

        Raises:
            UnoObjectError: Document is not a spreadsheet, or no sheet was found.
        """
        if not is_calc(self.doc):
            raise UnoObjectError("Active document is not a spreadsheet.")

        controller = self.doc.getCurrentController()
        if hasattr(controller, "getActiveSheet"):
            sheet = controller.getActiveSheet()
        else:
            sheets = self.doc.getSheets()
            sheet = sheets.getByIndex(0)

        if sheet is None:
            raise UnoObjectError("No active sheet found.")
        return sheet

    def get_sheet(self, name: str) -> Any:
        """Return a sheet by name.

        Raises:
            UnoObjectError: no such sheet, listing the visible sheets that exist.
        """
        sheets = self.doc.getSheets()
        if not sheets.hasByName(name):
            available = filter_agent_sheet_names(sheets.getElementNames())
            # Sheet tools propagate this UnoObjectError; execute_safe keeps WriterAgentException text.
            raise UnoObjectError(
                "No sheet named '%s'. Available: %s" % (name, ", ".join(available)),
                details=name_miss_details(name, available, "sheet_list"),
            )
        return sheets.getByName(name)

    def sheet_or_active(self, name: str | None) -> Any:
        """Return the sheet called *name*, or the active sheet when *name* is empty or None.

        A missing *name* raises ``get_sheet``'s ``UnoObjectError``.
        """
        return self.get_sheet(name) if name else self.get_active_sheet()

    def _sheet_names(self) -> tuple[str, ...]:
        return tuple(self.doc.getSheets().getElementNames())

    def split_prefix(self, ref: str) -> tuple[str | None, str]:
        """Split *ref* into ``(sheet, rest)`` using this document's sheet names.

        A token with neither ``.`` nor ``!`` cannot be a sheet prefix, so the
        sheet list is not read. Known names are tried first so an apostrophe
        written without doubling (``Bob's list.B1``), an unquoted dotted name
        (``v1.2.B1``), and a range that repeats the sheet on the end cell
        (``Sheet1.A1:Sheet1.B5``) resolve when those sheets exist.
        """
        if "." not in ref and "!" not in ref:
            return split_sheet_prefix(ref)
        return split_sheet_prefix_with_names(ref, self._sheet_names())

    def ref_with_known_sheet(self, ref: str) -> str:
        """Rewrite *ref* to Calc's quoted prefix when it names a document sheet.

        ``split_sheet_prefix`` needs a doubled apostrophe (``'Bob''s list'.B1``).
        Models write ``Bob's list.B1``, ``'Bob's list'.B1``, an unquoted dotted
        sheet (``v1.2.B1``), and a range that repeats the sheet on the end cell
        (``Sheet1.A1:Sheet1.B5``). :meth:`split_prefix` recovers those spellings
        and this rewrite quotes the sheet so later parsers can read it. A token
        with neither ``.`` nor ``!`` cannot be a sheet prefix, so the sheet
        list is not read.
        """
        sheet, rest = self.split_prefix(ref)
        if sheet is None:
            return ref
        return qualify_a1(sheet, rest)

    def resolve(self, ref: str, sheet_name: str | None = None) -> tuple[Any, str]:
        """Resolve a possibly sheet-qualified reference.

        Returns ``(sheet, address)`` where *address* has no prefix. A
        prefix on the reference wins over *sheet_name*; disagreeing is an
        error rather than a silent choice.
        """
        address, name = split_sheet_and_name(self.ref_with_known_sheet(ref), sheet_name)
        sheet = self.sheet_or_active(name)
        return sheet, address

    def find_named_range(self, name: str) -> NamedRangeHit | None:
        """Resolve a Calc named range in documented priority order.

        Order:
        1. Sheet-prefixed (e.g. ``Sheet1.Name`` or ``'Sheet1'!Name``): if prefix
           matches an existing sheet, look only in that sheet's NamedRanges.
        2. Active sheet local NamedRanges.
        3. Workbook global NamedRanges.
        4. Other agent-visible (leading ``_`` skipped) sheets in index order.

        Database ranges are not looked up here; ``duckdb_tools.resolve_table_source_a1``
        is the only place they resolve.
        """
        clean_name = name.strip()
        if not clean_name or ":" in clean_name:
            # Neither Calc sheet names (ScDocument::ValidTabName,
            # sc/source/core/data/document.cxx) nor defined names can contain ":".
            return None

        prefix, bare_name = self.split_prefix(clean_name)

        sheets = self.doc.getSheets()

        # 1. Sheet prefix
        if prefix and sheets.hasByName(prefix):
            target_sheet = sheets.getByName(prefix)
            return _named_range_hit(target_sheet, bare_name, prefix, target_sheet)

        # 2. Active sheet
        active_sheet = self.get_active_sheet()
        active_name = active_sheet.getName()
        hit = _named_range_hit(active_sheet, clean_name, active_name, active_sheet)
        if hit is not None:
            return hit

        # 3. Workbook global
        hit = _named_range_hit(self.doc, clean_name, "global", None)
        if hit is not None:
            return hit

        # 4. Other agent-visible sheets in index order
        for idx in range(sheets.getCount()):
            sheet = sheets.getByIndex(idx)
            s_name = sheet.getName()
            # Each pyuno call returns a new proxy, so identity never matches the active sheet.
            if s_name == active_name:
                continue
            if not is_agent_visible_sheet(s_name):
                continue
            hit = _named_range_hit(sheet, clean_name, s_name, sheet)
            if hit is not None:
                return hit

        return None

    def resolve_cell(self, ref: str, sheet_name: str | None = None) -> tuple[Any, int, int]:
        """Resolve one cell from an A1 address, a sheet-qualified address, or a named range that refers to one cell.

        *sheet_name* applies to bare A1 addresses only; a sheet prefix or named range ignores it.
        """
        ref = self.ref_with_known_sheet(ref)
        hit = self.find_named_range(ref)
        if hit is not None:
            cells = hit.named_range.getReferredCells()
            if cells is not None:
                addr = cells.getRangeAddress()
                if addr.StartColumn != addr.EndColumn or addr.StartRow != addr.EndRow:
                    raise CalcError(
                        f"Named range '{ref}' covers {format_range_address(addr)}; this tool needs one cell.",
                        code="INVALID_PARAM",
                    )
                return cells.getSpreadsheet(), addr.StartColumn, addr.StartRow

        sheet, address = self.resolve(ref, sheet_name)
        col, row = parse_address(address)
        return sheet, col, row

    def get_cell_by_address(self, address: str) -> Any:
        """Return the cell object for *address* (optionally sheet-qualified)."""
        sheet, address = self.resolve(address)
        col, row = parse_address(address)
        return sheet.getCellByPosition(col, row)

    def get_cell_range(self, sheet: Any, range_str: str) -> Any:
        """Return a cell range object from a range string like ``A1:D10``.

        A sheet prefix on *range_str* wins over the *sheet* argument, so a
        caller that has already resolved the active sheet still honours an
        explicit ``Sheet1.A1:C5``.
        """
        prefix, range_str = split_sheet_prefix(range_str)
        if prefix is not None:
            sheet = self.get_sheet(prefix)
        start, end = parse_range_string(range_str)
        # parse_range_string accepts columns past XFD; getCellRangeByPosition then
        # throws IndexOutOfBoundsException
        # (sc/source/ui/unoobj/cellsuno.cxx:ScCellRangeObj::getScCellRangeByPosition).
        if end[0] > MAX_COL:
            raise ValueError("Range is past Calc's last column (XFD): '%s'" % range_str)
        return sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1])

    def resolve_range_or_address(self, range_or_address: str, sheet_name: str | None = None) -> Any:
        """Resolves a string identifier to a cell or cell range object.

        Supports:
        - Named Ranges (global or sheet-local, e.g. "MyRange", "'Sheet1'!MyRange", "Sheet1.MyRange")
        - Sheet-qualified A1 refs (e.g. "Sheet1.A1:B2", "'Data Sheet'!B2")
        - A1:B2 Range Strings
        - A1 Cell Address Strings

        An unqualified name defined both on the active sheet and in the
        workbook resolves to the sheet-local range, matching Calc.
        *sheet_name* is the default sheet for an unprefixed A1 reference (e.g. a
        chart's placement sheet, which is not where its data must live); a sheet
        prefix on the reference wins without error, and a named range ignores it.
        """
        original = range_or_address.strip()
        range_or_address = self.ref_with_known_sheet(original)
        hit = self.find_named_range(range_or_address)
        if hit is not None:
            cells = hit.named_range.getReferredCells()
            if cells is not None:
                return cells

        prefix, _unused_bare = split_sheet_prefix(range_or_address)
        sheet, address = self.resolve(range_or_address, None if prefix else sheet_name)

        if ":" in address:
            try:
                return self.get_cell_range(sheet, address)
            except ValueError as exc:
                raise self._unreadable_range(original, str(exc)) from exc

        # is_cell_token rejects columns past XFD; parse_address accepts any letter
        # count, and getCellByPosition then throws IndexOutOfBoundsException
        # (sc/source/ui/unoobj/cellsuno.cxx:ScCellRangeObj::GetCellByPosition_Impl).
        if is_cell_token(address):
            col, row = parse_address(address)
            return sheet.getCellByPosition(col, row)
        # Reached only by a colon-free token that is not an A1 address and that
        # find_named_range did not match; Calc's own parser
        # (ScCellRangeObj::getScCellRangeByName, cellsuno.cxx) then accepts a
        # database range name and raises RuntimeException for anything else,
        # including a named expression.
        try:
            return sheet.getCellRangeByName(address)
        except Exception as exc:
            if is_disposal(exc):
                raise
            raise self._unreadable_range(original) from exc

    def _unreadable_range(self, original: str, reason: str | None = None) -> CalcError:
        """Build the INVALID_PARAM error for a range string that could not be read.

        The error lists agent-visible sheet names and a quoted example. A
        successful lookup of a prefixed ref already read the workbook's sheet
        names to recover the prefix.
        """
        visible = filter_agent_sheet_names(self._sheet_names())
        return CalcError(unreadable_range_message(original, visible, reason), code="INVALID_PARAM")


def calc_selection_to_a1(doc: Any) -> str | None:
    """Format the current Calc selection as a sheet-qualified A1 address."""
    if doc is None or not is_calc(doc):
        return None

    def _get() -> str | None:
        controller = doc.getCurrentController()
        if controller is None:
            return None
        selection = controller.getSelection()
        if not hasattr(selection, "getRangeAddress"):
            return None
        addr = selection.getRangeAddress()
        bridge = CalcBridge(doc)
        sheet = bridge.get_active_sheet()
        sheet_name = sheet.getName()
        cell_part = format_range_address(addr, collapse_single=True)
        return qualify_a1(sheet_name, cell_part)

    return uno_read(_get, None)
