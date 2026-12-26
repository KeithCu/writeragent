# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python comparison helpers in :mod:`tests.edit_checks.writer`."""

from __future__ import annotations

import copy
import random
from typing import Any

from tests.edit_checks.writer import (
    EMPTY_ANCHORS,
    EMPTY_DOC_OBJECTS,
    heading_style_differences,
    normalise_raw_snapshot,
    sample_writer_snapshot,
    writer_differences,
    writer_save_differences,
)
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME
from tests.edit_checks.writer_types import Allowed
from tests.writer.roundtrip import visible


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


def test_save_reports_lost_formula_cell_look() -> None:
    """Save comparison still sees a formula cell that lost colour or bold in the saved copy."""
    before = sample_writer_snapshot()
    table = next(block for block in before["body"] if block.get("table_name") == "CalcTable")
    for idx, (cname, props, els) in enumerate(table["cells"]):
        if cname != "A2":
            continue
        para = copy.deepcopy(els[0])
        para["runs"] = [("text", (("CharColor", 0x1F4E79), ("CharWeight", 150.0)), para["text"])]
        table["cells"][idx] = (cname, props, [para])
        break
    after = copy.deepcopy(before)
    saved_kept = copy.deepcopy(after)
    assert writer_save_differences([before, after], before, saved_kept) == []
    saved_lost = copy.deepcopy(after)
    saved_table = next(block for block in saved_lost["body"] if block.get("table_name") == "CalcTable")
    for idx, (cname, props, els) in enumerate(saved_table["cells"]):
        if cname != "A2":
            continue
        para = copy.deepcopy(els[0])
        para["runs"] = [("text", (), para["text"])]
        saved_table["cells"][idx] = (cname, props, [para])
        break
    assert writer_save_differences([before, after], before, saved_lost) != []


def test_docx_frame_save_reports_changed_shape_text() -> None:
    """A .docx reload stores frame text on shapes; a changed shape text is a frames difference."""
    before = sample_writer_snapshot()
    after = copy.deepcopy(before)
    saved_init = copy.deepcopy(before)
    saved_final = copy.deepcopy(before)
    for snap in (saved_init, saved_final):
        snap["parts"]["frames"] = []
        snap["parts"]["shapes"] = ({"text": "Frame caption sits here."},)
    saved_final["parts"]["shapes"] = ({"text": "changed frame text"},)
    diffs = writer_save_differences([before, after], saved_init, saved_final, ".docx")
    assert diffs
    assert any("frames" in diff for diff in diffs)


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


def test_save_ignores_docx_header_table_rename_but_catches_header_text_change() -> None:
    """Untouched header tables whose .docx reload renumbers table_name pass, while real header text changes fail."""
    hdr_tbl = {
        "table_name": "Table1",
        "rows": 1,
        "cols": 2,
        "cell_names": ("A1", "B1"),
        "row_props": [{}],
        "cells": [("A1", {}, [_para("Left header")]), ("B1", {}, [_para("Right header")])],
    }
    open_0 = _snap([_para("Body one.")])
    open_0["parts"]["header"] = {
        "on": {"Standard": True},
        "props": {"Standard": {}},
        "regions": {"Standard/HeaderText": [hdr_tbl]},
        "objects": {},
    }
    open_0["parts"]["footer"] = {"on": {"Standard": False}, "props": {"Standard": {}}, "regions": {}, "objects": {}}
    open_1 = copy.deepcopy(open_0)
    open_1["body"][0] = _para("Body edited.")

    saved_0 = copy.deepcopy(open_0)
    saved_1 = copy.deepcopy(open_1)
    saved_1["parts"]["header"]["regions"]["Standard/HeaderText"][0]["table_name"] = "Table2"
    assert writer_save_differences([open_0, open_1], saved_0, saved_1) == []

    # Real text change inside that same header table still fails save.
    saved_bad = copy.deepcopy(saved_1)
    saved_bad["parts"]["header"]["regions"]["Standard/HeaderText"][0]["cells"][0][2][0] = _para("Corrupted header")
    assert writer_save_differences([open_0, open_1], saved_0, saved_bad) != []


def test_save_allows_footnote_section_column_balance_flip_only_when_notes_change() -> None:
    """Adding a footnote allows .docx DontBalanceTextColumns False -> True on a multi-column section, catching all other drifts."""
    sec_two_col = {
        "IsVisible": True,
        "SectionLeftMargin": 0,
        "DontBalanceTextColumns": False,
        "TextColumns": {"count": 2, "columns": ((32767, 0, 250), (32768, 250, 0))},
    }
    sec_one_col = {
        "IsVisible": True,
        "SectionLeftMargin": 0,
        "DontBalanceTextColumns": False,
        "TextColumns": {"count": 0, "columns": ()},
    }
    open_0 = _snap([_para("Intro.")])
    open_0["parts"]["header"] = {"on": {"Standard": False}, "props": {"Standard": {}}, "regions": {}, "objects": {}}
    open_0["parts"]["footer"] = {"on": {"Standard": False}, "props": {"Standard": {}}, "regions": {}, "objects": {}}
    open_0["parts"]["sections"] = [copy.deepcopy(sec_one_col), copy.deepcopy(sec_two_col)]

    open_with_note = copy.deepcopy(open_0)
    open_with_note["parts"]["notes"] = [("Footnotes", "", [_para("Added note.")])]
    saved_0 = copy.deepcopy(open_0)
    saved_flipped = copy.deepcopy(open_with_note)
    saved_flipped["parts"]["sections"][1]["DontBalanceTextColumns"] = True
    assert writer_save_differences([open_0, open_with_note], saved_0, saved_flipped) == []

    # Without a footnote change, the same DontBalanceTextColumns flip still fails.
    open_no_note = copy.deepcopy(open_0)
    open_no_note["body"][0] = _para("Intro edited.")
    saved_no_note_flipped = copy.deepcopy(open_no_note)
    saved_no_note_flipped["parts"]["sections"][1]["DontBalanceTextColumns"] = True
    assert writer_save_differences([open_0, open_no_note], saved_0, saved_no_note_flipped) != []

    # Flipping True -> False, changing a 1-column section, or changing another section property still fails.
    saved_other_prop = copy.deepcopy(saved_flipped)
    saved_other_prop["parts"]["sections"][1]["SectionLeftMargin"] = 300
    assert writer_save_differences([open_0, open_with_note], saved_0, saved_other_prop) != []

    saved_one_col = copy.deepcopy(open_with_note)
    saved_one_col["parts"]["sections"][0]["DontBalanceTextColumns"] = True
    assert writer_save_differences([open_0, open_with_note], saved_0, saved_one_col) != []


def test_heading_style_differences_catches_font_size_and_numbering_changes() -> None:
    """heading_style_differences passes when Heading 1..6 match and flags font, size, or NumberingStyleName drift."""
    fresh = {
        "Heading 1": {"CharFontName": "Liberation Sans", "CharHeight": 18.0, "NumberingStyleName": "Outline"},
        "Heading 2": {"CharFontName": "Liberation Sans", "CharHeight": 16.0, "NumberingStyleName": "Outline"},
    }
    assert heading_style_differences(fresh, copy.deepcopy(fresh)) == []

    changed = copy.deepcopy(fresh)
    changed["Heading 2"] = {"CharFontName": "Liberation Serif", "CharHeight": 18.0, "NumberingStyleName": ""}
    diffs = heading_style_differences(fresh, changed)
    assert any("Heading 2.CharFontName" in d for d in diffs)
    assert any("Heading 2.CharHeight" in d for d in diffs)
    assert any("Heading 2.NumberingStyleName" in d for d in diffs)


def _raw_paragraph(text: str, runs: list[tuple[Any, ...]]) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": "Standard",
        "NumberingStyleName": "",
        "NumberingLevel": None,
        "ListLabelString": "",
        "ParaLineSpacing": (0, 100),
        "ParaTopMargin": 0,
        "ParaBottomMargin": 0,
        "ParaBackColor": -1,
        "ParaAdjust": 0,
        "ParaLeftMargin": 0,
        "ParaRightMargin": 0,
        "ParaFirstLineIndent": 0,
        "ParaTabStops": (),
        "WritingMode": 4,
        "PageDescName": "",
        "BreakType": "NONE",
        "PageNumberOffset": 0,
        "runs": runs,
        "anchored": [],
    }


def _normalised(body: list[dict[str, Any]]) -> dict[str, Any]:
    raw = {
        "body": body,
        "notes": [],
        "note_settings": {},
        "bookmarks": {},
        "sections": {},
        "frames": [],
        "graphics": [],
        "embedded": [],
        "shapes": (),
        "indexes": (),
        "fields": [],
        "comments": [],
        "first_page_style": "Standard",
        "page_styles": {},
        "page_regions": {},
        "styles": {"PageStyles": {}},
        "document": {},
        "redlines": 0,
    }
    return normalise_raw_snapshot(raw, visible(raw), EMPTY_DOC_OBJECTS)


def test_add_paragraph_start_and_end_judge_empty_boundary_paragraphs_like_apply_content() -> None:
    """A bookmark is content at the end only; a content control at both ends; an at-character object at the end only."""
    bookmark = ("Bookmark", "", True, True)
    control = ("ContentControl", "", None, None)
    floating = ("object", "graphic", "Image1", "AT_CHARACTER", 1000, 1000, "")
    inline = ("object", "graphic", "Image2", "AS_CHARACTER", 1000, 1000, "")

    # (boundary paragraph) -> blocks added at the start, at the end; 0 means the paragraph is reused.
    for text, runs, added_at_start, added_at_end in (
        ("", [], 0, 0),
        ("", [("Redline", "", True, False)], 0, 0),
        ("", [bookmark], 0, 1),
        ("", [control], 1, 1),
        ("", [floating], 0, 1),
        ("", [inline], 1, 1),
        ("\t\t", [], 1, 1),
    ):
        boundary = _raw_paragraph(text, runs)
        middle = _raw_paragraph("Middle.", [])
        snap = _normalised([boundary, middle, copy.deepcopy(boundary)])
        for name, added in (("add a paragraph at the start", added_at_start), ("add a paragraph at the end", added_at_end)):
            call = ACTIONS_BY_NAME[name].make(snap, random.Random(0))
            assert call is not None
            assert call.allowed == (Allowed(added=1) if added else Allowed(replaced=1)), (runs, name)
