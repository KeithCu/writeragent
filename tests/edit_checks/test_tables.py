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


def test_formula_cell_rejects_shown_text_that_keeps_the_formula() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["set a formula cell"].make(before, random.Random(7))
    assert call is not None
    after = copy.deepcopy(before)
    table = next(block for block in after["body"] if block.get("table_name") == "CalcTable")
    for idx, (cname, props, els) in enumerate(table["cells"]):
        if cname != "A2":
            continue
        para = copy.deepcopy(els[0])
        para["text"] = call.args["text"]
        para["runs"] = [("text", (), call.args["text"])]
        table["cells"][idx] = (cname, props, [para])
        break
    assert call.landed(before, after) is False


def _caret_table(size: int, data: list[list[str]], *, first_only: bool = False) -> dict:
    cells = []
    names = []
    for r, row in enumerate(data):
        for c, text in enumerate(row):
            cname = f"{chr(ord('A') + c)}{r + 1}"
            names.append(cname)
            shown = text if (not first_only or (r == 0 and c == 0)) else "WRONG"
            cells.append((cname, {}, [{"text": shown, "runs": [("text", (), shown)] if shown else [], "ParaStyleName": "Standard", "NumberingStyleName": "", "NumberingLevel": None, "ListLabelString": "", "PageDescName": None, "PageNumberOffset": None, "BreakType": "NONE", "anchored": []}]))
    return {
        "table_name": "Table1",
        "rows": size,
        "cols": size,
        "cell_names": tuple(names),
        "cells": cells,
    }


def test_caret_table_rejects_wrong_place_and_wrong_cell_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["insert a table at the caret"].make(before, random.Random(7))
    assert call is not None
    size = call.args["rows"]
    data = call.args["data"]
    empty = copy.deepcopy(before["body"][-2])
    empty["text"] = ""
    empty["runs"] = []

    at_start = copy.deepcopy(before)
    at_start["body"].insert(0, _caret_table(size, data))
    at_start["body"].insert(1, empty)
    assert call.landed(before, at_start) is False

    wrong_cells = copy.deepcopy(before)
    idx = next(i for i, b in enumerate(wrong_cells["body"]) if "cells" not in b and b["text"] == "Closing summary for final approval.")
    wrong_cells["body"].insert(idx + 1, _caret_table(size, data, first_only=True))
    wrong_cells["body"].insert(idx + 2, copy.deepcopy(empty))
    assert call.landed(before, wrong_cells) is False
