# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer text-table lookup and grid geometry.

Tables by name, cell names from ``getCellNames()``, direct-parent nesting, and the cells
of a row or column band. The table tools (``specialized/tables.py``) and the protection
guard (``table_protection.py``) share these.
"""
from typing import Any

from plugin.doc.text_helpers import FAILED
from plugin.framework.errors import uno_read
from plugin.writer.range_copy import writer_cell_position  # range_copy and table_nesting also ship in LibrePy and must not import this module.
from plugin.writer.table_nesting import cell_hosted_table_names

# LibreOffice relative column-separator total (sw/inc/fmtclds.hxx / TableColumnSeparators).
_UNO_TABLE_COLUMN_SUM = 10000
# (cell name or None for a box covered by a vertical merge, left edge, right edge)
_Box = tuple[str | None, int, int]


def text_tables(doc: Any) -> Any:
    """The document's text-table collection (XNameAccess)."""
    return doc.getTextTables()


def get_table(doc: Any, name: str) -> Any:
    """Table by name, or a ValueError listing the available names."""
    tables = text_tables(doc)
    if not tables.hasByName(name):
        names = list(tables.getElementNames())
        listing = ", ".join(names) if names else "none"
        raise ValueError("No table named '%s'. Open tables (call table_list): %s." % (name, listing))
    return tables.getByName(name)


def writer_named_cells(table: Any) -> list[str]:
    """Address list from ``getCellNames()`` — not ``range(cols)`` from ``getColumns()``.

    ``getColumns()`` is the first row's box count (``SwXTableColumns::getCount``;
    the ``IsTableComplex`` guard above that return is commented out). After
    merging A1:D1 on a 5×4 table it reports 1, so a ``range(cols)`` walk would skip D2.
    SwXTextTable::getCellNames (sw/source/core/unocore/unotbl.cxx) returns an
    empty list itself for a table without a format and does not throw. Any other
    failure is raised so a delete guard does not treat it as "no nested tables".
    """
    return list(table.getCellNames())


def not_nested() -> dict[str, Any]:
    return {"is_nested": False, "parent_table": None, "parent_cell": None}


def writer_nesting(
    doc: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[str]]], dict[str, int]]:
    """One pass: child nesting, parent hosted-in-cells, and ``len(getCellNames())``.

    Direct parent only — a grandchild reports the mid table, not the outer.
    ``cell_count`` is counted here so ``table_list`` does not walk names twice.
    """
    tables = text_tables(doc)
    names = list(tables.getElementNames())
    child_nesting: dict[str, dict[str, Any]] = {}
    hosted: dict[str, dict[str, list[str]]] = {}
    cell_counts: dict[str, int] = {}

    for parent_name in names:
        parent = uno_read(lambda: tables.getByName(parent_name), FAILED)
        cell_names = FAILED if parent is FAILED else uno_read(lambda: parent.getCellNames(), FAILED)
        if cell_names is FAILED:
            continue
        cell_counts[parent_name] = len(cell_names)
        for cell_name in cell_names:
            cell = uno_read(lambda: parent.getCellByName(cell_name), FAILED)
            if cell is FAILED:
                continue
            children = cell_hosted_table_names(cell)
            if not children:
                continue
            hosted.setdefault(parent_name, {})[cell_name] = children
            for child_name in children:
                if child_name == parent_name:
                    continue
                child_nesting[child_name] = {
                    "is_nested": True,
                    "parent_table": parent_name,
                    "parent_cell": cell_name,
                }

    for name in names:
        child_nesting.setdefault(name, not_nested())
    return child_nesting, hosted, cell_counts


def table_parent_text(table: Any) -> Any:
    """Containing XText via the top-left cell's ``ParentText``.

    ``getAnchor().getText()`` is None for a text table: the table ``SwXTextRange`` constructor
    calls ``SetPositions``, whose ``InvalidateImpl`` clears ``m_pTableOrSectionFormat``, so
    ``SwXTextRange::getText`` (``sw/source/core/unocore/unoobj2.cxx``) skips
    ``sw::CreateParentXText`` and returns an empty reference.
    """
    return uno_read(lambda: table.getCellByPosition(0, 0).getPropertyValue("ParentText"), None)


def _table_parent(table: Any) -> dict[str, Any] | None:
    """Nesting from the top-left cell's ``ParentText``: ``not_nested()`` unless hosted in another cell.

    ``ParentText`` of the top-left cell is the containing XText: the body, a frame, a header
    or footer, or the host ``SwXCell`` (``SwXCell::getPropertyValue``, ``FN_UNO_PARENT_TEXT``
    in ``unotbl.cxx`` -> ``sw::CreateParentXText`` in ``unoobj2.cxx``). None means the table
    is nested or unreadable, and the caller does the cell walk to name the host.
    """
    parent = table_parent_text(table)
    if parent is None:
        return None
    return uno_read(
        lambda: None if parent.getImplementationName() == "SwXCell" else not_nested(),
        None,
    )


def nesting_for(doc: Any, table: Any, name: str) -> dict[str, Any]:
    """Direct-parent nesting dict for one table (full cell walk only for a table inside another table's cell)."""
    parent = _table_parent(table)
    if parent is not None:
        return parent
    return writer_nesting(doc)[0].get(name, not_nested())


def _column_edges(table: Any) -> list[list[int]]:
    """Per-row horizontal cell edges (0 .. _UNO_TABLE_COLUMN_SUM) from TableColumnSeparators."""
    rows = table.getRows()
    n_rows = int(rows.getCount())
    edges: list[list[int]] = []
    for r_idx in range(n_rows):
        seps = rows.getByIndex(r_idx).getPropertyValue("TableColumnSeparators")
        edges.append([0, *(int(s.Position) for s in seps), _UNO_TABLE_COLUMN_SUM])
    return edges


def column_grid(table: Any) -> list[list[_Box]]:
    """Per-row boxes ``(cell_name_or_None, left, right)`` from ``getCellNames()`` and separators."""
    names = writer_named_cells(table)
    if any("." in name for name in names):
        # Untracked removeByIndex refuses too: unotbl.cxx:SwXTableColumns::removeByIndex / lcl_EnsureTableNotComplex.
        raise ValueError(
            "LibreOffice cannot delete a column from this table because it has split cells; "
            "empty that column's cells with table_set_cell instead (addresses from table_get_cells)."
        )
    by_pos = {
        pos: name
        for name in names
        if (pos := writer_cell_position(name)) is not None
    }
    return [
        [
            (by_pos.get((c_idx, r_idx)), row_edges[c_idx], row_edges[c_idx + 1])
            for c_idx in range(len(row_edges) - 1)
        ]
        for r_idx, row_edges in enumerate(_column_edges(table))
    ]


def _column_band(grid: list[list[_Box]], idx: int) -> list[tuple[int, int]]:
    """Grid coordinates ``(row, col)`` in column *idx*, mirroring ``swnewtable.cxx`` (``lcl_SearchSelBox`` / ``ExpandColumnSelection``)."""
    if not grid or idx < 0 or idx >= len(grid[0]):
        return []
    _name, lo, hi = grid[0][idx]
    mid = (lo + hi) // 2
    first, last = lo, hi
    picked: set[tuple[int, int]] = set()
    for r_idx, row in enumerate(grid):
        for c_idx, (_box_name, left, right) in enumerate(row):
            if right <= lo:
                continue
            hit = (
                (left >= lo or right >= mid or right - lo > lo - left)
                if right <= hi
                else (left <= mid or right - hi < hi - left)
            )
            if hit:
                picked.add((r_idx, c_idx))
                first = min(first, left)
                last = max(last, right)
            if right >= hi:
                break
    for r_idx, row in enumerate(grid):
        for c_idx, (_box_name, left, right) in enumerate(row):
            # 1-unit slack accounts for rounding of relative TableColumnSeparators positions.
            if left >= first - 1 and right <= last + 1:
                picked.add((r_idx, c_idx))
    return sorted(picked)


def _column_band_cells(table: Any, idx: int) -> list[str]:
    """Cell names in column *idx*."""
    grid = column_grid(table)
    return [
        name
        for row, col in _column_band(grid, idx)
        if (name := grid[row][col][0]) is not None
    ]


def band_cell_names(table: Any, axis: str, idx: int) -> list[str]:
    """Cell names in row or column *idx* of *table*."""
    if axis == "column":
        return _column_band_cells(table, idx)
    positions = {
        name: pos
        for name in writer_named_cells(table)
        if (pos := writer_cell_position(name)) is not None
    }
    in_row = [(pos[0], name) for name, pos in positions.items() if pos[1] == idx]
    in_row.sort()
    return [name for _col, name in in_row]


def row_spanning_cells(table: Any, idx: int) -> list[tuple[str, int]]:
    """Cells starting in row *idx* whose RowSpan exceeds 1, left to right, with that span."""
    spans = [
        (name, int(table.getCellByName(name).getPropertyValue("RowSpan")))
        for name in band_cell_names(table, "row", idx)
    ]
    return [(name, span) for name, span in spans if span > 1]


def _column_span(grid: list[list[_Box]], left: int, right: int) -> int:
    """Number of table columns spanned by ``[left, right]`` across all rows' separators."""
    seps = sorted({right_edge for row in grid for _name, _left, right_edge in row[:-1]})
    count = 1
    last = left
    for p in seps:
        if last + 1 < p < right - 1:
            count += 1
            last = p
    return count


def wide_box(grid: list[list[_Box]], idx: int) -> tuple[int, int, int, int] | None:
    """Widest merged box in column *idx*: ``(row, col, span, doomed_columns)``, or None.

    Covered boxes (``name is None`` from a vertical merge) are included when checking
    whether a row has multiple boxes in the band or contributes to the doomed span,
    because ``SwDoc::DeleteCol`` expands across them too; the reported cell is the
    widest named cell in the band.

    ``SwXTableColumns::removeByIndex`` (``sw/source/core/unocore/unotbl.cxx``) calls
    ``SwDoc::DeleteCol`` (``sw/source/core/docnode/ndtbl.cxx``), which expands the
    selection across any wider cell; a full-width row makes LibreOffice delete the whole table.
    """
    band = _column_band(grid, idx)
    rows = [row for row, _col in band]
    if len(set(rows)) == len(rows):
        return None
    named = [(row, col) for row, col in band if grid[row][col][0] is not None]
    spans = [
        (_column_span(grid, grid[row][col][1], grid[row][col][2]), row, col)
        for row, col in named
    ]
    span, row, col = max(spans, key=lambda item: item[0])
    left_min = min(grid[r][c][1] for r, c in band)
    right_max = max(grid[r][c][2] for r, c in band)
    doomed = _column_span(grid, left_min, right_max)
    return row, col, span, doomed
