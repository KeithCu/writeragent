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


def test_save_style_length_rounding_tolerated_only_in_saved_copies() -> None:
    """Saved copies allow +/-2 (1/100 mm) on untouched style lengths; open diffs and non-lengths stay strict."""

    def _base_with_styles() -> dict[str, Any]:
        snap = sample_writer_snapshot()
        snap["anchor_blocks"] = EMPTY_ANCHORS
        snap["region_heights"] = {}
        snap["parts"]["styles"]["ParagraphStyles"] = {
            "Normal": {
                "ParaLeftMargin": 100,
                "TopBorder": (0x000000, 0, 5, 0, 0, 5),
                "ParaTabStops": ((1000, "LEFT", " "),),
                "ParaLineSpacing": (3, 400),
                "DropCapFormat": (2, 1, 50),
                "CharColor": 0x112233,
                "CharHeight": 12.0,
            }
        }
        snap["parts"]["styles"]["NumberingStyles"] = {
            "List 1": ({"IndentAt": 720, "FirstLineIndent": -360},)
        }
        snap["parts"]["page"]["styles"]["Standard"] = {
            "LeftMargin": 2000,
            "TopBorder": (0x000000, 0, 5, 0, 0, 5),
            "TextColumns": {"count": 2, "columns": ((5000, 100, 100),), "AutomaticDistance": 200},
        }
        snap["parts"]["header"]["props"]["Standard"] = {"HeaderHeight": 500}
        return snap

    open_0 = _base_with_styles()
    open_1 = copy.deepcopy(open_0)
    open_1["body"][0]["text"] = "Edited Charter"
    open_1["body"][0]["runs"] = [("text", (), "Edited Charter")]

    saved_0 = copy.deepcopy(open_0)
    saved_1 = copy.deepcopy(open_1)
    # Within +/-2 (1/100 mm) on untouched style lengths: passes save check.
    saved_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLeftMargin"] = 101
    saved_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["TopBorder"] = (0x000000, 0, 7, 0, 0, 7)
    saved_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaTabStops"] = ((1002, "LEFT", " "),)
    saved_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLineSpacing"] = (3, 398)
    saved_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["DropCapFormat"] = (2, 1, 52)
    saved_1["parts"]["styles"]["NumberingStyles"]["List 1"] = ({"IndentAt": 722, "FirstLineIndent": -358},)
    saved_1["parts"]["page"]["styles"]["Standard"]["LeftMargin"] = 2002
    saved_1["parts"]["page"]["styles"]["Standard"]["TextColumns"]["columns"] = ((5000, 101, 99),)
    saved_1["parts"]["page"]["styles"]["Standard"]["TextColumns"]["AutomaticDistance"] = 202
    saved_1["parts"]["header"]["props"]["Standard"]["HeaderHeight"] = 498
    assert writer_save_differences([open_0, open_1], saved_0, saved_1) == []

    # Open-document comparison stays strict even for a 1-unit margin change.
    open_rounded = copy.deepcopy(open_0)
    open_rounded["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLeftMargin"] = 101
    assert writer_differences(open_0, open_rounded, None) != []

    # A 3-unit difference on a style length fails saved comparison.
    saved_margin_3 = copy.deepcopy(open_1)
    saved_margin_3["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLeftMargin"] = 103
    assert writer_save_differences([open_0, open_1], saved_0, saved_margin_3) != []

    saved_border_3 = copy.deepcopy(open_1)
    saved_border_3["parts"]["styles"]["ParagraphStyles"]["Normal"]["TopBorder"] = (0x000000, 0, 8, 0, 0, 5)
    assert writer_save_differences([open_0, open_1], saved_0, saved_border_3) != []

    # Non-length properties stay strict even for a 1-unit difference.
    saved_color = copy.deepcopy(open_1)
    saved_color["parts"]["styles"]["ParagraphStyles"]["Normal"]["CharColor"] = 0x112234
    assert writer_save_differences([open_0, open_1], saved_0, saved_color) != []

    saved_border_color = copy.deepcopy(open_1)
    saved_border_color["parts"]["styles"]["ParagraphStyles"]["Normal"]["TopBorder"] = (0x000001, 0, 5, 0, 0, 5)
    assert writer_save_differences([open_0, open_1], saved_0, saved_border_color) != []

    # Proportional line spacing (Mode == 0) is a percentage, not 1/100 mm, so it stays strict.
    saved_prop_ls = copy.deepcopy(open_1)
    saved_0["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLineSpacing"] = (0, 115)
    open_0["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLineSpacing"] = (0, 115)
    open_1["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLineSpacing"] = (0, 115)
    saved_prop_ls["parts"]["styles"]["ParagraphStyles"]["Normal"]["ParaLineSpacing"] = (0, 116)
    assert writer_save_differences([open_0, open_1], saved_0, saved_prop_ls) != []
