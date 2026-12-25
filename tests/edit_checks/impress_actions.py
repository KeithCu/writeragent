# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Additional Impress and Draw edit actions extending :mod:`tests.edit_checks.impress`."""

from __future__ import annotations

import atexit
import json
import random
import tempfile
from pathlib import Path
from typing import Any

from plugin.draw.layouts import LAYOUT_TABLE, layout_id
from tests.edit_checks.core import SAMPLE_TEXTS, Action, AppTarget, Call, CheckName
from tests.edit_checks.impress import (
    DRAW_ACTIONS,
    DRAW_APP,
    IMPRESS_ACTIONS,
    IMPRESS_APP,
    ImpressAllowed,
    ImpressSnap,
    added_slide_landed,
    is_impress_snap,
    open_basic_draw,
    open_basic_impress,
    shape_plain_text,
)

_DESIGN_CHOICES: tuple[tuple[str, str], ...] = (
    ("beehive", "Beehive"),
    ("sunset", "Sunset"),
    ("vivid", "Vivid"),
)
_TRANSITION_SPEED_DURATION = {"slow": 3.0, "medium": 2.0, "fast": 1.0}
_PPT_MASTER_TMP: tempfile.TemporaryDirectory[str] | None = None


def _ppt_master_fixture_dir() -> Path:
    global _PPT_MASTER_TMP
    if _PPT_MASTER_TMP is None:
        _PPT_MASTER_TMP = tempfile.TemporaryDirectory(prefix="wa_edit_checks_ppt_")
        atexit.register(_PPT_MASTER_TMP.cleanup)
    return Path(_PPT_MASTER_TMP.name)


# --- slide_add actions (page=0 + every friendly layout) ---------------------


def _make_slide_add_start(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not view["slides"]:
        return None
    is_imp = is_impress_snap(view)
    args: dict[str, Any] = {"page": 0}
    if is_imp:
        args["layout"] = "title"
    expected_layout = layout_id("title") if is_imp else None
    expected_roles: tuple[str, ...] | None = ("TitleTextShape", "SubtitleShape") if is_imp else ()
    return Call(
        args=args,
        allowed=ImpressAllowed(deck_op="add", slide_index=0, current_slide=True),
        landed=lambda before, after: added_slide_landed(before, after, 0, expected_layout, expected_roles),
    )


def _make_slide_add_layout_action(layout_name: str) -> Action[ImpressSnap, ImpressAllowed]:
    expected_id = layout_id(layout_name)
    assert expected_id is not None

    def make(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
        if not is_impress_snap(view):
            return None
        target_idx = len(view["slides"])
        return Call(
            args={"layout": layout_name},
            allowed=ImpressAllowed(deck_op="add", slide_index=target_idx, current_slide=True),
            landed=lambda before, after: added_slide_landed(before, after, target_idx, expected_id, None),
        )

    return Action(name=f"slide_add_layout_{layout_name}", tool="slide_add", area="slides", make=make)


_STARTER_SLIDE_ADD_LAYOUTS = frozenset({"title", "text", "title_only"})
SLIDE_ADD_START = Action("slide_add_start", "slide_add", "slides", _make_slide_add_start)
SLIDE_ADD_LAYOUT_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = tuple(
    _make_slide_add_layout_action(friendly)
    for friendly, _auto, _lid, _aliases, _blurb in LAYOUT_TABLE
    if friendly is not None and friendly not in _STARTER_SLIDE_ADD_LAYOUTS
)


# --- slide_set_layout (fewer placeholders on a filled slide) ----------------


def _make_slide_set_layout_fewer(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    for idx, slide in enumerate(view["slides"]):
        filled = [
            shape_plain_text(s).strip()
            for s in slide["shapes"]
            if s["placeholder"] is not None and shape_plain_text(s).strip()
        ]
        if len(filled) >= 2 and slide["layout"] != layout_id("title_only"):
            wanted_id = layout_id("title_only")

            def landed(_b: ImpressSnap, after: ImpressSnap) -> bool:
                s = after["slides"][idx]
                if s["layout"] != wanted_id:
                    return False
                texts = [shape_plain_text(shp).strip() for shp in s["shapes"]]
                return all(txt in texts for txt in filled)

            return Call(
                args={"page": idx, "layout": "title_only"},
                allowed=ImpressAllowed(slide_index=idx, slide_fields=frozenset({"layout"}), shape_op="placeholders"),
                landed=landed,
            )
    return None


# --- slide_set_master and design_apply actions ------------------------------


def _make_slide_set_master(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view) or len(view["masters"]) < 2:
        return None
    for s_idx, slide in enumerate(view["slides"]):
        cur_m = slide["master"]
        for m_idx, master in enumerate(view["masters"]):
            if m_idx != cur_m and master["name"]:
                target_name = master["name"]
                return Call(
                    args={"page": s_idx, "master": target_name},
                    allowed=ImpressAllowed(
                        slide_index=s_idx,
                        slide_fields=frozenset({"master"}),
                        master_op="assign",
                    ),
                    landed=lambda _b, after: after["slides"][s_idx]["master"] == m_idx,
                )
    return None


def _make_design_apply(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    existing = {m["name"].lower() for m in view["masters"]}
    choices = [(did, title) for did, title in _DESIGN_CHOICES if title.lower() not in existing]
    if not choices:
        return None
    design_id, title = rng.choice(choices)

    def landed(_b: ImpressSnap, after: ImpressSnap) -> bool:
        m_idx = next((i for i, m in enumerate(after["masters"]) if m["name"].lower() == title.lower()), None)
        if m_idx is None:
            return False
        return all(s["master"] == m_idx for s in after["slides"])

    return Call(
        args={"design": design_id},
        allowed=ImpressAllowed(master_op="design", master_name=title),
        landed=landed,
    )


def _make_design_apply_twice(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    existing = {m["name"].lower(): i for i, m in enumerate(view["masters"])}
    for design_id, title in _DESIGN_CHOICES:
        if title.lower() in existing:
            before_count = len(view["masters"])

            def landed(_b: ImpressSnap, after: ImpressSnap) -> bool:
                m_idx = next((i for i, m in enumerate(after["masters"]) if m["name"].lower() == title.lower()), None)
                return (
                    m_idx is not None
                    and len(after["masters"]) == before_count
                    and all(s["master"] == m_idx for s in after["slides"])
                )

            return Call(
                args={"design": design_id},
                allowed=ImpressAllowed(master_op="design", master_name=title),
                landed=landed,
            )
    return None


# --- slide_set_notes (append) -----------------------------------------------


def _make_slide_set_notes_append(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    for idx, slide in enumerate(view["slides"]):
        existing = slide.get("notes") or ""
        if existing.strip():
            extra = f"{rng.choice(SAMPLE_TEXTS)} [{rng.randrange(100, 999)}]"
            sep = "" if existing.endswith("\n") else "\n"
            expected = existing + sep + extra
            return Call(
                args={"page": idx, "text": extra, "append": True},
                allowed=ImpressAllowed(slide_index=idx, slide_fields=frozenset({"notes"})),
                landed=lambda _b, after: after["slides"][idx]["notes"] == expected,
            )
    return None


# --- slide_set_transition actions (shared helper) ---------------------------


def _make_transition_action(name: str, mode: str) -> Action[ImpressSnap, ImpressAllowed]:
    def make(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
        if not is_impress_snap(view):
            return None
        target_idx = min(1, len(view["slides"]) - 1)
        cur = view["slides"][target_idx]["transition"]
        if mode == "speed_duration":
            speed = "fast" if cur["Speed"] != "FAST" else "slow"
            duration = rng.choice((2, 5, 12))
            args: dict[str, Any] = {"page": target_idx, "speed": speed, "duration": duration}
            updates: dict[str, Any] = {
                "Speed": speed.upper(),
                "TransitionDuration": _TRANSITION_SPEED_DURATION[speed],
                "Duration": duration,
            }
        elif mode == "transition_duration":
            td = rng.choice((0.5, 1.5, 4.0))
            if cur["TransitionDuration"] == td:
                td = 2.5
            args = {"page": target_idx, "transition_duration": td}
            updates = {"TransitionDuration": td}
        else:  # auto
            duration = rng.choice((3, 7, 15))
            args = {"page": target_idx, "advance": "auto", "duration": duration}
            updates = {"Change": 1, "Duration": duration}

        def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
            got = after["slides"][target_idx]["transition"]
            expected = {**before["slides"][target_idx]["transition"], **updates}
            if mode == "transition_duration":
                # Setting TransitionDuration updates LibreOffice's coarse Speed bucket too.
                got = {k: v for k, v in got.items() if k != "Speed"}
                expected = {k: v for k, v in expected.items() if k != "Speed"}
            return got == expected

        return Call(
            args=args,
            allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"transition"})),
            landed=landed,
        )

    return Action(name, "slide_set_transition", "transitions", make)


# --- slide_set_header_footer actions (shared helper) ------------------------


def _make_slide_hide_footer(view: ImpressSnap, _rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    for idx, slide in enumerate(view["slides"]):
        hf = slide["header_footer"]
        if hf["IsFooterVisible"] or hf["IsPageNumberVisible"]:
            return Call(
                args={"page": idx, "footer_visible": False, "page_number_visible": False},
                allowed=ImpressAllowed(slide_index=idx, slide_fields=frozenset({"header_footer"})),
                landed=lambda before, after: (
                    after["slides"][idx]["header_footer"]
                    == {
                        **before["slides"][idx]["header_footer"],
                        "IsFooterVisible": False,
                        "IsPageNumberVisible": False,
                    }
                ),
            )
    return None


def _make_slide_set_date_time(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    target_idx = min(1, len(view["slides"]) - 1)
    date_text = f"2026-12-{rng.randrange(10, 28)}"
    return Call(
        args={"page": target_idx, "date_time": date_text, "date_time_visible": True, "date_time_fixed": True},
        allowed=ImpressAllowed(slide_index=target_idx, slide_fields=frozenset({"header_footer"})),
        landed=lambda before, after: (
            after["slides"][target_idx]["header_footer"]
            == {
                **before["slides"][target_idx]["header_footer"],
                "DateTimeText": date_text,
                "IsDateTimeVisible": True,
                "IsDateTimeFixed": True,
            }
        ),
    )


def _make_slide_set_master_hf(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view) or not view["masters"]:
        return None
    m_idx = view["slides"][0]["master"]
    if m_idx is None:
        return None
    footer_shp = next((s for s in view["masters"][m_idx]["shapes"] if s["type"] == "FooterShape"), None)
    if footer_shp is None:
        return None
    new_vis = not bool(footer_shp.get("visible", True))
    text = f"{rng.choice(SAMPLE_TEXTS).splitlines()[0]} {rng.randrange(10, 99)}"

    def landed(_b: ImpressSnap, after: ImpressSnap) -> bool:
        shp = next((s for s in after["masters"][m_idx]["shapes"] if s["type"] == "FooterShape"), None)
        return shp is not None and shp.get("visible") is new_vis and shp.get("text") == text.strip()

    return Call(
        args={"page": 0, "is_master_page": True, "footer": text, "footer_visible": new_vis},
        allowed=ImpressAllowed(master_op="edit_hf", master_index=m_idx),
        landed=landed,
    )


# --- placeholder_set_text by index ------------------------------------------


def _is_short_single_line(text: str) -> bool:
    return "\n" not in text and len(text) <= 20


def _make_placeholder_set_by_index(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    for s_idx, slide in enumerate(view["slides"]):
        for sh_idx, shp in enumerate(slide["shapes"]):
            if shp["placeholder"] is not None and "page_index" in shp:
                old_text = shape_plain_text(shp)
                new_text = f"{rng.choice(SAMPLE_TEXTS)} [{rng.randrange(100, 999)}]"
                # Auto-grow placeholders may resize or re-center vertically when old or new text wraps
                # or spans multiple lines; keep pos/size strict when both are single-line <= 20 chars.
                fields = (
                    frozenset({"text", "placeholder"})
                    if (_is_short_single_line(old_text) and _is_short_single_line(new_text))
                    else frozenset({"text", "placeholder", "pos", "size"})
                )
                return Call(
                    args={"page": s_idx, "index": shp["page_index"], "text": new_text},
                    allowed=ImpressAllowed(
                        slide_index=s_idx,
                        shape_op="edit",
                        shape_index=sh_idx,
                        shape_fields=fields,
                    ),
                    landed=lambda _b, after: (
                        shape_plain_text(after["slides"][s_idx]["shapes"][sh_idx]) == new_text
                        and after["slides"][s_idx]["shapes"][sh_idx]["placeholder"] == (shp["placeholder"][0], False)
                    ),
                )
    return None


# --- ppt_master actions -----------------------------------------------------


def _make_ppt_master_template_fill(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    # apply_ppt_master_template_fill accepts only a JSON file path; key the filename by the drawn
    # token so calling make() across seeds never overwrites an earlier Call's plan file.
    token = rng.randrange(1000, 9999)
    title = f"{rng.choice(SAMPLE_TEXTS).splitlines()[0]} {token}"
    plan_path = _ppt_master_fixture_dir() / f"fill_plan_{token}.json"
    plan_path.write_text(
        json.dumps({"slides": [{"replacements": {"title": title}}]}),
        encoding="utf-8",
    )

    def landed(before: ImpressSnap, after: ImpressSnap) -> bool:
        if len(after["slides"]) != len(before["slides"]) + 1:
            return False
        return any(title in shape_plain_text(s) for s in after["slides"][0]["shapes"])

    return Call(
        args={"fill_plan_path": str(plan_path)},
        allowed=ImpressAllowed(deck_op="add", slide_index=0, current_slide=True),
        landed=landed,
    )


def _make_ppt_master_native_enhance(view: ImpressSnap, rng: random.Random) -> Call[ImpressSnap, ImpressAllowed] | None:
    if not is_impress_snap(view):
        return None
    # apply_ppt_master_native_enhance reads enhancement_plan.json from a project directory; key the
    # folder by the drawn token so calls from different seeds stay isolated on disk.
    token = rng.randrange(1000, 9999)
    proj_dir = _ppt_master_fixture_dir() / f"enhance_proj_{token}"
    proj_dir.mkdir(exist_ok=True)
    new_notes = f"{rng.choice(SAMPLE_TEXTS)} [{token}]"
    cur_effect = view["slides"][0]["transition"]["Effect"]
    trans_type, expected_effect = (1, "FADE_FROM_LEFT") if cur_effect != "FADE_FROM_LEFT" else (2, "FADE_FROM_TOP")
    (proj_dir / "enhancement_plan.json").write_text(
        json.dumps({"slides": [{"slide_index": 0, "notes": new_notes, "transition": {"type": trans_type}}]}),
        encoding="utf-8",
    )
    return Call(
        args={"project_path": str(proj_dir)},
        allowed=ImpressAllowed(slide_index=0, slide_fields=frozenset({"notes", "transition"})),
        landed=lambda before, after: (
            after["slides"][0]["notes"] == new_notes
            and after["slides"][0]["transition"]
            == {**before["slides"][0]["transition"], "Effect": expected_effect}
        ),
    )


# --- Action registry --------------------------------------------------------

SLIDE_SET_LAYOUT_FEWER = Action("slide_set_layout_fewer", "slide_set_layout", "layout", _make_slide_set_layout_fewer)
SLIDE_SET_MASTER = Action("slide_set_master", "slide_set_master", "masters", _make_slide_set_master)
DESIGN_APPLY = Action("design_apply", "design_apply", "masters", _make_design_apply)
DESIGN_APPLY_TWICE = Action("design_apply_twice", "design_apply", "masters", _make_design_apply_twice)
SLIDE_SET_NOTES_APPEND = Action("slide_set_notes_append", "slide_set_notes", "notes", _make_slide_set_notes_append)
SLIDE_SET_TRANSITION_SPEED = _make_transition_action("slide_set_transition_speed", "speed_duration")
SLIDE_SET_TRANSITION_DURATION = _make_transition_action("slide_set_transition_duration", "transition_duration")
SLIDE_SET_TRANSITION_AUTO = _make_transition_action("slide_set_transition_auto", "auto")
SLIDE_HIDE_FOOTER = Action("slide_hide_footer", "slide_set_header_footer", "headers_footers", _make_slide_hide_footer)
SLIDE_SET_DATE_TIME = Action("slide_set_date_time", "slide_set_header_footer", "headers_footers", _make_slide_set_date_time)
SLIDE_SET_MASTER_HF = Action("slide_set_master_hf", "slide_set_header_footer", "headers_footers", _make_slide_set_master_hf)
PLACEHOLDER_SET_BY_INDEX = Action("placeholder_set_by_index", "placeholder_set_text", "placeholders", _make_placeholder_set_by_index)
PPT_MASTER_TEMPLATE_FILL = Action(
    "ppt_master_template_fill", "apply_ppt_master_template_fill", "ppt_master", _make_ppt_master_template_fill
)
PPT_MASTER_NATIVE_ENHANCE = Action(
    "ppt_master_native_enhance", "apply_ppt_master_native_enhance", "ppt_master", _make_ppt_master_native_enhance
)

IMPRESS_EXTRA_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = (
    SLIDE_ADD_START,
    *SLIDE_ADD_LAYOUT_ACTIONS,
    SLIDE_SET_LAYOUT_FEWER,
    SLIDE_SET_MASTER,
    DESIGN_APPLY,
    DESIGN_APPLY_TWICE,
    SLIDE_SET_NOTES_APPEND,
    SLIDE_SET_TRANSITION_SPEED,
    SLIDE_SET_TRANSITION_DURATION,
    SLIDE_SET_TRANSITION_AUTO,
    SLIDE_HIDE_FOOTER,
    SLIDE_SET_DATE_TIME,
    SLIDE_SET_MASTER_HF,
    PLACEHOLDER_SET_BY_INDEX,
    PPT_MASTER_TEMPLATE_FILL,
    PPT_MASTER_NATIVE_ENHANCE,
)

ALL_IMPRESS_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = IMPRESS_ACTIONS + IMPRESS_EXTRA_ACTIONS
ALL_DRAW_ACTIONS: tuple[Action[ImpressSnap, ImpressAllowed], ...] = DRAW_ACTIONS + (SLIDE_ADD_START,)

# Known product or LibreOffice failures keyed by (action, check) -> one-line reason.
# Shared by the native UNO suite and run.py; any listed entry that starts passing fails classification (XPASS) until removed.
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
    ("slide_move_earlier", "save"): "slide_move collapses table geometry to (100, 100) open while saved .odg reloads another size",
    ("shape_create", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving the shape behind on undo",
    ("shape_move", "undo"): "shape_upsert edit position records no undo step",
    ("shape_fill", "undo"): "shape_upsert edit fill_color records no undo step",
    ("shape_text", "undo"): "shape_upsert edit text records no undo step",
    ("table_insert", "undo"): "SvxDrawPage::add records no undo step in LibreOffice, leaving a 1x1 TableShape behind on undo",
    ("table_set_cell", "undo"): "table_set_cell writes Draw table cell text without recording an undo step",
    ("table_insert_row", "undo"): "table_manage_structure row-insert undo rounds TableShape width by 1 unit (15000 -> 14999)",
    ("table_insert_row", "save"): "after row insert the open TableShape keeps its old height while saved .odg reloads taller",
    ("table_delete_col", "undo"): "table_manage_structure column-delete undo rounds TableShape width by 1 unit (15000 -> 14999)",
    ("table_delete_col", "save"): "after column delete the open TableShape keeps its old width while saved .odg reloads narrower",
}

IMPRESS_TARGET: AppTarget[ImpressSnap, ImpressAllowed] = AppTarget(
    name="impress",
    app=IMPRESS_APP,
    actions=ALL_IMPRESS_ACTIONS,
    known_failures=IMPRESS_KNOWN_FAILURES,
    open_doc=open_basic_impress,
    known_failures_for_version=impress_known_failures_for_version,
)

DRAW_TARGET: AppTarget[ImpressSnap, ImpressAllowed] = AppTarget(
    name="draw",
    app=DRAW_APP,
    actions=ALL_DRAW_ACTIONS,
    known_failures=DRAW_KNOWN_FAILURES,
    open_doc=open_basic_draw,
)
