# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared cell text writer and table manipulation helpers for Writer and Draw text tables.

Public surface:
- ``set_cell_string``: Set string on a cell (via getText() or setString).
- ``check_grid``: Validate row/column counts for a 2D grid write.
- ``fill_table_cells``: Validate and write a 2D grid into a table by column and row coordinates.
- ``table_dims``: Return (rows, cols) dimensions of a table.
- ``check_table_band``: Validate row/column index and last-member guard for band edits.
- ``edit_table_band``: Insert or remove rows/columns on a table band.
"""

from __future__ import annotations

from typing import Any

from plugin.doc.text_helpers import normalize_linebreaks

__all__ = [
    "set_cell_string",
    "check_grid",
    "check_table_band",
    "edit_table_band",
    "fill_table_cells",
    "table_dims",
]


def set_cell_string(cell: Any, text: str) -> None:
    """Set text on a Writer or Draw cell."""
    # Writer starts a new paragraph at \r and keeps \n as a line break (DocInsertStringSplitCR,
    # sw/source/core/unocore/unocrsrhelper.cxx), so a raw \r\n would write two breaks.
    text = normalize_linebreaks(text)
    # Writer and Draw cells differ in which setter they offer; a failed write raises.
    if hasattr(cell, "getText"):
        cell.getText().setString(text)
        return
    cell.setString(text)


def check_grid(data: Any, rows: int, cols: int, *, reject_non_list: bool) -> None:
    if len(data) > rows:
        raise ValueError("data has %d rows but table only has %d." % (len(data), rows))
    for r_idx, row in enumerate(data):
        if not isinstance(row, (list, tuple)):
            if reject_non_list:
                raise ValueError("data row %d is not a list of cells." % r_idx)
            continue
        if len(row) > cols:
            raise ValueError("data row %d has %d columns but table only has %d." % (r_idx, len(row), cols))


def fill_table_cells(table: Any, data: Any) -> int:
    """Write a 2D string grid into ``table.getCellByPosition(col, row)``. Returns cells written."""
    # Validate entire grid before mutating so malformed rows are not silently dropped
    # and oversized grids do not leave partially-filled tables.
    rows, cols = table_dims(table)
    check_grid(data, rows, cols, reject_non_list=True)

    written = 0
    for r_idx, row in enumerate(data):
        for c_idx, val in enumerate(row):
            cell = table.getCellByPosition(c_idx, r_idx)
            set_cell_string(cell, "" if val is None else str(val))
            written += 1
    return written


def table_dims(table: Any) -> tuple[int, int]:
    """Return (rows, cols) integer count for a Writer or Draw table.

    Writer: ``getColumns().getCount()`` is the first row's box count, so after a
    cell merge ``cols`` can be smaller than the real grid (A1:D1 on a 5x4 table
    reports 1). Cell addresses must come from ``getCellNames()``, not ``range(cols)``.
    Draw: ``cols`` is the real column count.
    """
    return int(table.getRows().getCount()), int(table.getColumns().getCount())


def check_table_band(band: Any, action: str, idx: int, axis_label: str) -> None:
    """Validate *idx* and last-member rules for inserting or deleting on *band*."""
    axis = "rows" if axis_label == "row" else "columns"
    count = int(band.getCount())
    if action == "insert":
        if idx > count:
            raise ValueError("index %d out of range (table has %d %s; use 0..%d)." % (idx, count, axis, count))
    else:
        if idx >= count:
            raise ValueError("index %d out of range (table has %d %s; use 0..%d)." % (idx, count, axis, count - 1))
        if count <= 1:
            raise ValueError(
                "Cannot remove the last %s of a table; to remove the whole table, use table_delete."
                % axis_label
            )


def edit_table_band(band: Any, action: str, idx: int, axis_label: str) -> None:
    """Insert or remove one row/column from a table's XTableRows or XTableColumns band."""
    check_table_band(band, action, idx, axis_label)
    if action == "insert":
        band.insertByIndex(idx, 1)
    else:
        band.removeByIndex(idx, 1)
