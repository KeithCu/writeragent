# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.shrink` and the ``--shrink`` rules in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from dataclasses import replace
import functools
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.recipes import Part, Recipe
from tests.edit_checks.run import (
    SequenceRecord,
    attach_shrunk,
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
    assert found.limited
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


def test_shrink_in_session_follows_a_chain_failure_whichever_edit_is_blamed() -> None:
    original = _record(["a", "b", "c"], [("save", "c", "[docx] body[0].text: x != y")], seed=5)
    original.failures[0]["chain"] = True
    [target] = shrink_targets([original])

    def fake_run(ctx: Any, jobs: Any, **kwargs: Any) -> list[SequenceRecord]:
        [(names, _recipe, seed)] = jobs
        # A save failure of the whole chain is blamed on its last edit, whichever caused it.
        prop = "text" if "b" in names else "style"
        rec = _record(names, [("save", names[-1], f"[docx] body[3].{prop}: x != y")], seed=seed)
        rec.failures[0]["chain"] = True
        return [rec]

    with patch("tests.edit_checks.run.run_chains_in_session", side_effect=fake_run):
        [result] = shrink_in_session(object(), [target])

    assert result["names"] == ["b"]
    assert result["reproduced"]
    assert [(o["check"], o["property"]) for o in result["others"]] == [("save", "body.style")]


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
    assert result["others"] == []


_LAND = "edit did not land for args={}"


def _shrink_with(original: SequenceRecord, fake_run: Any) -> tuple[list[dict[str, Any]], str]:
    with patch("tests.edit_checks.run.run_chains_in_session", side_effect=fake_run):
        results = shrink_in_session(object(), shrink_targets([original]))
    return results, format_group_screen(attach_shrunk([original], results))


def test_each_edit_that_fails_alike_is_shrunk_to_itself_without_repeating_runs() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_run(ctx: Any, jobs: Any, **kwargs: Any) -> list[SequenceRecord]:
        [(names, _recipe, seed)] = jobs
        calls.append(tuple(names))
        return [_record(names, [("landed", n, _LAND) for n in names if n in ("A", "B")], seed=seed)]

    original = _record(["A", "x", "B", "y"], [("landed", "A", _LAND), ("landed", "B", _LAND)], seed=5)
    results, screen = _shrink_with(original, fake_run)

    assert [(r["action"], r["names"]) for r in results] == [("A", ["A"]), ("B", ["B"])]
    assert screen.splitlines()[2] == '  python tests/edit_checks/run.py --actions "A" --seed 5'
    assert screen.splitlines()[4] == '  python tests/edit_checks/run.py --actions "B" --seed 5'
    # Both groups start from one chain, so no candidate runs twice.
    assert len(calls) == len(set(calls))


def test_shrink_does_not_follow_an_edit_that_starts_failing_on_the_way() -> None:
    def fake_run(ctx: Any, jobs: Any, **kwargs: Any) -> list[SequenceRecord]:
        [(names, _recipe, seed)] = jobs
        failures = [("landed", "A", _LAND)] if "A" in names and "x" not in names else []
        if "B" in names:
            failures.append(("landed", "B", _LAND))
        return [_record(names, failures, seed=seed)]

    original = _record(["A", "y", "x", "B"], [("landed", "B", _LAND)], seed=5)
    [result], _screen = _shrink_with(original, fake_run)

    assert result["names"] == ["B"]
    assert [o["action"] for o in result["others"]] == ["A"]


def test_shrink_of_a_file_chain_runs_that_file_with_the_chain_seed() -> None:
    original = _record(["a", "b"], [("landed", "b", _LAND)], seed=9, file="/docs/x.docx")
    calls: list[tuple[list[Path], list[list[str]], list[int]]] = []

    def fake_files(ctx: Any, files: Any, sequences: Any, **kwargs: Any) -> tuple[list[SequenceRecord], Any]:
        calls.append((files, sequences, kwargs["chain_seeds"]))
        [names] = sequences
        return [_record(names, [("landed", "b", _LAND)] if "b" in names else [], file=str(files[0]))], ctx

    with patch("tests.edit_checks.run.run_files_in_session", side_effect=fake_files):
        [result] = shrink_in_session(object(), shrink_targets([original]))

    assert result["names"] == ["b"]
    assert result["recipe"] is None
    assert calls[0] == ([Path("/docs/x.docx")], [["a", "b"]], [9])


def test_group_screen_says_when_a_replay_is_not_a_finished_shrink() -> None:
    def entry(action: str, **flags: bool) -> dict[str, Any]:
        base = {"reproduced": True, "limited": False, **flags}
        keys = {"check": "landed", "action": action, "property": "did_not_land"}
        return {**keys, "names": [action], "recipe": None, "tries": 40, "others": [], **base}

    record = _record(["a", "b", "c"], [("landed", name, _LAND) for name in ("a", "b", "c")])
    record = replace(record, shrunk=[entry("a", reproduced=False), entry("b", limited=True)])

    lines = format_group_screen([record]).splitlines()

    assert lines[1].endswith("| did not happen again")
    assert lines[3].endswith("| stopped at 40 tries")
    assert lines[5].endswith("| not shrunk")


def test_group_screen_finds_a_shrink_result_on_any_record_of_the_group() -> None:
    entry = {"check": "landed", "action": "b", "property": "did_not_land", "names": ["d", "b"], "recipe": None}
    entry.update(tries=2, reproduced=True, limited=False, others=[])
    shorter = _record(["b"], [("landed", "b", _LAND)], seed=1)
    shrunk = _record(["x", "d", "b"], [("landed", "b", _LAND)], seed=2, shrunk=[entry])

    lines = format_group_screen([shorter, shrunk]).splitlines()

    assert lines[2] == '  python tests/edit_checks/run.py --actions "d,b" --seed 2'


def test_interrupted_shrink_keeps_the_run_on_screen_and_the_finished_results_in_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results.jsonl"
    record = _record(["add a comment"], [("landed", "add a comment", _LAND)])

    def fake_sequences(*args: Any, **kwargs: Any) -> tuple[list[SequenceRecord], int]:
        write_jsonl(out, [record])
        return [record], 0

    def interrupted_workers(specs: Any, **kwargs: Any) -> Any:
        plan_path, out_path = (Path(specs[0].cmd[specs[0].cmd.index(flag) + 1]) for flag in ("--worker-plan", "--worker-out"))
        [target] = json.loads(plan_path.read_text(encoding="utf-8"))["shrink"]
        row = {key: target[key] for key in ("index", "check", "action", "property", "names")}
        out_path.write_text(json.dumps({**row, "recipe": None}) + "\n", encoding="utf-8")
        raise KeyboardInterrupt

    with (
        patch("tests.edit_checks.run.run_sequences", side_effect=fake_sequences),
        patch("tests.edit_checks.run.lo_paths.find_lo_python", return_value=Path("/usr/bin/python3")),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=interrupted_workers),
        pytest.raises(KeyboardInterrupt),
    ):
        main(["--actions", "add a comment", "--shrink", "--out", str(out)])

    assert "Summary: 0 passed, 0 skipped, 1 failed" in capsys.readouterr().out
    [saved] = load_jsonl(out)
    assert [entry["names"] for entry in saved.shrunk] == [["add a comment"]]


def test_group_screen_shows_the_twenty_biggest_groups_and_counts_the_rest() -> None:
    records = [_record(["a", "b"], [("landed", f"action {idx}", "edit did not land")]) for idx in range(23)]
    records.append(_record(["a"], [("landed", "action 22", "edit did not land")]))
    records.append(_record(["a"], [("landed", "flaky one", "edit did not land")], flaky=True))

    lines = format_group_screen(records).splitlines()

    assert lines[0] == "Failure groups: 23"
    assert lines[1] == "landed | action 22 | did_not_land | 2 chain(s) | not shrunk"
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

    def fake_shrink(targets: Any, records: Any, **kwargs: Any) -> list[dict[str, Any]]:
        seen.extend(t["check"] for t in targets)
        results = [
            {
                **{key: targets[0][key] for key in ("index", "check", "action", "property")},
                "names": [name],
                "recipe": None,
                "tries": 2,
                "reproduced": True,
                "limited": False,
                "others": [],
            }
        ]
        # The real run_shrink writes the file itself.
        write_jsonl(kwargs["out_file"], attach_shrunk(records, results))
        return results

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
