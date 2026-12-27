# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python target picking and landed predicates in :mod:`tests.edit_checks.writer_actions`."""

from __future__ import annotations

import copy
import random
import re
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from tests.edit_checks.writer import EMPTY_ANCHORS, sample_writer_snapshot_for, writer_differences
from tests.edit_checks.writer_catalog import (
    ACTIONS,
    ACTIONS_BY_NAME,
    AREAS,
)
from tests.edit_checks.writer_types import Allowed
from tests.edit_checks.writer_helpers import unique_word_candidates
from tests.writer.roundtrip import ACCENT1_RGB, THEME_ACCENT1


def _para(
    text: str,
    *,
    style: str = "Text body",
    list_label: str = "",
    numbering_style: str = "",
    runs: list[tuple[Any, ...]] | None = None,
    break_type: str = "NONE",
    anchored: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": style,
        "NumberingStyleName": numbering_style,
        "NumberingLevel": 0 if (list_label or numbering_style) else None,
        "ListLabelString": list_label,
        "PageDescName": None,
        "PageNumberOffset": None,
        "BreakType": break_type,
        "runs": ([("text", (), text)] if text else []) if runs is None else runs,
        "anchored": [] if anchored is None else anchored,
    }


def _table(
    name: str,
    rows: int,
    cols: int,
    cells: Sequence[tuple[str, list[dict[str, Any]]]],
    *,
    cell_props: Mapping[str, dict[str, Any]] | None = None,
    row_props: Sequence[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    props_by_name = cell_props or {}
    default_row = {"Height": 0, "IsAutoHeight": True, "SizeType": 0, "BackColor": -1, "BackTransparent": True, "IsSplitAllowed": True}
    return {
        "table_name": name,
        "rows": rows,
        "cols": cols,
        "cell_names": tuple(cname for cname, _els in cells),
        "row_props": [dict(default_row) for _r in range(rows)] if row_props is None else [dict(p) for p in row_props],
        "cells": [(cname, dict(props_by_name.get(cname, {})), els) for cname, els in cells],
        **extra,
    }


def _snap(body: list[dict[str, Any]], **part_overrides: Any) -> dict[str, Any]:
    parts: dict[str, Any] = {
        "header": {"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_para("Header Text")]}, "objects": {}},
        "footer": {"on": {"Standard": True}, "regions": {"Standard/FooterText": [_para("Footer Notice")]}, "objects": {}},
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
        "styles": {
            "ParagraphStyles": {},
            "CharacterStyles": {},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {},
        },
        "redlines": 0,
    }
    parts.update(part_overrides)

    def _empty(block: dict[str, Any]) -> bool:
        return "cells" not in block and block["text"] == "" and not block["runs"]

    return {
        "body": body,
        "body_sections": (None,) * len(body),
        "body_starts_empty": bool(body) and _empty(body[0]),
        "body_ends_empty": bool(body) and _empty(body[-1]),
        "header_table_kinds": {},
        "first_page_style": "Standard",
        "parts": parts,
        "own_color_chars": dict,
        "before_without_cells": lambda _table_name, _cell_names: None,
        "before_without_header_bookmarks": lambda _style: None,
    }


def test_no_action_accepts_an_unchanged_document() -> None:
    for seed in range(20):
        for action in ACTIONS:
            before = sample_writer_snapshot_for(action.name)
            call = action.make(before, random.Random(seed))
            if call is None or call.expect_refused:
                continue
            assert call.landed(before, before) is False, f"{action.name} seed {seed}"


def test_actions_registry_names_and_areas_are_unique() -> None:
    names = [act.name for act in ACTIONS]
    assert len(names) == len(set(names))
    assert len(ACTIONS_BY_NAME) == len(ACTIONS)
    assert set(AREAS) == {"text", "tables", "look", "header_footer", "notes", "styles", "pages", "sections", "comments"}


def test_targetless_actions_return_none() -> None:
    empty_doc = _snap(
        [],
        footer={"on": {"Standard": False}, "regions": {}, "objects": {}},
    )
    rng = random.Random(0)
    for name in (
        "replace a word",
        "rewrite one paragraph",
        "replace all matches",
        "delete a paragraph",
        "add a paragraph before",
        "add a paragraph after",
        "add a paragraph at the start",
        "add a paragraph at the end",
        "add a heading with text",
        "add a list",
        "add a table",
        "set a cell",
        "insert a row",
        "delete a row",
        "insert a column",
        "delete a column",
        "insert a table in a cell",
        "delete the table",
        "apply a paragraph style",
        "format a word directly",
        "format a themed word directly",
        "update a themed style color",
        "change one word in the footer",
        "add a footnote",
        "add a comment",
        "insert a page break",
    ):
        assert ACTIONS_BY_NAME[name].make(empty_doc, rng) is None, f"{name} should return None on empty doc"

    # A 1x1 table cannot delete a row or a column.
    one_by_one = _snap([_table("T1", 1, 1, [("A1", [_para("Only")])])])
    assert ACTIONS_BY_NAME["delete a row"].make(one_by_one, random.Random(0)) is None
    assert ACTIONS_BY_NAME["delete a column"].make(one_by_one, random.Random(0)) is None

    # A 2x2 table where every row and column holds a nested table cannot delete any row or column.
    nested = _table("Sub", 1, 1, [("A1", [_para("In")])])
    blocked_tbl = _snap([
        _table(
            "T2",
            2,
            2,
            [
                ("A1", [_para("x"), nested]),
                ("B1", [_para("y")]),
                ("A2", [_para("z")]),
                ("B2", [_para("w"), nested]),
            ],
        )
    ])
    assert ACTIONS_BY_NAME["delete a row"].make(blocked_tbl, random.Random(0)) is None
    assert ACTIONS_BY_NAME["delete a column"].make(blocked_tbl, random.Random(0)) is None


def test_change_word_in_footer_skips_dynamic_field_markers_across_seeds() -> None:
    footer_para = _para(
        "Charter Footer Notice — Page \x00field:PageNumber,PageNumber\x00",
        runs=[
            ("text", (), "Charter Footer Notice — Page "),
            ("TextField", ("PageNumber", "PageNumber"), None, ()),
        ],
    )
    doc = _snap(
        [_para("Body text.")],
        footer={"on": {"Standard": True}, "regions": {"Standard/FooterText": [footer_para]}},
    )
    picked = {
        ACTIONS_BY_NAME["change one word in the footer"].make(doc, random.Random(seed)).args["old_content"]  # type: ignore[union-attr]
        for seed in range(200)
    }
    assert picked <= {"Charter", "Footer", "Notice", "Page"}
    assert "field" not in picked
    assert "PageNumber" not in picked


def test_add_table_on_last_paragraph_allows_and_requires_trailing_empty_paragraph() -> None:
    doc = _snap([_para("Only closing paragraph.")])
    call = ACTIONS_BY_NAME["add a table"].make(doc, random.Random(0))
    assert call is not None
    assert call.allowed == Allowed(added=2)

    # Extract inserted cell texts from HTML content.
    import re

    cells = re.findall(r"<td>([^<]+)</td>", call.args["content"])
    new_tbl = _table(
        "Table1",
        2,
        2,
        [("A1", [_para(cells[0])]), ("B1", [_para(cells[1])]), ("A2", [_para(cells[2])]), ("B2", [_para(cells[3])])],
    )
    ok_after = _snap([_para("Only closing paragraph."), new_tbl, _para("")])
    assert call.landed(doc, ok_after)
    assert not call.landed(doc, _snap([_para("Only closing paragraph."), new_tbl]))
    assert not call.landed(doc, _snap([_para("Only closing paragraph."), new_tbl, _para("Stray")]))

    # A paragraph immediately before a table is skipped (no fallback).
    before_table_only = _snap([_para("Before table."), _table("T1", 1, 1, [("A1", [_para("x")])])])
    assert ACTIONS_BY_NAME["add a table"].make(before_table_only, random.Random(0)) is None


def test_protected_spans_check_character_ranges_not_substrings() -> None:
    doc = _snap(
        [_para("Confidentiality survives termination today")],
        comments=[("Alice", "note", None, False, "survives term", True)],
    )
    words = [word for _idx, word in unique_word_candidates(doc)]
    assert words == ["Confidentiality", "today"]

    # A comment spanning two paragraphs protects words inside it and both paragraphs from rewrite/delete.
    multi_doc = _snap(
        [
            _para("Standard widget billing applies each quarter."),
            _para("Secondary inspection follows delivery."),
        ],
        comments=[("Al", "note", None, False, "widget billing applies each quarter.\nSecondary", True)],
    )
    multi_doc["get_content"] = lambda: {
        "status": "ok",
        "content": "<p>Standard widget billing applies each quarter.</p><p>Secondary inspection follows delivery.</p>",
    }
    multi_words = [word for _idx, word in unique_word_candidates(multi_doc)]
    assert multi_words == ["Standard", "inspection", "follows", "delivery"]
    assert ACTIONS_BY_NAME["rewrite one paragraph"].make(multi_doc, random.Random(0)) is None
    assert ACTIONS_BY_NAME["delete a paragraph"].make(multi_doc, random.Random(0)) is None


def test_unique_word_candidates_skips_outline_linked_heading() -> None:
    doc = _snap(
        [
            _para("Milestones and Schedules", style="Heading 2"),
            _para(
                "See milestones heading link.",
                runs=[
                    ("text", (), "See "),
                    ("text", (("HyperLinkURL", "#Milestones and Schedules|outline"),), "milestones heading"),
                    ("text", (), " link."),
                ],
            ),
            _para("Unique leftover word here."),
        ]
    )
    words = [word for _idx, word in unique_word_candidates(doc)]
    assert "Milestones" not in words
    assert "Schedules" not in words
    assert "Unique" in words


def test_merged_table_skips_row_column_actions_but_allows_cell_and_delete() -> None:
    # A1:B1 merged leaves cells A1, A2, B2 (missing B1), so _table_cell_grid returns None.
    merged = _table("BudgetTable", 2, 2, [("A1", [_para("Top")]), ("A2", [_para("Left")]), ("B2", [_para("Right")])])
    doc = _snap([merged])
    rng = random.Random(0)
    for name in ("insert a row", "delete a row", "insert a column", "delete a column"):
        assert ACTIONS_BY_NAME[name].make(doc, rng) is None, f"{name} should skip merged table"
    for name in ("set a cell", "insert a table in a cell", "delete the table"):
        assert ACTIONS_BY_NAME[name].make(doc, rng) is not None, f"{name} should still target merged table"


def test_rewrite_paragraph_handles_bold_picture_bookmark_comments_and_errors() -> None:
    # Bold word preserved on rewrite; dropping bold fails landed.
    bold_runs = [
        ("text", (), "The studio delivers "),
        ("text", (("CharWeight", 150.0),), "crimson"),
        ("text", (), " hardware on schedule."),
    ]
    view = _snap([_para("The studio delivers crimson hardware on schedule.", runs=bold_runs)])
    view["get_content"] = lambda: {
        "status": "ok",
        "content": '<p data-lo-style="Text body">The studio delivers <b>crimson</b> hardware on schedule.</p>',
    }
    call = ACTIONS_BY_NAME["rewrite one paragraph"].make(view, random.Random(0))
    assert call is not None
    assert "<b>crimson</b>" in call.args["content"] or "crimsonRewritten" in call.args["content"]
    # Feed an "after" that drops bold on "crimson" when another word was rewritten (pick word="studio").
    studio_runs = [
        ("text", (), "Alpha "),
        ("text", (("CharWeight", 150.0),), "bravo"),
        ("text", (), " end."),
    ]
    view2 = _snap([_para("Alpha bravo end.", runs=studio_runs)])
    view2["get_content"] = lambda: {
        "status": "ok",
        "content": '<p data-lo-style="Text body">Alpha <b>bravo</b> end.</p>',
    }
    call2 = ACTIONS_BY_NAME["rewrite one paragraph"].make(view2, random.Random(0))
    assert call2 is not None
    # Rewrite picked "Alpha" (first 4+ word); losing bold on "bravo" must fail landed.
    new_alpha = re_match_rewritten(call2.args["content"], "Alpha")
    lost_bold = _snap([_para(f"{new_alpha} bravo end.", runs=[("text", (), f"{new_alpha} bravo end.")])])
    assert not call2.landed(view2, lost_bold)
    kept_bold = _snap([
        _para(
            f"{new_alpha} bravo end.",
            runs=[
                ("text", (), f"{new_alpha} "),
                ("text", (("CharWeight", 150.0),), "bravo"),
                ("text", (), " end."),
            ],
        )
    ])
    assert call2.landed(view2, kept_bold)

    # Picture paragraph wrapped in <div data-lo-style=...> is accepted.
    pic_view = _snap([_para("Diagram preview accompanies this section.", anchored=[("TextGraphicObject", "AT_PARAGRAPH")])])
    pic_view["get_content"] = lambda: {
        "status": "ok",
        "content": '<div data-lo-style="Text body"><div id="CharterLogo"><img src=""/></div>Diagram preview accompanies this section.</div>',
    }
    pic_call = ACTIONS_BY_NAME["rewrite one paragraph"].make(pic_view, random.Random(0))
    assert pic_call is not None
    assert 'id="CharterLogo"' in pic_call.args["content"]

    # Bookmark paragraph is allowed, while words inside the bookmark anchor are not rewritten.
    bm_view = _snap([_para("Archive marker anchor stays intact.")], bookmarks={"M": (True, "marker anchor")})
    bm_view["get_content"] = lambda: {
        "status": "ok",
        "content": '<p data-lo-style="Text body">Archive <a id="M">marker anchor</a> stays intact.</p>',
    }
    bm_call = ACTIONS_BY_NAME["rewrite one paragraph"].make(bm_view, random.Random(0))
    assert bm_call is not None
    assert "marker anchor" in bm_call.args["content"]

    # Comment paragraph is skipped (OBJECT_IN_REPLACE_RANGE by design).
    cmt_only = _snap(
        [_para("Confidentiality survives termination here.")],
        comments=[("Alice", "note", None, False, "survives termination", True)],
    )
    assert ACTIONS_BY_NAME["rewrite one paragraph"].make(cmt_only, random.Random(0)) is None

    # Failing get_content raises instead of returning None (so core records a landed failure, not SKIP).
    broken_view = _snap([_para("Plain body paragraph here.")])
    broken_view["get_content"] = lambda: {"status": "error", "code": "BOOM"}
    with pytest.raises(RuntimeError, match="get_content failed"):
        ACTIONS_BY_NAME["rewrite one paragraph"].make(broken_view, random.Random(0))


def re_match_rewritten(html_text: str, prefix: str) -> str:
    import re

    m = re.search(rf"{prefix}Rewritten\d+", html_text)
    assert m is not None, html_text
    return m.group(0)


def test_table_row_column_landed_rejects_wrong_index_and_blanked_cells() -> None:
    tbl = _table(
        "T1",
        2,
        2,
        [("A1", [_para("R0C0")]), ("B1", [_para("R0C1")]), ("A2", [_para("R1C0")]), ("B2", [_para("R1C1")])],
    )
    doc = _snap([tbl])

    # delete a row: deleting the wrong row fails landed.
    del_row = ACTIONS_BY_NAME["delete a row"].make(doc, random.Random(0))
    assert del_row is not None
    idx = del_row.args["index"]
    kept_row = 1 - idx
    right_after = _snap([
        _table("T1", 1, 2, [("A1", [_para(f"R{kept_row}C0")]), ("B1", [_para(f"R{kept_row}C1")])])
    ])
    wrong_after = _snap([
        _table("T1", 1, 2, [("A1", [_para(f"R{idx}C0")]), ("B1", [_para(f"R{idx}C1")])])
    ])
    blank_after = _snap([_table("T1", 1, 2, [("A1", [_para("")]), ("B1", [_para("")])])])
    assert del_row.landed(doc, right_after)
    assert not del_row.landed(doc, wrong_after)
    assert not del_row.landed(doc, blank_after)

    # insert a row: inserting at wrong index or blanking existing cells fails landed.
    ins_row = ACTIONS_BY_NAME["insert a row"].make(doc, random.Random(0))
    assert ins_row is not None
    r_idx = ins_row.args["index"]
    rows_data = [[_para("R0C0"), _para("R0C1")], [_para("R1C0"), _para("R1C1")]]
    ok_rows = rows_data[:r_idx] + [[_para(""), _para("")]] + rows_data[r_idx:]
    wrong_r = (r_idx + 1) % 3
    bad_rows = rows_data[:wrong_r] + [[_para(""), _para("")]] + rows_data[wrong_r:]

    def _from_rows(grid: list[list[dict[str, Any]]]) -> dict[str, Any]:
        cells = []
        for r, row in enumerate(grid, start=1):
            for c, para in enumerate(row):
                cells.append((f"{chr(ord('A') + c)}{r}", [para]))
        return _snap([_table("T1", len(grid), len(grid[0]), cells)])

    assert ins_row.landed(doc, _from_rows(ok_rows))
    assert not ins_row.landed(doc, _from_rows(bad_rows))
    assert not ins_row.landed(doc, _from_rows([[_para(""), _para("")] for _ in range(3)]))

    # delete a column: deleting wrong column or blanking fails landed.
    del_col = ACTIONS_BY_NAME["delete a column"].make(doc, random.Random(0))
    assert del_col is not None
    c_idx = del_col.args["index"]
    kept_c = 1 - c_idx
    assert del_col.landed(
        doc, _snap([_table("T1", 2, 1, [("A1", [_para(f"R0C{kept_c}")]), ("A2", [_para(f"R1C{kept_c}")])])])
    )
    assert not del_col.landed(
        doc, _snap([_table("T1", 2, 1, [("A1", [_para(f"R0C{c_idx}")]), ("A2", [_para(f"R1C{c_idx}")])])])
    )


@pytest.mark.parametrize("action_name", ["insert a row", "delete a row", "insert a column", "delete a column"])
def test_table_row_column_landed_checks_cell_look_and_table_settings(action_name: str) -> None:
    def _cell_look(tag: int) -> dict[str, Any]:
        return {"BackColor": 0x101010 + tag, "VertOrient": tag % 3, "TopBorder": (0, 0, 10, 0, 0, 10)}

    def _from_styled_grid(
        grid: list[list[tuple[dict[str, Any], list[dict[str, Any]]]]],
        *,
        width: int = 10000,
        seps: tuple[tuple[int, bool], ...] = ((5000, True),),
        row_props: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        cells: list[tuple[str, list[dict[str, Any]]]] = []
        cell_props: dict[str, dict[str, Any]] = {}
        for r, row in enumerate(grid, start=1):
            for c, (props, els) in enumerate(row):
                cname = f"{chr(ord('A') + c)}{r}"
                cells.append((cname, els))
                cell_props[cname] = props
        return _snap([
            _table(
                "T1",
                len(grid),
                len(grid[0]),
                cells,
                cell_props=cell_props,
                row_props=row_props,
                Width=width,
                TableColumnSeparators=seps,
            )
        ])

    base_grid = [
        [(_cell_look(0), [_para("R0C0")]), (_cell_look(1), [_para("R0C1")])],
        [(_cell_look(2), [_para("R1C0")]), (_cell_look(3), [_para("R1C1")])],
    ]
    base_row_props = [
        {"Height": 800, "IsAutoHeight": False, "SizeType": 1, "BackColor": 0xEEEEEE, "BackTransparent": False, "IsSplitAllowed": False},
        {"Height": 0, "IsAutoHeight": True, "SizeType": 0, "BackColor": -1, "BackTransparent": True, "IsSplitAllowed": True},
    ]
    doc = _from_styled_grid(base_grid, row_props=base_row_props)
    call = ACTIONS_BY_NAME[action_name].make(doc, random.Random(0))
    assert call is not None
    idx = call.args["index"]
    blank = ({"BackColor": -1, "VertOrient": 0, "TopBorder": (0, 0, 10, 0, 0, 10)}, [_para("")])
    blank_row = {"Height": 0, "IsAutoHeight": True, "SizeType": 0, "BackColor": -1, "BackTransparent": True, "IsSplitAllowed": True}

    if action_name == "insert a row":
        after_grid = copy.deepcopy(base_grid)
        after_grid.insert(idx, [copy.deepcopy(blank), copy.deepcopy(blank)])
        after_row_props = copy.deepcopy(base_row_props)
        after_row_props.insert(idx, dict(blank_row))
        retained_r, retained_c = (1 if idx == 0 else 0), 0
        after_seps: tuple[tuple[int, bool], ...] = ((5000, True),)
    elif action_name == "delete a row":
        after_grid = [copy.deepcopy(row) for r, row in enumerate(base_grid) if r != idx]
        after_row_props = [copy.deepcopy(rp) for r, rp in enumerate(base_row_props) if r != idx]
        retained_r, retained_c = 0, 0
        after_seps = ((5000, True),)
    elif action_name == "insert a column":
        after_grid = [row[:idx] + [copy.deepcopy(blank)] + row[idx:] for row in copy.deepcopy(base_grid)]
        after_row_props = copy.deepcopy(base_row_props)
        retained_r, retained_c = 0, (1 if idx == 0 else 0)
        after_seps = ((3333, True), (6666, True))
    else:
        after_grid = [[copy.deepcopy(cell) for c, cell in enumerate(row) if c != idx] for row in base_grid]
        after_row_props = copy.deepcopy(base_row_props)
        retained_r, retained_c = 0, 0
        after_seps = ()

    ok_after = _from_styled_grid(after_grid, seps=after_seps, row_props=after_row_props)
    assert call.landed(doc, ok_after)

    # Edge cell TopBorder changes on row/col edits still land.
    border_grid = copy.deepcopy(after_grid)
    border_grid[retained_r][retained_c][0]["TopBorder"] = (0, 0, 25, 0, 0, 25)
    assert call.landed(doc, _from_styled_grid(border_grid, seps=after_seps, row_props=after_row_props))

    # Changing a retained cell's BackColor does not land.
    color_grid = copy.deepcopy(after_grid)
    color_grid[retained_r][retained_c][0]["BackColor"] = 0xFF0000
    assert not call.landed(doc, _from_styled_grid(color_grid, seps=after_seps, row_props=after_row_props))

    # Changing a kept row's height or colour does not land.
    damaged_rows = copy.deepcopy(after_row_props)
    damaged_rows[retained_r].update(Height=5000, BackColor=0x0000FF)
    assert not call.landed(doc, _from_styled_grid(after_grid, seps=after_seps, row_props=damaged_rows))

    # Changing table Width does not land.
    assert not call.landed(doc, _from_styled_grid(after_grid, width=8500, seps=after_seps, row_props=after_row_props))

    # Row edits must also preserve TableColumnSeparators (only column edits may move them).
    if action_name in ("insert a row", "delete a row"):
        assert not call.landed(doc, _from_styled_grid(after_grid, seps=((1000, True),), row_props=after_row_props))


def test_table_row_landed_clamps_header_row_count() -> None:
    # 2 -> 1 header rows on a 2-row -> 1-row delete lands (SwTable::GetRowsToRepeat clamps to row count).
    two_row = _snap([
        _table("T1", 2, 1, [("A1", [_para("R0")]), ("A2", [_para("R1")])], HeaderRowCount=2)
    ])
    del_call = ACTIONS_BY_NAME["delete a row"].make(two_row, random.Random(0))
    assert del_call is not None
    kept = 1 - del_call.args["index"]
    one_row_after = _snap([_table("T1", 1, 1, [("A1", [_para(f"R{kept}")])], HeaderRowCount=1)])
    assert del_call.landed(two_row, one_row_after)

    # 1 -> 2 header rows on a 1-row -> 2-row insert lands when LibreOffice un-clamps m_nRowsToRepeat.
    one_row = _snap([_table("T1", 1, 1, [("A1", [_para("R0")])], HeaderRowCount=1)])
    ins_call = ACTIONS_BY_NAME["insert a row"].make(one_row, random.Random(0))
    assert ins_call is not None
    ins_idx = ins_call.args["index"]
    ins_rows = [_para("R0")]
    ins_rows.insert(ins_idx, _para(""))
    two_row_after = _snap([
        _table("T1", 2, 1, [(f"A{r}", [p]) for r, p in enumerate(ins_rows, start=1)], HeaderRowCount=2)
    ])
    assert ins_call.landed(one_row, two_row_after)

    # Dropping HeaderRowCount 1 -> 0 with rows to spare does not land.
    three_row = _snap([
        _table(
            "T1",
            3,
            1,
            [("A1", [_para("R0")]), ("A2", [_para("R1")]), ("A3", [_para("R2")])],
            HeaderRowCount=1,
        )
    ])
    del3 = ACTIONS_BY_NAME["delete a row"].make(three_row, random.Random(0))
    assert del3 is not None
    del_idx = del3.args["index"]
    kept_paras = [_para(f"R{r}") for r in range(3) if r != del_idx]
    dropped_hdr = _snap([
        _table("T1", 2, 1, [(f"A{r}", [p]) for r, p in enumerate(kept_paras, start=1)], HeaderRowCount=0)
    ])
    assert not del3.landed(three_row, dropped_hdr)


def test_insert_table_in_cell_landed_checks_order_host_cell_and_outer_table() -> None:
    cell_props = {
        "A1": {"BackColor": 0xEEEEEE, "VertOrient": 0, "TopBorder": (0, 0, 10, 0, 0, 10)},
        "B1": {"BackColor": 0xDDDDDD, "VertOrient": 1, "TopBorder": (0, 0, 10, 0, 0, 10)},
    }
    doc = _snap([
        _table(
            "T1",
            1,
            2,
            [("A1", [_para("Host text")]), ("B1", [_para("Other cell")])],
            cell_props=cell_props,
            Width=10000,
        )
    ])
    call = ACTIONS_BY_NAME["insert a table in a cell"].make(doc, random.Random(0))
    assert call is not None
    cell_name = call.args["cell"]
    data = call.args["data"]
    nested = _table(
        "Sub",
        2,
        2,
        [
            ("A1", [_para(data[0][0])]),
            ("B1", [_para(data[0][1])]),
            ("A2", [_para(data[1][0])]),
            ("B2", [_para(data[1][1])]),
        ],
    )
    host_els = next(els for cname, _cprops, els in doc["body"][0]["cells"] if cname == cell_name)
    host = copy.deepcopy(host_els[0])

    def _after_with(
        new_els: list[dict[str, Any]],
        *,
        host_back_color: int | None = None,
        width: int = 10000,
        other_text: str | None = None,
    ) -> dict[str, Any]:
        snap = copy.deepcopy(doc)
        tbl = snap["body"][0]
        tbl["Width"] = width
        updated_cells = []
        for cname, cprops, els in tbl["cells"]:
            if cname == cell_name:
                new_props = dict(cprops)
                if host_back_color is not None:
                    new_props["BackColor"] = host_back_color
                updated_cells.append((cname, new_props, copy.deepcopy(new_els)))
            elif other_text is not None:
                updated_cells.append((cname, cprops, [_para(other_text)]))
            else:
                updated_cells.append((cname, cprops, els))
        tbl["cells"] = updated_cells
        return snap

    assert call.landed(doc, _after_with([host, nested]))
    assert call.landed(doc, _after_with([host, nested, _para("")]))
    assert not call.landed(doc, _after_with([nested, host]))
    assert not call.landed(doc, _after_with([host, _para(""), nested]))
    assert not call.landed(doc, _after_with([_para("Mutated host"), nested]))
    assert not call.landed(doc, _after_with([host, nested, _para("Trailing text")]))
    assert not call.landed(doc, _after_with([host, nested], other_text="Clobbered"))
    assert not call.landed(doc, _after_with([host, nested], host_back_color=0xFF0000))
    assert not call.landed(doc, _after_with([host, nested], width=9000))


def test_format_word_directly_rejects_whole_paragraph_formatting() -> None:
    already = _snap([
        _para(
            "Crimson",
            runs=[("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), "Crimson")],
        )
    ])
    assert ACTIONS_BY_NAME["format a word directly"].make(already, random.Random(0)) is None

    plain = _snap([_para("Crimson banner here")])
    call = ACTIONS_BY_NAME["format a word directly"].make(plain, random.Random(0))
    assert call is not None
    word = call.args["old_content"]
    bold_red = (("CharColor", 0xC00000), ("CharWeight", 150.0))

    # Formatting the entire paragraph must fail landed.
    whole_para = _snap([_para("Crimson banner here", runs=[("text", bold_red, "Crimson banner here")])])
    assert not call.landed(plain, whole_para)

    # Formatting only the targeted word passes landed.
    pre, post = "Crimson banner here".split(word, 1)
    exact_runs = []
    if pre:
        exact_runs.append(("text", (), pre))
    exact_runs.append(("text", bold_red, word))
    if post:
        exact_runs.append(("text", (), post))
    assert call.landed(plain, _snap([_para("Crimson banner here", runs=exact_runs)]))


def test_themed_word_and_style_actions_reject_leftover_theme_link() -> None:
    themed_look = (("CharColor", ACCENT1_RGB), ("CharColorTheme", THEME_ACCENT1))
    heading_look = themed_look + (("HyperLinkURL", "https://example.com/charter"),)
    doc = _snap(
        [
            _para("Charter Heading", style="Heading 1", runs=[("text", heading_look, "Charter Heading")]),
            _para(
                "The studio delivers",
                runs=[("text", (), "The "), ("text", themed_look, "studio"), ("text", (), " delivers")],
            ),
        ],
        styles={
            "ParagraphStyles": {
                "Heading 1": {"CharColor": ACCENT1_RGB, "CharColorTheme": THEME_ACCENT1},
                "Heading 2": {"CharColor": ACCENT1_RGB, "CharColorTheme": -1, "CharFontName": "Liberation Serif"},
                "Standard": {"CharFontName": "Liberation Serif"},
            },
            "CharacterStyles": {},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {},
        },
    )

    word_call = ACTIONS_BY_NAME["format a themed word directly"].make(doc, random.Random(0))
    assert word_call is not None
    assert word_call.args["old_content"] == "studio"
    leftover_word = copy.deepcopy(doc)
    leftover_word["body"][1]["runs"][1] = ("text", (("CharColor", 0xC00000), ("CharColorTheme", THEME_ACCENT1)), "studio")
    assert not word_call.landed(doc, leftover_word)
    fixed_word = copy.deepcopy(doc)
    fixed_word["body"][1]["runs"][1] = ("text", (("CharColor", 0xC00000),), "studio")
    assert word_call.landed(doc, fixed_word)

    style_call = ACTIONS_BY_NAME["update a themed style color"].make(doc, random.Random(0))
    assert style_call is not None
    assert style_call.args["style"] == "Heading 1"
    leftover_style = copy.deepcopy(doc)
    leftover_style["parts"]["styles"]["ParagraphStyles"]["Heading 1"]["CharColor"] = 0xC00000
    leftover_style["body"][0]["runs"] = [
        ("text", (("CharColor", 0xC00000), ("CharColorTheme", THEME_ACCENT1), ("HyperLinkURL", "https://example.com/charter")), "Charter Heading")
    ]
    assert not style_call.landed(doc, leftover_style)
    fixed_style = copy.deepcopy(doc)
    fixed_style["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {"CharColor": 0xC00000, "CharColorTheme": -1}
    fixed_style["body"][0]["runs"] = [
        ("text", (("CharColor", 0xC00000), ("HyperLinkURL", "https://example.com/charter")), "Charter Heading")
    ]
    assert style_call.landed(doc, fixed_style)
    lost_link = copy.deepcopy(fixed_style)
    lost_link["body"][0]["runs"] = [("text", (("CharColor", 0xC00000),), "Charter Heading")]
    assert not style_call.landed(doc, lost_link)
    other_font = copy.deepcopy(fixed_style)
    other_font["parts"]["styles"]["ParagraphStyles"]["Standard"]["CharFontName"] = "Liberation Sans"
    assert not style_call.landed(doc, other_font)
    child_color = copy.deepcopy(fixed_style)
    child_color["parts"]["styles"]["ParagraphStyles"]["Heading 2"]["CharColor"] = 0xC00000
    assert style_call.landed(doc, child_color)


def _themed_heading_doc(*extra_body: dict[str, Any]) -> dict[str, Any]:
    themed_look = (("CharColor", ACCENT1_RGB), ("CharColorTheme", THEME_ACCENT1))
    runs = [
        ("text", themed_look, "Charter "),
        ("text", (("CharColor", 0x0000FF), ("HyperLinkURL", "https://example.invalid/")), "linked "),
        ("text", (("CharColor", 0x00FF00),), "Heading"),
    ]
    return _snap(
        [_para("Charter linked Heading", style="Heading 1", runs=runs), *extra_body],
        styles={
            "ParagraphStyles": {
                "Heading 1": {"CharColor": ACCENT1_RGB, "CharColorTheme": THEME_ACCENT1, "NumberingStyleName": ""},
                "Quotations": {"CharColor": -1, "CharColorTheme": -1},
            },
            "CharacterStyles": {},
            "FrameStyles": {},
            "PageStyles": {},
            "NumberingStyles": {},
        },
    )


def test_themed_style_update_compares_runs_and_other_styles() -> None:
    doc = _themed_heading_doc()
    call = ACTIONS_BY_NAME["update a themed style color"].make(doc, random.Random(0))
    assert call is not None

    updated = copy.deepcopy(doc)
    styles = updated["parts"]["styles"]["ParagraphStyles"]
    styles["Heading 1"].update(CharColor=0xC00000, CharColorTheme=-1)
    updated["body"][0]["runs"][0] = ("text", (("CharColor", 0xC00000),), "Charter ")
    # The linked run and the directly coloured run keep their look.
    assert call.landed(doc, updated)

    lost_link = copy.deepcopy(updated)
    lost_link["body"][0]["runs"][1] = ("text", (("CharColor", 0x0000FF),), "linked ")
    assert not call.landed(doc, lost_link)

    lost_style = copy.deepcopy(updated)
    del lost_style["parts"]["styles"]["ParagraphStyles"]["Quotations"]
    assert not call.landed(doc, lost_style)

    renumbered = copy.deepcopy(updated)
    renumbered["parts"]["styles"]["ParagraphStyles"]["Heading 1"]["NumberingStyleName"] = "List 1"
    assert not call.landed(doc, renumbered)


@pytest.mark.parametrize("place", ["table_cell", "text_frame", "header_frame"])
def test_themed_style_update_skips_styles_used_outside_body_paragraphs(place: str) -> None:
    styled = _para("Elsewhere heading", style="Heading 1")
    frame = ("AT_PARAGRAPH", {}, [styled])
    doc = _themed_heading_doc()
    if place == "table_cell":
        doc = _themed_heading_doc(_table("Table1", 1, 1, [("A1", [styled])]))
    elif place == "text_frame":
        doc["parts"]["frames"] = [frame]
    else:
        doc["parts"]["header"]["objects"] = {"Standard/HeaderText": (("frame", frame),)}
    assert ACTIONS_BY_NAME["update a themed style color"].make(doc, random.Random(0)) is None


def test_replace_all_matches_counts_only_clean_repeated_body_words() -> None:
    doc = _snap(
        [
            _para("First widget alpha."),
            _para("Second widget bravo."),
            _para("Unique third gamma."),
        ]
    )
    call = ACTIONS_BY_NAME["replace all matches"].make(doc, random.Random(0))
    assert call is not None
    assert call.args["old_content"] == "widget"
    assert call.args["all_matches"] is True
    assert call.allowed == Allowed(replaced=2)

    # A word that also appears in a table is skipped so Allowed(replaced=k) stays exact.
    with_table = _snap(
        [
            _para("First widget alpha."),
            _para("Second widget bravo."),
            _table("T1", 1, 1, [("A1", [_para("widget cell")])]),
        ]
    )
    assert ACTIONS_BY_NAME["replace all matches"].make(with_table, random.Random(0)) is None

    # So is a word that also appears in a text frame.
    with_frame = _snap(
        [_para("First widget alpha."), _para("Second widget bravo.")],
        frames=[("AT_PARAGRAPH", {}, [_para("widget label")])],
    )
    assert ACTIONS_BY_NAME["replace all matches"].make(with_frame, random.Random(0)) is None


def test_delete_paragraph_allows_formatted_prev_and_skips_lists() -> None:
    only_lists = _snap([
        _para("Bullet one", numbering_style="List 1"),
        _para("Bullet two", numbering_style="List 1"),
    ])
    assert ACTIONS_BY_NAME["delete a paragraph"].make(only_lists, random.Random(0)) is None

    # Preceding paragraph may have mixed bold runs.
    bold_prev = _para(
        "Has bold word.",
        runs=[("text", (), "Has "), ("text", (("CharWeight", 150.0),), "bold"), ("text", (), " word.")],
    )
    doc = _snap([bold_prev, _para("Second plain line.")])
    call = ACTIONS_BY_NAME["delete a paragraph"].make(doc, random.Random(0))
    assert call is not None
    assert call.args["old_content"] == "Has bold word.\nSecond plain line."
    assert call.args["content"] == "Has bold word."
    assert call.allowed == Allowed(removed=1)
    assert call.landed(doc, _snap([copy.deepcopy(bold_prev)]))
    # Dropping bold on the preceding paragraph fails landed.
    assert not call.landed(doc, _snap([_para("Has bold word.")]))


def test_add_paragraph_start_and_end_reuse_empty_edge_paragraph() -> None:
    """Empty first or last paragraphs are replaced in place (replaced=1, added=0) instead of adding a block."""
    doc = _snap([_para(""), _para("Middle body text."), _para("")])

    start_call = ACTIONS_BY_NAME["add a paragraph at the start"].make(doc, random.Random(0))
    assert start_call is not None
    assert start_call.allowed == Allowed(replaced=1)
    start_text = start_call.args["content"].removeprefix("<p>").removesuffix("</p>")
    assert start_call.landed(doc, _snap([_para(start_text), _para("Middle body text."), _para("")]))
    assert not start_call.landed(doc, _snap([_para(start_text), _para(""), _para("Middle body text."), _para("")]))

    end_call = ACTIONS_BY_NAME["add a paragraph at the end"].make(doc, random.Random(0))
    assert end_call is not None
    assert end_call.allowed == Allowed(replaced=1)
    end_text = end_call.args["content"].removeprefix("<p>").removesuffix("</p>")
    assert end_call.landed(doc, _snap([_para(""), _para("Middle body text."), _para(end_text)]))
    assert not end_call.landed(doc, _snap([_para(""), _para("Middle body text."), _para(""), _para(end_text)]))

    # Non-empty edge paragraphs still expect an added block.
    non_empty = _snap([_para("First."), _para("Last.")])
    start_non_empty = ACTIONS_BY_NAME["add a paragraph at the start"].make(non_empty, random.Random(0))
    end_non_empty = ACTIONS_BY_NAME["add a paragraph at the end"].make(non_empty, random.Random(0))
    assert start_non_empty is not None and start_non_empty.allowed == Allowed(added=1)
    assert end_non_empty is not None and end_non_empty.allowed == Allowed(added=1)


def test_apply_paragraph_style_landed_accepts_cleared_props_merged_runs_and_style_color() -> None:
    """Apply a paragraph style tolerates merged runs, inherited-or-direct-black colours, and catches lost colour/links."""
    before_runs = [
        ("text", (("CharColor", 0x333333), ("CharFontName", "Arial"), ("CharWeight", 100.0)), "Alpha "),
        ("text", (("CharColor", 0x333333), ("CharFontName", "Arial"), ("CharWeight", 150.0)), "bold"),
        ("text", (("CharColor", 0x333333), ("CharFontName", "Arial"), ("CharPosture", "ITALIC")), " italic"),
    ]
    doc = _snap(
        [_para("Alpha bold italic", style="Text body", runs=before_runs)],
        styles={"ParagraphStyles": {"Text body": {"CharColor": -1}, "Heading 2": {"CharColor": 0x2F5496}}},
    )
    call = ACTIONS_BY_NAME["apply a paragraph style"].make(doc, random.Random(0))
    assert call is not None
    assert call.args["style"] == "Heading 2"

    # Whole-paragraph font cleared and direct bold aligned with Heading 2 -> runs merge while direct color stays.
    merged_after = _snap(
        [
            _para(
                "Alpha bold italic",
                style="Heading 2",
                runs=[
                    ("text", (("CharColor", 0x333333), ("CharFontName", "Liberation Sans"), ("CharWeight", 150.0)), "Alpha bold"),
                    (
                        "text",
                        (("CharColor", 0x333333), ("CharFontName", "Liberation Sans"), ("CharPosture", "ITALIC"), ("CharWeight", 150.0)),
                        " italic",
                    ),
                ],
            )
        ],
        styles=doc["parts"]["styles"],
    )
    assert call.landed(doc, merged_after)

    # Dropping direct CharColor still fails.
    dropped_color = _snap(
        [_para("Alpha bold italic", style="Heading 2", runs=[("text", (("CharColor", 0x2F5496),), "Alpha bold italic")])],
        styles=doc["parts"]["styles"],
    )
    assert not call.landed(doc, dropped_color)

    # Direct black (dropped from visible runs just like automatic colour) stays black when a blue style is applied,
    # while inherited colour turns blue; both pass, and an unrelated colour still fails.
    black_doc = _snap(
        [_para("Payment due soon", style="Text body", runs=[("text", (("CharFontName", "Arial"),), "Payment due soon")])],
        styles={"ParagraphStyles": {"Text body": {"CharColor": -1}, "Heading 2": {"CharColor": 0x2F5496}}},
    )
    black_call = ACTIONS_BY_NAME["apply a paragraph style"].make(black_doc, random.Random(0))
    assert black_call is not None
    direct_black_kept = _snap(
        [_para("Payment due soon", style="Heading 2", runs=[("text", (), "Payment due soon")])],
        styles=black_doc["parts"]["styles"],
    )
    inherited_turned_blue = _snap(
        [_para("Payment due soon", style="Heading 2", runs=[("text", (("CharColor", 0x2F5496),), "Payment due soon")])],
        styles=black_doc["parts"]["styles"],
    )
    wrong_green = _snap(
        [_para("Payment due soon", style="Heading 2", runs=[("text", (("CharColor", 0x00AA00),), "Payment due soon")])],
        styles=black_doc["parts"]["styles"],
    )
    assert black_call.landed(black_doc, direct_black_kept)
    assert black_call.landed(black_doc, inherited_turned_blue)
    assert not black_call.landed(black_doc, wrong_green)

    # Inherited paragraph color follows the target style while a single direct colored word stays.
    inherited_doc = _snap(
        [
            _para(
                "Plain crimson end",
                style="Text body",
                runs=[
                    ("text", (("CharFontName", "Arial"),), "Plain "),
                    ("text", (("CharColor", 0xC00000), ("CharFontName", "Arial")), "crimson"),
                    ("text", (("CharFontName", "Arial"),), " end"),
                ],
            )
        ],
        styles={"ParagraphStyles": {"Text body": {"CharColor": -1}, "Heading 2": {"CharColor": 0x2F5496}}},
    )
    inh_call = ACTIONS_BY_NAME["apply a paragraph style"].make(inherited_doc, random.Random(0))
    assert inh_call is not None
    inh_after = _snap(
        [
            _para(
                "Plain crimson end",
                style="Heading 2",
                runs=[
                    ("text", (("CharColor", 0x2F5496),), "Plain "),
                    ("text", (("CharColor", 0xC00000),), "crimson"),
                    ("text", (("CharColor", 0x2F5496),), " end"),
                ],
            )
        ],
        styles=inherited_doc["parts"]["styles"],
    )
    assert inh_call.landed(inherited_doc, inh_after)

    # Hyperlink split across two fonts merges cleanly after clearing CharFontName, and dropping it still fails.
    link_doc = _snap(
        [
            _para(
                "See portal guide now",
                style="Text body",
                runs=[
                    ("text", (), "See "),
                    ("text", (("CharFontName", "Arial"), ("HyperLinkURL", "https://example.com")), "portal "),
                    ("text", (("CharFontName", "Calibri"), ("HyperLinkURL", "https://example.com")), "guide"),
                    ("text", (), " now"),
                ],
            )
        ],
    )
    link_call = ACTIONS_BY_NAME["apply a paragraph style"].make(link_doc, random.Random(0))
    assert link_call is not None
    link_merged = _snap(
        [
            _para(
                "See portal guide now",
                style="Heading 2",
                runs=[
                    ("text", (), "See "),
                    ("text", (("HyperLinkURL", "https://example.com"),), "portal guide"),
                    ("text", (), " now"),
                ],
            )
        ]
    )
    assert link_call.landed(link_doc, link_merged)
    link_dropped = _snap([_para("See portal guide now", style="Heading 2")])
    assert not link_call.landed(link_doc, link_dropped)

    # A hyperlink moved to another identical substring in the same paragraph must fail.
    moved_doc = _snap(
        [
            _para(
                "abab",
                style="Text body",
                runs=[
                    ("text", (("CharFontName", "Arial"), ("HyperLinkURL", "https://example.com")), "a"),
                    ("text", (("CharFontName", "Calibri"), ("HyperLinkURL", "https://example.com")), "b"),
                    ("text", (), "ab"),
                ],
            )
        ]
    )
    moved_call = ACTIONS_BY_NAME["apply a paragraph style"].make(moved_doc, random.Random(0))
    assert moved_call is not None
    moved_after = _snap(
        [
            _para(
                "abab",
                style="Heading 2",
                runs=[
                    ("text", (), "ab"),
                    ("text", (("HyperLinkURL", "https://example.com"),), "ab"),
                ],
            )
        ]
    )
    assert not moved_call.landed(moved_doc, moved_after)

    # A trailing underlined blank dropped by the new style must not fail the link check.
    trailing_doc = _snap(
        [
            _para(
                "Governing law",
                style="Text body",
                runs=[
                    ("text", (("CharUnderline", 1),), "Governing law"),
                    ("text", (("CharUnderline", 1),), " "),
                ],
            )
        ]
    )
    trailing_call = ACTIONS_BY_NAME["apply a paragraph style"].make(trailing_doc, random.Random(0))
    assert trailing_call is not None
    trailing_after = _snap(
        [
            _para(
                "Governing law",
                style="Heading 2",
                runs=[("text", (), "Governing law")],
            )
        ]
    )
    assert trailing_call.landed(trailing_doc, trailing_after)


def test_toc_index_blocks_are_skipped_or_expect_refusal() -> None:
    """Words and paragraphs inside a TOC index are skipped as targets, and start-insert on a leading TOC expects refusal."""
    doc = _snap([
        _para("Acorn p1", style="Contents Heading"),
        _para("Alder p2\t1", style="Contents 1"),
        _para("Aspen p4\t1", style="Contents 2"),
        _para("Alder p2", style="Heading 1"),
        _para("Birch p3"),
        _para("Aspen p4", style="Heading 2"),
        _para("Cedar p5"),
    ])
    doc["body_sections"] = ("<index>", "<index>", "<index>", None, None, None, None)

    # unique_word_candidates never picks TOC title/entry words.
    words = [word for _idx, word in unique_word_candidates(doc)]
    assert "Acorn" not in words
    assert "Alder" not in words
    assert "Aspen" not in words
    assert "Birch" in words and "Cedar" in words

    # replace all matches does not treat Heading 2 + TOC entry as two editable matches.
    assert ACTIONS_BY_NAME["replace all matches"].make(doc, random.Random(0)) is None

    # delete a paragraph never picks adjacent TOC entries (returns None when no two non-index paragraphs are adjacent).
    assert ACTIONS_BY_NAME["delete a paragraph"].make(doc, random.Random(0)) is None

    # When two unique non-index paragraphs are adjacent, delete a paragraph skips the TOC and targets them.
    doc_adj = copy.deepcopy(doc)
    doc_adj["body"].append(_para("Daisy p6"))
    doc_adj["body_sections"] = (*doc["body_sections"], None)
    del_call = ACTIONS_BY_NAME["delete a paragraph"].make(doc_adj, random.Random(0))
    assert del_call is not None
    assert del_call.args["old_content"] == "Cedar p5\nDaisy p6"

    # add a paragraph at the start expects refusal when block 0 sits inside an index.
    start_call = ACTIONS_BY_NAME["add a paragraph at the start"].make(doc, random.Random(0))
    assert start_call is not None and start_call.expect_refused is True and start_call.allowed == Allowed()
    assert start_call.expect_code == "PROTECTED_SECTION"


def test_header_actions_expect_refusal_by_header_table_kind() -> None:
    """A formatted header table refuses a count or shape change; an unpreservable one refuses every replace."""
    set_header = ACTIONS_BY_NAME["set the header text"]
    put_table = ACTIONS_BY_NAME["put a table in the header"]

    def _doc(kind: str, rows: int, cols: int) -> dict[str, Any]:
        cells = [(f"{'ABC'[c]}{r + 1}", [_para("x")]) for r in range(rows) for c in range(cols)]
        doc = _snap(
            [_para("Body.")],
            header={"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_table("T1", rows, cols, cells)]}, "objects": {}},
        )
        doc["header_table_kinds"] = {"Standard/HeaderText": (kind,)}
        return doc

    # (kind, rows, cols) -> expected refusal of (plain text, 1x2 table).
    for kind, rows, cols, want_set, want_put in (
        ("plain", 2, 2, False, False),
        ("formatted", 1, 2, True, False),
        ("formatted", 2, 2, True, True),
        ("unpreservable", 1, 2, True, True),
    ):
        doc = _doc(kind, rows, cols)
        for action, refused in ((set_header, want_set), (put_table, want_put)):
            call = action.make(doc, random.Random(0))
            assert call is not None and call.expect_refused is refused, (kind, rows, cols, action.name)
            assert call.expect_code == ("OBJECT_IN_REPLACE_RANGE" if refused else "")


def test_delete_table_compares_other_parts_without_what_the_table_held() -> None:
    note_outside = ("Footnotes", "", [_para("Outside note", style="Footnote")])
    note_inside = ("Footnotes", "", [_para("Inside table note", style="Footnote")])
    table = _table("T1", 1, 2, [("A1", [_para("Cell")]), ("B1", [_para("Other")])])

    def snap(body: list[dict[str, Any]], notes: list[Any]) -> dict[str, Any]:
        return {**_snap(body, notes=notes), "anchor_blocks": EMPTY_ANCHORS}

    before = snap([_para("Body."), table], [note_outside, note_inside])
    asked: list[tuple[str, list[str]]] = []

    def without_cells(name: str, cells: list[str]) -> dict[str, Any]:
        asked.append((name, cells))
        return snap([_para("Body."), table], [note_outside])

    before["before_without_cells"] = without_cells
    call = ACTIONS_BY_NAME["delete the table"].make(before, random.Random(0))
    assert call is not None and asked == [("T1", ["A1", "B1"])]
    after = snap([_para("Body.")], [note_outside])
    assert call.landed(before, after)
    assert writer_differences(before, after, call.allowed) == []
    # A footnote outside the table that is gone still fails.
    assert writer_differences(before, snap([_para("Body.")], []), call.allowed) != []


def test_insert_table_in_cell_handles_trailing_empty_paragraphs() -> None:
    """insert a table in a cell accepts a nested table taking the place of a trailing empty paragraph while catching lost text."""
    for host_els, expected_prefix in (
        ([_para("")], []),
        ([_para(""), _para("")], [_para("")]),
        ([_para("Keep"), _para("")], [_para("Keep")]),
        ([_para("Keep")], [_para("Keep")]),
    ):
        before = _snap([_table("Host", 1, 1, [("A1", copy.deepcopy(host_els))])])
        call = ACTIONS_BY_NAME["insert a table in a cell"].make(before, random.Random(0))
        assert call is not None
        data = call.args["data"]
        nested = _table(
            "Inner",
            2,
            2,
            [
                ("A1", [_para(data[0][0])]),
                ("B1", [_para(data[0][1])]),
                ("A2", [_para(data[1][0])]),
                ("B2", [_para(data[1][1])]),
            ],
        )
        ok_after = _snap([_table("Host", 1, 1, [("A1", [*copy.deepcopy(expected_prefix), nested, _para("")])])])
        assert call.landed(before, ok_after)

        # Stray trailing text after the nested table still fails.
        stray_after = _snap([_table("Host", 1, 1, [("A1", [*copy.deepcopy(expected_prefix), nested, _para("Stray")])])])
        assert not call.landed(before, stray_after)

    # Dropping non-empty host text fails.
    non_empty_before = _snap([_table("Host", 1, 1, [("A1", [_para("MustKeep")])])])
    ne_call = ACTIONS_BY_NAME["insert a table in a cell"].make(non_empty_before, random.Random(0))
    assert ne_call is not None
    ne_data = ne_call.args["data"]
    ne_nested = _table(
        "Inner",
        2,
        2,
        [
            ("A1", [_para(ne_data[0][0])]),
            ("B1", [_para(ne_data[0][1])]),
            ("A2", [_para(ne_data[1][0])]),
            ("B2", [_para(ne_data[1][1])]),
        ],
    )
    dropped_host = _snap([_table("Host", 1, 1, [("A1", [ne_nested, _para("")])])])
    assert not ne_call.landed(non_empty_before, dropped_host)


def test_add_table_before_a_page_break_allows_one_empty_paragraph_behind_it() -> None:
    break_para = _para("Next page.", break_type="PAGE_BEFORE")
    doc = _snap([_para("Before the break."), break_para])
    call = next(
        call
        for seed in range(20)
        if (call := ACTIONS_BY_NAME["add a table"].make(doc, random.Random(seed))) is not None
        and call.args["old_content"] == "Before the break."
    )
    cells = re.findall(r"<td>([^<]+)</td>", call.args["content"])
    table = _table("T1", 2, 2, [(name, [_para(text)]) for name, text in zip(("A1", "B1", "A2", "B2"), cells)])

    for tail in ([], [_para("")]):
        assert call.landed(doc, _snap([_para("Before the break."), table, *tail, break_para]))
    assert not call.landed(doc, _snap([_para("Before the break."), table, _para("Stray"), break_para]))


def test_set_cell_leaves_cells_with_fields_out() -> None:
    merge = [("TextField", ("FieldMaster",), "Name", ())]
    doc = _snap([_table("T1", 1, 2, [("A1", [_para("«Name»", runs=merge)]), ("B1", [_para("plain")])])])
    picked = {
        ACTIONS_BY_NAME["set a cell"].make(doc, random.Random(seed)).args["cell"]  # type: ignore[union-attr]
        for seed in range(20)
    }
    assert picked == {"B1"}


def test_formula_cells_are_recalculated_and_take_no_nested_table() -> None:
    formula = {"ctype": "FORMULA"}
    cells = [("A1", [_para("1")]), ("B1", [_para("10")]), ("C1", [_para("label")])]
    doc = _snap([_table("T1", 1, 3, cells, cell_props={"B1": formula})])
    call = next(
        call
        for seed in range(20)
        if (call := ACTIONS_BY_NAME["set a cell"].make(doc, random.Random(seed))) is not None
        and call.args["cell"] == "A1"
    )
    new_text = call.args["text"]

    def after(total: str, label: str) -> dict[str, Any]:
        new_cells = [("A1", [_para(new_text)]), ("B1", [_para(total)]), ("C1", [_para(label)])]
        return _snap([_table("T1", 1, 3, new_cells, cell_props={"B1": formula})])

    assert call.landed(doc, after("24", "label"))
    assert not call.landed(doc, after("24", "changed"))

    nested_targets = {
        ACTIONS_BY_NAME["insert a table in a cell"].make(doc, random.Random(seed)).args["cell"]  # type: ignore[union-attr]
        for seed in range(30)
    }
    assert nested_targets == {"A1", "C1"}


def test_themed_style_update_lets_text_with_its_own_color_keep_it() -> None:
    doc = _themed_heading_doc()
    # Only "linked" (offsets 8-14) has a colour of its own, here the same one the style had.
    doc["own_color_chars"] = lambda: {0: frozenset(range(8, 15))}
    themed = (("CharColor", ACCENT1_RGB), ("CharColorTheme", THEME_ACCENT1))
    doc["body"][0]["runs"][1] = ("text", themed, "linked ")
    call = ACTIONS_BY_NAME["update a themed style color"].make(doc, random.Random(0))
    assert call is not None

    kept = copy.deepcopy(doc)
    kept["parts"]["styles"]["ParagraphStyles"]["Heading 1"].update(CharColor=0xC00000, CharColorTheme=-1)
    assert not call.landed(doc, kept), "the text without its own colour must take the new one"
    kept["body"][0]["runs"][0] = ("text", (("CharColor", 0xC00000),), "Charter ")
    assert call.landed(doc, kept)

    other_change = copy.deepcopy(kept)
    other_change["body"][0]["runs"][1] = ("text", (("CharColor", 0x123456),), "linked ")
    assert not call.landed(doc, other_change)


@pytest.mark.parametrize("axis", ["row", "column"])
def test_deleting_a_band_lets_its_total_follow(axis: str) -> None:
    names = ("A1", "A2", "A3") if axis == "row" else ("A1", "B1", "C1")
    formula = {names[2]: {"ctype": "FORMULA"}}
    shape = (3, 1) if axis == "row" else (1, 3)
    doc = _snap([_table("T1", *shape, [(n, [_para(t)]) for n, t in zip(names, ("1", "2", "3"))], cell_props=formula)])
    name = f"delete a {axis}"
    call = next(
        call
        for seed in range(30)
        if (call := ACTIONS_BY_NAME[name].make(doc, random.Random(seed))) is not None and call.args["index"] == 0
    )

    def after(first: str, total: str) -> dict[str, Any]:
        kept = names[:2]
        cells = [(kept[0], [_para(first)]), (kept[1], [_para(total)])]
        props = {kept[1]: {"ctype": "FORMULA"}}
        table = _table("T1", *((2, 1) if axis == "row" else (1, 2)), cells, cell_props=props)
        return _snap([table])

    assert call.landed(doc, after("2", "2"))
    assert not call.landed(doc, after("9", "2"))
