# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.shrink` and the ``--shrink`` rules in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from dataclasses import replace
import functools
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.recipes import Part, Recipe
from tests.edit_checks.run import (
    SequenceRecord,
    filter_known_failures,
    format_group_screen,
    load_jsonl,
    main,
    shrink_in_session,
    shrink_targets,
    write_jsonl,
)
from tests.edit_checks.shrink import shrink

_NAMES = [f"edit {idx}" for idx in range(1, 9)]
_RECIPE = Recipe(
    "made up",
    (Part("paragraph"), Part("heading"), Part("table"), Part("bullet_list"), Part("link")),
)


def test_shrink_keeps_only_the_two_edits_the_failure_needs() -> None:
    def fails(names: list[str], recipe: Recipe | None) -> bool:
        return "edit 2" in names and "edit 6" in names

    found = shrink(_NAMES, None, fails)

    assert found.names == ["edit 2", "edit 6"]
    assert found.reproduced
    assert found.recipe is None


def test_shrink_keeps_only_the_table_part_and_then_drops_the_edit_it_made_needless() -> None:
    def fails(names: list[str], recipe: Recipe | None) -> bool:
        assert recipe is not None
        kinds = [part.kind for part in recipe.parts]
        # With the link in the document the failure needs "edit 1" too.
        return "table" in kinds and "edit 6" in names and ("link" not in kinds or "edit 1" in names)

    found = shrink(_NAMES, _RECIPE, fails)

    assert found.recipe is not None
    assert [part.kind for part in found.recipe.parts] == ["table"]
    assert found.names == ["edit 6"]


def test_shrink_stops_at_the_limit_on_tries_and_keeps_the_shortest_so_far() -> None:
    calls: list[list[str]] = []

    def fails(names: list[str], recipe: Recipe | None) -> bool:
        calls.append(names)
        return "edit 2" in names

    found = shrink(_NAMES, _RECIPE, fails, max_tries=3)

    assert len(calls) == 3
    assert found.tries == 3
    # The whole chain, then its first half, then the first half of that.
    assert found.names == ["edit 1", "edit 2"]


def test_shrink_drops_nothing_from_a_chain_that_does_not_fail_again() -> None:
    found = shrink(_NAMES, _RECIPE, lambda _names, _recipe: False)

    assert (found.names, found.recipe, found.tries, found.reproduced) == (_NAMES, _RECIPE, 1, False)


def _record(names: list[str], failures: list[tuple[str, str, str]], **kwargs: Any) -> SequenceRecord:
    return SequenceRecord(
        names=names,
        failures=[{"check": c, "action": a, "details": d} for c, a, d in failures],
        seconds=0.0,
        skipped=[],
        **kwargs,
    )


def test_shrink_in_session_follows_the_same_property_and_only_lists_other_failures() -> None:
    original = _record(["a", "b", "c"], [("neighbours", "b", "body[0].text: x != y")], seed=5)
    [target] = shrink_targets([original])

    def fake_run(ctx: Any, jobs: Any, **kwargs: Any) -> list[SequenceRecord]:
        [(names, _recipe, seed)] = jobs
        if "b" in names:
            # The edit that is blamed may differ; the check and property have to match.
            return [_record(names, [("neighbours", "a", "body[3].text: x != y")], seed=seed)]
        return [_record(names, [("neighbours", "a", "body[0].style: x != y")], seed=seed)]

    with patch("tests.edit_checks.run.run_chains_in_session", side_effect=fake_run):
        [result] = shrink_in_session(object(), [target])

    assert result["names"] == ["b"]
    assert result["reproduced"]
    assert [(o["check"], o["property"]) for o in result["others"]] == [("neighbours", "body.style")]


def test_shrink_in_session_ignores_known_failures_of_a_candidate() -> None:
    original = _record(["a", "b"], [("landed", "b", "edit did not land for args={}")])
    [target] = shrink_targets([original])
    known = {("a", "landed"): "why"}

    def fake_run(ctx: Any, jobs: Any, **kwargs: Any) -> list[SequenceRecord]:
        names = jobs[0][0]
        action = "b" if "b" in names else "a"
        return [_record(names, [("landed", action, "edit did not land for args={}")])]

    filtered = functools.partial(filter_known_failures, known=known)
    with (
        patch("tests.edit_checks.run.run_chains_in_session", side_effect=fake_run),
        patch("tests.edit_checks.run.filter_known_failures", side_effect=filtered),
    ):
        [result] = shrink_in_session(object(), [target], known=True)

    assert result["names"] == ["b"]


def test_group_screen_shows_the_twenty_biggest_groups_and_counts_the_rest() -> None:
    records = [_record(["a", "b"], [("landed", f"action {idx}", "edit did not land")]) for idx in range(23)]
    records.append(_record(["a"], [("landed", "action 22", "edit did not land")]))
    records.append(_record(["a"], [("landed", "flaky one", "edit did not land")], flaky=True))

    lines = format_group_screen(records).splitlines()

    assert lines[0] == "Failure groups: 23"
    assert lines[1] == "landed | action 22 | did_not_land | 2 chain(s)"
    # The replay under a group is that of its shortest chain.
    assert lines[2] == '  python tests/edit_checks/run.py --actions "a"'
    assert len(lines) == 1 + 20 * 2 + 1
    assert lines[-1] == "... and 3 smaller group(s)"


def test_main_shrinks_after_leaving_out_known_failures_and_saves_the_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results.jsonl"
    name = "add a comment"
    record = _record(
        [name, "set the header text"],
        [("landed", name, "edit did not land"), ("neighbours", name, "body[0].text: x != y")],
    )
    seen: list[str] = []

    def fake_sequences(*args: Any, **kwargs: Any) -> tuple[list[SequenceRecord], int]:
        write_jsonl(out, [record])
        return [record], 0

    def fake_shrink(targets: Any, **kwargs: Any) -> list[dict[str, Any]]:
        seen.extend(t["check"] for t in targets)
        return [
            {
                **{key: targets[0][key] for key in ("index", "check", "action", "property")},
                "names": [name],
                "recipe": None,
                "tries": 2,
                "reproduced": True,
                "others": [],
            }
        ]

    def fake_filter(records: list[SequenceRecord]) -> tuple[list[SequenceRecord], int]:
        return [replace(rec, failures=rec.failures[1:]) for rec in records], 1

    with (
        patch("tests.edit_checks.run.run_sequences", side_effect=fake_sequences),
        patch("tests.edit_checks.run.run_shrink", side_effect=fake_shrink),
        patch("tests.edit_checks.run.filter_known_failures", side_effect=fake_filter),
    ):
        main(["--actions", f"{name},set the header text", "--shrink", "--known", "--out", str(out)])

    assert seen == ["neighbours"]
    [saved] = load_jsonl(out)
    assert len(saved.failures) == 2
    assert [entry["names"] for entry in saved.shrunk] == [[name]]
    replay = f'python tests/edit_checks/run.py --actions "{name}"'
    assert capsys.readouterr().out.rstrip().endswith(f"neighbours | {name} | body.text | 1 chain(s)\n  {replay}")


def test_shrink_needs_a_mode_that_runs_chosen_chains() -> None:
    with pytest.raises(SystemExit):
        main(["--each", "--shrink"])
