# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the sheet → ``=PY()`` import stages in order (listed in the package docstring)."""

from __future__ import annotations

import re

from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Literal

from plugin.calc.address_utils import parse_address
from plugin.calc.bridge import used_range_address
from plugin.calc.error_detector import ErrorDetector
from plugin.calc.manipulator import check_editable, range_has_locked_cell
from plugin.calc.python.doc_settings import document_search_mode
from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.ingest import ingest_sheet
from plugin.calc.spreadsheet_import.models import TodoCell
from plugin.calc.spreadsheet_import.preserve import apply_formulas_to_sheet, copy_sheet
from plugin.calc.spreadsheet_import.table_refs import TableArea
from plugin.calc.spreadsheet_import.verify import verify_converted_cells
from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _
from plugin.scripting.session_manager import python_session_mode

if TYPE_CHECKING:
    from plugin.calc.spreadsheet_import.input_names import LabelReader


def fetch_actual_values(sheet: Any, addresses: list[str]) -> dict[str, Any]:
    """Bulk-read recalculated results; values match what ingest saw from getDataArray()."""
    if not addresses:
        return {}
    coords = [parse_address(addr) for addr in addresses]
    min_col = min(col for col, _row in coords)
    max_col = max(col for col, _row in coords)
    min_row = min(row for _col, row in coords)
    max_row = max(row for _col, row in coords)
    # Same representation ingest classified: float / str / "" / canonical error token / None.
    grid = sheet.getCellRangeByPosition(min_col, min_row, max_col, max_row).getDataArray()
    values: dict[str, Any] = {}
    for addr, (col, row) in zip(addresses, coords):
        val = grid[row - min_row][col - min_col]
        if val is None:
            # ScRangeToSequence::FillMixedArray (sc/source/core/tool/rangeseq.cxx:269-273) leaves
            # error formulas empty, so resolve the error code for None entries only.
            val = ErrorDetector.get_error_type(sheet.getCellByPosition(col, row)).get("code")
        values[addr] = val
    return values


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
# Without quotes the sheet is anything but .':;~! here, because LibreOffice also leaves names with combining
# marks unquoted (Hindi, Thai: ScCompiler::CheckTabQuotes, sc/source/core/tool/compiler.cxx) and \w has no
# combining marks. vba_import.convert._FIXED_RE takes \w only, so the two accept different names.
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
        columns = tuple("" if h is None else h.upper() if isinstance(h, str) else f"{h:.15g}" for h in header)
        tables[str(name).upper()] = TableArea(sheet.getName(), area.StartColumn, area.StartRow, area.EndRow, columns)
    return tables


def _label_reader(doc: Any) -> LabelReader:
    """Reads a sheet from A1 to a given corner in one bulk read, for the names of inputs; None for a sheet that cannot be read."""
    sheets = doc.getSheets()

    def read(sheet_name: str, end_col: int, end_row: int) -> Any:
        return best_effort(lambda: sheets.getByName(sheet_name).getCellRangeByPosition(0, 0, end_col, end_row).getDataArray(), "read labels", None)

    return read


def run_sheet_conversion(
    doc: Any,
    source_sheet: Any,
    *,
    scope: Literal["sheet", "selection"] = "sheet",
    output_mode: Literal["new_sheet", "in_place"] = "new_sheet",
    vectorize: bool = True,
    verify: bool = True,
    statements: bool = True,
) -> dict[str, Any]:
    """Convert *source_sheet* (or the selection) to =PY() formulas, on a copy of the sheet or in place; return {"status", "report", "summary", "failed_verifications"}.

    *statements* false keeps each cell's code one expression.
    """
    check_editable(doc)
    range_addr = None
    if scope == "selection":
        range_addr = selection_range_address(doc.getCurrentController().getSelection())

    model = ingest_sheet(source_sheet, range_addr=range_addr)
    model.search_mode = best_effort(lambda: document_search_mode(doc), "read document search settings", "")
    model.names = best_effort(lambda: document_range_names(doc, source_sheet), "read named ranges", {})
    model.tables = best_effort(lambda: document_tables(doc), "read tables", {})

    sheet_bounds: dict[str, tuple[int, int]] = {}

    def _collect_bounds() -> None:
        sheets = doc.getSheets()
        for i in range(sheets.getCount()):
            sh = sheets.getByIndex(i)
            addr = used_range_address(sh)
            sheet_bounds[sh.getName().upper()] = (addr.EndColumn, addr.EndRow)

    best_effort(_collect_bounds, "collect workbook sheet bounds")

    # In shared kernel mode a name a cell sets stays for the whole workbook and could replace one of the
    # user's initialization script, so the inputs keep data[i] there.
    read_labels = None if python_session_mode() == "shared" else _label_reader(doc)
    formulas, report = build_converted_output_model(
        model,
        vectorize=vectorize,
        sheet_bounds=sheet_bounds,
        read_labels=read_labels,
        statements=statements,
    )

    # Per-cell setFormula overwrites locked cells without raising, so check protection up front.
    # Inspect only cells in formulas so untouched locked cells do not block unlocked conversions.
    if output_mode == "in_place" and source_sheet.isProtected():
        for address in formulas:
            col, row = parse_address(address)
            cell = source_sheet.getCellByPosition(col, row)
            if range_has_locked_cell(cell):
                check_editable(doc, cell_range=cell)

    undo_title = _("Convert Sheet to Python")
    with UndoStepOrRollback(doc, undo_title):
        target_sheet = source_sheet
        if output_mode == "new_sheet":
            sheets = doc.getSheets()
            target_sheet = copy_sheet(
                doc, sheets, source_sheet, _unique_sheet_name(sheets, "PythonImport"), undo_title=undo_title
            )

        apply_formulas_to_sheet(target_sheet, formulas)

        failed_verifications = []
        if verify:
            # A conversion that does not reproduce the cell's value must not replace
            # the user's formula. Restoring one cell can change downstream =PY()
            # results, so re-verify remaining converted cells until no new mismatch.
            while report.converted:
                doc.calculateAll()
                actual_values = fetch_actual_values(target_sheet, report.converted)
                mismatches = verify_converted_cells(model, formulas, report, actual_values=actual_values)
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
