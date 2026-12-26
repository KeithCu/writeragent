# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python unit tests (no LibreOffice) for :mod:`tests.edit_checks.squares` and map runner/report."""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.core import App, Failure
from tests.edit_checks.recipes import ALLOWED_PLACES, PLACES, Recipe
from tests.edit_checks.run import (
    REPO_ROOT,
    SquareSession,
    group_squares_by_document,
    load_square_jsonl,
    main as run_main,
    plan_map,
    reconcile_square_results,
    write_square_jsonl,
)
from tests.edit_checks.squares import (
    CONTENTS,
    NO_CONTENT,
    RULES,
    SURROUNDINGS,
    Rule,
    Square,
    SquareRecord,
    all_squares,
    classify_square,
    document_for,
    edit_for,
    format_map_report,
    format_square_record_line,
    is_not_possible,
    merge_square_records,
    plan,
    replay_square_command,
    target_text_for,
    verdict_for_square,
)
from tests.edit_checks.test_recipes import _make_snap, _para

# Live RULES currently has no known_bug entry; unit tests of that verdict inject this rule.
_FRAME_KNOWN_BUG = Rule(
    verdict="known_bug",
    bug_id="TEST-DOCX-FRAME",
    check="save",
    save_format=".docx",
    reason="injected known_bug for verdict tests",
    match=lambda sq: sq.place == "text_frame",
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

    # Inserting before/after inside table cells is refused_by_design with INVALID_PARAM (except footnote_insert).
    for place in ("table_cell", "nested_table_cell"):
        for act in ("before", "after"):
            r = classify_square(Square(place, "paragraph", act, "plain"))
            assert r is not None and r.verdict == "refused_by_design" and r.code == "INVALID_PARAM"
        fn_rule = classify_square(Square(place, "footnote", "after", "plain"))
        assert fn_rule is None

    # HTML table replace into table_cell, nested_table_cell, or footnote is refused_by_design with TABLE_INSERT_FAILED.
    for place in ("table_cell", "nested_table_cell", "footnote"):
        tbl_rule = classify_square(Square(place, "table", "replace", "plain"))
        assert tbl_rule is not None and tbl_rule.verdict == "refused_by_design" and tbl_rule.code == "TABLE_INSERT_FAILED"

    # list_item is looked up as body for edit content, so plain/list/table/heading/page_break edits are possible.
    for content, act in (
        ("paragraph", "replace"),
        ("formatted_paragraph", "after"),
        ("bullet_list", "before"),
        ("table", "after"),
        ("heading", "replace"),
        ("page_break", "before"),
    ):
        assert classify_square(Square("list_item", content, act, "plain")) is None

    # Heading in header/footer/footnote stays not_possible per recipes.ALLOWED_PLACES.
    for place in ("header", "first_page_header", "footer", "footnote"):
        assert is_not_possible(Square(place, "heading", "replace", "plain"))

    # Text-frame paragraph replace is expected to pass: save comparison keeps the converted frame text.
    assert classify_square(Square("text_frame", "paragraph", "replace", "plain")) is None

    # Every not_possible square from ALLOWED_PLACES agrees with recipes.py.
    for place in PLACES:
        if place not in ALLOWED_PLACES["picture"]:
            assert is_not_possible(Square(place, "picture", "replace", "plain"))


def test_known_bug_verdict_requires_matching_check_and_save_format() -> None:
    """A known_bug square reports known_bug only on matching .docx save failures; landed/.odt/mixed failures fail."""
    sq = Square("text_frame", "paragraph", "replace", "plain")

    with patch("tests.edit_checks.squares.RULES", RULES + (_FRAME_KNOWN_BUG,)):
        # Matching .docx-only save failure -> known_bug.
        verdict, _fails, bug_id, _reason = verdict_for_square(
            sq,
            [{"check": "save", "action": sq.id, "details": "[.docx] frames missing\n[.docx] shapes[0].text changed"}],
        )
        assert verdict == "known_bug" and bug_id == "TEST-DOCX-FRAME"

        # A landed failure on a known_bug square must fail, not hide behind known_bug.
        v_landed, _, _, _ = verdict_for_square(
            sq, [{"check": "landed", "action": sq.id, "details": "edit landed in body, not frame"}]
        )
        assert v_landed == "failed"

        # An .odt save failure (or mixed .docx + .odt) must fail.
        v_odt, _, _, _ = verdict_for_square(
            sq, [{"check": "save", "action": sq.id, "details": "[.odt] frames missing"}]
        )
        assert v_odt == "failed"
        v_mixed, _, _, _ = verdict_for_square(
            sq, [{"check": "save", "action": sq.id, "details": "[.docx] frames missing\n[.odt] body diff"}]
        )
        assert v_mixed == "failed"

        # Passing unexpectedly -> XPASS reported as failed.
        v_xpass, xpass_fails, _, _ = verdict_for_square(sq, [])
        assert v_xpass == "failed" and xpass_fails[0]["check"] == "xpass"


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


def test_plan_is_identical_across_pythonhashseed_subprocesses() -> None:
    """Running plan() in separate Python processes with different PYTHONHASHSEED gives identical ids."""
    script = (
        "import json; "
        "from tests.edit_checks.squares import all_squares, plan; "
        "u = all_squares(); "
        "print(json.dumps([[s.id for s in plan(u, 2, 0)], [s.id for s in plan(u, 3, 0)]]))"
    )
    outputs: list[str] = []
    for hash_seed in ("1", "2"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(res.stdout.strip())
    parsed_a, parsed_b = json.loads(outputs[0]), json.loads(outputs[1])
    assert parsed_a == parsed_b
    assert len(parsed_a[0]) > 0 and len(parsed_a[1]) > len(parsed_a[0])


def test_document_for_every_place_and_surroundings_is_valid_recipe() -> None:
    """All 80 (place, surroundings) combinations build valid JSON-round-tripping Recipes with distinct plain/empty_doc."""
    seen_names: set[str] = set()
    for place in PLACES:
        by_surr: dict[str, Recipe] = {}
        for surroundings in SURROUNDINGS:
            sq = Square(place, NO_CONTENT, "delete", surroundings)
            recipe = document_for(sq)
            assert recipe.name not in seen_names
            seen_names.add(recipe.name)
            assert Recipe.from_json(recipe.to_json()) == recipe
            assert target_text_for(place) in recipe.to_json()
            by_surr[surroundings] = recipe
        assert by_surr["plain"].parts != by_surr["empty_doc"].parts, f"{place}: plain and empty_doc have identical parts"
        if place in ("table_cell", "nested_table_cell"):
            # Extra table sits immediately before the host table with no filler paragraph in between.
            tn_parts = by_surr["table_next"].parts
            assert tn_parts[0].kind == "table" and tn_parts[1].kind == "table", tn_parts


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
        assert call.expect_code == (rule.code if expected_refused and rule is not None else "")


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
                bug_id="TEST-DOCX-FRAME",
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

    # Grid severity: a partially passed cell still reports "." (not_tried > passed), and turns "OK" only when full.
    partial_report = format_map_report({sq_pass.id: SquareRecord(sq_pass.id, "passed", [], 1.0)})
    body_line = next(line for line in partial_report.splitlines() if line.startswith("body "))
    assert body_line.split()[1] == "."

    all_body_para = [sq for sq in all_squares() if sq.place == "body" and sq.content == "paragraph"]
    full_report = format_map_report({sq.id: SquareRecord(sq.id, "passed", [], 1.0) for sq in all_body_para})
    body_full_line = next(line for line in full_report.splitlines() if line.startswith("body "))
    assert body_full_line.split()[1] == "OK"


def test_square_session_reuses_doc_and_reruns_failure_fresh() -> None:
    """Shared-doc reuse builds once for same (place, surroundings), diagnoses residue, and keeps fresh failures."""
    sq1 = Square("body", "paragraph", "replace", "plain")
    sq2 = Square("body", "link", "replace", "plain")
    sq3 = Square("body", "heading", "replace", "plain")
    sq_bug = Square("text_frame", "paragraph", "replace", "plain")

    builds: list[str] = []

    def fake_build(_doc: Any, recipe: Recipe) -> None:
        builds.append(recipe.name)

    fake_app: App[dict[str, int], Any] = App(
        doc_type="writer",
        snapshot=lambda _doc: {"v": 1},
        differences=lambda b, a, _allowed: [] if b == a else ["diff"],
        save_snapshots=lambda _ctx, _doc: {".odt": {"v": 1}, ".docx": {"v": 1}},
        save_differences=lambda _h, _i, _f, _fmt="": [],
    )

    call_outcomes: list[list[Failure]] = [
        [],  # sq1 passes -> doc stays reusable
        [Failure("neighbours", sq2.id, "leftover style")],  # sq2 fails on reused doc
        [],  # sq2 passes on fresh rerun -> passed_fresh
        [],  # sq1 passes again -> doc reusable for sq3
        [Failure("neighbours", sq3.id, "reused failure")],  # sq3 fails on reused doc
        [Failure("landed", sq3.id, "fresh standalone failure")],  # sq3 fails fresh -> failed_fresh keeps fresh failure
        [],  # sq_bug passes -> XPASS reported as failed
    ]

    def fake_check_edits(*_args: Any, **_kwargs: Any) -> list[Failure]:
        return call_outcomes.pop(0)

    with (
        patch("tests.edit_checks.run.build_recipe", side_effect=fake_build),
        patch("tests.edit_checks.run.check_edits", side_effect=fake_check_edits),
        patch("tests.edit_checks.squares.RULES", RULES + (_FRAME_KNOWN_BUG,)),
    ):
        session = SquareSession(None, object(), app=fake_app)
        recs = [session.run_one(sq) for sq in (sq1, sq2, sq1, sq3, sq_bug)]

    assert len(recs) == 5
    assert recs[0].verdict == "passed"
    assert recs[1].verdict == "failed" and recs[1].fresh_rerun == "passed_fresh"
    assert "passed on fresh doc" in format_square_record_line(recs[1])
    assert recs[3].verdict == "failed" and recs[3].fresh_rerun == "failed_fresh"
    assert recs[3].failures == [
        {"check": "landed", "action": sq3.id, "details": "fresh standalone failure"}
    ]
    # sq_bug passed unexpectedly -> XPASS flagged as failed so rule can be removed.
    assert recs[4].verdict == "failed" and recs[4].failures[0]["check"] == "xpass"
    assert builds == [
        "map_body_plain",  # sq1 (reused by sq2)
        "map_body_plain",  # sq2 fresh rerun
        "map_body_plain",  # second sq1 (reused by sq3)
        "map_body_plain",  # sq3 fresh rerun
        "map_text_frame_plain",  # sq_bug
    ]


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


def _body_call(content: str, action: str) -> tuple[Any, str]:
    """Return the call for a ``body`` square and the random tag inside its generated tokens."""
    call = edit_for(Square("body", content, action, "plain")).make(_make_snap(body=[]), random.Random(0))
    assert call is not None
    tag = re.findall(r"(?:FirstPara|ItemOne|CellA)(\d+)", call.args["content"])[0]
    return call, tag


def _landed(call: Any, *elements: dict[str, Any]) -> bool:
    return call.landed(_make_snap(body=[]), _make_snap(body=list(elements)))


@pytest.mark.parametrize("action", ["before", "after", "replace"])
def test_two_paragraphs_landed_checks_order(action: str) -> None:
    call, tag = _body_call("two_paragraphs", action)
    first, second = _para(f"FirstPara{tag}"), _para(f"SecondPara{tag}")
    target = [] if action == "replace" else [_para(target_text_for("body"))]

    def around(*new: dict[str, Any]) -> bool:
        return _landed(call, *new, *target) if action == "before" else _landed(call, *target, *new)

    assert around(first, second)
    assert not around(second, first)


@pytest.mark.parametrize(
    ("content", "labels", "wrong_labels", "levels", "wrong_levels"),
    [
        ("bullet_list", ("", ""), ("1.", "2."), (0, 0), (0, 1)),
        ("numbered_list", ("1.", "2."), ("", ""), (0, 0), (0, 1)),
        ("nested_list", ("1.", "a."), ("", ""), (0, 1), (0, 0)),
    ],
)
def test_list_landed_checks_kind_order_and_level(
    content: str,
    labels: tuple[str, str],
    wrong_labels: tuple[str, str],
    levels: tuple[int, int],
    wrong_levels: tuple[int, int],
) -> None:
    call, tag = _body_call(content, "after")
    target = _para(target_text_for("body"))

    def items(item_labels: tuple[str, str], item_levels: tuple[int, int]) -> list[dict[str, Any]]:
        return [
            _para(f"{name}{tag}", numbering="List 1", level=level, list_label=label)
            for name, level, label in zip(("ItemOne", "ItemTwo"), item_levels, item_labels)
        ]

    assert _landed(call, target, *items(labels, levels))
    assert not _landed(call, target, *items(wrong_labels, levels))
    assert not _landed(call, target, *reversed(items(labels, levels)))
    assert not _landed(call, target, *items(labels, wrong_levels))


def test_table_landed_checks_cell_order() -> None:
    call, tag = _body_call("table", "after")
    target = _para(target_text_for("body"))

    def table(*letters: str) -> dict[str, Any]:
        cells = [(name, {}, [_para(f"Cell{ch}{tag}")]) for name, ch in zip(("A1", "B1", "A2", "B2"), letters)]
        return {"table_name": "Table1", "cells": cells}

    def landed(*letters: str) -> bool:
        return call.landed(_make_snap(body=[target]), _make_snap(body=[target, table(*letters)]))

    assert landed("A", "B", "C", "D")
    assert not landed("B", "A", "C", "D")


def test_page_break_after_the_only_paragraph_of_an_empty_document_is_not_a_square() -> None:
    assert is_not_possible(Square("body", "page_break", "after", "empty_doc"))
    assert not is_not_possible(Square("body", "page_break", "before", "empty_doc"))
    assert not is_not_possible(Square("body", "page_break", "after", "plain"))


def test_table_square_allows_one_empty_paragraph_behind_a_last_table() -> None:
    square = Square("body", "table", "after", "empty_doc")
    call = edit_for(square).make({}, random.Random(0))
    assert call is not None and call.allowed.added == 2
    needle = call.args["old_content"]
    cells = re.findall(r"<td>([^<]+)</td>", call.args["content"])

    table = {"cells": [(f"c{i}", {}, [_para(text)]) for i, text in enumerate(cells)]}

    def landed(before: list[dict[str, Any]], *after: dict[str, Any]) -> bool:
        return call.landed(_make_snap(body=before), _make_snap(body=list(after)))

    host = _para(needle)
    assert landed([host], host, table)
    assert landed([host], host, table, _para(""))
    assert not landed([host], host, table, _para("Stray"))
    # With a paragraph behind the target, no paragraph is added with the table.
    assert not landed([host, _para("Next.")], host, table, _para(""), _para("Next."))
