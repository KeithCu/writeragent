# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tracked deletion of Writer tables, rows and columns, and pending-insertion checks on tables.

Deletes a table, row or column as a tracked change through ``.uno:DeleteTable``,
``.uno:DeleteRows`` and ``.uno:DeleteColumns`` and confirms a Delete redline was recorded;
removes it outright while Track Changes is off. Also finds tables and rows that are themselves
a pending tracked insertion and rows pending deletion, so ``apply_content`` and the table tools
can refuse edits that Reject All or Accept All would undo.
"""
import itertools
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

from plugin.doc.text_helpers import KeepViewSelection, bounds_cover, redline_endpoints
from plugin.framework.errors import ToolExecutionError, is_disposal, uno_read
from plugin.framework.uno_context import execute_dispatch, resolve_uno_context, supports_service, uno_same
from plugin.writer.recorded_edit import edit_is_recorded
from plugin.writer.record_changes import (
    RedlineSpan,
    is_recording_changes,
    overlaps_foreign_insertion,
    redline_kinds_covering,
    redline_spans,
)
from plugin.writer.review_scan import scan_redlines
from plugin.writer.range_copy import cells_all_tracked_deleted, row_is_tracked, tracked_row_of, writer_cell_position  # range_copy/table_nesting also ship in LibrePy and must not import this module.
from plugin.writer.table_grid import band_cell_names, row_spanning_cells, writer_named_cells
from plugin.writer.table_helpers import check_table_band
from plugin.writer.table_nesting import cell_hosted_table_names  # range_copy/table_nesting also ship in LibrePy and must not import this module.
from plugin.writer.table_protection import edit_lock
from plugin.writer.target_resolver import leading_tables

log = logging.getLogger("writeragent.writer.specialized.tables")


# The zero-width joiner (CH_TXT_TRACKED_DUMMY_CHAR, sw/inc/hintids.hxx) Writer drops into an
# empty cell to anchor a tracked row insertion or deletion.
EMPTY_ROW_ANCHOR = "\u200d"


_NOT_RECORDED_HELP = (
    "Do not retry; tell the user. If the table or its text is a pending tracked insertion, "
    "the user must accept or reject that first; "
    "if a protected cell merged down from a row above reaches in (Table > Unprotect Cells), "
    "the user must unprotect it."
)


def _cursor_refused(name: str) -> ToolExecutionError:
    return ToolExecutionError(
        "LibreOffice could not place the cursor in table '%s' (it may be in a hidden or protected section), "
        "so deleting from it cannot be recorded; it was left in place. Ask the user to show or unprotect it, "
        "then retry." % name,
        code="TABLE_DELETE_NOT_TRACKABLE",
    )


def _no_open_view_error() -> ToolExecutionError:
    return ToolExecutionError(
        "The document has no open view, so the deletion cannot be recorded and nothing was deleted. "
        "Ask the user to open the document in a window, then retry.",
        code="TABLE_DELETE_NOT_TRACKABLE",
    )


def _unscanned_redlines_error(subject: str) -> ToolExecutionError:
    return ToolExecutionError(
        "Could not scan tracked changes before deleting %s, so it was left in place. "
        "Retry once; if it fails again, ask the user to delete it." % subject,
        code="TABLE_DELETE_NOT_TRACKABLE",
    )


def _refuse_pending_row_insertions(
    doc: Any, table: Any, name: str, rows: "Iterable[int]", spans: list[RedlineSpan]
) -> None:
    """Refuse a recorded delete over a row of *table* that is a pending tracked row insertion (any author).

    Rejecting any deletion recorded in such a row clears the row's tracking first
    (``lcl_RejectRedline`` -> ``lcl_RemoveTrackingOfTableRow``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), so Reject All then empties the row
    instead of removing it.
    """
    for idx in rows:
        if row_pending_insertion(doc, table, idx, spans):
            raise _pending_insertion_error("The row at index %d of table '%s'" % (idx, name), "row")


def _refuse_pending_insertions_inside(doc: Any, table: Any, name: str, spans: list[RedlineSpan]) -> None:
    """Refuse a recorded delete of *table* over a pending row insertion in it, or over a table
    nested in it at any depth that is a pending insertion or holds one (any author).

    ``.uno:DeleteTable`` strikes nested tables' text with the host's, and rejecting a deletion
    inside a tracked row or table clears its tracking (``lcl_RemoveTrackingOfTableRow``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), so Reject All would keep the inserted
    row or nested table, emptied.
    """
    _refuse_pending_row_insertions(doc, table, name, range(table.getRows().getCount()), spans)
    tables = doc.getTextTables()
    for cell_name in writer_named_cells(table):
        for child in cell_hosted_table_names(table.getCellByName(cell_name)):
            nested = tables.getByName(child)
            if _table_pending_insertion(doc, nested, child, spans):
                raise _pending_insertion_error("Table '%s'" % child, "table")
            _refuse_pending_insertions_inside(doc, nested, child, spans)


def _pending_insertion_error(subject: str, shell: str, code: str = "TABLE_DELETE_NOT_TRACKABLE") -> ToolExecutionError:
    """Refusal for deleting or editing what is itself a pending tracked insertion.

    LibreOffice then takes the inserted text back (same author) or stacks deletions on it (another
    author) and drops the insertion of the table or row itself, so Reject All would leave an empty
    one behind.
    """
    return ToolExecutionError(
        "%s is a pending tracked insertion; changing it now would leave an empty %s after Reject All, "
        "so nothing was changed. Do not retry; tell the user to accept or reject that insertion first."
        % (subject, shell),
        code=code,
    )


def _delete_redline_count(doc: Any) -> int | None:
    """Count Delete redlines in *doc*, or None when the redline scan is unreliable.

    Counting all redlines is unreliable here: deleting inside a pending
    tracked insertion splits its Insert redline without recording a deletion.
    """
    count = 0

    def _on_item(redline: Any) -> bool:
        nonlocal count
        if uno_read(lambda: redline.getPropertyValue("RedlineType"), None) == "Delete":
            count += 1
        return True

    reliable, _seen, _total = scan_redlines(doc, _on_item)
    return count if reliable else None


def _deletion_recorded(doc: Any, before: int, cells: list[Any]) -> bool:
    """True when a Delete redline was added or all visible text in *cells* became tracked-deleted.

    The second arm covers bands whose existing Delete redlines merge or shrink,
    leaving the Delete count level or lower even though the deletion was recorded.
    """
    after = _delete_redline_count(doc)
    if after is None:
        return False
    if after > before:
        return True
    return cells_all_tracked_deleted(cells, doc)


def struck_delete_count(doc: Any, cells: list[Any]) -> int | None:
    """Delete-redline count before a delete that will be recorded, when *cells* are all struck already; else None."""
    if not edit_is_recorded(doc) or not cells_all_tracked_deleted(cells, doc):
        return None
    return _delete_redline_count(doc)


def nothing_new_struck(doc: Any, struck_before: int | None) -> bool:
    """True when a recorded delete of cells that were all struck added no Delete redline.

    ``_deletion_recorded`` counts such a delete as recorded, because a pending deletion it
    merges with also leaves the count level.
    """
    if struck_before is None:
        return False
    after = _delete_redline_count(doc)
    return after is not None and after <= struck_before


def already_struck_result(result: dict[str, Any], what: str) -> dict[str, Any]:
    """Result for deleting something a pending tracked deletion already strikes: nothing new to review."""
    result["message"] = (
        "%s was already marked for deletion by a pending tracked change, so nothing new was recorded. "
        "It stays until the user accepts or rejects that change; do not accept or reject it yourself." % what
    )
    result["pending_review"] = True
    return result


def _place_caret_in_cell(controller: Any, table: Any, name: str, cell_name: str) -> bool:
    """Place the view cursor at the end of *cell_name* and confirm it landed in *name*.*cell_name*."""
    # Use select(range) rather than gotoRange: gotoRange raises "no text selection" while a frame is selected.
    controller.select(table.getCellByName(cell_name).getEnd())
    # StopShellTimer flushes the pending shell switch so getViewCursor reflects the table cell.
    controller.getSelection()
    vc = controller.getViewCursor()
    if vc is None:
        return False
    vc_table = uno_read(lambda: vc.TextTable, None)
    vc_cell = uno_read(lambda: vc.Cell, None)
    if vc_table is None or vc_cell is None:
        return False
    return (
        uno_read(lambda: vc_table.getName(), None) == name
        and uno_read(lambda: vc_cell.CellName, None) == cell_name
    )


def _delete_writer_table_tracked(
    doc: Any,
    uno_ctx: Any,
    table: Any,
    name: str,
    *,
    pending_insertion: bool = False,
) -> None:
    """Delete a Writer table as a tracked change. Change tracking must already be on.

    Removing a table with removeTextContent (or removing every row) while change
    tracking is on produces no redline: the table vanishes unreviewable and any
    tracked changes pending inside it vanish with it. Placing the caret in a
    non-nested cell and running ``.uno:DeleteTable`` records the deletion; the
    table stays, struck through, until the change is accepted.

    The caret must land in a cell without a nested table (otherwise, when A1
    starts with a nested table, the caret lands inside the nested table and only
    that one is deleted), and its landing is confirmed via the view cursor:
    ``SwXTextView::select`` (``unotxvw.cxx``) ignores ``GotoTable`` failures
    (e.g. hidden sections), which would otherwise delete whichever table
    currently held the cursor.

    Empty rows get a U+200D anchor from Writer without a redline; clearing
    each anchor with tracking on gives every row its Delete redline so
    accepting removes the whole table, while Reject keeps the anchor as
    LibreOffice's own Delete Table does.

    When *pending_insertion* is true, LibreOffice takes the caller's own
    pending text back outright and leaves an empty shell that belongs to the
    same pending insertion; removing that shell finishes the deletion cleanly.

    Fails closed: if the caret cannot land, the redline scan is unreliable, or
    no deletion is recorded, this raises instead of reporting an unreviewable
    deletion as done.
    """
    controller = doc.getCurrentController()
    if controller is None:
        raise _no_open_view_error()
    cell_names = writer_named_cells(table)
    cells = [table.getCellByName(n) for n in cell_names]
    empty_cells = [n for n, c in zip(cell_names, cells) if not c.getString()]
    target_cell = next(
        (n for n, c in zip(cell_names, cells) if not cell_hosted_table_names(c)),
        None,
    )
    if target_cell is None:
        raise ToolExecutionError(
            "Every cell of table '%s' hosts a nested table, so deleting it cannot be recorded; "
            "it was left in place. Ask the user to delete it (Table > Delete > Table)." % name,
            code="TABLE_DELETE_NOT_TRACKABLE",
        )
    before = _delete_redline_count(doc)
    if before is None:
        raise _unscanned_redlines_error("table '%s'" % name)
    # Leave the user's cursor where it was around the table selection and dispatch.
    with KeepViewSelection(controller):
        if not _place_caret_in_cell(controller, table, name, target_cell):
            raise _cursor_refused(name)
        execute_dispatch(uno_ctx, controller, ".uno:DeleteTable")
        try:
            for cell_name in empty_cells:
                cell = table.getCellByName(cell_name)
                if cell.getString() == EMPTY_ROW_ANCHOR:
                    cursor = cell.createTextCursor()
                    cursor.gotoStart(False)
                    cursor.goRight(1, True)
                    cursor.setString("")
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("table_delete: could not clear an empty-row anchor", exc_info=True)

    if _deletion_recorded(doc, before, cells):
        return
    if doc.getTextTables().hasByName(name):
        if pending_insertion:
            _remove_writer_table(doc, table)
            return
        raise ToolExecutionError(
            "LibreOffice did not record deleting table '%s' as a tracked change, so it was left in place. "
            % name
            + _NOT_RECORDED_HELP,
            code="TABLE_DELETE_NOT_TRACKABLE",
        )
    raise RuntimeError("the table was removed but no tracked change was recorded")


def split_rows_call(row_span: int) -> str:
    """``table_split_cell`` call string for splitting a cell spanning *row_span* rows."""
    call = "table_split_cell (direction='rows', parts=%d)" % min(row_span, 20)
    if row_span > 20:
        return call + ", repeated while the delete is still refused"
    return call


def _pending_insertions(doc: Any, names: list[str]) -> dict[str, str]:
    """Return leading *names* whose own creation is a pending Insert redline, mapped to that Insert redline's author.

    ``SwXRedline::getPropertyValue`` (``sw/source/core/unocore/unoredline.cxx``)
    exposes ``RedlineStart`` as the table object (``SwNodeType::Table``) only
    when the table itself was inserted; typed text inside an existing cell
    starts in that cell instead.
    """
    if not names:
        return {}
    pos = {name: idx for idx, name in enumerate(names)}
    pending: dict[str, str] = {}

    def _on_item(redline: Any) -> bool:
        if uno_read(lambda: redline.getPropertyValue("RedlineType"), None) != "Insert":
            return True
        bounds = uno_read(lambda: redline_endpoints(redline), None)
        if bounds is None:
            return True
        start, end = bounds
        if start is None or not supports_service(start, "com.sun.star.text.TextTable"):
            return True
        start_name = uno_read(start.getName, None)
        if start_name not in pos:
            return True
        i = pos[start_name]
        j = len(names)
        if end is not None and supports_service(end, "com.sun.star.text.TextTable"):
            end_name = uno_read(end.getName, None)
            if end_name in pos:
                j = pos[end_name]
        author = str(uno_read(lambda: redline.getPropertyValue("RedlineAuthor"), ""))
        for n in names[i:j]:
            pending[n] = author
        return True

    scan_redlines(doc, _on_item)
    return pending


def _table_pending_insertion(doc: Any, table: Any, name: str, spans: list[RedlineSpan]) -> bool:
    """True when *table* was itself inserted as a pending tracked change, by any author.

    An insertion typed after a paragraph starts at that paragraph's end, so it is found by
    covering the table's anchor in *spans* (``redline_spans``; ``redline_bounds`` also maps a
    start at the table node to that anchor). ``redline_spans`` drops an insertion whose end is
    a table too (its ``end.getText()`` raises), which is the case ``_pending_insertions`` adds.
    """
    if name in _pending_insertions(doc, [name]):
        return True
    inserts = [bounds for kind, bounds in spans if kind == "Insert"]
    if not inserts:
        return False
    anchor = table.getAnchor()
    return any(bounds_cover(bounds, anchor) for bounds in inserts)


def cells_of_row(table: Any, idx: int) -> list[Any]:
    return [table.getCellByName(n) for n in band_cell_names(table, "row", idx)]


def row_pending_deletion(doc: Any, table: Any, idx: int) -> bool:
    """True when accepting the pending changes removes row *idx*: tracked, and all its text struck."""
    return row_is_tracked(table, idx) and cells_all_tracked_deleted(cells_of_row(table, idx), doc)


def pending_deleted_rows(doc: Any, table: Any) -> list[int]:
    """0-based indexes of the rows of *table* that are pending deletion."""
    return [i for i in range(table.getRows().getCount()) if row_pending_deletion(doc, table, i)]


def row_pending_insertion(doc: Any, table: Any, idx: int, spans: list[RedlineSpan]) -> bool:
    """True when row *idx* is a tracked row insertion: tracked, and one of its cells holds an Insert in *spans*."""
    if not row_is_tracked(table, idx):
        return False
    cells = cells_of_row(table, idx)
    return not cells_all_tracked_deleted(cells, doc) and any(
        kind == "Insert" and any(uno_same(bounds[0], cell) for cell in cells) for kind, bounds in spans
    )


def starts_with_row_insertion_anchor(cell: Any, spans: list[RedlineSpan]) -> bool:
    """True when *cell* starts with the U+200D of a pending Insert (Writer's tracked row insertion marker)."""
    if not cell.getString().startswith(EMPTY_ROW_ANCHOR):
        return False
    first = cell.createTextCursor()
    first.gotoStart(False)
    first.goRight(1, True)
    return "Insert" in redline_kinds_covering(spans, first)


def refuse_edit_over_pending_insertion(doc: Any, span: Any, author: str, spans: list[RedlineSpan] | None = None) -> None:
    """Refuse a recorded edit of *span*, in a table cell, over another author's pending table or row insertion.

    Another author's deletion stacks on that insertion and splits its Insert redline, so
    Reject All would keep an empty table or row (``SwTableLine::UpdateTextChangesOnly``,
    sw/source/core/table/swtable.cxx). An edit by the insertion's own *author* folds into it,
    and an edit that touches none of the inserted text (an empty cell of an inserted row,
    the text after its U+200D) leaves it whole, so both go ahead. Nothing happens outside a cell.
    """
    at = span.getText().createTextCursorByRange(span.getStart())
    table = uno_read(lambda: at.getPropertyValue("TextTable"), None)
    if table is None:
        return
    name = table.getName()
    spans = redline_spans(doc) if spans is None else spans
    row = tracked_row_of(at)
    shell = (
        "table" if _table_pending_insertion(doc, table, name, spans)
        else "row" if row is not None and row_pending_insertion(doc, table, row[1], spans)
        else None
    )
    if shell and overlaps_foreign_insertion(doc, [span], author):
        raise _pending_insertion_error(
            "The text of cell %s of table '%s'" % (at.getPropertyValue("Cell").CellName, name),
            shell,
            "CELL_IN_PENDING_INSERTION",
        )


def _leading_tables(doc: Any) -> list[Any]:
    """Return leading body TextTables; a table inside a section stops the walk because ``replace_full_document`` deletes that section whole."""
    return list(
        itertools.takewhile(
            lambda t: t.getPropertyValue("TextSection") is None,
            leading_tables(doc.getText()),
        )
    )


def refuse_foreign_leading_tables(doc: Any, author: str) -> None:
    """Refuse a recorded full-document replace when a leading table is another author's pending insertion, or, unless it is the caller's own pending insertion, holds a pending row insertion or a nested table that is or holds one.

    ``.uno:DeleteTable`` over another author's pending table, or over any pending row insertion,
    stacks the deletion and drops the insertion, so Reject All keeps an empty table or row
    (``SwTableLine::UpdateTextChangesOnly``, ``sw/source/core/table/swtable.cxx``). The caller's
    own pending table is taken back cleanly by ``_delete_writer_table_tracked``.
    """
    tables = _leading_tables(doc)
    names = [t.getName() for t in tables]
    pending = _pending_insertions(doc, names)
    for name, by in pending.items():
        if by != author:
            raise _pending_insertion_error("Table '%s'" % name, "table")
    spans = redline_spans(doc)
    for table, name in zip(tables, names):
        if name not in pending:
            _refuse_pending_insertions_inside(doc, table, name, spans)


def delete_leading_tables(session: Any, doc: Any, uno_ctx: Any) -> list[str]:
    """Delete leading body TextTables before a full-document replace and return their names.

    Body ``gotoStart`` (``sw/source/core/unocore/unoobj.cxx:SwXTextCursor::gotoStart``)
    steps past leading tables, so ``replace_full_document`` would leave them behind.
    A table inside a section stops the walk, because ``replace_full_document``
    deletes that section whole.
    """
    tables = _leading_tables(doc)
    if not tables:
        return []
    names = [table.getName() for table in tables]
    if not uno_read(lambda: is_recording_changes(doc), False):
        # Reverse order: a deleted table passes its page style to the paragraph
        # after it, not to a following table.
        for table in reversed(tables):
            _remove_writer_table(doc, table)
        return names
    # Compute pending insertions once before any removal, because deleting one
    # table can shift the redline start off the next table node.
    pending = _pending_insertions(doc, names)
    for table, name in zip(tables, names):
        # One change per table: a redline end inside a cell and one in the body
        # cannot share a review anchor.
        session.record_mutation(
            lambda t=table, n=name: _delete_writer_table_tracked(
                doc, uno_ctx, t, n, pending_insertion=n in pending
            )
        )
    return names


def delete_band_tracked(doc: Any, uno_ctx: Any, table: Any, name: str, axis: str, idx: int) -> None:
    """Delete one Writer row or column as a tracked change via ``.uno:DeleteRows`` / ``.uno:DeleteColumns``."""
    def _band_locate_error() -> ValueError:
        return ValueError("Cannot locate %s %d in table '%s'." % (axis, idx, name))

    band = table.getRows() if axis == "row" else table.getColumns()
    check_table_band(band, "delete", idx, axis)
    band_names = band_cell_names(table, axis, idx)
    if not band_names:
        raise _band_locate_error()
    if axis == "row":
        target_cell = band_names[0]
        # SwFEShell::DeleteRow (sw/source/core/frmedt/fetab.cxx) selects from the row's first box
        # to its last, and SwTable::CreateSelection (sw/source/core/table/swnewtable.cxx) extends
        # that selection down by either box's row span, so the rows below would be struck too.
        edge = next(
            (s for s in row_spanning_cells(table, idx) if s[0] in (band_names[0], band_names[-1])), None
        )
        if edge is not None:
            cell_name, row_span = edge
            raise ToolExecutionError(
                "Cannot delete this row as a tracked change: cell '%s', first or last in the row, spans "
                "%d rows, so LibreOffice would mark the rows below for deletion too. Split it with %s, "
                "then delete the row."
                % (cell_name, row_span, split_rows_call(row_span)),
                code="ROW_HAS_SPANNING_CELL",
            )
    else:
        col_target = next((n for n in band_names if writer_cell_position(n) == (idx, 0)), None)
        if col_target is None:
            raise _band_locate_error()
        target_cell = col_target

    spans = redline_spans(doc)
    if _table_pending_insertion(doc, table, name, spans):
        raise _pending_insertion_error("Table '%s'" % name, "table")
    # A tracked column delete records a deletion in that column's cell of every row
    # (SwFEShell::DeleteCol, sw/source/core/frmedt/fetab.cxx), so every pending row insertion counts.
    rows = [idx] if axis == "row" else range(table.getRows().getCount())
    _refuse_pending_row_insertions(doc, table, name, rows, spans)

    controller = doc.getCurrentController()
    if controller is None:
        raise _no_open_view_error()

    band_cells = [table.getCellByName(n) for n in band_names]
    before = _delete_redline_count(doc)
    if before is None:
        raise _unscanned_redlines_error("this %s of table '%s'" % (axis, name))
    cmd = ".uno:DeleteRows" if axis == "row" else ".uno:DeleteColumns"
    with KeepViewSelection(controller):
        if not _place_caret_in_cell(controller, table, name, target_cell):
            raise _cursor_refused(name)
        # Dispatch State cannot confirm success (it is 1 on an already-marked row and 0 on a working .uno:DeleteTable).
        execute_dispatch(uno_ctx, controller, cmd)

    if not _deletion_recorded(doc, before, band_cells):
        raise ToolExecutionError(
            "LibreOffice did not record deleting this %s as a tracked change, so it was left in place. "
            % axis
            + _NOT_RECORDED_HELP,
            code="TABLE_DELETE_NOT_TRACKABLE",
        )


def _require_no_protected_cells(doc: Any, table: Any, *, from_clear: bool = False) -> None:
    """Refuse to delete a table that has, or sits inside, a protected cell or protected section.

    LibreOffice's Delete Table does nothing then (SwDoc::DeleteRowCol, ndtbl.cxx; SwEditShell::Delete,
    eddel.cxx), but SwXTextTable::dispose (unotbl.cxx) passes RowColMode::DeleteProtected, so
    removeTextContent would delete it. Like LibreOffice, cells of tables nested inside do not count.
    """
    names = writer_named_cells(table)
    if (lock := edit_lock(doc, table.getCellByName(names[0]), cells=names, table=table)) is not None:
        if from_clear and lock.code == "CELLS_PROTECTED":
            raise ToolExecutionError(
                "Clearing the last text of table '%s' would delete the table, which is refused "
                "because cell(s) %s are protected. Use table_set_cell to clear just an unprotected "
                "cell, or ask the user to unprotect them first (Table > Unprotect Cells)."
                % (table.getName(), lock.subject),
                code="CELLS_PROTECTED",
            )
        raise ToolExecutionError(lock.message, code=lock.code)


def delete_writer_table(
    doc: Any, uno_ctx: Any, table: Any, name: str, *, from_clear: bool = False
) -> bool:
    """Remove *table*. True when the deletion was recorded as a tracked change.

    Refuses with ``CELLS_PROTECTED`` or ``PROTECTED_SECTION`` when the table has, or sits inside,
    a protected cell or protected section. ``from_clear`` means ``apply_content`` is clearing the
    table's last text, so the refusal says that and points to ``table_set_cell``. ``table_delete``
    and ``apply_content`` both call this. The caller wraps it in the EditReviewSession it already
    has, so RecordChanges is on before the tracked path runs. A second review wrapper here would
    nest sessions and tag the redlines twice.
    """
    _require_no_protected_cells(doc, table, from_clear=from_clear)
    if uno_read(lambda: is_recording_changes(doc), False):
        spans = redline_spans(doc)
        if _table_pending_insertion(doc, table, name, spans):
            raise _pending_insertion_error("Table '%s'" % name, "table")
        _refuse_pending_insertions_inside(doc, table, name, spans)
        _delete_writer_table_tracked(doc, uno_ctx, table, name)
        return True
    _remove_writer_table(doc, table)
    return False


def record_table_deletions(session: Any, doc: Any, ctx: Any, doomed: list[tuple[Any, str]]) -> bool:
    """Delete tables inside the caller's already-open review session.

    Returns True when at least one deletion was a tracked change. Does not
    open a second EditReviewSession: apply_content is already in
    one, and nesting would tag the same redlines twice.
    """
    tracked = False
    uno_ctx = resolve_uno_context(ctx)
    for table, name in doomed:

        def _apply(table: Any = table, name: str = name) -> bool:
            return delete_writer_table(doc, uno_ctx, table, name, from_clear=True)

        if session.record_mutation(_apply):
            tracked = True
    return tracked


def _remove_writer_table(doc: Any, table: Any) -> None:
    """Remove a TextTable via ``doc.getText().removeTextContent`` (body or nested).

    ``SwXText::removeTextContent`` delegates directly to ``xContent->dispose()``
    (``sw/source/core/unocore/unotext.cxx``), so no host-cell lookup is needed.
    Deleting a host table also destroys nested children — that is intentional
    (``table_delete``), unlike the row/column refuse-guards.
    """
    doc.getText().removeTextContent(table)
