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
import logging
from typing import Any, Callable, TypeVar

from com.sun.star.text.ControlCharacter import APPEND_PARAGRAPH, PARAGRAPH_BREAK  # type: ignore

_T = TypeVar("_T")

from plugin.doc.compound_undo import RollbackFailedError, UndoContextLeakError, UndoStepOrRollback
from plugin.doc.text_helpers import (
    FAILED,
    TrackedDeletions,
    cell_paragraphs,
    get_string_without_tracked_deletions,
    normalize_linebreaks,
)
from plugin.doc.visual_helpers import flush_writer_layout
from plugin.draw import tables as draw_tables
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE, is_draw
from plugin.framework.errors import ToolExecutionError, append_warnings, format_error_payload, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import resolve_uno_context
from plugin.writer import review_authors, write_report
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.recorded_edit import (
    flag_tracked,
    flag_unrejectable_style,
    flag_untracked,
    record_write,
    review_recording_enabled,
    run_in_undo_group,
)
from plugin.writer.edit_locks import (
    ZERO_RANGE_TEXT_PORTIONS,
    guard_value_or_formula_cell,
    inventory_range_objects,
    is_value_or_formula_cell,
    plain_text_blockers,
    range_replace_lock,
    refuse_form_field_in_ranges,
)
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.format_preserving_replace import raise_if_struck_note_kept
from plugin.writer.record_changes import (
    is_recording_changes,
    overlapping_redline_authors,
    range_portions,
    redline_spans,
)
from plugin.writer.replace_refusals import (
    FormatChangeGuard,
    OWN_FORMAT_CHANGE_WARNING,
    unrecorded_replace_refusals,
)

from ..match_location import describe_match_location
from ..range_copy import tracked_row_of, writer_cell_position  # range_copy and table_nesting also ship in LibrePy and must not import this module.
from ..search_normalize import is_word_char
from ..specialized_base import ToolWriterTableBase, enum_param
from ..table_grid import BandDeleteFormulaState, CellValueBackup, TableFormulaRefresh, WordTotalsZeroGuard, band_cell_names, band_insert_formula_notes, bind_other_table_formulas, column_grid, finish_formulas_after_band_delete, get_table, merge_block_cell_names, nesting_for, not_nested, prepare_formulas_for_band_delete, prepare_formulas_for_table_delete, protected_merge_covers_band, row_spanning_cells, text_tables, warnings_after_band_delete, warnings_after_refused_band_delete, wide_box, writer_named_cells, writer_nesting
from ..table_helpers import check_grid, check_table_band, edit_table_band, fill_table_cells, table_dims
from ..table_nesting import (
    TablesKeptApart,
    cell_hosted_table_names,
    cell_plain_siblings,
    host_paragraphs,
    set_host_paragraphs,
)
from ..table_protection import edit_lock
from ..table_redlines import (
    EMPTY_ROW_ANCHOR,
    already_struck_result,
    cells_of_row,
    delete_band_tracked,
    delete_writer_table,
    require_no_protected_cells,
    nothing_new_struck,
    pending_deleted_rows,
    refuse_edit_over_pending_insertion,
    row_pending_deletion,
    row_pending_insertion,
    split_rows_call,
    starts_with_row_insertion_anchor,
    struck_delete_count,
)
from ..target_resolver import request_selection_range

log = logging.getLogger("writeragent.writer.specialized.tables")

_PAGE_PROPERTY: dict[str, Any] = page_index_param("Draw/Impress only.")
_TEXT_CONTENT = "text, or a pending tracked deletion"
_CELL_DELETION_REFUSAL = (
    "Cell %s of table '%s' holds a pending tracked deletion overlapping the edited words. Keep the "
    "words next to it unchanged and only the rest is rewritten; with Track Changes off, rewriting "
    "across it would put the new text inside that deletion or remove it, so the cell was not changed. "
    "Tell the user; with Track Changes on the rewrite is recorded as a tracked change. Do not accept "
    "or reject the deletion yourself."
)
_CELL_INSERTION_REFUSAL = (
    "Cell %s of table '%s' holds another author's pending tracked insertion overlapping the edited "
    "words. Keep the words next to it unchanged and only the rest is rewritten; with Track Changes off, "
    "rewriting across it would change that insertion without a trace (rejecting it would keep the new "
    "text, or the table or row it inserted), so the cell was not changed. Tell the user; with Track "
    "Changes on the rewrite is recorded as a tracked change unless the insertion is of the table or "
    "row itself, which the user must accept or reject first. Do not accept or reject the insertion yourself."
)
_ROW_INSERTION_REFUSAL = (
    "Cell %s of table '%s' is in a row that another author inserted as a pending tracked change. With Track "
    "Changes off, writing into it would keep the row when the user rejects that insertion, so the cell was not "
    "changed. Tell the user; with Track Changes on the write is recorded and rejecting the insertion still "
    "removes the row. Do not accept or reject the insertion yourself."
)
_SELECTION_NOT_TEXT = (
    "The selection is not text (a frame, shape, other object or block of cells is selected); nothing was changed. "
    "Put the cursor in the body text, or pass parent and cell to nest the table in an existing table cell."
)
_CURSOR_NOT_IN_BODY = (
    "table_insert only inserts into body text, but the cursor is elsewhere: %s. Nothing was changed. "
    "Move the cursor into the body text, or pass parent and cell to nest the table in an existing table cell. "
    "For a table in a header or footer, use page_set_header_footer_text (page toolset, "
    "delegate_to_subagent domain='page') with the region's full HTML including the <table> "
    "(it replaces the region, so read it with page_get_header_footer_text first)."
)


def _refuse_unrecorded_row_write(
    doc: Any, uno_ctx: Any, text_range: Any, cell_name: str, name: str
) -> None:
    """Raise ToolExecutionError when an unrecorded write lands in another author's inserted row."""
    # An untracked write into any cell of a pending row keeps that row on Reject All (observed by
    # probe; no single SwTableLine::UpdateTextChangesOnly branch pins it). Rows by the agent or
    # office user are left editable by decision, whereas text insertions above are a separate case.
    row = tracked_row_of(text_range)
    if (
        row is not None
        and row_pending_insertion(doc, row[0], row[1], redline_spans(doc))
        and (
            overlapping_redline_authors(doc, cells_of_row(row[0], row[1]), "Insert")
            - {review_authors.INSERT_AUTHOR, review_authors.office_author(uno_ctx)}
        )
    ):
        raise ToolExecutionError(_ROW_INSERTION_REFUSAL % (cell_name, name), code="MATCH_IN_PENDING_INSERTION")


def _refuse_unrecorded_cell_ranges(
    doc: Any, deletions: TrackedDeletions, ranges: list[Any], cell_name: str, name: str
) -> None:
    """Raise ToolExecutionError when unrecorded writes over *ranges* would alter a pending change."""
    for code in unrecorded_replace_refusals(doc, deletions, ranges):
        if code is not None:
            msg = _CELL_DELETION_REFUSAL if code == "MATCH_CROSSES_DELETION" else _CELL_INSERTION_REFUSAL
            raise ToolExecutionError(msg % (cell_name, name), code=code)


_STRUCK_ROW_REFUSAL = (
    "Cell %s of table '%s' is in a row that is pending deletion as a tracked change (table_get_cells "
    "lists it in deleted_rows). Writing into it would keep the row when the user accepts the deletion, "
    "so the cell was not changed. Tell the user; do not accept or reject the deletion yourself."
)
_CELL_FORM_FIELD_REFUSAL = (
    "This multi-line table_set_cell write would strike or delete a checkbox or drop-down in the cell, "
    "so the cell was not changed. table_get_cells shows each one as ☐, ☒ or its chosen entry: keep "
    "that glyph or entry and the line it is on, and change only the words beside it."
)
_STRUCK_FORM_FIELD_APPEND_REFUSAL = (
    "The last line of this cell holds a checkbox or drop-down that is pending deletion as a tracked "
    "change. LibreOffice cannot accept or reject a line added after it once the document is saved, "
    "so the cell was not changed. Write the new text into an existing line, or tell the user to "
    "accept or reject that deletion first; do not accept or reject it yourself."
)


def _require_table(doc: Any, name: str) -> Any:
    """Table by name, requiring a non-empty name."""
    if not name:
        raise ValueError("name is required.")
    return get_table(doc, name)


def _draw_ok(entry: dict[str, Any], name: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "table_name": entry.get("name") or name,
        "page": entry.get("page"),
        "index": entry.get("index"),
        **extra,
    }


def _resolve_cell_name(raw: str, names: list[str]) -> str | None:
    """Match a user-supplied cell address against the table's REAL cell names.

    Exact match first, then the uppercased form — NEVER a blind upper rewrite: on a >26-column
    table 'a1' (Writer's real name for column 27) and 'A1' are DIFFERENT cells, and upping the
    input would silently write the wrong one."""
    if raw in names:
        return raw
    up = raw.upper()
    return up if up in names else None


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
        "cell_names": writer_named_cells(table),
    }


def _resolve_writer_cells(doc: Any, name: str, raw_cells: list[str]) -> tuple[Any, list[str]]:
    """Resolve a Writer table and A1-style cell names against ``getCellNames()``."""
    table = _require_table(doc, name)
    names = writer_named_cells(table)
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


def _row_refusal(cell_name: str, row_span: int, content: str) -> str:
    """Refusal message for deleting a row where a spanning non-empty cell starts."""
    prefix = (
        "Cannot delete this row: cell '%s' starts in it and spans %d rows, "
        "so its content (%s) would be deleted too. " % (cell_name, row_span, content)
    )
    call = split_rows_call(row_span)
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


def _column_refusal(table: Any, idx: int) -> str | None:
    """Refusal message when deleting column *idx* is blocked by merged/banner cells, or None."""
    grid = column_grid(table)
    if idx >= max(len(row) for row in grid):
        return None  # check_table_band reports the plain out-of-range index
    if idx >= len(grid[0]):
        reason = (
            "Cannot delete column %d: a Writer column index counts the cells of the first row, "
            "and the first row has only %d." % (idx, len(grid[0]))
        )
    else:
        wide = wide_box(grid, idx)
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


def _with_zeroed_totals(exc: ToolExecutionError, zeroed: list[str]) -> ToolExecutionError:
    """*exc* with the *zeroed* Word-total warnings added to its message, or *exc* itself when there are none."""
    if not zeroed:
        return exc
    return ToolExecutionError("%s %s" % (exc.message, " ".join(zeroed)), code=exc.code, details=exc.details)


def _hosted_in_band(table: Any, axis_arg: str, idx: int) -> list[str]:
    """Nested table names hosted in the row/column about to be deleted.

    Cell names renumber per row after a merge, so a column is found from row
    geometry rather than column index alone.
    """
    hosted: list[str] = []
    for cell_name in band_cell_names(table, axis_arg, idx):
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
        tables = text_tables(ctx.doc)
        nesting_by_name, hosted, cell_counts = writer_nesting(ctx.doc)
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
            deleted_rows = pending_deleted_rows(ctx.doc, table_obj)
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
    return text.removeprefix(EMPTY_ROW_ANCHOR)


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
            if cell_raw:
                table, (resolved,) = _resolve_writer_cells(ctx.doc, name, [cell_raw])
                cell_names = [resolved]
            else:
                table = _require_table(ctx.doc, name)
                resolved = ""
                cell_names = writer_named_cells(table)
            rows, cols = table_dims(table)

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
                "nesting": nesting_for(ctx.doc, table, name),
                "nested_in_cells": nested_in_cells,
            }
            if resolved:
                writer_payload["cell"] = resolved
            deleted_rows = pending_deleted_rows(ctx.doc, table)
            if deleted_rows:
                writer_payload["deleted_rows"] = deleted_rows
            return writer_payload
        except ValueError as ve:
            return self._tool_error(str(ve))


def _cell_paragraph_write_texts(
    texts: list[str],
    new_text: str,
    *,
    attach_following_blank_lines: bool = False,
) -> list[str]:
    """Map *new_text* onto *texts* by each paragraph's current line count.

    Each string in *texts* is one paragraph's visible text, with a manual line
    break as ``\\n``, the same character a paragraph break uses in *new_text*.
    A paragraph whose lines are unchanged keeps them. Any other paragraph takes
    its current line count, but leaves enough lines for the paragraphs after it.
    Trailing blank lines the new text leaves out are not held back. Leftover
    lines become extra paragraphs. When *attach_following_blank_lines* is true,
    blank lines immediately after a paragraph's share stay with that paragraph
    so a host cell does not grow empty paragraphs that a later read would drop.
    """
    chunks: list[str] = []
    rest = new_text.split("\n")
    counts = [text.count("\n") + 1 for text in texts]
    old = "\n".join(texts)
    # Agents often leave out a cell's trailing blank lines. Keeping lines back for them would
    # push a paragraph's last line into the next paragraph.
    dropped = max(0, (len(old) - len(old.rstrip("\n"))) - (len(new_text) - len(new_text.rstrip("\n"))))
    for i, text in enumerate(texts):
        if not rest:
            break
        count = counts[i]
        if rest[:count] != text.split("\n"):
            count = max(1, min(count, len(rest) - max(0, sum(counts[i + 1 :]) - dropped)))
        if attach_following_blank_lines:
            while count < len(rest) and not rest[count]:
                count += 1
        chunks.append("\n".join(rest[:count]))
        rest = rest[count:]
    chunks += rest
    return chunks


def _set_plain_cell_paragraphs(
    session: EditReviewSession,
    doc: Any,
    cell: Any,
    paras: list[Any],
    new_text: str,
    deletions: TrackedDeletions,
    *,
    recording: bool,
    para0_start: Any = None,
    before_write: Callable[[list[Any]], None],
) -> write_report.FormattingOutcome:
    """Write *new_text* onto *cell* paragraph by paragraph, keeping each paragraph's line breaks.

    A ``\\n`` in *new_text* fills a manual line break already in that paragraph before
    it starts a new paragraph. If any differing paragraph's raw text already equals
    its requested text, returns ``FORMATTING_UNCHANGED`` before writing anything so
    the caller refuses with ``CELL_TEXT_IS_PENDING_DELETION``. Otherwise changed
    paragraphs go through ``record_preserve_replace``, returning the strongest
    ``FormattingOutcome`` across all touched paragraphs. Checkboxes and drop-downs in
    the cell are kept; a write that would strike one while recording or drop a
    paragraph holding one, or, while recording, append after a last paragraph whose
    field is pending deletion, raises ``OBJECT_IN_REPLACE_RANGE``. *before_write*
    checks the ranges each write touches (the changed words of a paragraph, or the
    paragraphs a trim deletes); the append branch inserts at the cell end, which
    cannot fall inside a redline.
    """
    def _para_range(i: int) -> Any:
        cur = cell.createTextCursorByRange(para0_start if i == 0 and para0_start is not None else paras[i].getStart())
        cur.gotoRange(paras[i].getEnd(), True)
        return cur

    # Read every paragraph before the first write: *deletions* holds the redlines from before this edit.
    shown = [deletions.text_of(_para_range(i)) for i in range(len(paras))]
    texts = _cell_paragraph_write_texts(shown, new_text)
    common = min(len(paras), len(texts))

    def _doomed_tail() -> Any:
        cur = cell.createTextCursorByRange(paras[len(texts) - 1].getEnd())
        cur.gotoEnd(True)
        return cur

    # A differing paragraph whose raw text already matches holds the requested text only as another
    # author's pending deletion; writing the other paragraphs would report ok while Accept All drops it.
    if any(
        shown[i] != texts[i] and normalize_linebreaks(_para_range(i).getString()) == texts[i]
        for i in range(common)
    ):
        return write_report.FORMATTING_UNCHANGED
    # Recorded append after a paragraph whose checkbox or drop-down is pending deletion makes
    # LibreOffice's Accept All and Reject All throw std::out_of_range after any ODF export,
    # because SwXMLWriter::Write_ (sw/source/filter/xml/wrtxml.cxx) hides and re-shows redlines.
    # Probed safe with Track Changes off (untracked paragraph breaks survive export + Accept/Reject).
    # *deletions* holds the redlines from before this edit; _write_check stops this edit from
    # striking a field itself.
    if recording and len(texts) > len(paras) and any(
        deletions.overlaps(field)
        for field in range_portions(_para_range(len(paras) - 1), ZERO_RANGE_TEXT_PORTIONS)
    ):
        raise ToolExecutionError(_STRUCK_FORM_FIELD_APPEND_REFUSAL, code="OBJECT_IN_REPLACE_RANGE")
    # setString("") on trimmed paragraphs would delete any checkbox or drop-down with no trace
    # when Track Changes is off; the shared engine refuses to erase a paragraph holding an object
    # (format_preserving_replace._kept_object_label). A recorded strike of it is refused for the
    # same reason as _write_check below. Checked up front so nothing is written before refusing.
    if len(texts) < len(paras):
        refuse_form_field_in_ranges([_doomed_tail()], _CELL_FORM_FIELD_REFUSAL)

    def _write_check(ranges: list[Any]) -> None:
        # While recording, a strike over a checkbox or drop-down is refused (as in footnote_edit),
        # so no paragraph this write strikes can leave the shape guarded above. Echoed fields reach this
        # check only as field-free gaps (form_field_gaps). With Track Changes off the engine keeps
        # fields itself and refuses writes at them, and _whole() legitimately passes a range
        # holding a kept field, so this check is recording-only.
        if recording:
            refuse_form_field_in_ranges(ranges, _CELL_FORM_FIELD_REFUSAL)
        before_write(ranges)

    report = write_report.WriteReport(formatting=write_report.FORMATTING_UNCHANGED)
    for i in range(common):
        if shown[i] != texts[i]:
            para_outcome = record_preserve_replace(
                session, doc, _para_range(i), texts[i], session.enabled, before_write=_write_check
            )
            report.note_formatting(para_outcome)
    if len(texts) > len(paras):
        def _append_paragraphs() -> None:
            cur = cell.createTextCursor()
            cur.gotoEnd(False)
            for para_text in texts[len(paras):]:
                cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                cur.gotoEnd(False)
                cell.insertString(cur, para_text, False)
                cur.gotoEnd(False)

        session.record_mutation(_append_paragraphs)
        report.note_formatting(write_report.FORMATTING_KEPT)
    elif len(texts) < len(paras):
        doomed = _doomed_tail()
        before_write([doomed])
        session.record_mutation(lambda: doomed.setString(""))
        report.note_formatting(write_report.FORMATTING_KEPT)
    return report.formatting


def _set_host_cell_paragraphs(
    session: EditReviewSession,
    doc: Any,
    cell: Any,
    hosts: list[Any],
    new_text: str,
) -> write_report.FormattingOutcome:
    """Rewrite a nested-table host cell's own paragraphs with Track Changes off, keeping run formatting.

    Targets non-empty host paragraphs first (or ``hosts[0]`` when all host paragraphs are empty)
    so a trailing blank paragraph after a nested table stays untouched. ``_cell_paragraph_write_texts``
    maps *new_text* onto each target's current lines (soft line breaks plus one), keeping a
    paragraph whose lines are unchanged and leaving enough lines for later paragraphs, plus any
    blank lines immediately following them, joined with ``\\n``. Each chunk goes
    through ``record_preserve_replace(..., allow_host_cell=True)`` on a cursor spanning only that
    paragraph so soft breaks stay soft breaks, blank lines stay attached instead of becoming
    empty paragraphs dropped on read, and later paragraphs stay aligned. Extra lines append at
    the last target's end, and surplus host paragraphs that receive no lines are cleared without
    spanning across any nested table.
    """
    if not hosts:
        session.record_mutation(lambda: set_host_paragraphs(cell, new_text))
        return write_report.FORMATTING_KEPT
    targets = [para for para in hosts if para.getString()] or [hosts[0]]
    chunks = _cell_paragraph_write_texts(
        [normalize_linebreaks(para.getString()) for para in targets],
        new_text,
        attach_following_blank_lines=True,
    )
    report = write_report.WriteReport(formatting=write_report.FORMATTING_UNCHANGED)
    for idx, para in enumerate(targets):
        if idx >= len(chunks):
            break
        old = normalize_linebreaks(para.getString())
        chunk = chunks[idx]
        if old != chunk:
            span = cell.createTextCursorByRange(para.getStart())
            span.gotoRange(para.getEnd(), True)
            outcome = record_preserve_replace(
                session, doc, span, chunk, session.enabled, allow_host_cell=True
            )
            report.note_formatting(outcome)
    if len(chunks) > len(targets):
        tail = targets[-1]
        extra_lines = chunks[len(targets):]

        def _append_host_lines() -> None:
            cur = cell.createTextCursorByRange(tail.getEnd())
            for line in extra_lines:
                cell.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                cell.insertString(cur, line, False)

        session.record_mutation(_append_host_lines)
        report.note_formatting(write_report.FORMATTING_KEPT)
    elif len(chunks) < len(targets):
        extras = targets[len(chunks):]

        def _clear_extras() -> None:
            for extra in extras:
                extra.setString("")

        session.record_mutation(_clear_extras)
        report.note_formatting(write_report.FORMATTING_KEPT)
    return report.formatting


class TableSetCell(ToolWriterTableBase):
    name: str | None = "table_set_cell"
    description: str = (
        "Set the plain-text content of ONE table cell, addressed A1-style (e.g. 'B2'). "
        "Writer: the new text keeps the character formatting of the text it replaces, writing the "
        "cell's current text changes nothing, and the write is recorded as a tracked change while "
        "Track Changes or review mode is on. With Track Changes off, a number cell whose new text "
        "matches its own number format keeps that format and value; a formula cell or non-matching "
        "text becomes plain text (the formula is removed, and Undo restores it). A cell that hosts a nested table "
        "keeps that table and rewrites only the host paragraphs; edit the nested table by its own name."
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
                old, new = draw_tables.set_draw_cell(ctx.doc, entry, cell_raw, text)
                return _draw_ok(
                    entry,
                    name,
                    cell=cell_raw,
                    old_text=old,
                    new_text=new,
                )
            table, (cell_name,) = _resolve_writer_cells(ctx.doc, name, [cell_raw])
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
            # DocInsertStringSplitCR (sw/source/core/unocore/unocrsrhelper.cxx) splits on '\r' and
            # passes '\n' through to InsertString, so CRLF would write two breaks; write normalized_new, not new.
            normalized_new = normalize_linebreaks(new)
            if result["old_text"] == normalized_new:
                return result
            if (lock := edit_lock(ctx.doc, cell, cells=(cell_name,), table=table, replacing=True)) is not None:
                return lock.error()
            pos = writer_cell_position(cell_name)
            if pos is not None and row_pending_deletion(ctx.doc, table, pos[1]):
                return self._tool_error(_STRUCK_ROW_REFUSAL % (cell_name, name), code="MATCH_CROSSES_DELETION")
            paras: list[Any] = []
            if not nested and not is_value_or_formula_cell(cell):
                paras = cell_paragraphs(cell)
                if len(paras) > 1 or (len(paras) == 1 and "\n" in normalized_new):
                    # Checkboxes and drop-downs are written around by record_preserve_replace
                    # (form_field_gaps), and _set_plain_cell_paragraphs refuses writes that would
                    # strike or drop one.
                    blockers = plain_text_blockers(
                        ctx.doc, cell, check_paragraphs=False, include_shown_form_fields=False
                    )
                    if blockers:
                        return self._tool_error(
                            "Cannot edit cell %s of table '%s' with table_set_cell because it contains "
                            "more than plain text (%s). Use apply_content with target='search' and "
                            "old_content instead." % (cell_name, name, ", ".join(blockers)),
                            code="RICH_CONTENT_NOT_SUPPORTED",
                        )
            uno_ctx = resolve_uno_context(ctx)
            session = EditReviewSession(ctx.doc, uno_ctx, enabled=review_recording_enabled())
            format_guard = FormatChangeGuard(ctx.doc)

            def _apply() -> tuple[write_report.FormattingOutcome, bool]:
                with TableFormulaRefresh(ctx.doc) as refresh:
                    return _apply_cell(refresh)

            def _apply_cell(refresh: TableFormulaRefresh) -> tuple[write_report.FormattingOutcome, bool]:
                recording = is_recording_changes(ctx.doc)
                if nested:
                    # setString on a host cell wipes nested TextTables, so only host paragraphs are
                    # written and those paragraphs are what is checked.
                    hosts = list(host_paragraphs(cell))
                    if recording:
                        spans = redline_spans(ctx.doc)
                        author = review_authors.office_author(uno_ctx)
                        for host in hosts:
                            refuse_edit_over_pending_insertion(ctx.doc, host, author, spans)
                            # set_host_paragraphs strikes every host paragraph whole and writes all
                            # of the new text into the first one. Each host paragraph is checked
                            # against the whole new text, so a note there may be struck only when
                            # the new text drops its number. Keeping the number would make Accept
                            # All delete the note and leave its number as typed digits.
                            raise_if_struck_note_kept(ctx.doc, cell, host, new)
                        format_guard(hosts)
                        session.record_mutation(lambda: set_host_paragraphs(cell, normalized_new))
                        return write_report.FORMATTING_KEPT, recording
                    _refuse_unrecorded_cell_ranges(ctx.doc, deletions, hosts, cell_name, name)
                    if hosts:
                        _refuse_unrecorded_row_write(ctx.doc, uno_ctx, hosts[0], cell_name, name)
                    if (obj_lock := range_replace_lock(ctx.doc, hosts, check_sections=False)) is not None:
                        raise ToolExecutionError(obj_lock.message, code=obj_lock.code)
                    format_guard(hosts)
                    refresh.before_write()
                    return _set_host_cell_paragraphs(session, ctx.doc, cell, hosts, normalized_new), recording
                spans = redline_spans(ctx.doc) if recording else []
                span = cell.createTextCursor()
                span.gotoStart(False)
                if recording and starts_with_row_insertion_anchor(cell, spans):
                    # Writer keeps a tracked row insertion only through that anchor's Insert
                    # redline, so replacing it would make Reject All keep the row.
                    span.goRight(1, False)
                span.gotoEnd(True)
                if recording:
                    refuse_edit_over_pending_insertion(ctx.doc, span, review_authors.office_author(uno_ctx), spans)
                else:
                    _refuse_unrecorded_row_write(ctx.doc, uno_ctx, span, cell_name, name)

                def _before_write(ranges: list[Any]) -> None:
                    # An untracked replace writes into the struck run or splits new text out of
                    # another author's insertion, and setString removes a deletion.
                    if not recording:
                        _refuse_unrecorded_cell_ranges(ctx.doc, deletions, ranges, cell_name, name)
                    format_guard(ranges)
                    # Last, so any refusal above leaves the undo stack, Redo, and fields alone.
                    refresh.before_write()

                # SwXCell::setString clears the formula and value; an in-place replace would keep
                # them and Writer would recompute the cell text over the edit. CellValueBackup
                # keeps a matching VALUE cell's NumberFormat and restores VALUE/FORMULA on Undo.
                if (
                    backup := CellValueBackup.capture(
                        ctx.doc, cell, table_name=name, cell_name=cell_name
                    )
                ) is not None:
                    guard_value_or_formula_cell(
                        ctx.doc,
                        cell,
                        recording=recording,
                        cell_label="Cell %s of table '%s'" % (cell_name, name),
                    )
                    _before_write([cell])

                    def _write_value_cell() -> bool:
                        backup.record_undo()
                        return backup.write(uno_ctx, cell, normalized_new)

                    kept_value = session.record_mutation(_write_value_cell)
                    return (
                        write_report.FORMATTING_KEPT if kept_value else write_report.FORMATTING_RESET,
                        recording,
                    )
                if paras and (len(paras) > 1 or "\n" in normalized_new):
                    outcome = _set_plain_cell_paragraphs(
                        session,
                        ctx.doc,
                        cell,
                        paras,
                        normalized_new,
                        deletions,
                        recording=recording,
                        para0_start=span.getStart(),
                        before_write=_before_write,
                    )
                elif normalize_linebreaks(span.getString()) == normalized_new:
                    # Raw text already matches (struck deletions or an omitted checkbox/drop-down
                    # make visible text differ): skip so record_preserve_replace does not insert a
                    # duplicate beside a deletion or rewrite an already-matching cell.
                    outcome = write_report.FORMATTING_UNCHANGED
                else:
                    # Surgical per-word replace keeps run formatting and neighbouring deletions
                    # intact; the outer run_in_undo_group rolls back the batch if a sub-edit fails.
                    # While recording, a list turns on replace_preserving_format's kept-note check
                    # so a whole-cell strike that would retype a kept footnote or endnote number as
                    # text refuses (OBJECT_IN_REPLACE_RANGE); a recorded strike never appends to it.
                    # With Track Changes off it stays None so a dropped note still refuses there.
                    outcome = record_preserve_replace(
                        session,
                        ctx.doc,
                        span,
                        normalized_new,
                        session.enabled,
                        before_write=_before_write,
                        deleted_notes=[] if recording else None,
                    )
                # Refuse when a pending deletion overlaps the cell; otherwise the cell already
                # reads as requested, because getString() omits a checkbox or drop-down or the
                # new text shows them unchanged.
                if outcome == write_report.FORMATTING_UNCHANGED:
                    if not deletions.overlaps(span):
                        return outcome, False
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
            write_report.apply_formatting_outcome(result, outcome)
            if format_guard.own:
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
        row_cells = band_cell_names(table, "row", min(idx, count - 1))
        return row_cells[0] if row_cells else "A1"
    first = band_cell_names(table, "row", 0)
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
        "Writer: when Track Changes or review mode is on, insert and delete are recorded as tracked changes. "
        "After an untracked delete, a formula range whose first or last cell went ends at the nearest remaining cell; "
        "a formula that named the deleted cell alone is left as an error and named in a warning. "
        "A row or column inserted immediately after a sum range is not part of that sum; the answer notes it."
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
                rows, cols = draw_tables.manage_draw_structure(ctx.doc, entry, action, axis_arg, idx)
                return _draw_ok(entry, name, rows=rows, cols=cols)
            table = _require_table(ctx.doc, name)
            band = table.getRows() if axis_arg == "row" else table.getColumns()
            count = band.getCount()
            if insert and idx <= count:
                cursor_cell = _insert_cursor_cell(table, axis_arg, idx, count)
                if (lock := edit_lock(ctx.doc, table.getCellByName(cursor_cell), cells=(cursor_cell,), table=table)) is not None:
                    return lock.error()
            band_names = band_cell_names(table, axis_arg, idx) if not insert else []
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
                    for cell_name, row_span in row_spanning_cells(table, idx):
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
            formula_warnings: list[str] = []
            if insert:
                # While recording, SwTable::InsertRow_ (sw/source/core/doc/tblrwcl.cxx) and NewInsertCol
                # (sw/source/core/table/swnewtable.cxx) record the new band as a tracked insertion,
                # with a U+200D dummy character in its cells. Both tracked and untracked inserts call
                # SetFieldsDirty(true) (SwDoc::InsertRow / InsertCol, ndtbl.cxx).
                zero_guard = WordTotalsZeroGuard.capture(ctx.doc)
                rewrote = False

                def _insert() -> None:
                    nonlocal rewrote
                    # InsertRow/InsertCol convert only this table's formulas
                    # (SwDoc::InsertRow / InsertCol, sw/source/core/docnode/ndtbl.cxx),
                    # including a tracked insert, which still inserts the row.
                    # Validate first: a bind then rollback would drop pending Redo.
                    check_table_band(band, action, idx, axis_arg)
                    rewrote = bind_other_table_formulas(ctx.doc, name)
                    edit_table_band(band, action, idx, axis_arg)
                    # SwXTableRows/SwXTableColumns::insertByIndex ignore SwDoc::InsertRow/InsertCol's
                    # return value (sw/source/core/unocore/unotbl.cxx), so a DDE table
                    # (sw/source/core/docnode/ndtbl.cxx) silently leaves the band count unchanged.
                    if band.getCount() == count:
                        raise ToolExecutionError(
                            "LibreOffice did not insert the %s into table '%s'; the table may be a DDE link. "
                            "Leave it and tell the user." % (axis_arg, name),
                            code="TABLE_BAND_NOT_INSERTED",
                        )
                    # Insert, merge, and split delete and remake the frames of the
                    # rows they touch (SwTable::InsertRow / NewInsertCol / NewSplitRow,
                    # sw/source/core/table/swnewtable.cxx; SwTable::NewMerge via
                    # DeleteSel, sw/source/core/doc/tblrwcl.cxx). GetBoxes then finds
                    # no finished layout for a referring range whose ends sat in those
                    # rows, and a later field refresh shows 0 (SwTableFormula::GetBoxes,
                    # sw/source/core/fields/cellfml.cxx) until CalcLayout has run.
                    flush_writer_layout(ctx.doc)

                try:
                    _unused, tracked = record_write(ctx.doc, uno_ctx, _insert)
                except (RollbackFailedError, UndoContextLeakError):
                    raise
                except ToolExecutionError as exc:
                    raise _with_zeroed_totals(exc, zero_guard.warnings() if rewrote else [])
                formula_warnings.extend(zero_guard.warnings())
            else:
                band_cells = [table.getCellByName(n) for n in band_names]
                struck_before = struck_delete_count(ctx.doc, band_cells)
                # Rewrite a range that will lose an end before the delete: LibreOffice
                # writes '?' when that end box is gone (SwTableFormula::PtrToBoxNms,
                # sw/source/core/fields/cellfml.cxx). Tracked deletes leave the band
                # in place, so formulas stay valid until Accept.

                formula_state: BandDeleteFormulaState | None = None

                def _apply() -> bool:
                    nonlocal formula_state
                    if uno_read(lambda: is_recording_changes(ctx.doc), False):
                        delete_band_tracked(ctx.doc, uno_ctx, table, name, axis_arg, idx)
                        return True
                    # Check before preparing formulas rather than via edit_table_band: preparing
                    # adds an undo action, so a refusal after it has to be rolled back, which drops
                    # the user's pending Redo.
                    check_table_band(band, "delete", idx, axis_arg)
                    not_deleted = (
                        "LibreOffice left this %s in place. A protected merged cell may reach into it "
                        "(the user can clear that with Table > Unprotect Cells), or the table may be a DDE link. "
                        "Leave it and tell the user; other rows and columns can still be deleted."
                        % axis_arg
                    )
                    # A covered box of this row is not in band_names, so edit_lock
                    # misses it. Refuse before formula rewrites: prepare would
                    # setFormula, and the refused delete would then refresh fields
                    # and zero unrelated Word amounts.
                    if axis_arg == "row" and protected_merge_covers_band(table, idx):
                        raise ToolExecutionError(not_deleted, code="TABLE_BAND_NOT_DELETED")
                    formula_state = prepare_formulas_for_band_delete(
                        ctx.doc, table, name, axis_arg, band_names
                    )
                    band.removeByIndex(idx, 1)
                    # removeByIndex ignores the outcome of SwDoc::DeleteRow/DeleteCol, and a
                    # protected cell merged from above is not in the band's names but may still block.
                    if band.getCount() == count:
                        raise ToolExecutionError(not_deleted, code="TABLE_BAND_NOT_DELETED")
                    finish_formulas_after_band_delete(ctx.doc, formula_state)
                    formula_warnings.extend(warnings_after_band_delete(formula_state, axis_arg))
                    return False

                undo_title = _("WriterAgent: Delete row") if axis_arg == "row" else _("WriterAgent: Delete column")
                try:
                    tracked, _recorded = _mutate_or_rollback(ctx.doc, uno_ctx, undo_title, _apply)
                except (RollbackFailedError, UndoContextLeakError):
                    raise
                except ToolExecutionError as exc:
                    raise _with_zeroed_totals(exc, warnings_after_refused_band_delete(formula_state))
            rows, cols = table_dims(table)
            result: dict[str, Any] = {"status": "ok", "table_name": name, "rows": rows, "cols": cols}
            label = "Row" if axis_arg == "row" else "Column"
            if tracked and nothing_new_struck(ctx.doc, struck_before):
                return already_struck_result(result, label)
            if tracked and insert:
                flag_tracked(result)
            elif tracked:
                result["message"] = (
                    "%s marked for deletion as a tracked change: it stays in the table, "
                    "so later indexes do not shift, until the user accepts."
                    % label
                )
                flag_tracked(result)
            if insert:
                append_warnings(result, band_insert_formula_notes(ctx.doc, table, name, axis_arg, idx))
            if formula_warnings:
                append_warnings(result, formula_warnings)
            return result
        except ValueError as ve:
            return self._tool_error(str(ve))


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
        if (lock := edit_lock(ctx.doc, table.getCellByName(first), cells=merge_block_cell_names(table, first, last), table=table)) is not None:
            return lock.error()
        # createCursorByCellName raises a bare RuntimeException on a name that is not a real cell
        # (e.g. lower-case 'a1'), so both corners are resolved against getCellNames() first.
        cursor = table.createCursorByCellName(first)
        zero_guard = WordTotalsZeroGuard.capture(ctx.doc)
        # SwDoc::MergeTable sets RedlineFlags::Ignore (sw/source/core/docnode/ndtbl.cxx), so merges
        # are never recorded as tracked changes; this is not wrapped in record_write.
        # mergeRange returns False on a DDE table or an old-model table whose block LibreOffice rejects.
        # Bind writes other tables' formulas, so group that with the merge as one Ctrl+Z step.
        rewrote = False
        try:
            with UndoStepOrRollback(ctx.doc, _("WriterAgent: Merge cells")):
                rewrote = bind_other_table_formulas(ctx.doc, name)
                if not (cursor.gotoCellByName(last, True) and cursor.mergeRange()):
                    raise ToolExecutionError(
                        "LibreOffice could not merge %s:%s in table '%s'. "
                        "Leave the cells as they are and edit their text with table_set_cell."
                        % (first, last, name)
                    )
                # Same remade-frame layout as insert: merge rebuilds the rows it covers.
                flush_writer_layout(ctx.doc)
        except ToolExecutionError as exc:
            # Refresh only after a formula write: a refresh turns Word currency totals into 0 by itself.
            return format_error_payload(_with_zeroed_totals(exc, zero_guard.warnings(refresh=rewrote)))
        # After mergeRange the cursor sits on the merged box, so getRangeName() is its name.
        result = _writer_grid_ok(table, name, merged_cell=str(cursor.getRangeName()))
        flag_untracked(
            result,
            ctx.doc,
            _("LibreOffice cannot record merging table cells as a tracked change, so the cells were merged directly "
              "and rejecting changes does not split them again (Ctrl+Z undoes it). Tell the user."),
        )
        append_warnings(result, zero_guard.warnings())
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
        zero_guard = WordTotalsZeroGuard.capture(ctx.doc)
        # Count is the number of new cells, and Horizontal=True adds horizontal dividing lines
        # (more rows): SwXTextTableCursor::splitRange passes !Horizontal as bVert to SwDoc::SplitTable.
        # While recording, a split into rows of a new-model table goes through SwTable::NewSplitRow ->
        # InsertSpannedRow -> InsertRow_ (sw/source/core/table/swnewtable.cxx, doc/tblrwcl.cxx), which
        # records the new rows and Reject All removes them; SwTable::SplitCol (tblrwcl.cxx) records
        # nothing. A legacy old-model table splits rows through OldSplitRow (tblrwcl.cxx), which also
        # records nothing, but UNO does not expose the table model, so such a split is reported tracked.
        rewrote = False

        def _split() -> None:
            nonlocal rewrote
            rewrote = bind_other_table_formulas(ctx.doc, name)
            if not cursor.splitRange(parts - 1, direction == "rows"):
                raise ToolExecutionError(
                    "LibreOffice could not split cell %s in table '%s'. "
                    "Leave the cells as they are and edit their text with table_set_cell."
                    % (cell_name, name)
                )
            # Same remade-frame layout as insert: split rebuilds the row it splits.
            flush_writer_layout(ctx.doc)

        try:
            _split_unused, recorded = record_write(ctx.doc, resolve_uno_context(ctx), _split)
        except ToolExecutionError as exc:
            # Refresh only after a formula write: a refresh turns Word currency totals into 0 by itself.
            return format_error_payload(_with_zeroed_totals(exc, zero_guard.warnings(refresh=rewrote)))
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
        append_warnings(result, zero_guard.warnings())
        return result


def _table_insert_target(doc: Any, text: Any, cursor: Any) -> tuple[Any, bool]:
    """Return ``(target, moved)`` for placing a table at *cursor* without splitting a word.

    A caret inside a word or at the end of a word counts: the user may still be
    typing that word, and ``scripts/mcp_typing_check.py`` compares a word typed
    around the call with a word already there, so both carets must give the same
    document. In that case, ``APPEND_PARAGRAPH`` appends an empty paragraph below
    the caret's paragraph (``SwXText::insertControlCharacter`` calls
    ``AppendTextNode``, ``sw/source/core/unocore/unotext.cxx``), moves only the
    passed cursor into it, and leaves the user's caret on the word. The table
    then goes in at content index 0 of that paragraph, so
    ``SwXTextTable::attach`` (``sw/source/core/unocore/unotbl.cxx``) skips
    ``SplitNode``. Inserting at the caret paragraph's own start would instead
    move its page break or page style onto the table (``SwDoc::InsertTable``,
    ``sw/source/core/docnode/ndtbl.cxx``), which Reject drops. ``AppendTextNode``
    keeps the paragraph style (``SwTextNode::MakeNewTextNode`` returns before the
    follow-style step when ``bNext``, ``sw/source/core/txtnode/ndtxt.cxx``), so
    the new paragraph is given the style's ``FollowStyle``.
    """
    probe = text.createTextCursorByRange(cursor.getStart())
    if probe.isStartOfParagraph() or not probe.goLeft(1, True):
        return cursor, False
    prev_char = probe.getString()
    if not prev_char or not is_word_char(prev_char[-1]):
        return cursor, False
    target = text.createTextCursorByRange(cursor.getStart())
    moved = not target.isEndOfParagraph()
    text.insertControlCharacter(target, APPEND_PARAGRAPH, False)
    style = target.getPropertyValue("ParaStyleName")
    follow = doc.getStyleFamilies().getByName("ParagraphStyles").getByName(style).getPropertyValue("FollowStyle")
    if follow != style:
        target.setPropertyValue("ParaStyleName", follow)
    return target, moved


class TableInsert(ToolWriterTableBase):
    name: str | None = "table_insert"
    description: str = (
        "Insert a table. Writer: text table at the view cursor (or document end); "
        "a caret inside or right after a word puts the table below that paragraph instead of splitting it; "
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
                parent_table, (host_cell_name,) = _resolve_writer_cells(doc, parent, [cell_raw])
                host = parent_table.getCellByName(host_cell_name)
                if (lock := edit_lock(doc, host, cells=(host_cell_name,), table=parent_table)) is not None:
                    return lock.error()
            else:
                cursor = request_selection_range(ctx)
                if cursor is not None:
                    # SwXTextViewCursor::getText (sw/source/uibase/uno/unotxvw.cxx) raises when a frame,
                    # shape or block of cells is selected.
                    if uno_read(lambda: cursor.getText(), None) is None:
                        return self._tool_error(_SELECTION_NOT_TEXT, code="SELECTION_NOT_TEXT")
                    # The body's insertTextContent raises "text interface and cursor not related" for a
                    # cursor in any other XText (SwXText::insertTextContent, sw/source/core/unocore/unotext.cxx).
                    # An index is part of the body text, so has_indexes=False leaves it labelled "body".
                    location = describe_match_location(cursor, doc, has_indexes=False)
                    if location != "body":
                        return self._tool_error(_CURSOR_NOT_IN_BODY % location, code="CURSOR_NOT_IN_BODY")
                    # After the location check: unprotecting a cell or header section would not make
                    # the insert possible there, so only a protected place in the body asks for it.
                    if (lock := edit_lock(doc, cursor)) is not None:
                        return lock.error()
            written_cells = 0
            created_name = ""
            snapped = False

            def _apply() -> None:
                nonlocal written_cells, created_name, snapped
                table = doc.createInstance("com.sun.star.text.TextTable")
                table.initialize(rows, columns)
                if host is not None:
                    # After existing cell text so setString-refuse still applies to the host.
                    with TablesKeptApart(doc):
                        host.insertTextContent(host.getEnd(), table, False)
                else:
                    text = doc.getText()
                    if cursor is not None:
                        target, snapped = _table_insert_target(doc, text, cursor)
                    else:
                        target = text.getEnd()
                    with TablesKeptApart(doc):
                        text.insertTextContent(target, table, False)

                if data:
                    written_cells = fill_table_cells(table, data)

                created_name = uno_read(lambda: str(table.getName()), "")

            uno_ctx = resolve_uno_context(ctx)
            zero_guard = WordTotalsZeroGuard.capture(doc)
            _unused, recording = record_write(doc, uno_ctx, _apply)

            res: dict[str, Any] = {
                "status": "ok",
                "message": "Table inserted",
                "table_name": created_name,
                "rows": rows,
                "columns": columns,
                "cells_written": written_cells,
                "nesting": {"is_nested": True, "parent_table": parent, "parent_cell": host_cell_name} if parent else not_nested(),
            }
            if snapped:
                res["snapped_to_paragraph"] = True
            if recording:
                flag_tracked(res)
            append_warnings(res, zero_guard.warnings())
            return res
        except ValueError as ve:
            return self._tool_error(str(ve))


class TableDelete(ToolWriterTableBase):
    name: str | None = "table_delete"
    description: str = (
        "Delete a table by name. Writer: removes a top-level or nested TextTable from its "
        "containing XText. Nested children of the deleted table are removed with it — this is "
        "the intentional remove (table_set_cell only rewrites the host paragraphs and keeps nested tables). "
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
                return draw_tables.delete_draw_table(
                    ctx.doc, name=name, page=kwargs.get("page"), index=kwargs.get("index")
                )
            table = _require_table(ctx.doc, name)
            nesting = nesting_for(ctx.doc, table, name)
            uno_ctx = resolve_uno_context(ctx)
            struck_before = struck_delete_count(ctx.doc, [table.getCellByName(n) for n in writer_named_cells(table)])
            formula_state: BandDeleteFormulaState | None = None
            formula_warnings: list[str] = []

            def _apply() -> bool:
                nonlocal formula_state
                if not uno_read(lambda: is_recording_changes(ctx.doc), False):
                    # Refuse before recording the formula undo action so a blocked delete leaves no stray undo step.
                    require_no_protected_cells(ctx.doc, table)
                    formula_state = prepare_formulas_for_table_delete(ctx.doc, name)
                # In review mode the wrapper below has just turned change tracking on; a user
                # who tracks changes by hand has it on already. Either way the deletion must
                # be recorded, not silently applied.
                tracked = delete_writer_table(ctx.doc, uno_ctx, table, name)
                if not tracked:
                    # Untracked DelTable calls SetFieldsDirty(true) (sw/source/core/docnode/ndtbl.cxx);
                    # a tracked delete strikes cells in place without dirtying fields.
                    finish_formulas_after_band_delete(ctx.doc, formula_state)
                    formula_warnings.extend(warnings_after_band_delete(formula_state, "table"))
                return tracked

            tracked, _recorded = _mutate_or_rollback(ctx.doc, uno_ctx, _("WriterAgent: Delete table"), _apply)
            result = {
                "status": "ok",
                "message": "Table deleted",
                "table_name": name,
                "nesting": nesting,
            }
            if tracked and nothing_new_struck(ctx.doc, struck_before):
                return already_struck_result(result, "Table '%s'" % name)
            if tracked:
                result["message"] = (
                    "Table marked for deletion as a tracked change: it stays in the document, "
                    "struck through, until the user accepts the change."
                )
                flag_tracked(result)
            elif formula_warnings:
                append_warnings(result, formula_warnings)
            return result
        except ValueError as ve:
            return self._tool_error(str(ve))
