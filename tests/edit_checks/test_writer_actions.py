# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python target picking and landed predicates in :mod:`tests.edit_checks.writer_actions`."""

from __future__ import annotations

import copy
import random
from collections.abc import Sequence
from typing import Any

import pytest

from tests.edit_checks.writer_actions import (
    ACTIONS,
    ACTIONS_BY_NAME,
    AREAS,
    Allowed,
    unique_word_candidates,
)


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
) -> dict[str, Any]:
    return {
        "table_name": name,
        "rows": rows,
        "cols": cols,
        "cell_names": tuple(cname for cname, _els in cells),
        "cells": [(cname, {}, els) for cname, els in cells],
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
        "redlines": 0,
    }
    parts.update(part_overrides)
    return {"body": body, "first_page_style": "Standard", "parts": parts}


def test_actions_registry_names_and_areas_are_unique() -> None:
    names = [act.name for act in ACTIONS]
    assert len(names) == len(set(names))
    assert len(ACTIONS_BY_NAME) == len(ACTIONS)
    assert set(AREAS) == {"text", "tables", "look", "header_footer", "notes"}


def test_targetless_actions_return_none() -> None:
    empty_doc = _snap(
        [],
        footer={"on": {"Standard": False}, "regions": {}},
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
        comments=[("Alice", "note", False, "survives term", True)],
    )
    words = [word for _idx, word in unique_word_candidates(doc)]
    assert words == ["Confidentiality", "today"]

    # A comment spanning two paragraphs protects words inside it and both paragraphs from rewrite/delete.
    multi_doc = _snap(
        [
            _para("Standard widget billing applies each quarter."),
            _para("Secondary inspection follows delivery."),
        ],
        comments=[("Al", "note", False, "widget billing applies each quarter.\nSecondary", True)],
    )
    multi_doc["get_content"] = lambda: {
        "status": "ok",
        "content": "<p>Standard widget billing applies each quarter.</p><p>Secondary inspection follows delivery.</p>",
    }
    multi_words = [word for _idx, word in unique_word_candidates(multi_doc)]
    assert multi_words == ["Standard", "inspection", "follows", "delivery"]
    assert ACTIONS_BY_NAME["rewrite one paragraph"].make(multi_doc, random.Random(0)) is None
    assert ACTIONS_BY_NAME["delete a paragraph"].make(multi_doc, random.Random(0)) is None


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
        comments=[("Alice", "note", False, "survives termination", True)],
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
