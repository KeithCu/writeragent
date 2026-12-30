# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for sequence planning, partitioning, JSONL I/O, grouping, and summary in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

from com.sun.star.lang import DisposedException
import pytest

import plugin
import plugin.framework.config as config_mod
from scripts import lo_kill
from scripts.uno_parallel import WorkerResult, WorkerSpec
from tests.edit_checks import two_ways
from tests.edit_checks.core import Failure
from tests.edit_checks.recipes import RECIPES, Recipe, parse_recipe_spec
from tests.edit_checks.run import (
    TARGETS,
    VALID_TAGS,
    DocSession,
    SequenceRecord,
    _collect_setup_calls,
    _format_exception_details,
    _run_worker,
    discover_files,
    filter_known_failures,
    format_record_line,
    known_table_for_each,
    format_summary,
    group_failures,
    group_file_failures,
    load_jsonl,
    load_sequence_list,
    main,
    parse_action_names,
    partition_sequences,
    plan_sequences,
    property_kind,
    property_kinds,
    reconcile_file_worker_results,
    reconcile_worker_results,
    replay_command,
    resolve_recipes,
    run_file_sequences,
    run_files_in_session,
    run_sequences,
    select_actions,
    snapshot_tags,
    tag_failure_counts,
    validate_tag,
    write_jsonl,
)
from tests.edit_checks.writer import sample_writer_snapshot
from tests.edit_checks.writer_catalog import ACTIONS


def test_plan_sequences_actions_each_pairs_and_area_filter() -> None:
    assert plan_sequences(actions_arg=" set a cell , insert a row ") == [["set a cell", "insert a row"]]

    each_all = plan_sequences(each=True)
    assert len(each_all) == len(ACTIONS)
    assert each_all[0] == [ACTIONS[0].name]

    table_actions = select_actions("tables")
    assert len(table_actions) == 28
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


def test_jsonl_roundtrip_and_skipped_not_run_formatting(tmp_path: Path) -> None:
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
        SequenceRecord(names=["delete a row"], failures=[], seconds=0.0, skipped=[], seed=0, not_run=True),
    ]
    out_file = tmp_path / "results.jsonl"
    write_jsonl(out_file, records)
    loaded = load_jsonl(out_file)

    assert len(loaded) == 4
    assert loaded[0].seconds == 1.234
    assert loaded[0].skipped == []
    assert loaded[1].skipped == ["set a cell"]
    assert loaded[2].failures[0]["check"] == "undo"
    assert loaded[3].not_run is True

    assert format_record_line(loaded[0]).startswith("PASS  set a cell, insert a row")
    partly_skipped_line = format_record_line(loaded[1])
    assert partly_skipped_line.startswith("PASS  delete the table, set a cell")
    assert "skipped by rule: set a cell" in partly_skipped_line
    fail_line = format_record_line(loaded[2])
    assert fail_line.startswith("FAIL  add a comment")
    assert "[undo] add a comment: expected 1 undo step, got 2" in fail_line
    assert format_record_line(loaded[3]) == "NOT_RUN  delete a row"


def test_load_jsonl_stops_at_unterminated_last_line_and_rejects_bad_terminated_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec = SequenceRecord(names=["set a cell"], failures=[], seconds=0.5, skipped=[], seed=1)
    good_line = (rec.to_json_line() + "\n").encode("utf-8")

    # Cut inside JSON text without a trailing newline: returns the earlier complete record and warns on stderr.
    cut_json = tmp_path / "cut_json.jsonl"
    cut_json.write_bytes(good_line + b'{"names": ["insert a row"], "fail')
    loaded = load_jsonl(cut_json)
    assert len(loaded) == 1
    assert loaded[0].names == ["set a cell"]
    assert str(cut_json) in capsys.readouterr().err

    # Cut inside a multi-byte UTF-8 character without a trailing newline: stops cleanly without UnicodeDecodeError.
    cut_utf8 = tmp_path / "cut_utf8.jsonl"
    cut_utf8.write_bytes(good_line + '{"names": ["café'.encode("utf-8")[:-1])
    loaded_utf8 = load_jsonl(cut_utf8)
    assert len(loaded_utf8) == 1
    assert loaded_utf8[0].names == ["set a cell"]
    assert str(cut_utf8) in capsys.readouterr().err

    # A malformed line that ends with a newline still raises.
    bad_line = tmp_path / "bad_line.jsonl"
    bad_line.write_bytes(good_line + b'{"names": ["broken"\n')
    with pytest.raises(json.JSONDecodeError):
        load_jsonl(bad_line)


def test_dead_worker_reconcile_and_interrupt_preserves_out_file(tmp_path: Path) -> None:
    seqs = [["set a cell"], ["insert a row"], ["delete a row"]]
    jobs = [(seq, None, 2) for seq in seqs]
    buckets = [jobs]
    done = [SequenceRecord(names=["set a cell"], failures=[], seconds=0.5, skipped=[], seed=2)]

    # Dead worker: first unfinished sequence becomes a worker failure, rest are marked not_run.
    reconciled = reconcile_worker_results(jobs, buckets, [done], [1], interrupted=False)
    assert len(reconciled) == 3
    assert reconciled[0].names == ["set a cell"] and not reconciled[0].failures
    assert reconciled[1].names == ["insert a row"]
    assert reconciled[1].failures[0]["check"] == "worker"
    assert reconciled[1].failures[0]["action"] == "insert a row"
    assert reconciled[2].names == ["delete a row"] and reconciled[2].not_run is True

    summary = format_summary(reconciled)
    assert 'worker | insert a row | 1x | python tests/edit_checks/run.py --actions "insert a row" --seed 2' in summary
    assert "not_run | 1 sequence(s) not run" in summary

    # Timeout or worker error already recorded on the last sequence: everything after it is not_run (no second blame).
    for check_kind, rc in (("timeout", 124), ("worker", 1)):
        stopped = [
            SequenceRecord(
                names=["set a cell"],
                failures=[{"check": check_kind, "action": "set a cell", "details": f"{check_kind} detail"}],
                seconds=1.0,
                skipped=[],
                seed=2,
            )
        ]
        after_stop = reconcile_worker_results(jobs, buckets, [stopped], [rc], interrupted=False)
        assert len(after_stop) == 3
        assert after_stop[0].failures == [{"check": check_kind, "action": "set a cell", "details": f"{check_kind} detail"}]
        assert after_stop[1].names == ["insert a row"] and not after_stop[1].failures and after_stop[1].not_run is True
        assert after_stop[2].names == ["delete a row"] and not after_stop[2].failures and after_stop[2].not_run is True

    # A recipe-build ``worker`` record does not stop the worker, so a later crash is blamed on the next job.
    build_failed = [
        SequenceRecord(
            names=["set a cell"],
            failures=[{"check": "worker", "action": "set a cell", "details": "RuntimeError: build"}],
            seconds=0.0,
            skipped=[],
            seed=2,
        )
    ]
    after_crash = reconcile_worker_results(jobs, buckets, [build_failed], [-6], interrupted=False)
    assert after_crash[1].failures[0]["details"] == "worker exited -6 before completing sequence"
    assert after_crash[2].names == ["delete a row"] and after_crash[2].not_run is True

    # Interrupt during run_workers still writes completed + not_run records to --out and cleans up worker tempdirs.
    out_file = tmp_path / "interrupted.jsonl"

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> object:
        # Write one completed record plus a truncated trailing line, then run cleanup before interrupting.
        try:
            w_out = Path(specs[0].cmd[specs[0].cmd.index("--worker-out") + 1])
            write_jsonl(w_out, done)
            with w_out.open("ab") as handle:
                handle.write(b'{"names": ["insert a row"], "fail')
            raise KeyboardInterrupt
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    with (
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
        pytest.raises(KeyboardInterrupt),
    ):
        run_sequences(seqs, seed=2, workers=1, out_file=out_file, lo_python="/fake/python")

    assert out_file.is_file()
    saved = load_jsonl(out_file)
    assert len(saved) == 3
    assert saved[0].names == ["set a cell"] and not saved[0].not_run
    assert saved[1].names == ["insert a row"] and saved[1].not_run
    assert saved[2].names == ["delete a row"] and saved[2].not_run
    assert "2 not run" in format_summary(saved)


def test_signal_killed_worker_keeps_log_dir_and_reports_nonzero_rc(tmp_path: Path) -> None:
    seqs = [["set a cell"], ["insert a row"], ["delete a row"], ["insert a column"]]
    log_dir = tmp_path / "worker-logs"
    log_dir.mkdir()
    worker2_log = log_dir / "worker-2.log"
    worker2_log.write_text("segfault trace\n", encoding="utf-8")

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], Path]:
        try:
            # Worker 1 finishes cleanly; worker 2 dies with SIGSEGV (-11) after its first record.
            w1_out = Path(specs[0].cmd[specs[0].cmd.index("--worker-out") + 1])
            w2_out = Path(specs[1].cmd[specs[1].cmd.index("--worker-out") + 1])
            write_jsonl(
                w1_out,
                [
                    SequenceRecord(names=["set a cell"], failures=[], seconds=0.4, skipped=[], seed=0),
                    SequenceRecord(names=["delete a row"], failures=[], seconds=0.4, skipped=[], seed=0),
                ],
            )
            write_jsonl(
                w2_out,
                [SequenceRecord(names=["insert a row"], failures=[], seconds=0.4, skipped=[], seed=0)],
            )
            return (
                [
                    WorkerResult(index=1, files=[], returncode=0, log_path=log_dir / "worker-1.log"),
                    WorkerResult(index=2, files=[], returncode=-11, log_path=worker2_log),
                ],
                log_dir,
            )
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    with (
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
        patch("tests.edit_checks.run.uno_parallel.report_worker_results") as report_mock,
    ):
        records, worker_rc = run_sequences(seqs, seed=0, workers=2, lo_python="/fake/python")

    assert worker_rc == -11
    assert log_dir.is_dir() and worker2_log.is_file()
    report_mock.assert_called_once()
    assert len(records) == 4
    assert records[3].names == ["insert a column"]
    assert records[3].failures[0]["check"] == "worker"
    assert "-11" in records[3].failures[0]["details"]


def test_run_sequences_reaps_stale_worker_dirs_and_uses_shared_worker_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda _path: [])

    stale = tmp_path / "writeragent-uno-worker-99999999-1-abc"
    stale.mkdir()

    plan_parents: list[Path] = []
    out_parents: list[Path] = []

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], None]:
        try:
            results: list[WorkerResult] = []
            for spec in specs:
                plan_path = Path(spec.cmd[spec.cmd.index("--worker-plan") + 1])
                out_path = Path(spec.cmd[spec.cmd.index("--worker-out") + 1])
                plan_parents.append(plan_path.parent)
                out_parents.append(out_path.parent)
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                write_jsonl(
                    out_path,
                    [
                        SequenceRecord(names=j["names"], failures=[], seconds=0.1, skipped=[], seed=0)
                        for j in plan["jobs"]
                    ],
                )
                results.append(WorkerResult(index=spec.index, files=[], returncode=0))
            return results, None
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    with (
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
    ):
        records, worker_rc = run_sequences(
            [["set a cell"], ["insert a row"]],
            seed=0,
            workers=2,
            lo_python="/fake/python",
        )

    assert worker_rc == 0
    assert len(records) == 2
    if sys.platform != "win32":
        assert not stale.exists()
    pid_prefix = f"writeragent-uno-worker-{os.getpid()}-"
    assert len(plan_parents) == 2
    assert all(parent.name.startswith(pid_prefix) for parent in plan_parents)
    assert all(parent.name.startswith(f"{pid_prefix}0-") for parent in out_parents)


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
        SequenceRecord(names=["delete the table"], failures=[], seconds=0.4, skipped=["delete the table"]),
    ])
    assert clean_summary == "No failures (2 sequence(s), 1 skipped by rule)."


def test_app_targets_planning_replay_and_plan_json(tmp_path: Path) -> None:
    apps = ("writer", "calc", "impress", "draw")
    assert set(TARGETS) == {*apps, "calc-random", *(f"{app}-objects" for app in apps)}
    for name, target in TARGETS.items():
        assert target.name == name
        expected_type = "calc" if name == "calc-random" else name.removesuffix("-objects")
        assert target.app.doc_type == expected_type
        assert target.actions
        assert callable(target.open_doc)

    calc_seqs = plan_sequences(actions_arg="write_value,sort_range", catalog=TARGETS["calc"].actions)
    assert calc_seqs == [["write_value", "sort_range"]]
    impress_seqs = plan_sequences(actions_arg="slide_add_end,slide_set_notes", catalog=TARGETS["impress"].actions)
    assert impress_seqs == [["slide_add_end", "slide_set_notes"]]

    assert replay_command(["write_value", "sort_range"], app="calc") == (
        'python tests/edit_checks/run.py --app calc --actions "write_value,sort_range"'
    )
    assert replay_command(["slide_add_end"], seed=3, app="impress") == (
        'python tests/edit_checks/run.py --app impress --actions "slide_add_end" --seed 3'
    )
    assert replay_command(["random_write_value"], seed=11, app="calc-random", workbook="ledger") == (
        'python tests/edit_checks/run.py --app calc-random --actions "random_write_value" --seed 11 --workbook ledger'
    )

    calc_rec = SequenceRecord(
        names=["write_value", "sort_range"],
        failures=[{"check": "save", "action": "sort_range", "details": "diff"}],
        seconds=0.5,
        skipped=[],
        seed=4,
        app="calc",
    )
    out = tmp_path / "calc.jsonl"
    write_jsonl(out, [calc_rec])
    reloaded = load_jsonl(out)
    assert reloaded[0].app == "calc"
    assert '--app calc --actions "write_value,sort_range" --seed 4' in format_summary(reloaded)

    seen_plans: list[dict[str, object]] = []

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], None]:
        try:
            for spec in specs:
                plan_path = Path(spec.cmd[spec.cmd.index("--worker-plan") + 1])
                out_path = Path(spec.cmd[spec.cmd.index("--worker-out") + 1])
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                seen_plans.append(plan)
                write_jsonl(
                    out_path,
                    [
                        SequenceRecord(names=j["names"], failures=[], seconds=0.1, skipped=[], seed=0, app=plan["app"])
                        for j in plan["jobs"]
                    ],
                )
            return [WorkerResult(index=1, files=[], returncode=0)], None
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    with (
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
    ):
        records, rc = run_sequences([["write_value", "sort_range"]], app="calc", lo_python="/fake/python")
    assert rc == 0
    assert seen_plans[0]["app"] == "calc"
    assert records[0].app == "calc"


def test_calc_random_each_does_not_xpass_a_known_failure_the_draw_missed() -> None:
    known = {("random_insert", "undo"): "board 88"}
    assert known_table_for_each("calc-random", known, []) == {}
    observed = [Failure("undo", "random_insert", "formats")]
    assert known_table_for_each("calc-random", known, observed) == known
    assert known_table_for_each("calc", known, []) == known

    save_known: dict[tuple[str, Any], str] = {("set_value", "save.xlsx"): "lost in .xlsx"}
    save_obs = [Failure("save", "set_value", "[.xlsx] cells: a -> b")]
    assert known_table_for_each("calc-random", save_known, save_obs) == save_known
    assert known_table_for_each("calc-random", save_known, [Failure("save", "set_value", "[.ods] cells: a -> b")]) == {}


def test_step_undo_failure_without_chain_is_not_dropped_as_known() -> None:
    """A per-step Undo bug on sort_range stays visible when sheet_delete ran in the same chain."""
    record = SequenceRecord(
        names=["sheet_delete", "sort_range"],
        failures=[{
            "check": "undo",
            "action": "sort_range",
            "details": "undoing step 1 of 2\nby_sheet.Sales.cells.A1.formula: '1' -> '2'",
        }],
        seconds=0.5,
        skipped=[],
        app="calc",
    )
    filtered, omitted = filter_known_failures([record])
    assert omitted == 0
    assert filtered[0].failures == record.failures


def test_known_failures_filtering_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    records = [
        # Direct known failure on pivot_refresh.
        SequenceRecord(
            names=["pivot_refresh", "write_value"],
            failures=[{"check": "undo", "action": "pivot_refresh", "details": "undo list is empty after edit"}],
            seconds=0.5,
            skipped=[],
            app="calc",
        ),
        # Chain-level undo rollback attributed to write_value, caused by earlier sheet_delete.
        SequenceRecord(
            names=["sheet_delete", "write_value"],
            failures=[{"check": "undo", "action": "write_value", "details": "pivot missing", "chain": True}],
            seconds=0.5,
            skipped=[],
            app="calc",
        ),
        # Per-step bug on step 2 (shape_delete) must NOT be hidden by step 1's known failure.
        SequenceRecord(
            names=["slide_move_earlier", "shape_delete"],
            failures=[
                {"check": "landed", "action": "slide_move_earlier", "details": "BoxB 1"},
                {"check": "landed", "action": "shape_delete", "details": "shape still there"},
            ],
            seconds=0.5,
            skipped=[],
            app="impress",
            lo_version=(26, 2),
        ),
        # Skipped sheet_delete must NOT hide a chain-level undo failure on write_value.
        SequenceRecord(
            names=["sheet_delete", "write_value"],
            failures=[{"check": "undo", "action": "write_value", "details": "real bug after skip", "chain": True}],
            seconds=0.5,
            skipped=["sheet_delete"],
            app="calc",
        ),
        # Repeated action in chain: chain-level undo failure still sees slide_delete between two shape_creates.
        SequenceRecord(
            names=["shape_create", "slide_delete", "shape_create"],
            failures=[{"check": "undo", "action": "shape_create", "details": "BoxB 1", "chain": True}],
            seconds=0.5,
            skipped=[],
            app="impress",
            lo_version=(26, 2),
        ),
        # Action that ran once and was skipped once still counts as having run for chain-level rollback.
        SequenceRecord(
            names=["sheet_delete", "delete_column", "delete_column"],
            failures=[{"check": "undo", "action": "delete_column", "details": "pivot missing", "chain": True}],
            seconds=0.5,
            skipped=["delete_column"],
            app="calc",
        ),
    ]
    filtered, omitted = filter_known_failures(records)
    assert omitted == 5
    assert filtered[0].failures == [] and filtered[0].omitted_known == 1
    assert format_record_line(filtered[0]).startswith("KNOWN  pivot_refresh, write_value (1 omitted;")
    assert filtered[1].failures == [] and filtered[1].omitted_known == 1
    assert [f["action"] for f in filtered[2].failures] == ["shape_delete"]
    assert len(filtered[3].failures) == 1
    assert filtered[4].failures == []
    assert filtered[5].failures == []

    # Version-aware Impress known failures: 26.2 hides slide_delete/undo while 26.8 keeps it visible.
    ver_records = [
        SequenceRecord(
            names=["slide_delete"],
            failures=[{"check": "undo", "action": "slide_delete", "details": "BoxB 1", "chain": True}],
            seconds=0.5,
            skipped=[],
            app="impress",
            lo_version=(26, 8),
        ),
        SequenceRecord(
            names=["slide_delete"],
            failures=[{"check": "undo", "action": "slide_delete", "details": "BoxB 1", "chain": True}],
            seconds=0.5,
            skipped=[],
            app="impress",
            lo_version=(26, 2),
        ),
    ]
    ver_filtered, ver_omitted = filter_known_failures(ver_records)
    assert ver_omitted == 1
    assert len(ver_filtered[0].failures) == 1
    assert ver_filtered[1].failures == []

    # JSONL roundtrips chain and lo_version, while older lines without them default cleanly.
    jsonl_path = tmp_path / "mixed.jsonl"
    write_jsonl(jsonl_path, [records[1], ver_records[1]])
    loaded = load_jsonl(jsonl_path)
    assert loaded[0].failures[0].get("chain") is True
    assert loaded[1].lo_version == (26, 2)
    rc = main(["--summary", str(jsonl_path), "--known"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No failures" in out
    assert "Known failures omitted: 2" in out

    # Mixed-app summary keeps same (check, action) from different apps as separate groups and rejects --app.
    mixed_groups = group_failures([
        SequenceRecord(
            names=["shape_move"],
            failures=[{"check": "landed", "action": "shape_move", "details": "x"}],
            seconds=0.2,
            skipped=[],
            app="draw",
        ),
        SequenceRecord(
            names=["shape_move"],
            failures=[{"check": "landed", "action": "shape_move", "details": "x"}],
            seconds=0.2,
            skipped=[],
            app="impress",
        ),
    ])
    assert [(g.app, g.count) for g in mixed_groups] == [("draw", 1), ("impress", 1)]
    with pytest.raises(SystemExit) as exc_info:
        main(["--summary", str(jsonl_path), "--app", "calc"])
    assert exc_info.value.code == 2

    # Live run with --known exits 0 when all failures were known, prints KNOWN line and omitted count.
    with patch("tests.edit_checks.run.run_sequences", return_value=(records[:1], 0)):
        rc_live = main(["--app", "calc", "--actions", "pivot_refresh,write_value", "--known"])
    assert rc_live == 0
    live_out = capsys.readouterr().out
    assert "KNOWN  pivot_refresh, write_value (1 omitted;" in live_out
    assert "Known failures omitted: 1" in live_out


def test_run_worker_tolerates_close_error_after_loop_and_propagates_early_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close-time RuntimeError after all sequences finish is logged, not fatal; errors before the loop still fail."""
    plan_path = tmp_path / "plan.json"
    out_path = tmp_path / "out.jsonl"
    plan_path.write_text(
        json.dumps({"app": "draw", "jobs": [{"names": ["shape_rename"], "recipe": None, "seed": 0}], "timeout": 30}),
        encoding="utf-8",
    )

    @contextmanager
    def _close_aborts(_ctx: Any) -> Iterator[tuple[Any, Any]]:
        try:
            yield MagicMock(), lambda: None
        finally:
            raise RuntimeError("Binary URP bridge disposed during call")

    fake_target = MagicMock()
    fake_target.actions = TARGETS["draw"].actions
    fake_target.setup_before = {}
    fake_target.open_doc = _close_aborts
    fake_target.app.snapshot.return_value = {"snap": 1}
    fake_target.app.save_snapshots.return_value = {".odg": {"snap": 1}}

    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._open_keeper.return_value = None

    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"draw": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.check_edits", return_value=[]),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)
    assert exit_info.value.code == 0
    done = load_jsonl(out_path)
    assert len(done) == 1 and done[0].lo_version == (26, 8) and done[0].failures == []

    # Timeout returns 124 even when closing the document after soffice was killed raises.
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = True
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"draw": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.check_edits", side_effect=RuntimeError("killed")),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        assert _run_worker(plan_path, out_path) == 124

    # An error during baseline snapshot before the loop still propagates.
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_target.app.snapshot.side_effect = RuntimeError("baseline failed")
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"draw": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("plugin.framework.queue_executor.install_from_environ"),
        pytest.raises(RuntimeError, match="Binary URP bridge disposed|baseline failed"),
    ):
        _run_worker(plan_path, out_path)


def test_run_worker_retakes_open_and_saved_baselines_for_every_recipe_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each recipe job rebuilds the doc and takes fresh base_open and base_saved snapshots before check_edits."""
    recipe_json = RECIPES[0].to_json()
    plan_path = tmp_path / "recipe-plan.json"
    out_path = tmp_path / "recipe-out.jsonl"
    plan_path.write_text(
        json.dumps({
            "app": "writer",
            "jobs": [
                {"names": ["replace a word"], "recipe": recipe_json, "seed": 3},
                {"names": ["add a comment"], "recipe": recipe_json, "seed": 3},
            ],
            "timeout": 30,
        }),
        encoding="utf-8",
    )

    opened_docs: list[str] = []

    @contextmanager
    def _open_fake(_ctx: Any) -> Iterator[tuple[Any, Any]]:
        doc_id = f"doc-{len(opened_docs) + 1}"
        opened_docs.append(doc_id)
        yield doc_id, lambda: None

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.setup_before = {}
    fake_target.open_doc = _open_fake
    fake_target.app.snapshot.side_effect = [{"open": 1}, {"open": 2}]
    fake_target.app.save_snapshots.side_effect = [{".odt": {"saved": 1}}, {".odt": {"saved": 2}}]

    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._open_keeper.return_value = None

    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    seen_calls: list[tuple[Any, Any]] = []

    def _capture_check(_ctx: Any, _doc: Any, _app: Any, _actions: Any, **kw: Any) -> list[Any]:
        seen_calls.append((kw["initial_snapshot"], kw["initial_saved"]))
        return []

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.build_recipe") as mock_build,
        patch("tests.edit_checks.run.check_edits", side_effect=_capture_check),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)

    assert exit_info.value.code == 0
    assert opened_docs == ["doc-1", "doc-2"]
    assert mock_build.call_count == 2
    assert seen_calls == [
        ({"open": 1}, {".odt": {"saved": 1}}),
        ({"open": 2}, {".odt": {"saved": 2}}),
    ]


def test_run_worker_recovers_from_recipe_build_error_in_fresh_doc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-disposal recipe build error records a worker failure, opens a fresh doc, and runs later recipes."""
    recipe_a = RECIPES[0].to_json()
    recipe_b = RECIPES[1].to_json()
    plan_path = tmp_path / "recipe-recover-plan.json"
    out_path = tmp_path / "recipe-recover-out.jsonl"
    plan_path.write_text(
        json.dumps({
            "app": "writer",
            "jobs": [
                {"names": ["replace a word"], "recipe": recipe_a, "seed": 3},
                {"names": ["add a comment"], "recipe": recipe_b, "seed": 3},
            ],
            "timeout": 30,
        }),
        encoding="utf-8",
    )

    opened_docs: list[str] = []
    closed_docs: list[str] = []

    @contextmanager
    def _open_fake(_ctx: Any) -> Iterator[tuple[Any, Any]]:
        doc_id = f"doc-{len(opened_docs) + 1}"
        opened_docs.append(doc_id)
        try:
            yield doc_id, lambda: None
        finally:
            closed_docs.append(doc_id)

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.setup_before = {}
    fake_target.open_doc = _open_fake
    fake_target.app.snapshot.return_value = {"open": 2}
    fake_target.app.save_snapshots.return_value = {".odt": {"saved": 2}}

    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._open_keeper.return_value = None

    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    build_docs: list[str] = []

    def _build_side_effect(doc: Any, recipe: Any) -> None:
        build_docs.append(str(doc))
        if recipe.name == RECIPES[0].name:
            raise RuntimeError("IndexOutOfBoundsException during wipe")

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.build_recipe", side_effect=_build_side_effect),
        patch("tests.edit_checks.run.check_edits", return_value=[]),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)

    assert exit_info.value.code == 0
    assert opened_docs == ["doc-1", "doc-2"]
    assert closed_docs == ["doc-1", "doc-2"]
    assert build_docs == ["doc-1", "doc-2"]
    records = load_jsonl(out_path)
    assert len(records) == 2
    assert records[0].failures and records[0].failures[0]["check"] == "worker"
    assert "IndexOutOfBoundsException" in records[0].failures[0]["details"]
    assert records[1].failures == [] and not records[1].not_run


def test_run_worker_opens_a_fresh_writer_document_and_reuses_fixture_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each Writer sequence gets a fresh document; sequences that share a fixture reuse one unedited save."""
    plan_path = tmp_path / "writer-fixture-plan.json"
    out_path = tmp_path / "writer-fixture-out.jsonl"
    plan_path.write_text(
        json.dumps({
            "app": "writer",
            "jobs": [
                {"names": ["replace a word"], "recipe": None, "seed": 3},
                {"names": ["add a comment"], "recipe": None, "seed": 3},
            ],
            "timeout": 30,
        }),
        encoding="utf-8",
    )

    opened_docs: list[str] = []
    prepared: list[tuple[str, str | None]] = []

    @contextmanager
    def _open_fake(_ctx: Any) -> Iterator[tuple[Any, Any]]:
        doc_id = f"doc-{len(opened_docs) + 1}"
        opened_docs.append(doc_id)
        yield doc_id, lambda: None

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.setup_before = {}
    fake_target.open_doc = _open_fake
    fake_target.app.snapshot.side_effect = [{"open": 1}, {"open": 2}]
    fake_target.app.save_snapshots.return_value = {".odt": {"saved": 1}}

    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._open_keeper.return_value = None

    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    seen_calls: list[tuple[Any, Any]] = []

    def _prepare(doc: Any, action_name: str | None = None) -> None:
        prepared.append((str(doc), action_name))

    def _capture_check(_ctx: Any, _doc: Any, _app: Any, _actions: Any, **kw: Any) -> list[Any]:
        seen_calls.append((kw["initial_snapshot"], kw["initial_saved"]))
        return []

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.prepare_writer_document", side_effect=_prepare),
        patch("tests.edit_checks.run.check_edits", side_effect=_capture_check),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)

    assert exit_info.value.code == 0
    assert opened_docs == ["doc-1", "doc-2"]
    assert prepared == [("doc-1", "replace a word"), ("doc-2", "add a comment")]
    assert fake_target.app.save_snapshots.call_count == 1
    assert seen_calls == [
        ({"open": 1}, {".odt": {"saved": 1}}),
        ({"open": 2}, {".odt": {"saved": 1}}),
    ]


def test_shuffle_limit_and_list_file(tmp_path: Path) -> None:
    calc_actions = TARGETS["calc"].actions
    all_pairs = plan_sequences(pairs=True, catalog=calc_actions)
    sample_a = plan_sequences(pairs=True, catalog=calc_actions, shuffle=True, limit=10, seed=42)
    sample_b = plan_sequences(pairs=True, catalog=calc_actions, shuffle=True, limit=10, seed=42)
    sample_c = plan_sequences(pairs=True, catalog=calc_actions, shuffle=True, limit=10, seed=99)
    assert len(sample_a) == 10
    assert sample_a == sample_b
    assert sample_a != sample_c
    assert sample_a != all_pairs[:10]
    assert all(seq in all_pairs for seq in sample_a)

    with pytest.raises(ValueError, match="--limit must be >= 1"):
        plan_sequences(each=True, catalog=calc_actions, limit=0)

    list_path = tmp_path / "remaining.json"
    chains = [["write_value", "sort_range"], ["insert_row", "delete_column"], ["set_bold"]]
    list_path.write_text(json.dumps(chains), encoding="utf-8")
    loaded = load_sequence_list(list_path, {a.name: a for a in calc_actions})
    assert loaded == chains
    assert plan_sequences(list_file=list_path, catalog=calc_actions, limit=2) == chains[:2]

    with pytest.raises(ValueError, match="cannot be combined"):
        plan_sequences(list_file=list_path, area="cells", catalog=calc_actions)

    bad_action_path = tmp_path / "bad.json"
    bad_action_path.write_text(json.dumps([["no_such_action"]]), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown action"):
        plan_sequences(list_file=bad_action_path, catalog=calc_actions)


def test_exception_details_keep_full_traceback_and_short_headline() -> None:
    import traceback

    def _boom() -> None:
        raise RuntimeError("snapshot exploded")

    try:
        _boom()
    except RuntimeError as exc:
        details = _format_exception_details(exc, traceback.format_exc())

    assert details.splitlines()[0] == "RuntimeError: snapshot exploded"
    assert "Traceback (most recent call last):" in details
    assert "_boom" in details

    rec = SequenceRecord(
        names=["write_value"],
        failures=[{"check": "worker", "action": "write_value", "details": details}],
        seconds=0.2,
        skipped=[],
        app="calc",
    )
    line = format_record_line(rec)
    assert "[worker] write_value: RuntimeError: snapshot exploded" in line


def test_discover_files_filters_extensions_lock_files_and_validates_path(tmp_path: Path) -> None:
    sub = tmp_path / "nested"
    sub.mkdir()
    for rel in (
        "alpha.docx",
        "BETA.DOC",
        "notes.odt",
        "nested/memo.rtf",
        "readme.txt",
        "sheet.xlsx",
        "~$lock.docx",
        ".~lock.alpha.docx#",
    ):
        (tmp_path / rel).write_bytes(b"data")

    found = discover_files(tmp_path)
    assert [p.relative_to(tmp_path.resolve()).as_posix() for p in found] == [
        "BETA.DOC",
        "alpha.docx",
        "nested/memo.rtf",
        "notes.odt",
    ]
    assert discover_files(tmp_path / "alpha.docx") == [(tmp_path / "alpha.docx").resolve()]
    assert [p.name for p in discover_files(tmp_path, app="calc")] == ["sheet.xlsx"]
    with pytest.raises(ValueError, match="does not exist"):
        discover_files(tmp_path / "missing")


def test_snapshot_tags_reads_sample_and_all_fourteen_tags() -> None:
    sample = sample_writer_snapshot()
    assert snapshot_tags(sample) == (
        "tables",
        "nested_tables",
        "lists",
        "pictures",
        "frames",
        "sections",
        "footnotes",
        "comments",
        "contents_list",
    )

    # Build a snapshot containing every single one of the 14 supported tags.
    rich = copy.deepcopy(sample)
    table_idx = next(i for i, block in enumerate(rich["body"]) if block.get("table_name") == "ScheduleTable")
    inner_table = copy.deepcopy(rich["body"][table_idx])
    # Nest inner_table inside outer table cell A1.
    rich["body"][table_idx]["cells"][0][2].append(inner_table)
    # Add a TextField run to a body paragraph.
    rich["body"][0]["runs"].append(("TextField", ("PageNumber",), None, ()))
    # Add a table inside the header region and a picture inside header objects.
    rich["parts"]["header"]["regions"]["Standard/HeaderText"].append(copy.deepcopy(inner_table))
    rich["parts"]["header"]["objects"]["Standard/HeaderText"] = (("graphic", ("AT_PARAGRAPH", 100, 100, {})),)
    # Add a frame, a non-FrameShape draw shape, a section, a second page style, an index, and redlines.
    rich["parts"]["frames"] = [("AT_PARAGRAPH", {}, [])]
    rich["parts"]["shapes"] = (
        {"type": "FrameShape", "AnchorType": "AT_PARAGRAPH"},
        {"type": "com.sun.star.drawing.CustomShape", "AnchorType": "AT_PARAGRAPH"},
    )
    rich["parts"]["sections"] = [{"IsVisible": True}]
    rich["parts"]["page"]["styles"]["Landscape"] = {"LeftMargin": 1500}
    rich["parts"]["indexes"] = 1
    rich["parts"]["redlines"] = 3

    assert snapshot_tags(rich) == VALID_TAGS

    # FrameShape alone must not trigger the shapes tag.
    frame_shape_only = copy.deepcopy(sample)
    frame_shape_only["parts"]["shapes"] = ({"type": "FrameShape", "AnchorType": "AT_PARAGRAPH"},)
    assert "shapes" not in snapshot_tags(frame_shape_only)

    # Form field markers trigger the fields tag.
    form_field_snap = copy.deepcopy(sample)
    form_field_snap["body"][0]["runs"].append(("TextFieldStart", "", True, False))
    assert "fields" in snapshot_tags(form_field_snap)

    # A table inside a header/footer frame triggers both tables and header_footer_table.
    hf_frame_snap = copy.deepcopy(sample)
    table = copy.deepcopy(next(block for block in sample["body"] if block.get("table_name") == "ScheduleTable"))
    hf_frame_snap["body"] = [b for b in hf_frame_snap["body"] if "cells" not in b]
    hf_frame_snap["parts"]["header"]["objects"]["Standard/HeaderText"] = (
        ("frame", ("AT_PARAGRAPH", {}, [table])),
    )
    hf_frame_tags = snapshot_tags(hf_frame_snap)
    assert "tables" in hf_frame_tags
    assert "header_footer_table" in hf_frame_tags


def test_file_mode_summary_groups_by_check_edit_property_smallest_file_and_tags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert property_kind("neighbours", "body[12].ListLabelString: '•' -> ''") == "body.ListLabelString"
    assert property_kind("save", "[.odt] styles.ParagraphStyles.Heading 1.ParaLeftMargin: 100 -> 105") == (
        "styles.ParagraphStyles.ParaLeftMargin"
    )
    assert property_kind("save", "[.docx] page.styles.First Page.TopMargin: 2000 -> 1500") == "page.TopMargin"
    assert property_kind("landed", "unexpected refusal (code='PROTECTED_SECTION'): locked") == (
        "refused:PROTECTED_SECTION"
    )

    records = [
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "neighbours", "action": "replace a word", "details": "body[9].ListLabelString: '•' -> ''"}],
            seconds=0.5,
            skipped=[],
            seed=3,
            file="/docs/large.docx",
            file_size=50000,
            tags=("lists", "tables"),
        ),
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "neighbours", "action": "replace a word", "details": "body[2].ListLabelString: '1.' -> ''"}],
            seconds=0.3,
            skipped=[],
            seed=3,
            file="/docs/small.docx",
            file_size=4000,
            tags=("lists",),
        ),
        SequenceRecord(
            names=["add a paragraph after"],
            failures=[],
            seconds=0.2,
            skipped=[],
            seed=3,
            file="/docs/clean.docx",
            file_size=3000,
            tags=("lists", "tables"),
        ),
        SequenceRecord(
            names=[],
            failures=[],
            seconds=0.1,
            skipped=[],
            seed=3,
            file="/docs/broken.docx",
            file_size=128,
            tags=(),
            unusable="cannot open (damaged)",
        ),
    ]

    groups = group_file_failures(records)
    assert len(groups) == 1
    assert groups[0].check == "neighbours"
    assert groups[0].action == "replace a word"
    assert groups[0].property_kind == "body.ListLabelString"
    assert groups[0].file_count == 2
    assert groups[0].smallest_file == "/docs/small.docx"
    assert groups[0].smallest_size == 4000

    assert tag_failure_counts(records) == [("lists", 2, 3, 2), ("tables", 1, 2, 1)]

    jsonl = tmp_path / "files.jsonl"
    write_jsonl(jsonl, records)
    loaded = load_jsonl(jsonl)
    assert loaded[0].file == "/docs/large.docx"
    assert loaded[0].file_size == 50000
    assert loaded[0].tags == ("lists", "tables")
    assert loaded[3].unusable == "cannot open (damaged)"
    assert format_record_line(loaded[3]) == "UNUSABLE  broken.docx (128 B): cannot open (damaged)"

    rc = main(["--summary", str(jsonl)])
    assert rc == 0
    out = capsys.readouterr().out
    assert (
        'neighbours | replace a word | body.ListLabelString | 2 file(s) | smallest: small.docx (4000 B) | '
        'python tests/edit_checks/run.py --files /docs/small.docx --actions "replace a word" --seed 3'
    ) in out
    assert "Failures by tag:" in out
    assert "  lists: 2/3 file(s) (2 failure(s))" in out
    assert "  tables: 1/2 file(s) (1 failure(s))" in out
    assert "unusable | 1 file(s) could not be opened" in out

    # Shell-special paths are quoted cleanly with shlex.quote.
    assert replay_command(["replace a word"], files='/d/Offer $500 "final".docx') == (
        "python tests/edit_checks/run.py --files '/d/Offer $500 \"final\".docx' --actions \"replace a word\""
    )

    # Multi-line save/neighbours/undo failures land in every distinct property-kind group, while tag counts stay per failure.
    odt_line = "[.odt] styles.ParagraphStyles.Normal.CharFontName: 'A' -> 'B'"
    docx_line = "[.docx] body.removed: length 0 -> 1 ([] -> ['First bullet'])"
    multi_recs = [
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "save", "action": "replace a word", "details": f"{odt_line}\n{docx_line}"}],
            seconds=0.4,
            skipped=[],
            file="/d/1.docx",
            file_size=10,
            tags=("lists",),
        ),
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "save", "action": "replace a word", "details": f"{odt_line}\n{docx_line}"}],
            seconds=0.4,
            skipped=[],
            file="/d/2.docx",
            file_size=20,
            tags=("lists",),
        ),
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "save", "action": "replace a word", "details": odt_line}],
            seconds=0.4,
            skipped=[],
            file="/d/3.docx",
            file_size=30,
            tags=("lists",),
        ),
    ]
    multi_summary = format_summary(multi_recs)
    assert "save | replace a word | styles.ParagraphStyles.CharFontName | 3 file(s) | smallest: 1.docx (10 B)" in multi_summary
    assert "save | replace a word | body.removed | 2 file(s) | smallest: 1.docx (10 B)" in multi_summary
    assert "  lists: 3/3 file(s) (3 failure(s))" in multi_summary
    # Refused failures stay single-line so multi-line error messages don't spawn bogus kinds.
    assert property_kinds("refused", "unexpected error code 'X': bad\nTry again later") == ("error_code",)
    assert property_kinds("undo", "undoing step 7 of 20\nby_sheet.Sales.cells.A1.formula: '1' -> '2'") == (
        "by_sheet.formula",
    )
    assert "undoing" not in property_kinds(
        "undo", "undoing step 2 of 3\nby_sheet.Costs.merges: length 1 -> 0"
    )
    assert property_kinds("undo", "stale result Sales.A1: '1' -> '2'") == ("stale_result",)

    # not_run records are excluded from tested_files and files_by_tag counts.
    not_run_summary = format_summary([
        SequenceRecord(names=["replace a word"], failures=[], seconds=0.2, skipped=[], file="/d/ran.docx", file_size=10, tags=("lists",)),
        SequenceRecord(names=["replace a word"], failures=[], seconds=0.0, skipped=[], not_run=True, file="/d/unrun.docx", file_size=20, tags=("lists",)),
    ])
    assert "across 1 file(s)" in not_run_summary
    assert tag_failure_counts([
        SequenceRecord(
            names=["replace a word"],
            failures=[{"check": "landed", "action": "replace a word", "details": "edit did not land"}],
            seconds=0.2,
            skipped=[],
            file="/d/ran.docx",
            file_size=10,
            tags=("lists",),
        ),
        SequenceRecord(names=["replace a word"], failures=[], seconds=0.0, skipped=[], not_run=True, file="/d/unrun.docx", file_size=20, tags=("lists",)),
    ]) == [("lists", 1, 1, 1)]

    # Non-UTF-8 filenames (surrogate-escaped on Linux) round-trip cleanly through write_jsonl/load_jsonl.
    surrogate_rec = SequenceRecord(
        names=["replace a word"],
        failures=[],
        seconds=0.1,
        skipped=[],
        file="/docs/b_r\udce9sum\udce9.docx",
        file_size=42,
        tags=("lists",),
    )
    surrogate_jsonl = tmp_path / "surrogate.jsonl"
    write_jsonl(surrogate_jsonl, [surrogate_rec])
    reloaded_surrogate = load_jsonl(surrogate_jsonl)
    assert reloaded_surrogate[0].file == "/docs/b_r\udce9sum\udce9.docx"


def test_run_files_in_session_reuses_doc_reopens_on_failure_and_recovers_crash(tmp_path: Path) -> None:
    f_ok = tmp_path / "ok.docx"
    f_bad = tmp_path / "bad.docx"
    f_crash = tmp_path / "crash.docx"
    f_skip_tag = tmp_path / "no_tables.docx"
    for f, content in ((f_ok, b"ok"), (f_bad, b"bad"), (f_crash, b"crash"), (f_skip_tag, b"plain")):
        f.write_bytes(content)

    sample = sample_writer_snapshot()
    no_tables_snap = copy.deepcopy(sample)
    no_tables_snap["body"] = [b for b in no_tables_snap["body"] if "cells" not in b]

    open_calls: list[tuple[str, str]] = []
    work_copy_counts: list[int] = []
    restarts: list[int] = []
    save_calls: list[str] = []

    def fake_open(_ctx: Any, path: Path) -> tuple[Any | None, str]:
        content = path.read_bytes().decode("ascii")
        open_calls.append((content, path.name))
        work_copy_counts.append(len(list(path.parent.glob("work-*"))))
        if content == "bad":
            return None, "cannot open (damaged)"
        doc = MagicMock()
        doc.tag_key = content
        return doc, ""

    def fake_snapshot(doc: Any) -> dict[str, Any]:
        return no_tables_snap if doc.tag_key == "plain" else sample

    def fake_save_snapshots(_ctx: Any, doc: Any) -> dict[str, Any]:
        save_calls.append(doc.tag_key)
        return {".odt": sample}

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.app = replace(
        TARGETS["writer"].app,
        snapshot=fake_snapshot,
        save_snapshots=fake_save_snapshots,
        undo_cleared=lambda res: bool(res.get("cleared")),
    )

    # Sequence calls on f_ok:
    # 1. pass -> reuse same doc
    # 2. pass with undo_cleared -> reopen fresh copy before #3
    # 3. fail -> reopen fresh copy before #4
    # 4. pass -> done
    # On f_crash: raise DisposedException-like error -> restart office and move on.
    call_idx = 0

    def fake_check_edits(_ctx: Any, doc: Any, app: Any, seq_actions: Any, **_kw: Any) -> list[Failure]:
        nonlocal call_idx
        if doc.tag_key == "crash":
            raise DisposedException("Binary URP bridge disposed during call", None)
        call_idx += 1
        if call_idx == 2:
            app.undo_cleared({"cleared": True})
            return []
        if call_idx == 3:
            return [Failure("neighbours", seq_actions[0].name, "body[0].text: 'a' -> 'b'")]
        return []

    def fake_restart() -> Any:
        restarts.append(1)
        return MagicMock()

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.check_edits", side_effect=fake_check_edits),
    ):
        recs, _ctx = run_files_in_session(
            MagicMock(),
            [f_ok, f_bad, f_crash, f_skip_tag],
            [["replace a word"], ["add a paragraph after"], ["set a cell"], ["add a comment"]],
            tag="tables",
            lo_version_getter=lambda _c: (26, 8),
            restart_office=fake_restart,
            open_file=fake_open,
            close_doc=lambda _d: None,
        )

    # f_ok opened 3 times: initial + after undo_cleared (#2) + after failure (#3), NOT after pass (#1).
    assert [c for c, _name in open_calls if c == "ok"] == ["ok", "ok", "ok"]
    # Each reopen removes the previous work copy before making the next one.
    assert work_copy_counts and all(count == 1 for count in work_copy_counts)
    # f_skip_tag lacked 'tables', so save_snapshots was never called for it.
    assert save_calls == ["ok", "crash"]
    # f_crash triggered one office restart, emitted one worker failure on chain 1, and marked the 3 remaining chains not_run.
    assert len(restarts) == 1
    assert len([r for r in recs if r.file == str(f_ok)]) == 4
    assert [r.unusable for r in recs if r.file == str(f_bad)] == ["cannot open (damaged)"]
    crash_recs = [r for r in recs if r.file == str(f_crash)]
    assert len(crash_recs) == 4
    assert crash_recs[0].failures[0]["check"] == "worker"
    assert [r.not_run for r in crash_recs] == [False, True, True, True]
    skip_recs = [r for r in recs if r.file == str(f_skip_tag)]
    assert len(skip_recs) == 1
    assert skip_recs[0].names == []
    assert not skip_recs[0].unusable
    assert not skip_recs[0].failures
    assert skip_recs[0].not_run is False


def test_run_files_in_session_handles_unreadable_copy_and_snapshot_exception(tmp_path: Path) -> None:
    f_unreadable = tmp_path / "unreadable.docx"
    f_snapbug = tmp_path / "snapbug.docx"
    f_good = tmp_path / "good.docx"
    for f, content in ((f_unreadable, b"secret"), (f_snapbug, b"bug"), (f_good, b"good")):
        f.write_bytes(content)

    sample = sample_writer_snapshot()
    real_copyfile = shutil.copyfile

    def guarded_copyfile(src: Any, dst: Any, **kw: Any) -> Any:
        if Path(src) == f_unreadable:
            raise PermissionError(13, "Permission denied", str(src))
        return real_copyfile(src, dst, **kw)

    def fake_open(_ctx: Any, path: Path) -> tuple[Any | None, str]:
        doc = MagicMock()
        doc.tag_key = path.read_bytes().decode("ascii")
        return doc, ""

    def fake_snapshot(doc: Any) -> dict[str, Any]:
        if doc.tag_key == "bug":
            raise KeyError("ParaStyleName")
        return sample

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.app = replace(
        TARGETS["writer"].app,
        snapshot=fake_snapshot,
        save_snapshots=lambda _ctx, _doc: {".odt": sample},
    )
    seqs = [["replace a word"], ["add a paragraph after"], ["add a comment"]]

    with (
        patch("tests.edit_checks.run.shutil.copyfile", side_effect=guarded_copyfile),
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.check_edits", return_value=[]),
    ):
        recs, _ctx = run_files_in_session(
            MagicMock(),
            [f_unreadable, f_snapbug, f_good],
            seqs,
            lo_version_getter=lambda _c: (26, 8),
            open_file=fake_open,
            close_doc=lambda _d: None,
        )

    # Unreadable first file emits one unusable line and does not abort the worker.
    unreadable_recs = [r for r in recs if r.file == str(f_unreadable)]
    assert len(unreadable_recs) == 1
    assert unreadable_recs[0].unusable.startswith("cannot read file (")
    assert unreadable_recs[0].file_size == len(b"secret")

    # Exception after open_file returns a doc is a worker failure on chain 1 (with traceback) + not_run tail.
    bug_recs = [r for r in recs if r.file == str(f_snapbug)]
    assert len(bug_recs) == 3
    assert bug_recs[0].unusable == ""
    assert bug_recs[0].names == ["replace a word"]
    assert bug_recs[0].failures[0]["check"] == "worker"
    assert "KeyError: 'ParaStyleName'" in bug_recs[0].failures[0]["details"]
    assert "Traceback (most recent call last):" in bug_recs[0].failures[0]["details"]
    assert [r.not_run for r in bug_recs] == [False, True, True]

    # Third file still ran all 3 chains cleanly.
    good_recs = [r for r in recs if r.file == str(f_good)]
    assert len(good_recs) == 3
    assert all(not r.failures and not r.not_run and not r.unusable for r in good_recs)

    # Summary reports the snapshot exception as a failure with a valid replay command and not_run count.
    summary = format_summary(recs)
    assert 'worker | replace a word | KeyError | 1 file(s)' in summary
    assert '--actions "replace a word"' in summary
    assert "not_run | 2 sequence(s) not run" in summary
    assert "unusable | 1 file(s) could not be opened" in summary


def test_reconcile_file_worker_results_handles_dead_worker_tag_skip_unusable_and_interrupt(tmp_path: Path) -> None:
    f_skip = tmp_path / "01_tag_skip.docx"
    f_unusable = tmp_path / "02_unusable.docx"
    f_mid = tmp_path / "03_mid.docx"
    f_later = tmp_path / "04_later.docx"
    for f in (f_skip, f_unusable, f_mid, f_later):
        f.write_bytes(b"1234")
    files = [f_skip, f_unusable, f_mid, f_later]
    seqs = [["replace a word"], ["add a paragraph after"], ["add a comment"]]

    # Worker died after recording f_skip (empty names), f_unusable (1 line), and 1 of 3 chains on f_mid.
    done = [
        SequenceRecord(names=[], failures=[], seconds=0.05, skipped=[], seed=2, file=str(f_skip), file_size=4),
        SequenceRecord(names=[], failures=[], seconds=0.1, skipped=[], seed=2, file=str(f_unusable), file_size=4, unusable="damaged"),
        SequenceRecord(names=["replace a word"], failures=[], seconds=0.2, skipped=[], seed=2, file=str(f_mid), file_size=4, tags=("tables",)),
    ]
    reconciled = reconcile_file_worker_results(
        files,
        seqs,
        [(files, seqs)],
        [done],
        [1],
        seed=2,
        interrupted=False,
    )
    # f_skip stays absent; f_unusable stays 1 line; f_mid gets worker failure on chain 2 + not_run on chain 3; f_later gets 3 not_run.
    assert [r for r in reconciled if r.file == str(f_skip)] == []
    assert len([r for r in reconciled if r.file == str(f_unusable)]) == 1
    mid_recs = [r for r in reconciled if r.file == str(f_mid)]
    assert [r.names for r in mid_recs] == seqs
    assert mid_recs[1].failures[0]["check"] == "worker"
    assert "worker exited 1" in mid_recs[1].failures[0]["details"]
    assert mid_recs[1].tags == ("tables",)
    assert mid_recs[2].not_run is True
    later_recs = [r for r in reconciled if r.file == str(f_later)]
    assert len(later_recs) == 3 and all(r.not_run and not r.failures for r in later_recs)

    # Interrupt marks every unfinished chain not_run without blaming a worker failure.
    interrupted = reconcile_file_worker_results(
        files,
        seqs,
        [(files, seqs)],
        [done],
        [130],
        seed=2,
        interrupted=True,
    )
    mid_int = [r for r in interrupted if r.file == str(f_mid)]
    assert [r.not_run for r in mid_int] == [False, True, True]
    assert all(not r.failures for r in interrupted)

    # One unusable file split across 3 workers deduplicates to a single unusable line.
    single = tmp_path / "locked.docx"
    single.write_bytes(b"12345")
    def unusable_rec() -> SequenceRecord:
        return SequenceRecord(
            names=[], failures=[], seconds=0.0, skipped=[], file=str(single), file_size=5, unusable="password-protected"
        )
    deduped = reconcile_file_worker_results(
        [single], seqs, [([single], [s]) for s in seqs], [[unusable_rec()], [unusable_rec()], [unusable_rec()]], [0, 0, 0]
    )
    assert len(deduped) == 1 and deduped[0].unusable == "password-protected"

    # When only 1 of 3 workers hit an unusable open (e.g. open timeout) while the others ran, keep 1 unusable line and mark that worker's chain not_run.
    partial_unusable = reconcile_file_worker_results(
        [single],
        seqs,
        [([single], [s]) for s in seqs],
        [
            [unusable_rec()],
            [SequenceRecord(names=seqs[1], failures=[], seconds=0.2, skipped=[], file=str(single), file_size=5, tags=("lists",))],
            [SequenceRecord(names=seqs[2], failures=[], seconds=0.2, skipped=[], file=str(single), file_size=5, tags=("lists",))],
        ],
        [0, 0, 0],
    )
    assert len([r for r in partial_unusable if r.unusable]) == 1
    chain_part = [r for r in partial_unusable if not r.unusable]
    assert [r.names for r in chain_part] == seqs
    assert [r.not_run for r in chain_part] == [True, False, False]

    # Tag-skip progress records keep dead-worker failures and not_run tails off skipped files.
    f_a = tmp_path / "skip_a.docx"
    f_b = tmp_path / "skip_b.docx"
    f_a.write_bytes(b"aa")
    f_b.write_bytes(b"bb")
    ab_files = [f_a, f_b]
    two_seqs = [["replace a word"], ["add a paragraph after"]]
    a_skip = SequenceRecord(names=[], failures=[], seconds=0.05, skipped=[], seed=0, file=str(f_a), file_size=2)
    b_skip = SequenceRecord(names=[], failures=[], seconds=0.05, skipped=[], seed=0, file=str(f_b), file_size=2)

    died_after_a_skip = reconcile_file_worker_results(
        ab_files, two_seqs, [(ab_files, two_seqs)], [[a_skip]], [1], seed=0, interrupted=False
    )
    assert [r for r in died_after_a_skip if r.file == str(f_a)] == []
    b_after_a_skip = [r for r in died_after_a_skip if r.file == str(f_b)]
    assert [r.names for r in b_after_a_skip] == two_seqs
    assert b_after_a_skip[0].failures[0]["check"] == "worker"
    assert b_after_a_skip[1].not_run is True

    a_done_plus_b_skip = [
        SequenceRecord(names=two_seqs[0], failures=[], seconds=0.1, skipped=[], seed=0, file=str(f_a), file_size=2),
        SequenceRecord(names=two_seqs[1], failures=[], seconds=0.1, skipped=[], seed=0, file=str(f_a), file_size=2),
        b_skip,
    ]
    died_after_b_skip = reconcile_file_worker_results(
        ab_files, two_seqs, [(ab_files, two_seqs)], [a_done_plus_b_skip], [1], seed=0, interrupted=False
    )
    assert [r.file for r in died_after_b_skip] == [str(f_a), str(f_a)]
    assert [r.names for r in died_after_b_skip] == two_seqs
    assert all(not r.failures and not r.not_run for r in died_after_b_skip)

    int_after_b_skip = reconcile_file_worker_results(
        ab_files, two_seqs, [(ab_files, two_seqs)], [a_done_plus_b_skip], [130], seed=0, interrupted=True
    )
    assert [r.file for r in int_after_b_skip] == [str(f_a), str(f_a)]
    assert [r.names for r in int_after_b_skip] == two_seqs
    assert all(not r.failures and not r.not_run for r in int_after_b_skip)


def test_run_files_in_session_recycles_when_unusable_open_kills_office(tmp_path: Path) -> None:
    f_a = tmp_path / "a.docx"
    f_b = tmp_path / "b.docx"
    f_a.write_bytes(b"a")
    f_b.write_bytes(b"b")
    sample = sample_writer_snapshot()
    office_dead = [False]
    restarts: list[int] = []

    def fake_open(_ctx: Any, path: Path) -> tuple[Any | None, str]:
        if office_dead[0]:
            raise DisposedException("bridge disposed", None)
        if path.read_bytes() == b"a":
            office_dead[0] = True
            return None, "cannot open (RuntimeException: died)"
        return MagicMock(), ""

    def fake_restart() -> Any:
        office_dead[0] = False
        restarts.append(1)
        return MagicMock()

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.app = replace(
        TARGETS["writer"].app,
        snapshot=lambda _d: sample,
        save_snapshots=lambda _c, _d: {".odt": sample},
    )
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.check_edits", return_value=[]),
    ):
        recs, _ctx = run_files_in_session(
            MagicMock(),
            [f_a, f_b],
            [["replace a word"]],
            lo_version_getter=lambda _c: (26, 8),
            restart_office=fake_restart,
            is_office_dead=lambda: office_dead[0],
            open_file=fake_open,
            close_doc=lambda _d: None,
        )
    assert len(restarts) == 1
    assert recs[0].file == str(f_a) and recs[0].unusable
    assert recs[1].file == str(f_b) and not recs[1].unusable and not recs[1].failures


def test_run_files_in_session_recycles_when_close_kills_office(tmp_path: Path) -> None:
    f_a = tmp_path / "a.docx"
    f_b = tmp_path / "b.docx"
    f_a.write_bytes(b"a")
    f_b.write_bytes(b"b")
    sample = sample_writer_snapshot()
    office_dead = [False]
    restarts: list[int] = []

    def fake_open(_ctx: Any, path: Path) -> tuple[Any | None, str]:
        if office_dead[0]:
            raise DisposedException("bridge disposed", None)
        doc = MagicMock()
        doc.tag_key = path.read_bytes().decode("ascii")
        return doc, ""

    def fake_close(doc: Any) -> None:
        if doc.tag_key == "a":
            office_dead[0] = True

    def fake_restart() -> Any:
        office_dead[0] = False
        restarts.append(1)
        return MagicMock()

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.app = replace(
        TARGETS["writer"].app,
        snapshot=lambda _d: sample,
        save_snapshots=lambda _c, _d: {".odt": sample},
    )
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.check_edits", return_value=[]),
    ):
        recs, _ctx = run_files_in_session(
            MagicMock(),
            [f_a, f_b],
            [["replace a word"]],
            lo_version_getter=lambda _c: (26, 8),
            restart_office=fake_restart,
            is_office_dead=lambda: office_dead[0],
            open_file=fake_open,
            close_doc=fake_close,
        )
    assert len(restarts) == 1
    assert recs[0].file == str(f_a) and not recs[0].unusable and not recs[0].failures
    assert recs[1].file == str(f_b) and recs[1].names == ["replace a word"]
    assert not recs[1].unusable and not recs[1].failures


def test_files_and_tag_cli_validation_and_coordinator(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    doc_a = tmp_path / "a.docx"
    doc_b = tmp_path / "b.docx"
    doc_a.write_bytes(b"a")
    doc_b.write_bytes(b"b")

    with pytest.raises(ValueError, match="unknown tag"):
        validate_tag("no_such_tag")

    # --files rejected for apps other than Writer and Calc, --tag rejected without --files, and --files cannot combine with --recipe.
    assert main(["--app", "impress", "--files", str(tmp_path), "--each"]) == 2
    assert "--files is only supported for --app writer, calc, or calc-random" in capsys.readouterr().err
    assert main(["--app", "calc", "--files", str(tmp_path), "--tag", "tables", "--each"]) == 2
    assert "--tag is only supported for --app writer" in capsys.readouterr().err
    assert main(["--workbook", "ledger", "--each"]) == 2
    assert "--workbook requires --app calc-random" in capsys.readouterr().err
    assert main(["--tag", "tables", "--each"]) == 2
    assert "--tag requires --files" in capsys.readouterr().err
    assert main(["--files", str(tmp_path), "--recipe", "table_first", "--each"]) == 2
    assert "--files cannot be combined with --recipe or --recipes" in capsys.readouterr().err

    # --files with --summary is rejected by parser.error (SystemExit(2)).
    with pytest.raises(SystemExit) as exc_info:
        main(["--summary", str(tmp_path / "out.jsonl"), "--files", str(tmp_path)])
    assert exc_info.value.code == 2

    # Empty folder with --files exits 2 and names the supported extensions.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert main(["--files", str(empty_dir), "--each"]) == 2
    empty_err = capsys.readouterr().err
    for ext in (".doc", ".docx", ".odt", ".rtf"):
        assert ext in empty_err

    # --out naming an input document (directly or via hard link) is refused before running.
    alias = tmp_path / "alias.jsonl"
    os.link(doc_a, alias)
    try:
        with patch("tests.edit_checks.run.run_file_sequences", return_value=([], 0)):
            assert main(["--files", str(tmp_path), "--actions", "replace a word", "--out", str(doc_a)]) == 2
            assert main(["--files", str(tmp_path), "--actions", "replace a word", "--out", str(alias)]) == 2
        capsys.readouterr()
    finally:
        alias.unlink(missing_ok=True)

    # --tag matching no files prints a clear notice.
    with patch("tests.edit_checks.run.run_file_sequences", return_value=([], 0)):
        assert main(["--files", str(tmp_path), "--tag", "nested_tables", "--actions", "replace a word"]) == 0
    assert "No files matched --tag 'nested_tables'." in capsys.readouterr().out

    # Coordinator partitions files across workers and preserves file order in --out.
    seen_plans: list[dict[str, Any]] = []

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], None]:
        try:
            results: list[WorkerResult] = []
            for spec in specs:
                plan_path = Path(spec.cmd[spec.cmd.index("--worker-plan") + 1])
                out_path = Path(spec.cmd[spec.cmd.index("--worker-out") + 1])
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                seen_plans.append(plan)
                write_jsonl(
                    out_path,
                    [
                        SequenceRecord(
                            names=seq,
                            failures=[],
                            seconds=0.1,
                            skipped=[],
                            seed=0,
                            file=fpath,
                            file_size=1,
                            tags=("tables",),
                        )
                        for fpath in plan["files"]
                        for seq in plan["sequences"]
                    ],
                )
                results.append(WorkerResult(index=spec.index, files=[], returncode=0))
            return results, None
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    out_file = tmp_path / "out.jsonl"
    with (
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
    ):
        recs, rc = run_file_sequences(
            [doc_a, doc_b],
            [["replace a word"]],
            workers=2,
            tag="tables",
            out_file=out_file,
            lo_python="/fake/python",
        )
    assert rc == 0
    assert len(seen_plans) == 2
    assert all(p["tag"] == "tables" for p in seen_plans)
    assert [r.file for r in recs] == [str(doc_a), str(doc_b)]
    assert len(load_jsonl(out_file)) == 2


def test_recipe_cli_resolution_jsonl_replay_and_worker_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--recipe / --recipes all resolve Writer recipes, write JSON into --out, and include --recipe in replay commands."""
    assert resolve_recipes() is None
    by_name = resolve_recipes(recipe_arg="table_first")
    assert by_name is not None and len(by_name) == 1 and by_name[0].name == "table_first"

    rec_json = by_name[0].to_json()
    assert resolve_recipes(recipe_arg=rec_json) == by_name

    rand_list = resolve_recipes(recipe_arg="random:5:4")
    assert rand_list is not None and len(rand_list) == 1 and len(rand_list[0].parts) == 4

    all_recs = resolve_recipes(recipes_arg="all")
    assert all_recs == list(RECIPES)

    with pytest.raises(ValueError, match="only supported with --app writer"):
        resolve_recipes(recipe_arg="table_first", app="calc")
    with pytest.raises(ValueError, match="at most one"):
        resolve_recipes(recipe_arg="table_first", recipes_arg="all")

    # --out JSONL holds recipe as native JSON and round-trips into SequenceRecord.
    fail_rec = SequenceRecord(
        names=["set a cell"],
        failures=[{"check": "neighbours", "action": "set a cell", "details": "table diff"}],
        seconds=0.3,
        skipped=[],
        seed=5,
        recipe=rec_json,
    )
    out_path = tmp_path / "recipes.jsonl"
    write_jsonl(out_path, [fail_rec])
    raw_line = json.loads(out_path.read_text(encoding="utf-8").strip())
    assert raw_line["recipe"] == by_name[0].to_dict()

    reloaded = load_jsonl(out_path)
    assert reloaded[0].recipe == rec_json
    assert Recipe.from_json(reloaded[0].recipe or "") == by_name[0]

    # Replay command includes --recipe with parseable JSON; both summary and record line show it.
    cmd = replay_command(["set a cell"], seed=5, recipe=rec_json)
    assert "--recipe " in cmd
    assert rec_json in cmd
    summary = format_summary(reloaded)
    assert cmd in summary
    rec_line = format_record_line(reloaded[0])
    assert "[table_first]" in rec_line
    assert cmd in rec_line

    # Combining --recipes all with --actions fans out across every hand-written recipe in worker plans.
    seen_jobs: list[dict[str, Any]] = []

    def fake_run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], None]:
        try:
            for spec in specs:
                plan_path = Path(spec.cmd[spec.cmd.index("--worker-plan") + 1])
                w_out = Path(spec.cmd[spec.cmd.index("--worker-out") + 1])
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                seen_jobs.extend(plan["jobs"])
                write_jsonl(
                    w_out,
                    [
                        SequenceRecord(
                            names=j["names"], failures=[], seconds=0.1, skipped=[], seed=0, recipe=j["recipe"]
                        )
                        for j in plan["jobs"]
                    ],
                )
            return [WorkerResult(index=s.index, files=[], returncode=0) for s in specs], None
        finally:
            for spec in specs:
                if spec.cleanup is not None:
                    spec.cleanup()

    with (
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=fake_run_workers),
    ):
        records, rc = run_sequences(
            [["set a cell"]],
            app="writer",
            workers=2,
            recipes=RECIPES[:3],
            out_file=out_path,
            lo_python="/fake/python",
        )
    assert rc == 0
    assert len(records) == 3
    assert [parse_recipe_spec(r.recipe or "").name for r in records] == [r.name for r in RECIPES[:3]]
    assert len(seen_jobs) == 3

    # CLI rejects --recipe with --app calc and with --summary.
    assert main(["--app", "calc", "--actions", "write_value", "--recipe", "table_first"]) == 2
    assert "only supported with --app writer" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc_info:
        main(["--summary", str(out_path), "--recipe", "table_first"])
    assert exc_info.value.code == 2


def test_collect_setup_calls_and_worker_applies_setup_before_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """App targets expose setup_before, chains deduplicate shared setup calls, and _run_worker runs them before snapshotting."""
    for name in (
        "set_borders_none",
        "cf_remove_one",
        "sheet_unhide",
        "sheet_unprotect",
        "sheet_switch_back",
        "pivot_refresh",
        "write_formatted_strings",
    ):
        assert TARGETS["calc"].setup_before.get(name), name
    for name in ("slide_set_master", "design_apply_twice"):
        assert TARGETS["impress"].setup_before.get(name), name

    # Shared setup calls in a chain run once in first-seen order; distinct setup calls all run once.
    impress_setup = _collect_setup_calls(["slide_set_master", "design_apply_twice"], TARGETS["impress"].setup_before)
    assert impress_setup == [("design_apply", {"design": "beehive"})]
    calc_setup = _collect_setup_calls(["sheet_unhide", "sheet_unprotect", "sheet_unhide"], TARGETS["calc"].setup_before)
    assert calc_setup == [
        ("sheet_create", {"sheet": "Spare"}),
        ("sheet_hide", {"sheet": "Spare", "visible": False}),
        ("sheet_create", {"sheet": "Locked"}),
        ("sheet_protect", {"sheet": "Locked", "protect": True}),
    ]
    assert _collect_setup_calls(["write_value"], TARGETS["calc"].setup_before) == []
    # Protecting or hiding a shared fixture sheet would break earlier edits and sibling setups in a chain.
    for action_name, calls in TARGETS["calc"].setup_before.items():
        for tool_name, tool_args in calls:
            if tool_name in ("sheet_hide", "sheet_protect"):
                assert tool_args.get("sheet") not in ("Sales", "Costs", "Summary"), (
                    f"{action_name} setup {tool_name} must not target shared fixture sheet {tool_args.get('sheet')!r}"
                )

    plan_path = tmp_path / "setup_plan.json"
    out_path = tmp_path / "setup_out.jsonl"
    plan_path.write_text(
        json.dumps({
            "app": "calc",
            "jobs": [
                {"names": ["sheet_unhide", "sheet_unprotect"], "recipe": None, "seed": 0},
                {"names": ["write_value"], "recipe": None, "seed": 0},
            ],
            "timeout": 30,
        }),
        encoding="utf-8",
    )

    @contextmanager
    def _open_ok(_ctx: Any) -> Iterator[tuple[Any, Any]]:
        yield MagicMock(), lambda: None

    fake_target = MagicMock()
    fake_target.actions = TARGETS["calc"].actions
    fake_target.setup_before = TARGETS["calc"].setup_before
    fake_target.open_doc = _open_ok
    fake_target.app.doc_type = "calc"
    fake_target.app.snapshot.return_value = {"base": True}
    fake_target.app.save_snapshots.return_value = {".ods": {"base": True}}

    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._open_keeper.return_value = None

    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    setup_seen: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
    check_kwargs: list[tuple[Any, Any]] = []

    def fake_apply_setup(_ctx: Any, _doc: Any, _doc_type: str, label: str, calls: Any) -> None:
        setup_seen.append((label, list(calls)))

    def fake_check_edits(*_args: Any, initial_snapshot: Any, initial_saved: Any, **_kw: Any) -> list[Any]:
        check_kwargs.append((initial_snapshot, initial_saved))
        return []

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"calc": fake_target}),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.apply_setup", side_effect=fake_apply_setup),
        patch("tests.edit_checks.run.check_edits", side_effect=fake_check_edits),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)
    assert exit_info.value.code == 0
    assert setup_seen == [
        (
            "sheet_unhide,sheet_unprotect",
            [
                ("sheet_create", {"sheet": "Spare"}),
                ("sheet_hide", {"sheet": "Spare", "visible": False}),
                ("sheet_create", {"sheet": "Locked"}),
                ("sheet_protect", {"sheet": "Locked", "protect": True}),
            ],
        )
    ]
    # Sequence with setup passes None so check_edits snapshots after setup; sequence without setup reuses base.
    assert check_kwargs[0] == (None, None)
    assert check_kwargs[1] == ({"base": True}, {".ods": {"base": True}})


def test_inproc_files_run_loses_only_the_crashed_chain_and_reuses_an_undone_doc(tmp_path: Path) -> None:
    f_doc = tmp_path / "a.docx"
    f_doc.write_bytes(b"a")
    f_second = tmp_path / "b.docx"
    f_second.write_bytes(b"b")
    calls: list[str] = []
    restarts: list[int] = []
    sessions: list[int] = []

    class FakeSession:
        def __init__(self) -> None:
            sessions.append(1)

        def open(self, _path: str) -> dict[str, Any]:
            calls.append("open")
            return {"error": "", "disposed": False, "reason": ""}

        def snapshot(self, _tag: str | None) -> dict[str, Any]:
            calls.append("snapshot")
            return {"error": "", "disposed": False, "tags": [], "skip": False}

        def run(self, names: list[str], _seed: int) -> dict[str, Any]:
            calls.append(names[0])
            if names[0] == "add a paragraph after":
                return {"error": "DisposedException: gone", "disposed": True}
            failures = []
            if names[0] == "replace a word":
                failures = [{"check": "neighbours", "action": names[0], "details": "body[0]"}]
            return {"error": "", "disposed": False, "failures": failures, "skipped": [], "not_rolled_back": False}

        def close(self) -> dict[str, Any]:
            calls.append("close")
            return {"error": "", "disposed": False}

    def fake_restart() -> Any:
        restarts.append(1)
        return MagicMock()

    recs, _ctx = run_files_in_session(
        MagicMock(),
        [f_doc, f_second],
        [["replace a word"], ["add a paragraph after"], ["add a comment"]],
        lo_version_getter=lambda _c: (26, 8),
        restart_office=fake_restart,
        new_session=lambda _ctx: FakeSession(),
        inproc=True,
    )

    assert [[f["check"] for f in r.failures] for r in recs] == [["neighbours"], ["worker"], []] * 2
    assert not any(r.not_run for r in recs)
    assert len(restarts) == 2
    # One session per LibreOffice, not one per file.
    assert len(sessions) == 3
    # The undone failure keeps the open copy; the new office after the crash needs new snapshots.
    assert calls == [
        "open", "snapshot", "replace a word", "add a paragraph after",
        "open", "snapshot", "add a comment", "close",
    ] * 2
    assert "replay: python tests/edit_checks/run.py --files" in format_record_line(recs[1])


@pytest.mark.parametrize(("doc_type", "documents"), [("writer", 2), ("calc", 1)])
def test_session_opens_a_new_writer_object_document_for_each_sequence(doc_type: str, documents: int) -> None:
    opened: list[int] = []

    @contextmanager
    def open_doc(_ctx: Any) -> Iterator[tuple[Any, Callable[[], None]]]:
        opened.append(1)
        yield MagicMock(), lambda: None

    target = MagicMock()
    target.actions = []
    target.setup_before = {}
    target.open_doc = open_doc
    target.app.doc_type = doc_type
    with patch.dict("tests.edit_checks.run.TARGETS", {"x-objects": target}), patch("tests.edit_checks.run.check_edits", return_value=[]):
        session = DocSession(MagicMock(), app="x-objects")
        for _idx in range(2):
            assert not session.run([], None, 0)["error"]

    assert len(opened) == documents


def test_inproc_files_run_stops_a_file_whose_first_snapshots_fail(tmp_path: Path) -> None:
    f_doc = tmp_path / "a.docx"
    f_doc.write_bytes(b"a")
    restarts: list[int] = []

    class FakeSession:
        def open(self, _path: str) -> dict[str, Any]:
            return {"error": "", "disposed": False, "reason": ""}

        def snapshot(self, _tag: str | None) -> dict[str, Any]:
            return {"error": "DisposedException: gone", "disposed": True, "tags": [], "skip": False}

    def fake_restart() -> Any:
        restarts.append(1)
        return MagicMock()

    recs, _ctx = run_files_in_session(
        MagicMock(),
        [f_doc],
        [["replace a word"], ["add a comment"]],
        lo_version_getter=lambda _c: (26, 8),
        restart_office=fake_restart,
        new_session=lambda _ctx: FakeSession(),
        inproc=True,
    )

    assert [r.not_run for r in recs] == [False, True]
    assert recs[0].failures[0]["check"] == "worker"
    assert len(restarts) == 1


def test_known_chain_save_failure_and_missing_undo_step_are_left_out() -> None:
    known: dict[tuple[str, Any], str] = {("import styles", "save"): "lost on save", ("import styles", "undo"): "no undo step"}
    record = SequenceRecord(
        names=["import styles", "replace a word"],
        failures=[
            {"check": "save", "action": "replace a word", "details": "styles differ", "chain": True},
            {"check": "undo", "action": "import styles", "details": "expected 1 undo step, got 0"},
            {"check": "undo", "action": "replace a word", "details": "expected 1 undo step, got 0"},
        ],
        seconds=0.1,
        skipped=[],
    )
    [filtered], omitted = filter_known_failures([record], known)
    assert omitted == 2
    assert [(f["action"], f["check"]) for f in filtered.failures] == [("replace a word", "undo")]


def test_known_save_failure_of_one_format_does_not_hide_the_other() -> None:
    known: dict[tuple[str, Any], str] = {("import styles", "save.docx"): "lost in .docx"}

    def run_filter(details: str) -> tuple[list[dict[str, Any]], int]:
        record = SequenceRecord(
            names=["import styles"], failures=[{"check": "save", "action": "import styles", "details": details}], seconds=0.1, skipped=[]
        )
        [filtered], omitted = filter_known_failures([record], known)
        assert record.failures[0]["details"] == details
        return filtered.failures, omitted

    assert run_filter("[.docx] body: a") == ([], 1)
    kept, omitted = run_filter("[.docx] body: a\n[.odt] body: a")
    assert omitted == 1
    assert [f["details"] for f in kept] == ["[.odt] body: a"]


def test_every_known_save_failure_names_its_format() -> None:
    bare = [(name, key) for name, target in TARGETS.items() for key in target.known_for_version((26, 2)) if key[1] == "save"]
    bare += [("two_ways", key) for key in two_ways.KNOWN_FAILURES if key[1] == "save"]
    assert bare == []


@pytest.mark.parametrize("crash_check", ["timeout", "worker"])
def test_each_does_not_report_xpass_after_timeout_or_worker_failure(
    crash_check: str, capsys: pytest.CaptureFixture[str]
) -> None:
    record = SequenceRecord(
        names=["pivot_refresh"],
        failures=[{"check": crash_check, "action": "pivot_refresh", "details": "stopped"}],
        seconds=0.1,
        skipped=[],
        app="calc",
    )
    with patch("tests.edit_checks.run.run_sequences", return_value=([record], 0)):
        rc = main(["--app", "calc", "--each"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "XPASS" not in out
    assert f"pivot_refresh [{crash_check}]: stopped" in out


def test_run_files_in_session_reopens_a_copy_that_was_not_undone(tmp_path: Path) -> None:
    """A Word file with a chart is not undone, so the next chain must not run on the edited copy."""
    path = tmp_path / "chart.docx"
    path.write_bytes(b"chart")
    sample = sample_writer_snapshot()
    opens: list[Path] = []

    def fake_open(_ctx: Any, work: Path) -> tuple[Any, str]:
        opens.append(work)
        return MagicMock(), ""

    def fake_check_edits(_ctx: Any, doc: Any, app: Any, _actions: Any, **_kw: Any) -> list[Failure]:
        app.can_undo(doc)
        return []

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.app = replace(
        TARGETS["writer"].app,
        snapshot=lambda _doc: sample,
        save_snapshots=lambda _ctx, _doc: {".odt": sample},
        can_undo=lambda _doc: False,
    )
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.check_edits", side_effect=fake_check_edits),
    ):
        run_files_in_session(
            MagicMock(),
            [path],
            [["replace a word"], ["add a comment"]],
            lo_version_getter=lambda _c: (26, 8),
            restart_office=MagicMock(),
            open_file=fake_open,
            close_doc=lambda _d: None,
        )
    assert len(opens) == 2
