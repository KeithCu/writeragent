# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc spill array tracking, collision detection, and orphan cleanup.

Each spill is stored as a single rectangle (rows, cols) from the formula cell,
and moved formulas are confirmed by the sheet's used-area end delta.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import datetime
import json
import logging
import re
from typing import Any, Literal

from com.sun.star.container import NoSuchElementException

from plugin.calc.address_utils import format_address, format_range, qualify_a1
from plugin.calc.calc_utils import CELL_CONTENT_FLAGS, CELL_FLAG_FORMULA, EMPTY, NumberFormatCategories, resolve_document_locale, standard_temporal_format_keys
from plugin.calc.datetime_wire import (
    coalesce_temporal_apply_rects,
    should_preserve_temporal_format,
)
from plugin.calc.python.addin_values import (
    ERR_NA,
    SpillValue,
    coerce_spill_value,
    py_addin_cell_value,
)
from plugin.calc.python.cell_discovery import is_py_formula_text
from plugin.calc.python.diagnostics import diagnostics_workbook_key, get_diagnostics_store
from plugin.calc.python.formula_locator_cache import (
    FormulaOrigin,
    is_matching_py_formula,
    iter_matching_formula_origins,
    iter_range_formula_texts,
)
from plugin.calc.python.sheet_modify import ensure_sheet_modify_listener, migrate_sheet_rename, sheet_modify_scope
from plugin.calc.python.workbook_state import SETTLE_DELAY_SEC, WorkbookState
from plugin.doc.compound_undo import UndoLock
from plugin.doc.udprops import read_json_dict_property, set_document_property
from plugin.framework.errors import best_effort, uno_read
from plugin.framework.queue_executor import main

log = logging.getLogger(__name__)

SPILL_REGISTRY_PROP = "WriterAgentSpillRegistry"
# CELL_CONTENT_FLAGS is what counts as content when checking that a spill target is free or was emptied.
# Content plus HARDATTR (32): clearing also removes direct cell formatting and number formats.
# Annotations, styles and draw objects stay.
SPILL_CLEAR_FLAGS = CELL_CONTENT_FLAGS | 32

# A spilled error cell reads back as =#ERR504!, =#NUM! and so on, a void cell as #N/A, and any error
# as =NA() after .xls. Any bare error literal counts as ours: it holds no user data, and XLSX turns
# =#NULL! into =#ERR511!. A user formula such as =1/0 does not match.
_ERROR_LITERAL_RE = re.compile(r"=#[A-Z0-9/]+[!?]?|#N/A|=NA\(\)")


@dataclass
class SpillRecord:
    """One =PY() spill: the code it was located by and the rectangle it wrote, measured from
    the formula cell. rows and cols count the formula cell, so 1 x 1 means nothing beside it.
    values is what the cells beside the formula held when this session last found the formula at
    its origin, and block is a held XCellRange over the whole rectangle including the formula
    cell; neither is saved. None for values means it was not found there (a record stale when
    the file opened) or nothing is remembered; such a record clears nothing when its formula is
    gone.
    """

    code: str
    rows: int
    cols: int
    values: tuple[Any, ...] | None = None
    block: Any = None


def _used_end(sheet: Any) -> tuple[int, int]:
    """Return the sheet's used-area end (EndRow, EndColumn).

    Insert/delete of rows or columns before a block shifts both the formula and the
    used-area end by the same delta, whereas a one-cell cut/paste or sort does not.
    """
    cursor = sheet.createCursor()
    cursor.gotoEndOfUsedArea(False)
    addr = cursor.getRangeAddress()
    return (addr.EndRow, addr.EndColumn)


def _arm_sheet(ctx: Any, doc: Any, state: WorkbookState, sheet: Any, sheet_name: str) -> None:
    ensure_sheet_modify_listener(ctx, doc, sheet)
    if sheet_name not in state.used_ends:
        state.used_ends[sheet_name] = _used_end(sheet)


def _advance_used_end(
    state: WorkbookState, sheet: Any, sheet_name: str, before: tuple[int, int]
) -> None:
    """Shift state.used_ends[sheet_name] by what our own write changed, preserving any pending structural delta."""
    after = _used_end(sheet)
    prev = state.used_ends.get(sheet_name)
    if prev is None:
        state.used_ends[sheet_name] = after
    else:
        state.used_ends[sheet_name] = (prev[0] + after[0] - before[0], prev[1] + after[1] - before[1])


def _user_formula_in_range(
    sheet: Any,
    c1: int,
    r1: int,
    c2: int,
    r2: int,
    *,
    skip: tuple[int, int] | None = None,
) -> tuple[int, int] | None:
    """Return (col, row) of the first user formula cell in ``(c1, r1, c2, r2)`` other than ``skip``.

    Read formula text, never values or queryFormulaCells: prepare_auto_spill runs while
    =PY() is being interpreted, so interpreting a user formula that depends on the origin
    would hit CircularReference (yielding an error result) or trigger iteration.
    """
    try:
        rect = sheet.getCellRangeByPosition(c1, r1, c2, r2)
    except Exception:
        # The record can name cells past the edge of a file saved with a smaller sheet.
        log.debug("_user_formula_in_range: could not read the range", exc_info=True)
        return None
    for addr in rect.queryContentCells(CELL_FLAG_FORMULA).getRangeAddresses():
        sub_range = sheet.getCellRangeByPosition(addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow)
        for r, c, formula in iter_range_formula_texts(sheet, sub_range):
            if (r, c) == skip:
                continue
            if _ERROR_LITERAL_RE.fullmatch(formula) is None:
                return (c, r)
    return None


def _user_formula_in_rect(sheet: Any, row: int, col: int, rows: int, cols: int) -> tuple[int, int] | None:
    """Return (col, row) of the first user formula cell in the rectangle other than the origin."""
    if rows * cols <= 1:
        return None
    return _user_formula_in_range(sheet, col, row, col + cols - 1, row + rows - 1, skip=(row, col))


def _neighbour_coords(row: int, col: int, rows: int, cols: int) -> list[tuple[int, int, int, int]]:
    """Return (c1, r1, c2, r2) sub-ranges covering the spilled rectangle without the origin cell."""
    sub_coords: list[tuple[int, int, int, int]] = []
    if cols > 1:
        sub_coords.append((col + 1, row, col + cols - 1, row))
    if rows > 1:
        sub_coords.append((col, row + 1, col + cols - 1, row + rows - 1))
    return sub_coords


def _rect_values(sheet: Any, row: int, col: int, rows: int, cols: int) -> tuple[Any, ...] | None:
    """Snapshot current cell values beside the origin. Call only outside =PY() interpretation, or
    after ``_user_formula_in_rect`` found no user formula in the rectangle (as ``_owned_rect``
    does), because reading values can interpret a formula in the rectangle that depends on the
    =PY() cell.
    """
    # The origin is excluded so reading it never triggers interpretation of the =PY() cell.
    coords = _neighbour_coords(row, col, rows, cols)
    return uno_read(
        lambda: tuple(sheet.getCellRangeByPosition(*c).getDataArray() for c in coords),
        None,
    )


def _remember_block(sheet: Any, row: int, col: int, record: SpillRecord) -> SpillRecord:
    """Snapshot neighbour values and hold an XCellRange over the full spill rectangle.

    Both fields are updated together so the value snapshot and held range never go out of step.
    ``uno_read`` guards the range lookup because a record can name cells past the edge of a file
    saved with a smaller sheet.
    """
    record.values = _rect_values(sheet, row, col, record.rows, record.cols)
    record.block = uno_read(
        lambda: sheet.getCellRangeByPosition(col, row, col + record.cols - 1, row + record.rows - 1), None
    )
    return record


def _store_record(state: WorkbookState, sheet: Any, key: tuple[str, int, int], code: str, rows: int, cols: int) -> None:
    state.spills[key] = _remember_block(sheet, key[1], key[2], SpillRecord(code=code, rows=rows, cols=cols))


def _cell_ok(new: Any, old: Any) -> bool:
    """True when a cell is emptied or still equals its snapshot value."""
    return new == "" or new == old


def _rect_unchanged(sheet: Any, row: int, col: int, record: SpillRecord) -> bool:
    """True when every non-empty neighbour still holds the remembered value."""
    if record.values is None:
        return False
    current = _rect_values(sheet, row, col, record.rows, record.cols)
    if current is None:
        return False
    # An emptied cell counts as unchanged so deleting the formula with part of its block still
    # clears the rest; a paste or Delete Cells that replaced the origin changes neighbours in the
    # same event (ScRangeToSequence::FillMixedArray returns "" for an empty cell).
    return all(
        _cell_ok(new_val, old_val)
        for cur_sub, old_sub in zip(current, record.values, strict=True)
        for cur_row, old_row in zip(cur_sub, old_sub, strict=True)
        for new_val, old_val in zip(cur_row, old_row, strict=True)
    )


def _snapshot_grid(values: tuple[Any, ...], rows: int, cols: int) -> list[list[Any]]:
    """Expand a ``_rect_values`` tuple into a ``rows x cols`` grid (origin ``[0][0]`` unused)."""
    grid: list[list[Any]] = [[None] * cols for _unused in range(rows)]
    idx = 0
    if cols > 1:
        grid[0][1:] = list(values[idx][0])
        idx += 1
    if rows > 1:
        for r_idx, row_vals in enumerate(values[idx], start=1):
            grid[r_idx][:] = list(row_vals)
    return grid


def _surviving_axis(
    old_grid: list[list[Any]],
    cur_grid: list[list[Any]],
    del_count: int,
    use_cols: int,
) -> tuple[int, bool]:
    """Return ``(surviving_rows, full_shift_matched)`` along axis 0 for ``use_cols`` columns.

    Returns ``(0, False)`` when row 0 itself mismatches so single-axis callers fall back to
    ``(1, 1)`` instead of claiming mismatched cells in the origin row or column.
    """
    rows = len(old_grid)

    if use_cols > 1 and any(not _cell_ok(cur_grid[0][c], old_grid[0][c]) for c in range(1, use_cols)):
        return (0, False)

    # A matching prefix is safe to own because its cells equal the snapshot.
    prefix = 1
    for r in range(1, rows):
        if all(_cell_ok(cur_grid[r][c], old_grid[r][c]) for c in range(use_cols)):
            prefix = r + 1
        else:
            break

    surv = rows - del_count
    # Only a removal at the prefix end needs testing: any earlier valid removal implies this one.
    if surv >= 1 and prefix <= surv:
        if all(_cell_ok(cur_grid[r][c], old_grid[r + del_count][c]) for r in range(prefix, surv) for c in range(use_cols)):
            return (surv, True)
    if surv >= 1 and prefix >= surv:
        return (prefix, True)
    return (prefix, False)


def _inserted_axis_fits(
    sheet: Any,
    row: int,
    col: int,
    old_grid: list[list[Any]],
    cur_grid: list[list[Any]],
    ins_count: int,
    *,
    vertical: bool,
) -> bool:
    """True when ``ins_count`` empty rows (or columns) were inserted inside the spill rectangle.

    Checks that row 0 (or col 0) beside the origin is unchanged, an unchanged prefix ends before
    the edge of the old rectangle, the ``ins_count`` inserted rows (or columns) are empty, and
    the remaining snapshot cells stand ``ins_count`` further down (or right) with no user formulas.
    """
    rows, cols = len(old_grid), len(old_grid[0])
    old_seq = old_grid if vertical else [list(r) for r in zip(*old_grid, strict=True)]
    cur_seq = cur_grid if vertical else [list(r) for r in zip(*cur_grid, strict=True)]
    length = rows if vertical else cols
    width = cols if vertical else rows

    if width > 1 and cur_seq[0][1:] != old_seq[0][1:]:
        return False

    prefix = 1
    while prefix < length and cur_seq[prefix] == old_seq[prefix]:
        prefix += 1
    if prefix == length:
        return False

    if vertical:
        if row + rows + ins_count > sheet.getRows().getCount():
            return False
        gap = (col, row + prefix, col + cols - 1, row + prefix + ins_count - 1)
        tail = (col, row + prefix + ins_count, col + cols - 1, row + rows + ins_count - 1)
    else:
        if col + cols + ins_count > sheet.getColumns().getCount():
            return False
        gap = (col + prefix, row, col + prefix + ins_count - 1, row + rows - 1)
        tail = (col + prefix + ins_count, row, col + cols + ins_count - 1, row + rows - 1)

    if sheet.getCellRangeByPosition(*gap).queryContentCells(CELL_CONTENT_FLAGS).getRangeAddresses():
        return False
    # Check user formulas before getDataArray() so prepare_auto_spill never interprets a
    # dependent formula outside the old rectangle during =PY() recalculation.
    if _user_formula_in_range(sheet, *tail) is not None:
        return False
    tail_vals = uno_read(lambda: sheet.getCellRangeByPosition(*tail).getDataArray(), None)
    if tail_vals is None:
        return False
    tail_seq = [list(r) for r in tail_vals] if vertical else [list(c) for c in zip(*tail_vals, strict=True)]
    return tail_seq == old_seq[prefix:]


def _surviving_shape(
    sheet: Any,
    row: int,
    col: int,
    record: SpillRecord,
    delta: tuple[int, int] | None,
) -> tuple[int, int]:
    """Return the ``(rows, cols)`` ``record`` owns after ``delta``: smaller after a delete inside
    the block, larger after an insert inside it, else unchanged.

    A negative used-area delta may shrink the rectangle when a row or column delete pulls user
    cells in. A positive delta on one axis may grow it only when the held ``XCellRange`` grew to
    that exact rectangle (``ScCellRangesBase::Notify`` updates ranges on structural inserts,
    ``sc/source/ui/unoobj/cellsuno.cxx:1549``, but not when part of the block is dragged away) and
    the remaining snapshot cells shifted by ``delta``. Typed-over values at ``delta == (0, 0)``
    stay ours.
    """
    if delta is None or delta == (0, 0) or record.values is None:
        return (record.rows, record.cols)
    rows, cols = record.rows, record.cols
    if delta[0] >= 0 and delta[1] >= 0:
        if delta[0] > 0 and delta[1] == 0 and rows > 1:
            vertical, ins_count = True, delta[0]
        elif delta[1] > 0 and delta[0] == 0 and cols > 1:
            vertical, ins_count = False, delta[1]
        else:
            return (rows, cols)
        grown_rows, grown_cols = (rows + ins_count, cols) if vertical else (rows, cols + ins_count)
        addr = uno_read(record.block.getRangeAddress, None) if record.block is not None else None
        if addr is None or (
            addr.StartRow,
            addr.StartColumn,
            addr.EndRow,
            addr.EndColumn,
        ) != (row, col, row + grown_rows - 1, col + grown_cols - 1):
            return (rows, cols)
        current = _rect_values(sheet, row, col, rows, cols)
        if current is None:
            return (rows, cols)
        old_grid = _snapshot_grid(record.values, rows, cols)
        cur_grid = _snapshot_grid(current, rows, cols)
        if _inserted_axis_fits(sheet, row, col, old_grid, cur_grid, ins_count, vertical=vertical):
            return (grown_rows, grown_cols)
        return (rows, cols)

    current = _rect_values(sheet, row, col, rows, cols)
    if current is None:
        return (1, 1)
    old_grid = _snapshot_grid(record.values, rows, cols)
    cur_grid = _snapshot_grid(current, rows, cols)

    if all(
        _cell_ok(cur_grid[r][c], old_grid[r][c])
        for r in range(rows)
        for c in range(cols)
        if (r, c) != (0, 0)
    ):
        return (rows, cols)

    del_rows = max(0, -delta[0])
    del_cols = max(0, -delta[1])
    if del_rows > 0 and del_cols == 0:
        sr, _unused = _surviving_axis(old_grid, cur_grid, del_rows, cols)
        return (1, 1) if sr == 0 else (sr, cols)

    old_t = [list(r) for r in zip(*old_grid, strict=True)]
    cur_t = [list(r) for r in zip(*cur_grid, strict=True)]
    if del_cols > 0 and del_rows == 0:
        sc, _unused = _surviving_axis(old_t, cur_t, del_cols, rows)
        return (1, 1) if sc == 0 else (rows, sc)

    # Both axes shrank (for example deleting a row that also held the rightmost cell):
    # try each axis alone before shrinking both.
    sr, row_matched = _surviving_axis(old_grid, cur_grid, del_rows, cols)
    if row_matched:
        return (sr, cols)
    sc, col_matched = _surviving_axis(old_t, cur_t, del_cols, rows)
    if col_matched:
        return (rows, sc)
    if sr == 0:
        sr = 1
    sc_both, _unused = _surviving_axis(old_t, cur_t, del_cols, sr)
    return (sr, sc_both)


def _owned_rect(
    sheet: Any,
    row: int,
    col: int,
    record: SpillRecord | None,
    delta: tuple[int, int] | None,
) -> tuple[int, int]:
    """Return the ``(rows, cols)`` rectangle ``record`` owns at ``(row, col)``, or ``(0, 0)`` if none."""
    if record is None or record.rows * record.cols <= 1:
        return (0, 0)
    # Check user formulas before reading values: _surviving_shape calls getDataArray(), which would
    # interpret a dirty dependent formula during =PY() recalculation.
    if _user_formula_in_rect(sheet, row, col, record.rows, record.cols) is not None:
        return (0, 0)
    return _surviving_shape(sheet, row, col, record, delta)


def _clear_rect(sheet: Any, row: int, col: int, rows: int, cols: int) -> bool:
    """Clear spilled cells in the rectangle, leaving the origin formula cell untouched.

    Returns True only when every targeted sub-range is empty afterwards (a protected
    sheet ignores ``clearContents`` without raising, ``ScCellRangesBase::clearContents``).
    """
    cleared = True
    for c1, r1, c2, r2 in _neighbour_coords(row, col, rows, cols):
        try:
            target = sheet.getCellRangeByPosition(c1, r1, c2, r2)
            target.clearContents(SPILL_CLEAR_FLAGS)
            if target.queryContentCells(CELL_CONTENT_FLAGS).getRangeAddresses():
                cleared = False
        except Exception:
            # The record can name cells past the edge of a file saved with a smaller sheet.
            log.debug("_clear_rect: failed to clear spilled range", exc_info=True)
            cleared = False
    return cleared


def _classify_orphan_record(
    unchanged: bool,
    origin_empty: bool,
    formula_str: str,
    matches: list[tuple[Any, int, int]],
    frow: int,
    fcol: int,
    delta: tuple[int, int] | None,
) -> tuple[str, tuple[int, int] | None]:
    """Decide how cleanup_orphans handles a record whose origin formula no longer matches.

    Returns (action, new_coords) where action is one of:
    - "remap": exactly one match on the sheet and the used-area end shifted by the same delta
      (insert/delete of rows or columns before the block).
    - "keep": origin still holds a =PY formula, old code is absent elsewhere, the used-area
      end grew without shrinking (delta[0] >= 0, delta[1] >= 0, delta != (0, 0)), and the
      neighbour rectangle is unchanged, which covers an in-place code edit in the same
      debounce window as added cells; row/column deletes give a negative component and drop
      so a shifted-in =PY formula never inherits the old rectangle.
    - "drop_and_clear": zero matches on the sheet, the neighbour rectangle is unchanged
      (remembered this session and no non-empty neighbour changed), used-area end is unchanged
      (delta == (0, 0)), and the origin is now empty or a different =PY formula (not overwritten
      with a constant or non-PY formula).
    - "drop": everything else (cut/paste, sort, duplicate formula, stale at open, table pasted
      over the block, Delete Cells pulling other cells into the origin, constant over origin, or
      row deleted through the formula); drop the record and clear nothing.
    """
    if len(matches) == 1:
        _cell, new_row, new_col = matches[0]
        if delta == (new_row - frow, new_col - fcol):
            return ("remap", (new_row, new_col))
        return ("drop", None)
    if len(matches) > 1:
        return ("drop", None)
    origin_is_py = is_py_formula_text(formula_str)
    grew = origin_is_py and delta is not None and delta[0] >= 0 and delta[1] >= 0 and delta != (0, 0)
    emptied_or_edited = delta == (0, 0) and (origin_empty or origin_is_py)
    if (grew or emptied_or_edited) and unchanged:
        return ("keep" if grew else "drop_and_clear", None)
    return ("drop", None)


def _shifted_same_code(
    sheet: Any, row: int, col: int, record: SpillRecord, delta: tuple[int, int] | None, *, doc: Any
) -> tuple[int, int] | None:
    """Where *record*'s formula went when *delta* moved it and other cells have the same code, else None.

    In a filled-down column the formula that shifted into the old place matches the record too, so
    the spilled values decide: they left the old place and stand at the new one.
    """
    if not record.code or delta is None or delta == (0, 0) or not record.values:
        return None
    new_row, new_col = row + delta[0], col + delta[1]
    if new_row < 0 or new_col < 0:
        return None
    if _origin_matches_record(sheet, row, col, record, doc=doc) and _rect_unchanged(sheet, row, col, record):
        return None
    if _origin_matches_record(sheet, new_row, new_col, record, doc=doc) and _rect_unchanged(sheet, new_row, new_col, record):
        return (new_row, new_col)
    return None


def _used_end_delta(state: WorkbookState, sheet: Any, sheet_name: str) -> tuple[int, int] | None:
    """Return how far (rows, cols) the sheet's used-area end moved since ``state.used_ends`` was set.

    None means the sheet is not armed yet. Prepare, the deferred write and ``cleanup_orphans`` all
    compare against this one witness.
    """
    prev = state.used_ends.get(sheet_name)
    if prev is None:
        return None
    cur = _used_end(sheet)
    return (cur[0] - prev[0], cur[1] - prev[1])


def cleanup_orphans(
    state: WorkbookState,
    sheet: Any,
    *,
    doc: Any,
    sheet_name: str,
) -> None:
    """Orphaned-spill cleanup: remap moved formula cells or clear deleted spill rectangles."""
    try:
        if not main.is_current():
            return

        # Load before cleanup so a recovered read merges stored records before anything is popped.
        load_spill_registry_for_doc(doc, state)

        with sheet_modify_scope():
            delta = _used_end_delta(state, sheet, sheet_name)
            code_counts = Counter(r.code for r in state.spills.values())
            to_remove: list[tuple[tuple[str, int, int], bool]] = []
            to_remap: list[tuple[tuple[str, int, int], tuple[str, int, int]]] = []
            to_resize: list[tuple[tuple[str, int, int], tuple[int, int]]] = []
            for (s_name, frow, fcol), record in list(state.spills.items()):
                if s_name != sheet_name:
                    continue
                try:
                    moved = _shifted_same_code(sheet, frow, fcol, record, delta, doc=doc) if code_counts[record.code] > 1 else None
                    if moved is not None:
                        to_remap.append(((sheet_name, frow, fcol), (sheet_name, *moved)))
                        continue
                    if _origin_matches_record(sheet, frow, fcol, record, doc=doc):
                        if record.rows * record.cols > 1:
                            # cleanup_orphans runs outside interpretation, so resize even when a
                            # user formula is inside; otherwise advancing used_ends would lose the
                            # delta before the user clears that formula.
                            surv = _surviving_shape(sheet, frow, fcol, record, delta)
                            if surv != (record.rows, record.cols):
                                to_resize.append(((sheet_name, frow, fcol), surv))
                            else:
                                # _rect_unchanged and _surviving_shape need current values typed
                                # over a spill, and Calc's XModifyListener sends only Source=sheet
                                # with no range (ScCellRangesBase::Notify, cellsuno.cxx:1521-1528).
                                _remember_block(sheet, frow, fcol, record)
                        continue

                    cell = sheet.getCellByPosition(fcol, frow)
                    formula_str = cell.getFormula()
                    # A cell that has a record for this same code is another formula, not this one moved.
                    same_code = {k for k, r in state.spills.items() if r.code == record.code}
                    matches = [
                        m
                        for m in (iter_matching_formula_origins(sheet, record.code, doc=doc) if record.code else [])
                        if (sheet_name, m[1], m[2]) not in same_code
                    ]
                    action, new_coords = _classify_orphan_record(
                        _rect_unchanged(sheet, frow, fcol, record),
                        cell.getType() == EMPTY,
                        formula_str,
                        matches,
                        frow,
                        fcol,
                        delta,
                    )
                    if action == "remap" and new_coords is not None:
                        to_remap.append(((sheet_name, frow, fcol), (sheet_name, new_coords[0], new_coords[1])))
                    elif action in ("drop", "drop_and_clear"):
                        to_remove.append(((sheet_name, frow, fcol), action == "drop_and_clear"))
                except Exception:
                    log.debug("Failed to inspect formula cell %r", (sheet_name, frow, fcol), exc_info=True)

            if to_remove or to_remap or to_resize:
                with UndoLock(doc, hide=True):
                    for key, clear in to_remove:
                        removed_rec = state.spills.pop(key, None)
                        if clear:
                            owned_r, owned_c = _owned_rect(sheet, key[1], key[2], removed_rec, delta)
                            if owned_r * owned_c > 1:
                                _clear_rect(sheet, key[1], key[2], owned_r, owned_c)
                    for resize_key, (new_r, new_c) in to_resize:
                        resize_rec = state.spills[resize_key]
                        _store_record(state, sheet, resize_key, resize_rec.code, new_r, new_c)
                    remapped = [
                        (new_k, state.spills.pop(old_k))
                        for old_k, new_k in to_remap
                    ]
                    for new_k, rec in remapped:
                        state.spills[new_k] = rec
                    persist_spill_registry(doc, state)

            state.used_ends[sheet_name] = _used_end(sheet)
    except Exception:
        log.exception("Error in cleanup_orphans")


def load_spill_registry_for_doc(doc: Any, state: WorkbookState) -> None:
    """Load the registry from UserDefinedProperties until it succeeds; later calls do nothing."""
    if state.loaded or not state.key:
        return
    data = read_json_dict_property(doc, SPILL_REGISTRY_PROP)
    if data is None:
        return
    for key, value in data.items():
        try:
            parts = key.split(":")
            if len(parts) == 2:
                sheet_name, coords = parts
                row_col = coords.split(",")
                if len(row_col) == 2:
                    frow, fcol = int(row_col[0]), int(row_col[1])
                    if isinstance(value, dict):
                        code = str(value.get("code") or "")
                        cells = value.get("cells")
                        if cells:
                            # Registries written before rectangles listed every spilled cell;
                            # the rectangle is their bounding box with the formula cell.
                            rows = max(int(c["r"]) for c in cells) - frow + 1
                            cols = max(int(c["c"]) for c in cells) - fcol + 1
                        else:
                            rows = int(value.get("rows") or 1)
                            cols = int(value.get("cols") or 1)
                        reg_key = (sheet_name, frow, fcol)
                        if reg_key not in state.spills:
                            # Keep any in-memory record written this session (it is newer).
                            state.spills[reg_key] = SpillRecord(
                                code=code,
                                rows=max(rows, 1),
                                cols=max(cols, 1),
                            )
        except Exception:
            log.warning("spill registry skipped malformed entry %r", key, exc_info=True)
    state.loaded = True


def save_spill_registry_for_doc(doc: Any, state: WorkbookState) -> None:
    """Save the document's spill registry to its UserDefinedProperties when loaded."""
    try:
        # An unloaded map is not the full registry, so saving it would drop stored records.
        if not state.key or not state.loaded:
            return
        doc_spills: dict[str, Any] = {}
        for (sheet_name, frow, fcol), record in state.spills.items():
            doc_spills[f"{sheet_name}:{frow},{fcol}"] = {
                "code": record.code,
                "rows": record.rows,
                "cols": record.cols,
            }
        new_val = json.dumps(doc_spills)
        set_document_property(doc, SPILL_REGISTRY_PROP, new_val)
    except Exception:
        log.exception("Failed to save spill registry to document property")


def persist_spill_registry(doc: Any, state: WorkbookState) -> None:
    """Schedule one debounced registry save instead of saving per spill.

    Saving after every spill rewrites the full JSON property per spill, making a full recalc of N
    spills O(N^2). Document save events flush ``state.flush_spill_registry`` synchronously so the
    stored file never pairs new spilled cells with a stale registry.
    """
    state.mark_spill_registry_dirty(doc)


def _classify_spill_grid(grid: list[list[Any]], num_cols: int, null_dt: datetime.date) -> list[list[SpillValue]]:
    return [
        [coerce_spill_value(row[c] if c < len(row) else None, null_dt) for c in range(num_cols)]
        for row in grid
    ]


def _write_spill_values(sheet: Any, formula_row: int, formula_col: int, values: list[list[SpillValue]]) -> None:
    num_rows = len(values)
    num_cols = len(values[0])
    if num_cols > 1:
        first_row_range = sheet.getCellRangeByPosition(formula_col + 1, formula_row, formula_col + num_cols - 1, formula_row)
        first_row_range.setDataArray((tuple(v.calc_value for v in values[0][1:]),))

    if num_rows > 1:
        remaining_range = sheet.getCellRangeByPosition(formula_col, formula_row + 1, formula_col + num_cols - 1, formula_row + num_rows - 1)
        remaining_range.setDataArray(tuple(tuple(v.calc_value for v in row) for row in values[1:]))

    # Write error cells in coalesced blocks: per-cell setFormula took 7.2 s for 10,000 cells
    # over the UNO bridge vs. 0.07 s for one setFormulaArray.
    decisions: list[list[Any]] = [
        [
            ("apply", v.error_code)
            if (r_offset, c_offset) != (0, 0) and v.kind == "err" and v.error_code is not None and v.error_code != ERR_NA
            else None
            for c_offset, v in enumerate(row)
        ]
        for r_offset, row in enumerate(values)
    ]
    for r0, r1, c0, c1, code in coalesce_temporal_apply_rects(decisions):
        formula = f"=#ERR{code}!"
        rows = r1 - r0 + 1
        cols = c1 - c0 + 1
        err_range = sheet.getCellRangeByPosition(formula_col + c0, formula_row + r0, formula_col + c1, formula_row + r1)
        err_range.setFormulaArray(((formula,) * cols,) * rows)


def _apply_spill_temporal_formats(
    doc: Any, sheet: Any, formula_row: int, formula_col: int, values: list[list[SpillValue]]
) -> None:
    if not any(v.temporal_category is not None for row in values for v in row):
        return
    try:
        formats = doc.getNumberFormats()
        locale = resolve_document_locale(doc)
        standard_keys = standard_temporal_format_keys(formats, locale)

        categories = NumberFormatCategories(formats)
        decisions: list[list[Any]] = []

        for r_idx, row in enumerate(values):
            row_dec: list[Any] = []
            for c_idx, v in enumerate(row):
                if v.temporal_category is not None:
                    cell = sheet.getCellByPosition(formula_col + c_idx, formula_row + r_idx)
                    dest_cat = categories.category(int(cell.getPropertyValue("NumberFormat")))
                    if should_preserve_temporal_format(v.temporal_category, float(v.calc_value), dest_cat):
                        row_dec.append(("preserve", None))
                    else:
                        apply_k = standard_keys.get(v.temporal_category, standard_keys["date"])
                        row_dec.append(("apply", apply_k))
                elif v.kind == "e":
                    row_dec.append("empty")
                else:
                    row_dec.append(None)
            decisions.append(row_dec)

        rects = coalesce_temporal_apply_rects(decisions)
        for r0, r1, c0, c1, k in rects:
            trange = sheet.getCellRangeByPosition(formula_col + c0, formula_row + r0, formula_col + c1, formula_row + r1)
            trange.setPropertyValue("NumberFormat", int(k))
    except Exception:
        log.exception("Error applying temporal number formats during deferred spill")


def _spill_token(sheet_name: str, row: int, col: int) -> str:
    return f"spill:{sheet_name}:{row}:{col}"


def _live_origin_sheet(
    doc: Any,
    sheet: Any,
    sheet_name: str,
    formula_row: int,
    formula_col: int,
    code: str,
) -> tuple[Any, str] | None:
    """Resolve the current sheet (following renames) and verify the origin still matches ``code``."""
    try:
        sheet = doc.getSheets().getByName(sheet_name)
    except NoSuchElementException:
        # getByName raises NoSuchElementException after a rename; keep the sheet located earlier.
        log.debug("_live_origin_sheet: no sheet named %r; using the located sheet", sheet_name)
    try:
        live_sheet_name = sheet.getName()
    except Exception:
        return None
    if live_sheet_name and live_sheet_name != sheet_name:
        try:
            migrate_sheet_rename(doc, sheet_name, live_sheet_name)
        except Exception:
            log.debug("_live_origin_sheet: rename migration failed", exc_info=True)
        sheet_name = live_sheet_name

    try:
        origin_cell = sheet.getCellByPosition(formula_col, formula_row)
        if not is_matching_py_formula(origin_cell.getFormula(), code, sheet=sheet, doc=doc):
            return None
    except Exception:
        log.debug("_live_origin_sheet: origin formula check failed", exc_info=True)
        return None
    return (sheet, sheet_name)


def _clear_owned_and_shrink(
    state: WorkbookState,
    doc: Any,
    sheet: Any,
    sheet_name: str,
    row: int,
    col: int,
    record: SpillRecord | None,
    delta: tuple[int, int] | None,
    *,
    code: str,
) -> bool:
    """Clear owned neighbor cells and shrink the spill record to 1 x 1 if clearing succeeded.

    Ownership is kept if a user formula is inside (``_owned_rect`` returns ``(0, 0)``) or if
    clearing fails or content remains (for example on a protected sheet).
    Caller must hold ``UndoLock(doc, hide=True)`` and ``sheet_modify_scope``.
    """
    owned_r, owned_c = _owned_rect(sheet, row, col, record, delta)
    if owned_r * owned_c <= 1:
        return False
    before = _used_end(sheet)
    cleared = _clear_rect(sheet, row, col, owned_r, owned_c)
    if cleared:
        state.spills[(sheet_name, row, col)] = SpillRecord(code=code, rows=1, cols=1)
        persist_spill_registry(doc, state)
    _advance_used_end(state, sheet, sheet_name, before)
    return cleared


def _clear_blocked_spill(
    state: WorkbookState,
    doc: Any,
    sheet: Any,
    sheet_name: str,
    row: int,
    col: int,
) -> None:
    """Clear owned neighbor cells when a spill is blocked and shrink its record to 1 x 1.

    Excel empties a blocked spill's range; a user formula inside keeps the cells and
    the record. Owned cells skip the collision check, so shrinking prevents values typed
    into the emptied cells later from being overwritten silently.
    Caller must hold ``UndoLock(doc, hide=True)`` and ``sheet_modify_scope``.
    """
    key = (sheet_name, row, col)
    rec = state.spills.get(key)
    # A shifted-in =PY formula must not clear shifted user data under another formula's old record
    # before cleanup_orphans runs.
    if rec is None or not _origin_matches_record(sheet, row, col, rec, doc=doc):
        return
    delta = _used_end_delta(state, sheet, sheet_name)
    _clear_owned_and_shrink(state, doc, sheet, sheet_name, row, col, rec, delta, code=rec.code)


def _release_blocked_spill(
    sheet_name: str,
    formula_row: int,
    formula_col: int,
    *,
    doc: Any,
    sheet: Any,
    code: str,
    key: str,
) -> None:
    """Deferred UI-thread release for a spill that was blocked during interpretation."""
    try:
        if not main.is_current():
            return
        state = WorkbookState.for_doc(doc)
        if state is None:
            return
        with UndoLock(doc, hide=True):
            if not state.scheduled_key_matches(key):
                return
            live = _live_origin_sheet(doc, sheet, sheet_name, formula_row, formula_col, code)
            if live is None:
                return
            live_sheet, live_name = live
            with sheet_modify_scope():
                _clear_blocked_spill(state, doc, live_sheet, live_name, formula_row, formula_col)
    except Exception:
        log.exception("Error in _release_blocked_spill")


def perform_deferred_spill(
    sheet_name: str,
    formula_row: int,
    formula_col: int,
    grid: list[list[Any]],
    *,
    doc: Any,
    sheet: Any,
    code: str,
    key: str,
    echo: dict[tuple[str, int, int], Any] | None = None,
) -> None:
    """Clear old spilled cells and write new values deferred after rechecking collisions.

    Any moved or non-matching record the modify pass has not handled yet is remapped, cleared, or
    dropped first, so the recheck uses the right rectangle.
    After rechecking that targets are still free, this clears old cells, classifies the grid into ``SpillValue`` records,
    writes neighbour values/errors and updates the spill registry, then applies
    standard temporal number formats across coalesced blocks. An empty ``grid`` (``[]``) clears
    owned neighbor cells and shrinks the record to 1 x 1 (keeping ownership if a user formula is
    inside or clearing fails). If the recheck finds a collision, owned neighbor cells are cleared
    and the record shrinks to 1 x 1.

    The caller passes the sheet it located, the code it located it by, and ``WorkbookState.key``.
    The state key, the sheet looked up by name, the origin formula, and target collisions are
    checked again here on purpose: ``SETTLE_DELAY_SEC`` has passed since ``prepare_auto_spill``, and the sheet
    may have been renamed, the formula edited, or a target cell filled in between.
    ``echo`` holds the cells whose spill writes led to this queued write, mapped to the values
    their formulas returned; during clears and writes it is installed on ``state.spill_echo``
    along with this cell's own converted top-left value so LibreOffice's nested re-interpretation
    does not re-run Python.
    """
    try:
        if not main.is_current():
            return

        state = WorkbookState.for_doc(doc)
        if state is None:
            return

        with UndoLock(doc, hide=True):
            if not state.scheduled_key_matches(key):
                return

            live = _live_origin_sheet(doc, sheet, sheet_name, formula_row, formula_col, code)
            if live is None:
                return
            sheet, sheet_name = live

            reg_key = (sheet_name, formula_row, formula_col)
            prev_echo = state.spill_echo
            next_echo = dict(echo) if echo else {}
            if grid and grid[0]:
                next_echo[reg_key] = py_addin_cell_value(grid[0][0])
            state.spill_echo = next_echo
            try:
                with sheet_modify_scope():
                    # Retry loading if prepare_auto_spill's load failed; without a loaded state, save below is skipped.
                    load_spill_registry_for_doc(doc, state)
                    # The modify pass may still be waiting: remap any moved record and clear or drop
                    # any record whose formula is no longer at this origin before this write decides
                    # what it owns.
                    previous_record = state.spills.get(reg_key)
                    foreign = previous_record is not None and not _origin_matches_record(
                        sheet, formula_row, formula_col, previous_record, doc=doc
                    )
                    if foreign or _moved_record(state, sheet, sheet_name, formula_row, formula_col, doc=doc) is not None:
                        cleanup_orphans(state, sheet, doc=doc, sheet_name=sheet_name)
                    before = _used_end(sheet)
                    previous_record = state.spills.get(reg_key)
                    delta = _used_end_delta(state, sheet, sheet_name)
                    num_rows = len(grid)
                    num_cols = max(len(row) for row in grid) if num_rows > 0 else 0
                    if num_rows == 0 or num_cols == 0:
                        # Empty grid clears any owned tail; if cleanup_orphans already dropped the
                        # record, _owned_rect returns (0, 0) so no stale 1 x 1 record is written.
                        _clear_owned_and_shrink(
                            state,
                            doc,
                            sheet,
                            sheet_name,
                            formula_row,
                            formula_col,
                            previous_record,
                            delta,
                            code=code,
                        )
                        return
                    if _spill_is_blocked(
                        doc, code, sheet, sheet_name, formula_row, formula_col, num_rows, num_cols, previous_record, delta
                    ):
                        _clear_blocked_spill(state, doc, sheet, sheet_name, formula_row, formula_col)
                        return
                    owned_r, owned_c = _owned_rect(sheet, formula_row, formula_col, previous_record, delta)
                    if owned_r * owned_c > 1:
                        _clear_rect(sheet, formula_row, formula_col, owned_r, owned_c)

                    settings = doc.getNumberFormatSettings()
                    nd = settings.getPropertyValue("NullDate")
                    null_dt = datetime.date(nd.Year, nd.Month, nd.Day)

                    values = _classify_spill_grid(grid, num_cols, null_dt)
                    _write_spill_values(sheet, formula_row, formula_col, values)
                    _store_record(state, sheet, reg_key, code, num_rows, num_cols)
                    persist_spill_registry(doc, state)
                    _apply_spill_temporal_formats(doc, sheet, formula_row, formula_col, values)
                    _advance_used_end(state, sheet, sheet_name, before)
            finally:
                state.spill_echo = prev_echo

    except Exception:
        log.exception("Error in perform_deferred_spill")


def cell_is_matrix(sheet: Any, cell: Any) -> bool:
    """True when the located formula cell is part of a multi-cell array formula block."""

    def _probe() -> bool:
        cursor = sheet.createCursorByRange(cell)
        cursor.collapseToCurrentArray()
        addr = cursor.getRangeAddress()
        return (addr.EndColumn > addr.StartColumn) or (addr.EndRow > addr.StartRow)

    return uno_read(_probe, False)


@dataclass(frozen=True, slots=True)
class PreparedSpill:
    """A located formula origin whose spill fits: prepare_auto_spill returns it on the UI thread and queue_deferred_spill_write writes the neighbors from it.

    ``key`` is the workbook's ``WorkbookState.key``; ``code`` is what the origin was located by and what ``perform_deferred_spill`` re-matches.
    """

    sheet_name: str
    formula_row: int
    formula_col: int
    sheet: Any
    key: str
    code: str


def _record_spill_blocked(
    doc: Any,
    code: str,
    sheet_name: str,
    row: int,
    col: int,
    num_rows: int,
    num_cols: int,
    blocker: tuple[int, int] | None,
    *,
    in_previous_rect: bool = False,
) -> None:
    """Record why a =PY spill was blocked in the diagnostics store."""
    if blocker is not None and in_previous_rect:
        msg = (
            f"#SPILL!: {format_address(blocker[0], blocker[1])} inside the previous spill "
            "contains a formula; clear or move it so the spill can overwrite the range."
        )
    elif blocker is not None:
        needed = qualify_a1(
            sheet_name,
            format_range(col, row, col + num_cols - 1, row + num_rows - 1, collapse_single=True),
        )
        msg = (
            f"#SPILL!: the {num_rows} x {num_cols} result needs {needed}, "
            f"but {format_address(blocker[0], blocker[1])} is not empty. "
            "Nothing beside the formula was written; clear that cell or move the formula."
        )
    else:
        origin_ref = qualify_a1(sheet_name, format_address(col, row))
        msg = (
            f"#SPILL!: the {num_rows} x {num_cols} result from {origin_ref} "
            "runs past the edge of the sheet. Move the formula up or left."
        )
    best_effort(
        lambda: get_diagnostics_store().record(
            workbook_key=diagnostics_workbook_key(doc),
            code=code,
            status="error",
            message=msg,
        ),
        "record blocked spill",
    )


def _spill_is_blocked(
    doc: Any,
    code: str,
    sheet: Any,
    sheet_name: str,
    row: int,
    col: int,
    num_rows: int,
    num_cols: int,
    previous_record: SpillRecord | None,
    delta: tuple[int, int] | None,
) -> bool:
    """Return True and record diagnostics if any target cell is out of bounds, occupied outside the
    owned part of ``previous_record``, or holds a user formula."""
    if num_rows == 0 or num_cols == 0:
        # Scalar/empty results need no cells beside the origin, so a user formula in the old
        # rectangle must not block the origin with #SPILL!; _owned_rect preserves those cells.
        return False
    if previous_record is not None and previous_record.rows * previous_record.cols > 1:
        blocker = _user_formula_in_rect(sheet, row, col, previous_record.rows, previous_record.cols)
        if blocker is not None:
            _record_spill_blocked(
                doc=doc,
                code=code,
                sheet_name=sheet_name,
                row=row,
                col=col,
                num_rows=num_rows,
                num_cols=num_cols,
                blocker=blocker,
                in_previous_rect=True,
            )
            return True
    if num_rows * num_cols <= 1:
        return False

    if row + num_rows > sheet.getRows().getCount() or col + num_cols > sheet.getColumns().getCount():
        _record_spill_blocked(doc, code, sheet_name, row, col, num_rows, num_cols, None)
        return True

    owned_rows, owned_cols = _owned_rect(sheet, row, col, previous_record, delta)

    # The growth is two strips around the part already owned (at least the formula cell): right of
    # it, then below it. They follow row-major order, so the first strip with content holds the
    # first blocker. queryContentCells reads cell types only (ScCellRangesBase::queryContentCells,
    # sc/source/ui/unoobj/cellsuno.cxx); reading values here would interpret formulas that may
    # depend on the =PY() cell being recalculated.
    kept_rows = min(max(owned_rows, 1), num_rows)
    kept_cols = min(max(owned_cols, 1), num_cols)
    strips: list[tuple[int, int, int, int]] = []
    if kept_cols < num_cols:
        strips.append((col + kept_cols, row, col + num_cols - 1, row + kept_rows - 1))
    if kept_rows < num_rows:
        strips.append((col, row + kept_rows, col + num_cols - 1, row + num_rows - 1))
    for strip in strips:
        occupied = sheet.getCellRangeByPosition(*strip).queryContentCells(CELL_CONTENT_FLAGS).getRangeAddresses()
        if occupied:
            blocker_row, blocker_col = min((a.StartRow, a.StartColumn) for a in occupied)
            log.debug("Spill: collision at %r", (blocker_row, blocker_col))
            _record_spill_blocked(doc, code, sheet_name, row, col, num_rows, num_cols, (blocker_col, blocker_row))
            return True
    return False


def _origin_matches_record(sheet: Any, frow: int, fcol: int, record: SpillRecord, *, doc: Any) -> bool:
    formula = sheet.getCellByPosition(fcol, frow).getFormula()
    return (
        is_matching_py_formula(formula, record.code, sheet=sheet, doc=doc)
        if record.code
        else is_py_formula_text(formula)
    )


def _moved_record(
    state: WorkbookState,
    sheet: Any,
    sheet_name: str,
    row: int,
    col: int,
    *,
    doc: Any,
) -> SpillRecord | None:
    """Return this cell's record when rows or columns before it were inserted or deleted and
    cleanup_orphans has not remapped it yet; None when the cell already has its own record.

    Inserting a row inside a data range recalculates =PY() at once, ``SETTLE_DELAY_SEC`` before the modify pass
    remaps. The record looked up is the one at this cell minus the used-area delta (the same
    witness _classify_orphan_record uses). Reads only, because it also runs during interpretation.
    """
    record = state.spills.get((sheet_name, row, col))
    if record is not None and _origin_matches_record(sheet, row, col, record, doc=doc):
        return None
    delta = _used_end_delta(state, sheet, sheet_name)
    if delta is None or delta == (0, 0):
        return None
    moved = state.spills.get((sheet_name, row - delta[0], col - delta[1]))
    # cleanup_orphans never remaps a record without code.
    if moved is None or not moved.code or not _origin_matches_record(sheet, row, col, moved, doc=doc):
        return None
    return moved


def arm_spill_registry(ctx: Any, doc: Any, state: WorkbookState) -> None:
    """Load the document's spill registry and arm modify listeners on sheets with records (UI thread)."""
    load_spill_registry_for_doc(doc, state)
    if not state.spills:
        return
    sheets = doc.getSheets()
    armed: dict[str, Any] = {}
    for (sheet_name, frow, fcol), record in state.spills.items():
        if sheet_name not in armed:
            sheet = uno_read(lambda: sheets.getByName(sheet_name), None)
            armed[sheet_name] = sheet
            if sheet is not None:
                _arm_sheet(ctx, doc, state, sheet, sheet_name)
        else:
            sheet = armed[sheet_name]
        if sheet is not None and uno_read(lambda: _origin_matches_record(sheet, frow, fcol, record, doc=doc), False):
            _remember_block(sheet, frow, fcol, record)


def prepare_auto_spill(
    ctx: Any,
    doc: Any,
    state: WorkbookState,
    origin: FormulaOrigin,
    code: str,
    grid_to_spill: list[list[Any]],
) -> PreparedSpill | Literal["#SPILL!"] | None:
    """Check spill collisions for an already-located formula origin (UNO / UI thread).

    Called with the origin already located and known not to be an array block
    (``CellContext.is_matrix`` on the main path, ``cell_is_matrix`` in the off-main
    callback). Returns ``"#SPILL!"`` on collision (recording the reason in the
    diagnostics store, which the LibrePy sidebar and ``write_range`` read, and
    scheduling a deferred clear of owned neighbor cells), ``PreparedSpill`` when
    the neighbor write or stale-spill clear should proceed, or ``None`` when
    ``state.key`` is empty or ``grid_to_spill`` is empty with no multi-cell
    record or pending write at this origin.
    When rows or columns before a formula were inserted or deleted, it uses its unmoved record's
    rectangle; the deferred write remaps and saves.
    """
    if not state.key:
        return None
    sheet = origin.sheet
    formula_row = origin.row
    formula_col = origin.col
    sheet_name = origin.sheet_name

    load_spill_registry_for_doc(doc, state)

    num_rows = len(grid_to_spill)
    num_cols = max(len(row) for row in grid_to_spill) if num_rows > 0 else 0
    reg_key = (sheet_name, formula_row, formula_col)
    previous_record = _moved_record(state, sheet, sheet_name, formula_row, formula_col, doc=doc) or state.spills.get(reg_key)
    if (
        (num_rows == 0 or num_cols == 0)
        and (previous_record is None or previous_record.rows * previous_record.cols <= 1)
        and not state.has_pending_spill(reg_key)
    ):
        # Plain scalar formulas with no multi-cell record or queued write must not arm a modify
        # listener or schedule a deferred write.
        return None

    try:
        _arm_sheet(ctx, doc, state, sheet, sheet_name)
    except Exception:
        log.exception("Failed to register modify listener on sheet")

    delta = _used_end_delta(state, sheet, sheet_name)

    if _spill_is_blocked(
        doc, code, sheet, sheet_name, formula_row, formula_col, num_rows, num_cols, previous_record, delta
    ):
        # Cells cannot be written during interpretation; scheduling on the shared token
        # replaces any pending write for this origin (even when no record exists yet) and
        # lets a later fitting recalculation replace or cancel the release.
        key = state.key
        state.debounce.schedule(
            _spill_token(sheet_name, formula_row, formula_col),
            SETTLE_DELAY_SEC,
            lambda: _release_blocked_spill(
                sheet_name,
                formula_row,
                formula_col,
                doc=doc,
                sheet=sheet,
                code=code,
                key=key,
            ),
        )
        return "#SPILL!"
    return PreparedSpill(sheet_name, formula_row, formula_col, sheet=sheet, key=state.key, code=code)


def queue_deferred_spill_write(state: WorkbookState, doc: Any, prepared: PreparedSpill, grid_to_spill: list[list[Any]]) -> None:
    """Post neighbor writes to the UI thread after the ``SETTLE_DELAY_SEC`` settle."""
    reg_key = (prepared.sheet_name, prepared.formula_row, prepared.formula_col)
    gen = state.queue_pending_spill(reg_key)
    token = _spill_token(*reg_key)
    # A write queued from inside another cell's spill write must keep that cell's echo entry,
    # or two volatile spilling cells re-run and re-queue each other forever.
    echo = dict(state.spill_echo)

    def _write() -> None:
        live_name = uno_read(prepared.sheet.getName, "") or prepared.sheet_name
        if not state.finish_pending_spill((live_name, prepared.formula_row, prepared.formula_col), gen):
            return
        perform_deferred_spill(
            prepared.sheet_name,
            prepared.formula_row,
            prepared.formula_col,
            grid_to_spill,
            doc=doc,
            sheet=prepared.sheet,
            code=prepared.code,
            key=prepared.key,
            echo=echo,
        )

    state.debounce.schedule(token, SETTLE_DELAY_SEC, _write)


def write_spill_after_recalc(
    ctx: Any, doc: Any, state: WorkbookState, origin: FormulaOrigin, code: str, grid: list[list[Any]]
) -> None:
    """Write *grid* beside *origin* now, or clear its old spill when *grid* is empty (UI thread, after the recalculation).

    The formula has already returned, so a collision cannot change its value to ``#SPILL!``: the cell
    keeps its own value, the reason goes to the diagnostics store, and ``prepare_auto_spill`` schedules
    clearing the old neighbor cells.
    """
    if cell_is_matrix(origin.sheet, origin.cell):
        return
    prepared = prepare_auto_spill(ctx, doc, state, origin, code, grid)
    if not isinstance(prepared, PreparedSpill):
        return
    # Cancel any pending release or older write for this origin before writing synchronously so an
    # earlier one cannot fire later and wipe the fresh spill.
    reg_key = (prepared.sheet_name, prepared.formula_row, prepared.formula_col)
    state.debounce.cancel(_spill_token(*reg_key))
    state.supersede_pending_spill(reg_key)
    perform_deferred_spill(
        prepared.sheet_name, prepared.formula_row, prepared.formula_col, grid,
        doc=doc, sheet=prepared.sheet, code=prepared.code, key=prepared.key,
    )


def adopt_copied_spills(ctx: Any, doc: Any, state: WorkbookState, code: str, origins: list[FormulaOrigin]) -> None:
    """Give a copied =PY() cell a record for the spill that was copied with it.

    Copying a sheet copies the spilled values but not their record, so they would
    block the copy's own spill. A cell without a record is such a copy when a cell
    at the same place on another sheet has the same code and the same remembered
    values. Equal values anywhere else may be the user's own, so they go through the
    normal collision check. Call before writing any spill of *code*, while the remembered values
    are still the ones that were copied.
    """
    for sheet, sheet_name in {o.sheet_name: (o.sheet, o.sheet_name) for o in origins}.values():
        if _used_end_delta(state, sheet, sheet_name) not in (None, (0, 0)):
            # Rows or columns were inserted or deleted: move the records before asking which cells have none.
            cleanup_orphans(state, sheet, doc=doc, sheet_name=sheet_name)
    sheet_names = {name for name, _row, _col in state.spills}
    for origin in origins:
        key = (origin.sheet_name, origin.row, origin.col)
        if key in state.spills:
            continue
        for name in sheet_names:
            source = state.spills.get((name, origin.row, origin.col))
            if source is None or source.code != code or source.rows * source.cols <= 1 or not source.values:
                continue
            if _rect_values(origin.sheet, origin.row, origin.col, source.rows, source.cols) == source.values:
                _arm_sheet(ctx, doc, state, origin.sheet, origin.sheet_name)
                _store_record(state, origin.sheet, key, code, source.rows, source.cols)
                persist_spill_registry(doc, state)
                break
