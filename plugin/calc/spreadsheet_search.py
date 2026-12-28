# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Shared Calc cell search helpers for search tools and document_research grep."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.address_utils import format_address, format_range, qualify_a1
from plugin.calc.bridge import CalcBridge, filter_agent_sheet_names, used_range_address
from plugin.calc.calc_utils import CELL_FLAG_FORMULA, FORMULA
from plugin.framework.send_cancellation import SendCancellation, is_cancelled

if TYPE_CHECKING:
    from collections.abc import Iterator

# Cap search hit text at the same 200-character snippet budget as
# document_research_grep (not a user config setting).
_HIT_TEXT_MAX = 200
# First few unchanged formula addresses in a replace_cells answer.
_FORMULA_PREVIEW = 5
# CellFlags VALUE|DATETIME|STRING: numbers, dates, and text, not formulas
# (offapi/com/sun/star/sheet/CellFlags.idl). queryContentCells returns only
# those cells (ScCellRangesBase::queryContentCells, sc/source/ui/unoobj/cellsuno.cxx).
_VALUE_CONTENT_FLAGS = 1 | 2 | 4


def iter_target_sheets(doc: Any, *, all_sheets: bool, sheet_name: str | None = None) -> Iterator[tuple[Any, str]]:
    """Yield ``(sheet, name)`` pairs respecting the agent-visible sheet filter."""
    if all_sheets:
        sheets_obj = doc.getSheets()
        for n in filter_agent_sheet_names(sheets_obj.getElementNames()):
            yield sheets_obj.getByName(n), n
    else:
        sheet = CalcBridge(doc).sheet_or_active(sheet_name)
        yield sheet, sheet.getName()


def configure_search_descriptor(desc: Any, text: str, *, regex: bool = False, case_sensitive: bool = False) -> None:
    """Set standard search parameters on a UNO SearchDescriptor or ReplaceDescriptor."""
    desc.SearchString = text
    desc.SearchRegularExpression = regex
    desc.SearchCaseSensitive = case_sensitive
    # Default is false (SvxSearchItem, svl/source/items/srchitem.cxx), and Calc
    # then skips rows a filter hides (ScTable::Search, sc/source/core/data/table6.cxx).
    desc.SearchFiltered = True


def _clip_hit_text(text: str) -> str:
    if len(text) > _HIT_TEXT_MAX:
        return text[:_HIT_TEXT_MAX] + "…"
    return text


def _cell_hit(sheet_name: str, cell: Any) -> dict[str, Any]:
    """One search hit: sheet, address, displayed value, and formula when the cell holds one."""
    value = _clip_hit_text(cell.getString())
    addr = cell.getCellAddress()
    hit: dict[str, Any] = {"sheet": sheet_name, "cell": format_address(addr.Column, addr.Row), "value": value}
    # Cell type is the only way to tell a formula from text typed as ``=…``
    # (inspector._formula_cells; ScCellRangesBase::queryContentCells CELLTYPE_FORMULA).
    if cell.getType() == FORMULA:
        hit["formula"] = _clip_hit_text(cell.getFormula())
    return hit


def search_spreadsheet_cells(
    doc: Any,
    pattern: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 50,
    all_sheets: bool = True,
    sheet_name: str | None = None,
    cancel: SendCancellation | None = None,
) -> list[dict[str, Any]]:
    """Search a Calc document for *pattern*; return match dicts with sheet, cell, value. Long values are truncated to 200 characters with a trailing "…". Formula hits also carry ``formula``."""
    if not pattern:
        return []

    matches: list[dict[str, Any]] = []

    for sheet, sname in iter_target_sheets(doc, all_sheets=all_sheets, sheet_name=sheet_name):
        if is_cancelled(cancel):
            break
        sd = sheet.createSearchDescriptor()
        configure_search_descriptor(sd, pattern, regex=regex, case_sensitive=case_sensitive)

        # findAll() joins adjacent hits into a range object that has no
        # getCellAddress()/getString(); findFirst/findNext return one cell
        # per hit. max_results still bounds the loop if findNext repeats.
        cell = sheet.findFirst(sd)
        while cell is not None:
            if is_cancelled(cancel) or len(matches) >= max_results:
                return matches
            matches.append(_cell_hit(sname, cell))
            cell = sheet.findNext(cell, sd)

    return matches


def used_sheet_range(sheet: Any) -> Any:
    """The used-area rectangle of *sheet* as a cell range."""
    used = used_range_address(sheet)
    return sheet.getCellRangeByName(format_range(used.StartColumn, used.StartRow, used.EndColumn, used.EndRow))


def replace_value_cells(sheet: Any, descriptor: Any) -> int:
    """Replace matches in number, date, and text cells; leave formulas unchanged.

    ``replaceAll`` on the queryContentCells result is one Undo step
    (ScCellRangesBase::replaceAll, sc/source/ui/unoobj/cellsuno.cxx). An empty
    query has nothing to replace.
    """
    value_cells = used_sheet_range(sheet).queryContentCells(_VALUE_CONTENT_FLAGS)
    if not value_cells.getRangeAddresses():
        return 0
    return int(value_cells.replaceAll(descriptor))


def matching_formula_addresses(
    sheet: Any,
    pattern: str,
    *,
    regex: bool = False,
    case_sensitive: bool = False,
    qualify_sheet: str | None = None,
) -> list[str]:
    """Addresses of formula cells whose formula text matches *pattern*."""
    formula_cells = used_sheet_range(sheet).queryContentCells(CELL_FLAG_FORMULA)
    if not formula_cells.getRangeAddresses():
        return []
    sd = sheet.createSearchDescriptor()
    configure_search_descriptor(sd, pattern, regex=regex, case_sensitive=case_sensitive)
    addresses: list[str] = []
    cell = formula_cells.findFirst(sd)
    while cell is not None:
        addr = cell.getCellAddress()
        a1 = format_address(addr.Column, addr.Row)
        addresses.append(qualify_a1(qualify_sheet, a1) if qualify_sheet else a1)
        cell = formula_cells.findNext(cell, sd)
    return addresses


def formula_error_snapshot(sheet: Any) -> dict[tuple[int, int], int]:
    """``(column, row) -> getError()`` for every formula cell in the used area."""
    errors: dict[tuple[int, int], int] = {}
    for ra in used_sheet_range(sheet).queryContentCells(CELL_FLAG_FORMULA).getRangeAddresses():
        for row in range(int(ra.StartRow), int(ra.EndRow) + 1):
            for col in range(int(ra.StartColumn), int(ra.EndColumn) + 1):
                errors[(col, row)] = int(sheet.getCellByPosition(col, row).getError())
    return errors


def newly_errored_formula_cells(
    sheet: Any,
    before: dict[tuple[int, int], int],
    *,
    qualify_sheet: str | None = None,
) -> list[str]:
    """Formula cells that show an error now and did not in *before*."""
    named: list[str] = []
    for (col, row), prev in before.items():
        cell = sheet.getCellByPosition(col, row)
        if int(cell.getError()) != 0 and prev == 0:
            a1 = format_address(col, row)
            label = qualify_a1(qualify_sheet, a1) if qualify_sheet else a1
            named.append(f"{label} ({cell.getString()})")
    return named


def preview_addresses(addresses: list[str]) -> list[str]:
    """The first few addresses from *addresses*."""
    return addresses[:_FORMULA_PREVIEW]
