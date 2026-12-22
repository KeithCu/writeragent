# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the sheet → ``=PY()`` import stages in order (listed in the package docstring)."""

from __future__ import annotations

import re

from dataclasses import asdict
from typing import Any, Literal

from plugin.calc.address_utils import parse_address, parse_range_string
from plugin.calc.bridge import used_range_address
from plugin.calc.calc_utils import CELL_CONTENT_FLAGS
from plugin.calc.python.doc_settings import document_search_mode
from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.ingest import ingest_sheet
from plugin.calc.spreadsheet_import.models import TodoCell
from plugin.calc.spreadsheet_import.preserve import apply_output_to_sheet, array_formulas, enrich_number_formats
from plugin.calc.spreadsheet_import.table_refs import TableArea
from plugin.calc.spreadsheet_import.verify import verify_converted_cells
from plugin.framework.errors import best_effort


def fetch_actual_values(sheet: Any, addresses: list[str]) -> dict[str, Any]:
    """Bulk-read recalculated results; values match what ingest saw from getDataArray()."""
    if not addresses:
        return {}
    coords = [parse_address(addr) for addr in addresses]
    min_col = min(col for col, _row in coords)
    max_col = max(col for col, _row in coords)
    min_row = min(row for _col, row in coords)
    max_row = max(row for _col, row in coords)
    # Same representation ingest classified: float / str / "" / None (error).
    grid = sheet.getCellRangeByPosition(min_col, min_row, max_col, max_row).getDataArray()
    return {addr: grid[row - min_row][col - min_col] for addr, (col, row) in zip(addresses, coords)}


def _unique_sheet_name(sheets: Any, base: str) -> str:
    """Return ``base``, or ``base 2``/``base 3``/... when the name is taken."""
    if not sheets.hasByName(base):
        return base
    suffix = 2
    while sheets.hasByName(f"{base} {suffix}"):
        suffix += 1
    return f"{base} {suffix}"


def selection_range_address(selection: Any) -> Any:
    """Return the one selected range address; reject shapes and multi-range selections."""
    if hasattr(selection, "getRangeAddress"):
        return selection.getRangeAddress()
    if hasattr(selection, "getRangeAddresses"):
        addresses = selection.getRangeAddresses()
        if len(addresses) == 1:
            return addresses[0]
        raise ValueError("Select one contiguous range of cells to convert.")
    raise ValueError("Select a range of cells to convert, not a shape or object.")


# A named range LibreOffice stores as one absolute cell or range: $Sheet1.$A$1 or $'My Sheet'.$A$1:$A$9.
# The sheet must be absolute too: a relative sheet ("Sheet1." without "$") moves with the cell using the name.
_ABSOLUTE_RANGE_RE = re.compile(r"\$(?:'(?:[^']|'')+'|[^.':;~!]+)\.\$[A-Z]{1,3}\$[0-9]+(?::\$[A-Z]{1,3}\$[0-9]+)?")


def document_range_names(doc: Any, sheet: Any) -> dict[str, str]:
    """The document's named ranges whose content is one absolute cell or range, by upper-case name.

    A name local to *sheet* hides a document name of the same spelling there, so it is left out.
    Relative names, multi-area names and expressions are left out too.
    """
    names: dict[str, str] = {}
    ranges = doc.NamedRanges
    for name in ranges.getElementNames():
        content = str(ranges.getByName(name).getContent())
        if _ABSOLUTE_RANGE_RE.fullmatch(content):
            names[str(name).upper()] = content
    local = getattr(sheet, "NamedRanges", None)
    if local is not None:
        for name in local.getElementNames():
            names.pop(str(name).upper(), None)
    return names


def copy_sheet_names(source_sheet: Any, target_sheet: Any) -> None:
    """Give *target_sheet* the names local to *source_sheet*, pointing at its own cells as Calc's copy of a sheet does."""

    def prefix(sheet: Any) -> str:
        return str(sheet.getCellByPosition(0, 0).AbsoluteName).removesuffix("$A$1")

    names = source_sheet.NamedRanges
    for name in names.getElementNames():
        named = names.getByName(name)
        position = named.getReferencePosition()
        position.Sheet = target_sheet.getRangeAddress().Sheet
        content = str(named.getContent()).replace(prefix(source_sheet), prefix(target_sheet))
        target_sheet.NamedRanges.addNewByName(name, content, position, named.getType())


def document_tables(doc: Any) -> dict[str, TableArea]:
    """The document's named database ranges with a header row, which is what an Excel table opens as."""
    tables: dict[str, TableArea] = {}
    ranges = doc.DatabaseRanges
    for name in ranges.getElementNames():
        db_range = ranges.getByName(name)
        if not db_range.ContainsHeader:
            continue
        area = db_range.getDataArea()
        sheet = doc.getSheets().getByIndex(area.Sheet)
        header = sheet.getCellRangeByPosition(area.StartColumn, area.StartRow, area.EndColumn, area.StartRow).getDataArray()[0]
        columns = tuple(h.upper() if isinstance(h, str) else f"{h:.15g}" for h in header)
        tables[str(name).upper()] = TableArea(sheet.getName(), area.StartColumn, area.StartRow, area.EndRow, columns)
    return tables


def run_sheet_conversion(
    doc: Any,
    source_sheet: Any,
    *,
    scope: Literal["sheet", "selection"] = "sheet",
    output_mode: Literal["new_sheet", "in_place"] = "new_sheet",
    vectorize: bool = True,
    verify: bool = True,
    preserve_formats: bool = True,
) -> dict[str, Any]:
    """Convert *source_sheet* (or the selection) to =PY() formulas; return {"status", "report", "summary", "failed_verifications"}."""
    range_addr = None
    if scope == "selection":
        range_addr = selection_range_address(doc.getCurrentController().getSelection())

    model = ingest_sheet(source_sheet, range_addr=range_addr)
    model.search_mode = best_effort(lambda: document_search_mode(doc), "read document search settings", "")
    model.names = best_effort(lambda: document_range_names(doc, source_sheet), "read named ranges", {})
    model.tables = best_effort(lambda: document_tables(doc), "read tables", {})
    if preserve_formats:
        enrich_number_formats(source_sheet, model)

    sheet_bounds: dict[str, tuple[int, int]] = {}

    def _collect_bounds() -> None:
        sheets = doc.getSheets()
        for i in range(sheets.getCount()):
            sh = sheets.getByIndex(i)
            addr = used_range_address(sh)
            sheet_bounds[sh.getName().upper()] = (addr.EndColumn, addr.EndRow)

    best_effort(_collect_bounds, "collect workbook sheet bounds")

    output, report = build_converted_output_model(model, vectorize=vectorize, sheet_bounds=sheet_bounds)

    arrays = array_formulas(source_sheet, model)
    if output_mode == "new_sheet":
        sheets = doc.getSheets()
        target_name = _unique_sheet_name(sheets, "PythonImport")
        sheets.insertNewByName(target_name, sheets.getCount())
        target_sheet = sheets.getByName(target_name)
        copy_sheet_names(source_sheet, target_sheet)
    else:
        target_sheet = source_sheet
        (sc, sr), (ec, er) = parse_range_string(output.used_range)
        cell_range = target_sheet.getCellRangeByPosition(sc, sr, ec, er)
        cell_range.clearContents(CELL_CONTENT_FLAGS)

    apply_output_to_sheet(target_sheet, output, arrays)

    failed_verifications = []
    if verify:
        # A conversion that does not reproduce the cell's value must not replace
        # the user's formula. Restoring one cell can change downstream =PY()
        # results, so re-verify remaining converted cells until no new mismatch.
        while report.converted:
            doc.calculateAll()
            actual_values = fetch_actual_values(target_sheet, report.converted)
            mismatches = verify_converted_cells(model, output, report, actual_values=actual_values)
            if not mismatches:
                break
            for item in mismatches:
                col, row = parse_address(item.address)
                target_sheet.getCellByPosition(col, row).setFormula(model.cells[item.address].formula)
                report.converted.remove(item.address)
                report.pass_through.append(item.address)
                report.skipped.append(TodoCell(address=item.address, reason="VERIFY_MISMATCH"))
                failed_verifications.append(asdict(item))
        else:
            doc.calculateAll()

    return {
        "status": "partial" if failed_verifications else "ok",
        "report": report.to_dict(),
        "summary": report.summary(),
        "failed_verifications": failed_verifications,
    }
