# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer text-table lookup, grid geometry, and formula recalculation.

Tables by name, cell names from ``getCellNames()``, direct-parent nesting, the cells of a
row or column band, ``TableFormulaRefresh`` / ``refresh_table_formulas`` for keeping
Writer cell formulas current across cell edits and Undo/Redo (skipped when the document
holds a Word ``TableFormula`` text field, or while Track Changes is recording), and
repair of formula ranges that would lose an end on an untracked row or column delete,
``bind_other_table_formulas`` so insert, merge, and split convert other tables' native
formulas to box pointers (delete does the same conversion inside
``prepare_formulas_for_band_delete``), a protected-box check of the deleted row itself
before an untracked row delete, and notes when an insert leaves a sum range short of
the new band. The table
tools (``specialized/tables.py``), ``apply_content`` (``apply_document_content.py``), and
the protection guard (``table_protection.py``) share these.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import partial
from typing import Any, NamedTuple

from com.sun.star.util import NotNumericException

from plugin.doc.compound_undo import UndoLock, add_undo_action, unlocked_undo_manager
from plugin.doc.text_helpers import FAILED, iter_elements
from plugin.doc.visual_helpers import flush_writer_layout
from plugin.framework.errors import uno_read
from plugin.framework.i18n import _
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import supports_service
from plugin.writer.edit_locks import plain_text_blockers
from plugin.writer.range_copy import writer_cell_name, writer_cell_position  # range_copy and table_nesting also ship in LibrePy and must not import this module.
from plugin.writer.record_changes import is_recording_changes, record_changes
from plugin.writer.table_nesting import cell_hosted_table_names, table_parent_text

# LibreOffice relative column-separator total (sw/inc/fmtclds.hxx / TableColumnSeparators).
_UNO_TABLE_COLUMN_SUM = 10000
# (cell name or None for a box covered by a vertical merge, left edge, right edge)
_Box = tuple[str | None, int, int]
_TABLE_FORMULA_SERVICE = "com.sun.star.text.TextField.TableFormula"
# ``<B2>``, ``<B2:B4>``, ``<Table1.B2:B4>``. Word TableFormula Content wraps the same
# refs as ``sum (<B2:B4>)`` (SwTableFormula, sw/source/core/fields/cellfml.cxx).
_FORMULA_REF_RE = re.compile(r"<([^<>]+)>")
_CELL_NAME_RE = re.compile(r"^([A-Za-z]+[0-9]+(?:\.[0-9]+\.[0-9]+)*)$")
_INSERT_NOTE_CELL_CAP = 8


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


def _table_boxes(table: Any) -> list[list[_Box]]:
    """Per-row boxes ``(cell_name_or_None, left, right)`` from ``getCellNames()`` and separators."""
    by_pos = {
        pos: name
        for name in writer_named_cells(table)
        if (pos := writer_cell_position(name)) is not None
    }
    return [
        [
            (by_pos.get((c_idx, r_idx)), row_edges[c_idx], row_edges[c_idx + 1])
            for c_idx in range(len(row_edges) - 1)
        ]
        for r_idx, row_edges in enumerate(_column_edges(table))
    ]


def column_grid(table: Any) -> list[list[_Box]]:
    """Per-row boxes ``(cell_name_or_None, left, right)`` from ``getCellNames()`` and separators."""
    names = writer_named_cells(table)
    if any("." in name for name in names):
        # Untracked removeByIndex refuses too: unotbl.cxx:SwXTableColumns::removeByIndex / lcl_EnsureTableNotComplex.
        raise ValueError(
            "LibreOffice cannot delete a column from this table because it has split cells; "
            "empty that column's cells with table_set_cell instead (addresses from table_get_cells)."
        )
    return _table_boxes(table)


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


def band_cell_names(table: Any, axis: str, idx: int) -> list[str]:
    """Cell names in row or column *idx* of *table*."""
    if axis == "column":
        grid = column_grid(table)
        return [
            name
            for row, col in _column_band(grid, idx)
            if (name := grid[row][col][0]) is not None
        ]
    in_row = sorted(
        (pos[0], name)
        for name in writer_named_cells(table)
        if (pos := writer_cell_position(name)) is not None and pos[1] == idx
    )
    return [name for _col, name in in_row]


def row_spanning_cells(table: Any, idx: int) -> list[tuple[str, int]]:
    """Cells starting in row *idx* whose RowSpan exceeds 1, left to right, with that span."""
    spans = [
        (name, int(table.getCellByName(name).getPropertyValue("RowSpan")))
        for name in band_cell_names(table, "row", idx)
    ]
    return [(name, span) for name, span in spans if span > 1]


def merge_block_cell_names(table: Any, first: str, last: str) -> list[str]:
    """Cell names in the rectangular block LibreOffice merges for *first*:*last*.

    Mirrors ``SwTable::CollectBoxSelection`` (``sw/source/core/table/swnewtable.cxx``):
    horizontal bounds ``lo``/``hi`` come from the two corner boxes and stay fixed while
    ``r1`` grows across vertically merged ``RowSpan`` boxes. Any box overlapping
    ``[lo, hi]`` is included (with 1-unit slack for separator rounding), and covered
    boxes omitted from ``getCellNames()`` are named via ``writer_cell_name`` so
    ``edit_lock`` checks their ``IsProtected`` flag too.
    """
    p1 = writer_cell_position(first)
    p2 = writer_cell_position(last)
    if p1 is None or p2 is None:
        return [first, last]
    grid = _table_boxes(table)
    if (
        p1[1] >= len(grid)
        or p2[1] >= len(grid)
        or p1[0] >= len(grid[p1[1]])
        or p2[0] >= len(grid[p2[1]])
    ):
        return [first, last]
    r0, r1 = min(p1[1], p2[1]), max(p1[1], p2[1])
    _n1, l1, ri1 = grid[p1[1]][p1[0]]
    _n2, l2, ri2 = grid[p2[1]][p2[0]]
    lo, hi = min(l1, l2), max(ri1, ri2)
    names: list[str] = []
    r_idx = r0
    while r_idx <= r1:
        for c_idx, (box_name, left, right) in enumerate(grid[r_idx]):
            # 1-unit slack accounts for rounding of relative TableColumnSeparators positions.
            if right <= lo + 1 or left >= hi - 1:
                continue
            cell_name = box_name or writer_cell_name(c_idx, r_idx)
            names.append(cell_name)
            span = int(table.getCellByName(cell_name).getPropertyValue("RowSpan"))
            if span > 1 and r_idx + span - 1 > r1:
                r1 = min(len(grid) - 1, r_idx + span - 1)
            elif span < -1 and r_idx - span - 1 > r1:
                r1 = min(len(grid) - 1, r_idx - span - 1)
        r_idx += 1
    return names


def protected_merge_covers_band(table: Any, idx: int) -> bool:
    """True when a box of row *idx* is protected, including a box covered by a vertical merge.

    ``SwDoc::DeleteRow`` refuses when ``HasProtectedCells`` finds a protected box in the
    deleted row itself (``sw/source/core/docnode/ndtbl.cxx``,
    ``sw/source/core/frmedt/tblsel.cxx``). ``getCellNames()`` omits covered boxes, so
    ``edit_lock`` never sees them; ``getCellByName`` still returns a covered box
    (``SwXTextTable::getSwCellByName`` -> ``GetTableBox``,
    ``sw/source/core/unocore/unotbl.cxx``). Protecting after the merge leaves the
    covered box unprotected (``SwXCell::setPropertyValue`` -> ``ClaimFrameFormat``,
    ``unotbl.cxx``), and LibreOffice then deletes that row.
    """
    n_boxes = len(_column_edges(table)[idx]) - 1
    for col in range(n_boxes):
        if table.getCellByName(writer_cell_name(col, idx)).getPropertyValue("IsProtected"):
            return True
    return False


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
    for _field in _iter_table_formula_fields(doc):
        return False
    for _table_name, _cell_name, _cell in _iter_native_formula_cells(doc):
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
        if (um := unlocked_undo_manager(self._doc)) is not None:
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


def _cell_by_name(doc: Any, table_name: str, cell_name: str) -> Any:
    table = uno_read(lambda: text_tables(doc).getByName(table_name), None)
    if table is None:
        return None
    return uno_read(lambda: table.getCellByName(cell_name), None)


def _cell_location(cell: Any) -> tuple[str, str]:
    cell_name = str(cell.CellName)
    table_name = str(cell.createTextCursor().getPropertyValue("TextTable").getName())
    return table_name, cell_name


def parse_cell_number(doc: Any, uno_ctx: Any, fmt_key: int, text: str) -> float | None:
    """Parse *text* under *fmt_key* when LibreOffice formats that number back to *text* verbatim.

    The round-trip check refuses inputs that the cell format would round, rescale (``15`` in
    ``0%`` -> ``1500%``), or swap currency symbols on.
    """
    if fmt_key < 0 or not text:
        return None
    raw_ctx = unwrap_uno(uno_ctx)
    formatter = raw_ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.util.NumberFormatter", raw_ctx
    )
    # attachNumberFormatsSupplier is called on the formatter, so a guarded doc proxy is not unwrapped automatically.
    formatter.attachNumberFormatsSupplier(unwrap_uno(doc))
    try:
        value = float(formatter.convertStringToNumber(fmt_key, text))
    except NotNumericException:
        return None
    if formatter.convertNumberToString(fmt_key, value) != text:
        return None
    return value


@dataclass
class CellValueBackup:
    """Keep a VALUE cell's NumberFormat when numeric, and restore VALUE/FORMULA state on Undo/Redo.

    An in-place text replace leaves ``RES_BOXATR_VALUE`` and ``RES_BOXATR_FORMULA`` intact, so
    an ``.odt`` reload would revert to the old number or formula; rewriting the whole cell
    through this helper updates or clears those box attributes cleanly.

    ``sw_setString`` (``sw/source/core/unocore/unotbl.cxx:680``) clears ``RES_BOXATR_FORMULA``,
    ``RES_BOXATR_VALUE``, and resets ``RES_BOXATR_FORMAT`` without recording Undo. ``sw_setValue``
    (``unotbl.cxx:698``) calls ``sw_setString`` before ``SetTableBoxFormulaAttrs``, so its own
    ``SwUndoTableNumFormat`` duplicates cell text on Undo. Wrapping an exact write in ``UndoLock``
    and pairing ``record_undo()`` before the write with a redo-only action after it keeps Undo
    and Redo exact for both ``table_set_cell`` and ``apply_content``.

    When the cell holds paragraph-anchored objects or multiple paragraphs, neither
    ``sw_setValue`` nor unrecorded ``sw_setString`` can restore it accurately, so ``write`` falls
    back to a recorded ``cell.setString(text)`` with no ``UndoLock``.
    """

    _doc: Any
    _table_name: str
    _cell_name: str
    cell_type: str
    fmt_key: int
    _value: float
    _formula: str
    before_text: str
    _exact_restore: bool
    _applied: bool = False
    _undo_recorded: bool = False
    _new_type: str = "TEXT"
    _new_value: float = 0.0
    _new_text: str = ""

    @classmethod
    def capture(
        cls,
        doc: Any,
        cell: Any,
        *,
        table_name: str = "",
        cell_name: str = "",
    ) -> CellValueBackup | None:
        """Snapshot a VALUE or FORMULA cell, or return None if it is not one."""
        cell_type = uno_read(lambda: cell.getType().value, None)
        if cell_type not in ("VALUE", "FORMULA"):
            return None
        if not table_name or not cell_name:
            table_name, cell_name = _cell_location(cell)
        fmt_key = int(cell.getPropertyValue("NumberFormat"))
        value = float(cell.getValue()) if cell_type == "VALUE" else 0.0
        formula = str(cell.getFormula()) if cell_type == "FORMULA" else ""
        before_text = str(cell.getString())
        exact_restore = not plain_text_blockers(doc, cell, include_paragraph_anchored=True)
        return cls(
            doc,
            table_name,
            cell_name,
            cell_type=cell_type,
            fmt_key=fmt_key,
            _value=value,
            _formula=formula,
            before_text=before_text,
            _exact_restore=exact_restore,
        )

    def text_changed(self, cell: Any) -> bool:
        """True when *cell*'s visible text now differs from the snapshot."""
        return str(cell.getString()) != self.before_text

    def _apply(
        self,
        cell_type: str,
        value: float,
        text: str,
        formula: str = "",
        cell: Any = None,
    ) -> None:
        """Apply a cell's type, content, and (for VALUE/FORMULA) NumberFormat.

        Pass *cell* for the forward write so a live cell proxy is updated directly; omit it on
        Undo/Redo to look the cell up by table and cell name. Setting ``NumberFormat`` after the
        value or formula avoids ``SwTableBoxFormat::BoxAttributeChanged``
        (``sw/source/core/table/swtable.cxx``, tdf#131025) dropping a built-in format when the
        cell still holds non-numeric text.
        """
        if cell is None:
            cell = _cell_by_name(self._doc, self._table_name, self._cell_name)
            if cell is None:
                return
        with record_changes(self._doc, False):
            if cell_type == "FORMULA":
                cell.setFormula(formula)
            elif cell_type == "VALUE":
                cell.setValue(value)
            else:
                cell.setString(text)
            if cell_type in ("FORMULA", "VALUE") and self.fmt_key >= 0:
                cell.setPropertyValue("NumberFormat", self.fmt_key)

    def record_undo(self) -> None:
        """Register an undo-only restore action before the cell write mutates the cell."""
        if self._undo_recorded:
            return
        self._undo_recorded = True
        if (um := unlocked_undo_manager(self._doc)) is not None:
            add_undo_action(
                um,
                _("WriterAgent: Restore table cell"),
                on_undo=self._restore,
            )

    def _restore(self) -> None:
        if self._applied:
            self._apply(self.cell_type, self._value, self.before_text, self._formula)

    def _reapply(self) -> None:
        self._apply(self._new_type, self._new_value, self._new_text)

    def write(self, uno_ctx: Any, cell: Any, text: str) -> bool:
        """Write *text* as a formatted value when exact and safe, else as plain text.

        Call ``record_undo()`` before the write (and any preceding in-place text replace);
        this method registers the matching redo-only action. Returns True when the cell kept
        ``VALUE`` type and its ``NumberFormat``, False when it was reset to ``TEXT``.
        """
        if not (
            self._exact_restore
            and not plain_text_blockers(self._doc, cell, include_paragraph_anchored=True)
        ):
            # Recorded setString keeps Undo able to restore the text plus any paragraph-anchored
            # objects or extra paragraphs; the cell remains plain text on Undo.
            cell.setString(text)
            return False
        parsed = (
            parse_cell_number(self._doc, uno_ctx, self.fmt_key, text)
            if self.cell_type == "VALUE"
            else None
        )
        kept = parsed is not None
        self._new_type = "VALUE" if kept else "TEXT"
        self._new_value = 0.0 if parsed is None else parsed
        self._new_text = text
        with UndoLock(self._doc):
            self._apply(self._new_type, self._new_value, self._new_text, cell=cell)
        self._applied = True
        if (um := unlocked_undo_manager(self._doc)) is not None:
            add_undo_action(
                um,
                _("WriterAgent: Restore table cell"),
                on_redo=self._reapply,
            )
        return kept


def _iter_table_formula_fields(doc: Any) -> Any:
    """Word ``TableFormula`` fields in *doc*, from one ``getTextFields()`` pass."""
    for field in iter_elements(doc.getTextFields().createEnumeration()):
        if supports_service(field, _TABLE_FORMULA_SERVICE):
            yield field


def _iter_native_formula_cells(doc: Any) -> Any:
    """``(table_name, cell_name, cell)`` for every Writer FORMULA cell in *doc*."""
    tables = text_tables(doc)
    for table_name in tables.getElementNames():
        table = uno_read(lambda: tables.getByName(table_name), FAILED)
        cell_names = FAILED if table is FAILED else uno_read(lambda: table.getCellNames(), FAILED)
        if cell_names is FAILED:
            continue
        for cell_name in cell_names:
            cell = uno_read(lambda: table.getCellByName(cell_name), FAILED)
            if cell is not FAILED and uno_read(lambda: cell.getType().value, None) == "FORMULA":
                yield table_name, cell_name, cell


def _word_field_host(field: Any) -> tuple[str, str, Any] | None:
    """``(table name, cell name, cell)`` for a TableFormula field anchored in a table cell."""
    anchor = field.getAnchor()
    cell = uno_read(lambda: anchor.getPropertyValue("Cell"), None)
    table = uno_read(lambda: anchor.getPropertyValue("TextTable"), None)
    if cell is None or table is None:
        return None
    return str(table.getName()), str(cell.CellName), cell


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


def _parse_formula_ref(raw: str) -> tuple[tuple[str, str], tuple[str, str] | None] | None:
    """``((table, cell), None)`` or ``((table, start), (table, end))``; None when *raw* is not a cell ref."""
    if ":" in raw:
        left, right = raw.split(":", 1)
        start_parts = _split_table_cell(left)
        end_parts = _split_table_cell(right)
        if start_parts is None or end_parts is None:
            return None
        return start_parts, end_parts
    parts = _split_table_cell(raw)
    if parts is None:
        return None
    return parts, None


def _ref_table(parts: tuple[str, str], host_table: str) -> str:
    return parts[0] or host_table


def _formula_refers_to(formula: str, host_table: str, target_tables: set[str]) -> bool:
    """True when *formula* has a cell ref whose table is in *target_tables*."""
    for match in _FORMULA_REF_RE.finditer(formula):
        parsed = _parse_formula_ref(match.group(1))
        if parsed is None:
            continue
        start_parts, end_parts = parsed
        if _ref_table(start_parts, host_table) in target_tables:
            return True
        if end_parts is not None and _ref_table(end_parts, host_table) in target_tables:
            return True
    return False


class _TableGeom(NamedTuple):
    """Named-cell boxes and the full per-row grid of the edited table."""

    by_name: dict[str, tuple[int, int, int]]
    rows: list[list[tuple[str, int, int]]]
    grid: list[list[_Box]]


def _table_geom(table: Any) -> _TableGeom:
    grid = _table_boxes(table)
    by_name: dict[str, tuple[int, int, int]] = {}
    rows: list[list[tuple[str, int, int]]] = []
    for r_idx, row in enumerate(grid):
        named: list[tuple[str, int, int]] = []
        for name, left, right in row:
            if name is None:
                continue
            by_name[name] = (r_idx, left, right)
            named.append((name, left, right))
        rows.append(named)
    return _TableGeom(by_name, rows, grid)


def _box_mid(left: int, right: int) -> int:
    return (left + right) // 2


def _named_at(grid: list[list[_Box]], row: int, mid: int) -> str | None:
    """Named cell covering *mid* in *row*, walking up through a vertical-merge cover."""
    r_idx = row
    while r_idx >= 0:
        for name, left, right in grid[r_idx]:
            if left <= mid < right or (mid == right == _UNO_TABLE_COLUMN_SUM):
                if name is not None:
                    return name
                break
        r_idx -= 1
    return None


def _inside_range_edges(name: str, lo: int, hi: int, geom: _TableGeom) -> bool:
    """True when *name* lies inside the range's outer edges, with 1 unit of slack."""
    _row, left, right = geom.by_name[name]
    return left >= lo - 1 and right <= hi + 1


def _cell_toward(
    lost: str,
    other: str,
    axis: str,
    band: set[str],
    geom: _TableGeom,
) -> str | None:
    """Nearest remaining cell from *lost* toward *other* that still belongs in the range.

    ``lo``/``hi`` are the outer left and right edges of the two end cells. A
    column neighbour is used only when it lies inside those edges. A row walk
    skips a missing cell, a cell in *band* (a vertical merge from the deleted
    row), and a wider cell that starts left of ``lo`` and ends at or before
    ``hi``: LibreOffice does not count that cell in the range
    (``IsFrameInTableSel``, ``sw/source/core/frmedt/tblsel.cxx``). Any other
    wider cell is counted, so the range is left broken rather than silently
    dropping a number.
    """
    if lost not in geom.by_name or other not in geom.by_name:
        return None
    lost_row, lost_left, lost_right = geom.by_name[lost]
    other_row, other_left, other_right = geom.by_name[other]
    lo, hi = min(lost_left, other_left), max(lost_right, other_right)
    lost_mid = _box_mid(lost_left, lost_right)
    other_mid = _box_mid(other_left, other_right)
    if axis == "row":
        if lost_row == other_row:
            return None
        step = 1 if other_row > lost_row else -1
        row = lost_row + step
        while (step > 0 and row <= other_row) or (step < 0 and row >= other_row):
            if row < 0 or row >= len(geom.grid):
                return None
            found = _named_at(geom.grid, row, lost_mid)
            if found is None or found in band:
                row += step
                continue
            found_row, found_left, found_right = geom.by_name[found]
            if (step > 0 and found_row > other_row) or (step < 0 and found_row < other_row):
                return None
            if _inside_range_edges(found, lo, hi, geom):
                return found
            if found_left < lo - 1 and found_right <= hi + 1:
                row += step
                continue
            return None
        return None
    row_cells = geom.rows[lost_row]
    names = [name for name, _left, _right in row_cells]
    if lost not in names:
        return None
    idx = names.index(lost)
    step = 1 if other_mid > lost_mid else -1
    walk = idx + step
    while 0 <= walk < len(row_cells):
        name, left, right = row_cells[walk]
        mid = _box_mid(left, right)
        if (step > 0 and mid > other_mid) or (step < 0 and mid < other_mid):
            return None
        if name not in band:
            return name if _inside_range_edges(name, lo, hi, geom) else None
        walk += step
    return None


def rewrite_formula_for_band_delete(
    formula: str,
    host_table: str,
    edited_table: str,
    axis: str,
    band_names: set[str],
    geom: _TableGeom,
) -> tuple[str, bool]:
    """Rewrite range ends that sit in *band_names*, in the table's current cell names.

    Returns ``(new_formula, broken)``. *broken* is True when a ref named a band
    cell alone or a range with nothing left; the caller then leaves the formula
    so LibreOffice can write ``?`` (``SwTableFormula::PtrToBoxNms``,
    ``sw/source/core/fields/cellfml.cxx``).
    """
    broken = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal broken
        parsed = _parse_formula_ref(match.group(1))
        if parsed is None:
            return match.group(0)
        start_parts, end_parts = parsed
        if end_parts is None:
            ref_table, cell = start_parts
            if (ref_table or host_table) != edited_table:
                return match.group(0)
            if cell in band_names:
                broken = True
            return match.group(0)
        start_table, start_cell = start_parts
        end_table, end_cell = end_parts
        if (start_table or end_table or host_table) != edited_table:
            return match.group(0)
        new_start, new_end = start_cell, end_cell
        if start_cell in band_names:
            moved = _cell_toward(start_cell, end_cell, axis, band_names, geom)
            if moved is None:
                broken = True
                return match.group(0)
            new_start = moved
        if end_cell in band_names:
            moved = _cell_toward(end_cell, new_start, axis, band_names, geom)
            if moved is None:
                broken = True
                return match.group(0)
            new_end = moved
        start_txt = "%s.%s" % (start_table, new_start) if start_table else new_start
        end_txt = "%s.%s" % (end_table, new_end) if end_table else new_end
        return "<%s:%s>" % (start_txt, end_txt)

    return _FORMULA_REF_RE.sub(_replace, formula), broken


class WordTotalsZeroGuard:
    """Snapshot surviving non-zero Word ``TableFormula`` fields and warn on any that become ``0``.

    Table-structure edits (``SwDoc::InsertTable``, ``InsertRow``, ``InsertCol``,
    ``DeleteRowCol``, ``DelTable``, ``SplitTable``, ``MergeTable`` in
    ``sw/source/core/docnode/ndtbl.cxx``) and native ``setFormula`` rewrites
    (``SwTableBoxFormat::SwClientNotify``, ``sw/source/core/table/swtable.cxx``) call
    ``SetFieldsDirty(true)``. With ``FieldAutoUpdate`` on, LibreOffice's idle job
    (``DocumentTimerManager::DoIdleJobs``, ``sw/source/core/doc/DocumentTimerManager.cxx``)
    recalculates every field in the document and can turn currency-prefixed Word
    ``TableFormula`` totals into ``0``. Capturing surviving fields before a structure
    edit and refreshing immediately when ``FieldAutoUpdate`` is on lets every
    table-structure tool report the zeroed totals through one owner.
    """

    _doc: Any
    _fields: list[tuple[Any, str]]

    def __init__(self, doc: Any, fields: list[tuple[Any, str]]) -> None:
        self._doc = doc
        self._fields = fields

    @classmethod
    def capture(
        cls,
        doc: Any,
        *,
        exclude_table: str = "",
        exclude_cells: set[str] | frozenset[str] | None = None,
    ) -> WordTotalsZeroGuard:
        """Snapshot surviving non-zero ``TableFormula`` fields in *doc*.

        When *exclude_table* is set and *exclude_cells* is ``None``, all fields in
        *exclude_table* are skipped (for whole-table delete). When *exclude_cells* is
        provided, only those cells of *exclude_table* are skipped (for band delete).
        """
        captured: list[tuple[Any, str]] = []
        for field in _iter_table_formula_fields(doc):
            host = _word_field_host(field)
            if host is None:
                continue
            table_name, cell_name, _cell = host
            if exclude_table and table_name == exclude_table:
                if exclude_cells is None or cell_name in exclude_cells:
                    continue
            old_display = str(field.getPresentation(False))
            if old_display.strip() != "0":
                captured.append((field, old_display))
        return cls(doc, captured)

    @property
    def has_fields(self) -> bool:
        return bool(self._fields)

    def warnings(self, *, refresh: bool = True) -> list[str]:
        """Return warnings for snapshotted fields whose display became ``0``.

        When *refresh* is True, lays out the document and refreshes fields when
        ``FieldAutoUpdate`` is on, then always compares every snapshotted display so a
        table-local recalculation (such as ``SwXCell::setFormula``) is still reported
        even when ``FieldAutoUpdate`` is off.
        """
        if not self._fields:
            return []
        if refresh:
            _recalculate_after_band_change(self._doc)
        result: list[str] = []
        for field, old_display in self._fields:
            zero_warning = _word_total_zero_warning(field, old_display)
            if zero_warning is not None:
                result.append(zero_warning)
        return result


@dataclass
class BandDeleteFormulaState:
    """Formulas captured around an untracked band delete.

    ``word_broken`` holds referring Word ``TableFormula`` fields whose only cell or
    range was deleted (for the error warning when LibreOffice does not display ``0``);
    ``zero_guard`` tracks all surviving non-zero ``TableFormula`` fields in the
    document (both referring and unrelated) so any turned into ``0`` are warned by one
    owner. ``has_referring`` gates Undo/Redo formula actions; ``native_rewrote`` records
    whether ``setFormula`` ran so a refused delete can still warn when rollback dirtied
    fields; ``deleted`` is set once the band is gone.
    """

    native_broken: list[tuple[Any, str]]
    word_broken: list[tuple[Any, str]]
    zero_guard: WordTotalsZeroGuard
    has_referring: bool
    native_rewrote: bool
    deleted: bool = False


def _iter_formulas_referring_to(doc: Any, target_tables: set[str]) -> Any:
    """Native formula cells and Word TableFormula fields whose refs name any table in *target_tables*."""
    for table_name, cell_name, cell in _iter_native_formula_cells(doc):
        formula = str(cell.getFormula())
        if _formula_refers_to(formula, table_name, target_tables):
            yield table_name, cell_name, cell, formula, False, None
    for field in _iter_table_formula_fields(doc):
        host = _word_field_host(field)
        if host is None:
            continue
        table_name, cell_name, cell = host
        formula = str(field.Content)
        if _formula_refers_to(formula, table_name, target_tables):
            yield table_name, cell_name, cell, formula, True, field


def bind_other_table_formulas(doc: Any, edited_table: str) -> bool:
    """Write other tables' native formulas that refer to *edited_table* back via ``setFormula``.

    ``SwDoc::InsertRow``, ``InsertCol``, ``DeleteRowCol``, ``MergeTable``, and
    ``SplitTable`` (``sw/source/core/docnode/ndtbl.cxx``) call
    ``SwitchFormulasToInternalRepresentation`` on the edited table only
    (``SwTable::UpdateFields(TBL_BOXPTR)``, ``sw/source/core/table/swtable.cxx``).
    After any table's ``setName``, a formula such as ``sum <Src.B2:B4>`` stays in
    external box-name form and does not follow the structure change. ``setFormula``
    converts that cell on its own table (``SwXCell::setFormula``,
    ``sw/source/core/unocore/unotbl.cxx`` -> ``SwTableBoxFormula::Calc`` ->
    ``BoxNmToPtr``, ``sw/source/core/attr/cellatr.cxx``) without refreshing fields
    across the document. ``UpdateTableFields`` on that table also recalculates a
    Word ``TableFormula`` field in the same table and can turn a currency amount
    into 0 even with ``FieldAutoUpdate`` off, which is why each caller captures
    ``WordTotalsZeroGuard`` before the bind. The write runs with Track Changes
    off: ``setFormula`` recalculates that table, and when the total's shown text
    is out of date ``ChgTextToNum`` erases it and inserts the new one as a
    tracked insertion (``sw/source/core/table/swtable.cxx``).
    Returns True when a formula was written. ``setFormula`` marks fields dirty and
    Undo does not restore a Word total it turned into 0, so a caller whose edit
    LibreOffice then refuses still has to report the zeroed totals.
    """
    rewritten: list[tuple[str, str, str]] = []
    for table_name, cell_name, _cell, formula, word_field, _field in _iter_formulas_referring_to(doc, {edited_table}):
        if word_field or table_name == edited_table:
            continue
        rewritten.append((table_name, cell_name, formula))
    if rewritten:
        with record_changes(doc, False):
            _write_native_formulas(doc, rewritten)
    return bool(rewritten)


def _write_native_formulas(doc: Any, formulas: list[tuple[str, str, str]]) -> None:
    """``setFormula`` each ``(table_name, cell_name, formula)`` in *formulas*."""
    tables = text_tables(doc)
    for table_name, cell_name, formula in formulas:
        tables.getByName(table_name).getCellByName(cell_name).setFormula(formula)


def _recalculate_after_band_change(doc: Any) -> None:
    """Lay out the table and, when ``FieldAutoUpdate`` is on, refresh fields.

    ``SwXTextDocument::refresh`` calls ``SwViewShell::Reformat``
    (``sw/source/core/view/viewsh.cxx``), whose ``StartAction``/``EndAction``
    pair nests inside ``SwEditShell::Undo``/``Redo``'s ``StartAllAction``
    (``sw/source/core/edit/edundo.cxx``) and never lays out restored rows, so
    ``flush_writer_layout`` runs ``CalcLayout()`` first. Setting
    ``field.Content`` only calls ``SwTableField::SetFormula``
    (``sw/source/core/fields/tblcalc.cxx``), and ``SwUndoFieldFromAPI`` reverts
    or reapplies it without calling ``UpdateTableFields``. Writer has no
    table-only UNO recalculate call without a side effect, so ``_run_refresh``
    calls ``getTextFields().refresh()`` with Track Changes off only when the
    document setting ``FieldAutoUpdate`` is enabled. The refresh recalculates every
    field in the document, and LibreOffice reads Word amounts such as
    ``USD 1,200.00`` as 0, so it runs only after table-structure edits that mark
    fields dirty (including a refused band delete after a native ``setFormula``
    rewrite in ``SwTableBoxFormat::SwClientNotify``,
    ``sw/source/core/table/swtable.cxx``), and never when automatic updates are off.
    """
    flush_writer_layout(doc)
    if doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate:
        _run_refresh(doc)


def restore_table_formulas(
    doc: Any,
    native_originals: list[tuple[str, str, str]],
    state: BandDeleteFormulaState,
) -> None:
    """Write pre-delete native formulas back after Undo has restored the deleted band.

    Undo of the delete puts ``?`` into a range whose end cell came back
    (``SwTableFormula::PtrToBoxNms``, ``sw/source/core/fields/cellfml.cxx``), so
    this runs as the undo of an action recorded before the rewrite and the delete.
    Recording stays off: a later Undo with Track Changes on would otherwise lose Redo.
    LibreOffice finds a range's cells through the page layout and returns none
    when a cell has no layout frame yet (``SwTableFormula::GetBoxes``,
    ``sw/source/core/fields/cellfml.cxx``), which makes the sum 0. ``setFormula``
    recalculates its own table (``SwXCell::setFormula``,
    ``sw/source/core/unocore/unotbl.cxx``) and also reads that layout, so
    ``flush_writer_layout`` builds the frames first (Undo holds ``StartAllAction``,
    so ``doc.refresh()`` never lays out restored rows). Afterward,
    ``_recalculate_after_band_change`` refreshes totals only when ``state.deleted``
    is set and ``FieldAutoUpdate`` is on; a refused delete skips that refresh here,
    though putting back a rewritten native formula still calls ``setFormula`` on
    that table and marks fields dirty (``SwTableBoxFormat::SwClientNotify``,
    ``sw/source/core/table/swtable.cxx``), so the tool refreshes afterwards to warn
    about zeroed Word totals when ``FieldAutoUpdate`` is on.
    """
    with record_changes(doc, False):
        flush_writer_layout(doc)
        for table_name, cell_name, formula in native_originals:
            cell = _cell_by_name(doc, table_name, cell_name)
            if cell is None:
                continue
            if uno_read(lambda: cell.getType().value, None) == "FORMULA" and str(cell.getFormula()) != formula:
                cell.setFormula(formula)
        if state.deleted:
            _recalculate_after_band_change(doc)


def prepare_formulas_for_band_delete(
    doc: Any,
    table: Any,
    edited_table: str,
    axis: str,
    band_names: list[str],
) -> BandDeleteFormulaState | None:
    """Shrink ranges that will lose an end, snapshot surviving Word totals, and record Undo restore.

    Runs inside the delete's undo group, in the current cell names. LibreOffice
    then deletes the band and renames the surviving refs. Word totals keep their
    TableFormula field: only ``Content`` changes, on every field in the cell.
    Native formulas in other tables that refer to *edited_table* are also written
    back via ``setFormula`` even when their text did not change, so LibreOffice
    converts them to internal box pointers before ``DeleteRowCol`` runs.
    When any formula refers to *edited_table*, an undo action is recorded even
    if no formula text was rewritten so Undo recalculates the table when
    ``FieldAutoUpdate`` is on and the delete marks ``state.deleted``. Surviving
    Word totals are snapshotted through ``WordTotalsZeroGuard`` so totals turned
    into ``0`` by field recalculation are named in a warning, without adding an
    undo action when nothing referred to *edited_table*.
    """
    band = set(band_names)
    zero_guard = WordTotalsZeroGuard.capture(doc, exclude_table=edited_table, exclude_cells=band)
    native_rewrites: list[tuple[str, str, str]] = []
    word_rewrites: list[tuple[Any, str]] = []
    native_broken: list[tuple[Any, str]] = []
    word_broken: list[tuple[Any, str]] = []
    native_originals: list[tuple[str, str, str]] = []
    geom: _TableGeom | None = None
    found = False
    for table_name, cell_name, cell, formula, word_field, field in _iter_formulas_referring_to(doc, {edited_table}):
        found = True
        if table_name == edited_table and cell_name in band:
            continue
        old_display = str(field.getPresentation(False)) if word_field else ""
        if geom is None:
            geom = _table_geom(table)
        new_text, is_broken = rewrite_formula_for_band_delete(
            formula, table_name, edited_table, axis, band, geom
        )
        if is_broken:
            if word_field:
                word_broken.append((field, old_display))
                # Writing the unchanged Content records the original formula in this
                # undo step. Without that write, Undo cannot restore the formula after
                # the total cell is retyped or its row is deleted, because a new field
                # then sits in the cell.
                word_rewrites.append((field, formula))
            else:
                native_broken.append((cell, table_name))
                native_originals.append((table_name, cell_name, formula))
            continue
        if new_text == formula:
            if not word_field and table_name != edited_table:
                native_rewrites.append((table_name, cell_name, formula))
                native_originals.append((table_name, cell_name, formula))
            continue
        if word_field:
            word_rewrites.append((field, new_text))
            continue
        native_rewrites.append((table_name, cell_name, new_text))
        native_originals.append((table_name, cell_name, formula))

    state = _build_delete_formula_state(
        doc,
        native_broken,
        word_broken,
        native_originals,
        zero_guard,
        has_referring=found,
        native_rewrote=bool(native_rewrites),
    )
    if state is None:
        return None
    _write_native_formulas(doc, native_rewrites)
    for field, new_text in word_rewrites:
        field.Content = new_text
    return state


def _build_delete_formula_state(
    doc: Any,
    native_broken: list[tuple[Any, str]],
    word_broken: list[tuple[Any, str]],
    native_originals: list[tuple[str, str, str]],
    zero_guard: WordTotalsZeroGuard,
    *,
    has_referring: bool,
    native_rewrote: bool,
) -> BandDeleteFormulaState | None:
    """Create the shared delete-formula state and record the pre-delete Undo restore action."""
    if not has_referring and not zero_guard.has_fields:
        return None
    state = BandDeleteFormulaState(
        native_broken,
        word_broken,
        zero_guard,
        has_referring=has_referring,
        native_rewrote=native_rewrote,
    )
    if has_referring and (um := unlocked_undo_manager(doc)) is not None:
        add_undo_action(
            um,
            _("WriterAgent: Update table formulas"),
            on_undo=partial(restore_table_formulas, doc, native_originals, state),
        )
    return state


def _deleted_table_names(doc: Any, deleted_table: str) -> set[str]:
    """*deleted_table* and every table nested inside it at any depth, from one ``writer_nesting`` pass."""
    _child_nesting, hosted, _cell_counts = writer_nesting(doc)
    doomed = {deleted_table}
    stack = [deleted_table]
    while stack:
        parent = stack.pop()
        for children in hosted.get(parent, {}).values():
            for child in children:
                if child not in doomed:
                    doomed.add(child)
                    stack.append(child)
    return doomed


def prepare_formulas_for_table_delete(doc: Any, deleted_table: str) -> BandDeleteFormulaState | None:
    """Snapshot surviving Word totals, save referring formulas in other tables, and record Undo restore.

    Runs inside the delete's undo group while *deleted_table* still exists. Native
    formulas in surviving tables that refer to *deleted_table* or any table nested in
    it become ``?`` when the table is removed and stay broken after Undo unless
    rewritten from their saved text. Formulas hosted inside those deleted tables are
    skipped because those tables are removed with it.
    """
    doomed = _deleted_table_names(doc, deleted_table)
    zero_guard = WordTotalsZeroGuard.capture(doc, exclude_table=deleted_table)
    native_broken: list[tuple[Any, str]] = []
    word_broken: list[tuple[Any, str]] = []
    native_originals: list[tuple[str, str, str]] = []
    found = False
    for table_name, cell_name, cell, formula, word_field, field in _iter_formulas_referring_to(doc, doomed):
        if table_name in doomed:
            continue
        found = True
        if word_field:
            word_broken.append((field, str(field.getPresentation(False))))
        else:
            native_broken.append((cell, table_name))
            native_originals.append((table_name, cell_name, formula))

    return _build_delete_formula_state(
        doc,
        native_broken,
        word_broken,
        native_originals,
        zero_guard,
        has_referring=found,
        native_rewrote=False,
    )


def finish_formulas_after_band_delete(doc: Any, state: BandDeleteFormulaState | None) -> None:
    """Mark the band or table deleted, recalculate totals when ``FieldAutoUpdate`` is on, and register Redo when needed.

    Whole-table delete uses this helper too. ``SwDoc::DeleteRowCol``
    (``sw/source/core/docnode/ndtbl.cxx``) marks fields dirty,
    so LibreOffice's idle job (``DocumentTimerManager::DoIdleJobs``,
    ``sw/source/core/doc/DocumentTimerManager.cxx``) recalculates these totals shortly
    after the tool returns; the refresh runs now so the tool result can name the totals
    that became ``0``.
    """
    if state is None:
        return
    state.deleted = True
    _recalculate_after_band_change(doc)
    if state.has_referring and (um := unlocked_undo_manager(doc)) is not None:
        add_undo_action(
            um,
            _("WriterAgent: Update table formulas"),
            on_redo=partial(_recalculate_after_band_change, doc),
        )


def _word_field_location(field: Any) -> tuple[str, str]:
    loc = _word_field_host(field)
    return (loc[0], loc[1]) if loc is not None else ("", "")


def _deleted_cell_warning(cell_name: str, table_name: str, formula: str, axis_word: str) -> str:
    return _(
        "The total in cell %s of table '%s' is now an error because a cell its formula '%s' used was deleted with that %s."
    ) % (cell_name, table_name, formula, axis_word)


def _word_total_zero_warning(field: Any, old_display: str) -> str | None:
    """Warning when a Word ``TableFormula`` field changed from non-zero to ``0``."""
    if str(field.getPresentation(False)).strip() != "0" or old_display.strip() == "0":
        return None
    table_name, cell_name = _word_field_location(field)
    return _(
        "The total in cell %s of table '%s' is now 0; it was '%s' with formula '%s'."
    ) % (cell_name, table_name, old_display, str(field.Content))


def warnings_after_band_delete(state: BandDeleteFormulaState | None, axis: str) -> list[str]:
    """Warnings for totals that lost their only cell, or Word totals that became 0.

    Whole-table delete uses this helper too (with ``axis="table"``).
    """
    if state is None:
        return []
    warnings = [
        _deleted_cell_warning(str(cell.CellName), table_name, str(cell.getFormula()), axis)
        for cell, table_name in state.native_broken
    ]
    for field, old_display in state.word_broken:
        # A Word SUM whose only cell was deleted shows 0; zero_guard reports that below.
        if _word_total_zero_warning(field, old_display) is None:
            table_name, cell_name = _word_field_location(field)
            warnings.append(_deleted_cell_warning(cell_name, table_name, str(field.Content), axis))
    warnings.extend(state.zero_guard.warnings(refresh=False))
    return warnings


def warnings_after_refused_band_delete(state: BandDeleteFormulaState | None) -> list[str]:
    """Recalculate and warn when a rolled-back native ``setFormula`` rewrite zeroed Word totals.

    ``SwTableBoxFormat::SwClientNotify`` (``sw/source/core/table/swtable.cxx``) calls
    ``SetFieldsDirty(true)`` on ``setFormula``, so a refused delete that already rewrote a
    native formula still lets LibreOffice's idle job recalculate Word totals when
    ``FieldAutoUpdate`` is on.
    """
    if state is None or not state.native_rewrote:
        return []
    return state.zero_guard.warnings()


def _next_cell_along_axis(cell: str, axis: str, geom: _TableGeom) -> str | None:
    """The cell immediately after *cell* on *axis* (below for a row, right for a column)."""
    if cell not in geom.by_name:
        return None
    row, left, right = geom.by_name[cell]
    if axis == "column":
        names = [name for name, _left, _right in geom.rows[row]]
        idx = names.index(cell)
        if idx + 1 < len(names):
            return names[idx + 1]
        return None
    if row + 1 >= len(geom.grid):
        return None
    return _named_at(geom.grid, row + 1, _box_mid(left, right))


def _range_excludes_inserted_band(
    formula: str,
    host_table: str,
    edited_table: str,
    axis: str,
    band: set[str],
    geom: _TableGeom,
) -> bool:
    """True when a range in *formula* has its last cell along *axis* immediately before the new band."""
    for match in _FORMULA_REF_RE.finditer(formula):
        parsed = _parse_formula_ref(match.group(1))
        if parsed is None:
            continue
        start_parts, end_parts = parsed
        if end_parts is None:
            continue
        if (start_parts[0] or end_parts[0] or host_table) != edited_table:
            continue
        start, end = start_parts[1], end_parts[1]
        if start not in geom.by_name or end not in geom.by_name:
            continue
        start_row, start_left, start_right = geom.by_name[start]
        end_row, end_left, end_right = geom.by_name[end]
        # A range that runs across the axis, such as a row total when a row is
        # added, is not extended by the new band. Column edges can sit a few
        # units apart from row to row, so two cells share a column when the
        # middle of either cell lies inside the other.
        if start != end:
            if axis == "row":
                if start_row == end_row:
                    continue
            else:
                start_mid, end_mid = _box_mid(start_left, start_right), _box_mid(end_left, end_right)
                if start_left <= end_mid < start_right or end_left <= start_mid < end_right:
                    continue
        start_at = start_row if axis == "row" else _box_mid(start_left, start_right)
        end_at = end_row if axis == "row" else _box_mid(end_left, end_right)
        if _next_cell_along_axis(start if start_at > end_at else end, axis, geom) in band:
            return True
    return False


def band_insert_formula_notes(doc: Any, table: Any, edited_table: str, axis: str, inserted: int) -> list[str]:
    """Notes when a band inserted just past a formula range is not part of that range.

    LibreOffice leaves a sum range unchanged when a row or column is inserted
    immediately after the range's last cell along that axis. The note lets the
    model widen the range. One note lists the cells, capped. A same-table
    formula that already sits on the last row of its range is a running total,
    so a row inserted just after that range is the next item and is not noted.
    """
    band_names = band_cell_names(table, axis, inserted)
    if not band_names:
        return []
    band = set(band_names)
    geom: _TableGeom | None = None
    cells: list[str] = []
    for table_name, cell_name, _cell, formula, _word, _field in _iter_formulas_referring_to(doc, {edited_table}):
        if geom is None:
            geom = _table_geom(table)
        if _range_excludes_inserted_band(formula, table_name, edited_table, axis, band, geom):
            # The formula's own row is the last row of the range, which is the
            # row immediately above the new band. Widening that range would
            # pull the new row into a running balance.
            if axis == "row" and table_name == edited_table and geom.by_name[cell_name][0] == inserted - 1:
                continue
            if table_name != edited_table:
                cells.append("%s (%s, %s)" % (cell_name, table_name, formula))
            else:
                cells.append("%s (%s)" % (cell_name, formula))
    if not cells:
        return []
    shown = cells[:_INSERT_NOTE_CELL_CAP]
    extra = len(cells) - len(shown)
    listing = ", ".join(shown)
    if extra:
        listing = _("%s, and %d more") % (listing, extra)
    if axis == "row":
        band_phrase = _("the new row %s") % (inserted + 1)
    else:
        band_phrase = _("the new column (first cell %s)") % band_names[0]
    return [
        _(
            "Formulas in table '%s' that don't include %s: %s."
        )
        % (edited_table, band_phrase, listing)
    ]
