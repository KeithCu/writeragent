# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer snapshot save comparison."""

from __future__ import annotations

import copy
from typing import Any

from tests.edit_checks.writer import sample_writer_snapshot, writer_save_differences


def _set_cell_text(snap: dict[str, Any], table_name: str, cell_name: str, text: str) -> None:
    table = next(block for block in snap["body"] if block.get("table_name") == table_name)
    for idx, (cname, props, els) in enumerate(table["cells"]):
        if cname != cell_name:
            continue
        para = copy.deepcopy(els[0])
        para["text"] = text
        para["runs"] = [("text", (), text)]
        table["cells"][idx] = (cname, props, [para])
        return
    raise AssertionError(f"{table_name}.{cell_name} missing")


def test_save_ignores_stale_formula_shown_value_when_a_neighbour_cell_changes() -> None:
    """A formula cell can keep its old shown value until reload; the save delta must still match."""
    before = sample_writer_snapshot()
    after = copy.deepcopy(before)
    _set_cell_text(after, "CalcTable", "B2", "Set431")
    saved_after = copy.deepcopy(after)
    _set_cell_text(saved_after, "CalcTable", "A2", "10")
    assert writer_save_differences([before, after], before, saved_after) == []

    saved_lost_edit = copy.deepcopy(before)
    _set_cell_text(saved_lost_edit, "CalcTable", "A2", "10")
    assert writer_save_differences([before, after], before, saved_lost_edit) != []
