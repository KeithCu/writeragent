# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.two_ways`: planted faults in hand-made snapshots."""

from __future__ import annotations

import copy
from typing import Any

from tests.edit_checks import two_ways
from tests.edit_checks.run import replay_command
from tests.edit_checks.writer import sample_writer_snapshot

_BOLD_LOOK = (("CharWeight", 150.0),)


def _para(text: str, *, look: tuple[Any, ...] = (), style: str = "Standard", level: int = 0) -> dict[str, Any]:
    para = copy.deepcopy(sample_writer_snapshot()["body"][3])
    para.update(text=text, ParaStyleName=style, NumberingLevel=level, ParaAdjust=3, runs=[("text", look, text)])
    return para


def _snapshot(body: list[dict[str, Any]]) -> two_ways.Outcome:
    snap = sample_writer_snapshot()
    snap["body"] = body
    snap["body_sections"] = (None,) * len(body)
    return two_ways.Outcome(snap=snap)


def test_rules_catch_bold_dropped_next_to_a_heading() -> None:
    """Rules 1 and 2 both report new text that lost its bold because its neighbor is a heading."""

    def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
        call = variant.calls[0]
        # The planted fault: nothing added before a heading keeps its bold.
        dropped = call["position"] == "before" and "Heading 1" in variant.looks
        look = () if dropped else _BOLD_LOOK
        new = _para("Oscar Papa Quebec", look=look)
        new["runs"] = [("text", (), "Oscar "), ("text", look, "Papa"), ("text", (("CharPosture", "ITALIC"),), " Quebec")]
        return _snapshot([_para("Alpha"), _para("Bravo", style="Heading 1"), new, _para("Charlie", style="Heading 1")])

    rule1 = two_ways.check_case(two_ways.CASES["rule1/after-bravo/Heading 1/centered"], run_variant)
    assert len(rule1) == 1 and "body[2].runs" in rule1[0].details
    rule2 = two_ways.check_case(two_ways.CASES["rule2/before/Heading 1/centered"], run_variant)
    assert len(rule2) == 1 and "'Papa' lacks bold" in rule2[0].details
    assert not two_ways.check_case(two_ways.CASES["rule2/after/Heading 1/centered"], run_variant)


def test_rule3_catches_list_level_changed_in_a_table_cell() -> None:
    def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
        # The planted fault: a list item added in a table cell gets the next level.
        level = 1 if variant.place == "table_cell" else 0
        blocks = [_para("Lead"), _para("India item", level=level), _para("Tail")]
        if variant.place == "body":
            return _snapshot(blocks)
        cell = {"cells": [("A1", {}, blocks)], "rows": 1, "cols": 1, "table_name": "T"}
        return _snapshot([cell])

    failures = two_ways.check_case(two_ways.CASES["rule3/table_cell/replace/bullet list"], run_variant)
    assert len(failures) == 1 and "NumberingLevel: 0 -> 1" in failures[0].details


def test_only_a_planned_refusal_passes() -> None:
    def refuse_in_cell(code: str) -> two_ways.RunVariant:
        def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
            if variant.place == "table_cell":
                return two_ways.Outcome(code=code, message="no")
            return _snapshot([_para("Lead"), _para("Tail")])

        return run_variant

    case = two_ways.CASES["rule3/table_cell/after/table"]
    assert not two_ways.check_case(case, refuse_in_cell("TABLE_INSERT_FAILED"))
    assert not two_ways.check_case(case, refuse_in_cell("INVALID_PARAM"))
    assert two_ways.check_case(case, refuse_in_cell("OBJECT_IN_REPLACE_RANGE"))
    replace = two_ways.CASES["rule3/table_cell/replace/paragraph"]
    assert two_ways.check_case(replace, refuse_in_cell("INVALID_PARAM"))


def test_known_failures_name_cases_and_a_case_replays_alone() -> None:
    assert {case_id for case_id, _check in two_ways.KNOWN_FAILURES} <= set(two_ways.CASES)
    assert replay_command(["rule2/before/Heading 1/centered"]) == (
        "python tests/edit_checks/run.py --two-ways --case 'rule2/before/Heading 1/centered'"
    )
