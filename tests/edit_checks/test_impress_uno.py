# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO edit-check tests for Impress, Draw, and Impress planted faults."""

from __future__ import annotations

import copy
import random
import sys
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import MagicMock, patch

from plugin.draw.layouts import layout_id
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, libreoffice_version
from tests.edit_checks import impress
from tests.edit_checks.core import CheckName, Failure, check_edits, classify_known_failures, run_with_fault
from tests.edit_checks.impress import (
    DRAW_APP,
    IMPRESS_ACTIONS,
    IMPRESS_APP,
    ImpressAllowed,
    ImpressSnap,
    PAGE_COMMENT_ADD,
    SHAPE_CREATE,
    SHAPE_FILL,
    SHAPE_TEXT,
    SLIDE_ADD_END,
    SLIDE_ADD_MIDDLE,
    SLIDE_DUPLICATE,
    SLIDE_SET_FOOTER,
    SLIDE_SET_TRANSITION,
    TABLE_DELETE_COL,
    build_basic_draw,
    build_basic_impress,
    guard_page_comment_mutations,
    impress_differences,
    impress_odp_save_snapshots,
    impress_save_differences,
    impress_snapshot,
    open_draw_doc,
    slide_name_norm,
)
from tests.edit_checks.impress_actions import (
    ALL_DRAW_ACTIONS,
    ALL_IMPRESS_ACTIONS,
    IMPRESS_EXTRA_ACTIONS,
    PPT_MASTER_TEMPLATE_FILL,
    SLIDE_ADD_LAYOUT_ACTIONS,
    SLIDE_ADD_START,
)
from tests.edit_checks.impress_faults import IMPRESS_PLANTED_FAULTS

_SEED = 7

# Precondition tool calls for Impress actions whose target needs a second master or prior design.
_IMPRESS_SETUP_BEFORE: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {
    "slide_set_master": (("design_apply", {"design": "beehive"}),),
    "design_apply_twice": (("design_apply", {"design": "beehive"}),),
}

# Skip per-layout .odp save/reopen for repetitive layout/transition variants beyond the
# representative slide_add and transition actions so the full Impress suite stays under two minutes.
_IMPRESS_SKIP_SAVE_ACTIONS = frozenset({
    *(a.name for a in SLIDE_ADD_LAYOUT_ACTIONS if a.name != "slide_add_layout_blank"),
    "slide_set_transition_speed",
    "slide_set_transition_duration",
})

# Every Impress action runs .odp save/reopen; this representative set also runs .pptx to cover
# each content kind (added slide, placeholder text, notes, footer, comment, shape move/fill/text,
# table cell and structure) while keeping native runtime within budget.
_IMPRESS_PPTX_ACTIONS = frozenset({
    "slide_add_end",
    "placeholder_set_title",
    "slide_set_notes",
    "slide_set_footer",
    "page_comment_add",
    "shape_move",
    "shape_fill",
    "shape_text",
    "table_set_cell",
    "table_insert_row",
})

# Draw runs .odg save/reopen on one representative action per area; the other Draw shape/table
# variants still verify landed, neighbours, and undo without duplicating Impress save rounds.
_DRAW_SAVE_ACTIONS = frozenset({
    "slide_add_end",
    "slide_rename",
    "slide_delete",
    "slide_move_later",
    "page_comment_add",
    "shape_create",
    "shape_fill",
    "table_set_cell",
    "table_insert_row",
})

_IMPRESS_ODP_APP = replace(IMPRESS_APP, save_snapshots=impress_odp_save_snapshots)

# Known product or LibreOffice failures keyed by (action, check) -> one-line reason.
# Any listed entry that starts passing fails the suite (XPASS) until removed.
IMPRESS_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("slide_add_end", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_middle", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_start", "undo"): "slide_add page=0 leaves 8 separate undo steps instead of one compound step",
    **{
        (a.name, "undo"): "slide_add uses insertNewByIndex without recording an undo step"
        for a in SLIDE_ADD_LAYOUT_ACTIONS
    },
    ("slide_duplicate", "undo"): "slide_duplicate leaves 7 undo steps instead of one compound step",
    ("slide_rename", "undo"): "slide_rename sets page.Name without recording an undo step",
    ("slide_set_layout", "undo"): "slide_set_layout assigns page.Layout without recording an undo step",
    ("slide_set_layout_fewer", "undo"): "slide_set_layout assigns page.Layout without recording an undo step",
    ("slide_set_master", "undo"): "slide_set_master assigns page.MasterPage without recording an undo step",
    ("design_apply", "undo"): "design_apply imports and assigns master without recording an undo step",
    ("design_apply", "save"): "design_apply updates master placeholder geometry that only takes effect after .odp reload",
    ("design_apply_twice", "undo"): "design_apply reapply undo restores the removed master beside the new one",
    ("placeholder_set_title", "undo"): "placeholder_set_text writes shape text without recording an undo step",
    ("placeholder_set_body", "undo"): "placeholder_set_text writes shape text without recording an undo step",
    ("placeholder_set_by_index", "undo"): "placeholder_set_text writes shape text without recording an undo step",
    ("slide_set_notes", "undo"): "slide_set_notes writes NotesShape text without recording an undo step",
    ("slide_set_notes_append", "undo"): "slide_set_notes writes NotesShape text without recording an undo step",
    ("slide_set_transition", "undo"): "slide_set_transition sets transition properties without recording an undo step",
    ("slide_set_transition_speed", "undo"): "slide_set_transition sets transition properties without recording an undo step",
    ("slide_set_transition_duration", "undo"): "slide_set_transition sets transition properties without recording an undo step",
    ("slide_set_transition_auto", "undo"): "slide_set_transition sets transition properties without recording an undo step",
    ("slide_set_footer", "undo"): "slide_set_header_footer sets slide footer properties without recording an undo step",
    ("slide_hide_footer", "undo"): "slide_set_header_footer sets slide footer properties without recording an undo step",
    ("slide_set_date_time", "undo"): "slide_set_header_footer sets slide date/time properties without recording an undo step",
    ("slide_set_master_hf", "undo"): "slide_set_header_footer on master updates placeholder visibility without recording an undo step",
    ("ppt_master_template_fill", "landed"): "apply_ppt_master_template_fill inserts a blank layout-20 slide so title replacement is skipped",
    ("ppt_master_template_fill", "undo"): "apply_ppt_master_template_fill leaves 7 undo steps instead of one compound step",
    ("ppt_master_template_fill", "save"): "apply_ppt_master_template_fill creates layout 20 open while .odp reloads layout 0",
    ("ppt_master_native_enhance", "undo"): "apply_ppt_master_native_enhance writes NotesShape text without recording an undo step",
    ("shape_create", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving the shape behind on undo",
    ("shape_move", "undo"): "shape_upsert edit position records no undo step",
    ("shape_fill", "undo"): "shape_upsert edit fill_color records no undo step",
    ("shape_text", "undo"): "shape_upsert edit text records no undo step",
    ("table_insert", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving a 1x1 TableShape behind on undo",
    ("table_set_cell", "undo"): "table_set_cell writes Draw table cell text without recording an undo step",
    ("table_insert_row", "undo"): "table_manage_structure row-insert undo rounds TableShape width by 1 unit (21000 -> 20999)",
    ("table_insert_row", "save"): "after row insert the open TableShape keeps its old height while saved files reload taller",
    ("table_delete_col", "undo"): "table_manage_structure column-delete undo rounds TableShape width by 1 unit (21000 -> 20999)",
    ("table_delete_col", "save"): "after column delete the open TableShape keeps its old width while saved .odp reloads narrower",
}


def impress_known_failures_for_version(lo_ver: tuple[int, ...]) -> dict[tuple[str, CheckName], str]:
    """Return IMPRESS_KNOWN_FAILURES adjusted for LibreOffice version differences."""
    known = dict(IMPRESS_KNOWN_FAILURES)
    if lo_ver >= (26, 8):
        # sd/source/core/drawdoc4.cxx:SdDrawDocument::CreateLayoutTemplates (LO 26.8, commit 6b3ba34d3ae7)
        # puts a theme FillComplexColor on the default drawing style; oox/source/export/drawingml.cxx:
        # DrawingML::WriteSolidFill exports that theme colour instead of the updated FillColor.
        known[("shape_fill", "save")] = (
            "setting FillColor keeps the default theme colour in FillComplexColor, and .pptx export writes that"
        )
    else:
        # svx/source/svdraw/svdmodel.cxx:SdrModel::InsertPage (called by SdrModel::MovePage and
        # slide-delete undo) calls svx/source/svdraw/svdpage.cxx:SdrPage::MakePageObjectsNamesUnique,
        # which calls svx/source/svdraw/svdobj.cxx:SdrObject::MakeNameUnique. Before LO 26.8
        # (commit 9cab0b1bc03e), the first object's call inserts every object name across all pages
        # (including the moved/restored slide) into the shared name set, so shapes after the first
        # collide with themselves and get renamed ("BoxB 1").
        known[("slide_delete", "undo")] = (
            "SdrObject::MakeNameUnique on slide-delete undo renames shapes after the first on LO < 26.8"
        )
        known[("slide_move_earlier", "landed")] = (
            "SdrObject::MakeNameUnique on SdrModel::MovePage renames shapes after the first on LO < 26.8"
        )
        known[("slide_move_earlier", "neighbours")] = (
            "SdrObject::MakeNameUnique on SdrModel::MovePage renames shapes after the first on LO < 26.8"
        )
        known[("slide_move_earlier", "undo")] = (
            "SdrObject::MakeNameUnique on SdrModel::MovePage leaves shapes renamed after undo on LO < 26.8"
        )
    return known

DRAW_KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("slide_add_end", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_middle", "undo"): "slide_add uses insertNewByIndex without recording an undo step",
    ("slide_add_start", "neighbours"): "slide_add page=0 drops page 0 comments and collapses page 0 shape geometry",
    ("slide_add_start", "undo"): "slide_add page=0 leaves multiple undo steps instead of one compound step",
    ("slide_duplicate", "undo"): "slide_duplicate leaves 7 undo steps instead of one compound step",
    ("slide_rename", "undo"): "slide_rename sets page.Name without recording an undo step",
    ("slide_move_later", "landed"): "slide_move leaves page comments behind on the old slot",
    ("slide_move_later", "neighbours"): "slide_move leaves page comments behind and resets table geometry",
    ("slide_move_later", "undo"): "slide_move leaves 20 separate undo steps instead of one compound step",
    ("slide_move_later", "save"): "slide_move collapses table geometry to (100, 100) open while saved .odg reloads another size",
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
    ("table_insert_row", "save"): "after row insert the open TableShape keeps its old height while saved .odg reloads taller",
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


def _run_impress_actions(
    ctx: Any,
    doc: Any,
    actions: tuple[Any, ...],
    *,
    cached_base: tuple[ImpressSnap, dict[str, ImpressSnap]] | None = None,
    update_cache: bool = True,
) -> _ImpressBaseline:
    build_basic_impress(ctx, doc)
    if cached_base is None:
        base_open = impress_snapshot(doc)
        base_saved = IMPRESS_APP.save_snapshots(ctx, doc)
    else:
        base_open, base_saved = cached_base
    odp_saved = {".odp": base_saved[".odp"]}

    all_failures: list[Failure] = []
    ran_names: list[str] = []
    failures_by_action: dict[str, list[Failure]] = {}
    needs_rebuild = False

    design_saved_cache: tuple[ImpressSnap, dict[str, ImpressSnap]] | None = None

    for action in actions:
        if needs_rebuild:
            build_basic_impress(ctx, doc)
        else:
            doc.getCurrentController().setCurrentPage(doc.getDrawPages().getByIndex(0))
            doc.getUndoManager().clear()
        setup_calls = _IMPRESS_SETUP_BEFORE.get(action.name, ())
        if setup_calls:
            for tool_name, tool_args in setup_calls:
                res = TestingFactory.execute_tool(doc, ctx, tool_name, tool_args, doc_type="impress")
                assert res.get("status") == "ok", f"setup {tool_name} for {action.name} failed: {res}"
            doc.getUndoManager().clear()
            if design_saved_cache is None:
                snap_for_make = impress_snapshot(doc)
                design_saved_cache = (snap_for_make, _IMPRESS_ODP_APP.save_snapshots(ctx, doc))
            else:
                snap_for_make = design_saved_cache[0]
            init_saved = design_saved_cache[1]
        else:
            snap_for_make = base_open
            init_saved = base_saved if action.name in _IMPRESS_PPTX_ACTIONS else odp_saved
        call = action.make(snap_for_make, random.Random(_SEED))
        assert call is not None, f"{action.name}.make() returned None on the basic Impress document"
        ran_names.append(action.name)
        check_save = action.name not in _IMPRESS_SKIP_SAVE_ACTIONS
        active_app = IMPRESS_APP if action.name in _IMPRESS_PPTX_ACTIONS else _IMPRESS_ODP_APP
        act_failures = check_edits(
            ctx,
            doc,
            active_app,
            [action],
            seed=_SEED,
            initial_snapshot=snap_for_make,
            initial_saved=init_saved,
            check_save=check_save,
        )
        all_failures.extend(act_failures)
        failures_by_action[action.name] = act_failures
        # Fast reset for clean slide_add actions that only lacked an undo step: remove the one added slide.
        if (
            not setup_calls
            and action.tool == "slide_add"
            and act_failures
            and all(f.check == "undo" for f in act_failures)
            and call.allowed.slide_index is not None
            and int(doc.getDrawPages().getCount()) == len(base_open["slides"]) + 1
        ):
            pages = doc.getDrawPages()
            pages.remove(pages.getByIndex(call.allowed.slide_index))
            doc.getCurrentController().setCurrentPage(pages.getByIndex(0))
            doc.getUndoManager().clear()
            needs_rebuild = False
        else:
            needs_rebuild = bool(setup_calls) or any(f.check in ("undo", "refused") for f in act_failures)

    if update_cache:
        _IMPRESS_CACHE[id(ctx)] = (base_open, base_saved, failures_by_action)
    return _ImpressBaseline(
        base_open=base_open,
        base_saved=base_saved,
        failures_by_action=failures_by_action,
        ran_names=ran_names,
        all_failures=all_failures,
        needs_rebuild=needs_rebuild,
    )


def _run_impress_baseline(ctx: Any, doc: Any) -> _ImpressBaseline:
    return _run_impress_actions(ctx, doc, IMPRESS_ACTIONS)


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
    with guard_page_comment_mutations(ctx), open_draw_doc(ctx, "impress") as doc:
        baseline = _run_impress_baseline(ctx, doc)

    _assert_basic_impress_snapshot(baseline.base_open)
    known = impress_known_failures_for_version(libreoffice_version(ctx))
    problems = classify_known_failures(baseline.ran_names, baseline.all_failures, known)
    assert not problems, "Impress edit-check failures:\n" + "\n\n".join(problems)


@native_test(timeout=120)
def test_impress_extra_actions_uno(ctx: Any) -> None:
    """All additional Impress edits pass every check (modulo IMPRESS_KNOWN_FAILURES) on the basic document."""
    cached = _IMPRESS_CACHE.get(id(ctx))
    cached_base = None if cached is None else (cached[0], cached[1])
    with guard_page_comment_mutations(ctx), open_draw_doc(ctx, "impress") as doc:
        baseline = _run_impress_actions(
            ctx, doc, IMPRESS_EXTRA_ACTIONS, cached_base=cached_base, update_cache=False
        )

    known = impress_known_failures_for_version(libreoffice_version(ctx))
    problems = classify_known_failures(baseline.ran_names, baseline.all_failures, known)
    assert not problems, "Impress extra edit-check failures:\n" + "\n\n".join(problems)


@native_test(timeout=120)
def test_impress_planted_faults_uno(ctx: Any) -> None:
    """Each Impress planted fault is caught by its expected check, and its base action passes that check cleanly."""
    with guard_page_comment_mutations(ctx), open_draw_doc(ctx, "impress") as doc:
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

        known = impress_known_failures_for_version(libreoffice_version(ctx))
        fault_problems: list[str] = []
        for fault in IMPRESS_PLANTED_FAULTS:
            base_fails = failures_by_action[fault.action.name]
            base_unexpected = classify_known_failures([fault.action.name], base_fails, known)
            if base_unexpected:
                fault_problems.append(
                    f"{fault.name} base action had unexpected failures:\n" + "\n".join(base_unexpected)
                )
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
            failures = run_with_fault(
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

    assert not fault_problems, "Impress planted fault failures:\n" + "\n".join(fault_problems)


@native_test(timeout=120)
def test_draw_actions_uno(ctx: Any) -> None:
    """All Draw-supported edits pass every check (modulo DRAW_KNOWN_FAILURES) on a small Draw document."""
    with guard_page_comment_mutations(ctx), open_draw_doc(ctx, "draw") as doc:
        build_basic_draw(ctx, doc)
        base_open = impress_snapshot(doc)
        base_saved = DRAW_APP.save_snapshots(ctx, doc)
        all_failures: list[Failure] = []
        ran_names: list[str] = []
        needs_rebuild = False

        for action in ALL_DRAW_ACTIONS:
            if needs_rebuild:
                build_basic_draw(ctx, doc)
            else:
                doc.getUndoManager().clear()
            assert action.make(base_open, random.Random(_SEED)) is not None, (
                f"{action.name}.make() returned None on the basic Draw document"
            )
            ran_names.append(action.name)
            act_failures = check_edits(
                ctx,
                doc,
                DRAW_APP,
                [action],
                seed=_SEED,
                initial_saved=base_saved,
                check_save=action.name in _DRAW_SAVE_ACTIONS,
            )
            all_failures.extend(act_failures)
            needs_rebuild = any(f.check in ("undo", "refused") for f in act_failures)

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
    run_look: tuple[tuple[str, Any], ...] = (("CharWeight", 150.0), ("CharColor", 0xFF0000)),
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
        out["text"] = [{"text": text, "align": 0, "left_margin": 0, "numbering_level": None, "runs": [(text, run_look)]}]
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
    """Pure-data checks for positional slide names, allowances, save rules (S1-S6), landed (L1-L4, C1-C5), and connectors (P1-P2)."""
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

    # Glued connectors follow a move, lose-glue fails, and shape delete / layout change reindex connectors (P1, P2).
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
    deck = _pure_snap([_pure_slide("Diagram", shapes=[box_a, box_b, conn])])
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

    # P1: layout change dropping a placeholder shifts glued connector indices without false alarm.
    ph1 = _pure_shape("TitleTextShape", "", placeholder=("TitleTextShape", False), text="T", page_index=0)
    ph2 = _pure_shape("OutlinerShape", "", placeholder=("OutlinerShape", True), text="", page_index=1)
    r2 = _pure_shape("RectangleShape", "R1", page_index=2)
    r3 = _pure_shape("RectangleShape", "R2", page_index=3)
    c4 = _pure_shape("ConnectorShape", "C", fill_color=None, connector={"start": (2,), "end": (3,)}, page_index=4)
    p1_before = _pure_snap([_pure_slide("S", layout=1, shapes=[ph1, ph2, r2, r3, c4])])
    c4_shifted = copy.deepcopy(c4)
    c4_shifted["connector"] = {"start": (1,), "end": (2,)}
    p1_after = _pure_snap([_pure_slide("S", layout=19, shapes=[copy.deepcopy(ph1), copy.deepcopy(r2), copy.deepcopy(r3), c4_shifted])])
    assert impress_differences(
        p1_before,
        p1_after,
        ImpressAllowed(slide_index=0, slide_fields=frozenset({"layout"}), shape_op="placeholders"),
    ) == []

    # P2: shape delete reindexes connectors nested inside a group.
    grp_conn = _pure_shape("ConnectorShape", "InnerC", fill_color=None, connector={"start": (1,), "end": (2,)}, page_index=None)
    grp_with_conn = _pure_shape("GroupShape", "G", fill_color=None, children=[grp_conn], page_index=3)
    p2_before = _pure_snap([_pure_slide("S", shapes=[box_a, box_b, _pure_shape("RectangleShape", "BoxC", page_index=2), grp_with_conn])])
    p2_after = copy.deepcopy(p2_before)
    p2_after["slides"][0]["shapes"].pop(0)
    p2_after["slides"][0]["shapes"][2]["children"][0]["connector"] = {"start": (0,), "end": (1,)}
    assert impress_differences(p2_before, p2_after, ImpressAllowed(slide_index=0, shape_op="remove", shape_index=0)) == []

    # Save rules: jitter tolerance plus S1-S6.
    def two() -> ImpressSnap:
        return _pure_snap([
            _pure_slide(
                "One",
                shapes=[
                    _pure_shape("RectangleShape", "Box", pos=(2000, 3000), size=(5000, 3000), text="Hi", page_index=0),
                    _pure_shape("RectangleShape", "Sib", pos=(9000, 3000), size=(3000, 2000), text="Sib", page_index=1),
                ],
            ),
            _pure_slide("Two", shapes=[_pure_shape("RectangleShape", "Keep", pos=(4000, 4000), size=(3000, 2000), text="Keep")]),
        ])

    b = two()
    open_1 = copy.deepcopy(b)
    open_1["slides"][0]["shapes"][0]["text"][0].update(text="Updated", runs=[("Updated", (("CharWeight", 150.0), ("CharColor", 0xFF0000)))])
    final_ok = copy.deepcopy(open_1)
    final_ok["slides"][1]["shapes"][0]["pos"] = (4002, 3998)
    final_ok["slides"][1]["shapes"][0]["size"] = (2999, 2001)
    assert impress_save_differences([b, open_1], two(), final_ok) == []
    big_drift = copy.deepcopy(final_ok)
    big_drift["slides"][1]["shapes"][0]["pos"] = (4010, 4000)
    assert impress_save_differences([b, open_1], two(), big_drift) != []

    # S1: slide_rename lost on .odp save.
    a1 = copy.deepcopy(b)
    a1["slides"][0]["name"] = "Renamed"
    assert impress_save_differences([b, a1], two(), two()) != []
    # S2: name/layout/background/size drift on edited slide.
    a2 = copy.deepcopy(b)
    a2["slides"][0]["notes"] = "N"
    f2 = copy.deepcopy(a2)
    f2["slides"][0].update(name="Wrong", layout=99, background={"style": "SOLID", "color": 1}, size=(1, 1))
    assert impress_save_differences([b, a2], two(), f2) != []
    # S3: sibling shape wrecked on save.
    f3 = copy.deepcopy(open_1)
    f3["slides"][0]["shapes"][1].update(pos=(9, 9), fill=None, name="?", text=[])
    assert impress_save_differences([b, open_1], two(), f3) != []
    # S4: shape_move saved elsewhere.
    a4 = copy.deepcopy(b)
    a4["slides"][0]["shapes"][0]["pos"] = (5000, 5000)
    f4 = copy.deepcopy(b)
    f4["slides"][0]["shapes"][0]["pos"] = (20000, 1)
    assert impress_save_differences([b, a4], two(), f4) != []
    # S5: masters lost on save.
    f5 = copy.deepcopy(a2)
    f5["masters"] = []
    f5["slides"][1]["master"] = None
    assert impress_save_differences([b, a2], two(), f5) != []
    # S6: +2 slides added returns an explicit unsupported diff instead of [].
    a6 = copy.deepcopy(b)
    a6["slides"] += [_pure_slide("X"), _pure_slide("Y")]
    f6 = copy.deepcopy(a6)
    f6["slides"][0]["shapes"] = []
    f6["slides"][1]["notes"] = "junk"
    assert impress_save_differences([b, a6], two(), f6) != []
    # Added shape or added slide losing a key on save must be reported (not skipped as stripped).
    a_tbl = copy.deepcopy(b)
    a_tbl["slides"][0]["shapes"].append(
        _pure_shape(
            "TableShape",
            "T",
            fill_color=None,
            table={"rows": 1, "cols": 1, "cells": [["A"]], "merged": []},
            page_index=2,
        )
    )
    f_tbl = copy.deepcopy(a_tbl)
    del f_tbl["slides"][0]["shapes"][2]["table"]
    assert impress_save_differences([b, a_tbl], two(), f_tbl) != []
    a_add_slide = copy.deepcopy(b)
    a_add_slide["slides"].append(_pure_slide("Added", notes="Keep me"))
    f_add_slide = copy.deepcopy(a_add_slide)
    del f_add_slide["slides"][2]["notes"]
    assert impress_save_differences([b, a_add_slide], two(), f_add_slide) != []
    # A slide missing from both saved files is reported, so an edit on it cannot pass unseen.
    kept = _pure_snap([_pure_slide("One")])
    b7 = _pure_snap([_pure_slide("One"), _pure_slide("Two", notes="old")])
    a7 = _pure_snap([_pure_slide("One"), _pure_slide("Two", notes="new")])
    assert impress_save_differences([b7, a7], kept, kept) != []
    # An added .pptx slide keeps its size, layout, background and transition; export rounding and footer flags may differ.
    def pptx(snap: ImpressSnap) -> ImpressSnap:
        out = copy.deepcopy(snap)
        out["masters"] = []
        for slide in out["slides"]:
            del slide["name"], slide["master"]
        return out

    b8 = _pure_snap([_pure_slide("One")])
    a8 = _pure_snap([_pure_slide("One"), _pure_slide("Added", layout=1)])
    f8 = pptx(a8)
    f8["slides"][1]["size"] = (28002, 15752)
    f8["slides"][1]["header_footer"]["IsFooterVisible"] = True
    assert impress_save_differences([b8, a8], pptx(b8), f8) == []
    for key, bad in (
        ("size", (1, 1)),
        ("layout", 99),
        ("background", {"style": "SOLID", "color": 1}),
        ("transition", {"Effect": "DISSOLVE"}),
    ):
        wrong = copy.deepcopy(f8)
        wrong["slides"][1][key] = bad
        assert impress_save_differences([b8, a8], pptx(b8), wrong) != [], key

    # Tightened landed checks (L1-L4, C1-C5).
    rng = random.Random(0)
    tbl_snap = _pure_snap([
        _pure_slide(
            "One",
            comments=[("Alice", "Existing")],
            shapes=[
                _pure_shape("RectangleShape", "Box", pos=(2000, 3000), text="Start", page_index=0),
                _pure_shape(
                    "TableShape",
                    "T1",
                    fill_color=None,
                    table={"rows": 2, "cols": 3, "cells": [["A", "B", "C"], ["1", "2", "3"]], "merged": []},
                    page_index=1,
                ),
            ],
        )
    ])

    # L1: delete wrong table column / wipe sibling cell.
    c_del = TABLE_DELETE_COL.make(tbl_snap, rng)
    assert c_del is not None
    af_l1 = copy.deepcopy(tbl_snap)
    af_l1["slides"][0]["shapes"][1]["table"].update(cols=2, cells=[["A", "C"], ["", "3"]])
    assert not c_del.landed(tbl_snap, af_l1)

    # L2: comment add overwrites existing comment.
    c_comm = PAGE_COMMENT_ADD.make(tbl_snap, rng)
    assert c_comm is not None
    af_l2 = copy.deepcopy(tbl_snap)
    af_l2["slides"][0]["comments"] = [("Alice", "Mutated"), ("Bob", c_comm.args["text"])]
    assert not c_comm.landed(tbl_snap, af_l2)

    # L3: footer edit flips slide number visibility.
    c_ftr = SLIDE_SET_FOOTER.make(tbl_snap, rng)
    assert c_ftr is not None
    af_l3 = copy.deepcopy(tbl_snap)
    af_l3["slides"][0]["header_footer"].update(FooterText=c_ftr.args["footer"], IsFooterVisible=True, IsPageNumberVisible=True)
    assert not c_ftr.landed(tbl_snap, af_l3)

    # L4: duplicate drops source notes/comments.
    c_dup = SLIDE_DUPLICATE.make(tbl_snap, rng)
    assert c_dup is not None
    af_l4 = copy.deepcopy(tbl_snap)
    bad_copy = copy.deepcopy(tbl_snap["slides"][0])
    bad_copy["comments"] = []
    af_l4["slides"].insert(1, bad_copy)
    assert not c_dup.landed(tbl_snap, af_l4)

    # C1: shape_create rectangle produces EllipseShape.
    c_cre = SHAPE_CREATE.make(tbl_snap, rng)
    assert c_cre is not None
    af_c1 = copy.deepcopy(tbl_snap)
    af_c1["slides"][0]["shapes"].append(_pure_shape("EllipseShape", "", pos=(1500, 1500), size=(4000, 2500), page_index=2))
    assert not c_cre.landed(tbl_snap, af_c1)

    # C2: transition flips auto-advance / speed.
    c_tr = SLIDE_SET_TRANSITION.make(tbl_snap, rng)
    assert c_tr is not None
    af_c2 = copy.deepcopy(tbl_snap)
    af_c2["slides"][0]["transition"].update(Effect=c_tr.args["effect"].upper(), Change=1, Duration=99, Speed="SLOW")
    assert not c_tr.landed(tbl_snap, af_c2)

    # C3: fill edit also changes transparency.
    c_fl = SHAPE_FILL.make(tbl_snap, rng)
    assert c_fl is not None
    af_c3 = copy.deepcopy(tbl_snap)
    af_c3["slides"][0]["shapes"][0]["fill"] = {"style": "SOLID", "transparency": 80, "color": 0xCC3300}
    assert not c_fl.landed(tbl_snap, af_c3)

    # C4: shape text edit drops bold/colour/alignment.
    c_tx = SHAPE_TEXT.make(tbl_snap, rng)
    assert c_tx is not None
    af_c4 = copy.deepcopy(tbl_snap)
    af_c4["slides"][0]["shapes"][0]["text"] = [
        {"text": c_tx.args["text"], "align": 3, "left_margin": 900, "numbering_level": None, "runs": [(c_tx.args["text"], (("CharWeight", 100.0), ("CharColor", 0)))]}
    ]
    assert not c_tx.landed(tbl_snap, af_c4)

    # C5: added slide is hidden, has wrong master, and non-placeholder junk.
    c_add = SLIDE_ADD_END.make(tbl_snap, rng)
    assert c_add is not None
    af_c5 = copy.deepcopy(tbl_snap)
    af_c5["slides"].append(
        _pure_slide(None, layout=layout_id("text"), master=5, visible=False, shapes=[_pure_shape("RectangleShape", "junk", text="junk")])
    )
    assert not c_add.landed(tbl_snap, af_c5)

    # A slide added in the middle takes the master of the slide before it.
    two_masters = _pure_snap([_pure_slide("One", master=0), _pure_slide("Two", master=1)])
    c_mid = SLIDE_ADD_MIDDLE.make(two_masters, rng)
    assert c_mid is not None
    empty_title = _pure_shape("TitleTextShape", "", placeholder=("TitleTextShape", True))
    for master, ok in ((0, True), (1, False)):
        af_mid = copy.deepcopy(two_masters)
        af_mid["slides"].insert(1, _pure_slide(layout=layout_id("title_only"), master=master, shapes=[empty_title]))
        assert c_mid.landed(two_masters, af_mid) is ok

    # An added "text" slide needs both its empty title and content placeholders.
    one = _pure_snap([_pure_slide("One")])
    c_end = SLIDE_ADD_END.make(one, rng)
    assert c_end is not None
    title, body = (_pure_shape(role, "", placeholder=(role, True)) for role in ("TitleTextShape", "OutlinerShape"))
    for shapes, ok in (([title, body], True), ([title], False), ([], False)):
        af_end = copy.deepcopy(one)
        af_end["slides"].append(_pure_slide(layout=layout_id("text"), shapes=shapes))
        assert c_end.landed(one, af_end) is ok

    # Every action returns None when its target is missing.
    empty_deck = _pure_snap([])
    for action in ALL_IMPRESS_ACTIONS:
        assert action.make(empty_deck, rng) is None, f"{action.name} should return None on empty deck"
    one_draw = _pure_snap([_pure_slide(layout=None, notes=None)])
    for action in ALL_IMPRESS_ACTIONS:
        call = action.make(one_draw, rng)
        if action.name in (
            "slide_add_end",
            "slide_add_start",
            "slide_duplicate",
            "slide_rename",
            "page_comment_add",
            "shape_create",
            "table_insert",
        ):
            assert call is not None, f"{action.name} should work on a single blank Draw page"
        else:
            assert call is None, f"{action.name} should return None on a single blank Draw page"

    # Version-dependent known failures match LibreOffice 26.2 vs 26.8 behaviour.
    kf_262 = impress_known_failures_for_version((26, 2))
    kf_268 = impress_known_failures_for_version((26, 8))
    for key in (
        ("slide_delete", "undo"),
        ("slide_move_earlier", "landed"),
        ("slide_move_earlier", "neighbours"),
        ("slide_move_earlier", "undo"),
    ):
        assert key in kf_262 and key not in kf_268
    assert ("shape_fill", "save") in kf_268 and ("shape_fill", "save") not in kf_262

    # Master allowances: assign, design, and edit_hf permit only their intended fields, and page=0 inherits slide 0's master.
    m_snap = _pure_snap([_pure_slide("One", master=0, shapes=[_pure_shape("RectangleShape", "B", text="Keep")]), _pure_slide("Two", master=1)])
    m_snap["masters"] = [
        {"name": "Default", "used_by": [0], "shapes": [{"type": "FooterShape", "name": "", "visible": True}]},
        {"name": "Beehive", "used_by": [1], "shapes": []},
    ]
    assigned = copy.deepcopy(m_snap)
    assigned["slides"][0]["master"] = 1
    assigned["masters"][0]["used_by"] = []
    assigned["masters"][1]["used_by"] = [0, 1]
    assign_rule = ImpressAllowed(slide_index=0, slide_fields=frozenset({"master"}), master_op="assign")
    assert impress_differences(m_snap, assigned, assign_rule) == []
    assigned_bad = copy.deepcopy(assigned)
    assigned_bad["slides"][0]["shapes"][0]["text"][0]["text"] = "Lost"
    assert impress_differences(m_snap, assigned_bad, assign_rule) != []

    designed = copy.deepcopy(assigned)
    designed["masters"].append({"name": "Vivid", "used_by": [0, 1], "shapes": []})
    designed["slides"][0]["master"] = 2
    designed["slides"][1]["master"] = 2
    assert impress_differences(m_snap, designed, ImpressAllowed(master_op="design", master_name="Vivid")) == []
    designed_wiped_other = copy.deepcopy(designed)
    designed_wiped_other["masters"][0]["shapes"] = []
    assert impress_differences(m_snap, designed_wiped_other, ImpressAllowed(master_op="design", master_name="Vivid")) != []
    designed_bad = copy.deepcopy(designed)
    designed_bad["slides"][1]["notes"] = "Corrupted"
    assert impress_differences(m_snap, designed_bad, ImpressAllowed(master_op="design", master_name="Vivid")) != []

    hf_edited = copy.deepcopy(m_snap)
    hf_edited["masters"][0]["shapes"][0]["visible"] = False
    hf_edited["masters"][0]["shapes"][0]["text"] = "Deck Footer"
    assert impress_differences(m_snap, hf_edited, ImpressAllowed(master_op="edit_hf", master_index=0)) == []
    assert impress_differences(m_snap, hf_edited, ImpressAllowed(master_op="edit_hf", master_index=1)) != []

    tfill_call = PPT_MASTER_TEMPLATE_FILL.make(m_snap, rng)
    assert tfill_call is not None
    empty_added = copy.deepcopy(m_snap)
    empty_added["slides"].insert(0, _pure_slide("", layout=20))
    empty_added["slide_count"] = len(empty_added["slides"])
    assert not tfill_call.landed(m_snap, empty_added)

    c_start = SLIDE_ADD_START.make(m_snap, rng)
    assert c_start is not None
    t_sh, sub_sh = (
        _pure_shape("TitleTextShape", "", placeholder=("TitleTextShape", True)),
        _pure_shape("SubtitleShape", "", placeholder=("SubtitleShape", True)),
    )
    for master, ok in ((0, True), (1, False)):
        af_start = copy.deepcopy(m_snap)
        af_start["slides"].insert(0, _pure_slide(layout=layout_id("title"), master=master, shapes=[t_sh, sub_sh]))
        assert c_start.landed(m_snap, af_start) is ok


@native_test
def test_open_draw_doc_late_close_uno(ctx: Any) -> None:
    """A close callback that runs after the wait timed out still closes the document."""
    if sys.platform == "win32":
        return
    fake = MagicMock()
    queued: list[Any] = []

    def times_out(_ctx: Any, fn: Any) -> None:
        queued.append(fn)
        raise AssertionError("AsyncCallback did not fire within 30s")

    with (
        patch.object(impress.TestingFactory, "create_native_doc", return_value=fake),
        patch.object(impress, "_run_on_vcl_main", times_out),
    ):
        try:
            with open_draw_doc(ctx, "draw"):
                pass
        except AssertionError:
            pass
    queued[0]()
    fake.close.assert_called_once_with(True)
