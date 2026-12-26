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


def _schedule(snap: dict) -> tuple[int, dict]:
    idx = next(i for i, block in enumerate(snap["body"]) if block.get("table_name") == "ScheduleTable")
    return idx, snap["body"][idx]


def _empty_cell_para() -> dict:
    return {
        "text": "",
        "ParaStyleName": "Standard",
        "NumberingStyleName": "",
        "NumberingLevel": None,
        "ListLabelString": "",
        "PageDescName": None,
        "PageNumberOffset": None,
        "BreakType": "NONE",
        "runs": [],
        "anchored": [],
    }


def test_merge_and_split_compare_cells_in_document_order() -> None:
    before = sample_writer_snapshot()
    merge = ACTIONS_BY_NAME["merge a block of cells"].make(before, random.Random(3))
    assert merge is not None
    merged = copy.deepcopy(before)
    _idx, table = _schedule(merged)
    a1 = table["cells"][0]
    b1 = table["cells"][1]
    table["cells"] = [("A1", {}, a1[2] + b1[2]), *table["cells"][2:]]
    table["cell_names"] = tuple(name for name, _p, _e in table["cells"])
    table["cols"] = 1
    assert merge.landed(before, merged) is True
    empty_b1 = sample_writer_snapshot()
    _idx, empty_tbl = _schedule(empty_b1)
    empty_tbl["cells"][1] = ("B1", {}, [_empty_cell_para()])
    empty_merge = ACTIONS_BY_NAME["merge a block of cells"].make(empty_b1, random.Random(3))
    assert empty_merge is not None
    empty_after = copy.deepcopy(empty_b1)
    _idx, empty_after_tbl = _schedule(empty_after)
    empty_after_tbl["cells"] = [empty_after_tbl["cells"][0], *empty_after_tbl["cells"][2:]]
    empty_after_tbl["cell_names"] = tuple(name for name, _p, _e in empty_after_tbl["cells"])
    empty_after_tbl["cols"] = 1
    assert empty_merge.landed(empty_b1, empty_after) is True
    appended = copy.deepcopy(empty_after)
    _idx, appended_tbl = _schedule(appended)
    appended_tbl["cells"][0] = ("A1", {}, appended_tbl["cells"][0][2] + [_empty_cell_para()])
    assert empty_merge.landed(empty_b1, appended) is False
    swapped = copy.deepcopy(merged)
    _idx, swapped_tbl = _schedule(swapped)
    swapped_tbl["cells"][1], swapped_tbl["cells"][2] = swapped_tbl["cells"][2], swapped_tbl["cells"][1]
    assert merge.landed(before, swapped) is False

    three = sample_writer_snapshot()
    _idx, three_tbl = _schedule(three)
    extra = copy.deepcopy(three_tbl["cells"][1])
    three_tbl["cells"] = [
        three_tbl["cells"][0],
        three_tbl["cells"][1],
        ("C1", {}, extra[2]),
        three_tbl["cells"][2],
        three_tbl["cells"][3],
        ("C2", {}, extra[2]),
    ]
    three_tbl["cols"] = 3
    three_tbl["cell_names"] = tuple(name for name, _p, _e in three_tbl["cells"])
    three_merge = ACTIONS_BY_NAME["merge a block of cells"].make(three, random.Random(3))
    assert three_merge is not None
    three_after = copy.deepcopy(three)
    _idx, after_tbl = _schedule(three_after)
    after_tbl["cells"] = [
        ("A1", {}, after_tbl["cells"][0][2] + after_tbl["cells"][1][2]),
        ("B1", {}, after_tbl["cells"][2][2]),
        after_tbl["cells"][3],
        after_tbl["cells"][4],
        ("B2", {}, after_tbl["cells"][5][2]),
    ]
    after_tbl["cols"] = 2
    after_tbl["cell_names"] = tuple(name for name, _p, _e in after_tbl["cells"])
    assert three_merge.landed(three, three_after) is True

    rows = ACTIONS_BY_NAME["split a cell into rows"].make(before, random.Random(3))
    cols = ACTIONS_BY_NAME["split a cell into columns"].make(before, random.Random(3))
    assert rows is not None and cols is not None
    parts = rows.args["parts"]
    row_after = copy.deepcopy(before)
    _idx, row_tbl = _schedule(row_after)
    empty = _empty_cell_para()
    for _n in range(parts - 1):
        row_tbl["cells"].append((f"A{3 + _n}", {}, [copy.deepcopy(empty)]))
    row_tbl["rows"] = row_tbl["rows"] + (parts - 1)
    row_tbl["cell_names"] = tuple(name for name, _p, _e in row_tbl["cells"])
    # Row split of B2 inserts empty cells after the last cell of row 2, which is B2 on this table.
    assert rows.landed(before, row_after) is True
    assert cols.landed(before, row_after) is False

    col_after = copy.deepcopy(before)
    _idx, col_tbl = _schedule(col_after)
    b2 = next(i for i, (name, _p, _e) in enumerate(col_tbl["cells"]) if name == "B2")
    extra = cols.args["parts"] - 1
    for offset in range(extra):
        col_tbl["cells"].insert(b2 + 1 + offset, (f"C{offset}", {}, [_empty_cell_para()]))
    col_tbl["cols"] = col_tbl["cols"] + extra
    col_tbl["cell_names"] = tuple(name for name, _p, _e in col_tbl["cells"])
    assert cols.landed(before, col_after) is True
    assert rows.landed(before, col_after) is False

    three = sample_writer_snapshot()
    _idx, three_tbl = _schedule(three)
    extra_cell = copy.deepcopy(three_tbl["cells"][1])
    three_tbl["cells"] = [
        three_tbl["cells"][0],
        three_tbl["cells"][1],
        ("C1", {}, extra_cell[2]),
        three_tbl["cells"][2],
        three_tbl["cells"][3],
        ("C2", {}, extra_cell[2]),
    ]
    three_tbl["cols"] = 3
    three_tbl["cell_names"] = tuple(name for name, _p, _e in three_tbl["cells"])
    three_rows = ACTIONS_BY_NAME["split a cell into rows"].make(three, random.Random(3))
    assert three_rows is not None
    three_after = copy.deepcopy(three)
    _idx, three_after_tbl = _schedule(three_after)
    for _n in range(three_rows.args["parts"] - 1):
        three_after_tbl["cells"].append((f"A{3 + _n}", {}, [_empty_cell_para()]))
    three_after_tbl["rows"] = three_after_tbl["rows"] + (three_rows.args["parts"] - 1)
    three_after_tbl["cell_names"] = tuple(name for name, _p, _e in three_after_tbl["cells"])
    assert three_rows.landed(three, three_after) is True
    after_b2 = copy.deepcopy(three)
    _idx, after_b2_tbl = _schedule(after_b2)
    b2_pos = next(i for i, (name, _p, _e) in enumerate(after_b2_tbl["cells"]) if name == "B2")
    for offset in range(three_rows.args["parts"] - 1):
        after_b2_tbl["cells"].insert(b2_pos + 1 + offset, (f"X{offset}", {}, [_empty_cell_para()]))
    after_b2_tbl["rows"] = after_b2_tbl["rows"] + (three_rows.args["parts"] - 1)
    after_b2_tbl["cell_names"] = tuple(name for name, _p, _e in after_b2_tbl["cells"])
    assert three_rows.landed(three, after_b2) is False
    wrong_cell = copy.deepcopy(before)
    _idx, wrong_tbl = _schedule(wrong_cell)
    a2 = next(i for i, (name, _p, _e) in enumerate(wrong_tbl["cells"]) if name == "A2")
    for offset in range(cols.args["parts"] - 1):
        wrong_tbl["cells"].insert(a2 + 1 + offset, (f"X{offset}", {}, [_empty_cell_para()]))
    wrong_tbl["cols"] = wrong_tbl["cols"] + (cols.args["parts"] - 1)
    wrong_tbl["cell_names"] = tuple(name for name, _p, _e in wrong_tbl["cells"])
    assert cols.landed(before, wrong_cell) is False


def test_nested_cell_edit_keeps_the_nested_table() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["set a cell that holds a nested table"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    host = next(block for block in after["body"] if block.get("table_name") == "NestHost")
    nested = host["cells"][0][2][0]
    host["cells"][0] = (
        "A1",
        {},
        [
            {
                "text": call.args["text"],
                "ParaStyleName": "Standard",
                "NumberingStyleName": "",
                "NumberingLevel": None,
                "ListLabelString": "",
                "PageDescName": None,
                "PageNumberOffset": None,
                "BreakType": "NONE",
                "runs": [("text", (), call.args["text"])],
                "anchored": [],
            },
            nested,
        ],
    )
    assert call.landed(before, after) is True
    emptied = copy.deepcopy(after)
    nest = next(block for block in emptied["body"] if block.get("table_name") == "NestHost")["cells"][0][2][1]
    nest["cells"][0][2][0]["text"] = ""
    nest["cells"][0][2][0]["runs"] = []
    assert call.landed(before, emptied) is False


def test_insert_row_keeps_formula_look_and_allows_new_result() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["insert a row at the start"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    table = next(block for block in after["body"] if block.get("table_name") == "CalcTable")
    empty = _empty_cell_para()
    new_cells = [(f"{chr(ord('A') + c)}1", {}, [copy.deepcopy(empty)]) for c in range(3)]
    shifted = []
    for cname, props, els in table["cells"]:
        row = int(cname[1:]) + 1
        new_props = dict(props)
        if new_props.get("formula"):
            new_props["formula"] = "=<B3>+<C3>"
            els = copy.deepcopy(els)
            els[0]["text"] = "11"
            els[0]["runs"] = [("text", (), "11")]
        shifted.append((f"{cname[0]}{row}", new_props, els))
    table["cells"] = new_cells + shifted
    table["rows"] = 4
    table["cell_names"] = tuple(c[0] for c in table["cells"])
    table["row_props"] = [dict(table["row_props"][0])] + [dict(p) for p in table["row_props"]]
    assert call.landed(before, after) is True
    recoloured = copy.deepcopy(after)
    formula = next(block for block in recoloured["body"] if block.get("table_name") == "CalcTable")
    for idx, (cname, props, els) in enumerate(formula["cells"]):
        if props.get("formula"):
            els = copy.deepcopy(els)
            els[0]["runs"] = [("text", (("CharColor", 0xC00000),), els[0]["text"])]
            formula["cells"][idx] = (cname, props, els)
            break
    assert call.landed(before, recoloured) is False
