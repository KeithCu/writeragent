# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for random chain planning and the ``--chains`` run rules in :mod:`tests.edit_checks.run`."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import replace
import io
import json
from pathlib import Path
import random
import shlex
import sys
from typing import Any
from unittest.mock import MagicMock, patch

from com.sun.star.lang import DisposedException
import pytest

import plugin
import plugin.framework.config as config_mod
from plugin.tests.testing_utils import TestingFactory
from scripts.uno_parallel import WorkerResult, WorkerSpec
from tests.edit_checks.chains import plan_chains
from tests.edit_checks.core import Action, App, AppTarget, Call
from tests.edit_checks.run import (
    SequenceRecord,
    _Attempt,
    _confirm_chain,
    _run_worker,
    filter_known_failures,
    format_record_line,
    format_summary,
    load_jsonl,
    main,
    run_chains_in_session,
    run_files_in_session,
)
from tests.edit_checks.writer_actions import ACTIONS


def test_plan_chains_is_repeatable_and_independent_of_count() -> None:
    chains = plan_chains(ACTIONS, 60, seed=11)
    assert chains == plan_chains(ACTIONS, 60, seed=11)
    assert chains[57] == plan_chains(ACTIONS, 1000, seed=11)[57]
    assert chains != plan_chains(ACTIONS, 60, seed=12)
    assert all(2 <= len(c.names) <= 8 and 2 <= len(c.recipe.parts) <= 8 for c in chains)
    assert len({c.seed for c in chains}) == 60


def test_plan_chains_draws_from_at_most_half_of_the_actions() -> None:
    catalog = ACTIONS[:6]
    chains = plan_chains(catalog, 200, seed=3, min_length=8, max_length=8)
    assert all(len(set(c.names)) <= 3 for c in chains)
    assert any(len(set(c.names)) < len(c.names) for c in chains)
    assert {name for c in chains for name in c.names} == {a.name for a in catalog}


# --- A fake app whose document is a list of lines ---------------------------


class _Um:
    def __init__(self, doc: _Doc) -> None:
        self.doc = doc
        self.stack: list[list[str]] = []

    def getAllUndoActionTitles(self) -> tuple[str, ...]:
        return tuple(f"edit {idx}" for idx in reversed(range(len(self.stack))))

    def isUndoPossible(self) -> bool:
        return bool(self.stack)

    def undo(self) -> None:
        self.doc.lines = self.stack.pop()

    def clear(self) -> None:
        self.stack.clear()


class _Doc:
    def __init__(self) -> None:
        self.lines = [f"line {idx}" for idx in range(20)]
        self.um = _Um(self)

    def getUndoManager(self) -> _Um:
        return self.um


def _make_set(name: str) -> Any:
    def make(view: list[str], rng: random.Random) -> Call[list[str], int]:
        idx = rng.randrange(len(view))
        value = f"{name} {rng.randrange(1000000)}"
        return Call({"idx": idx, "value": value}, idx, lambda _before, after: after[idx] == value)

    return make


_FAKE_ACTIONS: list[Action[list[str], int]] = [
    Action(name, name, "text", _make_set(name)) for name in ("alpha", "bravo", "charlie", "delta")
]


def _fake_differences(before: list[str], after: list[str], allowed: int | None) -> list[str]:
    return [f"line[{i}]: {b!r} -> {a!r}" for i, (b, a) in enumerate(zip(before, after)) if a != b and i != allowed]


@contextmanager
def _open_fake(_ctx: Any) -> Iterator[tuple[_Doc, Any]]:
    yield _Doc(), lambda: None


_FAKE_APP: App[list[str], int] = App(
    doc_type="calc",
    snapshot=lambda doc: list(doc.lines),
    differences=_fake_differences,
    save_snapshots=lambda _ctx, _doc: {},
    save_differences=lambda _history, _first, _last: [],
)
_FAKE_TARGET: AppTarget[list[str], int] = AppTarget(
    name="calc", app=_FAKE_APP, actions=_FAKE_ACTIONS, known_failures={}, open_doc=_open_fake
)


def _execute(damage: dict[str, int]) -> Any:
    """Return a fake tool runner; *damage* counts the calls of a tool that also break another line."""

    def run(doc: _Doc, _ctx: Any, tool: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        doc.um.stack.append(list(doc.lines))
        doc.lines[args["idx"]] = args["value"]
        if damage.get(tool, 0) > 0:
            damage[tool] -= 1
            doc.lines[(args["idx"] + 1) % len(doc.lines)] = f"damaged after {args['value']}"
        return {"status": "ok"}

    return run


@pytest.fixture
def in_process_runner(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """Make ``main`` run its worker plans in this process, against the fake calc app and a fake LibreOffice."""
    fake_tr = MagicMock()
    fake_tr._NativeTestWatchdog.return_value.disarm.return_value = False
    fake_tr._office.soffice_proc = None
    monkeypatch.setattr(config_mod, "get_config", config_mod.get_config)
    monkeypatch.setattr(plugin, "testing_runner", fake_tr, raising=False)
    monkeypatch.setitem(sys.modules, "plugin.testing_runner", fake_tr)

    def run_workers(specs: list[WorkerSpec], **_kw: object) -> tuple[list[WorkerResult], None]:
        results = []
        for spec in specs:
            plan = Path(spec.cmd[spec.cmd.index("--worker-plan") + 1])
            out = Path(spec.cmd[spec.cmd.index("--worker-out") + 1])
            try:
                _run_worker(plan, out)
            except SystemExit as exc:
                results.append(WorkerResult(index=spec.index, files=[], returncode=int(exc.code or 0)))
            if spec.cleanup is not None:
                spec.cleanup()
        return results, None

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"calc": _FAKE_TARGET}),
        patch("tests.edit_checks.run.uno_parallel.reap_stale_worker_dirs"),
        patch("tests.edit_checks.run.uno_parallel.run_workers", side_effect=run_workers),
        patch("tests.edit_checks.run.lo_paths.build_child_env", return_value={}),
        patch("tests.edit_checks.run.lo_paths.find_lo_python", return_value=Path("/fake/python")),
        patch("tests.edit_checks.run._start_worker_soffice", return_value=MagicMock()),
        patch("tests.edit_checks.run.libreoffice_version", return_value=(26, 8)),
        patch("tests.edit_checks.run.forget_office_documents"),
        patch("tests.edit_checks.run.os._exit", side_effect=SystemExit(0)),
        patch("plugin.framework.queue_executor.install_from_environ"),
        patch.dict("os.environ"),
    ):
        yield fake_tr


def test_failure_that_passes_on_the_second_run_is_flaky_and_exits_zero(
    in_process_runner: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "chains.jsonl"
    first = plan_chains(_FAKE_ACTIONS, 3, seed=5)[0].names[0]
    with patch.object(TestingFactory, "execute_tool", side_effect=_execute({first: 1})):
        rc = main(["--urp", "--app", "calc", "--chains", "3", "--seed", "5", "--out", str(out)])

    assert rc == 0
    records = load_jsonl(out)
    assert [r.flaky for r in records] == [True, False, False]
    assert records[0].failures[0]["check"] == "neighbours"
    printed = capsys.readouterr().out
    assert "FLAKY  " in printed
    assert "Summary: 2 passed, 0 skipped, 0 failed (3 sequence(s))" in printed
    assert "Flaky: 1 chain(s) failed once and did not repeat" in printed
    assert format_summary(records).splitlines()[-1] == "flaky | 1 chain(s) failed once and did not repeat"


def test_replay_command_of_a_failing_chain_gives_the_same_failure(
    in_process_runner: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "chains.jsonl"
    chain = plan_chains(_FAKE_ACTIONS, 1, seed=9, min_length=4)[0]
    planted = chain.names[-1]
    with patch.object(TestingFactory, "execute_tool", side_effect=_execute({planted: 100})):
        assert main(["--urp", "--app", "calc", "--chains", "1", "--length", "4-8", "--seed", "9", "--out", str(out)]) == 1
        [record] = load_jsonl(out)
        assert record.seed == chain.seed and not record.flaky
        command = format_record_line(record).splitlines()[-1].removeprefix("  replay: ")
        replay_out = tmp_path / "replay.jsonl"
        assert main(["--urp", *shlex.split(command)[2:], "--out", str(replay_out)]) == 1

    [replayed] = load_jsonl(replay_out)
    assert replayed.names == record.names
    assert replayed.failures == record.failures


@pytest.mark.parametrize("fault", ["crash", "timeout"])
def test_crash_or_timeout_fails_the_chain_and_runs_the_next_one_on_a_new_office(fault: str) -> None:
    jobs = [(["alpha"], None, 1), (["bravo"], None, 2)]
    watchdog = MagicMock()
    # Only the first chain's watchdog fires.
    watchdog.return_value.disarm.side_effect = [fault == "timeout", False]
    restarts: list[int] = []
    calls: list[str] = []
    run_clean = _execute({})

    def execute(doc: _Doc, ctx: Any, tool: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        calls.append(tool)
        if fault == "crash" and tool == "alpha":
            raise DisposedException("bridge disposed", None)
        return run_clean(doc, ctx, tool, args, **kw)

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"calc": _FAKE_TARGET}),
        patch.object(TestingFactory, "execute_tool", side_effect=execute),
    ):
        records = run_chains_in_session(
            MagicMock(),
            jobs,
            app="calc",
            lo_version_getter=lambda _ctx: (26, 8),
            restart_office=lambda: restarts.append(1),
            arm_watchdog=watchdog,
        )

    check = "worker" if fault == "crash" else "timeout"
    assert [f["check"] for f in records[0].failures] == [check]
    assert not records[0].flaky and not records[1].failures
    assert restarts == [1]
    # A crash or timeout is not run a second time.
    assert calls == ["alpha", "bravo"]


def test_files_mode_chains_rerun_on_a_fresh_copy_and_go_on_after_a_crash(tmp_path: Path) -> None:
    path = tmp_path / "a.docx"
    path.write_bytes(b"x")
    opened: list[_Doc] = []

    def open_file(_ctx: Any, _path: Path) -> tuple[Any, str]:
        opened.append(_Doc())
        return opened[-1], ""

    run_clean = _execute({"bravo": 1})

    def execute(doc: _Doc, ctx: Any, tool: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        if tool == "alpha":
            raise DisposedException("bridge disposed", None)
        return run_clean(doc, ctx, tool, args, **kw)

    fake_target = replace(_FAKE_TARGET, app=replace(_FAKE_APP, doc_type="writer"))
    restarts: list[int] = []

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": fake_target}),
        patch("tests.edit_checks.run.snapshot_tags", return_value=()),
        patch.object(TestingFactory, "execute_tool", side_effect=execute),
    ):
        records, _ctx = run_files_in_session(
            MagicMock(),
            [path],
            [["alpha"], ["bravo"], ["charlie"]],
            chain_seeds=[1, 2, 3],
            lo_version_getter=lambda _ctx: (26, 8),
            restart_office=lambda: restarts.append(1),
            open_file=open_file,
            close_doc=lambda _doc: None,
        )

    assert [(r.seed, bool(r.failures), r.flaky, r.not_run) for r in records] == [
        (1, True, False, False),
        (2, True, True, False),
        (3, False, False, False),
    ]
    assert restarts == [1]
    # One copy to start, one after the crash, one for the second run of the failing chain, one for the last chain.
    assert len(opened) == 4
    assert json.loads(records[1].to_json_line())["flaky"] is True


def _failure(check: str, action: str) -> dict[str, Any]:
    return {"check": check, "action": action, "details": f"{check} detail"}


def _confirm(*runs: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], bool]:
    attempts = iter(_Attempt(failures, []) for failures in runs)
    failures, _skipped, flaky, restart = _confirm_chain(lambda: next(attempts))
    assert not restart
    return [(f["check"], f["action"]) for f in failures], flaky


def test_a_different_failure_on_the_second_run_is_flaky_and_keeps_both() -> None:
    assert _confirm([_failure("save", "x")], [_failure("neighbours", "x")]) == ([("save", "x"), ("neighbours", "x")], True)


def test_only_the_failures_that_repeat_count() -> None:
    first = [_failure("save", "k"), _failure("undo", "x")]
    found, flaky = _confirm(first, [_failure("save", "k")])
    assert (found, flaky) == ([("save", "k")], False)

    # With the repeating failure known, the one-off does not fail the run.
    record = SequenceRecord(names=["k", "x"], failures=[first[0]], seconds=1.0, skipped=[], seed=5, flaky=flaky)
    [kept], omitted = filter_known_failures([record], {("k", "save"): "known"})
    assert kept.failures == [] and omitted == 1


def test_a_sequence_counts_as_skipped_only_when_every_edit_was_skipped() -> None:
    partly = SequenceRecord(names=["a", "b"], failures=[], seconds=1.0, skipped=["b"])
    wholly = SequenceRecord(names=["a", "b"], failures=[], seconds=1.0, skipped=["a", "b"])
    assert format_record_line(partly).startswith("PASS  a, b (skipped by rule: b;")
    assert format_record_line(wholly).startswith("SKIP  ")
    assert "2 sequence(s), 1 skipped by rule" in format_summary([partly, wholly])


def test_timeout_is_written_before_libreoffice_is_started_again() -> None:
    watchdog = MagicMock()
    watchdog.return_value.disarm.return_value = True
    out = io.StringIO()

    def restart() -> Any:
        raise RuntimeError("cannot connect to soffice")

    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"calc": _FAKE_TARGET}),
        patch.object(TestingFactory, "execute_tool", side_effect=_execute({})),
        pytest.raises(RuntimeError, match="cannot connect"),
    ):
        run_chains_in_session(
            MagicMock(),
            [(["alpha"], None, 1)],
            app="calc",
            lo_version_getter=lambda _ctx: (26, 8),
            restart_office=restart,
            arm_watchdog=watchdog,
            out_handle=out,
        )

    assert [f["check"] for f in json.loads(out.getvalue())["failures"]] == ["timeout"]


def _wrapped_disposal() -> RuntimeError:
    """The form in which the test document helpers raise a lost bridge."""
    error = RuntimeError("Binary URP bridge disposed during call")
    error.__cause__ = DisposedException("Binary URP bridge disposed during call", None)
    return error


@pytest.mark.parametrize("stage", ["open", "close"])
def test_a_lost_bridge_on_open_or_close_is_a_crash_of_that_chain(stage: str) -> None:
    @contextmanager
    def open_doc(_ctx: Any) -> Iterator[tuple[_Doc, Any]]:
        if stage == "open":
            raise _wrapped_disposal()
        yield _Doc(), lambda: None
        raise _wrapped_disposal()

    restarts: list[int] = []
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"calc": replace(_FAKE_TARGET, open_doc=open_doc)}),
        patch.object(TestingFactory, "execute_tool", side_effect=_execute({})),
    ):
        [record] = run_chains_in_session(
            MagicMock(),
            [(["alpha"], None, 1)],
            app="calc",
            lo_version_getter=lambda _ctx: (26, 8),
            restart_office=lambda: restarts.append(1),
        )

    assert [f["check"] for f in record.failures] == ["worker"]
    assert restarts == [1]


def test_files_mode_chain_that_loses_libreoffice_while_closing_fails(tmp_path: Path) -> None:
    path = tmp_path / "a.docx"
    path.write_bytes(b"x")
    dead: list[bool] = []
    closes: list[int] = []
    restarts: list[int] = []

    def close(_doc: Any) -> None:
        closes.append(1)
        if len(closes) == 1:
            dead.append(True)
            raise DisposedException("Binary URP bridge disposed during call", None)

    def restart() -> None:
        dead.clear()
        restarts.append(1)

    writer_target = replace(_FAKE_TARGET, app=replace(_FAKE_APP, doc_type="writer"))
    with (
        patch.dict("tests.edit_checks.run.TARGETS", {"writer": writer_target}),
        patch("tests.edit_checks.run.snapshot_tags", return_value=()),
        patch.object(TestingFactory, "execute_tool", side_effect=_execute({})),
    ):
        records, _ctx = run_files_in_session(
            MagicMock(),
            [path],
            [["alpha"], ["bravo"]],
            chain_seeds=[1, 2],
            lo_version_getter=lambda _ctx: (26, 8),
            restart_office=restart,
            is_office_dead=lambda: bool(dead),
            open_file=lambda _ctx, _path: (_Doc(), ""),
            close_doc=close,
        )

    assert [[f["check"] for f in r.failures] for r in records] == [["worker"], []]
    assert restarts == [1]
