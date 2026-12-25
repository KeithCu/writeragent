# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.generic_faults` and :mod:`tests.edit_checks.runner`."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from tests.edit_checks.core import Action, App, Call
from tests.edit_checks.generic_faults import (
    GENERIC_FAULTS,
    GENERIC_FAULTS_BY_NAME,
    FaultOutcome,
    run_generic_fault,
)
from tests.edit_checks.runner import AppSuite, format_fault_report, main as runner_main, run_fault_matrix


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
        make_preparer=lambda d: d.reset,
        sample_snapshot=_initial_state,
    )

    @contextlib.contextmanager
    def opener(_ctx: Any, _doc_type: str) -> Iterator[_FakeDoc]:
        yield _FakeDoc(_initial_state())

    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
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
    with patch("tests.edit_checks.generic_faults.TestingFactory.execute_tool", side_effect=_fake_execute_tool):
        outcomes = run_fault_matrix(
            object(),
            [suite],
            faults=[GENERIC_FAULTS_BY_NAME["nothing_done"]],
            action_names={"batch_append"},
            doc_opener=opener,
        )
    assert len(outcomes) == 1 and outcomes[0].status == "caught"
