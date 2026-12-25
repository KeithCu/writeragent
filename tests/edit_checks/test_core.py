# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the app-agnostic edit-check engine in :mod:`tests.edit_checks.core`."""

from __future__ import annotations

import copy
import random
from typing import Any
from unittest.mock import patch

from plugin.calc.address_utils import format_address
from tests.edit_checks import calc, calc_actions as ca, impress_actions as ia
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

    def save_diffs(history: list[list[str]], init_saved: list[str], final_saved: list[str]) -> list[str]:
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


def test_calc_and_impress_action_landed_and_dynamic_guards() -> None:
    """Tightened Calc/Impress landed checks reject silent data loss, wrong styles/borders, and stale fixture assumptions."""
    def rng() -> random.Random:
        return random.Random(7)
    v = calc.sample_calc_snapshot()

    # sort_filtered rejects wiped Region column.
    c_sf = ca.SORT_FILTERED.make(v, rng())
    assert c_sf is not None
    a_sf = copy.deepcopy(v)
    sc = a_sf["by_sheet"]["Sales"]["cells"]
    sc["G4"], sc["G6"] = sc["G6"], sc["G4"]
    sc["F4"] = dict(sc["F4"], shown="LOST", formula="LOST", data="LOST")
    assert not c_sf.landed(v, a_sf)

    # insert_html rich text requires bold+italic runs; table requires exact offset cells.
    c_rich = ca.INSERT_HTML_RICH.make(v, rng())
    assert c_rich is not None
    sh, addr = c_rich.args["cell"].split(".")
    tok = c_rich.args["html"].split("<b>")[1].split("<")[0]
    a_plain = copy.deepcopy(v)
    a_plain["by_sheet"][sh]["cells"][addr] = dict(v["by_sheet"]["Sales"]["cells"]["F5"], shown=f"{tok} and italic")
    assert not c_rich.landed(v, a_plain)

    c_tbl = ca.INSERT_HTML_TABLE.make(v, rng())
    assert c_tbl is not None
    a_shuf = copy.deepcopy(v)
    t_sh, t_orig = c_tbl.args["cell"].split(".")
    t_tag = c_tbl.args["html"].split("<td>")[1].split("<")[0]
    t_c, t_r = 9, 1
    for (dc, dr), val in {(0, 1): "20", (1, 1): "10", (0, 2): "H2", (1, 2): t_tag}.items():
        a_shuf["by_sheet"][t_sh]["cells"][format_address(t_c + dc, t_r + dr)] = dict(
            v["by_sheet"]["Sales"]["cells"]["F5"], shown=val, data=val, formula=val
        )
    assert not c_tbl.landed(v, a_shuf)
    assert t_orig == "J2"

    # CF checks formula1/formula2 and inline style_look; pivot_create checks source and orientations; pivot_refresh checks shrunk output.
    c_cf = ca.CF_ADD_VALUE.make(v, rng())
    assert c_cf is not None
    a_cf = copy.deepcopy(v)
    a_cf["by_sheet"]["Sales"]["conditional"].append(
        {"ranges": ["C2:C4"], "rules": [{"type": 0, "operator": 6, "formula1": "100", "formula2": "200", "style": "Good"}]}
    )
    assert not c_cf.landed(v, a_cf)

    c_cfi = ca.CF_ADD_INLINE.make(v, rng())
    assert c_cfi is not None
    a_cfi = copy.deepcopy(v)
    a_cfi["by_sheet"]["Sales"]["conditional"].append(
        {"ranges": ["G4:G6"], "rules": [{"type": 0, "operator": 2, "formula1": "15", "formula2": "0", "style": ""}]}
    )
    assert not c_cfi.landed(v, a_cfi)

    c_piv = ca.PIVOT_CREATE_PLAIN.make(v, rng())
    assert c_piv is not None
    a_piv = copy.deepcopy(v)
    a_piv["by_sheet"]["Summary"]["pivots"].append(
        {"name": "CostsPivot", "source": ("Sales", 0, 0, 0, 0), "output": ("Summary", 9, 9, 9, 9), "fields": [], "filter": []}
    )
    assert not c_piv.landed(v, a_piv)

    c_ref = ca.PIVOT_REFRESH.make(v, rng())
    assert c_ref is not None and not c_ref.landed(v, v)

    # write_over_2000_cells checks interior cells, not just corners.
    c_big = ca.WRITE_OVER_2000_CELLS.make(v, rng())
    assert c_big is not None
    a_big = copy.deepcopy(v)
    rows = c_big.args["values"]
    for r in range(105):
        for col in range(20):
            val = float(rows[r][col]) if (r, col) in ((0, 0), (104, 19)) else 0.0
            a_big["by_sheet"]["Costs"]["cells"][format_address(col, 10 + r)] = dict(
                v["by_sheet"]["Sales"]["cells"]["B2"], data=val, formula=str(int(val)), shown=str(int(val))
            )
    assert not c_big.landed(v, a_big)

    # Dynamic expectations: delete_row_refused returns None when no formula references Costs row 3;
    # delete_row_confirm checks shifted B4; set_autofit accepts already-fitted width; borders check color and all 4 cells.
    no_sum = copy.deepcopy(v)
    no_sum["by_sheet"].pop("Summary")
    no_sum["sheets"] = [s for s in no_sum["sheets"] if s["name"] != "Summary"]
    assert ca.DELETE_ROW_REFUSED.make(no_sum, rng()) is None

    with_b4 = copy.deepcopy(v)
    with_b4["by_sheet"]["Costs"]["cells"]["B4"] = dict(v["by_sheet"]["Costs"]["cells"]["B3"], data=60.0, formula="60", shown="60")
    c_del = ca.DELETE_ROW_CONFIRM.make(with_b4, rng())
    assert c_del is not None
    a_del = copy.deepcopy(with_b4)
    a_del["by_sheet"]["Costs"]["cells"]["B3"] = a_del["by_sheet"]["Costs"]["cells"].pop("B4")
    assert c_del.landed(with_b4, a_del)

    c_af = ca.SET_AUTOFIT.make(v, rng())
    assert c_af is not None and c_af.landed(v, v)

    c_bo = ca.SET_BORDERS_OUTLINE.make(v, rng())
    assert c_bo is not None
    a_bo = copy.deepcopy(v)
    wrong_k, zero = (49, 0x123456), (0, 0)
    a_bo["by_sheet"]["Costs"]["cells"]["A2"]["look"]["borders"] = (wrong_k, zero, wrong_k, zero)
    a_bo["by_sheet"]["Costs"]["cells"]["B3"]["look"]["borders"] = (zero, wrong_k, zero, wrong_k)
    assert not c_bo.landed(v, a_bo)

    # write_block_with_blanks catches lost look on occupied A3:B3.
    c_blk = ca.WRITE_BLOCK_WITH_BLANKS.make(v, rng())
    assert c_blk is not None
    a_blk = copy.deepcopy(v)
    a_blk["by_sheet"]["Costs"]["cells"]["A3"]["look"]["CharWeight"] = 150.0
    assert calc.calc_differences(v, a_blk, c_blk.allowed) != []

    # ppt_master_template_fill and ppt_master_native_enhance isolate plan paths across seeds.
    imp_snap: dict[str, Any] = {
        "slide_count": 1,
        "current_slide": 0,
        "masters": [{"name": "Default", "used_by": [0], "shapes": []}],
        "slides": [{"name": "S1", "layout": 0, "visible": True, "master": 0, "notes": "n", "comments": [], "shapes": [], "transition": {"Effect": "DISSOLVE"}, "header_footer": {}}],
    }
    p1 = ia.PPT_MASTER_TEMPLATE_FILL.make(imp_snap, random.Random(1))
    p2 = ia.PPT_MASTER_TEMPLATE_FILL.make(imp_snap, random.Random(2))
    assert p1 is not None and p2 is not None and p1.args["fill_plan_path"] != p2.args["fill_plan_path"]
    e1 = ia.PPT_MASTER_NATIVE_ENHANCE.make(imp_snap, random.Random(1))
    e2 = ia.PPT_MASTER_NATIVE_ENHANCE.make(imp_snap, random.Random(2))
    assert e1 is not None and e2 is not None and e1.args["project_path"] != e2.args["project_path"]
