# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Remaining Writer table edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Sequence
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_types import Allowed, WriterSnap

LEFT_OUT: dict[str, str] = {}


def _token(rng: random.Random, stem: str) -> str:
    return f"{stem}{rng.randrange(1000, 9999)}"


def _cell_text(els: Sequence[dict[str, Any]]) -> str:
    return "\n".join(el["text"] for el in els if "cells" not in el)


def _find_table(view: WriterSnap, name: str) -> tuple[int, dict[str, Any]] | None:
    # Named cycle: writer_actions appends TABLE_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import _body_tables

    for idx, block in _body_tables(view):
        if block["table_name"] == name:
            return idx, block
    return None


def _cell_pos(table: dict[str, Any], cell_name: str) -> int | None:
    for idx, (cname, _props, _els) in enumerate(table["cells"]):
        if cname == cell_name:
            return idx
    return None


def _nested_name(view: WriterSnap) -> tuple[int, str] | None:
    # Named cycle: writer_actions appends TABLE_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import _body_tables

    for idx, block in _body_tables(view):
        for _cname, _props, els in block["cells"]:
            for el in els:
                if "cells" in el and el.get("table_name"):
                    return idx, el["table_name"]
    return None


def _make_insert_at_caret(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    helper = view.get("select_phrase")
    if not callable(helper) or not helper("Closing summary for final approval.", caret=True, after=True):
        return None
    size = rng.choice((1, 2, 3))
    token = _token(rng, "Caret")
    data = [[token if r == 0 and c == 0 else f"R{r}C{c}" for c in range(size)] for r in range(size)]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
            return token in str(after["body"]) and len(after["body"]) >= len(before["body"]) + 1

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
    if table["rows"] < 2 or table["cols"] < 2 or _cell_pos(table, "A1") is None:
        return None

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        after_tbl = after["body"][table_idx]
        return len(after_tbl["cells"]) < len(before["body"][table_idx]["cells"])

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
            if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
                return False
            before_tbl = before["body"][table_idx]
            after_tbl = after["body"][table_idx]
            return len(after_tbl["cell_names"]) > len(before_tbl["cell_names"])

        return Call(
            args={"name": "ScheduleTable", "cell": "B2", "direction": direction, "parts": parts},
            allowed=Allowed(replaced=1),
            landed=landed,
        )

    return make


def _make_set_cell_kind(kind: str) -> Any:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        token = _token(rng, "Set")
        if kind == "several":
            found = _find_table(view, "ScheduleTable")
            cell = "A2"
            text = f"{token} first\n{token} second"
        elif kind == "number":
            found = _find_table(view, "CalcTable")
            cell = "B2"
            text = token
        elif kind == "formula":
            found = _find_table(view, "CalcTable")
            cell = "A2"
            text = token
        else:
            found = _find_table(view, "NestHost")
            cell = "A1"
            text = token
        if found is None:
            return None
        table_idx, table = found
        cell_pos = _cell_pos(table, cell)
        if cell_pos is None:
            return None

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            # Named cycle: writer_actions appends TABLE_ACTIONS after this module loads.
            from tests.edit_checks.writer_actions import _edited_cell_els

            els = _edited_cell_els(before, after, table_idx, cell_pos)
            if els is None:
                return False
            joined = _cell_text(els)
            if kind == "several":
                return token in joined and len([el for el in els if "cells" not in el]) >= 2
            if kind == "nested":
                return token in joined and any("cells" in el for el in els)
            return joined == text or token in joined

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
        return _nested_name(after) is None and table_idx < len(after["body"])

    return Call(
        args={"name": nested},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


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
]
