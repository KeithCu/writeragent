# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer text-table lookup, grid geometry, and formula recalculation.

Tables by name, cell names from ``getCellNames()``, direct-parent nesting, the cells of a
row or column band, ``TableFormulaRefresh`` / ``refresh_table_formulas`` for keeping
Writer cell formulas current across cell edits and Undo/Redo (skipped when the document
holds a Word ``TableFormula`` text field, or while Track Changes is recording), and
snapshot / repair of formula ranges after an untracked row or column delete. The table
tools (``specialized/tables.py``), ``apply_content`` (``apply_document_content.py``), and
the protection guard (``table_protection.py``) share these.
"""
from __future__ import annotations

import re
from functools import partial
from typing import Any, NamedTuple

from plugin.doc.compound_undo import add_undo_action, is_undo_locked
from plugin.doc.text_helpers import FAILED, cell_paragraphs, iter_elements
from plugin.framework.errors import uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import supports_service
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


# ``<B2>``, ``<B2:B4>``, ``<Table1.B2:B4>``. Word TableFormula Content wraps the same
# refs as ``sum (<B2:B4>)`` (SwTableFormula, sw/source/core/fields/cellfml.cxx).
_FORMULA_REF_RE = re.compile(r"<([^<>]+)>")
_CELL_NAME_RE = re.compile(r"^([A-Za-z]+[0-9]+(?:\.[0-9]+\.[0-9]+)*)$")
_TABLE_FORMULA_SERVICE = "com.sun.star.text.TextField.TableFormula"


class TableFormulaSnap(NamedTuple):
    """One formula cell or Word TableFormula field captured before a band delete."""

    table: str
    cell: str
    text: str
    word_field: bool
    display: str


def writer_cell_name(col: int, row: int) -> str:
    """Writer A1 name for 0-based *col*/*row* (``sw_GetCellName``, ``unotbl.cxx``).

    Column letters are base 52 (``sw_GetTableBoxColStr``, ``sw/source/core/table/swtable.cxx``):
    A–Z, then a–z, then AA….
    """
    letters: list[str] = []
    n_col = col
    while True:
        n_calc = n_col % 52
        letters.append(chr(ord("a") - 26 + n_calc) if n_calc >= 26 else chr(ord("A") + n_calc))
        n_col -= n_calc
        if n_col == 0:
            break
        n_col = n_col // 52 - 1
    return "".join(reversed(letters)) + str(row + 1)


def _cell_table_formula_field(cell: Any) -> Any | None:
    """The Word ``TableFormula`` field in *cell*, or None."""
    for para in cell_paragraphs(cell):
        for portion in iter_elements(para.createEnumeration()):
            if uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") != "TextField":
                continue
            field = uno_read(lambda: portion.getPropertyValue("TextField"), None)
            if field is not None and supports_service(field, _TABLE_FORMULA_SERVICE):
                return field
    return None


def snapshot_table_formulas(doc: Any) -> list[TableFormulaSnap]:
    """Capture every Writer cell formula and Word TableFormula field in *doc*.

    An empty list means a later band delete has no formula work: LibreOffice
    already shifts intact refs, and a table with no formulas needs no extra undo.
    """
    snaps: list[TableFormulaSnap] = []
    tables = text_tables(doc)
    for table_name in tables.getElementNames():
        table = uno_read(lambda: tables.getByName(table_name), FAILED)
        cell_names = FAILED if table is FAILED else uno_read(lambda: table.getCellNames(), FAILED)
        if cell_names is FAILED:
            continue
        for cell_name in cell_names:
            cell = uno_read(lambda: table.getCellByName(cell_name), FAILED)
            if cell is FAILED:
                continue
            if uno_read(lambda: cell.getType().value, None) == "FORMULA":
                snaps.append(
                    TableFormulaSnap(table_name, cell_name, str(cell.getFormula()), False, str(cell.getString()))
                )
                continue
            field = uno_read(lambda: _cell_table_formula_field(cell), None)
            if field is not None:
                snaps.append(
                    TableFormulaSnap(table_name, cell_name, str(field.Content), True, str(cell.getString()))
                )
    return snaps


def _split_table_cell(token: str) -> tuple[str, str] | None:
    """``(table or "", cell)`` for ``Table.B2`` or ``B2``; None when *token* is not a cell ref."""
    token = token.strip()
    if _CELL_NAME_RE.match(token):
        return "", token
    dot = token.rfind(".")
    if dot <= 0:
        return None
    table, cell = token[:dot], token[dot + 1 :]
    if not table or _CELL_NAME_RE.match(cell) is None:
        return None
    return table, cell


def _shift_coord(col: int, row: int, axis: str, deleted: int) -> tuple[int, int] | None:
    """Cell coordinates after deleting *deleted* on *axis*, or None when that cell is gone."""
    if axis == "row":
        if row == deleted:
            return None
        return col, row - 1 if row > deleted else row
    if col == deleted:
        return None
    return (col - 1 if col > deleted else col), row


def _shrink_range(
    start: tuple[int, int],
    end: tuple[int, int],
    axis: str,
    deleted: int,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Move a range end that sat on the deleted band to the nearest cell still in the range."""
    s_col, s_row = start
    e_col, e_row = end
    if axis == "row":
        lo, hi = min(s_row, e_row), max(s_row, e_row)
        if deleted < lo or deleted > hi:
            return start, end
        if lo == hi:
            return None
        if deleted == lo:
            if s_row == lo:
                s_row += 1
            if e_row == lo:
                e_row += 1
        elif deleted == hi:
            if s_row == hi:
                s_row -= 1
            if e_row == hi:
                e_row -= 1
        return (s_col, s_row), (e_col, e_row)
    lo, hi = min(s_col, e_col), max(s_col, e_col)
    if deleted < lo or deleted > hi:
        return start, end
    if lo == hi:
        return None
    if deleted == lo:
        if s_col == lo:
            s_col += 1
        if e_col == lo:
            e_col += 1
    elif deleted == hi:
        if s_col == hi:
            s_col -= 1
        if e_col == hi:
            e_col -= 1
    return (s_col, s_row), (e_col, e_row)


def rewrite_formula_for_band_delete(
    formula: str,
    host_table: str,
    edited_table: str,
    axis: str,
    deleted: int,
) -> tuple[str, bool]:
    """Rewrite *formula* after deleting *deleted* on *axis* of *edited_table*.

    Returns ``(new_formula, broken)``. *broken* is True when a ref named the
    deleted cell alone or a range with nothing left; the caller then keeps
    LibreOffice's ``?`` formula (``SwTableFormula::PtrToBoxNms``, cellfml.cxx).
    """
    broken = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal broken
        raw = match.group(1)
        if ":" in raw:
            left, right = raw.split(":", 1)
            start_parts = _split_table_cell(left)
            end_parts = _split_table_cell(right)
            if start_parts is None or end_parts is None:
                return match.group(0)
            start_table, start_cell = start_parts
            end_table, end_cell = end_parts
            ref_table = start_table or end_table or host_table
            if ref_table != edited_table:
                return match.group(0)
            start_pos = writer_cell_position(start_cell)
            end_pos = writer_cell_position(end_cell)
            if start_pos is None or end_pos is None:
                return match.group(0)
            shrunk = _shrink_range(start_pos, end_pos, axis, deleted)
            if shrunk is None:
                broken = True
                return match.group(0)
            new_start = _shift_coord(shrunk[0][0], shrunk[0][1], axis, deleted)
            new_end = _shift_coord(shrunk[1][0], shrunk[1][1], axis, deleted)
            if new_start is None or new_end is None:
                broken = True
                return match.group(0)
            start_name = writer_cell_name(*new_start)
            end_name = writer_cell_name(*new_end)
            start_txt = "%s.%s" % (start_table, start_name) if start_table else start_name
            end_txt = "%s.%s" % (end_table, end_name) if end_table else end_name
            return "<%s:%s>" % (start_txt, end_txt)
        parts = _split_table_cell(raw)
        if parts is None:
            return match.group(0)
        ref_table, cell = parts
        if (ref_table or host_table) != edited_table:
            return match.group(0)
        pos = writer_cell_position(cell)
        if pos is None:
            return match.group(0)
        shifted = _shift_coord(pos[0], pos[1], axis, deleted)
        if shifted is None:
            broken = True
            return match.group(0)
        name = writer_cell_name(*shifted)
        return "<%s.%s>" % (ref_table, name) if ref_table else "<%s>" % name

    return _FORMULA_REF_RE.sub(_replace, formula), broken


def _word_formula_to_cell(content: str) -> str:
    """Word TableFormula Content ``sum (<B2:B3>)`` as a Writer cell formula ``sum <B2:B3>``."""
    return content.replace("(<", "<").replace(">)", ">")


def _shifted_host_cell(cell: str, axis: str, deleted: int) -> str | None:
    pos = writer_cell_position(cell)
    if pos is None:
        return cell
    shifted = _shift_coord(pos[0], pos[1], axis, deleted)
    if shifted is None:
        return None
    return writer_cell_name(*shifted)


def _current_formula_text(cell: Any, word_field: bool) -> str:
    if word_field:
        field = _cell_table_formula_field(cell)
        return str(field.Content) if field is not None else str(cell.getString())
    return str(cell.getFormula())


def _drop_text_after_table_formula(cell: Any) -> None:
    """Remove text runs that sit after a Word TableFormula field in *cell*."""
    doomed: list[Any] = []
    for para in cell_paragraphs(cell):
        seen_field = False
        for portion in iter_elements(para.createEnumeration()):
            kind = uno_read(lambda: portion.getPropertyValue("TextPortionType"), "")
            if kind == "TextField":
                field = uno_read(lambda: portion.getPropertyValue("TextField"), None)
                if field is not None and supports_service(field, _TABLE_FORMULA_SERVICE):
                    seen_field = True
                continue
            if seen_field and kind == "Text" and str(portion.getString()):
                doomed.append(portion)
    for portion in reversed(doomed):
        cell.createTextCursorByRange(portion).setString("")


def restore_table_formulas(doc: Any, snaps: list[TableFormulaSnap]) -> None:
    """Write snapshotted formulas back after Undo has restored the deleted band.

    Undo of the delete group first reverts the post-delete ``setFormula`` calls, which
    puts ``?`` back into a cross-table range, and only then restores the row or column.
    LibreOffice does not rebuild that ``?`` into the original cell name. Undo of a Word
    ``setString("")`` / ``setFormula`` repair puts the TableFormula field back and leaves
    the repaired total as a trailing text run, so this runs as the undo of an action
    recorded before the delete.
    """
    tables = text_tables(doc)
    for snap in snaps:
        table = uno_read(lambda: tables.getByName(snap.table), FAILED)
        if table is FAILED:
            continue
        cell = uno_read(lambda: table.getCellByName(snap.cell), FAILED)
        if cell is FAILED:
            continue
        if snap.word_field:
            field = uno_read(lambda: _cell_table_formula_field(cell), None)
            if field is not None and str(field.Content) != snap.text:
                field.Content = snap.text
            if field is not None and str(cell.getString()) != snap.display:
                _drop_text_after_table_formula(cell)
            continue
        if uno_read(lambda: cell.getType().value, None) == "FORMULA" and str(cell.getFormula()) != snap.text:
            cell.setFormula(snap.text)
    refresh_table_formulas(doc)


def begin_formula_band_delete_undo(doc: Any, snaps: list[TableFormulaSnap]) -> None:
    """Record an undo-only restore of *snaps*, to be added before the band delete."""
    if not snaps:
        return
    um = uno_read(lambda: doc.getUndoManager(), None)
    if um is None or is_undo_locked(um):
        return
    add_undo_action(
        um,
        _("WriterAgent: Update table formulas"),
        on_undo=partial(restore_table_formulas, doc, snaps),
    )


def repair_table_formulas_after_band_delete(
    doc: Any,
    edited_table: str,
    axis: str,
    deleted: int,
    snaps: list[TableFormulaSnap],
) -> list[str]:
    """Rewrite formula ranges whose first or last cell went with the deleted band.

    LibreOffice writes ``?`` when that end box is gone, so a total ``sum <B2:B4>``
    becomes ``sum <?:B3>`` or ``sum <B2:?>``. The snapshot is taken before the
    delete; this runs after it, still inside the delete's undo group. A Word
    TableFormula field is rewritten by clearing the cell and writing a native
    formula so the displayed total updates without ``getTextFields().refresh()``,
    which would recalculate every field. Unrepairable refs keep LibreOffice's
    result and produce a warning that names the cell and its formula.
    """
    if not snaps:
        return []
    warnings: list[str] = []
    tables = text_tables(doc)
    axis_word = "row" if axis == "row" else "column"
    for snap in snaps:
        host_cell = snap.cell
        if snap.table == edited_table:
            shifted = _shifted_host_cell(snap.cell, axis, deleted)
            if shifted is None:
                continue
            host_cell = shifted
        new_text, broken = rewrite_formula_for_band_delete(
            snap.text, snap.table, edited_table, axis, deleted
        )
        table = tables.getByName(snap.table)
        cell = table.getCellByName(host_cell)
        if broken:
            leftover = _current_formula_text(cell, snap.word_field)
            warnings.append(
                _(
                    "Cell %s of table '%s' still has formula '%s' after deleting that %s."
                )
                % (host_cell, snap.table, leftover, axis_word)
            )
            continue
        if snap.word_field:
            native = _word_formula_to_cell(new_text)
            current = _current_formula_text(cell, True)
            if _word_formula_to_cell(current) == native and "?" not in current:
                continue
            cell.setString("")
            cell.setFormula(native)
            continue
        if str(cell.getFormula()) != new_text:
            cell.setFormula(new_text)
    return warnings


def _range_excludes_inserted_band(
    formula: str,
    host_table: str,
    edited_table: str,
    axis: str,
    inserted: int,
) -> str | None:
    """A range in *formula* that ends immediately before the inserted band, or None."""
    for match in _FORMULA_REF_RE.finditer(formula):
        raw = match.group(1)
        if ":" not in raw:
            continue
        left, right = raw.split(":", 1)
        start_parts = _split_table_cell(left)
        end_parts = _split_table_cell(right)
        if start_parts is None or end_parts is None:
            continue
        start_table, start_cell = start_parts
        end_table, end_cell = end_parts
        if (start_table or end_table or host_table) != edited_table:
            continue
        start_pos = writer_cell_position(start_cell)
        end_pos = writer_cell_position(end_cell)
        if start_pos is None or end_pos is None:
            continue
        if axis == "row":
            hi = max(start_pos[1], end_pos[1])
        else:
            hi = max(start_pos[0], end_pos[0])
        if hi == inserted - 1:
            return match.group(0)
    return None


def band_insert_formula_notes(doc: Any, edited_table: str, axis: str, inserted: int) -> list[str]:
    """Notes when a band inserted just past a formula range is not part of that range.

    LibreOffice leaves ``sum <B2:B4>`` unchanged when a row is inserted immediately
    above the total, which is the usual way to add an item. The note lets the
    model widen the range.
    """
    notes: list[str] = []
    band_word = "row" if axis == "row" else "column"
    band_label = str(inserted + 1) if axis == "row" else writer_cell_name(inserted, 0)[:-1]
    for snap in snapshot_table_formulas(doc):
        host_pos = writer_cell_position(snap.cell)
        if snap.table == edited_table and host_pos is not None:
            host_idx = host_pos[1] if axis == "row" else host_pos[0]
            if host_idx <= inserted:
                continue
        range_txt = _range_excludes_inserted_band(
            snap.text, snap.table, edited_table, axis, inserted
        )
        if range_txt is None:
            continue
        notes.append(
            _(
                "Cell %s of table '%s' uses %s and doesn't include the new %s %s."
            )
            % (snap.cell, snap.table, range_txt, band_word, band_label)
        )
    return notes
