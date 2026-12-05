# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Table tools: Writer XTextTable and Draw/Impress TableShape (same names, different UNO).

Writer: named text tables (table_list / getCellByName), plus Writer-only cell merge/split
(table_merge_cells / table_split_cell). Draw: TableShape on a page (page + shape index, or
shape.Name); Draw does not merge or split cells. Writer cell text is replaced in place
(keeping run formatting) and is recorded as a tracked change while Track Changes or review
mode is on.
"""
import itertools
import logging
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

if TYPE_CHECKING:
    from collections.abc import Sequence

_T = TypeVar("_T")

from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.doc.text_helpers import (
    FAILED,
    KeepViewSelection,
    TrackedDeletions,
    bounds_cover,
    get_string_without_tracked_deletions,
    iter_elements,
    normalize_linebreaks,
    redline_endpoints,
)
from plugin.draw import tables as draw_tables
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE, is_draw
from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal, make_tool_error, uno_read
from plugin.framework.i18n import _
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import execute_dispatch, resolve_uno_context, supports_service, uno_same
from plugin.writer import html_import_styles, review_authors
from plugin.writer.edit_review import (
    EditReviewSession,
    edit_is_recorded,
    flag_tracked,
    flag_unrejectable_style,
    flag_untracked,
    record_preserve_replace,
    record_write,
    review_recording_enabled,
    run_in_undo_group,
)
from plugin.writer.html_import import (
    EditLock,
    guard_value_or_formula_cell,
    in_header_footer,
    inventory_range_objects,
    is_value_or_formula_cell,
    plain_text_blockers,
    range_replace_lock,
    section_lock,
)
from plugin.writer.record_changes import (
    RedlineSpan,
    is_recording_changes,
    overlapping_redline_authors,
    overlaps_foreign_insertion,
    redline_kinds_covering,
    redline_spans,
)
from plugin.writer.review_scan import scan_redlines
from plugin.writer.search import OWN_FORMAT_CHANGE_WARNING, format_change_check, unrecorded_replace_refusals

from ..range_copy import cells_all_tracked_deleted, row_is_tracked, tracked_row_of, writer_cell_position  # range_copy/table_nesting also ship in LibrePy and must not import this module.
from ..specialized_base import ToolWriterTableBase, enum_param
from ..table_helpers import check_grid, check_table_band, edit_table_band, fill_table_cells, table_dims
from ..table_nesting import (
    cell_hosted_table_names,
    cell_plain_siblings,
    host_paragraphs,
    set_host_paragraphs,
)  # range_copy/table_nesting also ship in LibrePy and must not import this module.
from ..target_resolver import leading_tables, request_selection_range

log = logging.getLogger("writeragent.writer.specialized.tables")

# The zero-width joiner (CH_TXT_TRACKED_DUMMY_CHAR, sw/inc/hintids.hxx) Writer drops into an
# empty cell to anchor a tracked row insertion or deletion.
_EMPTY_ROW_ANCHOR = "\u200d"
# LibreOffice relative column-separator total (sw/inc/fmtclds.hxx / TableColumnSeparators).
_UNO_TABLE_COLUMN_SUM = 10000
_PAGE_PROPERTY: dict[str, Any] = page_index_param("Draw/Impress only.")
# (cell name or None for a box covered by a vertical merge, left edge, right edge)
_Box = tuple[str | None, int, int]
_TEXT_CONTENT = "text, or a pending tracked deletion"
_CELL_DELETION_REFUSAL = (
    "Cell %s of table '%s' holds a pending tracked deletion. With Track Changes off, rewriting it "
    "would put the new text inside that deletion or remove it, so the cell was not changed. Tell the "
    "user; with Track Changes on the rewrite is recorded as a tracked change. Do not accept or reject "
    "the deletion yourself."
)
_CELL_INSERTION_REFUSAL = (
    "Cell %s of table '%s' holds another author's pending tracked insertion. With Track Changes off, "
    "rewriting it would change that insertion without a trace (rejecting it would keep the new text, "
    "or the table or row it inserted), so the cell was not changed. Tell the user; with Track Changes "
    "on the rewrite is recorded as a tracked change unless the insertion is of the table or row itself, "
    "which the user must accept or reject first. Do not accept or reject the insertion yourself."
)
_ROW_INSERTION_REFUSAL = (
    "Cell %s of table '%s' is in a row that another author inserted as a pending tracked change. With Track "
    "Changes off, writing into it would keep the row when the user rejects that insertion, so the cell was not "
    "changed. Tell the user; with Track Changes on the write is recorded and rejecting the insertion still "
    "removes the row. Do not accept or reject the insertion yourself."
)


def _refuse_unrecorded_cell_write(
    doc: Any, uno_ctx: Any, deletions: TrackedDeletions, ranges: list[Any], cell_name: str, name: str
) -> None:
    """Raise ToolExecutionError when an unrecorded cell write would alter a pending tracked change."""
    for code in unrecorded_replace_refusals(doc, deletions, ranges):
        if code is not None:
            msg = _CELL_DELETION_REFUSAL if code == "MATCH_CROSSES_DELETION" else _CELL_INSERTION_REFUSAL
            raise ToolExecutionError(msg % (cell_name, name), code=code)
    # An untracked write into any cell of a pending row keeps that row on Reject All (observed by
    # probe; no single SwTableLine::UpdateTextChangesOnly branch pins it). Rows by the agent or
    # office user are left editable by decision, whereas text insertions above are a separate case.
    row = tracked_row_of(ranges[0]) if ranges else None
    if (
        row is not None
        and _row_pending_insertion(doc, row[0], row[1], redline_spans(doc))
        and (
            overlapping_redline_authors(doc, _row_cells(row[0], row[1]), "Insert")
            - {review_authors.INSERT_AUTHOR, review_authors.office_author(uno_ctx)}
        )
    ):
        raise ToolExecutionError(_ROW_INSERTION_REFUSAL % (cell_name, name), code="MATCH_IN_PENDING_INSERTION")


_STRUCK_ROW_REFUSAL = (
    "Cell %s of table '%s' is in a row that is pending deletion as a tracked change (table_get_cells "
    "lists it in deleted_rows). Writing into it would keep the row when the user accepts the deletion, "
    "so the cell was not changed. Tell the user; do not accept or reject the deletion yourself."
)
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


def _tables(doc: Any) -> Any:
    """The document's text-table collection (XNameAccess)."""
    return doc.getTextTables()


def _get_table(doc: Any, name: str) -> Any:
    """Table by name, or a ValueError listing the available names."""
    tables = _tables(doc)
    if not tables.hasByName(name):
        names = list(tables.getElementNames())
        listing = ", ".join(names) if names else "none"
        raise ValueError("No table named '%s'. Open tables (call table_list): %s." % (name, listing))
    return tables.getByName(name)


def _require_table(doc: Any, name: str) -> Any:
    """Table by name, requiring a non-empty name."""
    if not name:
        raise ValueError("name is required.")
    return _get_table(doc, name)


def _draw_ok(entry: dict[str, Any], name: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "table_name": entry.get("name") or name,
        "page": entry.get("page"),
        "index": entry.get("index"),
        **extra,
    }


def _draw_result_or_error(result: dict[str, Any], default_message: str) -> dict[str, Any]:
    if result.get("status") != "ok":
        return make_tool_error(
            str(result.get("message") or default_message),
            code=str(result.get("code") or "TOOL_EXECUTION_ERROR"),
        )
    return result


def _resolve_cell_name(raw: str, names: list[str]) -> str | None:
    """Match a user-supplied cell address against the table's REAL cell names.

    Exact match first, then the uppercased form — NEVER a blind upper rewrite: on a >26-column
    table 'a1' (Writer's real name for column 27) and 'A1' are DIFFERENT cells, and upping the
    input would silently write the wrong one."""
    if raw in names:
        return raw
    up = raw.upper()
    return up if up in names else None


def _writer_named_cells(table: Any) -> list[str]:
    """Address list from ``getCellNames()`` — not ``range(cols)`` from ``getColumns()``.

    ``getColumns()`` is the first row's box count (``SwXTableColumns::getCount``;
    the ``IsTableComplex`` guard above that return is commented out). After
    merging A1:D1 on a 5×4 table it reports 1, so a ``range(cols)`` walk would skip D2.
    SwXTextTable::getCellNames (sw/source/core/unocore/unotbl.cxx) returns an
    empty list itself for a table without a format and does not throw. Any other
    failure is raised so a delete guard does not treat it as "no nested tables".
    """
    return list(table.getCellNames())


def _writer_grid_ok(table: Any, name: str, **extra: Any) -> dict[str, Any]:
    """Success payload after a Writer merge/split: fresh rows, cols and cell_names.

    The names are re-read because a merge or split renumbers cells per row; the model must
    address the next edit by these names, not the ones it read before.
    """
    rows, cols = table_dims(table)
    return {
        "status": "ok",
        "table_name": name,
        **extra,
        "rows": rows,
        "cols": cols,
        "cell_names": _writer_named_cells(table),
    }


def _resolve_writer_cells(doc: Any, name: str, raw_cells: list[str]) -> tuple[Any, list[str]]:
    """Resolve a Writer table and A1-style cell names against ``getCellNames()``."""
    table = _require_table(doc, name)
    names = _writer_named_cells(table)
    resolved: list[str] = []
    for raw in raw_cells:
        match = _resolve_cell_name(raw, names)
        if match is None:
            raise ValueError(_unknown_cell_message(raw, name, names))
        resolved.append(match)
    return table, resolved


def _unknown_cell_message(cell_raw: str, table_name: str, names: list[str]) -> str:
    if not names:
        sample = "none"
    elif len(names) <= 8:
        sample = ", ".join(names)
    else:
        sample = "%s, …, %s" % (", ".join(names[:8]), names[-1])
    return "Cell '%s' not in table '%s'. Its cells are: %s." % (
        cell_raw,
        table_name,
        sample,
    )


def _not_nested() -> dict[str, Any]:
    return {"is_nested": False, "parent_table": None, "parent_cell": None}


def _writer_nesting(
    doc: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, list[str]]], dict[str, int]]:
    """One pass: child nesting, parent hosted-in-cells, and ``len(getCellNames())``.

    Direct parent only — a grandchild reports the mid table, not the outer.
    ``cell_count`` is counted here so ``table_list`` does not walk names twice.
    """
    tables = _tables(doc)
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
        child_nesting.setdefault(name, _not_nested())
    return child_nesting, hosted, cell_counts


def _table_parent_text(table: Any) -> Any:
    """Containing XText via the top-left cell's ``ParentText`` (``getAnchor().getText()`` is always None)."""
    return uno_read(lambda: table.getCellByPosition(0, 0).getPropertyValue("ParentText"), None)


def _table_parent(table: Any) -> dict[str, Any] | None:
    """Nesting from the top-left cell's ``ParentText``: ``_not_nested()`` unless hosted in another cell.

    ``getAnchor().getText()`` is None for every text table. ``ParentText`` of the top-left
    cell is the containing XText: the body, a frame, a header or footer, or the host
    ``SwXCell`` (``SwXCell::getPropertyValue``, ``FN_UNO_PARENT_TEXT`` in ``unotbl.cxx`` ->
    ``sw::CreateParentXText`` in ``unoobj2.cxx``). None means the table is nested or
    unreadable, and the caller does the cell walk to name the host.
    """
    parent = _table_parent_text(table)
    if parent is None:
        return None
    return uno_read(
        lambda: None if parent.getImplementationName() == "SwXCell" else _not_nested(),
        None,
    )


def _nesting_for(doc: Any, table: Any, name: str) -> dict[str, Any]:
    """Direct-parent nesting dict for one table (full cell walk only for a table inside another table's cell)."""
    parent = _table_parent(table)
    if parent is not None:
        return parent
    return _writer_nesting(doc)[0].get(name, _not_nested())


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


def _struck_delete_count(doc: Any, cells: list[Any]) -> int | None:
    """Delete-redline count before a delete that will be recorded, when *cells* are all struck already; else None."""
    if not edit_is_recorded(doc) or not cells_all_tracked_deleted(cells, doc):
        return None
    return _delete_redline_count(doc)


def _nothing_new_struck(doc: Any, struck_before: int | None) -> bool:
    """True when a recorded delete of cells that were all struck added no Delete redline.

    ``_deletion_recorded`` counts such a delete as recorded, because a pending deletion it
    merges with also leaves the count level.
    """
    if struck_before is None:
        return False
    after = _delete_redline_count(doc)
    return after is not None and after <= struck_before


def _already_struck_result(result: dict[str, Any], what: str) -> dict[str, Any]:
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
    cell_names = _writer_named_cells(table)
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
                if cell.getString() == _EMPTY_ROW_ANCHOR:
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


def _column_edges(table: Any) -> list[list[int]]:
    """Per-row horizontal cell edges (0 .. _UNO_TABLE_COLUMN_SUM) from TableColumnSeparators."""
    rows = table.getRows()
    n_rows = int(rows.getCount())
    edges: list[list[int]] = []
    for r_idx in range(n_rows):
        seps = rows.getByIndex(r_idx).getPropertyValue("TableColumnSeparators")
        edges.append([0, *(int(s.Position) for s in seps), _UNO_TABLE_COLUMN_SUM])
    return edges


def _column_grid(table: Any) -> list[list[_Box]]:
    """Per-row boxes ``(cell_name_or_None, left, right)`` from ``getCellNames()`` and separators."""
    names = _writer_named_cells(table)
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
    grid = _column_grid(table)
    return [
        name
        for row, col in _column_band(grid, idx)
        if (name := grid[row][col][0]) is not None
    ]


def _band_cell_names(table: Any, axis: str, idx: int) -> list[str]:
    """Cell names in row or column *idx* of *table*."""
    if axis == "column":
        return _column_band_cells(table, idx)
    positions = {
        name: pos
        for name in _writer_named_cells(table)
        if (pos := writer_cell_position(name)) is not None
    }
    in_row = [(pos[0], name) for name, pos in positions.items() if pos[1] == idx]
    in_row.sort()
    return [name for _col, name in in_row]


def _row_spanning_cells(table: Any, idx: int) -> list[tuple[str, int]]:
    """Cells starting in row *idx* whose RowSpan exceeds 1, left to right, with that span."""
    spans = [
        (name, int(table.getCellByName(name).getPropertyValue("RowSpan")))
        for name in _band_cell_names(table, "row", idx)
    ]
    return [(name, span) for name, span in spans if span > 1]


def _cell_content(cell: Any) -> str | None:
    """Short label for what *cell* holds, or ``None`` when empty.

    Raw text counts, so a pending tracked deletion is content: removing it would lose the
    user's chance to reject it. Non-text portions and AT_PARAGRAPH objects come from the
    shared ``inventory_range_objects`` owner so row/column deletes and empty-replace table
    clearing agree on whether a cell is empty. Nested tables are the caller's earlier check.
    """
    # Writer getString() joins paragraphs with CRLF on Windows (SwUnoCursorHelper::GetTextFromPam).
    if normalize_linebreaks(cell.getString()).strip("\n"):
        return _TEXT_CONTENT
    objs = inventory_range_objects(None, cell, check_sections=False, include_paragraph_anchored=True)
    if not objs:
        return None
    label = objs[0].label
    article = "an" if label[:1].lower() in "aeiou" else "a"
    return f"{article} {label}"


def _protected_cells(table: Any, names: list[str]) -> list[str]:
    """The cells of *table* among *names* that are marked ``IsProtected``."""
    return [name for name in names if table.getCellByName(name).getPropertyValue("IsProtected")]


def _split_rows_call(row_span: int) -> str:
    """``table_split_cell`` call string for splitting a cell spanning *row_span* rows."""
    call = "table_split_cell (direction='rows', parts=%d)" % min(row_span, 20)
    if row_span > 20:
        return call + ", repeated while the delete is still refused"
    return call


def _row_refusal(cell_name: str, row_span: int, content: str) -> str:
    """Refusal message for deleting a row where a spanning non-empty cell starts."""
    prefix = (
        "Cannot delete this row: cell '%s' starts in it and spans %d rows, "
        "so its content (%s) would be deleted too. " % (cell_name, row_span, content)
    )
    call = _split_rows_call(row_span)
    if content == _TEXT_CONTENT:
        return prefix + (
            "Split it with %s, copy the text to keep into a lower part with table_set_cell "
            "(addresses from the returned cell_names), then delete the row. If table_get_cells "
            "shows the cell empty, its text is a pending tracked deletion: ask the user to accept "
            "or reject it first." % call
        )
    return prefix + (
        "table_set_cell cannot move that, so ask the user to move it out of the row. "
        "If the user agrees to lose it, split the cell with %s, then delete the row." % call
    )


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


def _wide_box(grid: list[list[_Box]], idx: int) -> tuple[int, int, int, int] | None:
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


def _column_refusal(table: Any, idx: int) -> str | None:
    """Refusal message when deleting column *idx* is blocked by merged/banner cells, or None."""
    grid = _column_grid(table)
    if idx >= max(len(row) for row in grid):
        return None  # check_table_band reports the plain out-of-range index
    if idx >= len(grid[0]):
        reason = (
            "Cannot delete column %d: a Writer column index counts the cells of the first row, "
            "and the first row has only %d." % (idx, len(grid[0]))
        )
    else:
        wide = _wide_box(grid, idx)
        if wide is None:
            return None
        row, col, span, doomed = wide
        reason = (
            "Cannot delete this column: cell '%s' spans %d columns, so %d columns "
            "would be deleted." % (grid[row][col][0], span, doomed)
        )
    return reason + (
        " Do not split cells to get around this: table_split_cell makes equal-width parts that may not "
        "line up with the other rows' columns, and the split is not recorded as a tracked change. "
        "Empty that column's cells (not protected ones) with table_set_cell instead "
        "(addresses from table_get_cells), or ask the user to delete the column."
    )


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


def _row_cells(table: Any, idx: int) -> list[Any]:
    return [table.getCellByName(n) for n in _band_cell_names(table, "row", idx)]


def _row_pending_deletion(doc: Any, table: Any, idx: int) -> bool:
    """True when accepting the pending changes removes row *idx*: tracked, and all its text struck."""
    return row_is_tracked(table, idx) and cells_all_tracked_deleted(_row_cells(table, idx), doc)


def _deleted_rows(doc: Any, table: Any) -> list[int]:
    """0-based indexes of the rows of *table* that are pending deletion."""
    return [i for i in range(table.getRows().getCount()) if _row_pending_deletion(doc, table, i)]


def _row_pending_insertion(doc: Any, table: Any, idx: int, spans: list[RedlineSpan]) -> bool:
    """True when row *idx* is a tracked row insertion: tracked, and one of its cells holds an Insert in *spans*."""
    if not row_is_tracked(table, idx):
        return False
    cells = _row_cells(table, idx)
    return not cells_all_tracked_deleted(cells, doc) and any(
        kind == "Insert" and any(uno_same(bounds[0], cell) for cell in cells) for kind, bounds in spans
    )


def _starts_with_row_insertion_anchor(cell: Any, spans: list[RedlineSpan]) -> bool:
    """True when *cell* starts with the U+200D of a pending Insert (Writer's tracked row insertion marker)."""
    if not cell.getString().startswith(_EMPTY_ROW_ANCHOR):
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
        else "row" if row is not None and _row_pending_insertion(doc, table, row[1], spans)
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
    """Refuse a recorded full-document replace when a leading table is another author's pending insertion.

    ``.uno:DeleteTable`` over another author's pending table stacks the deletion and drops
    that author's insertion, so Reject All keeps an empty table (``SwTableLine::UpdateTextChangesOnly``,
    ``sw/source/core/table/swtable.cxx``). The caller's own pending table is taken back
    cleanly by ``_delete_writer_table_tracked``.
    """
    names = [t.getName() for t in _leading_tables(doc)]
    for name, by in _pending_insertions(doc, names).items():
        if by != author:
            raise _pending_insertion_error("Table '%s'" % name, "table")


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


def _delete_band_tracked(doc: Any, uno_ctx: Any, table: Any, name: str, axis: str, idx: int) -> None:
    """Delete one Writer row or column as a tracked change via ``.uno:DeleteRows`` / ``.uno:DeleteColumns``."""
    def _band_locate_error() -> ValueError:
        return ValueError("Cannot locate %s %d in table '%s'." % (axis, idx, name))

    band = table.getRows() if axis == "row" else table.getColumns()
    check_table_band(band, "delete", idx, axis)
    band_names = _band_cell_names(table, axis, idx)
    if not band_names:
        raise _band_locate_error()
    if axis == "row":
        target_cell = band_names[0]
        # SwFEShell::DeleteRow (sw/source/core/frmedt/fetab.cxx) selects from the row's first box
        # to its last, and SwTable::CreateSelection (sw/source/core/table/swnewtable.cxx) extends
        # that selection down by either box's row span, so the rows below would be struck too.
        edge = next(
            (s for s in _row_spanning_cells(table, idx) if s[0] in (band_names[0], band_names[-1])), None
        )
        if edge is not None:
            cell_name, row_span = edge
            raise ToolExecutionError(
                "Cannot delete this row as a tracked change: cell '%s', first or last in the row, spans "
                "%d rows, so LibreOffice would mark the rows below for deletion too. Split it with %s, "
                "then delete the row."
                % (cell_name, row_span, _split_rows_call(row_span)),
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
    if axis == "row" and _row_pending_insertion(doc, table, idx, spans):
        raise _pending_insertion_error("The row at index %d of table '%s'" % (idx, name), "row")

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


def _mutate_or_rollback(doc: Any, uno_ctx: Any, title: str, apply: Callable[[], _T]) -> tuple[_T, bool]:
    """Run a Writer table mutation with optional review inside an undo rollback guard.

    Returns ``record_write``'s ``(result, recorded)`` tuple. A failed rollback raises
    ``RollbackFailedError`` from the guard because the band, table or cell edit may
    already be in the document.
    """
    # The guard stays outside record_mutation, which keeps its own undo group open while apply
    # runs: XUndoManager.undo refuses inside an open context (impl_doUndoRedo in
    # framework/source/fwe/helper/undomanagerhelper.cxx).
    with UndoStepOrRollback(doc, title):
        return record_write(doc, uno_ctx, apply)


def _protected_with_hosts(doc: Any, table: Any, names: list[str], nesting: dict[str, Any]) -> list[str]:
    """Protected cells among *names*, plus protected host cells up the nesting chain.

    The UI refuses edits inside a protected host cell (``SwFrame::IsProtected``, ``trvlfrm.cxx``,
    which walks up through the host cell frames), whereas ``IsProtected`` is not inherited on UNO
    cells, so the hosts are read one by one.
    """
    cells = _protected_cells(table, names)
    while nesting["is_nested"]:
        host_name, host_cell = nesting["parent_table"], nesting["parent_cell"]
        host = _get_table(doc, host_name)
        cells += ["%s of table '%s'" % (n, host_name) for n in _protected_cells(host, [host_cell])]
        nesting = _nesting_for(doc, host, host_name)
    return cells


def edit_lock(
    doc: Any,
    text_range: Any,
    *,
    cells: "Sequence[str]" = (),
    table: Any = None,
    replacing: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """The one protection guard. None when editing at *text_range* changes no protected content.

    UNO writes and ``mergeRange`` (``SwDoc::MergeTable``, ``sw/source/core/docnode/ndtbl.cxx``,
    which checks only DDE tables) ignore protection, whereas Writer's UI disables these commands
    via ``SfxDisableFlags::SwOnProtectedCursor`` (``sw/sdi/_tabsh.sdi``, ``_textsh.sdi``) and
    ``SwPaM::HasReadonlySel``. Checks sections first (``section_lock``, skipped when the
    document has none), then the range's own cell, the extra *cells* of the same table (a row,
    column, block or whole table) and every host cell.

    Table tools pass *table* and include the target cell(s) in *cells*: they already hold both,
    and ``cell.getText().createTextCursorByRange(cell.getStart())`` returns ``None`` in UNO when
    a cell starts with a nested table.
    """
    if doc.getTextSections().hasElements() is True and (
        lock := section_lock(
            doc,
            text_range,
            replacing=replacing,
            check_enclosed_formatted_sections=check_enclosed_formatted_sections,
        )
    ) is not None:
        return lock
    if table is None:
        cursor = text_range.getText().createTextCursorByRange(text_range.getStart())
        table = cursor.getPropertyValue("TextTable")
        if table is None:
            return None
        own = cursor.getPropertyValue("Cell").getPropertyValue("CellName")
        names = list(dict.fromkeys([own, *cells]))
    else:
        names = list(dict.fromkeys(cells))
    name = table.getName()
    protected = _protected_with_hosts(doc, table, names, _nesting_for(doc, table, name))
    if not protected:
        return None
    own_set = set(names)
    subject = ", ".join(f"{c} of table '{name}'" if c in own_set else c for c in protected)
    return EditLock(
        "CELLS_PROTECTED",
        subject,
        f"Protected cell(s) {subject} block this edit; nothing was changed. "
        "Ask the user to unprotect them first (Table > Unprotect Cells); do not change protected cells.",
    )


def raise_if_protected_cells(model: Any) -> None:
    """Refuse full_document when any body table has a protected cell.

    Uses the top-left cell's ``ParentText`` (``table.getAnchor().getText()`` is
    always None) so ``in_header_footer`` skips header/footer tables, including
    nested ones, while still checking body tables.
    """
    tables = model.getTextTables()
    if not tables.hasElements():
        return
    protected: list[str] = []
    for name in tables.getElementNames():
        table = tables.getByName(name)
        if in_header_footer(_table_parent_text(table)):
            continue
        for cell_name in _protected_cells(table, _writer_named_cells(table)):
            protected.append(f"{cell_name} of table '{name}'")
    if protected:
        raise ToolExecutionError(
            "Document has protected table cell(s) (%s) and target='full_document' would delete them; "
            "nothing was changed. Edit the text outside them with target='search' "
            "(old_content, or anchors that do not span a protected cell). "
            "Only if the user wants them replaced, ask the user to unprotect the cells first (Table > Unprotect Cells)."
            % ", ".join(protected),
            code="CELLS_PROTECTED",
        )


def _require_no_protected_cells(doc: Any, table: Any, *, from_clear: bool = False) -> None:
    """Refuse to delete a table that has, or sits inside, a protected cell or protected section.

    LibreOffice's Delete Table does nothing then (SwDoc::DeleteRowCol, ndtbl.cxx; SwEditShell::Delete,
    eddel.cxx), but SwXTextTable::dispose (unotbl.cxx) passes RowColMode::DeleteProtected, so
    removeTextContent would delete it. Like LibreOffice, cells of tables nested inside do not count.
    """
    names = _writer_named_cells(table)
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
        if _table_pending_insertion(doc, table, name, redline_spans(doc)):
            raise _pending_insertion_error("Table '%s'" % name, "table")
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


def _hosted_in_band(table: Any, axis_arg: str, idx: int) -> list[str]:
    """Nested table names hosted in the row/column about to be deleted.

    Cell names renumber per row after a merge, so a column is found from row
    geometry rather than column index alone.
    """
    hosted: list[str] = []
    for cell_name in _band_cell_names(table, axis_arg, idx):
        cell = uno_read(lambda: table.getCellByName(cell_name), FAILED)
        if cell is not FAILED:
            hosted.extend(cell_hosted_table_names(cell))
    return list(dict.fromkeys(hosted))


class TableList(ToolWriterTableBase):
    name: str | None = "table_list"
    description: str = (
        "List tables with name, rows, cols, and cell_count. "
        "Writer: if cell_count is not rows times cols the table is not a rectangle — use "
        "table_get_cells cells. "
        "Each row includes nesting (direct parent table/cell) and nested_in_cells (host cells that "
        "contain nested tables — table_set_cell keeps those tables; do not delete the host row/column). "
        "Writer: deleted_rows (0-based) lists rows pending deletion as a tracked change; their cells read empty. "
        "Draw/Impress: also page and shape index; cell_count is rows times cols."
    )
    is_mutation: bool | None = False
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        if is_draw(ctx.doc):
            out = draw_tables.list_draw_tables(ctx.doc)
            return {"status": "ok", "count": len(out), "tables": out}
        tables = _tables(ctx.doc)
        nesting_by_name, hosted, cell_counts = _writer_nesting(ctx.doc)
        out = []
        for name in tables.getElementNames():
            try:
                table_obj = tables.getByName(name)
                rows, cols = table_dims(table_obj)
            except Exception as exc:
                # One bad or corrupt table must not fail the whole table_list call:
                # re-raise document disposal, log a warning, and skip the table.
                if is_disposal(exc):
                    raise
                log.warning("table_list: skipping unreadable table '%s': %s", name, exc)
                continue
            cell_count = cell_counts.get(name)
            if cell_count is None:
                cell_count = rows * cols
            entry = {
                "name": name,
                "rows": rows,
                "cols": cols,
                "cell_count": cell_count,
                "nesting": nesting_by_name[name],
                "nested_in_cells": hosted.get(name, {}),
            }
            deleted_rows = _deleted_rows(ctx.doc, table_obj)
            if deleted_rows:
                entry["deleted_rows"] = deleted_rows
            out.append(entry)
        return {"status": "ok", "count": len(out), "tables": out}


def _cell_text(deletions: TrackedDeletions, cell: Any, hosted: list[str]) -> str:
    """Visible plain text of *cell*, without a leading empty-row anchor.

    Host cells omit concatenated inner-table text. ``get_string_without_tracked_deletions``
    hides pending tracked deletions: ``getString()`` also returns deleted text, so a pending
    "velha" -> "nova" would otherwise read "celula novavelha". The U+200D that LibreOffice
    puts first in a tracked inserted or deleted row is left out, so a cell holding only that
    anchor reads as empty and the model does not take the marker for cell text.
    """
    state = deletions.state_at(cell)
    text = cell_plain_siblings(cell, state) if hosted else get_string_without_tracked_deletions(cell, state)
    return text.removeprefix(_EMPTY_ROW_ANCHOR)


class TableGetCells(ToolWriterTableBase):
    name: str | None = "table_get_cells"
    description: str = (
        "Return Writer cell text as cells (name map) and Draw/Impress as matrix (row-major by position). "
        "Empty string is an empty cell; a missing name is not a cell. "
        "Writer: deleted_rows (0-based) lists rows pending deletion as a tracked change; their cells read "
        "empty, and table_set_cell refuses to write into them. "
        "A failed Draw/Impress cell read is an error, not an empty string. "
        "Writer: rows and cols can be smaller than the real grid when cells are merged — follow cells. "
        "Draw/Impress: read matrix; when cell is set, matrix is that one cell only. "
        "Optional cell reads one address (Writer via getCellNames, Draw via A1). "
        "Writer host cells that contain nested tables return only the host cell's own paragraphs; "
        "nested_in_cells names those cells. "
        "table_set_cell on a host cell updates that host text and leaves nested tables."
    )
    is_mutation: bool | None = False
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Table name from table_list."},
            "cell": {
                "type": "string",
                "description": "Optional. One A1-style address; return that cell only.",
            },
            "page": _PAGE_PROPERTY,
            "index": {"type": "integer", "description": "Draw/Impress: shape index on the page."},
        },
        "required": [],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = str(kwargs.get("name") or "").strip()
        cell_raw = str(kwargs.get("cell") or "").strip()
        try:
            if is_draw(ctx.doc):
                entry = draw_tables.resolve_draw_table(ctx.doc, name=name, page=kwargs.get("page"), index=kwargs.get("index"))
                payload = _draw_ok(entry, name, rows=entry.get("rows"), cols=entry.get("cols"))
                if cell_raw:
                    text = draw_tables.get_draw_cell(entry, cell_raw)
                    payload["cell"] = cell_raw
                    payload["matrix"] = [[text]]
                else:
                    payload["matrix"] = draw_tables.get_draw_cells(entry)
                return payload
            table = _require_table(ctx.doc, name)
            rows, cols = table_dims(table)
            all_cell_names = _writer_named_cells(table)
            resolved = ""
            if cell_raw:
                match = _resolve_cell_name(cell_raw, all_cell_names)
                if match is None:
                    return self._tool_error(_unknown_cell_message(cell_raw, name, all_cell_names))
                resolved = match
                cell_names = [resolved]
            else:
                cell_names = all_cell_names

            deletions = TrackedDeletions(ctx.doc)
            cells: dict[str, str] = {}
            nested_in_cells: dict[str, list[str]] = {}
            for cell_name in cell_names:
                try:
                    c = table.getCellByName(cell_name)
                    hosted = cell_hosted_table_names(c)
                    if hosted:
                        nested_in_cells[cell_name] = hosted
                    cells[cell_name] = _cell_text(deletions, c, hosted)
                except Exception as exc:
                    # One unreadable cell is logged and left out of the result; disposal re-raises.
                    if is_disposal(exc):
                        raise
                    log.warning("table_get_cells: could not read cell '%s' in table '%s': %s", cell_name, name, exc)
            if resolved and resolved not in cells:
                return self._tool_error(
                    "Could not read cell '%s' in table '%s'." % (cell_raw, name)
                )
            writer_payload: dict[str, Any] = {
                "status": "ok",
                "table_name": name,
                "rows": rows,
                "cols": cols,
                "cell_names": list(cells),
                "cells": cells,
                "nesting": _nesting_for(ctx.doc, table, name),
                "nested_in_cells": nested_in_cells,
            }
            if resolved:
                writer_payload["cell"] = resolved
            deleted_rows = _deleted_rows(ctx.doc, table)
            if deleted_rows:
                writer_payload["deleted_rows"] = deleted_rows
            return writer_payload
        except ValueError as ve:
            return self._tool_error(str(ve))


def _cell_paragraphs(cell: Any) -> list[Any]:
    """Paragraph elements directly owned by *cell*."""
    enum = uno_read(lambda: cell.createEnumeration(), None)
    if enum is None:
        return []
    return [el for el in iter_elements(enum) if supports_service(el, "com.sun.star.text.Paragraph")]


def _set_plain_cell_paragraphs(
    session: EditReviewSession,
    doc: Any,
    cell: Any,
    paras: list[Any],
    new_text: str,
    deletions: TrackedDeletions,
    *,
    para0_start: Any = None,
) -> html_import_styles.FormattingOutcome:
    """Write *new_text* lines onto *cell* paragraph by paragraph so ``\\n`` never merges paragraphs.

    If any differing line's raw text already equals its requested line, returns
    ``FORMATTING_UNCHANGED`` before writing anything so the caller refuses with
    ``CELL_TEXT_IS_PENDING_DELETION``. Otherwise changed lines go through
    ``record_preserve_replace``, returning the strongest ``FormattingOutcome`` across
    all touched lines.
    """
    lines = new_text.split("\n")
    common = min(len(paras), len(lines))

    def _line(i: int) -> Any:
        cur = cell.createTextCursorByRange(para0_start if i == 0 and para0_start is not None else paras[i].getStart())
        cur.gotoRange(paras[i].getEnd(), True)
        return cur

    # Read every line before the first write: *deletions* holds the redlines from before this edit.
    shown = [deletions.text_of(_line(i)) for i in range(common)]
    # A differing line whose raw text already matches holds the requested text only as another
    # author's pending deletion; writing the other lines would report ok while Accept All drops it.
    if any(
        shown[i] != lines[i] and normalize_linebreaks(_line(i).getString()) == lines[i]
        for i in range(common)
    ):
        return html_import_styles.FORMATTING_UNCHANGED
    report = html_import_styles.WriteReport(formatting=html_import_styles.FORMATTING_UNCHANGED)
    for i in range(common):
        if shown[i] != lines[i]:
            line_outcome = record_preserve_replace(
                session, doc, _line(i), lines[i], session.enabled
            )
            report.note_formatting(line_outcome)
    if len(lines) > len(paras):
        def _append_lines() -> None:
            cur = cell.createTextCursor()
            cur.gotoEnd(False)
            for line in lines[len(paras):]:
                cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                cur.gotoEnd(False)
                cell.insertString(cur, line, False)
                cur.gotoEnd(False)

        session.record_mutation(_append_lines)
        report.note_formatting(html_import_styles.FORMATTING_KEPT)
    elif len(lines) < len(paras):
        def _trim_lines() -> None:
            cur = cell.createTextCursorByRange(paras[len(lines) - 1].getEnd())
            cur.gotoEnd(True)
            cur.setString("")

        session.record_mutation(_trim_lines)
        report.note_formatting(html_import_styles.FORMATTING_KEPT)
    return report.formatting


class TableSetCell(ToolWriterTableBase):
    name: str | None = "table_set_cell"
    description: str = (
        "Set the plain-text content of ONE table cell, addressed A1-style (e.g. 'B2'). "
        "Writer: the new text keeps the character formatting of the text it replaces, writing the "
        "cell's current text changes nothing, and the write is recorded as a tracked change while "
        "Track Changes or review mode is on. A cell holding a formula or a number value becomes plain "
        "text (the formula is removed); while changes are recorded such a cell is refused "
        "(CELL_VALUE_NOT_TRACKABLE), because rejecting would not bring the formula back. A cell that "
        "hosts a nested table keeps that table and rewrites only the host paragraphs; edit the nested "
        "table by its own name. Refuses a protected cell or a cell in a protected section "
        "(CELLS_PROTECTED, PROTECTED_SECTION), a cell in a row pending "
        "deletion (MATCH_CROSSES_DELETION), a cell carrying another author's pending formatting "
        "change (MATCH_CROSSES_FORMAT_CHANGE), while changes are recorded a cell holding another "
        "author's pending insertion of its table or row (CELL_IN_PENDING_INSERTION), and, while "
        "Track Changes is off, a cell holding a pending tracked deletion (MATCH_CROSSES_DELETION), "
        "another author's pending insertion (MATCH_IN_PENDING_INSERTION), or a cell in a row another "
        "author inserted as a pending change (MATCH_IN_PENDING_INSERTION); for a cell that hosts "
        "nested tables only its host paragraphs are checked."
    )
    is_mutation: bool | None = True
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Table name from table_list."},
            "cell": {"type": "string", "description": "A1-style cell address, e.g. 'B2'."},
            "text": {"type": "string", "description": "New plain text for the cell."},
            "page": _PAGE_PROPERTY,
            "index": {"type": "integer", "description": "Draw/Impress: shape index on the page."},
        },
        "required": ["cell", "text"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = str(kwargs.get("name") or "").strip()
        cell_raw = kwargs["cell"].strip()
        # type/required checks are done by the tool schema in ToolRegistry
        text = kwargs["text"]
        try:
            if is_draw(ctx.doc):
                entry = draw_tables.resolve_draw_table(ctx.doc, name=name, page=kwargs.get("page"), index=kwargs.get("index"))
                old, new = draw_tables.set_draw_cell(entry, cell_raw, text)
                return _draw_ok(
                    entry,
                    name,
                    cell=cell_raw,
                    old_text=old,
                    new_text=new,
                )
            table = _require_table(ctx.doc, name)
            names = _writer_named_cells(table)
            cell_name = _resolve_cell_name(cell_raw, names)
            if cell_name is None:
                return self._tool_error(
                    _unknown_cell_message(cell_raw, name, names)
                )
            cell = table.getCellByName(cell_name)
            nested = cell_hosted_table_names(cell)
            deletions = TrackedDeletions(ctx.doc)
            new = text
            result: dict[str, Any] = {
                "status": "ok",
                "table_name": name,
                "cell": cell_name,
                "old_text": _cell_text(deletions, cell, nested),
                "new_text": new,
            }
            if nested:
                result["nested_tables"] = nested
            if result["old_text"] == normalize_linebreaks(new):
                return result
            if (lock := edit_lock(ctx.doc, cell, cells=(cell_name,), table=table, replacing=True)) is not None:
                return lock.error()
            pos = writer_cell_position(cell_name)
            if pos is not None and _row_pending_deletion(ctx.doc, table, pos[1]):
                return self._tool_error(_STRUCK_ROW_REFUSAL % (cell_name, name), code="MATCH_CROSSES_DELETION")
            _kept, format_refusal, own_format = format_change_check(
                ctx.doc,
                list(host_paragraphs(cell)) if nested else [cell],
            )
            if format_refusal is not None:
                return format_refusal
            normalized_new = normalize_linebreaks(new)
            paras: list[Any] = []
            if not nested and not is_value_or_formula_cell(cell):
                paras = _cell_paragraphs(cell)
                if len(paras) > 1 or (len(paras) == 1 and "\n" in normalized_new):
                    blockers = plain_text_blockers(ctx.doc, cell, check_paragraphs=False)
                    if blockers:
                        return self._tool_error(
                            "Cannot edit cell %s of table '%s' with table_set_cell because it contains "
                            "more than plain text (%s). Use apply_content with target='search' and "
                            "old_content instead." % (cell_name, name, ", ".join(blockers)),
                            code="RICH_CONTENT_NOT_SUPPORTED",
                        )
            uno_ctx = resolve_uno_context(ctx)
            session = EditReviewSession(ctx.doc, uno_ctx, enabled=review_recording_enabled())

            def _apply() -> tuple[html_import_styles.FormattingOutcome, bool]:
                recording = is_recording_changes(ctx.doc)
                if nested:
                    # setString on a host cell wipes nested TextTables, so only host paragraphs are
                    # written and those paragraphs are what is checked.
                    if not recording:
                        hosts = list(host_paragraphs(cell))
                        _refuse_unrecorded_cell_write(
                            ctx.doc, uno_ctx, deletions, hosts, cell_name, name
                        )
                        if (obj_lock := range_replace_lock(ctx.doc, hosts, check_sections=False)) is not None:
                            raise ToolExecutionError(obj_lock.message, code=obj_lock.code)
                    session.record_mutation(lambda: set_host_paragraphs(cell, new))
                    return html_import_styles.FORMATTING_KEPT, recording
                spans = redline_spans(ctx.doc) if recording else []
                span = cell.createTextCursor()
                span.gotoStart(False)
                if recording and _starts_with_row_insertion_anchor(cell, spans):
                    # Writer keeps a tracked row insertion only through that anchor's Insert
                    # redline, so replacing it would make Reject All keep the row.
                    span.goRight(1, False)
                span.gotoEnd(True)
                if recording:
                    refuse_edit_over_pending_insertion(ctx.doc, span, review_authors.office_author(uno_ctx), spans)
                # An untracked replace writes into the struck run or splits new text out of
                # another author's insertion, and setString removes a deletion.
                else:
                    _refuse_unrecorded_cell_write(ctx.doc, uno_ctx, deletions, [span], cell_name, name)
                # SwXCell::setString (sw_setString, unotbl.cxx) clears the formula and value. An
                # in-place replace would keep them, and Writer would recompute the cell text over
                # the edit.
                if is_value_or_formula_cell(cell):
                    guard_value_or_formula_cell(
                        ctx.doc,
                        cell,
                        recording=recording,
                        cell_label="Cell %s of table '%s'" % (cell_name, name),
                    )
                    session.record_mutation(lambda: cell.setString(new))
                    return html_import_styles.FORMATTING_RESET, recording
                if paras and (len(paras) > 1 or "\n" in normalized_new):
                    outcome = _set_plain_cell_paragraphs(
                        session,
                        ctx.doc,
                        cell,
                        paras,
                        normalized_new,
                        deletions,
                        para0_start=span.getStart(),
                    )
                elif normalize_linebreaks(span.getString()) == normalized_new:
                    # Raw text already matches (only struck deletions make visible text differ):
                    # skip so record_preserve_replace does not insert a duplicate beside the deletion.
                    outcome = html_import_styles.FORMATTING_UNCHANGED
                else:
                    # Surgical per-word replace keeps run formatting and neighbouring deletions
                    # intact; the outer run_in_undo_group rolls back the batch if a sub-edit fails.
                    outcome = record_preserve_replace(
                        session, ctx.doc, span, normalized_new, session.enabled
                    )
                # The visible text differs (checked above), so FORMATTING_UNCHANGED means the
                # requested text (or, multi-line, some changed line of it) already sits in the cell
                # as a pending deletion.
                if outcome == html_import_styles.FORMATTING_UNCHANGED:
                    raise ToolExecutionError(
                        "Cell %s of table '%s' already holds this text as a pending tracked deletion, "
                        "so nothing was written. To bring it back the user rejects that deletion; "
                        "do not accept or reject it yourself." % (cell_name, name),
                        code="CELL_TEXT_IS_PENDING_DELETION",
                    )
                return outcome, recording

            outcome, recorded = run_in_undo_group(
                ctx.doc,
                session,
                _apply,
                title=_("WriterAgent: Set table cell"),
                what="this table cell edit",
            )
            html_import_styles.apply_formatting_outcome(result, outcome)
            if own_format:
                flag_unrejectable_style(result, OWN_FORMAT_CHANGE_WARNING)
            if recorded:
                flag_tracked(result)
            return result
        except ValueError as ve:
            return self._tool_error(str(ve))


def _insert_cursor_cell(table: Any, axis: str, idx: int, count: int) -> str:
    """Cell box ``SwXTableRows``/``SwXTableColumns::insertByIndex`` (``unotbl.cxx``) put the cursor in.

    Resolves ``sw_GetCellName(0, idx)`` / ``(idx, 0)``, or the last row's first box /
    first row's last box when appending at *count*. Writer disables Insert Rows/Columns
    when the caret's cell is protected (``_tabsh.sdi``).
    """
    if axis == "row":
        row_cells = _band_cell_names(table, "row", min(idx, count - 1))
        return row_cells[0] if row_cells else "A1"
    first = _band_cell_names(table, "row", 0)
    return first[min(idx, len(first) - 1)] if first else "A1"


class ManageTableStructure(ToolWriterTableBase):
    """Insert or delete one row or column of a Writer or Draw/Impress table."""

    name: str | None = "table_manage_structure"
    description: str = (
        "Insert or delete one table row or column. "
        "index is 0-based (for insert, equal to the current count appends at the end). "
        "Cannot delete the last remaining row or column. "
        "A Writer column index counts the cells of the first row. An insert shifts later indexes at once, "
        "also while changes are recorded; a tracked delete shifts nothing until the user accepts it. "
        "Writer: refuses delete if the row/column hosts a nested table (that would destroy it); "
        "refuses to delete a row or column that holds a protected cell, or to insert at a protected cell, and refuses both in a protected section; "
        "refuses to delete a row in which a non-empty cell spanning several rows starts (as a tracked change, also an empty one that is first or last in the row); "
        "refuses to delete a column that a wider (merged) cell covers together with other columns; "
        "while changes are recorded, refuses to delete from a table, or delete a row, that is itself a "
        "pending tracked insertion (TABLE_DELETE_NOT_TRACKABLE); "
        "when Track Changes or review mode is on, insert and delete are recorded as tracked changes."
    )
    is_mutation: bool | None = True
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "action": enum_param(["insert", "delete"], "insert or delete one band member."),
            "axis": enum_param(["row", "column"], "Whether to edit rows or columns."),
            "name": {"type": "string", "description": "Table name from table_list."},
            "index": {
                "type": "integer",
                "description": "0-based row or column index (insert at count = append).",
            },
            "page": _PAGE_PROPERTY,
            "shape_index": {
                "type": "integer",
                "description": "Draw/Impress: table shape index (not the row/column index).",
            },
        },
        "required": ["action", "axis", "index"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        action = kwargs["action"]
        axis_arg = kwargs["axis"]
        name = str(kwargs.get("name") or "").strip()
        # type/required checks are done by the tool schema in ToolRegistry
        idx = kwargs["index"]
        if idx < 0:
            return self._tool_error("index must be non-negative.")
        insert = action == "insert"
        try:
            if is_draw(ctx.doc):
                entry = draw_tables.resolve_draw_table(
                    ctx.doc,
                    name=name,
                    page=kwargs.get("page"),
                    index=kwargs.get("shape_index"),
                )
                rows, cols = draw_tables.manage_draw_structure(entry, action, axis_arg, idx)
                return _draw_ok(entry, name, rows=rows, cols=cols)
            table = _require_table(ctx.doc, name)
            band = table.getRows() if axis_arg == "row" else table.getColumns()
            count = band.getCount()
            if insert and idx <= count:
                cursor_cell = _insert_cursor_cell(table, axis_arg, idx, count)
                if (lock := edit_lock(ctx.doc, table.getCellByName(cursor_cell), cells=(cursor_cell,), table=table)) is not None:
                    return lock.error()
            band_names = _band_cell_names(table, axis_arg, idx) if not insert else []
            if not insert and idx < count and count > 1:
                nested = _hosted_in_band(table, axis_arg, idx)
                if nested:
                    return self._tool_error(
                        "Cannot delete this %s: it contains nested table(s) %s. If the user wants them gone too, "
                        "delete them first with table_delete (name=...), then delete the %s; a nested table whose "
                        "deletion is recorded as a tracked change stays until the user accepts it. Otherwise leave "
                        "the %s and edit its other cells with table_set_cell."
                        % (axis_arg, ", ".join(nested), axis_arg, axis_arg)
                    )
                # SwDoc::DeleteRow / DeleteCol (ndtbl.cxx) skip protected cells silently.
                if (lock := edit_lock(ctx.doc, table.getCellByName(band_names[0]), cells=band_names, table=table)) is not None:
                    return lock.error()
                if axis_arg == "row":
                    # PrepareDelBoxes (sw/source/core/table/swnewtable.cxx) hands the covered box below only
                    # the remaining span, so whatever the spanning cell holds goes with its start row.
                    for cell_name, row_span in _row_spanning_cells(table, idx):
                        found = _cell_content(table.getCellByName(cell_name))
                        if found is not None:
                            return self._tool_error(
                                _row_refusal(cell_name, row_span, found),
                                code="ROW_HAS_SPANNING_CELL",
                            )
            # Outside the idx < count and count > 1 block because count is row 0's box count (SwXTableColumns::getCount).
            if not insert and axis_arg == "column":
                refusal = _column_refusal(table, idx)
                if refusal is not None:
                    return self._tool_error(refusal, code="COLUMN_HAS_SPANNING_CELL")
            uno_ctx = resolve_uno_context(ctx)
            struck_before: int | None = None
            if insert:
                # While recording, SwTable::InsertRow_ (sw/source/core/doc/tblrwcl.cxx) and NewInsertCol
                # (sw/source/core/table/swnewtable.cxx) record the new band as a tracked insertion,
                # with a U+200D dummy character in its cells.
                _unused, tracked = record_write(ctx.doc, uno_ctx, lambda: edit_table_band(band, action, idx, axis_arg))
            else:
                band_cells = [table.getCellByName(n) for n in band_names]
                struck_before = _struck_delete_count(ctx.doc, band_cells)

                def _apply() -> bool:
                    if uno_read(lambda: is_recording_changes(ctx.doc), False):
                        _delete_band_tracked(ctx.doc, uno_ctx, table, name, axis_arg, idx)
                        return True
                    edit_table_band(band, action, idx, axis_arg)
                    # removeByIndex ignores the outcome of SwDoc::DeleteRow/DeleteCol, and a
                    # protected cell merged from above is not in the band's names but may still block.
                    if band.getCount() == count:
                        raise ToolExecutionError(
                            "LibreOffice left this %s in place. A protected merged cell may reach into it "
                            "(the user can clear that with Table > Unprotect Cells), or the table may be a DDE link. "
                            "Leave it and tell the user; other rows and columns can still be deleted."
                            % axis_arg,
                            code="TABLE_BAND_NOT_DELETED",
                        )
                    return False

                undo_title = _("WriterAgent: Delete row") if axis_arg == "row" else _("WriterAgent: Delete column")
                tracked, _recorded = _mutate_or_rollback(ctx.doc, uno_ctx, undo_title, _apply)
            rows, cols = table_dims(table)
            result: dict[str, Any] = {"status": "ok", "table_name": name, "rows": rows, "cols": cols}
            label = "Row" if axis_arg == "row" else "Column"
            if tracked and _nothing_new_struck(ctx.doc, struck_before):
                return _already_struck_result(result, label)
            if tracked and insert:
                flag_tracked(result)
            elif tracked:
                result["message"] = (
                    "%s marked for deletion as a tracked change: it stays in the table, "
                    "so later indexes do not shift, until the user accepts."
                    % label
                )
                flag_tracked(result)
            return result
        except ValueError as ve:
            return self._tool_error(str(ve))


def _block_cell_names(table: Any, first: str, last: str) -> list[str]:
    """Cell names inside the rectangle defined by *first* and *last* (corners only if non-A1).

    LibreOffice grows the block over merged cells it cuts through, and those extra cells are not checked.
    """
    p1 = writer_cell_position(first)
    p2 = writer_cell_position(last)
    if p1 is None or p2 is None:
        return [first, last]
    c0, r0 = min(p1[0], p2[0]), min(p1[1], p2[1])
    c1, r1 = max(p1[0], p2[0]), max(p1[1], p2[1])
    return [
        n for n in _writer_named_cells(table)
        if (pos := writer_cell_position(n)) is not None and c0 <= pos[0] <= c1 and r0 <= pos[1] <= r1
    ]


class TableMergeCells(ToolWriterTableBase):
    """Merge a rectangular block of Writer table cells into one cell."""

    name: str | None = "table_merge_cells"
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True
    description: str = (
        "Merge a rectangular block of Writer table cells into one cell. Each merged cell's text "
        "becomes its own paragraph, empty cells add nothing, and nested tables are kept. If the "
        "block cuts through an already-merged cell, LibreOffice grows the block to cover it. Cell "
        "names are renumbered per row afterwards (after merging A1:B2 in a 3×3 table the old C1 "
        "is B1), so use the returned cell_names or table_get_cells before the next edit. Ctrl+Z "
        "undoes it in one step. Not a tracked change even when review mode is on. "
        "Refuses a block with a protected cell or inside a protected section."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Table name from table_list."},
            "cell_range": {
                "type": "string",
                "description": "Two corner addresses joined by ':', e.g. 'A1:B2' (either order).",
            },
        },
        "required": ["name", "cell_range"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        corners = [part.strip() for part in kwargs["cell_range"].split(":")]
        if len(corners) != 2 or not all(corners):
            return self._tool_error(
                "cell_range must be two cell addresses joined by ':', e.g. 'A1:B2'.",
                code="INVALID_PARAM",
            )
        try:
            table, (first, last) = _resolve_writer_cells(ctx.doc, name, corners)
        except ValueError as ve:
            return self._tool_error(str(ve))
        if first == last:
            return self._tool_error("cell_range must cover at least two cells.", code="INVALID_PARAM")
        if (lock := edit_lock(ctx.doc, table.getCellByName(first), cells=_block_cell_names(table, first, last), table=table)) is not None:
            return lock.error()
        # createCursorByCellName raises a bare RuntimeException on a name that is not a real cell
        # (e.g. lower-case 'a1'), so both corners are resolved against getCellNames() first.
        cursor = table.createCursorByCellName(first)
        # SwDoc::MergeTable sets RedlineFlags::Ignore (sw/source/core/docnode/ndtbl.cxx), so merges
        # are never recorded as tracked changes; this is not wrapped in record_write.
        # mergeRange returns False on a DDE table or an old-model table whose block LibreOffice rejects.
        if not (cursor.gotoCellByName(last, True) and cursor.mergeRange()):
            return self._tool_error(
                "LibreOffice could not merge %s:%s in table '%s'. "
                "Leave the cells as they are and edit their text with table_set_cell."
                % (first, last, name)
            )
        # After mergeRange the cursor sits on the merged box, so getRangeName() is its name.
        result = _writer_grid_ok(table, name, merged_cell=str(cursor.getRangeName()))
        flag_untracked(
            result,
            ctx.doc,
            _("LibreOffice cannot record merging table cells as a tracked change, so the cells were merged directly "
              "and rejecting changes does not split them again (Ctrl+Z undoes it). Tell the user."),
        )
        return result


class TableSplitCell(ToolWriterTableBase):
    """Split one Writer table cell into 2-20 parts as rows or columns."""

    name: str | None = "table_split_cell"
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True
    description: str = (
        "Split one Writer table cell into 2-20 parts, as rows or as columns. The cell's text and "
        "any nested table stay in the first part; the new parts are empty. Splitting a merged cell "
        "into as many parts as it spans undoes the merge. Cell names are renumbered afterwards, so "
        "use the returned cell_names. Ctrl+Z undoes it in one step. While changes are recorded, a split "
        "into rows is a tracked change; a split into columns never is. "
        "Refuses a protected cell, or one in a protected section or protected host cell."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Table name from table_list."},
            "cell": {"type": "string", "description": "A1-style cell address from cell_names."},
            "direction": enum_param(
                ["rows", "columns"],
                "rows stacks the parts top to bottom; columns puts them side by side.",
            ),
            "parts": {
                "type": "integer",
                "minimum": 2,
                "maximum": 20,
                "description": "Number of cells the cell becomes (2-20).",
            },
        },
        "required": ["name", "cell", "direction", "parts"],
    }

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = kwargs["name"].strip()
        cell_raw = kwargs["cell"].strip()
        direction = kwargs["direction"]
        parts = kwargs["parts"]
        # Upper bound matches the Split Cells dialog spin button (cui/uiconfig/ui/splitcellsdialog.ui,
        # adjustment upper 20). The UNO path skips the dialog's minimum-width check.
        if not 2 <= parts <= 20:
            return self._tool_error("parts must be an integer from 2 to 20.", code="INVALID_PARAM")
        try:
            table, (cell_name,) = _resolve_writer_cells(ctx.doc, name, [cell_raw])
        except ValueError as ve:
            return self._tool_error(str(ve))
        # SwDoc::SplitTable (ndtbl.cxx) refuses only DDE tables; Writer disables FN_TABLE_SPLIT_CELLS here (_tabsh.sdi).
        if (lock := edit_lock(ctx.doc, table.getCellByName(cell_name), cells=(cell_name,), table=table)) is not None:
            return lock.error()
        cursor = table.createCursorByCellName(cell_name)
        # Count is the number of new cells, and Horizontal=True adds horizontal dividing lines
        # (more rows): SwXTextTableCursor::splitRange passes !Horizontal as bVert to SwDoc::SplitTable.
        # While recording, a split into rows of a new-model table goes through SwTable::NewSplitRow ->
        # InsertSpannedRow -> InsertRow_ (sw/source/core/table/swnewtable.cxx, doc/tblrwcl.cxx), which
        # records the new rows and Reject All removes them; SwTable::SplitCol (tblrwcl.cxx) records
        # nothing. A legacy old-model table splits rows through OldSplitRow (tblrwcl.cxx), which also
        # records nothing, but UNO does not expose the table model, so such a split is reported tracked.
        split, recorded = record_write(
            ctx.doc, resolve_uno_context(ctx), lambda: cursor.splitRange(parts - 1, direction == "rows")
        )
        if not split:
            return self._tool_error(
                "LibreOffice could not split cell %s in table '%s'. "
                "Leave the cells as they are and edit their text with table_set_cell."
                % (cell_name, name)
            )
        result = _writer_grid_ok(table, name, cell=cell_name, direction=direction, parts=parts)
        if recorded and direction == "rows":
            flag_tracked(result)
        else:
            flag_untracked(
                result,
                ctx.doc,
                _("LibreOffice records splitting a table cell into rows but not into columns, so this split "
                  "was made directly and rejecting changes does not undo it (Ctrl+Z does). Tell the user."),
            )
        return result


class TableInsert(ToolWriterTableBase):
    name: str | None = "table_insert"
    description: str = (
        "Insert a table. Writer: text table at the view cursor (or document end); "
        "pass parent + cell to nest inside an existing table cell (inserts at the cell end). "
        "Refuses a protected host cell or a caret in a protected section. "
        "Draw/Impress: TableShape. parent/cell are Writer-only. "
        "Optional data is a 2D array of cell strings."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "rows": {"type": "integer", "description": "Number of rows"},
            "columns": {"type": "integer", "description": "Number of columns"},
            "data": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "string"}},
                "description": "2D cell strings",
            },
            "parent": {
                "type": "string",
                "description": "Writer: host table name from table_list (requires cell).",
            },
            "cell": {
                "type": "string",
                "description": "Writer: A1-style host cell (requires parent).",
            },
            "page": page_index_param("Draw/Impress only; the active page if omitted."),
            "x": {"type": "integer", "description": "Draw/Impress: X position, 1/100 mm (default: 3000)"},
            "y": {"type": "integer", "description": "Draw/Impress: Y position, 1/100 mm (default: 4000)"},
            "width": {"type": "integer", "description": "Draw/Impress: width, 1/100 mm (default: 20000)"},
            "height": {"type": "integer", "description": "Draw/Impress: height, 1/100 mm (default: 10000)"},
        },
        "required": ["rows", "columns"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        parent = str(kwargs.get("parent") or "").strip()
        cell_raw = str(kwargs.get("cell") or "").strip()
        try:
            # Inside the try so a ValueError from insert_draw_table becomes a tool error like the Writer path's.
            if is_draw(ctx.doc):
                if parent or cell_raw:
                    return self._tool_error("parent and cell are Writer-only (Draw has no nested text tables).")
                try:
                    return draw_tables.insert_draw_table(ctx, **kwargs)
                except ToolExecutionError as exc:
                    return format_error_payload(exc)

            if parent and not cell_raw:
                return self._tool_error("cell is required when parent is set.")
            if cell_raw and not parent:
                return self._tool_error("parent is required when cell is set.")
            # type/required checks are done by the tool schema in ToolRegistry
            rows = kwargs["rows"]
            columns = kwargs["columns"]
            if rows < 1 or columns < 1:
                return self._tool_error("rows and columns must be at least 1.")

            data = kwargs.get("data")
            if data:
                check_grid(data, rows, columns, reject_non_list=False)

            doc = ctx.doc
            host: Any = None
            host_cell_name = ""
            cursor: Any = None
            if parent:
                parent_table = _get_table(doc, parent)
                names = _writer_named_cells(parent_table)
                host_cell_name = _resolve_cell_name(cell_raw, names) or ""
                if not host_cell_name:
                    raise ValueError(_unknown_cell_message(cell_raw, parent, names))
                host = parent_table.getCellByName(host_cell_name)
                if (lock := edit_lock(doc, host, cells=(host_cell_name,), table=parent_table)) is not None:
                    return lock.error()
            else:
                cursor = request_selection_range(ctx)
                if cursor is not None and (lock := edit_lock(doc, cursor)) is not None:
                    return lock.error()
            written_cells = 0
            created_name = ""

            def _apply() -> None:
                nonlocal written_cells, created_name
                table = doc.createInstance("com.sun.star.text.TextTable")
                table.initialize(rows, columns)
                if host is not None:
                    # After existing cell text so setString-refuse still applies to the host.
                    host.insertTextContent(host.getEnd(), table, False)
                else:
                    text = doc.getText()
                    target = cursor if cursor is not None else text.getEnd()
                    try:
                        text.insertTextContent(target, table, False)
                    except Exception as exc:
                        if is_disposal(exc):
                            raise
                        # Body XText + cursor already in a cell: do not guess a nest target.
                        # doc.getText().insertTextContent(cursor, table) raises when the
                        # cursor already sits in a nested XText (table cell, frame):
                        # "End of content node doesn't have the proper start node".
                        msg = str(exc).lower()
                        if "start node" in msg and "content node" in msg:
                            raise ValueError(
                                "Cannot insert a table at the cursor (it is probably inside a cell). "
                                "Pass parent and cell to nest, or move the cursor out of the table."
                            )
                        raise

                if data:
                    written_cells = fill_table_cells(table, data)

                created_name = uno_read(lambda: str(table.getName()), "")

            uno_ctx = resolve_uno_context(ctx)
            _unused, recording = record_write(doc, uno_ctx, _apply)

            res: dict[str, Any] = {
                "status": "ok",
                "message": "Table inserted",
                "table_name": created_name,
                "rows": rows,
                "columns": columns,
                "cells_written": written_cells,
                "nesting": {"is_nested": True, "parent_table": parent, "parent_cell": host_cell_name} if parent else _not_nested(),
            }
            if recording:
                flag_tracked(res)
            return res
        except ValueError as ve:
            return self._tool_error(str(ve))


class TableDelete(ToolWriterTableBase):
    name: str | None = "table_delete"
    description: str = (
        "Delete a table by name. Writer: removes a top-level or nested TextTable from its "
        "containing XText. Nested children of the deleted table are removed with it — this is "
        "the intentional remove (table_set_cell only rewrites the host paragraphs and keeps nested tables). "
        "Refuses a table that has, or is nested in, a protected cell, and, while changes are recorded, "
        "a table that is itself a pending tracked insertion (TABLE_DELETE_NOT_TRACKABLE). "
        "Draw/Impress: removes the TableShape from the page."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Table name from table_list."},
            "page": _PAGE_PROPERTY,
            "index": {"type": "integer", "description": "Draw/Impress: shape index on the page."},
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        name = str(kwargs.get("name") or "").strip()
        try:
            if is_draw(ctx.doc):
                result = draw_tables.delete_draw_table(
                    ctx.doc, name=name, page=kwargs.get("page"), index=kwargs.get("index")
                )
                return _draw_result_or_error(result, "Delete failed")
            table = _require_table(ctx.doc, name)
            nesting = _nesting_for(ctx.doc, table, name)
            uno_ctx = resolve_uno_context(ctx)
            struck_before = _struck_delete_count(ctx.doc, [table.getCellByName(n) for n in _writer_named_cells(table)])

            def _apply() -> bool:
                # In review mode the wrapper below has just turned change tracking on; a user
                # who tracks changes by hand has it on already. Either way the deletion must
                # be recorded, not silently applied.
                return delete_writer_table(ctx.doc, uno_ctx, table, name)

            tracked, _recorded = _mutate_or_rollback(ctx.doc, uno_ctx, _("WriterAgent: Delete table"), _apply)
            result = {
                "status": "ok",
                "message": "Table deleted",
                "table_name": name,
                "nesting": nesting,
            }
            if tracked and _nothing_new_struck(ctx.doc, struck_before):
                return _already_struck_result(result, "Table '%s'" % name)
            if tracked:
                result["message"] = (
                    "Table marked for deletion as a tracked change: it stays in the document, "
                    "struck through, until the user accepts the change."
                )
                flag_tracked(result)
            return result
        except ValueError as ve:
            return self._tool_error(str(ve))
