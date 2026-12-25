# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer text edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.text import LEFT_OUT, TEXT_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot
from tests.edit_checks.writer_catalog import ACTIONS, ACTIONS_BY_NAME, LEFT_OUT as CATALOG_LEFT_OUT


def test_text_actions_are_registered_and_left_out_drawing_shape() -> None:
    names = {action.name for action in TEXT_ACTIONS}
    assert "replace the full document starting with a paragraph" in names
    assert "insert blocks at the beginning" in names
    assert names <= set(ACTIONS_BY_NAME)
    assert "search in a drawing shape" in LEFT_OUT
    assert "full_document starting with a table" not in LEFT_OUT
    assert "full_document starting with a section" not in LEFT_OUT


def test_text_actions_return_none_without_a_body() -> None:
    empty = {"body": [], "parts": {"notes": [], "header": {"regions": {}}, "footer": {"regions": {}}, "frames": [], "shapes": (), "graphics": [], "embedded": [], "bookmarks": {}}}
    rng = random.Random(0)
    assert ACTIONS_BY_NAME["insert text at the end"].make(empty, rng) is None
    assert ACTIONS_BY_NAME["replace the full document starting with a paragraph"].make(empty, rng) is None


def test_left_out_kinds_have_no_action() -> None:
    action_names = {action.name for action in ACTIONS}
    overlap = action_names & set(CATALOG_LEFT_OUT)
    assert not overlap, overlap


def _call(name: str, seed: int = 3):
    view = sample_writer_snapshot()
    call = ACTIONS_BY_NAME[name].make(view, random.Random(seed))
    assert call is not None, name
    return view, call


def test_insert_blocks_at_beginning_rejects_block_put_at_end() -> None:
    before, call = _call("insert blocks at the beginning")
    after = copy.deepcopy(before)
    token_para = copy.deepcopy(before["body"][0])
    token_para["text"] = "wrong place"
    token_para["runs"] = [("text", (), "wrong place")]
    after["body"].append(token_para)
    assert call.landed(before, after) is False


def test_insert_before_quarterly_rejects_overwritten_paragraph() -> None:
    before, call = _call("add a paragraph before")
    after = copy.deepcopy(before)
    # Overwrite paragraph 5 instead of inserting before the chosen anchor.
    after["body"][5]["text"] = "Tok9999"
    after["body"][5]["runs"] = [("text", (), "Tok9999")]
    assert ACTIONS_BY_NAME["insert text at the beginning"].make(before, random.Random(3)).landed(before, after) is False


def test_occurrence_rejects_first_match_when_second_was_requested() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["search by occurrence"].make(before, random.Random(0))
    assert call is not None
    if call.args.get("occurrence") != 1:
        call = ACTIONS_BY_NAME["search by occurrence"].make(before, random.Random(1))
    assert call is not None and call.args["occurrence"] == 1
    after = copy.deepcopy(before)
    tok = call.args["content"]
    first = next(i for i, b in enumerate(after["body"]) if "cells" not in b and "widget" in b["text"])
    after["body"][first]["text"] = after["body"][first]["text"].replace("widget", tok, 1)
    assert call.landed(before, after) is False


def test_search_in_table_cell_rejects_body_paragraph_overwrite() -> None:
    before, call = _call("search in a table cell")
    after = copy.deepcopy(before)
    after["body"][1]["text"] = call.args["content"]
    after["body"][1]["runs"] = [("text", (), call.args["content"])]
    assert call.landed(before, after) is False
