# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer text edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.text import LEFT_OUT, TEXT_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot, sample_writer_snapshot_for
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
    token_para["text"] = call.args["content"].removeprefix("<p>").removesuffix("</p>")
    token_para["runs"] = [("text", (), token_para["text"])]
    after["body"].append(token_para)
    assert call.landed(before, after) is False


def test_insert_before_quarterly_rejects_overwritten_paragraph() -> None:
    before, call = _call("insert text at the beginning")
    after = copy.deepcopy(before)
    # Overwrite paragraph 5 instead of inserting the call's own text at the beginning.
    after["body"][5]["text"] = call.args["content"]
    after["body"][5]["runs"] = [("text", (), call.args["content"])]
    assert call.landed(before, after) is False


def test_full_document_rejects_leftover_table() -> None:
    before = sample_writer_snapshot_for("replace the full document starting with a table")
    call = ACTIONS_BY_NAME["replace the full document starting with a table"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    new_para = copy.deepcopy(before["body"][1])
    new_para["text"] = call.args["content"].removeprefix("<p>").removesuffix("</p>")
    new_para["runs"] = [("text", (), new_para["text"])]
    after["body"] = [new_para, before["body"][0]]
    after["parts"]["sections"] = []
    assert call.landed(before, after) is False


def test_full_document_returns_none_on_protected_basic_sample() -> None:
    view = sample_writer_snapshot()
    assert ACTIONS_BY_NAME["replace the full document starting with a paragraph"].make(view, random.Random(0)) is None
    assert ACTIONS_BY_NAME["insert text at the beginning into an empty paragraph"].make(view, random.Random(0)) is None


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


def test_search_inline_html_rejects_replacement_without_bold() -> None:
    before, call = _call("search inline HTML")
    after = copy.deepcopy(before)
    word = call.args["old_content"]
    tok = call.args["content"].removeprefix("<b>").removesuffix("</b>")
    idx = next(i for i, b in enumerate(after["body"]) if "cells" not in b and word in b["text"])
    after["body"][idx]["text"] = after["body"][idx]["text"].replace(word, tok, 1)
    after["body"][idx]["runs"] = [("text", (), after["body"][idx]["text"])]
    assert call.landed(before, after) is False


def test_heading_link_accepts_url_split_across_runs() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["change a heading link target"].make(before, random.Random(0))
    assert call is not None
    after = copy.deepcopy(before)
    idx = next(i for i, b in enumerate(after["body"]) if "cells" not in b and "milestones heading" in b["text"])
    url = call.args["hyperlink_url"]
    after["body"][idx]["runs"] = [
        ("text", (), "See "),
        ("text", (("HyperLinkURL", url),), "milestones"),
        ("text", (("HyperLinkURL", url),), " "),
        ("text", (("HyperLinkURL", url),), "heading"),
        ("text", (), " link."),
    ]
    assert call.landed(before, after) is True
    after["body"][idx]["runs"][2] = ("text", (), " ")
    assert call.landed(before, after) is False


def test_search_in_table_cell_rejects_body_paragraph_overwrite() -> None:
    before, call = _call("search in a table cell")
    after = copy.deepcopy(before)
    after["body"][1]["text"] = call.args["content"]
    after["body"][1]["runs"] = [("text", (), call.args["content"])]
    assert call.landed(before, after) is False
