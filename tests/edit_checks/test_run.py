# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for sequence planning, partitioning, JSONL I/O, grouping, and summary in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import plugin
import plugin.framework.config as config_mod
from scripts import lo_kill
from scripts.uno_parallel import WorkerResult, WorkerSpec
from tests.edit_checks.recipes import RECIPES, Recipe, parse_recipe_spec
from tests.edit_checks.run import (
    TARGETS,
    SequenceRecord,
    _collect_setup_calls,
    _format_exception_details,
    _run_worker,
    filter_known_failures,
    format_record_line,
    format_summary,
    group_failures,
    load_jsonl,
    load_sequence_list,
    main,
    parse_action_names,
    partition_sequences,
    plan_sequences,
    reconcile_worker_results,
    replay_command,
    resolve_recipes,
    run_sequences,
    select_actions,
    write_jsonl,
)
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
    skip_line = format_record_line(loaded[1])
    assert skip_line.startswith("SKIP  delete the table, set a cell")
    assert "skipped by rule: set a cell" in skip_line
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
    jobs = [(seq, None) for seq in seqs]
    buckets = [jobs]
    done = [SequenceRecord(names=["set a cell"], failures=[], seconds=0.5, skipped=[], seed=2)]

    # Dead worker: first unfinished sequence becomes a worker failure, rest are marked not_run.
    reconciled = reconcile_worker_results(jobs, buckets, [done], [1], seed=2, interrupted=False)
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
        after_stop = reconcile_worker_results(jobs, buckets, [stopped], [rc], seed=2, interrupted=False)
        assert len(after_stop) == 3
        assert after_stop[0].failures == [{"check": check_kind, "action": "set a cell", "details": f"{check_kind} detail"}]
        assert after_stop[1].names == ["insert a row"] and not after_stop[1].failures and after_stop[1].not_run is True
        assert after_stop[2].names == ["delete a row"] and not after_stop[2].failures and after_stop[2].not_run is True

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
        SequenceRecord(names=["delete the table", "set a cell"], failures=[], seconds=0.4, skipped=["set a cell"]),
    ])
    assert clean_summary == "No failures (2 sequence(s), 1 skipped by rule)."


def test_app_targets_planning_replay_and_plan_json(tmp_path: Path) -> None:
    assert set(TARGETS) == {"writer", "calc", "impress", "draw"}
    for name, target in TARGETS.items():
        assert target.name == name
        assert target.app.doc_type == name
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


def test_known_failures_filtering_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    records = [
        # Direct known failure on insert_html_other_sheet.
        SequenceRecord(
            names=["insert_html_other_sheet", "write_value"],
            failures=[{"check": "neighbours", "action": "insert_html_other_sheet", "details": "active_sheet: 'Sales' -> 'Costs'"}],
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
        # Per-step undo bug on step 2 (shape_delete) must NOT be hidden by step 1's known undo failure.
        SequenceRecord(
            names=["slide_set_notes", "shape_delete"],
            failures=[
                {"check": "undo", "action": "slide_set_notes", "details": "undo list is empty after edit"},
                {"check": "undo", "action": "shape_delete", "details": "expected 1 undo step, got 2"},
            ],
            seconds=0.5,
            skipped=[],
            app="impress",
            lo_version=(26, 8),
        ),
        # Skipped sheet_delete must NOT hide a chain-level undo failure on write_value.
        SequenceRecord(
            names=["sheet_delete", "write_value"],
            failures=[{"check": "undo", "action": "write_value", "details": "real bug after skip", "chain": True}],
            seconds=0.5,
            skipped=["sheet_delete"],
            app="calc",
        ),
        # Repeated action in chain: chain-level save failure still sees slide_move_later between two shape_moves.
        SequenceRecord(
            names=["shape_move", "slide_move_later", "shape_move"],
            failures=[{"check": "save", "action": "shape_move", "details": "table size diff", "chain": True}],
            seconds=0.5,
            skipped=[],
            app="draw",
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
    assert format_record_line(filtered[0]).startswith("KNOWN  insert_html_other_sheet, write_value (1 omitted;")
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
        rc_live = main(["--app", "calc", "--actions", "insert_html_other_sheet,write_value", "--known"])
    assert rc_live == 0
    live_out = capsys.readouterr().out
    assert "KNOWN  insert_html_other_sheet, write_value (1 omitted;" in live_out
    assert "Known failures omitted: 1" in live_out


def test_run_worker_tolerates_close_error_after_loop_and_propagates_early_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close-time RuntimeError after all sequences finish is logged, not fatal; errors before the loop still fail."""
    plan_path = tmp_path / "plan.json"
    out_path = tmp_path / "out.jsonl"
    plan_path.write_text(
        json.dumps({"app": "draw", "jobs": [{"names": ["shape_rename"], "recipe": None}], "seed": 0, "timeout": 30}),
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
                {"names": ["replace a word"], "recipe": recipe_json},
                {"names": ["add a comment"], "recipe": recipe_json},
            ],
            "seed": 3,
            "timeout": 30,
        }),
        encoding="utf-8",
    )

    @contextmanager
    def _fresh_doc(*_a: Any, **_k: Any) -> Iterator[Any]:
        yield MagicMock()

    fake_target = MagicMock()
    fake_target.actions = TARGETS["writer"].actions
    fake_target.setup_before = {}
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
        patch("plugin.tests.testing_utils.TestingFactory.native_doc", side_effect=_fresh_doc),
    ):
        with pytest.raises(SystemExit) as exit_info:
            _run_worker(plan_path, out_path)

    assert exit_info.value.code == 0
    assert mock_build.call_count == 2
    assert seen_calls == [
        ({"open": 1}, {".odt": {"saved": 1}}),
        ({"open": 2}, {".odt": {"saved": 2}}),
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
                {"names": ["sheet_unhide", "sheet_unprotect"], "recipe": None},
                {"names": ["write_value"], "recipe": None},
            ],
            "seed": 0,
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
