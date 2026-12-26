# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer style edit-action makers."""

from __future__ import annotations

import copy
import random

from tests.edit_checks.styles import STYLE_ACTIONS
from tests.edit_checks.writer import sample_writer_snapshot
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME


def test_style_actions_are_registered() -> None:
    names = {action.name for action in STYLE_ACTIONS}
    assert "create a conditional paragraph style" in names
    assert "format character properties by selection" in names
    assert "import only missing styles" in names
    assert names <= set(ACTIONS_BY_NAME)


def test_style_create_returns_none_without_a_style_catalog() -> None:
    empty = {"body": [], "parts": {}}
    assert ACTIONS_BY_NAME["create a paragraph style"].make(empty, random.Random(0)) is None


def test_whole_doc_style_rejects_destroyed_paragraph_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["apply a paragraph style to the whole document"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    style = call.args["style"]
    after["body"][0]["ParaStyleName"] = style
    for idx in (1, 2, 3):
        after["body"][idx]["text"] = ""
        after["body"][idx]["runs"] = []
    assert call.landed(before, after) is False


def test_update_emphasis_rejects_destroyed_paragraph_text() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["update a character style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["CharacterStyles"]["Emphasis"]["CharColor"] = int(call.args["property_updates"]["CharColor"][1:], 16)
    for idx in (1, 2, 3):
        after["body"][idx]["text"] = ""
        after["body"][idx]["runs"] = []
    assert call.landed(before, after) is False


def test_create_style_rejects_missing_weight_and_recolored_heading() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["create a paragraph style"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    name = call.args["style"]
    after["parts"]["styles"]["ParagraphStyles"][name] = {"CharWeight": 100.0}
    after["parts"]["styles"]["ParagraphStyles"]["Heading 1"] = {
        **before["parts"]["styles"]["ParagraphStyles"]["Heading 1"],
        "CharColor": 0xFF0000,
    }
    after["body"][1]["ParaStyleName"] = "Standard"
    assert call.landed(before, after) is False


def test_import_missing_rejects_overwritten_heading() -> None:
    before = sample_writer_snapshot()
    call = ACTIONS_BY_NAME["import only missing styles"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["ParagraphStyles"]["AgentImported"] = {"CharWeight": 150.0}
    after["parts"]["styles"]["ParagraphStyles"]["Heading 3"] = {
        **before["parts"]["styles"]["ParagraphStyles"]["Heading 3"],
        "CharColor": 0xFF0000,
    }
    assert call.landed(before, after) is False


def test_clone_page_style_reads_used_standard_from_page_parts() -> None:
    before = sample_writer_snapshot()
    before["parts"]["styles"]["PageStyles"] = {}
    before["parts"]["page"]["styles"]["Standard"] = {"LeftMargin": 2000}
    before["parts"]["header"]["on"]["Standard"] = True
    before["parts"]["header"]["props"] = {"Standard": {"HeaderHeight": 500, "FirstIsShared": True}}
    before["parts"]["footer"]["on"]["Standard"] = True
    before["parts"]["footer"]["props"] = {"Standard": {"FooterHeight": 400}}
    call = ACTIONS_BY_NAME["clone a page style with its headers"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    after["parts"]["styles"]["PageStyles"][call.args["new_style"]] = {
        "LeftMargin": 2000,
        "HeaderIsOn": True,
        "HeaderHeight": 500,
        "FirstIsShared": True,
        "FooterIsOn": True,
        "FooterHeight": 400,
        "FollowStyle": call.args["new_style"],
    }
    assert call.landed(before, after) is True
    after["parts"]["styles"]["PageStyles"][call.args["new_style"]]["LeftMargin"] = 1000
    assert call.landed(before, after) is False


def test_reset_direct_formatting_rejects_colour_cleared_too() -> None:
    before = sample_writer_snapshot()
    crimson = next(b for b in before["body"] if "cells" not in b and "crimson" in b["text"])
    crimson["runs"] = [
        ("text", (), crimson["text"].split("crimson", 1)[0]),
        ("text", (("CharColor", 0xC00000), ("CharWeight", 150.0)), "crimson"),
        ("text", (), crimson["text"].split("crimson", 1)[1]),
    ]
    call = ACTIONS_BY_NAME["reset direct formatting"].make(before, random.Random(3))
    assert call is not None
    after = copy.deepcopy(before)
    target = next(b for b in after["body"] if "cells" not in b and "crimson" in b["text"])
    target["runs"] = [
        ("text", (), target["text"].split("crimson", 1)[0]),
        ("text", (("CharWeight", 100.0),), "crimson"),
        ("text", (), target["text"].split("crimson", 1)[1]),
    ]
    assert call.landed(before, after) is False
