# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.generic_faults` and :mod:`tests.edit_checks.runner`."""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.core import Action, App, Call
from tests.edit_checks.generic_faults import (
    GENERIC_FAULTS,
    GENERIC_FAULTS_BY_NAME,
    FaultOutcome,
    perturb_neighbour,
    run_generic_fault,
)
from tests.edit_checks.runner import (
    AppSuite,
    format_fault_report,
    main as runner_main,
    run_clean_action,
    run_clean_checks,
    run_fault_matrix,
    run_fault_step,
    run_generic_faults_smoke,
)
from tests.edit_checks.writer import WRITER_APP, sample_writer_snapshot


class _FakeUndoManager:
    """In-memory undo/redo manager matching the XUndoManager methods used by generic_faults."""

    def __init__(self, doc: _FakeDoc) -> None:
        self._doc = doc
        self._undo: list[tuple[str, dict[str, Any]]] = []
        self._redo: list[tuple[str, dict[str, Any]]] = []
        self._locked = False
        self._hidden_depth = 0

    def getAllUndoActionTitles(self) -> tuple[str, ...]:
        return tuple(title for title, _snap in reversed(self._undo))

    def isUndoPossible(self) -> bool:
        return bool(self._undo) and self._hidden_depth == 0

    def isRedoPossible(self) -> bool:
        return bool(self._redo) and self._hidden_depth == 0

    def isLocked(self) -> bool:
        return self._locked

    def lock(self) -> None:
        self._locked = True

    def unlock(self) -> None:
        self._locked = False

    def enterHiddenUndoContext(self) -> None:
        self._hidden_depth += 1

    def leaveUndoContext(self) -> None:
        if self._hidden_depth > 0:
            self._hidden_depth -= 1

    def getParent(self) -> None:
        return None

    def push(self, title: str, prior_state: dict[str, Any]) -> None:
        if self._locked or self._hidden_depth > 0:
            return
        self._undo.append((title, _clone_state(prior_state)))
        self._redo.clear()

    def addUndoAction(self, action: Any) -> None:
        if self._locked or self._hidden_depth > 0:
            return
        self._undo.append((action.Title, _clone_state(self._doc.state)))
        self._redo.clear()

    def undo(self) -> None:
        title, prior = self._undo.pop()
        self._redo.append((title, _clone_state(self._doc.state)))
        self._doc.state = _clone_state(prior)

    def redo(self) -> None:
        title, nxt = self._redo.pop()
        self._undo.append((title, _clone_state(self._doc.state)))
        self._doc.state = _clone_state(nxt)

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()


def _clone_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "items": [dict(item) for item in state["items"]],
        "parts": dict(state["parts"]),
    }


class _FakeDoc:
    def __init__(self, initial: dict[str, Any]) -> None:
        self._initial = _clone_state(initial)
        self.state = _clone_state(initial)
        self.um = _FakeUndoManager(self)

    def reset(self) -> None:
        self.state = _clone_state(self._initial)
        self.um.clear()

    def getUndoManager(self) -> _FakeUndoManager:
        return self.um


def _make_fake_app() -> App[dict[str, Any], dict[str, Any]]:
    def snap(doc: _FakeDoc) -> dict[str, Any]:
        return _clone_state(doc.state)

    def diffs(before: dict[str, Any], after: dict[str, Any], allowed: dict[str, Any] | None) -> list[str]:
        rule = allowed or {"items": 0, "parts": frozenset()}
        out: list[str] = []
        b_items, a_items = before["items"], after["items"]
        changed_items = sum(1 for a, b in zip(b_items, a_items) if a != b) + abs(len(b_items) - len(a_items))
        if changed_items > rule.get("items", 0):
            out.append(f"items changed: {changed_items} > {rule.get('items', 0)}")
        for k, b_val in before["parts"].items():
            if k in rule.get("parts", frozenset()):
                continue
            if after["parts"].get(k) != b_val:
                out.append(f"part {k}: {b_val!r} -> {after['parts'].get(k)!r}")
        return out

    def save_snaps(_ctx: Any, doc: _FakeDoc) -> dict[str, dict[str, Any]]:
        return {".odt": _clone_state(doc.state)}

    def save_diffs(
        history: list[dict[str, Any]],
        init_saved: dict[str, Any],
        final_saved: dict[str, Any],
        _fmt: str = "",
    ) -> list[str]:
        if final_saved != history[-1] or init_saved != history[0]:
            return [f"saved={final_saved!r} != open={history[-1]!r}"]
        return []

    return App(
        doc_type="fake",
        snapshot=snap,
        differences=diffs,
        save_snapshots=save_snaps,
        save_differences=save_diffs,
    )


def _fake_execute_tool(
    doc: _FakeDoc,
    _ctx: Any,
    tool_name: str,
    args: dict[str, Any],
    **_kw: Any,
) -> dict[str, Any]:
    prior = _clone_state(doc.state)
    if tool_name == "append_suffix":
        idx = args["index"]
        doc.state["items"][idx]["text"] += args["text"]
        doc.um.push("append", prior)
        return {"status": "ok"}
    if tool_name == "set_value":
        idx = args["index"]
        doc.state["items"][idx]["text"] = args["text"]
        doc.um.push("set", prior)
        return {"status": "ok"}
    if tool_name == "batch_append":
        idx = args["index"]
        for row in args["rows"]:
            doc.state["items"][idx]["text"] += f"|{row}"
        doc.um.push("batch", prior)
        return {"status": "ok"}
    if tool_name == "set_props":
        idx = args["index"]
        for k in ("bold", "italic"):
            if k in args:
                doc.state["items"][idx][k] = args[k]
        doc.um.push("props", prior)
        return {"status": "ok"}
    if tool_name == "set_part":
        doc.state["parts"][args["part"]] = args["text"]
        doc.um.push("part", prior)
        return {"status": "ok"}
    if tool_name == "delete_once":
        needle = args["needle"]
        for i, item in enumerate(doc.state["items"]):
            if item["text"] == needle:
                del doc.state["items"][i]
                doc.um.push("delete", prior)
                return {"status": "ok"}
        return {"status": "error", "code": "NOT_FOUND", "message": "already gone"}
    return {"status": "error", "code": "UNKNOWN_TOOL", "message": tool_name}


def _make_actions() -> tuple[Action[dict[str, Any], dict[str, Any]], ...]:
    def make_batch(view: dict[str, Any], rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        idx = rng.randrange(len(view["items"]))
        rows = ["r1", "r2"]
        expected = view["items"][idx]["text"] + "|r1|r2"
        return Call(
            args={"index": idx, "rows": rows},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][idx]["text"] == expected,
        )

    def make_set_value(view: dict[str, Any], rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        idx = rng.randrange(len(view["items"]))
        val = f"val-{rng.randrange(100, 999)}"
        return Call(
            args={"index": idx, "text": val},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][idx]["text"] == val,
        )

    def make_props(view: dict[str, Any], rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        idx = rng.randrange(len(view["items"]))
        return Call(
            args={"index": idx, "bold": True, "italic": True},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][idx].get("bold") is True and a["items"][idx].get("italic") is True,
        )

    def make_delete(view: dict[str, Any], _rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        needle = view["items"][0]["text"]
        return Call(
            args={"needle": needle},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda b, a: len(a["items"]) == len(b["items"]) - 1,
        )

    def make_part(_view: dict[str, Any], rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        val = f"hdr-{rng.randrange(100, 999)}"
        return Call(
            args={"part": "header", "text": val},
            allowed={"items": 0, "parts": frozenset({"header"})},
            landed=lambda _b, a: a["parts"]["header"] == val,
        )

    def make_refused(_view: dict[str, Any], _rng: Any) -> Call[dict[str, Any], dict[str, Any]]:
        return Call(
            args={"needle": "missing"},
            allowed={"items": 0, "parts": frozenset()},
            landed=lambda _b, _a: False,
            expect_refused=True,
        )

    return (
        Action("batch_append", "batch_append", "items", make_batch),
        Action("set_value", "set_value", "items", make_set_value),
        Action("set_props", "set_props", "items", make_props),
        Action("delete_once", "delete_once", "items", make_delete),
        Action("set_header", "set_part", "parts", make_part),
        Action("refused_delete", "delete_once", "items", make_refused),
    )


def _initial_state() -> dict[str, Any]:
    return {
        "items": [{"text": "alpha"}, {"text": "beta"}, {"text": "gamma"}],
        "parts": {"header": "H0", "footer": "F0"},
    }


def test_all_eight_generic_faults_caught_on_multi_part_action() -> None:
    """Every one of the eight generic faults is caught by its expected check on a multi-part edit."""
    doc = _FakeDoc(_initial_state())
    app = _make_fake_app()
    batch_action = _make_actions()[0]

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        for fault in GENERIC_FAULTS:
            doc.reset()
            outcome = run_generic_fault(None, doc, app, batch_action, fault, seed=1)
            assert outcome.status == "caught", f"{fault.name} not caught: {outcome}"
            assert outcome.got & fault.caught_by


def test_half_done_catches_multi_property_edit_and_skips_single_part() -> None:
    """half_done omits one property on a multi-property call and marks single-part edits inapplicable."""
    doc = _FakeDoc(_initial_state())
    app = _make_fake_app()
    _batch, set_value, set_props, _delete, _part, _refused = _make_actions()
    half_done = GENERIC_FAULTS_BY_NAME["half_done"]

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        outcome_props = run_generic_fault(None, doc, app, set_props, half_done, seed=0)
        assert outcome_props.status == "caught", outcome_props
        assert "landed" in outcome_props.got

        doc.reset()
        outcome_single = run_generic_fault(None, doc, app, set_value, half_done, seed=0)
        assert outcome_single.status == "inapplicable"
        assert "single-part" in outcome_single.reason


def test_inapplicable_faults_report_reason_for_delete_idempotent_single_target_and_refused() -> None:
    """Faults that cannot apply (deleting twice, idempotent twice, single target, refused) say why."""
    doc = _FakeDoc(_initial_state())
    app = _make_fake_app()
    _batch, set_value, _props, delete_once, set_header, refused_delete = _make_actions()

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        # Deleting twice fails on the second call.
        out_del = run_generic_fault(None, doc, app, delete_once, GENERIC_FAULTS_BY_NAME["done_twice"], seed=0)
        assert out_del.status == "inapplicable"
        assert "second call refused" in out_del.reason

        # Setting the same value twice is idempotent.
        doc.reset()
        out_idem = run_generic_fault(None, doc, app, set_value, GENERIC_FAULTS_BY_NAME["done_twice"], seed=0)
        assert out_idem.status == "inapplicable"
        assert "idempotent" in out_idem.reason

        # Single-target header edit has no alternative target for wrong_place, but too_much perturbs sibling part.
        doc.reset()
        out_wp = run_generic_fault(None, doc, app, set_header, GENERIC_FAULTS_BY_NAME["wrong_place"], seed=0)
        assert out_wp.status == "inapplicable"
        assert "one location" in out_wp.reason

        doc.reset()
        out_tm = run_generic_fault(None, doc, app, set_header, GENERIC_FAULTS_BY_NAME["too_much"], seed=0)
        assert out_tm.status == "caught", out_tm
        assert "neighbours" in out_tm.got

        # Refused actions are inapplicable to edit faults.
        doc.reset()
        out_ref = run_generic_fault(None, doc, app, refused_delete, GENERIC_FAULTS_BY_NAME["nothing_done"], seed=0)
        assert out_ref.status == "inapplicable"
        assert "refused" in out_ref.reason


def test_too_much_exposes_overly_wide_allowed_as_a_miss() -> None:
    """An action whose Allowed permits extra sibling changes misses the too_much fault."""
    doc = _FakeDoc(_initial_state())
    app = _make_fake_app()
    wide_action = Action(
        name="too_wide",
        tool="set_value",
        area="items",
        make=lambda _v, _r: Call(
            args={"index": 0, "text": "X"},
            allowed={"items": 2, "parts": frozenset()},
            landed=lambda _b, a: a["items"][0]["text"] == "X",
        ),
    )

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        outcome = run_generic_fault(None, doc, app, wide_action, GENERIC_FAULTS_BY_NAME["too_much"], seed=0)
    assert outcome.status == "missed"
    assert outcome.expected == frozenset({"neighbours"})
    assert outcome.got == frozenset()


def test_runner_faults_cli_and_table_format(capsys: Any) -> None:
    """Runner --faults runs the matrix, excludes inapplicable rows from shares, and prints each miss on one line."""
    app = _make_fake_app()
    actions = _make_actions()[:2]  # batch_append + set_value
    suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=actions,
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        rc = runner_main(
            ["--faults", "--app", "fake", "--action", "batch_append,set_value"],
            ctx=object(),
            suites=[suite],
            doc_opener=opener,
        )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Fault summary (fake):" in out
    assert "Nothing done" in out
    assert "Lost on saving" in out
    assert "100.0%" in out
    assert "Inapplicable:" in out
    assert "Misses: none" in out

    # Format check with a miss puts each miss on its own line.
    missed = FaultOutcome(
        app="fake",
        action="too_wide",
        fault="too_much",
        status="missed",
        expected=frozenset({"neighbours"}),
        got=frozenset(),
        reason="expected ['neighbours'], got []",
    )
    report = format_fault_report([missed])
    assert "0.0%" in report
    assert "MISS fake / too_wide / too_much: expected ['neighbours'], got []" in report

    # Matrix helper runs cleanly with subset of faults.
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        outcomes = run_fault_matrix(
            object(),
            [suite],
            faults=[GENERIC_FAULTS_BY_NAME["nothing_done"]],
            action_names={"batch_append"},
            doc_opener=opener,
        )
    assert len(outcomes) == 1 and outcomes[0].status == "caught"


def test_fault_matrix_excludes_checks_that_already_fail_clean() -> None:
    """Faults whose checks already fail without a fault are marked inapplicable, never credited as caught."""
    app = _make_fake_app()

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    def two_step_exec(doc: _FakeDoc, ctx: Any, tool_name: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        res = _fake_execute_tool(doc, ctx, tool_name, args, **kw)
        if res.get("status") == "ok":
            doc.um.push("stray-second-step", doc.state)
        return res

    # Case 1: known undo bug (leaves two undo steps). Undo faults must not be credited as caught.
    set_value = _make_actions()[1]
    suite_undo = AppSuite(
        doc_type="fake",
        app=app,
        actions=(set_value,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
        known_failures={("set_value", "undo"): "leaves two undo steps"},
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=two_step_exec):
        outcomes_undo = {o.fault: o for o in run_fault_matrix(object(), [suite_undo], doc_opener=opener)}
    assert outcomes_undo["extra_undo_step"].status == "inapplicable"
    assert "already fails undo" in outcomes_undo["extra_undo_step"].reason
    assert outcomes_undo["undo_list_cleared"].status == "inapplicable"
    assert "already fails undo" in outcomes_undo["undo_list_cleared"].reason
    assert outcomes_undo["nothing_done"].status == "caught"
    assert outcomes_undo["wrong_place"].status == "caught"
    assert outcomes_undo["too_much"].status == "caught"
    assert outcomes_undo["lost_on_saving"].status == "caught"

    # Case 2: action broken on landed, neighbours, and undo with no fault. None of those faults may score caught.
    broken_action = Action(
        name="broken_all",
        tool="set_value",
        area="items",
        make=lambda _v, _r: Call(
            args={"index": 0, "text": "X"},
            allowed={"items": 0, "parts": frozenset()},
            landed=lambda _b, _a: False,
        ),
    )
    suite_broken = AppSuite(
        doc_type="fake",
        app=app,
        actions=(broken_action,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=two_step_exec):
        outcomes_broken = {o.fault: o for o in run_fault_matrix(object(), [suite_broken], doc_opener=opener)}
    for name in ("nothing_done", "done_twice", "wrong_place", "half_done", "too_much", "extra_undo_step", "undo_list_cleared"):
        assert outcomes_broken[name].status == "inapplicable", f"{name}: {outcomes_broken[name]}"
        assert "already fails" in outcomes_broken[name].reason
    assert outcomes_broken["lost_on_saving"].status == "caught"


def test_smoke_rebuild_before_save_baseline_refreshes_open_snapshot() -> None:
    """A rebuild that leaves a field changed still gives each fault a matching opening snapshot."""
    app = _make_fake_app()
    batch_append = _make_actions()[0]

    class _LeftoverDoc(_FakeDoc):
        def reset(self) -> None:
            super().reset()
            self.resets = getattr(self, "resets", 0) + 1
            if self.resets > 1:
                self.state["parts"]["footer"] = "F-kept"

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _LeftoverDoc(_initial_state())

    seen: list[tuple[Any, Any]] = []
    orig = run_generic_fault

    def spy(ctx: Any, doc: _FakeDoc, spy_app: Any, action: Any, fault: Any, **kwargs: Any) -> Any:
        seen.append((kwargs.get("initial_snapshot"), spy_app.snapshot(doc)))
        return orig(ctx, doc, spy_app, action, fault, **kwargs)

    suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=(batch_append,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )
    with (
        patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool),
        patch("tests.edit_checks.runner.run_generic_fault", side_effect=spy),
    ):
        run_generic_faults_smoke(object(), [suite], doc_opener=opener)
    assert seen
    for initial, now in seen:
        assert initial is None or initial == now


def test_writer_fault_matrix_passes_the_fault_document_snapshot() -> None:
    """Each Writer fault is checked against the document it opens, which is not the clean-run document."""
    app = _make_fake_app()
    batch_append = _make_actions()[0]
    opened = [0]

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        opened[0] += 1
        state = _initial_state()
        state["parts"]["footer"] = f"F{opened[0]}"
        yield _FakeDoc(state)

    seen: list[bool] = []
    orig = run_generic_fault

    def spy(ctx: Any, doc: _FakeDoc, spy_app: Any, action: Any, fault: Any, **kwargs: Any) -> Any:
        initial = kwargs.get("initial_snapshot")
        seen.append(initial is not None and initial == spy_app.snapshot(doc))
        return orig(ctx, doc, spy_app, action, fault, **kwargs)

    suite = AppSuite(
        doc_type="writer",
        app=app,
        actions=(batch_append,),
        make_preparer=lambda _ctx, _doc: (lambda: None),
        sample_snapshot=_initial_state,
    )
    with (
        patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool),
        patch("tests.edit_checks.runner.run_generic_fault", side_effect=spy),
    ):
        run_fault_matrix(
            None,
            [suite],
            faults=[GENERIC_FAULTS_BY_NAME["nothing_done"], GENERIC_FAULTS_BY_NAME["extra_undo_step"]],
            doc_opener=opener,
        )
    assert seen == [True, True]


def test_run_fault_step_reuses_the_opening_snapshot() -> None:
    """A fault step with a matching base takes one snapshot: the one after the edit."""
    app = _make_fake_app()
    batch_append = _make_actions()[0]
    doc = _FakeDoc(_initial_state())
    base = app.snapshot(doc)
    taken: list[int] = []

    def counting_snapshot(target: _FakeDoc) -> dict[str, Any]:
        taken.append(1)
        return app.snapshot(target)

    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        run_fault_step(
            None,
            doc,
            replace(app, snapshot=counting_snapshot),
            batch_append,
            GENERIC_FAULTS_BY_NAME["extra_undo_step"],
            seed=7,
            initial_saved=None,
            base_open=base,
            prepare=doc.reset,
            needs_rebuild=False,
        )
    assert len(taken) == 1


def test_smoke_rescoring_skips_checks_that_already_fail_clean() -> None:
    """Smoke must not credit a fault whose catching check already fails on the clean run."""
    app = _make_fake_app()

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    def two_step_exec(doc: _FakeDoc, ctx: Any, tool_name: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        res = _fake_execute_tool(doc, ctx, tool_name, args, **kw)
        if res.get("status") == "ok":
            doc.um.push("stray-second-step", doc.state)
        return res

    set_value = _make_actions()[1]
    suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=(set_value,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
        known_failures={("set_value", "undo"): "leaves two undo steps"},
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=two_step_exec):
        problems = run_generic_faults_smoke(
            object(),
            [suite],
            faults=[GENERIC_FAULTS_BY_NAME["extra_undo_step"]],
            doc_opener=opener,
        )
    assert problems == ["fake / extra_undo_step: no applicable action found"]


def test_generic_faults_smoke_requires_every_fault_and_skips_unused_cleans() -> None:
    """Smoke still demands every fault kind, and does not clean an action whose fault is inapplicable."""
    app = _make_fake_app()
    actions = _make_actions()
    set_value = actions[1]
    batch_append = actions[0]
    refused = actions[5]
    set_again = Action("set_again", "set_value", "items", set_value.make)

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=(set_value, set_again, batch_append),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )
    cleaned: list[str] = []

    def tracking_clean(*args: Any, **kwargs: Any) -> Any:
        cleaned.append(args[3].name)
        return run_clean_action(*args, **kwargs)

    with (
        patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool),
        patch("tests.edit_checks.runner.run_clean_action", side_effect=tracking_clean),
    ):
        problems = run_generic_faults_smoke(object(), [suite], doc_opener=opener)
    assert problems == []
    assert "set_again" not in cleaned

    save_calls: list[int] = []
    orig_save = app.save_snapshots

    def tracking_save(ctx: Any, doc: _FakeDoc) -> dict[str, dict[str, Any]]:
        save_calls.append(1)
        return orig_save(ctx, doc)

    save_suite = AppSuite(
        doc_type="fake",
        app=replace(app, save_snapshots=tracking_save),
        actions=(batch_append,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        assert run_generic_faults_smoke(
            object(),
            [save_suite],
            faults=[GENERIC_FAULTS_BY_NAME["nothing_done"]],
            doc_opener=opener,
        ) == []
    assert save_calls == []

    refused_suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=(refused,),
        make_preparer=lambda _ctx, d: d.reset,
        sample_snapshot=_initial_state,
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        missing = run_generic_faults_smoke(object(), [refused_suite], doc_opener=opener)
    for fault in GENERIC_FAULTS:
        assert any(fault.name in problem for problem in missing)


def test_target_keys_prevent_false_wrong_place_and_half_done_and_support_style_with_content() -> None:
    """Only _TARGET_KEYS change for wrong_place or stay protected in half_done; style is a target with content."""
    app = _make_fake_app()

    # Random width payload on the same index must not count as wrong_place.
    def exec_width(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        doc.state["items"][args["index"]]["w"] = (args["width"], args.get("unit", "mm"))
        doc.um.push("width", prior)
        return {"status": "ok"}

    width_action = Action(
        name="set_width",
        tool="set_width",
        area="items",
        make=lambda _v, r: (
            lambda w: Call(
                args={"index": 0, "width": w},
                allowed={"items": 1, "parts": frozenset()},
                landed=lambda _b, a: a["items"][0].get("w") == (w, "mm"),
            )
        )(r.randrange(5, 99)),
    )
    doc_w = _FakeDoc(_initial_state())
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=exec_width):
        out_width = run_generic_fault(None, doc_w, app, width_action, GENERIC_FAULTS_BY_NAME["wrong_place"], seed=1)
    assert out_width.status == "inapplicable"
    assert "one location" in out_width.reason

    # Optional sheet_index target must never be dropped by half_done.
    def exec_tint(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        doc.state["items"][args.get("sheet_index", 0)]["color"] = args["color_value"]
        doc.um.push("tint", prior)
        return {"status": "ok"}

    tint_action = Action(
        name="tint",
        tool="tint",
        area="items",
        make=lambda _v, _r: Call(
            args={"color_value": "red", "sheet_index": 1},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][1].get("color") == "red",
        ),
    )
    doc_t = _FakeDoc(_initial_state())
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=exec_tint):
        out_tint = run_generic_fault(None, doc_t, app, tint_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=1)
    assert out_tint.status == "inapplicable"
    assert "single-part" in out_tint.reason

    # style with content (like page_set_header_footer_text) is treated as a target key by wrong_place.
    def exec_hdr(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        doc.state["parts"][args["style"]] = args["content"]
        doc.um.push("hdr", prior)
        return {"status": "ok"}

    def make_hdr(_v: dict[str, Any], r: Any) -> Call[dict[str, Any], dict[str, Any]]:
        style = r.choice(["header", "footer"])
        content = f"H-{r.randrange(100, 999)}"
        return Call(
            args={"style": style, "region": "header", "content": content},
            allowed={"items": 0, "parts": frozenset({style})},
            landed=lambda _b, a: a["parts"][style] == content,
        )

    hdr_action = Action("set_style_hdr", "set_style_hdr", "parts", make_hdr)
    doc_h = _FakeDoc(_initial_state())
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=exec_hdr):
        out_hdr = run_generic_fault(None, doc_h, app, hdr_action, GENERIC_FAULTS_BY_NAME["wrong_place"], seed=0)
    assert out_hdr.status == "caught", out_hdr
    assert out_hdr.got & frozenset({"landed", "neighbours"})


def test_half_done_rejects_variant_matching_full_edit_and_undo_clearing_edit() -> None:
    """Dropping an argument equal to the tool default gives the full edit and must report inapplicable, not missed."""
    app = _make_fake_app()

    def exec_width_unit(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if "width" not in args:
            return {"status": "error", "code": "VALIDATION_ERROR", "message": "width required"}
        prior = _clone_state(doc.state)
        doc.state["items"][args["index"]]["w"] = (args["width"], args.get("unit", "mm"))
        doc.um.push("width", prior)
        return {"status": "ok"}

    width_unit_action = Action(
        name="set_width_unit",
        tool="set_width_unit",
        area="items",
        make=lambda _v, _r: Call(
            args={"index": 0, "width": 5, "unit": "mm"},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][0].get("w") == (5, "mm"),
        ),
    )
    doc = _FakeDoc(_initial_state())
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=exec_width_unit):
        outcome = run_generic_fault(None, doc, app, width_unit_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=0)
    assert outcome.status == "inapplicable", outcome
    assert "distinct partial change" in outcome.reason

    # Full edit that clears undo cannot be compared cleanly and reports inapplicable.
    def exec_clear_undo(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        doc.state["items"][args["index"]]["bold"] = args.get("bold")
        doc.state["items"][args["index"]]["italic"] = args.get("italic")
        doc.um.clear()
        return {"status": "ok", "undo_cleared": True}

    app_clear = App(
        doc_type=app.doc_type,
        snapshot=app.snapshot,
        differences=app.differences,
        save_snapshots=app.save_snapshots,
        save_differences=app.save_differences,
        undo_cleared=lambda res: bool(res.get("undo_cleared")),
    )
    props_action = _make_actions()[2]
    doc_clear = _FakeDoc(_initial_state())
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=exec_clear_undo):
        out_clear = run_generic_fault(None, doc_clear, app_clear, props_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=0)
    assert out_clear.status == "inapplicable", out_clear
    assert "undoable step" in out_clear.reason


def test_too_much_finds_neighbour_when_multiple_top_level_keys_change() -> None:
    """When an edit changes both body and a part (such as inserting a footnote), too_much still perturbs a neighbour."""
    before = sample_writer_snapshot()
    after = copy.deepcopy(before)
    after["body"][1]["text"] += " x"
    after["parts"]["notes"].append(("Footnotes", "2", [dict(after["body"][1])]))

    perturbed = perturb_neighbour(before, after, WRITER_APP)
    assert perturbed is not None
    # body[2] is the untouched paragraph right after body[1] and should be perturbed.
    assert perturbed["body"][2]["text"] != after["body"][2]["text"]
    assert perturbed["body"][1] == after["body"][1]
    assert perturbed["parts"] == after["parts"]


def test_clean_run_and_fault_matrix_rebuild_after_undo_clearing_action() -> None:
    """An action that intentionally clears undo triggers a rebuild before the next clean action or fault."""
    app = replace(_make_fake_app(), undo_cleared=lambda res: bool(res.get("undo_cleared")))

    def exec_with_clear(doc: _FakeDoc, ctx: Any, tool: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        if tool == "clears":
            doc.state["parts"]["header"] = args["text"]
            doc.um.clear()
            return {"status": "ok", "undo_cleared": True}
        return _fake_execute_tool(doc, ctx, tool, args, **kw)

    clears = Action(
        name="clears_undo",
        tool="clears",
        area="page",
        make=lambda _v, _r: Call(
            args={"text": "NEW"},
            allowed={"items": 0, "parts": frozenset({"header"})},
            landed=lambda _b, a: a["parts"]["header"] == "NEW",
        ),
    )
    set_value = _make_actions()[1]

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_with_clear):
        suite_pair = AppSuite("fake", app, (clears, set_value), lambda _ctx, d: d.reset, _initial_state)
        assert run_clean_checks(object(), [suite_pair], doc_opener=opener) == {"fake": []}

        suite_single = AppSuite("fake", app, (clears,), lambda _ctx, d: d.reset, _initial_state)
        outcomes = run_fault_matrix(
            object(),
            [suite_single],
            faults=[GENERIC_FAULTS_BY_NAME["too_much"]],
            doc_opener=opener,
        )
    assert len(outcomes) == 1 and outcomes[0].status == "caught", outcomes


def test_half_done_protects_style_and_selector_keys() -> None:
    """half_done never drops style (even without content) or selector flags like is_master_page."""
    app = _make_fake_app()

    def exec_cols(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if "column_count" not in args:
            return {"status": "error", "code": "VALIDATION_ERROR", "message": "column_count required"}
        prior = _clone_state(doc.state)
        doc.state["parts"][args.get("style", "footer")] = args["column_count"]
        doc.um.push("cols", prior)
        return {"status": "ok"}

    cols_action = Action(
        name="set_columns",
        tool="set_columns",
        area="page",
        make=lambda _v, _r: Call(
            args={"style": "header", "column_count": 2},
            allowed={"items": 0, "parts": frozenset({"header"})},
            landed=lambda _b, a: a["parts"]["header"] == 2,
        ),
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_cols):
        out_cols = run_generic_fault(
            None, _FakeDoc(_initial_state()), app, cols_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=1
        )
    assert out_cols.status == "inapplicable"

    def exec_master(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        slot = "header" if args.get("is_master_page", False) else "footer"
        doc.state["parts"][slot] = args["footer"]
        doc.um.push("master", prior)
        return {"status": "ok"}

    master_action = Action(
        name="set_master_footer",
        tool="set_master_footer",
        area="slides",
        make=lambda _v, _r: Call(
            args={"page": 0, "footer": "F", "is_master_page": True},
            allowed={"items": 0, "parts": frozenset({"header"})},
            landed=lambda _b, a: a["parts"]["header"] == "F",
        ),
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_master):
        out_master = run_generic_fault(
            None, _FakeDoc(_initial_state()), app, master_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=1
        )
    assert out_master.status == "inapplicable"


def test_wrong_place_distinguishes_created_names_from_existing_object_names() -> None:
    """name/sheet count as a wrong_place target only when the call's value already exists in before."""
    app = _make_fake_app()

    # Create tools pick a fresh random name/sheet not present in before -> inapplicable.
    for key in ("name", "sheet"):

        def exec_create(
            doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], _k: str = key, **_kw: Any
        ) -> dict[str, Any]:
            prior = _clone_state(doc.state)
            doc.state["items"][0]["made"] = args[_k]
            doc.um.push("make", prior)
            return {"status": "ok"}

        def make_create(_v: dict[str, Any], r: Any, _k: str = key) -> Call[dict[str, Any], dict[str, Any]]:
            fresh = f"new{r.randrange(100, 999)}"
            return Call(
                args={_k: fresh},
                allowed={"items": 1, "parts": frozenset()},
                landed=lambda _b, a, expected=fresh: a["items"][0].get("made") == expected,
            )

        with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_create):
            out_new = run_generic_fault(
                None,
                _FakeDoc(_initial_state()),
                app,
                Action("create", "create", "items", make_create),
                GENERIC_FAULTS_BY_NAME["wrong_place"],
                seed=1,
            )
        assert out_new.status == "inapplicable", f"{key}: {out_new}"

    # Edit tool targeting an existing object name already present in before -> caught.
    def exec_edit_by_name(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        for item in doc.state["items"]:
            if item["text"] == args["name"]:
                item["tag"] = args["tag"]
                doc.um.push("tag", prior)
                return {"status": "ok"}
        return {"status": "error", "code": "NOT_FOUND", "message": args["name"]}

    def make_edit_by_name(v: dict[str, Any], r: Any) -> Call[dict[str, Any], dict[str, Any]]:
        target_name = r.choice([item["text"] for item in v["items"]])
        return Call(
            args={"name": target_name, "tag": "marked"},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a, t=target_name: any(it["text"] == t and it.get("tag") == "marked" for it in a["items"]),
        )

    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_edit_by_name):
        out_existing = run_generic_fault(
            None,
            _FakeDoc(_initial_state()),
            app,
            Action("tag_item", "tag_item", "items", make_edit_by_name),
            GENERIC_FAULTS_BY_NAME["wrong_place"],
            seed=1,
        )
    assert out_existing.status == "caught", out_existing
    assert out_existing.got & frozenset({"landed", "neighbours"})


def test_half_done_drops_last_html_block() -> None:
    """A multi-block HTML content argument drops its trailing block in half_done and is caught by landed."""
    app = _make_fake_app()
    seen_contents: list[str] = []

    def exec_html(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = _clone_state(doc.state)
        seen_contents.append(args["content"])
        doc.state["items"][0]["text"] = args["content"]
        doc.um.push("html", prior)
        return {"status": "ok"}

    html_action = Action(
        name="set_html",
        tool="set_html",
        area="items",
        make=lambda _v, _r: Call(
            args={"index": 0, "content": "<p>a</p><p>b</p>"},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][0]["text"] == "<p>a</p><p>b</p>",
        ),
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_html):
        outcome = run_generic_fault(
            None, _FakeDoc(_initial_state()), app, html_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=0
        )
    assert outcome.status == "caught", outcome
    assert "landed" in outcome.got
    assert seen_contents == ["<p>a</p><p>b</p>", "<p>a</p>"]


def test_half_done_shrinks_a1_range_alongside_2d_values() -> None:
    """When values is a multi-row grid paired with a matching A1 range, half_done shrinks both together."""
    app = _make_fake_app()
    seen: list[tuple[list[str], list[list[Any]]]] = []

    def exec_grid(doc: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rng_str = args["range"][0]
        rows = args["values"]
        expected_rows = 2 if rng_str.endswith("A2:B3") else 1
        if len(rows) != expected_rows:
            return {"status": "error", "code": "GRID_MISMATCH", "message": "shape mismatch"}
        prior = _clone_state(doc.state)
        seen.append((list(args["range"]), [list(r) for r in rows]))
        doc.state["items"][0]["grid"] = [list(r) for r in rows]
        doc.um.push("grid", prior)
        return {"status": "ok"}

    grid_action = Action(
        name="write_grid",
        tool="write_grid",
        area="items",
        make=lambda _v, _r: Call(
            args={"range": ["Costs.A2:B3"], "values": [["Kiwi", 1.1], ["Fig", 1.2]]},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][0].get("grid") == [["Kiwi", 1.1], ["Fig", 1.2]],
        ),
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=exec_grid):
        outcome = run_generic_fault(
            None, _FakeDoc(_initial_state()), app, grid_action, GENERIC_FAULTS_BY_NAME["half_done"], seed=0
        )
    assert outcome.status == "caught", outcome
    assert "landed" in outcome.got
    assert seen[-1] == (["Costs.A2:B2"], [["Kiwi", 1.1]])


def test_runner_setup_before_resets_save_baseline_and_opens_calc_visibly() -> None:
    """AppSuite.setup_before runs before actions, clears base_saved for that step, and Calc opens visibly."""
    app = _make_fake_app()
    doc = _FakeDoc(_initial_state())

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield doc

    def make_needs_setup(v: dict[str, Any], _r: Any) -> Call[dict[str, Any], dict[str, Any]] | None:
        if v["parts"].get("header") != "prepared":
            return None
        return Call(
            args={"index": 0, "text": "after-setup"},
            allowed={"items": 1, "parts": frozenset()},
            landed=lambda _b, a: a["items"][0]["text"] == "after-setup",
        )

    act = Action("needs_setup", "set_value", "items", make_needs_setup)
    suite = AppSuite(
        doc_type="fake",
        app=app,
        actions=(act,),
        make_preparer=lambda _c, d: d.reset,
        sample_snapshot=_initial_state,
        setup_before={"needs_setup": (("set_part", {"part": "header", "text": "prepared"}),)},
    )
    with patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        problems = run_clean_checks(None, [suite], doc_opener=opener)
        assert problems == {"fake": []}
        outcomes = run_fault_matrix(
            None,
            [suite],
            faults=[GENERIC_FAULTS_BY_NAME["nothing_done"], GENERIC_FAULTS_BY_NAME["lost_on_saving"]],
            doc_opener=opener,
        )
    assert [o.status for o in outcomes] == ["caught", "caught"]

    # Default doc_opener passes hidden=False for Calc and hidden=True, reuse=False for Writer.
    calc_suite = AppSuite(
        doc_type="calc",
        app=app,
        actions=(act,),
        make_preparer=lambda _c, d: d.reset,
        sample_snapshot=_initial_state,
        setup_before={"needs_setup": (("set_part", {"part": "header", "text": "prepared"}),)},
    )
    writer_suite = replace(calc_suite, doc_type="writer")
    seen_args: list[tuple[str, bool, bool | None]] = []

    @contextlib.contextmanager
    def fake_native_doc(
        _ctx: Any, *, doc_type: str, hidden: bool = True, reuse: bool | None = None
    ) -> Iterator[_FakeDoc]:
        seen_args.append((doc_type, hidden, reuse))
        yield doc

    with (
        patch("tests.edit_checks.runner.TestingFactory.native_doc", side_effect=fake_native_doc),
        patch("plugin.tests.testing_utils.TestingFactory.execute_tool", side_effect=_fake_execute_tool),
    ):
        assert run_clean_checks(None, [calc_suite, writer_suite]) == {"calc": [], "writer": []}
    assert seen_args == [("calc", False, None), ("writer", True, False)]


@pytest.mark.parametrize("fault_name", ["undo_list_cleared", "lost_on_saving"])
def test_noop_non_undoable_action_is_inapplicable_for_undo_clear_and_lost_save(fault_name: str) -> None:
    """An action that changes nothing and records no undo step is inapplicable for undo_list_cleared and lost_on_saving."""
    doc = _FakeDoc(_initial_state())
    app = _make_fake_app()
    noop_action = Action(
        name="noop_read_only",
        tool="noop_read_only",
        area="items",
        make=lambda _v, _r: Call(
            args={},
            allowed={"items": 0, "parts": frozenset()},
            landed=lambda _b, _a: True,
            expect_undo=False,
        ),
    )

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", return_value={"status": "ok"}):
        outcome = run_generic_fault(None, doc, app, noop_action, GENERIC_FAULTS_BY_NAME[fault_name], seed=0)
    assert outcome.status == "inapplicable", outcome
