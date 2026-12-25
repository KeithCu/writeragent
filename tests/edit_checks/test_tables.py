# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer table edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.tables import TABLE_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME


def test_table_actions_are_registered() -> None:
    names = {action.name for action in TABLE_ACTIONS}
    assert "insert a table at the caret" in names
    assert "delete a nested table" in names
    assert "insert a row at the start" in names
    assert names <= set(ACTIONS_BY_NAME)


def test_table_actions_return_none_without_tables() -> None:
    empty = {"body": [], "parts": {}}
    rng = random.Random(0)
    assert ACTIONS_BY_NAME["merge a block of cells"].make(empty, rng) is None
    assert ACTIONS_BY_NAME["delete a nested table"].make(empty, rng) is None


def test_merge_rejects_table_left_with_one_empty_cell() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["merge a block of cells"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    table_idx = next(i for i, b in enumerate(after["body"]) if b.get("table_name") == "ScheduleTable")
    empty = copy.deepcopy(after["body"][table_idx]["cells"][0][2][0])
    empty["text"] = ""
    empty["runs"] = []
    after["body"][table_idx]["cells"] = [("A1", {}, [empty])]
    after["body"][table_idx]["cell_names"] = ("A1",)
    after["body"][table_idx]["rows"] = 1
    after["body"][table_idx]["cols"] = 1
    assert call.landed(before, after) is False


def test_split_rejects_extra_column_and_lost_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["split a cell into rows"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    table_idx = next(i for i, b in enumerate(after["body"]) if b.get("table_name") == "ScheduleTable")
    table = after["body"][table_idx]
    empty = copy.deepcopy(table["cells"][0][2][0])
    empty["text"] = ""
    empty["runs"] = []
    table["cells"] = [(cname, props, [empty]) for cname, props, _els in table["cells"]]
    table["cells"].append(("C1", {}, [empty]))
    table["cols"] = 3
    table["cell_names"] = tuple(c[0] for c in table["cells"])
    assert call.landed(before, after) is False


def test_insert_row_rejects_unmoved_formula_reference() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["insert a row at the start"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    table_idx = next(i for i, b in enumerate(after["body"]) if b.get("table_name") == "CalcTable")
    table = after["body"][table_idx]
    empty = copy.deepcopy(table["cells"][0][2][0])
    empty["text"] = ""
    empty["runs"] = []
    new_cells = [(f"{chr(ord('A') + c)}1", {}, [copy.deepcopy(empty)]) for c in range(3)]
    shifted = []
    for cname, props, els in table["cells"]:
        row = int(cname[1:]) + 1
        shifted.append((f"{cname[0]}{row}", props, els))
    table["cells"] = new_cells + shifted
    table["rows"] = 4
    table["cell_names"] = tuple(c[0] for c in table["cells"])
    table["row_props"] = [dict(table["row_props"][0])] + [dict(p) for p in table["row_props"]]
    # Formula still names B2/C2 after the insert, so the follow check must fail.
    assert call.landed(before, after) is False
