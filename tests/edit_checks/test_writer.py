# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python comparison helpers in :mod:`tests.edit_checks.writer`."""

from __future__ import annotations

import copy
from typing import Any

from tests.edit_checks.writer import EMPTY_ANCHORS, sample_writer_snapshot, writer_differences, writer_save_differences
from tests.edit_checks.writer_types import Allowed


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


def _para(
    text: str,
    *,
    break_type: str = "NONE",
    page_desc: str | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": "Text body",
        "NumberingStyleName": "",
        "NumberingLevel": None,
        "ListLabelString": "",
        "PageDescName": page_desc,
        "PageNumberOffset": None,
        "BreakType": break_type,
        "runs": [("text", (), text)] if text else [],
        "anchored": [],
    }


def _snap(body: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "body": body,
        "first_page_style": "Standard",
        "parts": {
            "header": {"on": {"Standard": False}, "regions": {}, "objects": {}},
            "footer": {"on": {"Standard": False}, "regions": {}, "objects": {}},
            "page": {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 2000}}},
            "notes": [],
            "comments": [],
            "bookmarks": {},
            "sections": [],
            "frames": [],
            "graphics": [],
            "embedded": [],
            "shapes": (),
            "indexes": 0,
            "redlines": 0,
        },
        "anchor_blocks": EMPTY_ANCHORS,
        "region_heights": {},
    }


def test_save_ignores_docx_default_note_tab_stop_rewrite() -> None:
    """A .docx reload can rewrite a footnote DEFAULT tab stop from 20003 to 1251."""
    before = sample_writer_snapshot()
    after = copy.deepcopy(before)
    saved_init = copy.deepcopy(before)
    saved_final = copy.deepcopy(before)
    saved_init["parts"]["notes"][0][2][0]["ParaTabStops"] = ((20003, "DEFAULT", " "),)
    saved_final["parts"]["notes"][0][2][0]["ParaTabStops"] = ((1251, "DEFAULT", " "),)
    assert writer_save_differences([before, after], saved_init, saved_final, ".docx") == []

    saved_final["parts"]["notes"][0][2][0]["text"] = "changed note"
    assert writer_save_differences([before, after], saved_init, saved_final, ".docx") != []


def test_writer_differences_allows_break_transfer_to_added_block() -> None:
    """A newly added block may take BreakType and PageDescName from the block immediately after it."""
    before = _snap([
        _para("Intro."),
        _para("Chapter Two", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Closing."),
    ])
    transferred = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Chapter Two", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, transferred, Allowed(added=1)) == []

    # Dropping the page break instead of transferring it onto the new block still fails.
    dropped_break = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="NONE", page_desc=None),
        _para("Chapter Two", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, dropped_break, Allowed(added=1)) != []

    # Corrupting the following block's text while transferring its break still fails.
    mutated_next = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Chapter Corrupted", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, mutated_next, Allowed(added=1)) != []
