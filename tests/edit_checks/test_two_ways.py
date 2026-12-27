# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.two_ways`: planted faults in hand-made snapshots."""

from __future__ import annotations

import copy
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks import run, two_ways
from tests.edit_checks.run import replay_command
from tests.edit_checks.writer import sample_writer_snapshot

_BOLD_LOOK = (("CharWeight", 150.0),)


def _para(
    text: str, *, look: tuple[Any, ...] = (), style: str = "Standard", level: int = 0, numbering: str = ""
) -> dict[str, Any]:
    para = copy.deepcopy(sample_writer_snapshot()["body"][3])
    para.update(text=text, ParaStyleName=style, NumberingLevel=level, NumberingStyleName=numbering, ParaAdjust=3)
    para["runs"] = [("text", look, text)]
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
        items = [_para(text, level=level, numbering="List 1") for text in ("India item", "Juliet item")]
        blocks = [_para("Lead"), *items, _para("Tail")]
        if variant.place == "body":
            return _snapshot(blocks)
        cell = {"cells": [("A1", {}, blocks)], "rows": 1, "cols": 1, "table_name": "T"}
        return _snapshot([cell])

    failures = two_ways.check_case(two_ways.CASES["rule3/table_cell/replace/bullet list"], run_variant)
    assert len(failures) == 1 and "NumberingLevel: 0 -> 1" in failures[0].details


def _rule3_problems(case_id: str, body: list[str], cell: list[str]) -> str:
    """The details of rule 3 case *case_id* when the body and the table cell hold paragraphs with these texts."""

    def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
        if variant.place == "body":
            return _snapshot([_para(text) for text in body])
        table = {"cells": [("A1", {}, [_para(text) for text in cell])], "rows": 1, "cols": 1, "table_name": "T"}
        return _snapshot([table])

    failures = two_ways.check_case(two_ways.CASES[case_id], run_variant)
    return "".join(failure.details for failure in failures)


def test_rule3_reports_a_target_that_adding_after_removed() -> None:
    def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
        kept = ["Lead", "Target", "Delta words", "Tail"]
        texts = kept if variant.place == "body" else ["Lead", "Delta words", "Tail"]
        snap = _snapshot([_para(text) for text in texts])
        if variant.place == "section":
            assert snap.snap is not None
            snap.snap["body_sections"] = ("S",) * len(texts)
        return snap

    failures = two_ways.check_case(two_ways.CASES["rule3/section/after/paragraph"], run_variant)
    assert len(failures) == 1 and failures[0].details.startswith("section: Target is not directly after Lead")


@pytest.mark.parametrize(
    ("texts", "problem"),
    [
        (["Lead", "Tail"], "'Delta' is in 0 paragraphs"),
        (["junk"], "Lead or Tail paragraph is gone"),
        (["Lead", "Target", "Delta words", "Tail"], "Target is still there after replace"),
    ],
)
def test_rule3_reports_a_replace_that_is_wrong_in_the_same_way_on_both_sides(texts: list[str], problem: str) -> None:
    assert problem in _rule3_problems("rule3/table_cell/replace/paragraph", texts, texts)
    assert not _rule3_problems(
        "rule3/table_cell/replace/paragraph", ["Lead", "Delta words", "Tail"], ["Lead", "Delta words", "Tail"]
    )


def test_summary_and_filter_use_the_two_ways_known_list() -> None:
    case_id = "rule2/before/Heading 1/centered"
    failure = {"check": "neighbours", "action": case_id, "details": "'Papa' lacks bold=True"}
    record = run.SequenceRecord(names=[case_id], failures=[failure], seconds=1.0, skipped=[])
    with patch.dict(two_ways.KNOWN_FAILURES, {(case_id, "neighbours"): "an open bug"}):
        filtered, omitted = run.filter_known_failures([record])
    assert omitted == 1 and not filtered[0].failures


@pytest.mark.parametrize("extra", [[], ["--known"]])
def test_run_names_a_known_case_that_passes(extra: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    case_id = "rule2/before/Heading 1/centered"
    record = run.SequenceRecord(names=[case_id], failures=[], seconds=1.0, skipped=[])
    known = patch.dict(two_ways.KNOWN_FAILURES, {(case_id, "neighbours"): "an open bug"})
    with known, patch.object(run, "run_two_ways", return_value=([record], 0)):
        assert run.main(["--two-ways", "--case", case_id, *extra]) == 0
    assert f"remove it from KNOWN_FAILURES: {case_id}" in capsys.readouterr().out


def test_run_rejects_a_seed_with_two_ways() -> None:
    with patch.object(run, "run_two_ways", return_value=([], 0)), pytest.raises(SystemExit):
        run.main(["--two-ways", "--seed", "7"])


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
