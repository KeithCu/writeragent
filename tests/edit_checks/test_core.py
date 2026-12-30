# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the app-agnostic edit-check engine in :mod:`tests.edit_checks.core`."""

from __future__ import annotations

from dataclasses import replace
import random
from typing import Any
from unittest.mock import patch

import pytest

from tests.edit_checks.calc import CALC_APP, stale_formula_results
from tests.edit_checks.core import Action, App, Call, Failure, PlantedFault, check_edits, classify_known_failures, run_with_fault


class _FakeUndoManager:
    def __init__(self, doc: _FakeDoc) -> None:
        self._doc = doc
        self._stack: list[tuple[str, list[str]]] = []

    def getAllUndoActionTitles(self) -> tuple[str, ...]:
        return tuple(title for title, _prev in reversed(self._stack))

    def isUndoPossible(self) -> bool:
        return bool(self._stack)

    def push(self, title: str, prior_lines: list[str]) -> None:
        self._stack.append((title, list(prior_lines)))

    def undo(self) -> None:
        _title, prior = self._stack.pop()
        self._doc.lines = list(prior)

    def clear(self) -> None:
        self._stack.clear()


class _FakeDoc:
    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.um = _FakeUndoManager(self)

    def getUndoManager(self) -> _FakeUndoManager:
        return self.um


def _make_fake_app(
    *,
    saved_override: dict[str, list[str]] | None = None,
) -> App[list[str], int]:
    def snap(doc: _FakeDoc) -> list[str]:
        return list(doc.lines)

    def diffs(before: list[str], after: list[str], allowed: int | None) -> list[str]:
        limit = 0 if allowed is None else allowed
        changed = sum(1 for a, b in zip(before, after) if a != b) + abs(len(before) - len(after))
        return [f"{before!r} -> {after!r}"] if changed > limit else []

    def save_snaps(_ctx: Any, doc: _FakeDoc) -> dict[str, list[str]]:
        if saved_override is not None and doc.lines != ["a", "b"]:
            return dict(saved_override)
        return {".odt": list(doc.lines), ".docx": list(doc.lines)}

    def save_diffs(history: list[list[str]], init_saved: list[str], final_saved: list[str], _fmt: str = "") -> list[str]:
        open_final = history[-1]
        if final_saved != open_final or init_saved != history[0]:
            return [f"open={open_final!r} saved={final_saved!r}"]
        return []

    return App(
        doc_type="fake",
        snapshot=snap,
        differences=diffs,
        save_snapshots=save_snaps,
        save_differences=save_diffs,
        undo_cleared=lambda res: bool(res.get("undo_cleared")),
    )


def _edit_line_action(index: int, new_value: str, *, allowed: int = 1) -> Action[list[str], int]:
    return Action(
        name=f"set_{index}_{new_value}",
        tool="set_line",
        area="lines",
        make=lambda _view, _rng: Call(
            args={"index": index, "value": new_value},
            allowed=allowed,
            landed=lambda _before, after: after[index] == new_value,
        ),
    )


def test_check_edits_clean_chain_and_none_action() -> None:
    doc = _FakeDoc(["a", "b"])
    app = _make_fake_app()
    noop = Action("skip_me", "set_line", "lines", make=lambda _v, _r: None)

    def fake_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push(f"edit-{args['index']}", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        assert check_edits(None, doc, app, [noop], seed=1) == []
        failures = check_edits(
            None,
            doc,
            app,
            [noop, _edit_line_action(0, "A"), _edit_line_action(1, "B")],
            seed=1,
        )
    assert failures == []
    assert doc.lines == ["a", "b"]


def test_check_edits_catches_landed_and_neighbours_and_save() -> None:
    app = _make_fake_app(saved_override={".odt": ["A", "b"], ".docx": ["A", "CORRUPT"]})

    # Landed fails when tool reports ok without applying the edit.
    doc1 = _FakeDoc(["a", "b"])
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        side_effect=lambda d, *_a, **_k: (d.um.push("noop", d.lines), {"status": "ok"})[1],
    ):
        f1 = check_edits(None, doc1, _make_fake_app(), [_edit_line_action(0, "A")])
    assert [f.check for f in f1] == ["landed"]

    # Neighbours fails when two lines change under allowed=1.
    doc2 = _FakeDoc(["a", "b"])

    def touch_both(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[:] = ["A", "STRAY"]
        d.um.push("both", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=touch_both):
        f2 = check_edits(None, doc2, _make_fake_app(), [_edit_line_action(0, "A", allowed=1)])
    assert [f.check for f in f2] == ["neighbours"]

    # Save still runs even when neighbours already failed, unless check_save=False.
    doc_both = _FakeDoc(["a", "b"])
    app_bad_save = _make_fake_app(saved_override={".odt": ["LOST"], ".docx": ["LOST"]})
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=touch_both):
        f_both = check_edits(None, doc_both, app_bad_save, [_edit_line_action(0, "A", allowed=1)])
    assert [f.check for f in f_both] == ["neighbours", "save"]

    doc_opt_out = _FakeDoc(["a", "b"])
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=touch_both):
        f_opt_out = check_edits(
            None, doc_opt_out, app_bad_save, [_edit_line_action(0, "A", allowed=1)], check_save=False
        )
    assert [f.check for f in f_opt_out] == ["neighbours"]

    # Save fails when only the saved reload differs.
    doc3 = _FakeDoc(["a", "b"])

    def clean_edit(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("one", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=clean_edit):
        f3 = check_edits(None, doc3, app, [_edit_line_action(0, "A")])
    assert [f.check for f in f3] == ["save"]
    assert "[.docx]" in f3[0].details


def test_check_edits_undo_step_counts_and_undo_cleared_reset() -> None:
    app = _make_fake_app()

    # Two undo steps fails undo while still checking save when the open document is clean.
    app_bad_save = _make_fake_app(saved_override={".odt": ["A", "b"], ".docx": ["A", "DRIFT"]})
    doc_two = _FakeDoc(["a", "b"])

    def two_steps(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("step1", prior)
        d.um.push("step2", d.lines)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=two_steps):
        failures_two = check_edits(None, doc_two, app_bad_save, [_edit_line_action(0, "A")])
    assert [f.check for f in failures_two] == ["undo", "save"]
    assert failures_two[0].chain is False
    assert failures_two[1].chain is True
    assert "got 2" in failures_two[0].details

    # Announced undo clear resets baseline to state after that edit.
    doc_reset = _FakeDoc(["a", "b"])

    def clearing_then_normal(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        if args["index"] == 0:
            d.um.clear()
            return {"status": "ok", "undo_cleared": True}
        d.um.push("after-reset", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=clearing_then_normal):
        failures_reset = check_edits(
            None,
            doc_reset,
            app,
            [_edit_line_action(0, "A"), _edit_line_action(1, "B")],
        )
    assert failures_reset == []
    assert doc_reset.lines == ["A", "b"]

    # Non-undoable call (expect_undo=False) passes when undo stack is untouched and fails if altered.
    doc_ro = _FakeDoc(["a", "b"])
    ro_act: Action[list[str], int] = Action(
        name="read_only",
        tool="eval",
        area="eval",
        make=lambda _v, _r: Call(args={}, allowed=0, landed=lambda b, a: b == a, expect_undo=False),
    )
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", return_value={"status": "ok"}):
        assert check_edits(None, doc_ro, app, [ro_act], check_save=False) == []
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        side_effect=lambda d, *_a, **_k: (d.um.push("stray", d.lines), {"status": "ok"})[1],
    ):
        f_stray = check_edits(None, doc_ro, app, [ro_act], check_save=False)
    assert [f.check for f in f_stray] == ["undo"]


def test_check_edits_refused_validates_code_and_untouched_state() -> None:
    app = _make_fake_app()
    refused_act = Action(
        name="bad_call",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(args={}, allowed=0, landed=lambda _b, _a: False, expect_refused=True),
    )

    # Coded error leaving doc untouched passes when refusal is expected.
    doc_ok = _FakeDoc(["a", "b"])
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "NOT_FOUND", "message": "missing"},
    ):
        assert check_edits(None, doc_ok, app, [refused_act]) == []

    # An expected refusal that unexpectedly returns ok fails landed.
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        side_effect=lambda d, *_a, **_k: (d.um.push("noop", d.lines), {"status": "ok"})[1],
    ):
        f_ok_refused = check_edits(None, doc_ok, app, [refused_act])
    assert [f.check for f in f_ok_refused] == ["landed"]

    # An unexpected refusal on a normal edit fails landed with code and message, while still checking untouched doc.
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "NEW_REFUSAL", "message": "blocked"},
    ):
        f_unexpected = check_edits(None, doc_ok, app, [_edit_line_action(0, "A")])
    assert [f.check for f in f_unexpected] == ["landed"]
    assert "NEW_REFUSAL" in f_unexpected[0].details and "blocked" in f_unexpected[0].details

    # Unexpected refusal that also mutates the doc fails both refused and landed.
    doc_unexpected_dirty = _FakeDoc(["a", "b"])

    def dirty_unexpected(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        d.lines[0] = "DIRTY"
        return {"status": "error", "code": "NEW_REFUSAL", "message": "blocked"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=dirty_unexpected):
        f_unexp_dirty = check_edits(None, doc_unexpected_dirty, app, [_edit_line_action(0, "A")])
    assert [f.check for f in f_unexp_dirty] == ["refused", "landed"]

    # Uncoded TOOL_EXECUTION_ERROR fails refused.
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": "boom"},
    ):
        f_code = check_edits(None, doc_ok, app, [refused_act])
    assert [f.check for f in f_code] == ["refused"]

    # Mutating document on error fails refused.
    doc_dirty = _FakeDoc(["a", "b"])

    def dirty_error(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        d.lines[0] = "DIRTY"
        return {"status": "error", "code": "NOT_FOUND", "message": "missing"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=dirty_error):
        f_dirty = check_edits(None, doc_dirty, app, [refused_act])
    assert [f.check for f in f_dirty] == ["refused"]


def test_check_edits_undo_allowed_and_classify_known_failures() -> None:
    doc = _FakeDoc(["a", "b"])
    # Simulate an undo that restores content while leaving one allowed view-only slot changed.
    base_app = _make_fake_app()
    app = App(
        doc_type=base_app.doc_type,
        snapshot=base_app.snapshot,
        differences=base_app.differences,
        save_snapshots=base_app.save_snapshots,
        save_differences=base_app.save_differences,
        undo_allowed=1,
    )

    def edit_with_view_drift_on_undo(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        d.um.push("edit", ["a", "VIEW_DRIFT"])
        d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=edit_with_view_drift_on_undo):
        assert check_edits(None, doc, app, [_edit_line_action(0, "A")], check_save=False) == []
        doc2 = _FakeDoc(["a", "b"])
        f_strict = check_edits(None, doc2, base_app, [_edit_line_action(0, "A")], check_save=False)
        assert [f.check for f in f_strict] == ["undo"]
        assert f_strict[0].chain is True

    known = {("act_a", "undo"): "known limit"}
    assert classify_known_failures(["act_a"], [Failure("undo", "act_a", "empty")], known) == []
    assert any("XPASS" in msg for msg in classify_known_failures(["act_a"], [], known))
    assert any("act_b [save]" in msg for msg in classify_known_failures(["act_b"], [Failure("save", "act_b", "lost")], known))


def test_run_with_fault_injects_normal_and_save_only_faults() -> None:
    app = _make_fake_app()

    def clean_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_k: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("one", prior)
        return {"status": "ok"}

    doc1 = _FakeDoc(["a", "b"])
    normal_fault: PlantedFault[list[str], int] = PlantedFault(
        "stray_neighbour",
        frozenset({"neighbours"}),
        _edit_line_action(0, "A"),
        lambda d: d.lines.__setitem__(1, "CORRUPT"),
    )
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=clean_exec):
        f1 = run_with_fault(None, doc1, app, normal_fault, seed=0)
    assert [f.check for f in f1] == ["neighbours"]

    doc2 = _FakeDoc(["a", "b"])
    save_fault: PlantedFault[list[str], int] = PlantedFault(
        "save_drift",
        frozenset({"save"}),
        _edit_line_action(0, "A"),
        lambda d: d.lines.__setitem__(1, "SAVED_ONLY"),
        on_save_only=True,
        restore=lambda d: d.lines.__setitem__(1, "b"),
    )
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=clean_exec):
        f2 = run_with_fault(None, doc2, app, save_fault, seed=0)
    assert [f.check for f in f2] == ["save"]
    assert doc2.lines == ["a", "b"]


def test_check_edits_skipped_prepare_view_initial_snapshot_and_make_error() -> None:
    doc = _FakeDoc(["a", "b"])
    snap_calls = 0
    seen_tags: list[str] = []

    def counting_snap(d: _FakeDoc) -> list[str]:
        nonlocal snap_calls
        snap_calls += 1
        return list(d.lines)

    base = _make_fake_app()
    app = App(
        doc_type=base.doc_type,
        snapshot=counting_snap,
        differences=base.differences,
        save_snapshots=base.save_snapshots,
        save_differences=base.save_differences,
        undo_cleared=base.undo_cleared,
        prepare_view=lambda _ctx, _doc, snap: [*snap, "view-marker"],
    )

    def make_needs_view(view: list[str], _rng: Any) -> Call[list[str], int] | None:
        seen_tags.append(view[-1])
        return Call(args={"index": 0, "value": "A"}, allowed=1, landed=lambda _b, a: a[0] == "A")

    def make_raises(_view: list[str], _rng: Any) -> Call[list[str], int] | None:
        raise RuntimeError("get_content failed")

    noop = Action("no_target", "set_line", "lines", make=lambda _v, _r: None)
    edit = Action("needs_view", "set_line", "lines", make=make_needs_view)
    broken = Action("broken_make", "set_line", "lines", make=make_raises)

    def fake_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("e", prior)
        return {"status": "ok"}

    skipped: list[str] = []
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        failures = check_edits(
            None,
            doc,
            app,
            [edit, noop, broken],
            initial_snapshot=["a", "b"],
            check_save=False,
            skipped=skipped,
        )
    assert len(failures) == 1
    assert failures[0].check == "landed"
    assert failures[0].action == "broken_make"
    assert "get_content failed" in failures[0].details
    assert "Traceback (most recent call last):" in failures[0].details
    assert skipped == ["no_target"]
    assert seen_tags == ["view-marker"]
    # Only after-edit and after-undo snapshots ran (initial_snapshot skipped the pre-edit snapshot).
    assert snap_calls == 2


def test_classify_known_failures() -> None:
    known: dict[tuple[str, Any], str] = {("add a comment", "undo"): "two undo steps"}
    assert classify_known_failures(["add a comment"], [Failure("undo", "add a comment", "got 2")], known) == []
    xpass = classify_known_failures(["add a comment"], [], known)
    assert len(xpass) == 1 and "XPASS" in xpass[0] and "two undo steps" in xpass[0]
    unexpected = classify_known_failures(["set a cell"], [Failure("save", "set a cell", "lost")], known)
    assert len(unexpected) == 1 and "set a cell [save]" in unexpected[0]


def test_known_save_failures_are_classified_per_format() -> None:
    known: dict[tuple[str, Any], str] = {("add a shape", "save.docx"): "lost in .docx"}
    docx = "[.docx] shapes: count 2 -> 1"
    assert classify_known_failures(["add a shape"], [Failure("save", "add a shape", docx)], known) == []

    both = classify_known_failures(["add a shape"], [Failure("save", "add a shape", docx + "\n[.odt] shapes: count 2 -> 1")], known)
    assert both == ["add a shape [save.odt]: [.odt] shapes: count 2 -> 1"]

    odt_only = classify_known_failures(["add a shape"], [Failure("save", "add a shape", "[.odt] body: a\nb")], known)
    assert len(odt_only) == 2 and "[save.odt]: [.odt] body: a\nb" in odt_only[0] and "[save.docx]: XPASS" in odt_only[1]


def test_check_edits_noop_equal_snapshots_expects_no_undo_step() -> None:
    """Writing equal values twice leaves snapshots equal and expects no undo step on the second call."""
    doc = _FakeDoc(["a", "b"])
    app = _make_fake_app()

    def idempotent_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if d.lines[args["index"]] == args["value"]:
            return {"status": "ok"}
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("set", prior)
        return {"status": "ok"}

    action = _edit_line_action(0, "A")
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=idempotent_exec):
        failures = check_edits(None, doc, app, [action, action], check_save=False)
    assert failures == []
    assert doc.lines == ["a", "b"]

    # A real change that omits an undo step still fails undo.
    doc_missing_undo = _FakeDoc(["a", "b"])

    def silent_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=silent_exec):
        f_missing = check_edits(None, doc_missing_undo, app, [action], check_save=False)
    assert [f.check for f in f_missing] == ["undo"]


def test_check_edits_save_caps_diff_lines_per_format() -> None:
    """25 diffs in the first saved format must not drop diffs from the second saved format."""
    doc = _FakeDoc(["a", "b"])

    def save_snaps(_ctx: Any, d: _FakeDoc) -> dict[str, list[str]]:
        return {".odt": list(d.lines), ".docx": list(d.lines)}

    def save_diffs(_hist: list[list[str]], init: list[str], final: list[str], _fmt: str = "") -> list[str]:
        if final == ["odt-25"]:
            return [f"styles.ParagraphStyles.S{i}.ParaTopMargin: 0 -> 5" for i in range(25)]
        return ["body.removed: length 0 -> 1 ([] -> ['First bullet'])"]

    app = replace(
        _make_fake_app(),
        save_snapshots=lambda _ctx, d: {".odt": ["odt-25"], ".docx": ["docx-1"]} if d.lines[0] == "A" else save_snaps(_ctx, d),
        save_differences=save_diffs,
    )

    def ok_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("set", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=ok_exec):
        failures = check_edits(None, doc, app, [_edit_line_action(0, "A")], check_save=True)
    save_fails = [f for f in failures if f.check == "save"]
    assert len(save_fails) == 1
    lines = save_fails[0].details.splitlines()
    assert len(lines) == 21
    assert sum(ln.startswith("[.odt] ") for ln in lines) == 20
    assert any(ln.startswith("[.docx] body.removed:") for ln in lines)


def test_check_edits_skip_save_formats_skips_only_named_format() -> None:
    """Call.skip_save_formats skips that format for single calls and chains while keeping other formats checked."""
    app_docx_bad = _make_fake_app(saved_override={".odt": ["A", "b"], ".docx": ["a", "b"]})
    app_odt_bad = _make_fake_app(saved_override={".odt": ["a", "b"], ".docx": ["a", "b"]})

    skip_docx = Action(
        name="refresh_like",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(
            args={"index": 0, "value": "A"},
            allowed=1,
            landed=lambda _b, after: after[0] == "A",
            skip_save_formats=frozenset({".docx"}),
        ),
    )

    def ok_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("set", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=ok_exec):
        # Skipping .docx passes when only .docx diverges.
        assert check_edits(None, _FakeDoc(["a", "b"]), app_docx_bad, [skip_docx]) == []
        # .odt is not skipped, so an .odt failure next to it still fails.
        odt_fails = check_edits(None, _FakeDoc(["a", "b"]), app_odt_bad, [skip_docx])
        assert [f.check for f in odt_fails] == ["save"] and "[.odt]" in odt_fails[0].details
        # Without skip_save_formats, .docx divergence still fails.
        normal_fails = check_edits(None, _FakeDoc(["a", "b"]), app_docx_bad, [_edit_line_action(0, "A")])
        assert [f.check for f in normal_fails] == ["save"] and "[.docx]" in normal_fails[0].details
        # In a chain containing skip_docx, .docx is skipped while .odt still catches save failures.
        assert check_edits(None, _FakeDoc(["a", "b"]), app_docx_bad, [skip_docx, _edit_line_action(1, "b")]) == []
        chain_odt_fails = check_edits(None, _FakeDoc(["a", "b"]), app_odt_bad, [skip_docx, _edit_line_action(1, "b")])
        assert [f.check for f in chain_odt_fails] == ["save"] and "[.odt]" in chain_odt_fails[0].details


def test_check_edits_handles_save_induced_undo_steps() -> None:
    """Save-induced LibreOffice undo steps (e.g. 'Sort shapes') do not break the 1-step check or block edit rollback."""

    def _app_with_save_undo(*, push_on_first_save: bool, push_on_final_save: bool) -> App[list[str], int]:
        calls = 0

        def save_snaps(_ctx: Any, d: _FakeDoc) -> dict[str, list[str]]:
            nonlocal calls
            calls += 1
            if (calls == 1 and push_on_first_save) or (calls > 1 and push_on_final_save):
                d.um.push("Sort shapes", list(d.lines))
            return {".odt": list(d.lines)}

        base = _make_fake_app()
        return App(
            doc_type=base.doc_type,
            snapshot=base.snapshot,
            differences=base.differences,
            save_snapshots=save_snaps,
            save_differences=base.save_differences,
        )

    def ok_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("WriterAgent edit#1", prior)
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=ok_exec):
        # First save (baseline) adds "Sort shapes" before the edit: edit still counts as 1 step and undoes cleanly.
        doc1 = _FakeDoc(["a", "b"])
        assert check_edits(None, doc1, _app_with_save_undo(push_on_first_save=True, push_on_final_save=False), [_edit_line_action(0, "A")]) == []
        assert doc1.lines == ["a", "b"]

        # Final save adds "Sort shapes" on top of the edit step: undo clears "Sort shapes" and undoes the edit too.
        doc2 = _FakeDoc(["a", "b"])
        assert check_edits(None, doc2, _app_with_save_undo(push_on_first_save=False, push_on_final_save=True), [_edit_line_action(0, "A")]) == []
        assert doc2.lines == ["a", "b"]

    # Negative check: an edit that fails to restore the document on undo is still caught even when save pushed "Sort shapes".
    def leaky_undo_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        d.lines[args["index"]] = args["value"]
        d.um.push("WriterAgent edit#1", ["CORRUPT", "b"])
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=leaky_undo_exec):
        fails = check_edits(
            None,
            _FakeDoc(["a", "b"]),
            _app_with_save_undo(push_on_first_save=False, push_on_final_save=True),
            [_edit_line_action(0, "A")],
        )
        assert [f.check for f in fails] == ["undo"]


def test_check_edits_expect_code_rejects_mismatched_refusal_code() -> None:
    """Call.expect_code fails the refused check when a refused tool returns a different error code."""
    app = _make_fake_app()
    action = Action(
        name="refused_with_code",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(
            args={"index": 0, "value": "A"},
            allowed=0,
            landed=lambda _b, _a: False,
            expect_refused=True,
            expect_code="INVALID_PARAM",
        ),
    )

    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "INVALID_PARAM", "message": "not supported"},
    ):
        assert check_edits(None, _FakeDoc(["a", "b"]), app, [action], check_save=False) == []

    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "SEARCH_NOT_FOUND", "message": "missing"},
    ):
        fails = check_edits(None, _FakeDoc(["a", "b"]), app, [action], check_save=False)
    assert [f.check for f in fails] == ["refused"]
    assert "INVALID_PARAM" in fails[0].details and "SEARCH_NOT_FOUND" in fails[0].details


def test_check_edits_keeps_the_other_calls_when_one_edit_is_taken_out() -> None:
    drawn: list[tuple[str, int]] = []

    def _action(name: str) -> Action[list[str], int]:
        def make(_view: list[str], rng: random.Random) -> None:
            drawn.append((name, rng.randrange(10**9)))

        return Action(name, name, "text", make)

    first, second, third = _action("first"), _action("second"), _action("third")
    doc = _FakeDoc(["a"])
    check_edits(None, doc, _make_fake_app(), [first, second, third, first], seed=4)
    full = list(drawn)
    drawn.clear()
    check_edits(None, doc, _make_fake_app(), [first, third, first], seed=4)

    assert drawn == [full[0], full[2], full[3]]
    # The same action draws differently the second time it comes up.
    assert full[0] != full[3]


def test_check_edits_history_steps_walk_the_undo_states() -> None:
    doc = _FakeDoc(["a", "b"])
    redo: list[tuple[str, list[str]]] = []

    def fake_exec(d: _FakeDoc, _ctx: Any, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name == "undo":
            redo.append((d.um.getAllUndoActionTitles()[0], list(d.lines)))
            d.um.undo()
        elif name == "redo":
            title, lines = redo.pop()
            d.um.push(title, d.lines)
            d.lines = lines
        elif name == "bad_undo":
            # Takes the step off the stack but leaves the document as it was.
            d.um._stack.pop()
        else:
            d.um.push("edit", d.lines)
            d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    def history(name: str, steps: int) -> Action[list[str], int]:
        return Action(
            name=name,
            tool=name,
            area="history",
            make=lambda _v, _r: Call(args={}, allowed=2, landed=lambda _b, _a: True, history_steps=steps),
        )

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        chain = [_edit_line_action(0, "A"), _edit_line_action(1, "B"), history("undo", -1), history("redo", 1)]
        assert check_edits(None, doc, _make_fake_app(), chain, check_save=False) == []

        wrong = check_edits(
            None,
            _FakeDoc(["a", "b"]),
            _make_fake_app(),
            [_edit_line_action(0, "A"), history("bad_undo", -1)],
            check_save=False,
        )
    assert [(f.check, f.action) for f in wrong] == [("undo", "bad_undo")]


def test_check_edits_history_steps_do_not_blame_undo_for_an_earlier_edit() -> None:
    def fake_exec(d: _FakeDoc, _ctx: Any, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name == "undo":
            if d.um.isUndoPossible():
                d.um.undo()
        else:
            if args["index"] == 0:
                d.um.push("edit", d.lines)
            # The edit of line 1 records no step.
            d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    undo: Action[list[str], int] = Action(
        name="undo",
        tool="undo",
        area="history",
        make=lambda _v, _r: Call(args={}, allowed=2, landed=lambda _b, _a: True, history_steps=-1),
    )
    unrecorded = replace(
        _edit_line_action(1, "B"),
        make=lambda _v, _r: Call(args={"index": 1, "value": "B"}, allowed=1, landed=lambda _b, _a: True, expect_undo=False),
    )
    for edit in (_edit_line_action(1, "B"), unrecorded):
        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
            failures = check_edits(
                None, _FakeDoc(["a", "b"]), _make_fake_app(), [_edit_line_action(0, "A"), edit, undo], check_save=False
            )
        assert [f.action for f in failures if f.action == "undo"] == []

    # The closing Undo check cannot take back the unrecorded edit either.
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        failures = check_edits(
            None, _FakeDoc(["a", "b"]), _make_fake_app(), [unrecorded, _edit_line_action(0, "A")], check_save=False
        )
    assert failures == []


def test_check_edits_partial_refusal_checks_what_landed() -> None:
    def fails_after_first(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        d.um.push("partial", d.lines)
        d.lines[0] = "A"
        return {"status": "error", "code": "ITEM_FAILED", "message": "second item failed"}

    action: Action[list[str], int] = Action(
        name="batch",
        tool="batch",
        area="lines",
        make=lambda _v, _r: Call(
            args={},
            allowed=1,
            landed=lambda _b, after: after[0] == "A",
            expect_refused=True,
            partial=True,
        ),
    )
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fails_after_first):
        assert check_edits(None, _FakeDoc(["a", "b"]), _make_fake_app(), [action], check_save=False) == []


@pytest.mark.parametrize("code", ["OTHER", 123])
def test_check_edits_partial_refusal_checks_the_error_code(code: Any) -> None:
    def fails_after_first(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        d.um.push("partial", d.lines)
        d.lines[0] = "A"
        return {"status": "error", "code": code, "message": "second item failed"}

    action: Action[list[str], int] = Action(
        name="batch",
        tool="batch",
        area="lines",
        make=lambda _v, _r: Call(
            args={},
            allowed=1,
            landed=lambda _b, after: after[0] == "A",
            expect_refused=True,
            expect_code="ITEM_FAILED",
            partial=True,
        ),
    )
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fails_after_first):
        failures = check_edits(None, _FakeDoc(["a", "b"]), _make_fake_app(), [action], check_save=False)
    assert [f.check for f in failures] == ["refused"]


def test_check_edits_reports_a_history_landed_check_that_raises() -> None:
    def fake_exec(d: _FakeDoc, _ctx: Any, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name == "undo":
            d.um.undo()
        else:
            d.um.push("edit", d.lines)
            d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    undo: Action[list[str], int] = Action(
        name="undo",
        tool="undo",
        area="history",
        make=lambda _v, _r: Call(args={}, allowed=2, landed=lambda _b, after: after[9] == "", history_steps=-1),
    )
    chain = [_edit_line_action(0, "A"), undo, _edit_line_action(1, "B")]
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        failures = check_edits(None, _FakeDoc(["a", "b"]), _make_fake_app(), chain, check_save=False)
    assert [(f.check, f.action) for f in failures] == [("landed", "undo")]


def test_check_edits_takes_no_saved_base_for_an_expected_refusal() -> None:
    saves: list[None] = []
    fake = _make_fake_app()

    def save_snapshots(ctx: Any, doc: Any) -> dict[str, list[str]]:
        saves.append(None)
        return fake.save_snapshots(ctx, doc)

    app = replace(fake, save_snapshots=save_snapshots)
    refused = Action(
        name="bad_call",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(args={}, allowed=0, landed=lambda _b, _a: False, expect_refused=True),
    )
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "NOT_FOUND", "message": "missing"},
    ):
        assert check_edits(None, _FakeDoc(["a"]), app, [refused]) == []
    assert saves == []


def test_check_edits_takes_no_saved_base_after_an_unexpected_success() -> None:
    """A base taken then would hold the first change, and blame the next edit for it."""
    should_refuse = Action(
        name="should_refuse",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(
            args={"index": 0, "value": "A"}, allowed=0, landed=lambda _b, _a: False, expect_refused=True
        ),
    )

    def apply(doc: _FakeDoc, _ctx: Any, _tool: str, args: dict[str, Any], **_kwargs: Any) -> dict[str, str]:
        doc.um.push("edit", doc.lines)
        doc.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=apply):
        failures = check_edits(
            None, _FakeDoc(["a", "b"]), _make_fake_app(), [should_refuse, _edit_line_action(1, "B")]
        )

    assert [(f.check, f.action) for f in failures] == [("landed", "should_refuse"), ("neighbours", "should_refuse")]


def test_check_edits_undo_each_step_catches_a_middle_undo_an_older_one_repairs() -> None:
    """A wrong middle Undo that a later Undo hides from the end comparison is caught step by step."""

    def fake_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        # Undo of the second edit restores the wrong middle state; undoing the first edit repairs it.
        if args["index"] == 1:
            prior = ["A", "WRONG", "c"]
        d.um.push("edit", prior)
        return {"status": "ok"}

    chain = [_edit_line_action(0, "A"), _edit_line_action(1, "B"), _edit_line_action(2, "C")]
    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
        hidden = check_edits(None, _FakeDoc(["a", "b", "c"]), _make_fake_app(), chain, check_save=False)
        caught = check_edits(
            None,
            _FakeDoc(["a", "b", "c"]),
            replace(_make_fake_app(), undo_each_step=True),
            chain,
            check_save=False,
        )
    assert hidden == []
    assert [(f.check, f.action) for f in caught] == [("undo", "set_1_B")]
    assert "undoing step 2 of 3" in caught[0].details
    assert caught[0].chain is False


def test_check_edits_skips_the_final_undo_where_libreoffice_cannot_undo() -> None:
    def fake_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        # The step restores other text than the edit replaced, like a broken Undo.
        d.um.push("Edit", ["broken"])
        d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    for can_undo, expected in ((True, ["undo"]), (False, [])):
        doc = _FakeDoc(["a", "b"])
        end: list[list[str]] = []
        asked: list[list[str]] = []
        app = replace(_make_fake_app(), can_undo=lambda d, can=can_undo: asked.append(list(d.lines)) is None and can)
        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec):
            failures = check_edits(None, doc, app, [_edit_line_action(0, "x")], end_snapshot=end)
        assert [f.check for f in failures] == expected
        assert end == [doc.lines]
        assert asked == [["a", "b"]], "asked once, of the unedited document"


def test_check_edits_live_check_runs_before_snapshot() -> None:
    """A live-check problem is recorded before snapshot recalculates, after the edit and after Undo."""
    pending = {"stale": False}

    def snap(doc: _FakeDoc) -> list[str]:
        pending["stale"] = False
        return list(doc.lines)

    def live(_doc: _FakeDoc) -> list[str]:
        return ["stale"] if pending["stale"] else []

    def fake_exec(d: _FakeDoc, _ctx: Any, _name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        prior = list(d.lines)
        d.lines[args["index"]] = args["value"]
        d.um.push("edit", prior)
        pending["stale"] = True
        return {"status": "ok"}

    orig_undo = _FakeUndoManager.undo

    def undo_and_mark(self: _FakeUndoManager) -> None:
        orig_undo(self)
        pending["stale"] = True

    app = replace(_make_fake_app(), snapshot=snap, live_check=live, undo_each_step=True)
    with (
        patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec),
        patch.object(_FakeUndoManager, "undo", undo_and_mark),
    ):
        failures = check_edits(None, _FakeDoc(["a", "b"]), app, [_edit_line_action(0, "A")], check_save=False)
    assert [(f.check, f.action, f.details, f.chain) for f in failures] == [
        ("neighbours", "set_0_A", "stale", False),
        ("undo", "set_0_A", "stale", False),
    ]
    assert CALC_APP.live_check is stale_formula_results


def test_accepted_refusal_is_skipped_when_the_document_is_unchanged() -> None:
    app = _make_fake_app()
    action = Action(
        name="maybe_refuse",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(
            args={"index": 0, "value": "A"},
            allowed=1,
            landed=lambda _b, _a: False,
            ok_refusal_codes=frozenset({"INVALID_PARAM"}),
        ),
    )
    skipped: list[str] = []
    with patch(
        "tests.edit_checks.core.TestingFactory.execute_tool",
        return_value={"status": "error", "code": "INVALID_PARAM", "message": "no"},
    ):
        failures = check_edits(None, _FakeDoc(["a", "b"]), app, [action], check_save=False, skipped=skipped)
    assert failures == []
    assert skipped == ["maybe_refuse"]


def test_accepted_refusal_that_changed_the_document_is_one_refused_failure() -> None:
    app = _make_fake_app()
    action = Action(
        name="maybe_refuse",
        tool="set_line",
        area="lines",
        make=lambda _v, _r: Call(
            args={"index": 0, "value": "A"},
            allowed=1,
            landed=lambda _b, _a: False,
            ok_refusal_codes=frozenset({"INVALID_PARAM"}),
        ),
    )

    def dirty(d: _FakeDoc, *_a: Any, **_k: Any) -> dict[str, Any]:
        d.lines[0] = "DIRTY"
        return {"status": "error", "code": "INVALID_PARAM", "message": "no"}

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=dirty):
        failures = check_edits(None, _FakeDoc(["a", "b"]), app, [action], check_save=False)
    assert [f.check for f in failures] == ["refused"]


def test_check_edits_undo_redo_keeps_the_edit_name_on_a_broken_closing_undo() -> None:
    """After undo and redo, a broken closing Undo is named after the edit, not document_redo."""
    redo: list[list[str]] = []
    undos = {"n": 0}

    def fake_exec(d: _FakeDoc, _ctx: Any, name: str, args: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if name == "document_undo":
            redo.append(list(d.lines))
            d.um.undo()
        elif name == "document_redo":
            d.um.push("edit", d.lines)
            d.lines = redo.pop()
        else:
            d.um.push("edit", d.lines)
            d.lines[args["index"]] = args["value"]
        return {"status": "ok"}

    orig_undo = _FakeUndoManager.undo

    def undo_maybe_broken(self: _FakeUndoManager) -> None:
        undos["n"] += 1
        if undos["n"] == 2:
            # The history undo is the first; the closing Undo restores the wrong state.
            self._stack.pop()
            self._doc.lines = ["BROKEN", "b"]
            return
        orig_undo(self)

    def history(name: str, steps: int) -> Action[list[str], int]:
        return Action(
            name=name,
            tool=name,
            area="history",
            make=lambda _v, _r: Call(args={}, allowed=2, landed=lambda _b, _a: True, history_steps=steps),
        )

    app = replace(_make_fake_app(), undo_each_step=True)
    with (
        patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=fake_exec),
        patch.object(_FakeUndoManager, "undo", undo_maybe_broken),
    ):
        failures = check_edits(
            None,
            _FakeDoc(["a", "b"]),
            app,
            [_edit_line_action(0, "A"), history("document_undo", -1), history("document_redo", 1)],
            check_save=False,
        )
    undo_fails = [f for f in failures if f.check == "undo"]
    assert undo_fails
    assert undo_fails[-1].action == "set_0_A"
