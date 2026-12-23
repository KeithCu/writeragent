# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Names for the inputs of a converted formula (price, qty = data), from the labels of the sheet.

A named range or a table column has its name. A cell, or a range of one column or one row, takes
the header above it or the label at its left. A block of several columns and rows takes the name
of its sheet. An input with no clear label keeps data[i]. Nothing here reads the document: the
cells arrive as plain values.
"""

from __future__ import annotations

import builtins
import keyword
import re
import unicodedata
from typing import TYPE_CHECKING, Any, NamedTuple

from plugin.calc.address_utils import column_to_index, parse_address, split_sheet_prefix

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    # The cells of one sheet from A1 on, as getDataArray gives them: text, a float for any number, "" for an empty cell, None for an error.
    Grid = Sequence[Sequence[Any]]
    # Reads the cells of the named sheet from A1 to the given last column and row; None when it cannot.
    LabelReader = Callable[[str, int, int], Grid | None]

# Names a generated one must not take: Python's own, those of the generated code, and those =PY() defines.
_TAKEN = frozenset(dir(builtins)) | frozenset(
    """calc collections csv data dt invalidate_session_tables itertools json math np pd plt query_folder_df random ranges re result
    run_sql scoped_dir session_duckdb sp st statistics vba xl""".split()
)
# A larger rectangle is not read for labels, and the inputs on that sheet keep data[i].
MAX_LABEL_CELLS = 1_000_000
# Labels longer than 8 words are notes, not names; kept names cap at 5 words / 32 chars; stop scanning headers past 3 blank rows.
_MAX_WORDS, _MAX_CHARS, _MAX_LABEL_WORDS, _MAX_EMPTY_ABOVE = 5, 32, 8, 3
_BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_SIGNS = {"%": " pct ", "&": " and ", "#": " no "}
_WORD_RE = re.compile(r"[^\W_]+")
# Trailing glue words dropped when a long label is truncated so a name does not end on "of" or "for".
_END_WORDS = frozenset("a an and as at by for from in of on or per the to vs with".split())
# A period (FY24, Q1, Jan, Monday, Year 3) heads a column of every row, so it names none of them.
_PERIOD_RE = re.compile(
    r"(fy|cy|q|h|year|yr|month|week|day|period|quarter) ?\d+\w*"
    r"|(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december"
    r"|mon|tue|wed|thu|fri|sat|sun|monday|tuesday|wednesday|thursday|friday|saturday|sunday)( \d+)?"
)
_REF_RE = re.compile(r"(\$?)([A-Z]{1,3})(\$?)(\d+)(?::(\$?)([A-Z]{1,3})(\$?)(\d+))?")
_TABLE_COLUMN_RE = re.compile(r"[^\W\d]\w*\[([^\[\]]+)\]")


def free_name(name: str) -> str:
    """*name*, with an underscore after it when Python, the generated code or =PY() uses it: max_, data_."""
    return name + "_" if keyword.iskeyword(name) or name in _TAKEN else name


def label_name(label: str) -> str | None:
    """The Python name a label gives: "Investment Weight (x)" is investment_weight. None for a note, a period or a number."""
    text = _BRACKETS_RE.sub(" ", unicodedata.normalize("NFKC", label))
    for sign, word in _SIGNS.items():
        text = text.replace(sign, word)
    words = _WORD_RE.findall(text.lower())
    # Reject empty labels, multi-word notes, leading digits, "n/a", and calendar periods.
    if not words or len(words) > _MAX_LABEL_WORDS or words[0][0].isdigit() or words == ["n", "a"] or _PERIOD_RE.fullmatch(" ".join(words)):
        return None
    kept = words[:_MAX_WORDS]
    while len("_".join(kept)) > _MAX_CHARS:
        kept.pop()
    while len(kept) < len(words) and kept and kept[-1] in _END_WORDS:
        kept.pop()
    name = "_".join(kept)
    # Calc counts a formula string in UTF-16 units (MAXSTRLEN, sc/inc/compiler.hxx), so a letter that takes two is left out.
    if not name.isidentifier() or max(name) > "\uffff":
        return None
    return free_name(name)


class _Ref(NamedTuple):
    """A cell or range input, 0-based. A side without $ moves when the formula is filled that way."""

    sheet: str  # as the formula spells it; the formula's own sheet when it names none
    col: int
    row: int
    end_col: int
    end_row: int
    col_moves: bool
    row_moves: bool
    is_range: bool  # written with a colon, as the one-cell range C10:C10 is


def _parse_ref(data_range: str, own_sheet: str) -> _Ref | None:
    sheet, cells = split_sheet_prefix(data_range)
    m = _REF_RE.fullmatch(cells)
    if m is None:
        return None
    col, row = column_to_index(m[2]), int(m[4]) - 1
    end_col, end_row = (column_to_index(m[6]), int(m[8]) - 1) if m[6] else (col, row)
    fixed_col, fixed_row = bool(m[1] and (m[5] or not m[6])), bool(m[3] and (m[7] or not m[6]))
    return _Ref(sheet or own_sheet, col, row, end_col, end_row, not fixed_col, not fixed_row, bool(m[6]))


def _relative_key(code: str, refs: Sequence[_Ref | str], col: int, row: int) -> tuple[Any, ...]:
    """Equal for two cells that hold the same formula, filled from one to the other."""
    key: list[Any] = [code]
    for ref in refs:
        if isinstance(ref, str):
            key.append(ref)
            continue
        dc, dr = col * ref.col_moves, row * ref.row_moves
        key.append((ref.sheet.upper(), ref.col - dc, ref.row - dr, ref.end_col - dc, ref.end_row - dr, ref.col_moves, ref.row_moves, ref.is_range))
    return tuple(key)


def _at(grid: Grid, col: int, row: int) -> Any:
    return grid[row][col] if 0 <= row < len(grid) and 0 <= col < len(grid[row]) else ""


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


class _ColumnHeaders(NamedTuple):
    """Precomputed header lookup for one column: each row's nearest header above, plus tail state for rows past the grid."""

    rows: list[str | None]
    tail_text: str | None
    tail_empty: int


def _column_headers(grid: Grid, col: int) -> _ColumnHeaders:
    """One pass down *col*: for each row, the top text of the nearest stack above within _MAX_EMPTY_ABOVE empty cells."""
    rows: list[str | None] = []
    top_text: str | None = None
    in_text = False
    empty = 0
    for grid_row in grid:
        value = grid_row[col] if col < len(grid_row) else ""
        if _is_text(value):
            if not in_text:
                top_text = value
                in_text = True
            empty = 0
            rows.append(top_text)
        else:
            in_text = False
            if value == "":
                empty += 1
            rows.append(top_text if empty <= _MAX_EMPTY_ABOVE else None)
    return _ColumnHeaders(rows, top_text, empty)


def _header(grid: Grid, ref: _Ref, cache: dict[tuple[str, int], _ColumnHeaders]) -> str | None:
    """The nearest text above, past numbers and up to three empty cells; of texts one over the other, the top one.

    A range that starts on its own header (a text with a float under it) has that header.
    """
    row = ref.row - 1
    if ref.end_row > ref.row and _is_text(_at(grid, ref.col, ref.row)) and isinstance(_at(grid, ref.col, ref.row + 1), float):
        row = ref.row
    if row < 0:
        return None
    key = (ref.sheet.upper(), ref.col)
    if key not in cache:
        cache[key] = _column_headers(grid, ref.col)
    col_headers = cache[key]
    if row < len(col_headers.rows):
        return col_headers.rows[row]
    return col_headers.tail_text if col_headers.tail_empty + (row - len(col_headers.rows) + 1) <= _MAX_EMPTY_ABOVE else None


def _left_label(grid: Grid, ref: _Ref) -> str | None:
    """The nearest text at the left, past numbers and empty cells; of texts side by side, the leftmost (the others are units and remarks)."""
    col = ref.col - 1
    while col >= 0 and not _is_text(_at(grid, col, ref.row)):
        col -= 1
    while col > 0 and _is_text(_at(grid, col - 1, ref.row)):
        col -= 1
    return _at(grid, col, ref.row) if col >= 0 else None


def _ref_name(
    ref: _Ref,
    grid: Grid | None,
    own_sheet: str,
    formula_row: int,
    filled_right: bool,
    filled_down: bool,
    header_cache: dict[tuple[str, int], _ColumnHeaders],
) -> str | None:
    tall, wide = ref.end_row > ref.row, ref.end_col > ref.col
    on_own_sheet = ref.sheet.upper() == own_sheet.upper()
    if tall and wide:
        return "table" if on_own_sheet else label_name(ref.sheet)
    moves_right, moves_down = filled_right and ref.col_moves, filled_down and ref.row_moves
    if grid is None or (moves_right and moves_down):
        return None
    # The name has to fit every cell of the filled run: an input that moves down with it has another row
    # in each cell, so only the header above fits, and one that moves right has only the label at its left.
    if tall or moves_down:
        order: tuple[bool, ...] = (True,)
    elif wide or moves_right:
        order = (False,)
    else:
        order = (True, False) if on_own_sheet and ref.row == formula_row else (False, True)
    for use_header in order:
        label = _header(grid, ref, header_cache) if use_header else _left_label(grid, ref)
        name = label_name(label) if label is not None else None
        if name is not None:
            return name
    return None


def _endings(first: _Ref, second: _Ref) -> tuple[str, str] | None:
    """What tells two one-cell inputs with one label apart: _cell for the one-cell range, _above or _left for a neighbour."""
    if first.sheet.upper() != second.sheet.upper() or first.end_row > first.row or first.end_col > first.col or second.end_row > second.row or second.end_col > second.col:
        return None
    step = (second.col - first.col, second.row - first.row)
    if step == (0, 0) and first.is_range != second.is_range:
        return ("_cell", "") if first.is_range else ("", "_cell")
    if first.is_range or second.is_range:
        return None
    return {(0, 1): ("_above", ""), (0, -1): ("", "_above"), (1, 0): ("_left", ""), (-1, 0): ("", "_left")}.get(step)


def _input_names(
    refs: Sequence[_Ref | str],
    grids: Mapping[str, Grid | None],
    own_sheet: str,
    formula_row: int,
    filled_right: bool,
    filled_down: bool,
    header_cache: dict[tuple[str, int], _ColumnHeaders],
) -> list[str | None]:
    names: list[str | None] = []
    for ref in refs:
        if not isinstance(ref, str):
            names.append(_ref_name(ref, grids.get(ref.sheet.upper()), own_sheet, formula_row, filled_right, filled_down, header_cache))
        elif (column := _TABLE_COLUMN_RE.fullmatch(ref)) is not None:
            names.append(label_name(column[1]))
        else:
            names.append(label_name(ref) if ref.isidentifier() else None)
    for name in {name for name in names if names.count(name) > 1 and name is not None}:
        same = [i for i, other in enumerate(names) if other == name]
        one, two = refs[same[0]], refs[same[1]]
        endings = _endings(one, two) if len(same) == 2 and not isinstance(one, str) and not isinstance(two, str) else None
        for i, ending in zip(same, endings or [None] * len(same)):
            names[i] = None if ending is None else name.rstrip("_") + ending if ending else name
    names = [name if names.count(name) == 1 else None for name in names]
    named = sum(name is not None for name in names)
    return names if named * 2 >= len(names) else [None] * len(names)


def sheet_input_names(
    formulas: Mapping[str, tuple[str, Sequence[str]]], own_sheet: str, read_labels: LabelReader, sheet_bounds: Mapping[str, tuple[int, int]] | None = None
) -> dict[str, list[str | None]]:
    """For each formula (address -> its code and data ranges), a name for each input, or None where it keeps data[i].

    The cells of one filled run get the names of its first cell, so the run keeps one text.
    *sheet_bounds* is the last used column and row of each sheet, by upper-case name.
    """
    cells = {parse_address(addr): addr for addr in formulas}
    refs = {cell: [_parse_ref(text, own_sheet) or text for text in formulas[addr][1]] for cell, addr in cells.items()}
    keys = {cell: _relative_key(formulas[addr][0], refs[cell], *cell) for cell, addr in cells.items()}
    # Labels are above or at the left of an input (plus one row below a tall range's start to detect an inline
    # header), so each sheet is read from A1 to its furthest input. A block needs no label.
    reach: dict[str, tuple[str, int, int]] = {}
    for found in refs.values():
        for ref in found:
            if not isinstance(ref, str) and not (ref.end_row > ref.row and ref.end_col > ref.col):
                _name, col, row = reach.get(ref.sheet.upper(), ("", 0, 0))
                reach[ref.sheet.upper()] = (ref.sheet, max(col, ref.col), max(row, ref.row + (ref.end_row > ref.row)))
    grids: dict[str, Grid | None] = {}
    for key, (sheet, col, row) in reach.items():
        end_col, end_row = (sheet_bounds or {}).get(key, (col, row))
        col, row = min(col, end_col), min(row, end_row)
        grids[key] = read_labels(sheet, col, row) if (col + 1) * (row + 1) <= MAX_LABEL_CELLS else None
    top: dict[tuple[int, int], tuple[int, int]] = {}
    first: dict[tuple[int, int], tuple[int, int]] = {}
    for cell in sorted(keys):
        col, row = cell
        top[cell] = top[col, row - 1] if keys.get((col, row - 1)) == keys[cell] else cell
        first[cell] = first[col - 1, row] if keys.get((col - 1, row)) == keys[cell] else cell

    def filled(cell: tuple[int, int]) -> tuple[bool, bool]:
        col, row = cell
        return first[cell] != cell or keys.get((col + 1, row)) == keys[cell], top[cell] != cell or keys.get((col, row + 1)) == keys[cell]

    header_cache: dict[tuple[str, int], _ColumnHeaders] = {}
    by_head: dict[tuple[int, int], list[str | None]] = {}
    names: dict[str, list[str | None]] = {}
    for cell in keys:
        head = top[cell] if filled(cell)[1] else first[cell]
        if head not in by_head:
            by_head[head] = _input_names(refs[head], grids, own_sheet, head[1], *filled(head), header_cache)
        names[cells[cell]] = by_head[head]
    return names
