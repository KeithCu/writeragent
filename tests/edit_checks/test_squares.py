# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python unit tests (no LibreOffice) for :mod:`tests.edit_checks.squares` and map runner/report."""

from __future__ import annotations

import itertools
from pathlib import Path
import random
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.core import App, Failure
from tests.edit_checks.recipes import ALLOWED_PLACES, PLACES, Recipe
from tests.edit_checks.run import (
    group_squares_by_document,
    load_square_jsonl,
    main as run_main,
    plan_map,
    reconcile_square_results,
    run_square_batch,
    write_square_jsonl,
)
from tests.edit_checks.squares import (
    CONTENTS,
    NO_CONTENT,
    SURROUNDINGS,
    Square,
    SquareRecord,
    all_squares,
    classify_square,
    document_for,
    edit_for,
    format_square_record_line,
    is_not_possible,
    merge_square_records,
    plan,
    replay_square_command,
    target_text_for,
)


def _covered_tuples(squares: list[Square], strength: int) -> set[tuple[tuple[int, ...], tuple[str, ...]]]:
    combos = tuple(itertools.combinations(range(4), strength))
    out: set[tuple[tuple[int, ...], tuple[str, ...]]] = set()
    for sq in squares:
        sides = (sq.place, sq.content, sq.action, sq.surroundings)
        for combo in combos:
            out.add((combo, tuple(sides[i] for i in combo)))
    return out


def test_all_squares_dimensions_and_contentless_actions() -> None:
    squares = all_squares()
    # 3 content actions * len(CONTENTS) + 2 contentless actions (delete, restyle) = 41 per (place, surroundings).
    expected = len(PLACES) * (3 * len(CONTENTS) + 2) * len(SURROUNDINGS)
    assert len(squares) == expected
    assert len({sq.id for sq in squares}) == expected

    # Delete and restyle carry NO_CONTENT and reject content values.
    for act in ("delete", "restyle"):
        act_squares = [sq for sq in squares if sq.action == act]
        assert len(act_squares) == len(PLACES) * len(SURROUNDINGS)
        assert all(sq.content == NO_CONTENT for sq in act_squares)
        with pytest.raises(ValueError, match="takes no content"):
            Square("body", "paragraph", act, "plain")

    # Round-trip Square.id <-> Square.parse.
    for sq in squares[:40]:
        assert Square.parse(sq.id) == sq
    with pytest.raises(ValueError, match="invalid square"):
        Square.parse("body/paragraph/replace")


def test_rules_table_not_possible_refused_and_known_bug() -> None:
    # Footnote in header is not_possible via recipes.ALLOWED_PLACES.
    fn_hdr = Square("header", "footnote", "after", "plain")
    rule = classify_square(fn_hdr)
    assert rule is not None and rule.verdict == "not_possible"
    assert is_not_possible(fn_hdr)

    # Page break outside body is not_possible; page break replace is not_possible even in body.
    assert is_not_possible(Square("table_cell", "page_break", "before", "plain"))
    assert is_not_possible(Square("body", "page_break", "replace", "plain"))
    assert not is_not_possible(Square("body", "page_break", "before", "plain"))

    # Inserting before/after inside table cells is refused_by_design (except footnote_insert).
    for place in ("table_cell", "nested_table_cell"):
        for act in ("before", "after"):
            r = classify_square(Square(place, "paragraph", act, "plain"))
            assert r is not None and r.verdict == "refused_by_design"
        fn_rule = classify_square(Square(place, "footnote", "after", "plain"))
        assert fn_rule is None

    # HTML table into table_cell is refused_by_design; into footnote is not_possible.
    tbl_cell_rule = classify_square(Square("table_cell", "table", "replace", "plain"))
    assert tbl_cell_rule is not None and tbl_cell_rule.verdict == "refused_by_design"
    assert is_not_possible(Square("footnote", "table", "replace", "plain"))

    # Text frames carry a known_bug rule for .docx reload.
    frame_rule = classify_square(Square("text_frame", "paragraph", "replace", "plain"))
    assert frame_rule is not None and frame_rule.verdict == "known_bug" and frame_rule.bug_id

    # Every not_possible square from ALLOWED_PLACES agrees with recipes.py.
    for place in PLACES:
        if place not in ALLOWED_PLACES["picture"]:
            assert is_not_possible(Square(place, "picture", "replace", "plain"))


def test_plan_covers_all_pairs_and_triples_excludes_not_possible_and_is_seeded() -> None:
    universe = all_squares()
    possible = [sq for sq in universe if not is_not_possible(sq)]

    # strength=2: covers every possible pair, never plans a not_possible square, deterministic per seed.
    plan2_a = plan(universe, strength=2, seed=42)
    plan2_b = plan(universe, strength=2, seed=42)
    plan2_other = plan(universe, strength=2, seed=99)
    assert plan2_a == plan2_b
    assert plan2_a != plan2_other
    assert all(not is_not_possible(sq) for sq in plan2_a)
    assert len(plan2_a) < len(possible)
    assert _covered_tuples(plan2_a, 2) == _covered_tuples(possible, 2)

    # strength=3: covers every possible triple, never plans a not_possible square.
    plan3_a = plan(universe, strength=3, seed=7)
    plan3_b = plan(universe, strength=3, seed=7)
    assert plan3_a == plan3_b
    assert all(not is_not_possible(sq) for sq in plan3_a)
    assert len(plan3_a) < len(possible)
    assert _covered_tuples(plan3_a, 3) == _covered_tuples(possible, 3)

    # strength=4: returns the whole map of possible squares and zero not_possible squares.
    plan4 = plan(universe, strength=4, seed=0)
    assert plan4 == possible
    assert all(not is_not_possible(sq) for sq in plan4)

    with pytest.raises(ValueError, match="strength"):
        plan(universe, strength=5, seed=0)


def test_document_for_every_place_and_surroundings_is_valid_recipe() -> None:
    """All 80 (place, surroundings) combinations build valid JSON-round-tripping Recipes."""
    seen_names: set[str] = set()
    for place in PLACES:
        for surroundings in SURROUNDINGS:
            sq = Square(place, NO_CONTENT, "delete", surroundings)
            recipe = document_for(sq)
            assert recipe.name not in seen_names
            seen_names.add(recipe.name)
            assert Recipe.from_json(recipe.to_json()) == recipe
            # Target text is embedded in the recipe.
            assert target_text_for(place) in recipe.to_json()


def test_edit_for_builds_calls_and_enforces_rules() -> None:
    rng = random.Random(0)
    dummy_view: dict[str, Any] = {}
    for sq in all_squares():
        rule = classify_square(sq)
        if rule is not None and rule.verdict == "not_possible":
            with pytest.raises(ValueError, match="not possible"):
                edit_for(sq)
            continue
        action = edit_for(sq)
        call = action.make(dummy_view, rng)
        assert call is not None
        expected_refused = rule is not None and rule.verdict == "refused_by_design"
        assert call.expect_refused is expected_refused


def test_map_report_merges_two_files_newest_wins_and_prints_grid_and_replays(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two nightly JSONL files add up, newest result overrides older, not_run never erases earlier runs."""
    sq_pass = Square("body", "paragraph", "replace", "plain")
    sq_fail_then_pass = Square("header", "paragraph", "replace", "plain")
    sq_pass_then_fail = Square("footer", "link", "after", "table_next")
    sq_refused = Square("table_cell", "paragraph", "after", "plain")
    sq_bug = Square("text_frame", "paragraph", "replace", "plain")

    night1 = tmp_path / "night1.jsonl"
    night2 = tmp_path / "night2.jsonl"

    write_square_jsonl(
        night1,
        [
            SquareRecord(sq_pass.id, "passed", [], 1.1, seed=0, timestamp=100.0),
            SquareRecord(
                sq_fail_then_pass.id,
                "failed",
                [{"check": "landed", "action": sq_fail_then_pass.id, "details": "missed header"}],
                1.2,
                seed=3,
                timestamp=100.0,
            ),
            SquareRecord(sq_pass_then_fail.id, "passed", [], 1.0, seed=0, timestamp=100.0),
            SquareRecord(sq_refused.id, "refused_by_design", [], 0.8, seed=0, timestamp=100.0),
        ],
    )
    write_square_jsonl(
        night2,
        [
            # Newest run fixes sq_fail_then_pass, breaks sq_pass_then_fail, and records sq_bug.
            SquareRecord(sq_fail_then_pass.id, "passed", [], 1.0, seed=0, timestamp=200.0),
            SquareRecord(
                sq_pass_then_fail.id,
                "failed",
                [{"check": "neighbours", "action": sq_pass_then_fail.id, "details": "body changed"}],
                1.5,
                seed=5,
                fresh_rerun="failed_fresh",
                timestamp=200.0,
            ),
            SquareRecord(
                sq_bug.id,
                "known_bug",
                [{"check": "save", "action": sq_bug.id, "details": "[.docx] frames missing"}],
                2.0,
                seed=0,
                bug_id="LO-DOCX-FRAME",
                timestamp=200.0,
            ),
            # A not_run entry from an interrupted night2 must not erase night1's passed result for sq_pass.
            SquareRecord(sq_pass.id, "not_tried", [], 0.0, seed=0, not_run=True),
        ],
    )

    merged = merge_square_records([load_square_jsonl(night1), load_square_jsonl(night2)])
    assert merged[sq_pass.id].verdict == "passed"
    assert merged[sq_fail_then_pass.id].verdict == "passed"
    assert merged[sq_pass_then_fail.id].verdict == "failed"
    assert merged[sq_refused.id].verdict == "refused_by_design"
    assert merged[sq_bug.id].verdict == "known_bug"

    # CLI --map-report across both files prints counts, grid, and the single active failure with replay line.
    rc = run_main(["--map-report", str(night1), str(night2)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "passed             2" in out
    assert "refused by design  1" in out
    assert "known bug          1" in out
    assert "failed             1" in out
    assert f"total              {len(all_squares())}" in out
    assert "Grid (place x content;" in out
    assert sq_pass_then_fail.id in out
    assert replay_square_command(sq_pass_then_fail.id, seed=5) in out
    assert sq_fail_then_pass.id not in out.split("Failures (1):")[1]

    # Passing the files in reverse order still respects timestamps when both records carry them.
    merged_rev = merge_square_records([load_square_jsonl(night2), load_square_jsonl(night1)])
    assert merged_rev[sq_fail_then_pass.id].verdict == "passed"
    assert merged_rev[sq_pass_then_fail.id].verdict == "failed"


def test_run_square_batch_reuses_doc_and_reruns_failure_fresh() -> None:
    """Shared-doc reuse builds once for same (place, surroundings) and re-runs failures fresh to diagnose residue."""
    sq1 = Square("body", "paragraph", "replace", "plain")
    sq2 = Square("body", "link", "replace", "plain")
    sq_bug = Square("text_frame", "paragraph", "replace", "plain")

    builds: list[str] = []

    def fake_build(_doc: Any, recipe: Recipe) -> None:
        builds.append(recipe.name)

    fake_app: App[dict[str, int], Any] = App(
        doc_type="writer",
        snapshot=lambda _doc: {"v": 1},
        differences=lambda b, a, _allowed: [] if b == a else ["diff"],
        save_snapshots=lambda _ctx, _doc: {".odt": {"v": 1}, ".docx": {"v": 1}},
        save_differences=lambda _h, _i, _f: [],
    )

    # Case 1: sq1 passes, sq2 reuses doc, fails on reused doc, then PASSES on fresh doc -> passed_fresh.
    call_outcomes: list[list[Failure]] = [
        [],  # sq1 passes -> doc stays reusable
        [Failure("neighbours", sq2.id, "leftover style")],  # sq2 fails on reused doc
        [],  # sq2 passes on fresh rerun -> diagnosed as residue
        [],  # sq_bug passes -> XPASS reported as failed
    ]

    def fake_check_edits(*_args: Any, **_kwargs: Any) -> list[Failure]:
        return call_outcomes.pop(0)

    with (
        patch("tests.edit_checks.run.build_recipe", side_effect=fake_build),
        patch("tests.edit_checks.run.check_edits", side_effect=fake_check_edits),
    ):
        recs = run_square_batch(None, object(), [sq1, sq2, sq_bug], app=fake_app)

    assert len(recs) == 3
    assert recs[0].verdict == "passed"
    assert recs[1].verdict == "failed"
    assert recs[1].fresh_rerun == "passed_fresh"
    assert "passed on fresh doc" in format_square_record_line(recs[1])
    # sq_bug passed unexpectedly -> XPASS flagged as failed so rule can be removed.
    assert recs[2].verdict == "failed"
    assert recs[2].failures[0]["check"] == "xpass"
    # Builds: 1 for sq1 (reused by sq2), 1 for sq2 fresh rerun, 1 for sq_bug = 3 total.
    assert builds == ["map_body_plain", "map_body_plain", "map_text_frame_plain"]


def test_plan_map_grouping_reconcile_and_cli_validation(capsys: pytest.CaptureFixture[str]) -> None:
    sq_a = Square("body", "paragraph", "replace", "plain")
    sq_b = Square("header", "paragraph", "replace", "plain")
    sq_c = Square("body", "link", "replace", "plain")
    assert group_squares_by_document([sq_a, sq_b, sq_c]) == [sq_a, sq_c, sq_b]

    limited = plan_map(map_mode="pairs", seed=1, limit=5)
    assert len(limited) == 5
    assert plan_map(square_spec=sq_a.id) == [sq_a]

    with pytest.raises(ValueError, match="--app writer"):
        plan_map(map_mode="pairs", app="calc")
    with pytest.raises(ValueError, match="cannot be combined"):
        plan_map(square_spec=sq_a.id, limit=2)

    # Dead worker reconciliation marks crashed square failed and remaining tail not_run.
    reconciled = reconcile_square_results(
        [sq_a, sq_b, sq_c],
        [[sq_a, sq_b, sq_c]],
        [[SquareRecord(sq_a.id, "passed", [], 0.5)]],
        [1],
        seed=2,
    )
    assert [r.verdict for r in reconciled] == ["passed", "failed", "not_tried"]
    assert reconciled[1].failures[0]["check"] == "worker"
    assert reconciled[2].not_run is True

    # Invalid --square returns exit code 2.
    assert run_main(["--square", "bad/spec"]) == 2
    assert "error:" in capsys.readouterr().err
