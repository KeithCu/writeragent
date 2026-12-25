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

from tests.edit_checks.writer_actions import (
    ACTIONS,
    ACTIONS_BY_NAME,
    AREAS,
    Allowed,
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
        "header": {"on": {"Standard": True}, "regions": {"Standard/HeaderText": [_para("Header Text")]}},
        "footer": {"on": {"Standard": True}, "regions": {"Standard/FooterText": [_para("Footer Notice")]}},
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


def test_rewrite_paragraph_edits_html_text_not_tag_attributes() -> None:
    view = _snap([_para("Charter alpha summary here.")])
    view["get_content"] = lambda: {
        "status": "ok",
        "content": '<p data-lo-style="Text body" class="Charter">Charter alpha summary here.</p>',
    }
    call = ACTIONS_BY_NAME["rewrite one paragraph"].make(view, random.Random(0))
    assert call is not None
    assert 'class="Charter"' in call.args["content"]
    assert call.args["old_content"] == "Charter alpha summary here."

    after = copy.deepcopy(view)
    new_text = call.args["content"].split(">", 1)[1].rsplit("<", 1)[0]
    after["body"][0]["text"] = new_text
    assert call.landed(view, after)


def test_replace_all_matches_counts_only_clean_repeated_body_words() -> None:
    doc = _snap(
        [
            _para("First widget line."),
            _para("Second widget line."),
            _para("Unique third line."),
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


def test_format_word_directly_skips_already_formatted_and_checks_landed() -> None:
    already = _snap([
        _para(
            "Crimson",
            runs=[("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), "Crimson")],
        )
    ])
    assert ACTIONS_BY_NAME["format a word directly"].make(already, random.Random(0)) is None

    plain = _snap([_para("Crimson banner")])
    call = ACTIONS_BY_NAME["format a word directly"].make(plain, random.Random(0))
    assert call is not None
    word = call.args["old_content"]
    after_ok = copy.deepcopy(plain)
    after_ok["body"][0]["runs"] = [("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), word)]
    assert call.landed(plain, after_ok)
    assert not call.landed(plain, plain)


def test_delete_paragraph_skips_lists_and_builds_cross_paragraph_call() -> None:
    only_lists = _snap([
        _para("Bullet one", numbering_style="List 1"),
        _para("Bullet two", numbering_style="List 1"),
    ])
    assert ACTIONS_BY_NAME["delete a paragraph"].make(only_lists, random.Random(0)) is None

    two_plain = _snap([_para("First plain line."), _para("Second plain line.")])
    call = ACTIONS_BY_NAME["delete a paragraph"].make(two_plain, random.Random(0))
    assert call is not None
    assert call.args["old_content"] == "First plain line.\nSecond plain line."
    assert call.args["content"] == "First plain line."
    assert call.allowed == Allowed(removed=1)
    assert call.landed(two_plain, _snap([_para("First plain line.")]))
