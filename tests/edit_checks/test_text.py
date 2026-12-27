# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer text edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.text import LEFT_OUT, TEXT_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot, sample_writer_snapshot_for, writer_differences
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


def _plain_para(text: str) -> dict:
    return {
        "text": text,
        "ParaStyleName": "Text body",
        "NumberingStyleName": "",
        "NumberingLevel": None,
        "ListLabelString": "",
        "PageDescName": None,
        "PageNumberOffset": None,
        "BreakType": "NONE",
        "runs": [("text", (), text)] if text else [],
        "anchored": [],
    }


def test_insert_beginning_and_end_reject_overwriting_existing_text() -> None:
    for name, index in (("insert text at the beginning", 0), ("insert text at the end", -1)):
        before, call = _call(name)
        overwritten = copy.deepcopy(before)
        overwritten["body"][index]["text"] = call.args["content"]
        overwritten["body"][index]["runs"] = [("text", (), call.args["content"])]
        assert call.landed(before, overwritten) is False
        inserted = copy.deepcopy(before)
        new_para = _plain_para(call.args["content"])
        if index == 0:
            inserted["body"].insert(0, new_para)
        else:
            inserted["body"].append(new_para)
        assert call.landed(before, inserted) is True


def _one_by_two_table(tok: str, *, one_cell: bool = False) -> dict:
    cells = [("A1", {}, [_plain_para(tok)])]
    if not one_cell:
        cells.append(("B1", {}, [_plain_para("B")]))
    return {
        "table_name": "Table1",
        "rows": 1,
        "cols": 1 if one_cell else 2,
        "cell_names": tuple(name for name, _p, _e in cells),
        "cells": cells,
    }


def test_insert_table_requires_the_whole_table() -> None:
    for name, at_end in (("insert a table at the beginning", False), ("insert a table at the end", True)):
        before, call = _call(name)
        tok = call.args["content"].split("<td>")[1].split("</td>")[0]
        full = copy.deepcopy(before)
        table = _one_by_two_table(tok)
        if at_end:
            full["body"].append(table)
            full["body"].append(_plain_para(""))
        else:
            full["body"].insert(0, table)
        assert call.landed(before, full) is True
        short = copy.deepcopy(before)
        bad = _one_by_two_table(tok, one_cell=True)
        if at_end:
            short["body"].append(bad)
            short["body"].append(_plain_para(""))
        else:
            short["body"].insert(0, bad)
        assert call.landed(before, short) is False


def test_anchor_span_accepts_a_block_between_the_phrases() -> None:
    before = sample_writer_snapshot()
    crimson = next(i for i, block in enumerate(before["body"]) if "cells" not in block and "crimson hardware" in block["text"])
    before["body"].insert(crimson + 1, _plain_para("Inserted between the span."))
    call = ACTIONS_BY_NAME["replace an anchor span inline"].make(before, random.Random(3))
    assert call is not None
    tok = call.args["content"]
    after = copy.deepcopy(before)
    start_text = before["body"][crimson]["text"]
    end_text = before["body"][crimson + 2]["text"]
    merged = start_text[: start_text.find("crimson")] + tok + end_text[end_text.find("portal") + len("portal") :]
    after["body"][crimson] = _plain_para(merged)
    del after["body"][crimson + 1 : crimson + 3]
    assert call.landed(before, after) is True
    assert writer_differences(before, after, call.allowed) == []
    assert ACTIONS_BY_NAME["search across paragraphs"].make(before, random.Random(3)) is None
    assert ACTIONS_BY_NAME["replace from the middle of one paragraph to the middle of another"].make(before, random.Random(3)) is None


def _replace_in_part(obj, phrase: str, tok: str):
    if isinstance(obj, dict):
        out = copy.deepcopy(obj)
        if phrase in str(out.get("text", "")):
            out["text"] = out["text"].replace(phrase, tok)
            out["runs"] = [("text", (), out["text"])]
            return out
        return {key: _replace_in_part(value, phrase, tok) for key, value in out.items()}
    if isinstance(obj, list):
        return [_replace_in_part(value, phrase, tok) for value in obj]
    if isinstance(obj, tuple):
        return tuple(_replace_in_part(value, phrase, tok) for value in obj)
    if isinstance(obj, str):
        return obj.replace(phrase, tok)
    return obj


def test_part_searches_check_the_whole_part() -> None:
    cases = (
        ("search in the header", "header", "Header Banner"),
        ("search in the footer", "footer", "Footer Notice"),
        ("search in a footnote", "notes", "thirty days"),
        ("search in a frame", "frames", "Frame caption"),
    )
    for name, part, phrase in cases:
        before, call = _call(name)
        tok = call.args["content"]
        after = copy.deepcopy(before)
        after["parts"][part] = _replace_in_part(before["parts"][part], phrase, tok)
        if part == "notes":
            # A note's mark in the body records the note's text.
            after["body"] = _replace_in_part(before["body"], phrase, tok)
        assert call.landed(before, after) is True, name

    before, call = _call("search in the header")
    before["parts"]["header"]["regions"]["Standard/HeaderTextFirst"] = [_plain_para("Other header")]
    tok = call.args["content"]
    deleted = copy.deepcopy(before)
    deleted["parts"]["header"] = _replace_in_part(before["parts"]["header"], "Header Banner", tok)
    deleted["parts"]["header"]["regions"].pop("Standard/HeaderTextFirst")
    assert call.landed(before, deleted) is False

    extra_para = copy.deepcopy(before)
    extra_para["parts"]["header"] = _replace_in_part(before["parts"]["header"], "Header Banner", tok)
    extra_para["parts"]["header"]["regions"]["Standard/HeaderText"].append(_plain_para("Extra header line."))
    assert call.landed(before, extra_para) is False

    before_note, note_call = _call("search in a footnote")
    extra_note = copy.deepcopy(before_note)
    extra_note["parts"]["notes"] = _replace_in_part(before_note["parts"]["notes"], "thirty days", note_call.args["content"])
    extra_note["parts"]["notes"].append(("Footnotes", "2", [_plain_para("Another note.")]))
    assert note_call.landed(before_note, extra_note) is False

    before_frame, frame_call = _call("search in a frame")
    changed_frame = copy.deepcopy(before_frame)
    changed_frame["parts"]["frames"] = _replace_in_part(before_frame["parts"]["frames"], "Frame caption", frame_call.args["content"])
    anchor, props, els = changed_frame["parts"]["frames"][0]
    changed_frame["parts"]["frames"][0] = (anchor, {**props, "Width": 9999}, els)
    assert frame_call.landed(before_frame, changed_frame) is False

    for name, part, phrase, run in (
        ("search in a footnote", "notes", "thirty days", ("Footnote", "Net thirty days from receipt.")),
        ("search in a frame", "frames", "Frame caption", None),
    ):
        before = sample_writer_snapshot()
        # The sample body already holds the footnote's mark, which records the note's text.
        idx = next(
            i
            for i, block in enumerate(before["body"])
            if "cells" not in block and (run in block["runs"] if run is not None else block["text"])
        )
        call = ACTIONS_BY_NAME[name].make(before, random.Random(3))
        assert call is not None, name
        tok = call.args["content"]
        good = copy.deepcopy(before)
        good["parts"][part] = _replace_in_part(before["parts"][part], phrase, tok)
        if run is not None:
            runs = good["body"][idx]["runs"]
            runs[runs.index(run)] = ("Footnote", run[1].replace(phrase, tok, 1))
        assert call.landed(before, good) is True, name
        wiped = copy.deepcopy(good)
        wiped["body"][idx] = _plain_para("WIPED")
        assert call.landed(before, wiped) is False, name


def test_formula_inserts_require_place_and_source() -> None:
    for name, formula in (("insert a TeX formula", "{ E = m c ^ 2 }"), ("insert a MathML formula", "x + 1")):
        before, call = _call(name)
        after = copy.deepcopy(before)
        after["body"].append(_plain_para(""))
        after["parts"]["formulas"] = (formula,)
        after["parts"]["embedded"] = [("at-para",)]
        assert call.landed(before, after) is True, name
        wrong = copy.deepcopy(after)
        wrong["parts"]["formulas"] = ("y + 2",)
        assert call.landed(before, wrong) is False
        start = copy.deepcopy(before)
        start["body"].insert(0, _plain_para(""))
        start["parts"]["formulas"] = (formula,)
        start["parts"]["embedded"] = [("at-para",)]
        assert call.landed(before, start) is False
        leftover = copy.deepcopy(after)
        leftover["body"][-1] = _plain_para("$E=mc^2$" if "TeX" in name else "x + 1")
        assert call.landed(before, leftover) is False
