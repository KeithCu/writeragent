# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Remaining Writer table edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
import re
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_helpers import (
    all_table_cell_texts,
    band_grids,
    body_tables,
    body_unchanged_except,
    cell_plain_text,
    cell_row_col,
    comparable_block,
    edited_cell_els,
    is_empty_cell,
    para_index_containing,
    select_phrase,
    table_pair,
    token,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

LEFT_OUT: dict[str, str] = {}


def _find_table(view: WriterSnap, name: str) -> tuple[int, dict[str, Any]] | None:
    for idx, block in body_tables(view):
        if block["table_name"] == name:
            return idx, block
    return None


def _cell_pos(table: dict[str, Any], cell_name: str) -> int | None:
    for idx, (cname, _props, _els) in enumerate(table["cells"]):
        if cname == cell_name:
            return idx
    return None


def _cell_els(table: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Cell element lists in document order, dropping cell names.

    Writer renames cells after a merge (C1 becomes B1), so a name check would
    reject a correct merge. ``comparable_block`` also drops the table name.
    """
    return [els for _name, _props, els in comparable_block(table)["cells"]]


def _nested_name(view: WriterSnap) -> tuple[int, str] | None:
    for idx, block in body_tables(view):
        for _cname, _props, els in block["cells"]:
            for el in els:
                if "cells" in el and el.get("table_name"):
                    return idx, el["table_name"]
    return None


def _make_insert_at_caret(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    if not select_phrase(view, "Closing summary for final approval.", caret=True, after=True):
        return None
    size = rng.choice((1, 2, 3))
    tok = token(rng, "Caret")
    data = [[tok if r == 0 and c == 0 else f"R{r}C{c}" for c in range(size)] for r in range(size)]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        idx = para_index_containing(before, "Closing summary for final approval.")
        if idx is None or len(after["body"]) != len(before["body"]) + 2:
            return False
        tbl = after["body"][idx + 1]
        empty = after["body"][idx + 2]
        if "cells" not in tbl or "cells" in empty or empty.get("text") != "":
            return False
        flat = [cell for row in data for cell in row]
        if tbl["rows"] != size or tbl["cols"] != size or all_table_cell_texts(tbl) != flat:
            return False
        before_cmp = [comparable_block(block) for block in before["body"]]
        after_cmp = [comparable_block(block) for block in after["body"]]
        return after_cmp[: idx + 1] == before_cmp[: idx + 1] and after_cmp[idx + 3 :] == before_cmp[idx + 1 :]

    return Call(
        args={"rows": size, "columns": size, "data": data},
        allowed=Allowed(added=2),
        landed=landed,
    )


def _make_merge(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    found = _find_table(view, "ScheduleTable")
    if found is None:
        return None
    table_idx, table = found
    if table["rows"] < 2 or table["cols"] < 2 or _cell_pos(table, "A1") is None or _cell_pos(table, "B1") is None:
        return None

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        pair = table_pair(before, after, table_idx)
        if pair is None:
            return False
        before_tbl, after_tbl = pair
        a1 = _cell_pos(before_tbl, "A1")
        b1 = _cell_pos(before_tbl, "B1")
        if a1 is None or b1 is None:
            return False
        expected = [list(els) for els in _cell_els(before_tbl)]
        # An empty A1 keeps its empty paragraph, so B1's elements are appended rather than joined by text.
        if not is_empty_cell(expected[b1]):
            expected[a1] = expected[a1] + expected[b1]
        del expected[b1]
        return _cell_els(after_tbl) == expected and body_unchanged_except(before, after, {table_idx})

    return Call(
        args={"name": "ScheduleTable", "cell_range": "A1:B1"},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_split(direction: str) -> Any:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        found = _find_table(view, "ScheduleTable")
        if found is None:
            return None
        table_idx, table = found
        if _cell_pos(table, "B2") is None:
            return None
        parts = rng.choice((2, 3))

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            pair = table_pair(before, after, table_idx)
            if pair is None:
                return False
            before_tbl, after_tbl = pair
            extra = parts - 1
            if direction == "rows":
                if after_tbl["rows"] != before_tbl["rows"] + extra:
                    return False
                # A row split of B2 places the new cells after the last cell of row 2.
                insert_after = max(
                    idx
                    for idx, (cname, _props, _els) in enumerate(before_tbl["cells"])
                    if (coords := cell_row_col(cname)) is not None and coords[0] == 1
                )
            else:
                if after_tbl["rows"] != before_tbl["rows"]:
                    return False
                insert_after = _cell_pos(before_tbl, "B2")
                if insert_after is None:
                    return False
            before_cells = _cell_els(before_tbl)
            after_cells = _cell_els(after_tbl)
            if len(after_cells) != len(before_cells) + extra:
                return False
            added = after_cells[insert_after + 1 : insert_after + 1 + extra]
            if not all(is_empty_cell(els) for els in added):
                return False
            rest = after_cells[: insert_after + 1] + after_cells[insert_after + 1 + extra :]
            return rest == before_cells and body_unchanged_except(before, after, {table_idx})

        return Call(
            args={"name": "ScheduleTable", "cell": "B2", "direction": direction, "parts": parts},
            allowed=Allowed(replaced=1),
            landed=landed,
        )

    return make


def _make_set_cell_kind(kind: str) -> Any:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        tok = token(rng, "Set")
        if kind == "several":
            found = _find_table(view, "ScheduleTable")
            cell = "A2"
            text = f"{tok} first\n{tok} second"
        elif kind == "number":
            found = _find_table(view, "CalcTable")
            cell = "B2"
            text = tok
        elif kind == "formula":
            found = _find_table(view, "CalcTable")
            cell = ""
            if found is not None:
                for cname, props, _els in found[1]["cells"]:
                    if props.get("formula"):
                        cell = cname
                        break
            text = tok
        else:
            found = _find_table(view, "NestHost")
            cell = "A1"
            text = tok
        if found is None or not cell:
            return None
        table_idx, table = found
        cell_pos = _cell_pos(table, cell)
        if cell_pos is None:
            return None

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            els = edited_cell_els(before, after, table_idx, cell_pos)
            if els is None:
                return False
            joined = cell_plain_text(els)
            if kind == "several":
                return joined == text and len([el for el in els if "cells" not in el]) >= 2
            if kind == "nested":
                before_nested = [el for el in _cell_els(before["body"][table_idx])[cell_pos] if "cells" in el]
                after_nested = [el for el in els if "cells" in el]
                return tok in joined and after_nested == before_nested
            return joined == text

        return Call(
            args={"name": table["table_name"], "cell": cell, "text": text},
            allowed=Allowed(replaced=1),
            landed=landed,
        )

    return make


def _make_delete_nested(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    found = _nested_name(view)
    if found is None:
        return None
    table_idx, nested = found

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if _nested_name(after) is not None or table_idx >= len(after["body"]):
            return False
        if "cells" not in after["body"][table_idx]:
            return False
        before_tbl = before["body"][table_idx]
        after_tbl = after["body"][table_idx]
        if len(before_tbl["cells"]) != len(after_tbl["cells"]):
            return False
        for (b_name, b_props, b_els), (a_name, a_props, a_els) in zip(before_tbl["cells"], after_tbl["cells"]):
            if b_name != a_name or b_props != a_props:
                return False
            kept = [el for el in b_els if not ("cells" in el and el.get("table_name") == nested)]
            if [comparable_block(el) for el in kept] != [comparable_block(el) for el in a_els]:
                return False
        return body_unchanged_except(before, after, {table_idx})

    return Call(
        args={"name": nested},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


_FORMULA_REF_RE = re.compile(r"<([A-Za-z]+)(\d+)>")


def _cell_name(row: int, col: int) -> str:
    if col < 26:
        letter = chr(ord("A") + col)
    else:
        letter = chr(ord("a") + col - 26)
    return f"{letter}{row + 1}"


def shifted_formula(formula: str, axis: str, action: str, index: int) -> str | None:
    """Rewrite ``<cell>`` refs after a band insert or delete. ``None`` means the formula cell itself was deleted."""

    def repl(match: re.Match[str]) -> str:
        coords = cell_row_col(match.group(1) + match.group(2))
        if coords is None:
            return match.group(0)
        row, col = coords
        if axis == "row":
            if action == "insert" and row >= index:
                row += 1
            elif action == "delete":
                if row == index:
                    return "<?>"
                if row > index:
                    row -= 1
        else:
            if action == "insert" and col >= index:
                col += 1
            elif action == "delete":
                if col == index:
                    return "<?>"
                if col > index:
                    col -= 1
        return f"<{_cell_name(row, col)}>"

    return _FORMULA_REF_RE.sub(repl, formula)


def _formula_followed(before_tbl: dict[str, Any], after_tbl: dict[str, Any], axis: str, action: str, index: int) -> bool:
    before_formulas = [(cname, str(props["formula"])) for cname, props, _els in before_tbl["cells"] if props.get("formula")]
    if not before_formulas:
        return True
    after_by_name = {cname: str(props.get("formula") or "") for cname, props, _els in after_tbl["cells"]}
    for cname, formula in before_formulas:
        coords = cell_row_col(cname)
        if coords is None:
            return False
        row, col = coords
        band = row if axis == "row" else col
        if action == "delete" and band == index:
            return not any(props.get("formula") for _n, props, _e in after_tbl["cells"])
        if action == "insert" and band >= index:
            if axis == "row":
                row += 1
            else:
                col += 1
        elif action == "delete" and band > index:
            if axis == "row":
                row -= 1
            else:
                col -= 1
        expected = shifted_formula(formula, axis, action, index)
        if expected is None or after_by_name.get(_cell_name(row, col)) != expected:
            return False
    return True


def _band_index(kind: str, count: int, *, insert: bool) -> int:
    if kind == "start":
        return 0
    if kind == "end":
        return count if insert else count - 1
    return 1 if count >= 3 else 0


def _make_structure(action: str, axis: str, place: str) -> Any:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        found = _find_table(view, "CalcTable")
        if found is None:
            return None
        table_idx, table = found
        count = table["rows"] if axis == "row" else table["cols"]
        if action == "delete" and count < 3:
            return None
        if action == "insert" and count < 2:
            return None
        index = _band_index(place, count, insert=action == "insert")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            grids = band_grids(before, after, table_idx, axis="row" if axis == "row" else "column")
            if grids is None:
                return False
            b_grid, a_grid = grids
            if action == "insert" and axis == "row":
                if len(a_grid) != len(b_grid) + 1:
                    return False
                ok = all(is_empty_cell(cell[1]) for cell in a_grid[index]) and a_grid[:index] + a_grid[index + 1 :] == b_grid
            elif action == "delete" and axis == "row":
                ok = a_grid == b_grid[:index] + b_grid[index + 1 :]
            elif action == "insert" and axis == "column":
                if len(a_grid) != len(b_grid):
                    return False
                ok = True
                for b_row, a_row in zip(b_grid, a_grid):
                    if len(a_row) != len(b_row) + 1:
                        return False
                    if not is_empty_cell(a_row[index][1]) or a_row[:index] + a_row[index + 1 :] != b_row:
                        ok = False
            else:
                if len(a_grid) != len(b_grid):
                    return False
                ok = all(a_row == b_row[:index] + b_row[index + 1 :] for b_row, a_row in zip(b_grid, a_grid))
            if not ok:
                return False
            return _formula_followed(before["body"][table_idx], after["body"][table_idx], axis, action, index)

        return Call(
            args={"action": action, "axis": axis, "name": table["table_name"], "index": index},
            allowed=Allowed(replaced=1),
            landed=landed,
        )

    return make


TABLE_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    Action("insert a table at the caret", "table_insert", "tables", _make_insert_at_caret),
    Action("merge a block of cells", "table_merge_cells", "tables", _make_merge),
    Action("split a cell into rows", "table_split_cell", "tables", _make_split("rows")),
    Action("split a cell into columns", "table_split_cell", "tables", _make_split("columns")),
    Action("set a cell with several paragraphs", "table_set_cell", "tables", _make_set_cell_kind("several")),
    Action("set a number cell", "table_set_cell", "tables", _make_set_cell_kind("number")),
    Action("set a formula cell", "table_set_cell", "tables", _make_set_cell_kind("formula")),
    Action("set a cell that holds a nested table", "table_set_cell", "tables", _make_set_cell_kind("nested")),
    Action("delete a nested table", "table_delete", "tables", _make_delete_nested),
    Action("insert a row at the start", "table_manage_structure", "tables", _make_structure("insert", "row", "start")),
    Action("insert a row in the middle", "table_manage_structure", "tables", _make_structure("insert", "row", "middle")),
    Action("insert a row at the end", "table_manage_structure", "tables", _make_structure("insert", "row", "end")),
    Action("delete a row at the start", "table_manage_structure", "tables", _make_structure("delete", "row", "start")),
    Action("delete a row in the middle", "table_manage_structure", "tables", _make_structure("delete", "row", "middle")),
    Action("delete a row at the end", "table_manage_structure", "tables", _make_structure("delete", "row", "end")),
    Action("insert a column at the start", "table_manage_structure", "tables", _make_structure("insert", "column", "start")),
    Action("insert a column in the middle", "table_manage_structure", "tables", _make_structure("insert", "column", "middle")),
    Action("insert a column at the end", "table_manage_structure", "tables", _make_structure("insert", "column", "end")),
    Action("delete a column at the start", "table_manage_structure", "tables", _make_structure("delete", "column", "start")),
    Action("delete a column in the middle", "table_manage_structure", "tables", _make_structure("delete", "column", "middle")),
    Action("delete a column at the end", "table_manage_structure", "tables", _make_structure("delete", "column", "end")),
]
