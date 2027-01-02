# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python comparison helpers in :mod:`tests.edit_checks.writer`."""

from __future__ import annotations

import copy
import random
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.edit_checks.writer import (
    EMPTY_ANCHORS,
    EMPTY_DOC_OBJECTS,
    _anchored_in_cells,
    _mask_field_results,
    heading_style_differences,
    normalise_raw_snapshot,
    sample_writer_snapshot,
    writer_can_undo,
    writer_differences,
    writer_save_differences,
)
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME
from tests.edit_checks.writer_types import Allowed
from tests.writer.roundtrip import (
    CHART_CLSID,
    SnapshotParts,
    _SnapshotState,
    _VISIBLE_PARA,
    _VISIBLE_TEXT_PARA,
    _collect_runs,
    _table,
    is_range_anchor,
    visible,
    visible_elements,
)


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


def test_save_allows_section_column_balance_flip_only_in_docx() -> None:
    """A .docx copy may turn DontBalanceTextColumns on for a multi-column section; other drifts and other formats fail."""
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
    saved_0["file_problems"] = []
    saved_flipped = copy.deepcopy(open_with_note)
    saved_flipped["parts"]["sections"][1]["DontBalanceTextColumns"] = True
    assert writer_save_differences([open_0, open_with_note], saved_0, saved_flipped) == []

    # Without a .docx copy the same flip still fails.
    odt_0 = copy.deepcopy(open_0)
    assert writer_save_differences([open_0, open_with_note], odt_0, saved_flipped) != []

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


def _docx_pair(open_0: dict[str, Any], open_1: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Saved .docx copies of *open_0* and *open_1*."""
    saved_0, saved_1 = copy.deepcopy(open_0), copy.deepcopy(open_1)
    saved_0["file_problems"] = []
    return saved_0, saved_1


def _with_header_props(snap: dict[str, Any]) -> dict[str, Any]:
    for name in ("header", "footer"):
        snap["parts"][name]["props"] = {}
    snap["region_heights"] = {}
    return snap


def test_save_allows_docx_text_column_width_rounding_only() -> None:
    open_0 = _with_header_props(_snap([_para("Intro.")]))
    columns = ((32767, 0, 250), (32768, 250, 0))
    open_0["parts"]["sections"] = [{"TextColumns": {"count": 2, "columns": columns}}]
    open_1 = copy.deepcopy(open_0)
    open_1["body"][0] = _para("Intro edited.")

    def saved_with(width: int) -> list[str]:
        saved_0, saved_1 = _docx_pair(open_0, open_1)
        saved_1["parts"]["sections"][0]["TextColumns"]["columns"] = ((width, 0, 250), columns[1])
        return writer_save_differences([open_0, open_1], saved_0, saved_1)

    assert saved_with(32765) == []
    assert saved_with(32760) != []


def test_save_ignores_table_names_in_header_frames_of_a_docx() -> None:
    cell = ("A1", {}, [_para("Cell")])
    frame = ("frame", ("AT_PARAGRAPH", {}, [{"table_name": "Table1", "rows": 1, "cols": 1, "cells": [cell]}]))
    open_0 = _with_header_props(_snap([_para("Intro.")]))
    open_0["parts"]["header"]["on"] = {"Standard": True}
    open_0["parts"]["header"]["objects"] = {"Standard/HeaderText": (frame,)}
    open_1 = copy.deepcopy(open_0)
    open_1["body"][0] = _para("Intro edited.")
    saved_0, saved_1 = _docx_pair(open_0, open_1)
    renamed = saved_1["parts"]["header"]["objects"]["Standard/HeaderText"][0][1][2][0]
    renamed["table_name"] = "Table2"
    assert writer_save_differences([open_0, open_1], saved_0, saved_1) == []
    renamed["cells"][0][2][0] = _para("Other cell")
    assert writer_save_differences([open_0, open_1], saved_0, saved_1) != []


def test_save_matches_converted_page_styles_by_content() -> None:
    """A page break before them swaps the numbers of the .docx importer's page styles."""

    def pages(first: str, second: str) -> dict[str, Any]:
        snap = _with_header_props(_snap([_para("One."), _para("Two.", break_type="PAGE_BEFORE", page_desc=first)]))
        # A page style follows itself by default.
        snap["parts"]["page"]["styles"] = {
            first: {"LeftMargin": 1000, "FollowStyle": first},
            second: {"LeftMargin": 3000, "FollowStyle": second},
        }
        return snap

    open_0 = pages("Converted1", "Converted2")
    open_1 = copy.deepcopy(open_0)
    open_1["body"][0] = _para("One edited.")
    saved_0, _unused = _docx_pair(open_0, open_1)
    swapped = pages("Converted2", "Converted1")
    swapped["body"][0] = _para("One edited.")
    assert writer_save_differences([open_0, open_1], saved_0, swapped) == []
    swapped["parts"]["page"]["styles"]["Converted2"]["LeftMargin"] = 1500
    assert writer_save_differences([open_0, open_1], saved_0, swapped) != []


def test_save_ignores_the_tab_behind_a_footnote_number() -> None:
    """Restyling a note leaves the body alone, though the .docx copy loses the tab at the note's start."""

    def noted(note: str) -> dict[str, Any]:
        para = _para("Intro\x00fn\x00")
        para["runs"] = [("text", (), "Intro"), ("Footnote", note)]
        return _with_header_props(_snap([para]))

    open_0, saved_0 = noted("\tNote."), noted("\tNote.")
    saved_0["file_problems"] = []
    assert writer_save_differences([open_0, noted("\tNote.")], saved_0, noted("Note.")) == []
    assert writer_save_differences([open_0, noted("\tNote.")], saved_0, noted("Another note.")) != []


def test_mask_field_results_replaces_only_dynamic_field_text() -> None:
    def para(number: str) -> dict[str, Any]:
        runs = [("text", (), "See page "), ("TextField", ("PageNumber",), number, ()), ("text", (), " for terms.")]
        return {"runs": runs}

    masked = _mask_field_results("page B for", [para("B")])
    assert masked == _mask_field_results("page AA for", [para("AA")])
    assert masked != _mask_field_results("page B far", [para("B")])
    assert _mask_field_results("terms.", [para("B")]) == "terms."


def _chart_entry(width: int, sub: str | None, values: tuple[float, ...] = (1.0,)) -> tuple[Any, ...]:
    chart = {"diagram_type": "bar", "values": values, "titles": {"main": "Sales", "sub": sub}}
    return ("AS_CHARACTER", CHART_CLSID, (width, 9000), {"Width": width, "Height": 9000}, chart)


def test_differences_allow_the_drift_of_a_chart_that_was_read() -> None:
    before = _snap([_para("Intro.")])
    before["parts"]["embedded"] = [_chart_entry(15240, None)]

    def after(entry: tuple[Any, ...]) -> list[str]:
        snap = copy.deepcopy(before)
        snap["parts"]["embedded"] = [entry]
        return writer_differences(before, snap)

    assert after(_chart_entry(15243, "")) == []
    assert after(_chart_entry(15250, "")) != []
    assert after(_chart_entry(15240, "Subtitle")) != []
    assert after(_chart_entry(15240, None, (2.0,))) != []


@pytest.mark.parametrize(
    ("url", "clsid", "can"),
    [
        ("file:///a.docx", CHART_CLSID, False),
        ("file:///a.doc", CHART_CLSID.lower(), False),
        ("file:///a.docx", "other", True),
        ("file:///a.odt", CHART_CLSID, True),
    ],
)
def test_only_a_word_file_with_a_chart_skips_undo(url: str, clsid: str, can: bool) -> None:
    doc = MagicMock()
    doc.getURL.return_value = url
    doc.getEmbeddedObjects.return_value.getElementNames.return_value = ("Object1",)
    doc.getEmbeddedObjects.return_value.getByName.return_value.getPropertyValue.return_value = clsid
    assert writer_can_undo(doc) is can


def test_a_bookmark_without_a_text_is_a_point() -> None:
    anchor = MagicMock()
    anchor.getString.return_value = ""
    anchor.getText.return_value = None
    assert is_range_anchor(anchor) is False
    anchor.getText.return_value = MagicMock()
    anchor.getText.return_value.createTextCursorByRange.return_value.isCollapsed.return_value = False
    assert is_range_anchor(anchor) is True


def test_mask_field_results_takes_the_characters_where_the_mark_starts() -> None:
    def number_marked(number: str) -> str:
        runs = [("text", (), "Big page "), ("Bookmark", "", True, False), ("TextField", ("PageNumber",), number, ())]
        return _mask_field_results(number, [{"runs": runs}])

    assert number_marked("B") == number_marked("C")

    def plain_marked(number: str) -> str:
        runs = [
            ("text", (), "Page "),
            ("TextField", ("PageNumber",), number, ()),
            ("text", (), ", item "),
            ("Annotation", "Ada", "note", False, False),
            ("text", (), "1"),
        ]
        return _mask_field_results("1", [{"runs": runs}])

    assert plain_marked("1") == plain_marked("2") == "1"


def test_cells_leave_out_keeps_page_anchored_objects_and_takes_footnote_contents() -> None:
    doc = MagicMock()
    table = doc.getTextTables.return_value.getByName.return_value
    table.getName.return_value = "T1"
    table.getCellByName.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    inside = _anchored_in_cells(doc, "T1", ["A1"])
    assert inside(None, SnapshotParts()) is False

    in_cell = MagicMock()
    text = in_cell.getText.return_value
    text.getImplementationName.return_value = "SwXCell"
    cursor = text.createTextCursorByRange.return_value
    cursor.getPropertyValue.side_effect = lambda name: MagicMock(
        getName=lambda: "T1", getPropertyValue=lambda _cell_name: "A1"
    )
    in_note = MagicMock()
    in_note.getText.return_value.getImplementationName.return_value = "SwXFootnote"
    in_note.getText.return_value.getAnchor.return_value = in_cell
    assert inside(in_note, SnapshotParts()) is True
    in_note.getText.return_value.getAnchor.return_value = None
    assert inside(in_note, SnapshotParts()) is False


def test_table_snapshot_without_cell_content_keeps_formulas() -> None:
    """Edit checks snapshot without cell content but still follow the references in formulas."""
    table = MagicMock()
    table.getCellNames.return_value = ("A1",)
    cell = table.getCellByName.return_value
    cell.getFormula.return_value = "=<B1>+<C1>"
    cell.createEnumeration.return_value.hasMoreElements.return_value = False
    cell.getPropertyValue.return_value = None  # no borders
    table.getPropertyValue.return_value = None
    table.getRows.return_value.getCount.return_value = 0
    state = _SnapshotState(named_lists=frozenset(), include_direct=False, cell_content=False)
    # The property readers need real PyUNO types, and no property matters here.
    with patch("tests.writer.roundtrip._get", return_value=None):
        assert _table(table, state)["cells"][0][2]["formula"] == "=<B1>+<C1>"


def test_docx_save_compares_frame_and_shape_texts_together() -> None:
    """In .docx a frame reloads as a shape, so open frame and shape texts are compared with saved shapes."""
    before = sample_writer_snapshot()
    before["parts"] = {
        **before["parts"],
        "frames": (("F1", {}, ({"text": "Frame line one"}, {"text": "Frame line two"})),),
        "shapes": ({"text": "Old shape"},),
    }
    after = copy.deepcopy(before)
    after["parts"] = {**after["parts"], "shapes": ({"text": "New shape"},)}
    saved_init = copy.deepcopy(before)
    saved_init["parts"] = {
        **saved_init["parts"],
        "frames": (),
        "shapes": ({"text": "Old shape"}, {"text": "Frame line one\nFrame line two"}),
    }
    saved_ok = copy.deepcopy(saved_init)
    saved_ok["parts"] = {
        **saved_ok["parts"],
        "shapes": ({"text": "Frame line one\nFrame line two"}, {"text": "New shape"}),
    }
    assert writer_save_differences([before, after], saved_init, saved_ok, ".docx") == []

    saved_frame_lost = copy.deepcopy(saved_ok)
    saved_frame_lost["parts"] = {**saved_frame_lost["parts"], "shapes": ({"text": "New shape"},)}
    assert writer_save_differences([before, after], saved_init, saved_frame_lost, ".docx") != []

    saved_wrong_shape = copy.deepcopy(saved_ok)
    saved_wrong_shape["parts"] = {
        **saved_wrong_shape["parts"],
        "shapes": ({"text": "Frame line one\nFrame line two"}, {"text": "Wrong shape"}),
    }
    assert writer_save_differences([before, after], saved_init, saved_wrong_shape, ".docx") != []


def _page_snap(*, height: int, numbering: int = 4) -> dict[str, Any]:
    snap = _snap([_para("Page body.")])
    snap["parts"]["page"]["styles"]["Standard"] = {
        "LeftMargin": 2000,
        "Height": height,
        "NumberingType": numbering,
        "TextColumns": {"count": 1, "columns": ((5000, 100, 100),), "AutomaticDistance": 200},
    }
    return snap


def test_save_reports_wrong_page_height_when_open_and_file_both_change() -> None:
    """A save that changes page height to a different value than the open document is reported."""
    before = _page_snap(height=29700)
    after = _page_snap(height=25940)
    saved_ok = _page_snap(height=25940)
    saved_wrong = _page_snap(height=26440)
    saved_rounded = _page_snap(height=25941)

    assert writer_save_differences([before, after], before, saved_ok) == []
    assert writer_save_differences([before, after], before, saved_ok, ".docx") == []
    lost = writer_save_differences([before, after], before, before)
    assert any("Height" in diff for diff in lost)
    odt_wrong = writer_save_differences([before, after], before, saved_wrong)
    assert any("Height" in diff for diff in odt_wrong)
    docx_wrong = writer_save_differences([before, after], before, saved_wrong, ".docx")
    assert any("Height" in diff for diff in docx_wrong)
    assert writer_save_differences([before, after], before, saved_rounded) == []
    assert writer_save_differences([before, after], before, saved_rounded, ".docx") == []


def test_save_allows_docx_letter_page_numbering_readback() -> None:
    """``.docx`` reads letter page numbering back as the ``_N`` forms; ``.odt`` keeps the open values."""
    before = _page_snap(height=29700, numbering=4)
    after_upper = _page_snap(height=29700, numbering=0)
    saved_upper_n = _page_snap(height=29700, numbering=9)
    after_lower = _page_snap(height=29700, numbering=1)
    saved_lower_n = _page_snap(height=29700, numbering=10)
    saved_arabic = _page_snap(height=29700, numbering=4)

    assert writer_save_differences([before, after_upper], before, after_upper) == []
    assert writer_save_differences([before, after_upper], before, saved_upper_n, ".docx") == []
    assert writer_save_differences([before, after_lower], before, saved_lower_n, ".docx") == []
    assert writer_save_differences([before, after_upper], before, saved_upper_n) != []
    assert writer_save_differences([before, after_upper], before, saved_arabic, ".docx") != []


def _page_styles_snap(
    styles: dict[str, dict[str, Any]],
    *,
    first: str = "Standard",
) -> dict[str, Any]:
    snap = _page_snap(height=29700)
    base = snap["parts"]["page"]["styles"]["Standard"]
    snap["parts"]["page"]["styles"] = {name: {**base, **props} for name, props in styles.items()}
    snap["parts"]["page"]["first"] = (first, None)
    snap["first_page_style"] = first
    return snap


def test_save_docx_page_edit_survives_converted_style_rename() -> None:
    """A ``.docx`` reload may rename an edited page style to ``Converted1``; the new value still counts."""
    wide = {"Height": 21000}
    before = _page_styles_snap({"Standard": {}, "Landscape": wide})
    after = _page_styles_snap({"Standard": {}, "Landscape": {**wide, "LeftMargin": 3000}})
    saved_init = _page_styles_snap({"Standard": {}, "Converted1": wide})
    saved_ok = _page_styles_snap({"Standard": {}, "Converted1": {**wide, "LeftMargin": 3000}})
    assert writer_save_differences([before, after], saved_init, saved_ok, ".docx") == []


def test_save_docx_page_edit_reports_wrong_value_after_rename() -> None:
    """A renamed saved page style that holds the wrong new value is still reported."""
    wide = {"Height": 21000}
    before = _page_styles_snap({"Standard": {}, "Landscape": wide})
    after = _page_styles_snap({"Standard": {}, "Landscape": {**wide, "LeftMargin": 3000}})
    saved_init = _page_styles_snap({"Standard": {}, "Converted1": wide})
    saved_wrong = _page_styles_snap({"Standard": {}, "Converted1": {**wide, "LeftMargin": 2500}})
    diffs = writer_save_differences([before, after], saved_init, saved_wrong, ".docx")
    assert any("LeftMargin" in diff for diff in diffs)


def test_save_docx_page_edit_survives_first_page_role_swap() -> None:
    """``.docx`` always names the first section ``Standard``, so an edit on ``First Page`` lands there."""
    before = _page_styles_snap(
        {"First Page": {"LeftMargin": 1000}, "Standard": {"LeftMargin": 2000}},
        first="First Page",
    )
    after = _page_styles_snap(
        {"First Page": {"LeftMargin": 0}, "Standard": {"LeftMargin": 2000}},
        first="First Page",
    )
    saved_init = _page_styles_snap({"Standard": {"LeftMargin": 1000}, "Converted1": {"LeftMargin": 2000}})
    saved_ok = _page_styles_snap({"Standard": {"LeftMargin": 0}, "Converted1": {"LeftMargin": 2000}})
    assert writer_save_differences([before, after], saved_init, saved_ok, ".docx") == []


def test_save_docx_page_edit_survives_when_two_saved_styles_change() -> None:
    """One open page style used by two sections can come back as ``Standard`` and ``Converted1``."""
    before = _page_styles_snap({"Standard": {"LeftMargin": 2000}})
    after = _page_styles_snap({"Standard": {"LeftMargin": 3000}})
    saved_init = _page_styles_snap({"Standard": {"LeftMargin": 2000}, "Converted1": {"LeftMargin": 2000}})
    saved_ok = _page_styles_snap({"Standard": {"LeftMargin": 3000}, "Converted1": {"LeftMargin": 3000}})
    assert writer_save_differences([before, after], saved_init, saved_ok, ".docx") == []


def _fake_enum(items: list[Any]) -> Any:
    it = iter(items)
    nxt: dict[str, Any] = {"ready": True, "val": None}

    def _has_more() -> bool:
        if not nxt["ready"]:
            return nxt["val"] is not None
        nxt["ready"] = False
        nxt["val"] = next(it, None)
        return nxt["val"] is not None

    def _next() -> Any:
        assert _has_more()
        val = nxt["val"]
        nxt["ready"] = True
        nxt["val"] = None
        return val

    enum = MagicMock()
    enum.hasMoreElements.side_effect = _has_more
    enum.nextElement.side_effect = _next
    return enum


def test_collect_runs_descends_into_all_nested_containers() -> None:
    def _text_portion(text: str) -> Any:
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else None
        p.getString.return_value = text
        p.getPropertyValues.side_effect = lambda names: [None] * len(names)
        return p

    def _container_portion(kind: str, inner_text: str) -> Any:
        container = MagicMock()
        container.createEnumeration.side_effect = lambda: _fake_enum([_text_portion(inner_text)])
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: kind if name == "TextPortionType" else container
        return p

    meta_field = MagicMock()
    meta_field.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.textfield.MetadataField"
    meta_field.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.MetadataField"]
    # SwXMetaField::getPresentation(false) returns prefix + content + suffix.
    meta_field.getPresentation.return_value = "meta-field"
    meta_field.getPropertyValue.side_effect = lambda _name: None
    meta_field.createEnumeration.side_effect = lambda: _fake_enum([_text_portion("meta-field")])
    meta_field_portion = MagicMock()
    meta_field_portion.getPropertyValue.side_effect = lambda name: "TextField" if name == "TextPortionType" else meta_field

    state = _SnapshotState(named_lists=frozenset(), include_direct=False, cell_content=False)
    with patch("tests.writer.roundtrip._plain", side_effect=lambda v: v):
        runs = _collect_runs(
            _fake_enum([
                _container_portion("ContentControl", "cc"),
                _container_portion("InContentMetadata", "meta"),
                meta_field_portion,
                _text_portion("after"),
            ]),
            state,
        )
    texts = [run[2] for run in runs if run[0] == "text"]
    assert texts == ["cc", "meta", "meta-field", "after"]
    assert not any(run[0] == "TextField" for run in runs)
    assert ("ContentControl", "", True, None) in runs
    assert ("ContentControl", "", False, None) in runs
    assert ("InContentMetadata", "", True, None) in runs
    assert ("InContentMetadata", "", False, None) in runs
    assert ("MetadataField", "", True, None) in runs
    assert ("MetadataField", "", False, None) in runs

    para = {
        **{name: 0 for name in (*_VISIBLE_PARA, *_VISIBLE_TEXT_PARA)},
        "text": "ccmeta",
        "ListLabelString": "",
        "runs": runs,
        "anchored": [],
    }
    with patch("tests.writer.roundtrip._visible_look", return_value=()):
        vis_runs = visible_elements([para])[0]["runs"]
    assert all(run[0] not in ("ContentControl", "InContentMetadata", "MetadataField") for run in vis_runs)
