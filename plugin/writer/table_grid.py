# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer text-table lookup, grid geometry, and formula recalculation.

Tables by name, cell names from ``getCellNames()``, direct-parent nesting, the cells of a
row or column band, and ``TableFormulaRefresh`` / ``refresh_table_formulas`` for keeping
Writer cell formulas current across cell edits and Undo/Redo (skipped when the document
holds a Word ``TableFormula`` text field, or while Track Changes is recording). The table
tools (``specialized/tables.py``), ``apply_content`` (``apply_document_content.py``), and
the protection guard (``table_protection.py``) share these.
"""
from __future__ import annotations

from functools import partial
from typing import Any

from plugin.doc.compound_undo import add_undo_action, is_undo_locked
from plugin.doc.text_helpers import FAILED, iter_elements
from plugin.framework.errors import uno_read
from plugin.framework.i18n import _
from plugin.writer.range_copy import writer_cell_position  # range_copy and table_nesting also ship in LibrePy and must not import this module.
from plugin.writer.record_changes import is_recording_changes, record_changes
from plugin.writer.table_nesting import cell_hosted_table_names, table_parent_text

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


def is_table_cell(text_obj: Any) -> bool:
    """True when *text_obj* is a Writer table cell (``SwXCell``, ``sw/source/core/unocore/unotbl.cxx``)."""
    return text_obj is not None and uno_read(lambda: text_obj.getImplementationName(), "") == "SwXCell"


def has_refreshable_table_formula(doc: Any) -> bool:
    """True when *doc* has a Writer cell formula and no Word ``TableFormula`` text field.

    Word ``=SUM(...)`` / ``=IF(...)`` fields import as ``TextField.TableFormula``
    (``DomainMapper_Impl::handleFieldFormula``, ``sw/source/writerfilter/dmapper/DomainMapper_Impl.cxx``),
    which drops Word's ``\\#`` number format, and ``SwTableBox::GetValue``
    (``sw/source/core/fields/cellfml.cxx``) treats unparseable text (e.g. ``USD 1,200.00``)
    as 0. Because ``getTextFields().refresh()`` recalculates every field in the document,
    any ``TextField.TableFormula`` disqualifies refresh so Word totals stay intact.
    """
    for field in iter_elements(doc.getTextFields().createEnumeration()):
        if uno_read(lambda: field.supportsService("com.sun.star.text.TextField.TableFormula"), False):
            return False
    tables = text_tables(doc)
    for name in tables.getElementNames():
        table = uno_read(lambda: tables.getByName(name), FAILED)
        cell_names = FAILED if table is FAILED else uno_read(lambda: table.getCellNames(), FAILED)
        if cell_names is FAILED:
            continue
        for cell_name in cell_names:
            cell = uno_read(lambda: table.getCellByName(cell_name), FAILED)
            if cell is not FAILED and uno_read(lambda: cell.getType().value, None) == "FORMULA":
                return True
    return False


def _run_refresh(doc: Any) -> None:
    """Recalculate fields with Track Changes off so ``ChgTextToNum`` adds no Insert redline."""
    with record_changes(doc, False):
        doc.getTextFields().refresh()


def refresh_table_formulas(doc: Any) -> bool:
    """Recalculate Writer table formulas when *doc* has refreshable cell formulas.

    Writer has no side-effect-free table-only UNO recalculation call
    (``SwEditShell::UpdateTable`` moves/needs a view cursor in one table and records undo),
    so ``getTextFields().refresh()`` (``SwXTextFieldTypes::refresh`` ->
    ``DocumentFieldsManager::UpdateFields`` -> ``UpdateTableFields(nullptr)``) is called
    inside ``record_changes(doc, False)`` only when ``has_refreshable_table_formula`` is
    True, leaving unfixed date/time fields and Word ``TableFormula`` totals untouched.
    Returns True if refreshed.
    """
    if not has_refreshable_table_formula(doc):
        return False
    _run_refresh(doc)
    return True


class TableFormulaRefresh:
    """Recalculate Writer table formulas after a cell edit, and on Undo/Redo of that edit.

    Enter inside the edit's undo group, and call ``before_write`` right before the first
    write to a table cell. An edit that never calls ``before_write`` leaves the undo stack,
    Redo, and document fields alone. Also does nothing while Track Changes is recording
    (``ChgTextToNum`` in ``sw/source/core/table/swtable.cxx`` erases the old total and
    inserts the new one as a tracked insertion, so Reject All would empty the total) or
    when ``has_refreshable_table_formula(doc)`` is False.

    On the first ``before_write`` call, scans the document once and adds an undo-only action
    before the edit (Undo runs actions in reverse order, so the refresh runs after the cell
    edit is reverted). Later ``before_write`` calls are no-ops. A clean ``__exit__`` refreshes
    directly (with recording off) and adds a redo-only action so Redo refreshes after
    re-applying the edit. Undo and Redo callbacks re-check ``has_refreshable_table_formula``
    and run with recording off so a later Undo/Redo while Track Changes is on adds no redline.
    Class (not ``@contextmanager``) so PyUNO exceptions propagate unchanged.
    """

    _doc: Any
    _checked: bool
    _has_formula: bool
    _um: Any

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._checked = False
        self._has_formula = False
        self._um = None

    def __enter__(self) -> TableFormulaRefresh:
        return self

    def before_write(self, _ranges: Any = None) -> None:
        if self._checked:
            return
        self._checked = True
        if is_recording_changes(self._doc) or not has_refreshable_table_formula(self._doc):
            return
        self._has_formula = True
        um = uno_read(lambda: self._doc.getUndoManager(), None)
        if um is not None and not is_undo_locked(um):
            self._um = um
            add_undo_action(
                um,
                _("WriterAgent: Update table formulas"),
                on_undo=partial(refresh_table_formulas, self._doc),
            )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        if exc_type is not None or not self._has_formula:
            return
        _run_refresh(self._doc)
        if self._um is not None:
            add_undo_action(
                self._um,
                _("WriterAgent: Update table formulas"),
                on_redo=partial(refresh_table_formulas, self._doc),
            )
