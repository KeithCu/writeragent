# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for sequence planning, partitioning, JSONL I/O, grouping, and summary in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.edit_checks.run import (
    SequenceRecord,
    format_record_line,
    format_summary,
    group_failures,
    load_jsonl,
    main,
    parse_action_names,
    partition_sequences,
    plan_sequences,
    replay_command,
    select_actions,
    write_jsonl,
)
from tests.edit_checks.writer_actions import ACTIONS


def test_plan_sequences_actions_each_pairs_and_area_filter() -> None:
    assert plan_sequences(actions_arg=" set a cell , insert a row ") == [["set a cell", "insert a row"]]

    each_all = plan_sequences(each=True)
    assert len(each_all) == len(ACTIONS)
    assert each_all[0] == [ACTIONS[0].name]

    table_actions = select_actions("tables")
    assert len(table_actions) == 7
    each_tables = plan_sequences(each=True, area="tables")
    assert each_tables == [[a.name] for a in table_actions]

    pairs_tables = plan_sequences(pairs=True, area="tables")
    assert len(pairs_tables) == len(table_actions) ** 2
    assert ["set a cell", "insert a row"] in pairs_tables
    assert ["insert a row", "set a cell"] in pairs_tables
    assert ["set a cell", "set a cell"] in pairs_tables


def test_plan_sequences_and_parse_validation_errors() -> None:
    with pytest.raises(ValueError, match="unknown action"):
        parse_action_names("set a cell,no such edit")
    with pytest.raises(ValueError, match="at least one"):
        parse_action_names(" , ")
    with pytest.raises(ValueError, match="unknown area"):
        select_actions("nonexistent")
    with pytest.raises(ValueError, match="exactly one"):
        plan_sequences(each=True, pairs=True)
    with pytest.raises(ValueError, match="cannot be combined"):
        plan_sequences(actions_arg="set a cell", area="tables")


def test_partition_sequences_round_robin_and_bounds() -> None:
    seqs = [["a"], ["b"], ["c"], ["d"], ["e"]]
    buckets = partition_sequences(seqs, workers=2)
    assert buckets == [[["a"], ["c"], ["e"]], [["b"], ["d"]]]
    assert partition_sequences([["a"], ["b"]], workers=5) == [[["a"]], [["b"]]]
    assert partition_sequences([], workers=2) == []
    with pytest.raises(ValueError, match=">= 1"):
        partition_sequences(seqs, workers=0)


def test_jsonl_roundtrip_and_skipped_by_rule_formatting(tmp_path: Path) -> None:
    records = [
        SequenceRecord(names=["set a cell", "insert a row"], failures=[], seconds=1.2345, skipped=[], seed=0),
        SequenceRecord(
            names=["delete the table", "set a cell"],
            failures=[],
            seconds=0.5,
            skipped=["set a cell"],
            seed=3,
        ),
        SequenceRecord(
            names=["add a comment"],
            failures=[{"check": "undo", "action": "add a comment", "details": "expected 1 undo step, got 2\nextra"}],
            seconds=0.9,
            skipped=[],
            seed=7,
        ),
    ]
    out_file = tmp_path / "results.jsonl"
    write_jsonl(out_file, records)
    loaded = load_jsonl(out_file)

    assert len(loaded) == 3
    assert loaded[0].seconds == 1.234
    assert not loaded[0].skipped_by_rule
    assert loaded[1].skipped_by_rule
    assert loaded[1].skipped == ["set a cell"]
    assert loaded[2].failures[0]["check"] == "undo"

    assert format_record_line(loaded[0]).startswith("PASS  set a cell, insert a row")
    skip_line = format_record_line(loaded[1])
    assert skip_line.startswith("SKIP  delete the table, set a cell")
    assert "skipped by rule: set a cell" in skip_line
    fail_line = format_record_line(loaded[2])
    assert fail_line.startswith("FAIL  add a comment")
    assert "[undo] add a comment: expected 1 undo step, got 2" in fail_line


def test_group_failures_picks_shortest_replay_and_summary_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [
        SequenceRecord(
            names=["set a cell", "add a comment"],
            failures=[{"check": "undo", "action": "add a comment", "details": "two steps"}],
            seconds=1.0,
            skipped=[],
            seed=0,
        ),
        SequenceRecord(
            names=["add a comment"],
            failures=[{"check": "undo", "action": "add a comment", "details": "two steps"}],
            seconds=0.5,
            skipped=[],
            seed=0,
        ),
        SequenceRecord(
            names=["insert a row", "delete a row"],
            failures=[{"check": "save", "action": "delete a row", "details": ".docx diff"}],
            seconds=0.8,
            skipped=[],
            seed=42,
        ),
    ]
    groups = group_failures(records)
    assert len(groups) == 2
    assert groups[0].check == "undo"
    assert groups[0].action == "add a comment"
    assert groups[0].count == 2
    assert groups[0].shortest_names == ("add a comment",)
    assert groups[1].check == "save"
    assert groups[1].shortest_names == ("insert a row", "delete a row")
    assert groups[1].shortest_seed == 42

    assert replay_command(["set a cell", "insert a row"]) == (
        'python tests/edit_checks/run.py --actions "set a cell,insert a row"'
    )
    assert replay_command(["insert a row", "delete a row"], seed=42) == (
        'python tests/edit_checks/run.py --actions "insert a row,delete a row" --seed 42'
    )

    jsonl_path = tmp_path / "run.jsonl"
    write_jsonl(jsonl_path, records)
    rc = main(["--summary", str(jsonl_path)])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    assert lines[0] == (
        'undo | add a comment | 2x | python tests/edit_checks/run.py --actions "add a comment"'
    )
    assert lines[1] == (
        'save | delete a row | 1x | python tests/edit_checks/run.py --actions "insert a row,delete a row" --seed 42'
    )

    clean_summary = format_summary([
        SequenceRecord(names=["set a cell"], failures=[], seconds=0.4, skipped=[]),
        SequenceRecord(names=["delete the table", "set a cell"], failures=[], seconds=0.4, skipped=["set a cell"]),
    ])
    assert clean_summary == "No failures (2 sequence(s), 1 skipped by rule)."
