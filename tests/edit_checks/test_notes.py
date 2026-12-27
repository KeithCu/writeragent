# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the landed checks and target picking in :mod:`tests.edit_checks.notes`."""

from __future__ import annotations

from typing import Any

import pytest

from tests.edit_checks.part_fakes import index_of, pair, wipe

_WRONG_FIELD = ("TextField", ("WordCount",), "7", ())


@pytest.mark.parametrize("name", ["insert a field at a position", "insert a field in place of text"])
def test_field_insert_rejects_a_wiped_paragraph_and_accepts_the_field(name: str) -> None:
    before, after, call = pair(name)
    field = call.args["field"]
    if "old_content" in call.args:
        word = call.args["old_content"]
        idx = index_of(before, word)
        text = before["body"][idx]["text"]
        start = text.index(word)
        head, tail = text[:start], text[start + len(word) :]
    else:
        idx = {"beginning": 0, "end": len(before["body"]) - 1}.get(call.args["target"], 0)
        text = before["body"][idx]["text"]
        head, tail = ("", text) if call.args["target"] == "beginning" else (text, "")
    if call.args["target"] != "selection":
        good = {
            **before["body"][idx],
            "text": f"{head}\x00field:{field}\x00{tail}",
            "runs": [("text", (), head), ("TextField", (field,), None, ()), ("text", (), tail)],
        }
        after["body"][idx] = good
        assert call.landed(before, after)
    wipe(after, idx, _WRONG_FIELD)
    assert not call.landed(before, after)


def test_index_mark_rejects_a_wrong_entry_and_a_wiped_paragraph() -> None:
    before, after, call = pair("add an alphabetical index mark")
    idx = index_of(before, call.args["old_content"])
    mark = (idx, before["body"][idx]["text"], call.args["text"])
    after["parts"]["index_marks"] = (mark,)
    assert call.landed(before, after)

    after["parts"]["index_marks"] = ((idx, mark[1], "WRONG ENTRY"),)
    assert not call.landed(before, after)
    after["parts"]["index_marks"] = (mark,)
    wipe(after, 3)
    assert not call.landed(before, after)


def test_footnote_delete_rejects_a_wiped_paragraph() -> None:
    before, after, call = pair("delete a footnote")
    idx = index_of(before, "Payment terms")
    after["body"][idx] = {
        **before["body"][idx],
        "text": before["body"][idx]["text"].replace("\x00fn\x00", ""),
        "runs": [run for run in before["body"][idx]["runs"] if run[0] == "text"],
    }
    after["parts"]["notes"] = after["parts"]["notes"][1:]
    assert call.landed(before, after)
    wipe(after, idx)
    assert not call.landed(before, after)


def test_endnote_insert_rejects_lost_style_and_runs() -> None:
    before, after, call = pair("add an endnote")
    word, text = call.args["insert_after"], call.args["text"]
    idx = index_of(before, word)
    after["body"][idx] = {
        **before["body"][idx],
        "text": before["body"][idx]["text"].replace(word, f"{word}\x00fn\x00", 1),
        "ParaStyleName": "Title",
        "runs": [],
    }
    after["parts"]["notes"] = [*after["parts"]["notes"], ("Endnotes", "", [{"text": text}])]
    assert not call.landed(before, after)


def test_index_create_needs_the_new_kind_and_title() -> None:
    before, after, call = pair("create a toc index")
    after["parts"]["index_list"] = (*before["parts"]["index_list"], ("toc", "Some other title"))
    assert not call.landed(before, after)
    after["parts"]["index_list"] = (*before["parts"]["index_list"], ("toc", call.args["title"]))
    assert call.landed(before, after)


@pytest.mark.parametrize(
    ("name", "lists"),
    [
        ("update the indexes", ()),
        ("delete a contents row", (("toc", "One"), ("toc", "Two"))),
        ("insert a contents row end", (("toc", "One"), ("toc", "Two"))),
        ("change a contents row's text", ()),
    ],
)
def test_contents_edits_need_a_usable_contents_list(name: str, lists: tuple[Any, ...]) -> None:
    before, _after, call = pair(name, prep=lambda snap: snap["parts"].update(index_list=lists))
    assert call is None, name


def test_contents_link_needs_another_heading() -> None:
    def one_heading(snap: Any) -> None:
        keep = [
            i
            for i, block in enumerate(snap["body"])
            if not (block.get("ParaStyleName", "").startswith("Heading") and block["text"] != "Quarterly Project Charter")
        ]
        snap["body"] = [snap["body"][i] for i in keep]
        snap["body_sections"] = tuple(snap["body_sections"][i] for i in keep)

    assert pair("change a contents row's link", prep=one_heading)[2] is None


def test_bookmark_edits_prefer_the_bookmark_an_earlier_edit_made() -> None:
    def add(snap: Any) -> None:
        snap["parts"]["bookmarks"]["Clause 4"] = (False, "")

    assert pair("rename a bookmark", prep=add)[2].args["old_name"] == "Clause 4"
    assert pair("delete a bookmark", prep=add)[2].args["name"] == "Clause 4"
    assert pair("delete a bookmark")[2].args["name"] == "MarkerAnchor"


def _page_field(snap: Any) -> None:
    block = snap["body"][3]
    block["text"] += "\x00field:PageNumber\x00"
    block["runs"] = [*block["runs"], ("TextField", ("PageNumber",), None, ())]


def test_field_delete_rejects_damage_and_accepts_the_deletion() -> None:
    before, after, call = pair("delete a field", prep=_page_field)
    after["body"][3] = {
        **before["body"][3],
        "text": before["body"][3]["text"].replace("\x00field:PageNumber\x00", ""),
        "runs": before["body"][3]["runs"][:-1],
    }
    before["fields"] = []
    assert call.landed(before, after)
    after["parts"]["header"]["regions"] = {}
    assert not call.landed(before, after)
    after["parts"]["header"] = before["parts"]["header"]
    wipe(after, 3)
    assert not call.landed(before, after)


def test_field_delete_counts_a_repeated_footer_once() -> None:
    def shared_footer_field(snap: Any) -> None:
        regions = snap["parts"]["footer"]["regions"]
        block = regions["Standard/FooterText"][0]
        block["text"] += " \x00field:PageNumber\x00"
        block["runs"] = [("text", (), block["text"].split("\x00")[0]), ("TextField", ("PageNumber",), None, ())]
        regions["Standard/FooterTextFirst"] = [dict(block)]

    before, after, call = pair("delete a field", prep=shared_footer_field)
    block = before["parts"]["footer"]["regions"]["Standard/FooterText"][0]
    text = block["text"].split(" \x00")[0]
    gone = {**block, "text": text, "runs": [("text", (), text)]}
    regions = after["parts"]["footer"]["regions"]
    regions["Standard/FooterText"] = [gone]
    regions["Standard/FooterTextFirst"] = [dict(gone)]
    before["fields"] = []
    assert call.landed(before, after)


def test_field_delete_rejects_deleting_the_other_field() -> None:
    footer = {"id": 1, "content": "1", "location": "footer (page style 'Standard')"}
    body = {"id": 2, "content": "Ada", "location": "body"}

    def two_fields(snap: Any) -> None:
        _page_field(snap)
        snap["fields"] = [footer, body]

    before, after, call = pair("delete a field", prep=two_fields)
    assert call.args == {"ids": [2]}
    after["body"][3] = {
        **before["body"][3],
        "text": before["body"][3]["text"].replace("\x00field:PageNumber\x00", ""),
        "runs": before["body"][3]["runs"][:-1],
    }
    before["fields"] = [{**body, "id": 1}]
    assert not call.landed(before, after)
    before["fields"] = [footer]
    assert call.landed(before, after)


def _leading_table(snap: Any) -> None:
    idx = next(i for i, block in enumerate(snap["body"]) if "cells" in block)
    snap["body"] = [snap["body"][idx], *snap["body"][:idx], *snap["body"][idx + 1 :]]
    sections = snap["body_sections"]
    snap["body_sections"] = (sections[idx], *sections[:idx], *sections[idx + 1 :])


@pytest.mark.parametrize("name", ["insert a field at a position", "add a bibliography index mark"])
@pytest.mark.parametrize(
    ("prep", "bad"),
    [(_leading_table, "beginning"), (lambda snap: snap.update(body_sections=(*snap["body_sections"][:-1], "<index>")), "end")],
)
def test_inserts_skip_an_edge_the_tools_write_around(name: str, prep: Any, bad: str) -> None:
    calls = [pair(name, seed, prep=prep)[2] for seed in range(30)]
    drawn = {call.args["target"] for call in calls if call is not None}
    assert drawn and bad not in drawn
