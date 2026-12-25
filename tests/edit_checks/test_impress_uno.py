# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO edit-check tests for Impress, Draw, and Impress planted faults."""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import CheckName, Failure, check_edits, classify_known_failures
from tests.edit_checks.impress import (
    DRAW_ACTIONS,
    DRAW_APP,
    IMPRESS_ACTIONS,
    IMPRESS_APP,
    ImpressAllowed,
    ImpressSnap,
    slide_name_norm,
    build_basic_draw,
    build_basic_impress,
    impress_differences,
    impress_save_differences,
    impress_snapshot,
    release_held_shapes,
)
from tests.edit_checks.impress_faults import IMPRESS_PLANTED_FAULTS, run_with_impress_fault

_SEED = 7

# Known product or LibreOffice failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite (XPASS) until removed.
IMPRESS_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("slide_add_end", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_middle", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_duplicate", "undo"): "slide_duplicate leaves 7 undo steps instead of one compound step",
    ("slide_rename", "undo"): "slide_rename sets page.Name without recording an undo step",
    ("slide_move_later", "landed"): "slide_move leaves comments and header/footer behind on the old slot",
    ("slide_move_later", "neighbours"): "slide_move leaves comments and header/footer behind and resets table/image/chart geometry",
    ("slide_move_later", "undo"): "slide_move leaves 20 separate undo steps instead of one compound step",
    ("slide_move_earlier", "landed"): "slide_move drops slide Visible=False when moving a hidden slide",
    ("slide_move_earlier", "neighbours"): "slide_move drops Visible=False and resets table/image/chart geometry",
    ("slide_move_earlier", "undo"): "slide_move leaves 20 separate undo steps instead of one compound step",
    ("slide_set_layout", "undo"): "slide_set_layout assigns page.Layout without recording an undo step",
    ("placeholder_set_title", "undo"): "placeholder_set_text writes shape text without recording an undo step",
    ("placeholder_set_body", "undo"): "placeholder_set_text writes shape text without recording an undo step",
    ("slide_set_notes", "undo"): "slide_set_notes writes NotesShape text without recording an undo step",
    ("slide_set_transition", "undo"): "slide_set_transition sets transition properties without recording an undo step",
    ("slide_set_footer", "undo"): "slide_set_header_footer sets slide footer properties without recording an undo step",
    ("shape_create", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving the shape behind on undo",
    ("shape_move", "undo"): "shape_upsert edit position records no undo step",
    ("shape_fill", "undo"): "shape_upsert edit fill_color records no undo step",
    ("shape_fill", "save"): "shape_upsert fill_color change does not persist through .pptx export/reload",
    ("shape_text", "undo"): "shape_upsert edit text records no undo step",
    ("table_insert", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving a 1x1 TableShape behind on undo",
    ("table_set_cell", "undo"): "table_set_cell writes Draw table cell text without recording an undo step",
    ("table_insert_row", "undo"): "table_manage_structure row-insert undo rounds TableShape width by 1 unit (21000 -> 20999)",
    ("table_delete_col", "undo"): "table_manage_structure column-delete undo rounds TableShape width by 1 unit (21000 -> 20999)",
}

DRAW_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("slide_add_end", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_middle", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_duplicate", "undo"): "slide_duplicate leaves 7 undo steps instead of one compound step",
    ("slide_rename", "undo"): "slide_rename sets page.Name without recording an undo step",
    ("slide_move_later", "landed"): "slide_move leaves page comments behind on the old slot",
    ("slide_move_later", "neighbours"): "slide_move leaves page comments behind and resets table geometry",
    ("slide_move_later", "undo"): "slide_move leaves 20 separate undo steps instead of one compound step",
    ("slide_move_earlier", "landed"): "slide_move leaves page comments behind and resets table geometry",
    ("slide_move_earlier", "neighbours"): "slide_move leaves page comments behind on the old slot",
    ("slide_move_earlier", "undo"): "slide_move leaves 16 separate undo steps instead of one compound step",
    ("shape_create", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving the shape behind on undo",
    ("shape_move", "undo"): "shape_upsert edit position records no undo step",
    ("shape_fill", "undo"): "shape_upsert edit fill_color records no undo step",
    ("shape_text", "undo"): "shape_upsert edit text records no undo step",
    ("table_insert", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving a 1x1 TableShape behind on undo",
    ("table_set_cell", "undo"): "table_set_cell writes Draw table cell text without recording an undo step",
    ("table_insert_row", "undo"): "table_manage_structure row-insert undo rounds TableShape width by 1 unit (15000 -> 14999)",
    ("table_delete_col", "undo"): "table_manage_structure column-delete undo rounds TableShape width by 1 unit (15000 -> 14999)",
}


@dataclass(frozen=True)
class _ImpressBaseline:
    base_open: ImpressSnap
    base_saved: dict[str, ImpressSnap]
    failures_by_action: dict[str, list[Failure]]
    ran_names: list[str]
    all_failures: list[Failure]
    needs_rebuild: bool


_IMPRESS_CACHE: dict[int, tuple[ImpressSnap, dict[str, ImpressSnap], dict[str, list[Failure]]]] = {}


def _run_impress_baseline(ctx: Any, doc: Any) -> _ImpressBaseline:
    build_basic_impress(ctx, doc)
    base_open = impress_snapshot(doc, hold_proxies=False)
    base_saved = IMPRESS_APP.save_snapshots(ctx, doc)

    all_failures: list[Failure] = []
    ran_names: list[str] = []
    failures_by_action: dict[str, list[Failure]] = {}
    needs_rebuild = False

    for action in IMPRESS_ACTIONS:
        if needs_rebuild:
            build_basic_impress(ctx, doc)
        else:
            doc.getUndoManager().clear()
        assert action.make(base_open, random.Random(_SEED)) is not None, (
            f"{action.name}.make() returned None on the basic Impress document"
        )
        ran_names.append(action.name)
        act_failures = check_edits(ctx, doc, IMPRESS_APP, [action], seed=_SEED, initial_saved=base_saved)
        all_failures.extend(act_failures)
        failures_by_action[action.name] = act_failures
        needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)

    _IMPRESS_CACHE[id(ctx)] = (base_open, base_saved, failures_by_action)
    return _ImpressBaseline(
        base_open=base_open,
        base_saved=base_saved,
        failures_by_action=failures_by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


def _assert_basic_impress_snapshot(snap: ImpressSnap) -> None:
    assert snap["slide_count"] == 4
    assert snap["current_slide"] == 0
    assert len(snap["masters"]) == 1
    assert snap["masters"][0]["used_by"] == [0, 1, 2, 3]

    s0, s1, s2, s3 = snap["slides"]
    assert s0["name"] == "Overview"
    assert s0["transition"]["Effect"] == "DISSOLVE"
    assert s0["header_footer"]["FooterText"] == "Confidential Deck"
    assert s0["header_footer"]["IsPageNumberVisible"] is True
    assert s0["comments"] == [("Alice", "Verify Q3 numbers")]
    assert s0["notes"] == "Welcome notes for the opening slide."
    assert s0["shapes"][0]["placeholder"] == ("TitleTextShape", False)
    assert s0["shapes"][1]["placeholder"] == ("OutlinerShape", False)

    assert s1["name"] == "Metrics"
    assert s1["notes"] == "Discuss regional split."
    tbl = s1["shapes"][1]["table"]
    assert tbl["rows"] == 3 and tbl["cols"] == 3
    assert tbl["merged"] == [(2, 1, 1, 2)]

    assert s2["name"] == "Visuals"
    pic = s2["shapes"][0]["picture"]
    assert pic["pixel_size"] == (12, 8) and len(pic["hash"]) == 64
    chart = s2["shapes"][1]["chart"]
    assert chart["diagram_type"] == "com.sun.star.chart.BarDiagram"
    assert chart["titles"]["main"] == "Quarterly Sales"
    assert chart["data"] == ((10.0, 20.0), (15.0, 25.0))

    assert s3["name"] == "Diagram"
    assert s3["visible"] is False
    assert s3["shapes"][2]["connector"] == {"start": (0,), "end": (1,)}
    assert len(s3["shapes"][3]["children"]) == 2


@native_test(timeout=120)
def test_impress_actions_uno(ctx: Any) -> None:
    """All starter Impress edits pass every check (modulo IMPRESS_KNOWN_FAILURES) on the basic document."""
    with TestingFactory.native_doc(ctx, doc_type="impress") as doc:
        try:
            baseline = _run_impress_baseline(ctx, doc)
        finally:
            release_held_shapes(doc)

    _assert_basic_impress_snapshot(baseline.base_open)
    problems = classify_known_failures(baseline.ran_names, baseline.all_failures, IMPRESS_KNOWN_FAILURES)
    assert not problems, "Impress edit-check failures:\n" + "\n\n".join(problems)


@native_test(timeout=120)
def test_impress_planted_faults_uno(ctx: Any) -> None:
    """Each Impress planted fault is caught by its expected check, and its base action passes that check cleanly."""
    with TestingFactory.native_doc(ctx, doc_type="impress") as doc:
        try:
            cached = _IMPRESS_CACHE.get(id(ctx))
            if cached is None:
                baseline = _run_impress_baseline(ctx, doc)
                base_saved = baseline.base_saved
                failures_by_action = baseline.failures_by_action
                needs_rebuild = baseline.needs_rebuild
            else:
                _base_open, base_saved, failures_by_action = cached
                build_basic_impress(ctx, doc)
                needs_rebuild = False

            fault_problems: list[str] = []
            for fault in IMPRESS_PLANTED_FAULTS:
                base_fails = failures_by_action[fault.action.name]
                base_unexpected = classify_known_failures([fault.action.name], base_fails, IMPRESS_KNOWN_FAILURES)
                if base_unexpected:
                    fault_problems.append(f"{fault.name} base action had unexpected failures:\n" + "\n".join(base_unexpected))
                    continue
                base_checks = {f.check for f in base_fails}
                if base_checks & fault.caught_by:
                    fault_problems.append(
                        f"{fault.name} base action {fault.action.name} already failed {sorted(base_checks & fault.caught_by)} without fault"
                    )
                    continue

                if needs_rebuild:
                    build_basic_impress(ctx, doc)
                else:
                    doc.getUndoManager().clear()
                failures = run_with_impress_fault(
                    ctx,
                    doc,
                    IMPRESS_APP,
                    fault,
                    seed=_SEED,
                    initial_saved=base_saved,
                )
                needs_rebuild = any(f.check in ("undo", "refused") for f in failures)
                caught = {f.check for f in failures}
                if not (caught & fault.caught_by):
                    fault_problems.append(
                        f"{fault.name}: expected {sorted(fault.caught_by)}, got {sorted(caught)} ({failures!r})"
                    )
        finally:
            release_held_shapes(doc)

    assert not fault_problems, "Impress planted fault failures:\n" + "\n".join(fault_problems)


@native_test(timeout=120)
def test_draw_actions_uno(ctx: Any) -> None:
    """All Draw-supported edits pass every check (modulo DRAW_KNOWN_FAILURES) on a small Draw document."""
    with TestingFactory.native_doc(ctx, doc_type="draw") as doc:
        try:
            build_basic_draw(doc)
            base_open = impress_snapshot(doc, hold_proxies=False)
            base_saved = DRAW_APP.save_snapshots(ctx, doc)
            all_failures: list[Failure] = []
            ran_names: list[str] = []
            needs_rebuild = False

            for action in DRAW_ACTIONS:
                if needs_rebuild:
                    build_basic_draw(doc)
                else:
                    doc.getUndoManager().clear()
                assert action.make(base_open, random.Random(_SEED)) is not None, (
                    f"{action.name}.make() returned None on the basic Draw document"
                )
                ran_names.append(action.name)
                act_failures = check_edits(ctx, doc, DRAW_APP, [action], seed=_SEED, initial_saved=base_saved)
                all_failures.extend(act_failures)
                needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)
        finally:
            release_held_shapes(doc)

    problems = classify_known_failures(ran_names, all_failures, DRAW_KNOWN_FAILURES)
    assert not problems, "Draw edit-check failures:\n" + "\n\n".join(problems)


def _pure_shape(
    stype: str,
    name: str,
    *,
    pos: tuple[int, int] = (1000, 1000),
    size: tuple[int, int] = (4000, 2000),
    text: str | None = None,
    fill_color: int | None = 0x336699,
    placeholder: tuple[str, bool] | None = None,
    connector: dict[str, Any] | None = None,
    table: dict[str, Any] | None = None,
    children: list[dict[str, Any]] | None = None,
    page_index: int | None = 0,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": stype,
        "name": name,
        "pos": pos,
        "size": size,
        "rotation": 0,
        "fill": {"style": "SOLID", "transparency": 0, "color": fill_color} if fill_color is not None else None,
        "outline": {"style": "SOLID", "color": 0, "width": 50, "transparency": 0},
        "alt_text": ("", ""),
        "placeholder": placeholder,
    }
    if page_index is not None:
        out["page_index"] = page_index
    if text is not None:
        out["text"] = [{"text": text, "align": 0, "left_margin": 0, "numbering_level": None, "runs": [(text, ())]}]
    if connector is not None:
        out["connector"] = connector
    if table is not None:
        out["table"] = table
    if children is not None:
        out["children"] = children
    return out


def _pure_slide(
    name: str | None = None,
    *,
    layout: int | None = 20,
    master: int | None = 0,
    visible: bool | None = True,
    comments: list[tuple[str, str]] | None = None,
    notes: str | None = "",
    shapes: list[dict[str, Any]] | None = None,
    footer: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "size": (28000, 15750),
        "layout": layout,
        "master": master,
        "visible": visible,
        "background": None,
        "transition": {"Effect": "NONE", "Speed": "MEDIUM", "Duration": 1, "Change": 0, "TransitionDuration": 2.0},
        "header_footer": {
            "FooterText": footer,
            "IsFooterVisible": bool(footer),
            "DateTimeText": "",
            "IsDateTimeVisible": False,
            "IsDateTimeFixed": True,
            "DateTimeFormat": 4,
            "IsPageNumberVisible": False,
            "IsHeaderVisible": None,
        },
        "comments": list(comments or []),
        "notes": notes,
        "shapes": list(shapes or []),
    }


def _pure_snap(
    slides: list[dict[str, Any]],
    *,
    current_slide: int = 0,
    master_shapes: list[dict[str, Any]] | None = None,
) -> ImpressSnap:
    return {
        "slide_count": len(slides),
        "current_slide": current_slide,
        "masters": [{"name": "Default", "used_by": list(range(len(slides))), "shapes": list(master_shapes or [])}],
        "slides": slides,
    }


@native_test
def test_impress_allowances_save_jitter_and_action_guards_uno(ctx: Any) -> None:
    """Pure-data checks for positional slide names, allowances, save jitter, and missing-target actions."""
    del ctx
    assert slide_name_norm("", 0) is None
    assert slide_name_norm("page1", 0) is None
    assert slide_name_norm("page2", 1) is None
    assert slide_name_norm("page2", 0) == "page2"
    assert slide_name_norm("Overview", 0) == "Overview"

    # Slide move with comment: clean move passes; comment staying behind on slide 0 fails.
    s0 = _pure_slide("Overview", comments=[("Alice", "Check Q3")], notes="Intro")
    s1 = _pure_slide("Metrics", notes="Numbers")
    s2 = _pure_slide("Diagram", visible=False)
    before = _pure_snap([s0, s1, s2])
    clean_moved = _pure_snap([copy.deepcopy(s1), copy.deepcopy(s2), copy.deepcopy(s0)], current_slide=2)
    move_rule = ImpressAllowed(deck_op="move", slide_index=0, move_to=2, current_slide=True)
    assert impress_differences(before, clean_moved, move_rule) == []
    bad_moved = copy.deepcopy(clean_moved)
    bad_moved["slides"][0]["comments"] = bad_moved["slides"][2]["comments"]
    bad_moved["slides"][2]["comments"] = []
    assert any("comments" in d for d in impress_differences(before, bad_moved, move_rule))

    # Glued connectors follow a move, lose-glue fails, and shape delete reindexes connectors.
    box_a = _pure_shape("RectangleShape", "BoxA", pos=(2000, 3000), text="A", page_index=0)
    box_b = _pure_shape("RectangleShape", "BoxB", pos=(10000, 3000), text="B", page_index=1)
    conn = _pure_shape(
        "ConnectorShape",
        "LinkAB",
        pos=(6000, 4000),
        size=(4000, 0),
        fill_color=None,
        connector={"start": (0,), "end": (1,)},
        page_index=2,
    )
    tbl = _pure_shape(
        "TableShape",
        "T1",
        fill_color=None,
        table={"rows": 2, "cols": 2, "cells": [["H1", "H2"], ["1", "2"]], "merged": []},
        page_index=0,
    )
    deck = _pure_snap([_pure_slide("Diagram", shapes=[box_a, box_b, conn]), _pure_slide("Metrics", shapes=[tbl])])
    shape_move_rule = ImpressAllowed(
        slide_index=0,
        shape_op="edit",
        shape_index=0,
        shape_fields=frozenset({"pos"}),
        glued_connectors_follow=True,
    )
    moved_ok = copy.deepcopy(deck)
    moved_ok["slides"][0]["shapes"][0]["pos"] = (3000, 3500)
    moved_ok["slides"][0]["shapes"][2]["pos"] = (7000, 4200)
    moved_ok["slides"][0]["shapes"][2]["size"] = (3000, 200)
    assert impress_differences(deck, moved_ok, shape_move_rule) == []
    lost_glue = copy.deepcopy(moved_ok)
    lost_glue["slides"][0]["shapes"][2]["connector"]["end"] = None
    assert impress_differences(deck, lost_glue, shape_move_rule) != []

    del_rule = ImpressAllowed(slide_index=0, shape_op="remove", shape_index=0)
    deleted_ok = copy.deepcopy(deck)
    deleted_ok["slides"][0]["shapes"].pop(0)
    deleted_ok["slides"][0]["shapes"][1]["connector"] = {"start": None, "end": (0,)}
    assert impress_differences(deck, deleted_ok, del_rule) == []

    # Save jitter up to 3 units passes; larger drift or missing slide fails.
    open_0 = _pure_snap([
        _pure_slide("One", shapes=[_pure_shape("RectangleShape", "Box", pos=(2000, 3000), size=(5000, 3000), text="Hi")]),
        _pure_slide("Two", shapes=[_pure_shape("RectangleShape", "Keep", pos=(4000, 4000), size=(3000, 2000), text="Keep")]),
    ])
    open_1 = copy.deepcopy(open_0)
    open_1["slides"][0]["shapes"][0]["text"] = [{"text": "Updated", "align": 0, "left_margin": 0, "numbering_level": None, "runs": [("Updated", ())]}]
    final_saved = copy.deepcopy(open_1)
    final_saved["slides"][1]["shapes"][0]["pos"] = (4002, 3998)
    final_saved["slides"][1]["shapes"][0]["size"] = (2999, 2001)
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), final_saved) == []
    big_drift = copy.deepcopy(final_saved)
    big_drift["slides"][1]["shapes"][0]["pos"] = (4010, 4000)
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), big_drift) != []
    lost_slide = copy.deepcopy(final_saved)
    lost_slide["slides"].pop()
    assert any("slide_count" in d for d in impress_save_differences([open_0, open_1], copy.deepcopy(open_0), lost_slide))

    # Every action returns None when its target is missing.
    rng = random.Random(0)
    empty_deck = _pure_snap([])
    for action in IMPRESS_ACTIONS:
        assert action.make(empty_deck, rng) is None, f"{action.name} should return None on empty deck"
    one_draw = _pure_snap([_pure_slide(layout=None, notes=None)])
    for action in IMPRESS_ACTIONS:
        call = action.make(one_draw, rng)
        if action.name in ("slide_add_end", "slide_duplicate", "slide_rename", "page_comment_add", "shape_create", "table_insert"):
            assert call is not None, f"{action.name} should work on a single blank Draw page"
        else:
            assert call is None, f"{action.name} should return None on a single blank Draw page"
    assert set(DRAW_ACTIONS) < set(IMPRESS_ACTIONS)
